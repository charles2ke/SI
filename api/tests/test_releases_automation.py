import asyncio
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from types import SimpleNamespace

import pytest
from sqlalchemy import event, func, select
from sqlalchemy.exc import DBAPIError, IntegrityError, OperationalError

from si import automation, events
from si.db import (
    AgentRelease,
    AnnotationItem,
    AutomationMatch,
    AutomationRule,
    EvalRun,
    Feedback,
    Run,
    WebhookDelivery,
    new_id,
)
from si.evals.compare import pairwise, regressions
from si.evals.templates import TEMPLATES, retrieved_context
from si.releases import effective_agent
from si.releases import resolve as resolve_release

VIEWER = {"x-api-key": "viewer"}
OTHER = {"x-api-key": "other"}


@pytest.fixture
def queued(monkeypatch):
    jobs = []

    async def enqueue(job, *args):
        jobs.append((job, *args))

    monkeypatch.setattr(events, "enqueue", enqueue)
    return jobs


def make_agent(client, **values):
    return client.post("/v1/agents", json={"name": "Support", "model": "mock", **values}).json()


def run(client, agent, text="hi", **values):
    response = client.post(f"/v1/agents/{agent['id']}/runs",
                           json={"input": text, "background": False, **values})
    assert response.status_code == 201, response.text
    return response.json()


def add_run(database, agent, status="failed", **values):
    with database() as session:
        item = Run(id=new_id(), project_id="test-one", agent_id=agent["id"], input="broken",
                   status=status, **values)
        session.add(item)
        session.commit()
        return item.id


def process(database, run_id):
    with database() as session:
        asyncio.run(events.process_run(session, run_id))


def test_releases_freeze_config_and_labels_roll_back(client, database):
    agent = make_agent(client, system_prompt="First")
    path = f"/v1/agents/{agent['id']}"
    assert client.post(f"{path}/releases", json={}, headers=VIEWER).status_code == 403
    assert client.post(f"{path}/releases", json={}, headers=OTHER).status_code == 404
    assert client.post(f"{path}/releases", json={"notes": "one"}).json()["version"] == 1
    client.patch(path, json={"system_prompt": "Second"})
    assert client.post(f"{path}/releases", json={}).json()["version"] == 2
    client.patch(path, json={"system_prompt": "Draft"})

    def prompt_of(item):
        with database() as session:
            return session.get(Run, item["id"]).messages[0]["content"]

    assert client.post(f"{path}/labels", json={"label": "latest", "version": 1}).status_code == 422
    assert client.post(f"{path}/labels", json={"label": "production", "version": 9}).status_code == 404
    client.post(f"{path}/labels", json={"label": "production", "version": 2})
    current = run(client, agent, release="production")
    assert current["release_version"] == 2 and prompt_of(current).startswith("Second")
    # Rolling back is moving the label; earlier runs keep the version they used.
    client.post(f"{path}/labels", json={"label": "production", "version": 1})
    rolled_back = run(client, agent, release="production")
    assert rolled_back["release_version"] == 1 and prompt_of(rolled_back).startswith("First")
    assert client.get(f"/v1/runs/{current['id']}").json()["release_version"] == 2
    assert prompt_of(run(client, agent, release="latest")).startswith("Second")
    draft = run(client, agent)
    assert draft["release_version"] is None and prompt_of(draft).startswith("Draft")

    listed = client.get(f"{path}/releases").json()
    assert [(item["version"], item["labels"]) for item in listed] == [(2, []), (1, ["production"])]
    assert client.get(f"{path}/releases/production").json()["config"]["system_prompt"] == "First"
    assert client.post(f"{path}/runs", json={"input": "x", "release": "nope"}).status_code == 404
    assert client.delete(f"{path}/labels/production").status_code == 204
    assert client.delete(f"{path}/labels/production").status_code == 404
    assert client.delete(path).status_code == 204


def test_release_resolution_accepts_full_integer_column_range(client, database):
    agent = make_agent(client)
    version = 1_000_000_000
    with database() as session:
        release = AgentRelease(project_id="test-one", agent_id=agent["id"], version=version,
                               config={key: agent[key] for key in (
                                   "name", "system_prompt", "model", "tools", "collection_ids",
                                   "max_steps")})
        session.add(release)
        session.commit()
        assert resolve_release(session, agent["id"], str(version)).version == version
        run = SimpleNamespace(project_id="test-one", agent_id=agent["id"],
                              release_version=version)
        assert effective_agent(session, run).name == agent["name"]
    response = client.get(f"/v1/agents/{agent['id']}/releases/{version}")
    assert response.status_code == 200 and response.json()["version"] == version


def test_labelled_release_keeps_its_collection(client):
    collection = client.post("/v1/collections", json={"name": "Docs"}).json()
    agent = make_agent(client, collection_ids=[collection["id"]])
    path = f"/v1/agents/{agent['id']}"
    client.post(f"{path}/releases", json={})
    client.post(f"{path}/labels", json={"label": "production", "version": 1})
    client.patch(path, json={"collection_ids": []})
    blocked = client.delete(f"/v1/collections/{collection['id']}")
    assert blocked.status_code == 409 and "Support (production)" in blocked.text
    client.delete(f"{path}/labels/production")
    assert client.delete(f"/v1/collections/{collection['id']}").status_code == 204
    # The release now needs a collection that is gone, so it cannot be promoted.
    assert client.post(f"{path}/labels",
                       json={"label": "production", "version": 1}).status_code == 404


def test_active_release_run_keeps_its_collection(client, database):
    collection = client.post("/v1/collections", json={"name": "Docs"}).json()
    agent = make_agent(client, collection_ids=[collection["id"]])
    path = f"/v1/agents/{agent['id']}"
    client.post(f"{path}/releases", json={})
    client.post(f"{path}/labels", json={"label": "production", "version": 1})
    with database() as session:
        run = Run(project_id="test-one", agent_id=agent["id"], release_version=1,
                  input="hello", status="queued")
        session.add(run)
        session.commit()
        run_id = run.id
    client.patch(path, json={"collection_ids": []})
    client.post(f"{path}/releases", json={})
    client.post(f"{path}/labels", json={"label": "production", "version": 2})
    assert client.delete(f"/v1/collections/{collection['id']}").status_code == 409
    with database() as session:
        session.get(Run, run_id).status = "completed"
        session.commit()
    assert client.delete(f"/v1/collections/{collection['id']}").status_code == 204


