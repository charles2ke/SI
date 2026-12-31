import json
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx2
import pytest
from sqlalchemy import create_engine, event, func, inspect, select, text

from si.db import (
    STARTUP_LOCK,
    Agent,
    Audit,
    Chunk,
    Document,
    EvalRun,
    Run,
    Span,
    Webhook,
    WebhookDelivery,
    now,
)

VIEWER = {"x-api-key": "viewer"}
OTHER = {"x-api-key": "other"}


def actions(database):
    with database() as session:
        return set(session.scalars(select(Audit.action)))


def test_agent_get_and_delete_removes_runs_and_their_traces(client, database):
    agent = client.post("/v1/agents", json={"name": "Helper"}).json()
    assert client.get(f"/v1/agents/{agent['id']}").json()["name"] == "Helper"
    assert client.get(f"/v1/agents/{agent['id']}", headers=OTHER).status_code == 404
    run = client.post(f"/v1/agents/{agent['id']}/runs", json={"input": "hi", "background": False}).json()
    assert run["status"] == "completed"
    with database() as session:
        assert session.scalar(select(func.count()).select_from(Span).where(Span.run_id == run["id"]))
        # Request/gateway spans carry no transcript and are not tied to the run.
        unlinked = session.scalar(select(func.count()).select_from(Span).where(Span.run_id.is_(None)))

    assert client.delete(f"/v1/agents/{agent['id']}", headers=VIEWER).status_code == 403
    assert client.delete(f"/v1/agents/{agent['id']}", headers=OTHER).status_code == 404
    deleted = client.delete(f"/v1/agents/{agent['id']}")
    assert deleted.status_code == 204 and deleted.content == b""
    assert client.get(f"/v1/agents/{agent['id']}").status_code == 404
    assert client.get(f"/v1/runs/{run['id']}").status_code == 404
    with database() as session:
        assert session.scalar(select(func.count()).select_from(Span).where(Span.run_id == run["id"])) == 0
        assert session.scalar(select(func.count()).select_from(Span).where(Span.run_id.is_(None))) > unlinked
    assert "agent.delete" in actions(database)


def test_agent_delete_refuses_active_runs(client, database):
    agent = client.post("/v1/agents", json={"name": "Busy"}).json()
    with database() as session:
        session.add(Run(project_id="test-one", agent_id=agent["id"], input="x", status="waiting_approval"))
        session.commit()
    response = client.delete(f"/v1/agents/{agent['id']}")
    assert response.status_code == 409
    assert "1 active run" in response.json()["detail"]
    with database() as session:
        assert session.get(Agent, agent["id"]) is not None


@pytest.mark.parametrize("status", ["completed", "failed", "interrupted"])
def test_agent_delete_waits_for_terminal_followups(client, database, status):
    agent = client.post("/v1/agents", json={"name": "Busy"}).json()
    with database() as session:
        run = Run(project_id="test-one", agent_id=agent["id"], input="x", status=status,
                  followup_processed=False)
        session.add(run)
        session.commit()
        run_id = run.id
    response = client.delete(f"/v1/agents/{agent['id']}")
    assert response.status_code == 409
    assert "pending follow-ups" in response.json()["detail"]
    with database() as session:
        assert session.get(Run, run_id) is not None
        session.get(Run, run_id).followup_processed = True
        session.commit()
    assert client.delete(f"/v1/agents/{agent['id']}").status_code == 204