def test_historical_run_locks_and_validates_release_collections(client, database):
    from sqlalchemy import event
    from sqlalchemy.dialects import postgresql
    from sqlalchemy.orm import Session

    collection = client.post("/v1/collections", json={"name": "Docs"}).json()
    agent = make_agent(client, collection_ids=[collection["id"]])
    path = f"/v1/agents/{agent['id']}"
    client.post(f"{path}/releases", json={})
    client.patch(path, json={"collection_ids": []})

    statements = []

    def capture(execute_state):
        statement = execute_state.statement
        if getattr(statement, "_for_update_arg", None) is not None:
            statements.append(str(statement.compile(dialect=postgresql.dialect())))

    event.listen(Session, "do_orm_execute", capture)
    try:
        started = run(client, agent, release="1")
    finally:
        event.remove(Session, "do_orm_execute", capture)
    assert started["release_version"] == 1
    assert len(statements) >= 2
    assert "FROM agents" in statements[0] and "FOR UPDATE" in statements[0]
    assert "FROM collections" in statements[1] and "ORDER BY" in statements[1]
    assert "FOR UPDATE" in statements[1]

    assert client.delete(f"/v1/collections/{collection['id']}").status_code == 204
    assert client.post(f"{path}/runs", json={
        "input": "hello", "release": "1", "background": False}).status_code == 404
    with database() as session:
        assert session.scalar(select(func.count()).select_from(Run)) == 1


def test_agent_update_locks_agent_before_collections(client):
    from sqlalchemy import event
    from sqlalchemy.dialects import postgresql
    from sqlalchemy.orm import Session

    collection = client.post("/v1/collections", json={"name": "Docs"}).json()
    agent = make_agent(client)
    statements = []

    def capture(execute_state):
        statement = execute_state.statement
        if getattr(statement, "_for_update_arg", None) is not None:
            statements.append(str(statement.compile(dialect=postgresql.dialect())))

    event.listen(Session, "do_orm_execute", capture)
    try:
        response = client.patch(f"/v1/agents/{agent['id']}",
                                json={"collection_ids": [collection["id"]]})
    finally:
        event.remove(Session, "do_orm_execute", capture)
    assert response.status_code == 200
    assert len(statements) == 2
    assert "FROM agents" in statements[0] and "FOR UPDATE" in statements[0]
    assert "FROM collections" in statements[1] and "FOR UPDATE" in statements[1]


def test_evaluate_a_release_before_promoting_it(client):
    agent = make_agent(client)
    client.post(f"/v1/agents/{agent['id']}/releases", json={})
    body = {"agent_id": agent["id"], "agent_release": "1", "template": "not_empty",
            "dataset": [{"input": "hi", "expected": None}]}
    result = client.post("/v1/evals", json=body).json()
    assert result["score"] == 1, result
    assert result["config"]["release_version"] == 1 and result["config"]["template"] == "not_empty"
    used = client.get(f"/v1/runs/{result['results'][0]['run_id']}").json()
    assert used["release_version"] == 1
    assert client.post("/v1/evals", json={**body, "agent_release": "nope"}).status_code == 404


def test_failed_runs_are_routed_once(client, database, queued):
    agent = make_agent(client)
    queue = client.post("/v1/annotation-queues", json={"name": "Review"}).json()
    dataset = client.post("/v1/datasets", json={
        "name": "Regressions", "items": [{"input": "a", "expected": "b"}]}).json()
    base = {"name": "Failures", "trigger": "run_failed"}
    to_queue = {**base, "action": "annotation_queue", "target_id": queue["id"]}
    assert client.post("/v1/automations", json=to_queue, headers=VIEWER).status_code == 403
    assert client.post("/v1/automations", json=to_queue, headers=OTHER).status_code == 404
    assert client.post("/v1/automations", json={
        **to_queue, "target_id": dataset["id"]}).status_code == 404
    assert client.post("/v1/automations", json={**to_queue, "agent_id": ""}).status_code == 404
    rule = client.post("/v1/automations", json=to_queue).json()
    client.post("/v1/automations", json={
        **base, "action": "dataset", "target_id": dataset["id"], "agent_id": agent["id"]})

    run_id = add_run(database, agent)
    with database() as session:
        asyncio.run(events.run_finished(session, session.get(Run, run_id)))
    assert queued == []
    process(database, run_id)
    with database() as session:
        assert automation.apply(session, session.get(Run, run_id)) == 0
        session.commit()
    process(database, run_id)
    counts = client.get(f"/v1/annotation-queues/{queue['id']}").json()["counts"]
    assert counts["pending"] == 1
    saved = client.get(f"/v1/datasets/{dataset['id']}").json()
    assert saved["items"][1:] == [{"input": "broken", "expected": None}] and saved["version"] == 2
    process(database, add_run(database, agent, "completed", output="fine"))
    assert client.get(f"/v1/annotation-queues/{queue['id']}").json()["counts"]["pending"] == 1

    listed = {item["id"]: item for item in client.get("/v1/automations").json()}
    assert listed[rule["id"]]["counts"] == {"added": 1, "present": 0, "full": 0}
    assert client.get("/v1/automations", headers=OTHER).json() == []
    assert client.patch(f"/v1/automations/{rule['id']}", json={"enabled": False}).json()["enabled"] is False
    process(database, add_run(database, agent))
    assert client.get(f"/v1/annotation-queues/{queue['id']}").json()["counts"]["pending"] == 1

    # Rules go with the thing they point at.
    client.delete(f"/v1/annotation-queues/{queue['id']}")
    client.delete(f"/v1/datasets/{dataset['id']}")
    with database() as session:
        assert session.scalar(select(func.count()).select_from(AutomationRule)) == 0
        assert session.scalar(select(func.count()).select_from(AutomationMatch)) == 0


def test_recovery_locks_batch_destinations_before_routing(client, database):
    from sqlalchemy.dialects import postgresql
    from sqlalchemy.orm import Session

    from si.agents import recover_runs

    agents = [make_agent(client), make_agent(client)]
    queues = [client.post("/v1/annotation-queues", json={"name": name}).json()
              for name in ("First", "Second")]
    datasets = [client.post("/v1/datasets", json={
        "name": name, "items": [{"input": "seed", "expected": None}]}).json()
        for name in ("First", "Second")]
    rules = []
    for agent, queue, dataset in zip(agents, queues, datasets):
        rules.append([
            client.post("/v1/automations", json={
                "name": "Failed", "trigger": "run_failed", "agent_id": agent["id"],
                "action": action, "target_id": target["id"],
            }).json()["id"]
            for action, target in (("annotation_queue", queue), ("dataset", dataset))
        ])
    run_ids = [add_run(database, agent, "running") for agent in agents]
    trace = []

    def capture_lock(execute_state):
        statement = execute_state.statement
        if getattr(statement, "_for_update_arg", None) is not None:
            trace.append(str(statement.compile(
                dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})))

    def capture_match(conn, cursor, statement, parameters, context, executemany):
        if "insert into automation_matches" in statement.lower():
            trace.append("match")

    engine = database.kw["bind"]
    event.listen(Session, "do_orm_execute", capture_lock)
    event.listen(engine, "before_cursor_execute", capture_match)
    try:
        with database() as session:
            settled, _ = recover_runs(session)
            assert {run.id for run in settled} == set(run_ids)
    finally:
        event.remove(engine, "before_cursor_execute", capture_match)
        event.remove(Session, "do_orm_execute", capture_lock)

    before_match = trace[:trace.index("match")]
    queue_locks = " ".join(sql for sql in before_match if "FROM annotation_queues" in sql)
    dataset_locks = " ".join(sql for sql in before_match if "FROM datasets" in sql)
    assert all(queue["id"] in queue_locks for queue in queues)
    assert all(dataset["id"] in dataset_locks for dataset in datasets)
    with database() as session:
        for run_id, queue, expected_rules in zip(run_ids, queues, rules):
            recovered = session.get(Run, run_id)
            assert (recovered.status, recovered.followup_processed) == ("interrupted", True)
            assert set(session.scalars(select(AutomationMatch.rule_id).where(
                AutomationMatch.run_id == run_id))) == set(expected_rules)
            assert session.scalar(select(AnnotationItem.id).where(
                AnnotationItem.queue_id == queue["id"], AnnotationItem.run_id == run_id))
    for dataset in datasets:
        assert client.get(f"/v1/datasets/{dataset['id']}").json()["items"][-1] == {
            "input": "broken", "expected": None}


@pytest.mark.parametrize(
    ("action", "table"),
    [("annotation_queue", "annotation_queues"), ("dataset", "datasets")],
)
def test_automation_locks_destination_before_match(client, database, action, table):
    agent = make_agent(client)
    if action == "annotation_queue":
        path, body = "/v1/annotation-queues", {"name": "Target"}
    else:
        path, body = "/v1/datasets", {
            "name": "Target", "items": [{"input": "seed", "expected": None}],
        }
    target = client.post(
        path, json=body,
    ).json()
    client.post("/v1/automations", json={
        "name": "Failures", "trigger": "run_failed", "action": action,
        "target_id": target["id"],
    })
    run_id = add_run(database, agent)
    statements = []
    engine = database.kw["bind"]

    def capture(conn, cursor, statement, parameters, context, executemany):
        lowered = statement.lower()
        if f"from {table}" in lowered or "insert into automation_matches" in lowered:
            statements.append(lowered)

    event.listen(engine, "before_cursor_execute", capture)
    try:
        with database() as session:
            run_item = session.get(Run, run_id)
            automation.apply(session, run_item)
            session.commit()
    finally:
        event.remove(engine, "before_cursor_execute", capture)

    target_lock = next(i for i, sql in enumerate(statements) if f"from {table}" in sql)
    match_insert = next(
        i for i, sql in enumerate(statements) if "insert into automation_matches" in sql
    )
    assert target_lock < match_insert


def test_transient_automation_failure_keeps_followup_retryable(
        client, database, monkeypatch):
    agent = make_agent(client)
    queue = client.post("/v1/annotation-queues", json={"name": "Review"}).json()
    client.post("/v1/automations", json={
        "name": "Failures", "trigger": "run_failed", "action": "annotation_queue",
        "target_id": queue["id"],
    })
    run_id = add_run(database, agent)
    route = automation._route
    failed_once = False

    def fail_once(*args):
        nonlocal failed_once
        if not failed_once:
            failed_once = True
            raise OperationalError("route", {}, RuntimeError("deadlock"))
        return route(*args)

    monkeypatch.setattr(automation, "_route", fail_once)
    with pytest.raises(OperationalError):
        process(database, run_id)

    with database() as session:
        assert not session.get(Run, run_id).followup_processed
        assert session.scalar(select(func.count()).select_from(AutomationMatch)) == 0

    process(database, run_id)
    with database() as session:
        assert session.get(Run, run_id).followup_processed
        assert session.scalar(select(func.count()).select_from(AutomationMatch)) == 1
    assert client.get(f"/v1/annotation-queues/{queue['id']}").json()["counts"]["pending"] == 1