def test_agent_delete_preserves_replayable_deliveries(client, database):
    agent = client.post("/v1/agents", json={"name": "A"}).json()
    with database() as session:
        run = Run(project_id="test-one", agent_id=agent["id"], input="x", status="cancelled",
                  followup_processed=False)
        hook = Webhook(project_id="test-one", url="https://hooks.example", events=["*"],
                       secret="secret", enabled=True)
        session.add_all([run, hook])
        session.flush()
        for status in ("pending", "dead", "delivered", "replay"):
            session.add(WebhookDelivery(
                id=f"delivery-{status}", project_id="test-one", webhook_id=hook.id,
                event_id=f"event-{status}", event="run.completed", body="{}", run_id=run.id,
                status="dead" if status == "replay" else status,
                max_attempts=3, next_attempt_at=now()))
        session.commit()
        run_id = run.id
        engine = session.get_bind()

    def replay_before_delete(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().upper().startswith("DELETE FROM WEBHOOK_DELIVERIES"):
            cursor.execute("UPDATE webhook_deliveries SET status = 'pending' "
                           "WHERE id = 'delivery-replay'")

    event.listen(engine, "before_cursor_execute", replay_before_delete)
    try:
        assert client.delete(f"/v1/agents/{agent['id']}").status_code == 204
    finally:
        event.remove(engine, "before_cursor_execute", replay_before_delete)
    with database() as session:
        assert session.get(Run, run_id) is None
        assert session.get(WebhookDelivery, "delivery-pending") is not None
        assert session.get(WebhookDelivery, "delivery-replay").status == "pending"
        assert session.get(WebhookDelivery, "delivery-dead").status == "dead"
        assert session.get(WebhookDelivery, "delivery-delivered") is None
    replay = client.post("/v1/webhook-deliveries/delivery-dead/replay")
    assert replay.status_code == 200
    with database() as session:
        assert session.get(WebhookDelivery, "delivery-dead").status == "pending"


def test_agents_reject_tools_that_can_never_resolve(client):
    rejected = client.post("/v1/agents", json={"name": "A", "tools": ["calculator", "shell", "sh"]})
    assert rejected.status_code == 422
    assert rejected.json()["detail"] == "Unknown tools: sh, shell"
    created = client.post("/v1/agents", json={"name": "A", "tools": ["calculator", "mcp_docs_search"]})
    assert created.status_code == 201, created.text
    patched = client.patch(f"/v1/agents/{created.json()['id']}", json={"tools": ["nope"]})
    assert patched.status_code == 422
    assert client.get(f"/v1/agents/{created.json()['id']}").json()["tools"] == ["calculator", "mcp_docs_search"]


def test_traces_filter_by_kind_and_run(client):
    agent = client.post("/v1/agents", json={"name": "Tracer"}).json()
    run = client.post(f"/v1/agents/{agent['id']}/runs", json={"input": "hi", "background": False}).json()
    assert {"request", "model"} <= {span["kind"] for span in client.get("/v1/traces").json()}
    model = client.get("/v1/traces", params={"kind": "model"}).json()
    assert model and {span["kind"] for span in model} == {"model"}
    scoped = client.get("/v1/traces", params={"kind": "model", "run_id": run["id"]}).json()
    assert scoped and {span["run_id"] for span in scoped} == {run["id"]}
    assert client.get("/v1/traces", params={"kind": "request", "run_id": run["id"]}).json() == []
    assert client.get("/v1/traces", params={"kind": "x" * 51}).status_code == 422


def test_traces_page_newest_first_with_a_cursor(client, database):
    start = datetime(2026, 1, 1, tzinfo=UTC)
    with database() as session:
        session.add_all([
            Span(id=f"s{index}", project_id="test-one", kind="tool", name="t",
                 created_at=start + timedelta(minutes=min(index, 3)))
            for index in range(5)
        ] + [Span(id="foreign", project_id="test-two", kind="tool", name="t", created_at=start)])
        session.commit()

    def page(**params):
        response = client.get("/v1/traces", params={"kind": "tool", **params})
        return [span["id"] for span in response.json()] if response.is_success else response.status_code

    # s3 and s4 share a timestamp; the id breaks the tie so pages never skip or repeat.
    assert page(limit=2) == ["s4", "s3"]
    assert page(limit=2, before="s3") == ["s2", "s1"]
    assert page(before="s1") == ["s0"]
    assert page(before="foreign") == 404
    assert (page(limit=0), page(limit=501)) == (422, 422)


def test_tool_catalog_reports_availability(client, monkeypatch):
    monkeypatch.delenv("HTTP_ALLOWED_HOSTS", raising=False)
    monkeypatch.delenv("SI_ENABLE_PYTHON_TOOL", raising=False)
    monkeypatch.delenv("SI_BROWSER_URL", raising=False)
    monkeypatch.setenv("SI_MCP_SERVERS", json.dumps({"docs": "http://mcp.test", "bad name": "http://x"}))
    catalog = client.get("/v1/tools", headers=VIEWER).json()
    tools = {tool["name"]: tool for tool in catalog["data"]}
    assert list(tools) == ["calculator", "rag_search", "http_fetch", "python", "memory_store",
                           "computer"]
    assert tools["calculator"]["available"] and not tools["calculator"]["sensitive"]
    assert tools["memory_store"]["sensitive"]
    assert tools["memory_store"]["parameters"]["properties"]["long_term"] == {"type": "boolean"}
    assert not tools["http_fetch"]["available"] and "HTTP_ALLOWED_HOSTS" in tools["http_fetch"]["unavailable_reason"]
    assert not tools["python"]["available"]
    assert tools["computer"]["sensitive"] and not tools["computer"]["available"]
    assert "SI_BROWSER_URL" in tools["computer"]["unavailable_reason"]
    assert tools["computer"]["parameters"]["required"] == ["actions"]
    assert catalog["mcp_servers"] == [{"name": "docs", "tool_prefix": "mcp_docs_"}]

    monkeypatch.setenv("HTTP_ALLOWED_HOSTS", "example.com")
    monkeypatch.setenv("SI_ENABLE_PYTHON_TOOL", "true")
    monkeypatch.setenv("SI_BROWSER_URL", "http://browser:8100")
    monkeypatch.setenv("SI_MCP_SERVERS", "[]")
    catalog = client.get("/v1/tools").json()
    assert all(tool["available"] and tool["unavailable_reason"] is None for tool in catalog["data"])
    assert catalog["mcp_servers"] == []


def ingest_text(client, collection_id, text_content):
    response = client.post(f"/v1/collections/{collection_id}/documents",
                           files={"file": ("facts.txt", text_content.encode(), "text/plain")})
    assert response.status_code == 200, response.text


def test_collection_get_counts_and_delete(client, database):
    used = client.post("/v1/collections", json={"name": "Used"}).json()
    empty = client.post("/v1/collections", json={"name": "Empty"}).json()
    ingest_text(client, used["id"], "SI keeps knowledge local.")
    detail = client.get(f"/v1/collections/{used['id']}").json()
    assert (detail["chunks"], detail["documents"]) == (1, 1)
    assert client.get(f"/v1/collections/{used['id']}", headers=OTHER).status_code == 404
    listed = {item["id"]: (item["chunks"], item["documents"])
              for item in client.get("/v1/collections").json()}
    assert listed == {used["id"]: (1, 1), empty["id"]: (0, 0)}

    agent = client.post("/v1/agents", json={"name": "Reader", "collection_ids": [used["id"]]}).json()
    conflict = client.delete(f"/v1/collections/{used['id']}")
    assert conflict.status_code == 409
    assert conflict.json()["detail"] == "Collection is used by agents: Reader"
    assert client.delete(f"/v1/collections/{used['id']}", headers=VIEWER).status_code == 403

    client.patch(f"/v1/agents/{agent['id']}", json={"collection_ids": []})
    assert client.delete(f"/v1/collections/{used['id']}").status_code == 204
    assert client.get(f"/v1/collections/{used['id']}").status_code == 404
    with database() as session:
        assert session.scalar(select(func.count()).select_from(Chunk)) == 0
        assert session.scalar(select(func.count()).select_from(Document)) == 0
    assert "collection.delete" in actions(database)


def test_collections_can_be_renamed(client, database):
    collection = client.post("/v1/collections", json={"name": "Draft"}).json()
    path = f"/v1/collections/{collection['id']}"
    assert client.patch(path, json={"name": "Final"}, headers=VIEWER).status_code == 403
    assert client.patch(path, json={"name": "Final"}, headers=OTHER).status_code == 404
    assert client.patch(path, json={"name": ""}).status_code == 422
    assert client.patch(path, json={"name": "Final", "chunks": 9}).status_code == 422
    renamed = client.patch(path, json={"name": "Final"})
    assert renamed.status_code == 200, renamed.text
    assert (renamed.json()["name"], renamed.json()["documents"]) == ("Final", 0)
    assert client.get(path).json()["name"] == "Final"
    assert "collection.update" in actions(database)


def test_documents_are_listed_and_removed_individually(client, database):
    collection = client.post("/v1/collections", json={"name": "Docs"}).json()
    path = f"/v1/collections/{collection['id']}/documents"

    def upload(name, content):
        response = client.post(path, files={"file": (name, content, "text/plain")})
        assert response.status_code == 200, response.text
        return response.json()["document"]

    first = upload("alpha.txt", b"Alpha facts")
    second = upload("beta.txt", b"Beta facts")
    assert [item["id"] for item in client.get(path, headers=VIEWER).json()] == [
        second["id"], first["id"]]
    assert client.get(path, headers=OTHER).status_code == 404

    elsewhere = client.post("/v1/collections", json={"name": "Elsewhere"}).json()
    assert client.delete(
        f"/v1/collections/{elsewhere['id']}/documents/{first['id']}").status_code == 404
    assert client.delete(f"{path}/{first['id']}", headers=VIEWER).status_code == 403
    assert client.delete(f"{path}/{first['id']}", headers=OTHER).status_code == 404
    assert client.delete(f"{path}/{first['id']}").status_code == 204
    assert client.delete(f"{path}/{first['id']}").status_code == 404

    assert [item["name"] for item in client.get(path).json()] == ["beta.txt"]
    detail = client.get(f"/v1/collections/{collection['id']}").json()
    assert (detail["documents"], detail["chunks"]) == (1, 1)
    hits = client.post(f"/v1/collections/{collection['id']}/search",
                       json={"query": "facts"}).json()
    assert [(hit["document_id"], hit["document_name"]) for hit in hits] == [
        (second["id"], "beta.txt")]
    assert "document.delete" in actions(database)


def test_memory_sessions_can_be_browsed_and_forgotten(client, database):
    def remember(session_id, content, long_term=False, headers=None):
        response = client.post("/v1/memory", headers=headers, json={
            "session_id": session_id, "content": content, "long_term": long_term})
        assert response.status_code == 201, response.text
        return response.json()

    first = remember("alpha", "First note")
    remember("alpha", "Durable preference", long_term=True)
    remember("beta", "Beta note")
    remember("gamma", "Foreign", headers=OTHER)

    sessions = client.get("/v1/memory/sessions", headers=VIEWER).json()
    assert [(item["session_id"], item["memories"], item["long_term"]) for item in sessions] == [
        ("beta", 1, 0), ("alpha", 2, 1)]
    assert all(item["last_at"] for item in sessions)
    assert len(client.get("/v1/memory", params={"session_id": "alpha", "limit": 1}).json()) == 1
    assert client.get("/v1/memory", params={"session_id": "alpha", "limit": 101}).status_code == 422

    assert client.delete(f"/v1/memory/{first['id']}", headers=VIEWER).status_code == 403
    assert client.delete(f"/v1/memory/{first['id']}", headers=OTHER).status_code == 404
    assert client.delete(f"/v1/memory/{first['id']}").status_code == 204
    assert client.delete(f"/v1/memory/{first['id']}").status_code == 404

    remember("alpha", "Short-lived")
    assert client.delete("/v1/memory").status_code == 422
    assert client.delete("/v1/memory", params={"session_id": "alpha"},
                         headers=VIEWER).status_code == 403
    assert client.delete("/v1/memory", params={"session_id": "alpha"}).json() == {"deleted": 1}
    # Long-term memory survives a plain clear and is still shared with other sessions.
    assert [item["content"] for item in client.get(
        "/v1/memory", params={"session_id": "beta"}).json()] == ["Durable preference", "Beta note"]
    assert client.delete("/v1/memory", params={
        "session_id": "alpha", "include_long_term": True}).json() == {"deleted": 1}
    assert client.delete("/v1/memory", params={"session_id": "gamma"}).json() == {"deleted": 0}
    assert client.get("/v1/memory", params={"session_id": "gamma"},
                      headers=OTHER).json()[0]["content"] == "Foreign"
    assert {"memory.delete", "memory.clear"} <= actions(database)


def test_ingest_url_indexes_fetched_content(client, database, monkeypatch):
    fetched = []

    async def fake_fetch(url, *, allowed_hosts, max_bytes):
        fetched.append((url, allowed_hosts))
        return b"Remote facts about SI.", "text/plain; charset=utf-8"

    monkeypatch.setenv("HTTP_ALLOWED_HOSTS", "docs.example.com")
    monkeypatch.setattr("si.rag.safe_fetch", fake_fetch)
    collection = client.post("/v1/collections", json={"name": "Web"}).json()
    url = "https://docs.example.com/page"
    assert client.post(f"/v1/collections/{collection['id']}/urls", json={"url": url},
                       headers=VIEWER).status_code == 403
    assert client.post(f"/v1/collections/{collection['id']}/urls", json={"url": url},
                       headers=OTHER).status_code == 404
    response = client.post(f"/v1/collections/{collection['id']}/urls", json={"url": url})
    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["chunks"], body["url"]) == (1, url)
    assert (body["document"]["name"], body["document"]["source"]) == (url, "url")
    assert fetched == [(url, {"docs.example.com"})]
    hits = client.post(f"/v1/collections/{collection['id']}/search", json={"query": "Remote"}).json()
    assert hits[0]["text"] == "Remote facts about SI."
    assert "document.ingest_url" in actions(database)