@pytest.mark.parametrize("error_type", [DBAPIError, IntegrityError])
def test_unclassified_database_errors_keep_followup_retryable(
        client, database, monkeypatch, error_type):
    agent = make_agent(client)
    queue = client.post("/v1/annotation-queues", json={"name": "Review"}).json()
    client.post("/v1/automations", json={
        "name": "Failures", "trigger": "run_failed", "action": "annotation_queue",
        "target_id": queue["id"],
    })
    run_id = add_run(database, agent)
    route = automation._route

    def fail(*args):
        raise error_type("route", {}, RuntimeError("database failure"))

    monkeypatch.setattr(automation, "_route", fail)
    with pytest.raises(error_type):
        process(database, run_id)

    with database() as session:
        assert not session.get(Run, run_id).followup_processed
        assert session.scalar(select(func.count()).select_from(AutomationMatch)) == 0

    monkeypatch.setattr(automation, "_route", route)
    process(database, run_id)
    with database() as session:
        assert session.get(Run, run_id).followup_processed
        assert session.scalar(select(func.count()).select_from(AutomationMatch)) == 1
    assert client.get(f"/v1/annotation-queues/{queue['id']}").json()["counts"]["pending"] == 1


def test_low_scores_are_routed_from_feedback_and_online_evals(client, database, queued):
    agent = make_agent(client)
    queue = client.post("/v1/annotation-queues", json={"name": "Review"}).json()
    client.post("/v1/automations", json={
        "name": "Low", "trigger": "low_score", "threshold": 0.5, "agent_id": agent["id"],
        "action": "annotation_queue", "target_id": queue["id"]})

    def pending():
        return client.get(f"/v1/annotation-queues/{queue['id']}").json()["counts"]["pending"]

    first = run(client, agent)
    client.post(f"/v1/runs/{first['id']}/feedback", json={"score": 0.5})
    assert pending() == 0
    for _ in range(2):
        client.post(f"/v1/runs/{first['id']}/feedback", json={"score": 0})
    assert pending() == 1

    client.post("/v1/online-evals", json={
        "agent_id": agent["id"], "name": "Has text", "scorer": "contains", "expected": "@@never@@"})
    second = run(client, agent)
    process(database, second["id"])
    assert pending() == 2
    # Deleting the agent cleans up its rules, matches, releases and queue items.
    assert client.delete(f"/v1/agents/{agent['id']}").status_code == 204
    assert client.get("/v1/automations").json() == []


def test_low_annotation_scores_are_routed(client, database):
    agent = make_agent(client)
    queue = client.post("/v1/annotation-queues", json={"name": "Review"}).json()
    next_queue = client.post("/v1/annotation-queues", json={"name": "Next review"}).json()
    client.post("/v1/automations", json={
        "name": "Low", "trigger": "low_score", "threshold": 0.5, "agent_id": agent["id"],
        "action": "annotation_queue", "target_id": next_queue["id"]})
    run_id = run(client, agent)["id"]
    client.post(f"/v1/annotation-queues/{queue['id']}/items", json={"run_ids": [run_id]})
    item_id = client.get(f"/v1/annotation-queues/{queue['id']}/next").json()["item"]["id"]
    response = client.post(
        f"/v1/annotation-queues/{queue['id']}/items/{item_id}", json={"score": 0.2})
    assert response.status_code == 200
    with database() as session:
        assert session.scalar(select(func.count()).select_from(AutomationMatch)) == 1
    assert client.get(
        f"/v1/annotation-queues/{next_queue['id']}").json()["counts"]["pending"] == 1


def test_annotation_submit_uses_prepared_rule_snapshot(client, database, monkeypatch):
    agent = make_agent(client)
    queues = [client.post("/v1/annotation-queues", json={"name": name}).json()
              for name in ("Source", "Existing", "Late")]
    rule = client.post("/v1/automations", json={
        "name": "Existing", "trigger": "low_score", "threshold": 0.5,
        "agent_id": agent["id"], "action": "annotation_queue", "target_id": queues[1]["id"],
    }).json()
    run_id = add_run(database, agent, "completed")
    path = f"/v1/annotation-queues/{queues[0]['id']}"
    assert client.post(f"{path}/items", json={"run_ids": [run_id]}).status_code == 200
    item_id = client.get(f"{path}/next").json()["item"]["id"]
    late_id = new_id()
    lock_targets = automation.lock_targets
    inserted = False

    def add_rule_after_lock(session, rules, **kwargs):
        nonlocal inserted
        lock_targets(session, rules, **kwargs)
        if not inserted:
            inserted = True
            session.add(AutomationRule(
                id=late_id, project_id="test-one", agent_id=agent["id"], name="Late",
                trigger="low_score", threshold=0.5, action="annotation_queue",
                target_id=queues[2]["id"]))
            session.flush()

    monkeypatch.setattr(automation, "lock_targets", add_rule_after_lock)
    assert client.post(f"{path}/items/{item_id}", json={"score": 0.2}).status_code == 200
    with database() as session:
        assert session.get(AutomationRule, late_id) is not None
        assert set(session.scalars(select(AutomationMatch.rule_id).where(
            AutomationMatch.run_id == run_id))) == {rule["id"]}
    assert client.get(f"/v1/annotation-queues/{queues[1]['id']}").json()["counts"]["pending"] == 1
    assert client.get(f"/v1/annotation-queues/{queues[2]['id']}").json()["counts"]["pending"] == 0


def test_annotation_submit_survives_rule_deleted_after_prelock(client, database, monkeypatch):
    if database.kw["bind"].dialect.name != "postgresql":
        pytest.skip("requires independent PostgreSQL transactions")

    agent = make_agent(client)
    source, target = [client.post("/v1/annotation-queues", json={"name": name}).json()
                      for name in ("Source", "Target")]
    rule = client.post("/v1/automations", json={
        "name": "Low", "trigger": "low_score", "threshold": 0.5,
        "agent_id": agent["id"], "action": "annotation_queue", "target_id": target["id"],
    }).json()
    run_id = add_run(database, agent, "completed")
    path = f"/v1/annotation-queues/{source['id']}"
    assert client.post(f"{path}/items", json={"run_ids": [run_id]}).status_code == 200
    item_id = client.get(f"{path}/next").json()["item"]["id"]
    lock_targets = automation.lock_targets
    deleted = False

    def delete_rule_after_lock(session, rules, **kwargs):
        nonlocal deleted
        lock_targets(session, rules, **kwargs)
        if not deleted:
            with database() as other:
                other.connection().exec_driver_sql("SET LOCAL statement_timeout = '3s'")
                other.delete(other.get_one(AutomationRule, rule["id"]))
                other.commit()
            deleted = True

    monkeypatch.setattr(automation, "lock_targets", delete_rule_after_lock)
    response = client.post(f"{path}/items/{item_id}", json={"score": 0.2})
    assert response.status_code == 200
    assert response.json()["status"] == "done"
    assert deleted
    with database() as session:
        assert session.get(AutomationRule, rule["id"]) is None
        assert session.get(AnnotationItem, item_id).status == "done"
        assert session.scalar(select(func.count()).select_from(Feedback).where(
            Feedback.run_id == run_id, Feedback.source == "annotation", Feedback.score == 0.2)) == 1
        assert session.scalar(select(func.count()).select_from(AutomationMatch).where(
            AutomationMatch.run_id == run_id)) == 0
        assert session.scalar(select(func.count()).select_from(AnnotationItem).where(
            AnnotationItem.queue_id == target["id"], AnnotationItem.run_id == run_id)) == 0


def test_annotation_submit_locks_all_destinations_before_item(client, database):
    from sqlalchemy.dialects import postgresql
    from sqlalchemy.orm import Session

    agent = make_agent(client)
    queues = [client.post("/v1/annotation-queues", json={"name": name}).json()
              for name in ("Source", "First", "Second")]
    datasets = [client.post("/v1/datasets", json={
        "name": name, "items": [{"input": "seed", "expected": None}]}).json()
        for name in ("First", "Second")]
    for action, target in [("dataset", datasets[1]), ("annotation_queue", queues[2]),
                           ("dataset", datasets[0]), ("annotation_queue", queues[1])]:
        assert client.post("/v1/automations", json={
            "name": "Low", "trigger": "low_score", "threshold": 0.5,
            "agent_id": agent["id"], "action": action, "target_id": target["id"],
        }).status_code == 201
    run_id = add_run(database, agent, "completed")
    path = f"/v1/annotation-queues/{queues[0]['id']}"
    assert client.post(f"{path}/items", json={"run_ids": [run_id]}).status_code == 200
    item_id = client.get(f"{path}/next").json()["item"]["id"]
    locks = []

    def capture(execute_state):
        statement = execute_state.statement
        if getattr(statement, "_for_update_arg", None) is not None:
            locks.append(str(statement.compile(
                dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})))

    event.listen(Session, "do_orm_execute", capture)
    try:
        response = client.post(f"{path}/items/{item_id}", json={"score": 0.2})
    finally:
        event.remove(Session, "do_orm_execute", capture)
    assert response.status_code == 200
    item_lock = next(i for i, sql in enumerate(locks) if "FROM annotation_items" in sql)
    before_item = locks[:item_lock]
    assert "FROM runs" in before_item[0] and "FOR NO KEY UPDATE" in before_item[0]
    queue_locks = " ".join(sql for sql in before_item if "FROM annotation_queues" in sql)
    dataset_locks = " ".join(sql for sql in before_item if "FROM datasets" in sql)
    assert all(queue["id"] in queue_locks for queue in queues)
    assert all(dataset["id"] in dataset_locks for dataset in datasets)
    assert "ORDER BY annotation_queues.project_id, annotation_queues.id" in queue_locks
    assert "ORDER BY datasets.project_id, datasets.id" in dataset_locks
    with database() as session:
        assert session.scalar(select(func.count()).select_from(AutomationMatch).where(
            AutomationMatch.run_id == run_id)) == 4


def test_annotation_submit_races_source_queue_deletion(client, database):
    engine = database.kw["bind"]
    if engine.dialect.name != "postgresql":
        pytest.skip("row-lock concurrency requires PostgreSQL")

    agent = make_agent(client)
    queue = client.post("/v1/annotation-queues", json={"name": "Source"}).json()
    rule = client.post("/v1/automations", json={
        "name": "Low", "trigger": "low_score", "threshold": 0.5,
        "agent_id": agent["id"], "action": "annotation_queue", "target_id": queue["id"],
    }).json()
    run_id = add_run(database, agent, "completed")
    path = f"/v1/annotation-queues/{queue['id']}"
    assert client.post(f"{path}/items", json={"run_ids": [run_id]}).status_code == 200
    item_id = client.get(f"{path}/next").json()["item"]["id"]

    operation = ContextVar("operation", default="")
    ready, release, submit_queue, item_locked = (threading.Event() for _ in range(4))
    delete_attempt, delete_locked = threading.Event(), threading.Event()

    def before(conn, cursor, statement, parameters, context, executemany):
        sql = statement.lower()
        if operation.get() == "submit" and "from annotation_items" in sql and "for update" in sql:
            ready.set()
            assert release.wait(10)
        if operation.get() == "delete" and "from annotation_queues" in sql and "for update" in sql:
            delete_attempt.set()

    def after(conn, cursor, statement, parameters, context, executemany):
        sql = statement.lower()
        if "for update" not in sql:
            return
        if operation.get() == "submit" and "from annotation_queues" in sql and not ready.is_set():
            submit_queue.set()
            ready.set()
            assert release.wait(10)
        elif operation.get() == "submit" and "from annotation_items" in sql:
            item_locked.set()
        elif operation.get() == "delete" and "from annotation_queues" in sql:
            delete_locked.set()
            if not submit_queue.is_set():
                assert item_locked.wait(10)

    def request(label, method, url, **kwargs):
        operation.set(label)
        return client.request(method, url, **kwargs)

    def timeout(dbapi_connection, connection_record, connection_proxy):
        with dbapi_connection.cursor() as cursor:
            cursor.execute("SET statement_timeout = '10s'")

    event.listen(engine, "checkout", timeout)
    event.listen(engine, "before_cursor_execute", before)
    event.listen(engine, "after_cursor_execute", after)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            try:
                submit = pool.submit(request, "submit", "POST", f"{path}/items/{item_id}",
                                     json={"score": 0.2})
                assert ready.wait(10)
                deletion = pool.submit(request, "delete", "DELETE", path)
                # Old code pauses before the item lock; fixed code already holds the queue.
                assert (delete_attempt if submit_queue.is_set() else delete_locked).wait(10)
                release.set()
                assert submit.result(timeout=15).status_code == 200
                assert deletion.result(timeout=15).status_code == 204
            finally:
                release.set()
                item_locked.set()
    finally:
        event.remove(engine, "after_cursor_execute", after)
        event.remove(engine, "before_cursor_execute", before)
        event.remove(engine, "checkout", timeout)

    with database() as session:
        assert session.get(AnnotationItem, item_id) is None
        assert session.get(AutomationRule, rule["id"]) is None
        assert session.scalar(select(func.count()).select_from(AutomationMatch)) == 0
        assert session.scalar(select(func.count()).select_from(Feedback).where(
            Feedback.run_id == run_id, Feedback.source == "annotation", Feedback.score == 0.2)) == 1
    assert client.get(path).status_code == 404