def test_ingest_url_maps_fetch_failures(client, monkeypatch):
    collection = client.post("/v1/collections", json={"name": "Web"}).json()
    path = f"/v1/collections/{collection['id']}/urls"
    monkeypatch.delenv("HTTP_ALLOWED_HOSTS", raising=False)
    blocked = client.post(path, json={"url": "https://example.com/"})
    assert blocked.status_code == 422 and blocked.json()["detail"] == "Host is not allowlisted"
    assert client.post(path, json={"url": "file:///etc/passwd"}).status_code == 422

    request = httpx2.Request("GET", "https://example.com/")
    for error, status, detail in [
        (httpx2.HTTPStatusError("missing", request=request, response=httpx2.Response(404, request=request)),
         502, "URL returned HTTP 404"),
        (httpx2.ConnectError("refused", request=request), 502, "URL could not be fetched"),
        (TimeoutError(), 502, "URL could not be fetched"),
    ]:
        async def failing_fetch(url, *, allowed_hosts, max_bytes, error=error):
            raise error

        monkeypatch.setattr("si.rag.safe_fetch", failing_fetch)
        response = client.post(path, json={"url": "https://example.com/"})
        assert (response.status_code, response.json()["detail"]) == (status, detail)


def test_evals_record_config_and_list_newest_first(client, database):
    client.post("/v1/prompts", json={"name": "echo", "template": "{input}"})
    client.post("/v1/prompts", json={"name": "echo", "template": "Echo: {input}"})
    with database() as session:
        session.add(EvalRun(id="legacy", project_id="test-one", status="completed", results=[], score=1))
        session.commit()
    first = client.post("/v1/evals", json={
        "prompt_name": "echo", "scorer": "contains", "threshold": 0.5,
        "dataset": [{"input": "hi", "expected": "hi"}, {"input": "yo", "expected": "yo"}]}).json()
    assert first["config"] == {
        "scorer": "contains", "threshold": 0.5, "model": "mock", "agent_id": None,
        "prompt_name": "echo", "prompt_version": 2, "cases": 2,
    }
    assert first["created_at"]
    second = client.post("/v1/evals", json={
        "prompt_name": "echo", "prompt_version": 1, "scorer": "exact_match",
        "dataset": [{"input": "hi", "expected": "nope"}]}).json()
    assert second["config"]["prompt_version"] == 1
    assert [item["id"] for item in client.get("/v1/evals").json()] == [second["id"], first["id"], "legacy"]
    fetched = client.get(f"/v1/evals/{first['id']}").json()
    assert (fetched["config"], fetched["score"]) == (first["config"], first["score"])
    assert client.get(f"/v1/evals/{first['id']}", headers=OTHER).status_code == 404