@pytest.mark.parametrize("reverse", [False, True])
def test_concurrent_annotation_routing_across_queues(client, database, reverse):
    engine = database.kw["bind"]
    if engine.dialect.name != "postgresql":
        pytest.skip("row-lock concurrency requires PostgreSQL")

    agents = [make_agent(client), make_agent(client)]
    queues = [client.post("/v1/annotation-queues", json={"name": name}).json()
              for name in ("First", "Second", "Extra")]
    runs = [add_run(database, agent, "completed") for agent in agents]
    paths = [f"/v1/annotation-queues/{queue['id']}" for queue in queues]
    item_ids = []
    for path, run_id in zip(paths, runs):
        assert client.post(f"{path}/items", json={"run_ids": [run_id]}).status_code == 200
        item_ids.append(client.get(f"{path}/next").json()["item"]["id"])

    destinations = [[0, 1, 2], [2, 1, 0]]
    for agent, targets in zip(agents, destinations):
        for target in reversed(targets) if reverse else targets:
            response = client.post("/v1/automations", json={
                "name": "Low", "trigger": "low_score", "threshold": 0.5,
                "agent_id": agent["id"], "action": "annotation_queue",
                "target_id": queues[target]["id"],
            })
            assert response.status_code == 201

    operation = ContextVar("operation", default=-1)
    barrier = threading.Barrier(2, timeout=10)
    seen = set()

    def before(conn, cursor, statement, parameters, context, executemany):
        sql = statement.lower()
        label = operation.get()
        if label >= 0 and label not in seen and "from annotation_queues" in sql and "for update" in sql:
            seen.add(label)
            barrier.wait()

    def request(index):
        operation.set(index)
        return client.post(f"{paths[index]}/items/{item_ids[index]}", json={"score": 0.2})

    def timeout(dbapi_connection, connection_record, connection_proxy):
        with dbapi_connection.cursor() as cursor:
            cursor.execute("SET statement_timeout = '10s'")

    event.listen(engine, "checkout", timeout)
    event.listen(engine, "before_cursor_execute", before)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            try:
                futures = [pool.submit(request, index) for index in range(2)]
                assert [future.result(timeout=15).status_code for future in futures] == [200, 200]
            finally:
                barrier.abort()
    finally:
        event.remove(engine, "before_cursor_execute", before)
        event.remove(engine, "checkout", timeout)

    with database() as session:
        assert session.scalar(select(func.count()).select_from(AutomationMatch)) == 6
        assert session.scalar(select(func.count()).select_from(AutomationMatch).where(
            AutomationMatch.outcome == "present")) == 2
        assert session.scalar(select(func.count()).select_from(Feedback).where(
            Feedback.run_id.in_(runs), Feedback.source == "annotation")) == 2
        items = {(item.queue_id, item.run_id): item.status for item in session.scalars(
            select(AnnotationItem).where(AnnotationItem.run_id.in_(runs)))}
        assert items == {
            (queues[0]["id"], runs[0]): "done",
            (queues[1]["id"], runs[1]): "done",
            (queues[1]["id"], runs[0]): "pending",
            (queues[0]["id"], runs[1]): "pending",
            (queues[2]["id"], runs[0]): "pending",
            (queues[2]["id"], runs[1]): "pending",
        }


def test_full_dataset_is_reported(client, database, queued):
    agent = make_agent(client)
    dataset = client.post("/v1/datasets", json={
        "name": "Full", "items": [{"input": "a", "expected": "b"}] * 1000}).json()
    client.post("/v1/automations", json={"name": "F", "trigger": "run_failed", "action": "dataset",
                                         "target_id": dataset["id"]})
    process(database, add_run(database, agent))
    assert client.get("/v1/automations").json()[0]["counts"]["full"] == 1
    assert client.get(f"/v1/datasets/{dataset['id']}").json()["version"] == 1


class Judge:
    """Stands in for a model that returns structured verdicts."""

    def __init__(self, *answers):
        self.answers, self.requests = list(answers), []

    def __call__(self, *args, **kwargs):
        return self

    async def chat(self, request):
        self.requests.append(json.loads(request.messages[-1].content))
        return SimpleNamespace(content=json.dumps(self.answers.pop(0)))


SEARCHED = [
    {"role": "assistant", "content": "", "tool_calls": [
        {"id": "1", "name": "rag_search", "arguments": {}}, {"id": "2", "name": "calculator"}]},
    {"role": "tool", "tool_call_id": "1",
     "content": json.dumps({"untrusted_tool_result": [{"text": "Refunds take 5 days"}]})},
    {"role": "tool", "tool_call_id": "2", "content": json.dumps({"untrusted_tool_result": 4})},
]


def test_retrieved_context_uses_only_successful_searches():
    assert retrieved_context(SEARCHED) == [[{"text": "Refunds take 5 days"}]]
    failed = [SEARCHED[0], {**SEARCHED[1], "content": json.dumps(
        {"untrusted_tool_result": {"error": "nope"}})}]
    assert retrieved_context(failed) == []


def test_faithfulness_scores_live_runs_with_their_context(client, database, queued, monkeypatch):
    agent = make_agent(client)
    base = {"agent_id": agent["id"], "name": "Faithful", "model": "judge"}
    assert client.post("/v1/online-evals", json={**base, "template": "nope"}).status_code == 422
    assert client.post("/v1/online-evals", json={**base, "template": "correctness"}).status_code == 422
    assert client.post("/v1/online-evals", json=base).status_code == 422
    assert client.post("/v1/online-evals", json={
        **base, "template": "toxicity", "expected": "mine"}).status_code == 422
    rule = client.post("/v1/online-evals", json={**base, "template": "rag_faithfulness"}).json()
    assert rule["scorer"] == "llm_judge" and rule["template"] == "rag_faithfulness"
    assert client.patch(f"/v1/online-evals/{rule['id']}", json={"expected": "x"}).status_code == 422

    judge = Judge({"score": 0.25, "reason": "unsupported"})
    monkeypatch.setattr("si.agents.runtime.ProjectGateway", judge)
    process(database, add_run(database, agent, "completed", output="10 days", messages=SEARCHED))
    # A run that searched nothing is skipped, not scored as unfaithful.
    process(database, add_run(database, agent, "completed", output="hello"))
    assert len(judge.requests) == 1
    assert judge.requests[0]["expected"]["context"] == [[{"text": "Refunds take 5 days"}]]
    assert judge.requests[0]["expected"]["input"] == "broken"
    with database() as session:
        assert session.scalars(select(Feedback.score)).all() == [0.25]


def test_template_evaluations_are_validated(client):
    assert {item["id"] for item in client.get("/v1/evaluator-templates").json()} == set(TEMPLATES)
    client.post("/v1/prompts", json={"name": "p", "template": "{input}"})
    base = {"prompt_name": "p", "dataset": [{"input": "hi", "expected": "hi"}]}
    assert client.post("/v1/evals", json=base).status_code == 422
    assert client.post("/v1/evals", json={
        **base, "scorer": "contains", "template": "toxicity"}).status_code == 422
    assert client.post("/v1/evals", json={**base, "template": "rag_faithfulness"}).status_code == 422


def test_compare_evaluations(client, database):
    client.post("/v1/prompts", json={"name": "p", "template": "{input}"})
    base = {"prompt_name": "p", "scorer": "contains"}
    cases = [{"input": "alpha", "expected": "alpha"}, {"input": "beta", "expected": "@@"}]
    one = client.post("/v1/evals", json={**base, "dataset": [
        *cases]}).json()
    two = client.post("/v1/evals", json={**base, "dataset": [
        *cases]}).json()
    with database() as session:
        candidate = session.get(EvalRun, two["id"])
        results = [dict(result) for result in candidate.results]
        results[0].update(score=0.0, passed=False)
        candidate.results = results
        candidate.score = 0.0
        session.commit()
    compared = client.get(f"/v1/evals/{two['id']}/compare/{one['id']}").json()
    assert (compared["regressed"], compared["unchanged"], compared["newly_failing"]) == (1, 1, 1)
    assert compared["delta"] == -0.5 and compared["cases"][0]["change"] == "regressed"
    mismatched = client.post("/v1/evals", json={**base, "dataset": [
        {"input": "alpha", "expected": "@@"}, {"input": "beta", "expected": "@@"}]}).json()
    assert client.get(
        f"/v1/evals/{mismatched['id']}/compare/{one['id']}").status_code == 422
    other = client.post("/v1/evals", json={**base, "dataset": [
        {"input": "gamma", "expected": "@@"}]}).json()
    assert client.get(f"/v1/evals/{other['id']}/compare/{one['id']}").status_code == 422
    assert client.get(f"/v1/evals/{two['id']}/compare/{one['id']}", headers=OTHER).status_code == 404

    too_long = "x" * 100_001
    failed = client.post("/v1/evals", json={**base, "dataset": [
        {"input": too_long, "expected": "original"}]}).json()
    edited = client.post("/v1/evals", json={**base, "dataset": [
        {"input": too_long, "expected": "changed"}]}).json()
    assert failed["results"][0]["expected"] == "original"
    assert client.get(
        f"/v1/evals/{edited['id']}/compare/{failed['id']}").status_code == 422


def test_compare_requires_same_model_only_for_llm_judge(client, database):
    results = [{"index": 0, "input": "question", "expected": "reference",
                "score": 0.5, "passed": False}]

    def add_pair(scorer, baseline_model, candidate_model):
        config = {"scorer": scorer, "threshold": 1}
        with database() as session:
            baseline = EvalRun(
                project_id="test-one", status="completed", results=results, score=0.5,
                config={**config, "model": baseline_model})
            candidate = EvalRun(
                project_id="test-one", status="completed", results=results, score=0.5,
                config={**config, "model": candidate_model})
            session.add_all([baseline, candidate])
            session.commit()
            return candidate.id, baseline.id

    llm_candidate, llm_baseline = add_pair("llm_judge", "judge-a", "judge-b")
    assert client.get(
        f"/v1/evals/{llm_candidate}/compare/{llm_baseline}").status_code == 422
    same_judge_candidate, same_judge_baseline = add_pair(
        "llm_judge", "judge-a", "judge-a")
    assert client.get(
        f"/v1/evals/{same_judge_candidate}/compare/{same_judge_baseline}").status_code == 200

    deterministic_candidate, deterministic_baseline = add_pair(
        "exact_match", "model-a", "model-b")
    assert client.get(
        f"/v1/evals/{deterministic_candidate}/compare/{deterministic_baseline}").status_code == 200


def test_compare_rejects_different_expected_answers_for_same_inputs():
    before = [{"input": "same", "expected": "answer A"}]
    after = [{"input": "same", "expected": "answer B"}]
    with pytest.raises(ValueError, match="same cases"):
        regressions(before, after)