NEW_TABLES = ("dataset_versions", "annotation_queues", "annotation_items", "online_eval_rules",
              "experiments", "experiment_exposures", "webhooks", "alert_rules")


def test_eval_metadata_migration_round_trip(tmp_path, monkeypatch):
    from alembic.config import Config

    from alembic import command

    engine = create_engine(f"sqlite:///{tmp_path / 'migrate.db'}")
    monkeypatch.setattr("si.db.engine", engine)
    config = Config(str(Path(__file__).parents[1] / "alembic.ini"))
    command.upgrade(config, "0001")
    with engine.begin() as connection:
        connection.execute(text("INSERT INTO projects (id, name) VALUES ('p', 'P')"))
        connection.execute(text(
            "INSERT INTO eval_runs (id, project_id, results, score, status) "
            "VALUES ('old', 'p', '[]', 1, 'completed')"))
        connection.execute(text("INSERT INTO collections (id, project_id, name) VALUES ('c', 'p', 'C')"))
        connection.execute(text(
            "INSERT INTO chunks (id, project_id, collection_id, text, embedding) "
            "VALUES ('k', 'p', 'c', 'legacy', '[0]')"))
        connection.execute(text(
            "INSERT INTO api_keys (id, project_id, name, key_hash, role, revoked) "
            "VALUES ('key', 'p', 'K', 'hash', 'admin', 0)"))
    command.upgrade(config, "head")
    assert "claim_id" in {column["name"] for column in inspect(engine).get_columns("runs")}
    assert "ix_spans_project_created" in {index["name"] for index in inspect(engine).get_indexes("spans")}
    assert {"feedback", "prompt_labels", "datasets"} <= set(inspect(engine).get_table_names())
    assert set(NEW_TABLES) <= set(inspect(engine).get_table_names())
    with engine.connect() as connection:
        # Existing keys have no recorded creation time and never expire.
        assert connection.execute(text(
            "SELECT created_at, last_used_at, expires_at FROM api_keys")).one() == (None, None, None)
    with engine.connect() as connection:
        row = connection.execute(text("SELECT config, created_at FROM eval_runs")).one()
        # Chunks indexed before documents were tracked keep a null document.
        assert connection.execute(text("SELECT document_id FROM chunks")).scalar_one() is None
        # Migration 0014 knows the old 64-dimensional size, but not the legacy model identity.
        assert connection.execute(text(
            "SELECT embedding_dimensions, embedding_model FROM chunks")).one() == (64, None)
    assert (json.loads(row.config), row.created_at) == ({}, None)
    command.downgrade(config, "0001")
    columns = {column["name"] for column in inspect(engine).get_columns("eval_runs")}
    assert columns == {"id", "project_id", "results", "score", "status"}
    assert "claim_id" not in {column["name"] for column in inspect(engine).get_columns("runs")}
    assert {column["name"] for column in inspect(engine).get_columns("api_keys")} == {
        "id", "project_id", "name", "key_hash", "role", "revoked"}
    assert "ix_spans_project_created" not in {index["name"] for index in inspect(engine).get_indexes("spans")}
    assert "documents" not in inspect(engine).get_table_names()
    assert not {"feedback", "prompt_labels", "datasets"} & set(inspect(engine).get_table_names())
    assert not set(NEW_TABLES) & set(inspect(engine).get_table_names())
    assert "document_id" not in {column["name"] for column in inspect(engine).get_columns("chunks")}
    with engine.connect() as connection:
        assert connection.execute(text("SELECT text FROM chunks")).scalar_one() == "legacy"
    engine.dispose()


@pytest.mark.skipif(not os.getenv("SI_TEST_DATABASE_URL", "").startswith("postgresql"),
                    reason="advisory locks need Postgres")
def test_startup_migrations_wait_for_another_replica(monkeypatch):
    from alembic.config import Config

    from alembic import command

    url = os.environ["SI_TEST_DATABASE_URL"].replace("postgresql://", "postgresql+psycopg://", 1)
    engine = create_engine(url)
    monkeypatch.setattr("si.db.engine", engine)
    config = Config(str(Path(__file__).parents[1] / "alembic.ini"))
    with ThreadPoolExecutor(1) as pool, engine.connect() as replica:
        replica.execute(text("SELECT pg_advisory_lock(:key)"), {"key": STARTUP_LOCK})
        upgrade = pool.submit(command.upgrade, config, "head")
        with pytest.raises(TimeoutError):
            upgrade.result(timeout=1)
        replica.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": STARTUP_LOCK})
        upgrade.result(timeout=60)
    engine.dispose()