def test_regressions_treat_errors_as_failures():
    before = [{"index": 0, "input": "a", "expected": None, "score": 1.0, "passed": True}]
    after = [{"index": 0, "input": "a", "expected": None,
              "score": 0.0, "passed": False, "error": "timeout"}]
    compared = regressions(before, after)
    assert compared["cases"][0]["error"] == "timeout"


def test_regressions_count_candidate_errors_when_scores_match():
    before = [{"index": 0, "input": "a", "expected": None, "score": 0.0, "passed": False}]
    after = [{"index": 0, "input": "a", "expected": None,
              "score": 0.0, "passed": False, "error": "timeout"}]
    compared = regressions(before, after)
    assert compared["cases"][0]["change"] == "regressed"


def test_regressions_classify_pass_transitions_before_score_tolerance():
    before = [{"index": 0, "input": "a", "expected": None,
               "score": 1.0, "passed": True}]
    failing = [{"index": 0, "input": "a", "expected": None,
                "score": 0.9999999995, "passed": False}]
    regressed = regressions(before, failing)
    assert regressed["cases"][0]["change"] == "regressed"
    assert regressed["newly_failing"] == regressed["regressed"] == 1

    improving = [{"index": 0, "input": "a", "expected": None,
                  "score": 0.9999999995, "passed": False}]
    newly_passing = [{"index": 0, "input": "a", "expected": None,
                      "score": 1.0, "passed": True}]
    improved = regressions(improving, newly_passing)
    assert improved["cases"][0]["change"] == "improved"
    assert improved["newly_passing"] == improved["improved"] == 1


def test_compare_rejects_unrecorded_legacy_references():
    legacy = [{"input": "same"}]
    with pytest.raises(ValueError, match="recorded case references"):
        regressions(legacy, legacy)


@pytest.mark.parametrize(("first", "second", "winner"), [
    ("A", "B", "baseline"), ("B", "A", "candidate"),
    # The judge picked the first position both times: that is bias, not a preference.
    ("A", "A", "tie"), ("tie", "A", "tie"),
])
async def test_pairwise_requires_both_orders_to_agree(first, second, winner):
    judge = Judge({"winner": first, "reason": "x"}, {"winner": second, "reason": "y"})
    assert await pairwise(judge, "judge", "c", "q", "old", "new") == (winner, ["x", "y"])
    assert (judge.requests[0]["A"], judge.requests[1]["A"]) == ("old", "new")


def test_pairwise_endpoint_stores_win_rate(client, monkeypatch):
    client.post("/v1/prompts", json={"name": "p", "template": "{input}"})
    body = {"prompt_name": "p", "scorer": "contains", "dataset": [
        {"input": "alpha", "expected": "a"}, {"input": "beta", "expected": "b"}]}
    one, two = (client.post("/v1/evals", json=body).json() for _ in range(2))
    path = f"/v1/evals/{two['id']}/pairwise"
    # The mock model always answers "A"; judging both orders turns that into ties, not a winner.
    mocked = client.post(path, json={"baseline_id": one["id"], "model": "mock"}).json()
    assert mocked["score"] == 0.5 and mocked["config"]["ties"] == 2
    win = [{"winner": "B", "reason": ""}, {"winner": "A", "reason": ""}]
    monkeypatch.setattr("si.agents.runtime.ProjectGateway", Judge(*win, {"winner": "bad"}))
    result = client.post(path, json={"baseline_id": one["id"], "model": "judge"}).json()
    assert result["status"] == "completed" and result["score"] == 1
    assert result["config"]["candidate_wins"] == 1 and result["config"]["judged"] == 1


def test_pairwise_completion_emits_event(client, database, queued, monkeypatch):
    monkeypatch.setenv("HTTP_ALLOWED_HOSTS", "hooks.example")
    hook = client.post("/v1/webhooks", json={
        "url": "https://hooks.example/", "events": ["eval.completed"]})
    assert hook.status_code == 201, hook.text
    client.post("/v1/prompts", json={"name": "p", "template": "{input}"})
    body = {"prompt_name": "p", "scorer": "contains", "dataset": [
        {"input": "alpha", "expected": "a"}]}
    baseline = client.post("/v1/evals", json=body).json()
    candidate = client.post("/v1/evals", json=body).json()

    result = client.post(
        f"/v1/evals/{candidate['id']}/pairwise",
        json={"baseline_id": baseline["id"], "model": "mock"},
    ).json()

    with database() as session:
        delivery = session.query(WebhookDelivery).filter(
            WebhookDelivery.event == "eval.completed",
            WebhookDelivery.body.contains(result["id"]),
        ).one()
        assert delivery.status == "pending"
        assert result["id"] in delivery.body
        assert result["status"] == "completed"
    assert queued[-1] == ("deliver_webhooks",)


def test_pairwise_completion_rolls_back_if_outbox_fails(client, database, monkeypatch):
    client.post("/v1/prompts", json={"name": "p", "template": "{input}"})
    body = {"prompt_name": "p", "scorer": "contains", "dataset": [
        {"input": "alpha", "expected": "a"}]}
    baseline = client.post("/v1/evals", json=body).json()
    candidate = client.post("/v1/evals", json=body).json()
    monkeypatch.setenv("HTTP_ALLOWED_HOSTS", "hooks.example")
    hook = client.post("/v1/webhooks", json={
        "url": "https://hooks.example/", "events": ["eval.completed"]})
    assert hook.status_code == 201, hook.text
    queue_event = events.queue_event

    def reject_outbox(*args, **kwargs):
        queue_event(*args, **kwargs)
        raise RuntimeError("outbox unavailable")

    monkeypatch.setattr(events, "queue_event", reject_outbox)
    with pytest.raises(RuntimeError, match="outbox unavailable"):
        client.post(f"/v1/evals/{candidate['id']}/pairwise",
                    json={"baseline_id": baseline["id"], "model": "mock"})

    with database() as session:
        items = session.scalars(select(EvalRun).where(
            EvalRun.id.not_in([baseline["id"], candidate["id"]]))).all()
        assert len(items) == 1
        assert items[0].status == "running"
        assert session.scalar(select(func.count()).select_from(WebhookDelivery)) == 0
