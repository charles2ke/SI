import asyncio
import base64
import json
import time
from dataclasses import replace
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

import httpx2
import pytest
from sqlalchemy import func, select

from si import events, otel, sso
from si.config import settings
from si.db import (
    AlertRule,
    AnnotationItem,
    APIKey,
    Feedback,
    OnlineEvalClaim,
    OnlineEvalRule,
    Run,
    Span,
    Webhook,
    WebhookDelivery,
    now,
)
from si.retention import _purge_runs

VIEWER = {"x-api-key": "viewer"}
OTHER = {"x-api-key": "other"}
DEVELOPER = {"x-api-key": "developer"}


@pytest.fixture
def queued(monkeypatch):
    jobs = []

    async def enqueue(name, *args):
        jobs.append((name, *args))

    monkeypatch.setattr(events, "enqueue", enqueue)
    return jobs


@pytest.fixture
def deliveries(monkeypatch):
    sent = []

    async def fetch(url, **kwargs):
        sent.append({"url": url, **kwargs})
        kwargs["response_status"].append(204 if "large" in url else 200)
        if "large" in url:
            raise ValueError("Response exceeds byte limit")
        if "fail" in url:
            raise httpx2.HTTPStatusError(
                "boom", request=httpx2.Request("POST", url),
                response=httpx2.Response(500, request=httpx2.Request("POST", url)))
        return {}

    monkeypatch.setattr(events, "safe_fetch", fetch)
    monkeypatch.setenv("HTTP_ALLOWED_HOSTS", "hooks.example,fail.example,large.example")
    return sent


def send_due(database):
    """Do what the worker's delivery job does."""
    return asyncio.run(events.deliver_due(database))


def run_once(client, agent=None, text="hi"):
    agent = agent or client.post("/v1/agents", json={"name": "Platform"}).json()
    run = client.post(f"/v1/agents/{agent['id']}/runs", json={"input": text, "background": False})
    assert run.status_code == 201, run.text
    return agent, run.json()


def test_annotation_queue_review_flow(client, database):
    agent, first = run_once(client)
    _, second = run_once(client, agent, "bye")
    assert client.post("/v1/annotation-queues", json={"name": "Q"}, headers=VIEWER).status_code == 403
    queue = client.post("/v1/annotation-queues", json={"name": "Review", "description": "Daily"})
    assert queue.status_code == 201, queue.text
    queue = queue.json()
    items = f"/v1/annotation-queues/{queue['id']}/items"
    assert client.post(items, json={"run_ids": ["missing"]}).status_code == 404
    assert client.post(items, json={"run_ids": [first["id"]]}, headers=OTHER).status_code == 404
    added = client.post(items, json={"run_ids": [first["id"], second["id"], first["id"]]}).json()
    assert added == {"added": 2, "skipped": 0}
    assert client.post(items, json={"run_ids": [first["id"]]}).json() == {"added": 0, "skipped": 1}
    listed = client.get("/v1/annotation-queues").json()
    assert listed[0]["counts"] == {"pending": 2, "done": 0, "skipped": 0}
    assert client.get("/v1/annotation-queues", headers=OTHER).json() == []

    nxt = client.get(f"/v1/annotation-queues/{queue['id']}/next").json()
    assert nxt["pending"] == 2 and nxt["item"]["run"]["input"] == "hi"
    item_id = nxt["item"]["id"]
    assert client.post(f"{items}/{item_id}", json={}).status_code == 422
    assert client.post(f"{items}/{item_id}", json={"score": 1}, headers=OTHER).status_code == 404
    done = client.post(f"{items}/{item_id}", json={"score": 0.8, "comment": "Fine"})
    assert done.status_code == 200 and done.json()["status"] == "done"
    assert client.post(f"{items}/{item_id}", json={"score": 1}).status_code == 409
    feedback = client.get(f"/v1/runs/{first['id']}/feedback").json()
    assert [(item["score"], item["source"]) for item in feedback] == [(0.8, "annotation")]

    nxt = client.get(f"/v1/annotation-queues/{queue['id']}/next").json()
    assert nxt["item"]["run"]["input"] == "bye"
    skipped = client.post(f"{items}/{nxt['item']['id']}", json={"skip": True})
    assert skipped.json()["status"] == "skipped" and skipped.json()["score"] is None
    assert client.get(f"/v1/runs/{second['id']}/feedback").json() == []
    assert client.get(f"/v1/annotation-queues/{queue['id']}/next").json() == {"item": None, "pending": 0}
    assert [item["status"] for item in client.get(items, params={"status": "done"}).json()] == ["done"]
    assert client.get(f"/v1/annotation-queues/{queue['id']}").json()["counts"] == {
        "pending": 0, "done": 1, "skipped": 1}

    # Deleting the agent removes its runs' queue items.
    assert client.delete(f"/v1/agents/{agent['id']}").status_code == 204
    with database() as session:
        assert session.scalar(select(func.count()).select_from(AnnotationItem)) == 0
    assert client.delete(f"/v1/annotation-queues/{queue['id']}").status_code == 204
    assert client.get(f"/v1/annotation-queues/{queue['id']}").status_code == 404


def test_dataset_versions_snapshot_restore_and_pin_evals(client):
    client.post("/v1/prompts", json={"name": "echo", "template": "{input}"})
    created = client.post("/v1/datasets", json={"name": "V", "items": [{"input": "a", "expected": "a"}]})
    dataset = created.json()
    assert dataset["version"] == 1
    path = f"/v1/datasets/{dataset['id']}"
    client.patch(path, json={"items": [{"input": "b", "expected": "b"}]})
    appended = client.post(f"{path}/items", json={"items": [{"input": "c", "expected": "c"}]}).json()
    assert appended["version"] == 3
    # Renaming does not create a version.
    assert client.patch(path, json={"name": "Renamed"}).json()["version"] == 3
    versions = client.get(f"{path}/versions").json()
    assert [(item["version"], item["item_count"]) for item in versions] == [(3, 2), (2, 1), (1, 1)]
    assert client.get(f"{path}/versions/1").json()["items"][0]["input"] == "a"
    assert client.get(f"{path}/versions/9").status_code == 404
    assert client.get(f"{path}/versions", headers=OTHER).status_code == 404
    assert client.post(f"{path}/versions/1/restore", headers=VIEWER).status_code == 403

    pinned = client.post("/v1/evals", json={"dataset_id": dataset["id"], "dataset_version": 1,
                                            "prompt_name": "echo", "scorer": "exact_match"})
    assert pinned.status_code == 201, pinned.text
    assert [row["input"] for row in pinned.json()["results"]] == ["a"]
    assert pinned.json()["config"]["dataset_version"] == 1
    assert client.post("/v1/evals", json={"dataset_id": dataset["id"], "dataset_version": 9,
                                          "prompt_name": "echo", "scorer": "exact_match"}).status_code == 404
    assert client.post("/v1/evals", json={"dataset": [{"input": "x"}], "dataset_version": 1,
                                          "prompt_name": "echo", "scorer": "exact_match"}).status_code == 422

    restored = client.post(f"{path}/versions/1/restore").json()
    assert restored["version"] == 4
    assert client.get(path).json()["items"][0]["input"] == "a"
    assert client.delete(path).status_code == 204
    assert client.get(f"{path}/versions").status_code == 404


def test_prompt_experiments_assign_deterministically(client):
    client.post("/v1/prompts", json={"name": "greet", "template": "Hi {name}"})
    client.post("/v1/prompts", json={"name": "greet", "template": "Hello {name}"})
    variants = [{"name": "control", "ref": "1", "weight": 1}, {"name": "treatment", "ref": "latest", "weight": 1}]
    body = {"name": "Greeting", "prompt_name": "greet", "variants": variants}
    assert client.post("/v1/experiments", json=body, headers=VIEWER).status_code == 403
    duplicate = {**body, "variants": [variants[0], {**variants[1], "name": "control"}]}
    assert client.post("/v1/experiments", json=duplicate).status_code == 422
    missing = {**body, "variants": [variants[0], {**variants[1], "ref": "staging"}]}
    assert client.post("/v1/experiments", json=missing).status_code == 404
    assert client.post("/v1/experiments", json={**body, "variants": variants[:1]}).status_code == 422
    experiment = client.post("/v1/experiments", json=body)
    assert experiment.status_code == 201, experiment.text
    experiment = experiment.json()
    assert [item["id"] for item in client.get("/v1/experiments").json()] == [experiment["id"]]
    assert client.get(f"/v1/experiments/{experiment['id']}").json()["variants"] == experiment["variants"]
    render = f"/v1/experiments/{experiment['id']}/render"

    seen = {}
    for subject in (f"user-{index}" for index in range(16)):
        first = client.post(render, json={"subject": subject, "variables": {"name": "Ada"}}).json()
        again = client.post(render, json={"subject": subject, "variables": {"name": "Ada"}}).json()
        assert (first["variant"], first["exposure_id"]) == (again["variant"], again["exposure_id"])
        assert first["rendered"] == ("Hi Ada" if first["variant"] == "control" else "Hello Ada")
        seen[subject] = first
    assert {item["variant"] for item in seen.values()} == {"control", "treatment"}
    for item in seen.values():
        outcome = f"/v1/experiments/{experiment['id']}/exposures/{item['exposure_id']}/outcome"
        score = 1 if item["variant"] == "treatment" else 0
        assert client.post(outcome, json={"score": score}).status_code == 200
    assert client.post(f"/v1/experiments/{experiment['id']}/exposures/missing/outcome",
                       json={"score": 1}).status_code == 404

    results = client.get(f"/v1/experiments/{experiment['id']}/results").json()
    by_name = {item["name"]: item for item in results["variants"]}
    assert sum(item["exposures"] for item in by_name.values()) == 16
    assert by_name["treatment"]["average_score"] == 1 and by_name["control"]["average_score"] == 0
    # Sixteen subjects are too few, however large the difference.
    assert results["significance"]["status"] == "insufficient_data"
    assert results["significance"]["winner"] is None
    assert "Welch" in results["significance"]["method"]
    assert client.get(f"/v1/experiments/{experiment['id']}/results", headers=OTHER).status_code == 404

    assert client.patch(f"/v1/experiments/{experiment['id']}", json={"status": "stopped"}).json()["status"] == "stopped"
    assert client.post(render, json={"subject": "late", "variables": {}}).status_code == 409
    assert client.delete(f"/v1/experiments/{experiment['id']}").status_code == 204
    assert client.get("/v1/experiments").json() == []


def test_online_evaluation_scores_live_runs(client, database, queued):
    agent, _ = run_once(client)
    assert queued == []  # Nothing follows a run until a rule or webhook exists.
    rules = "/v1/online-evals"
    base = {"agent_id": agent["id"], "name": "Mentions hi", "scorer": "contains", "expected": "hi"}
    assert client.post(rules, json=base, headers=VIEWER).status_code == 403
    assert client.post(rules, json={**base, "agent_id": "missing"}).status_code == 404
    assert client.post(rules, json={**base, "expected": None}).status_code == 422
    assert client.post(rules, json={**base, "scorer": "regex", "expected": 5}).status_code == 422
    assert client.post(rules, json={**base, "scorer": "json_schema",
                                    "expected": {"type": "nope"}}).status_code == 422
    assert client.post(rules, json={**base, "sample_rate": 2}).status_code == 422
    rule = client.post(rules, json=base)
    assert rule.status_code == 201, rule.text
    rule = rule.json()
    client.post(rules, json={**base, "name": "Never", "sample_rate": 0})

    _, run = run_once(client, agent, "hi there")
    assert queued == [("process_run", run["id"])]
    with database() as session:
        asyncio.run(events.process_run(session, run["id"]))
        asyncio.run(events.process_run(session, run["id"]))  # Re-delivery scores once.
        stored = session.scalars(select(Feedback)).all()
    assert [(item.source, item.comment) for item in stored] == [(f"online:{rule['id']}", "Mentions hi")]
    expected = 1.0 if "hi" in (run["output"] or "") else 0.0
    assert stored[0].score == expected

    listed = {item["name"]: item for item in client.get(rules, params={"agent_id": agent["id"]}).json()}
    assert listed["Mentions hi"]["scored"] == 1 and listed["Never"]["scored"] == 0
    results = client.get(f"{rules}/{rule['id']}/results").json()
    assert [item["source"] for item in results] == [f"online:{rule['id']}"]
    assert client.get(f"{rules}/{rule['id']}/results", headers=OTHER).status_code == 404
    assert client.patch(f"{rules}/{rule['id']}", json={"enabled": False}).json()["enabled"] is False
    assert client.patch(f"{rules}/{rule['id']}", json={"enabled": None}).status_code == 422
    assert client.delete(f"{rules}/{rule['id']}").status_code == 204

    assert client.delete(f"/v1/agents/{agent['id']}").status_code == 204
    with database() as session:
        assert session.scalar(select(func.count()).select_from(OnlineEvalRule)) == 0


def test_online_evaluation_followup_is_retained_when_enqueue_fails(client, database, monkeypatch):
    agent = client.post("/v1/agents", json={"name": "Score"}).json()
    client.post("/v1/online-evals", json={
        "agent_id": agent["id"], "name": "Score", "scorer": "contains", "expected": "yes"})
    with database() as session:
        run = Run(project_id="test-one", agent_id=agent["id"], input="hello",
                  status="completed", output="done")
        session.add(run)
        session.commit()
        run_id = run.id

    async def unavailable(*args):
        raise OSError("Redis is unavailable")

    monkeypatch.setattr(events, "enqueue", unavailable)
    with database() as session:
        asyncio.run(events.run_finished(session, session.get(Run, run_id)))
        stored = session.get(Run, run_id)
        assert stored.followup_processed is False
        assert stored.followup_attempted_at is not None
        assert session.scalar(select(func.count()).select_from(WebhookDelivery)) == 0


def test_process_run_waits_for_an_overlapping_online_evaluation(client, database, monkeypatch):
    agent, run = run_once(client)
    rule = client.post("/v1/online-evals", json={
        "agent_id": agent["id"], "name": "Score", "scorer": "contains", "expected": "yes"
    }).json()
    client.post("/v1/webhooks", json={
        "url": "https://hooks.example/si", "events": ["run.completed"]})
    with database() as session:
        session.add(OnlineEvalClaim(rule_id=rule["id"], run_id=run["id"], token="other"))
        session.commit()

    async def skipped(session, result, redis=None, *, progress=None):
        return []

    monkeypatch.setattr(events, "online_evaluate", skipped)
    with database() as session:
        asyncio.run(events.process_run(session, run["id"]))
        assert session.scalar(select(func.count()).select_from(WebhookDelivery)) == 0


def test_online_sampling_is_deterministic():
    decisions = [events.sampled("rule", f"run-{index}", 0.3) for index in range(2000)]
    assert decisions == [events.sampled("rule", f"run-{index}", 0.3) for index in range(2000)]
    assert 0.25 < sum(decisions) / len(decisions) < 0.35
    assert not any(events.sampled("rule", f"run-{index}", 0) for index in range(100))
    assert all(events.sampled("rule", f"run-{index}", 1) for index in range(100))


def test_webhooks_are_admin_only_signed_and_delivered(
        client, database, deliveries, queued, monkeypatch):
    assert client.get("/v1/webhooks", headers=DEVELOPER).status_code == 403
    body = {"url": "https://hooks.example/si", "events": ["run.completed", "run.completed"]}
    assert client.post("/v1/webhooks", json=body, headers=DEVELOPER).status_code == 403
    assert client.post("/v1/webhooks", json={**body, "url": "https://evil.example/x"}).status_code == 422
    assert client.post("/v1/webhooks", json={**body, "url": "https://" + "user:pw" + "@hooks.example/"}).status_code == 422
    assert client.post("/v1/webhooks", json={**body, "events": ["nope"]}).status_code == 422
    created = client.post("/v1/webhooks", json=body)
    assert created.status_code == 201, created.text
    hook = created.json()
    assert hook["secret"].startswith("whsec_") and hook["events"] == ["run.completed"]
    assert all("secret" not in item for item in client.get("/v1/webhooks").json())
    assert client.get("/v1/webhooks", headers=OTHER).json() == []

    attempt = events.attempt_delivery
    async def concurrent_delivery(factory, delivery_id, *, reserved=False):
        assert await events.deliver_due(database) == 0
        return await attempt(factory, delivery_id, reserved=reserved)
    monkeypatch.setattr(events, "attempt_delivery", concurrent_delivery)
    tested = client.post(f"/v1/webhooks/{hook['id']}/test").json()
    monkeypatch.setattr(events, "attempt_delivery", attempt)
    assert tested == {"delivered": True, "status": 200, "error": None}
    sent = deliveries[-1]
    headers = sent["headers"]
    assert headers["X-SI-Event"] == "webhook.test"
    assert headers["X-SI-Signature"] == events.sign(hook["secret"], headers["X-SI-Timestamp"], sent["content"])
    assert json.loads(sent["content"])["data"] == {"webhook_id": hook["id"]}

    agent, run = run_once(client)
    assert queued == [("process_run", run["id"])]
    with database() as session:
        asyncio.run(events.process_run(session, run["id"]))
        # The job may run twice, for example after a worker crash; the event is stored once.
        asyncio.run(events.process_run(session, run["id"]))
    assert ("deliver_webhooks",) in queued
    assert send_due(database) == 1
    payload = json.loads(deliveries[-1]["content"])
    assert payload["event"] == "run.completed" and payload["data"]["run_id"] == run["id"]
    assert payload["data"]["agent_id"] == agent["id"]

    # A receiver that accepts the event but answers with a large page still counts as delivered.
    client.patch(f"/v1/webhooks/{hook['id']}", json={"url": "https://large.example/"})
    assert client.post(f"/v1/webhooks/{hook['id']}/test").json()["delivered"] is True
    assert client.patch(f"/v1/webhooks/{hook['id']}", json={"url": "https://fail.example/"}).status_code == 200
    failed = client.post(f"/v1/webhooks/{hook['id']}/test").json()
    assert failed == {"delivered": False, "status": 500, "error": "Receiver returned HTTP 500"}
    assert client.get("/v1/webhooks").json()[0]["last_status"] == 500
    assert client.patch(f"/v1/webhooks/{hook['id']}", json={"enabled": None}).status_code == 422
    assert client.delete(f"/v1/webhooks/{hook['id']}").status_code == 204


async def test_worker_does_not_overlap_webhook_delivery_loops(monkeypatch):
    from worker.main import deliver_webhooks

    entered, release = asyncio.Event(), asyncio.Event()

    class Redis:
        token = None

        async def set(self, key, token, *, ex, nx):
            if self.token is not None:
                return None
            self.token = token
            return True

        async def eval(self, script, count, key, token):
            if self.token == token:
                self.token = None

    async def blocked(factory):
        entered.set()
        await release.wait()
        return 1

    monkeypatch.setattr(events, "deliver_due", blocked)
    redis = Redis()
    first = asyncio.create_task(deliver_webhooks({"redis": redis}))
    await entered.wait()
    assert await deliver_webhooks({"redis": redis}) == 0
    release.set()
    assert await first == 1


def test_failed_runs_and_evals_emit_events(client, database, deliveries, queued):
    client.post("/v1/webhooks", json={"url": "https://hooks.example/", "events": ["*"]})
    with database() as session:
        agent_id = client.post("/v1/agents", json={"name": "F"}).json()["id"]
        run = Run(project_id="test-one", agent_id=agent_id, input="x", status="failed", error="boom")
        session.add(run)
        session.commit()
        asyncio.run(events.run_finished(session, run))
        asyncio.run(events.process_run(session, run.id))
    assert queued == []
    assert send_due(database) == 1
    assert json.loads(deliveries[-1]["content"])["event"] == "run.failed"
    client.post("/v1/prompts", json={"name": "echo", "template": "{input}"})
    evaluation = client.post("/v1/evals", json={"dataset": [{"input": "x", "expected": "x"}],
                                                "prompt_name": "echo", "scorer": "exact_match"})
    assert evaluation.status_code == 201
    assert queued[-1] == ("deliver_webhooks",)
    assert send_due(database) == 1
    assert json.loads(deliveries[-1]["content"])["event"] == "eval.completed"


def test_alerts_measure_fire_and_cool_down(client, database, deliveries, queued):
    agent = client.post("/v1/agents", json={"name": "Alerted"}).json()
    body = {"name": "Errors", "metric": "error_rate", "threshold": 0.4, "window_minutes": 60}
    assert client.post("/v1/alerts", json={**body, "threshold": 2}).status_code == 422
    assert client.post("/v1/alerts", json={**body, "metric": "cost", "agent_id": agent["id"]}).status_code == 422
    assert client.post("/v1/alerts", json={**body, "agent_id": "missing"}).status_code == 404
    assert client.post("/v1/alerts", json=body, headers=VIEWER).status_code == 403
    rule = client.post("/v1/alerts", json={**body, "agent_id": agent["id"]})
    assert rule.status_code == 201, rule.text
    rule = rule.json()
    check = f"/v1/alerts/{rule['id']}/check"
    assert client.post(check).json()["value"] is None

    client.post("/v1/webhooks", json={"url": "https://hooks.example/", "events": ["alert.triggered"]})
    with database() as session:
        session.add_all([
            Run(project_id="test-one", agent_id=agent["id"], input="a", status="completed"),
            Run(project_id="test-one", agent_id=agent["id"], input="b", status="failed"),
        ])
        session.commit()
    fired = client.post(check).json()
    assert fired["fired"] is True and fired["value"] == 0.5
    assert queued[-1] == ("deliver_webhooks",)
    assert send_due(database) == 1
    assert json.loads(deliveries[-1]["content"])["data"]["value"] == 0.5
    # Within the cooldown it does not fire again.
    assert client.post(check).json()["fired"] is False
    with database() as session:
        stored = session.get(AlertRule, rule["id"])
        stored.last_triggered_at = now() - timedelta(hours=2)
        session.commit()
        assert asyncio.run(events.check_alerts(session)) == 1
    assert send_due(database) == 1
    assert json.loads(deliveries[-1]["content"])["event"] == "alert.triggered"

    cost = client.post("/v1/alerts", json={"name": "Spend", "metric": "cost", "threshold": 1}).json()
    with database() as session:
        session.add(Span(project_id="test-one", kind="gateway", name="chat", cost=2.5, latency_ms=10))
        session.commit()
    assert client.post(f"/v1/alerts/{cost['id']}/check").json()["value"] == 2.5
    assert client.patch(f"/v1/alerts/{rule['id']}", json={"threshold": 3}).status_code == 422
    assert client.patch(f"/v1/alerts/{rule['id']}", json={"enabled": False}).json()["enabled"] is False
    assert client.get("/v1/alerts", headers=OTHER).json() == []
    assert client.delete(f"/v1/alerts/{rule['id']}").status_code == 204


def test_otlp_export_and_push(client, database, redis, monkeypatch):
    _, run = run_once(client)
    exported = client.get("/v1/otel/traces", params={"run_id": run["id"]}).json()
    resource = exported["resourceSpans"][0]
    attributes = {item["key"]: item["value"] for item in resource["resource"]["attributes"]}
    assert attributes["service.name"] == {"stringValue": "si"}
    spans = resource["scopeSpans"][0]["spans"]
    assert spans and {len(span["traceId"]) for span in spans} == {32}
    assert len({span["traceId"] for span in spans}) == 1
    assert all(len(span["spanId"]) == 16 and int(span["endTimeUnixNano"]) >= int(span["startTimeUnixNano"])
               for span in spans)
    assert client.get("/v1/otel/traces", headers=OTHER).json() == {"resourceSpans": []}

    received = []

    def collector(request):
        received.append((request.url, request.headers.get("authorization"), json.loads(request.content)))
        return httpx2.Response({1: 503, 2: 400}.get(len(received), 200))

    monkeypatch.setattr(otel, "settings", replace(settings, otlp_endpoint="https://collector.example",
                                                  otlp_headers="Authorization=******"))
    transport = httpx2.MockTransport(collector)
    with database() as session:
        total = session.scalar(select(func.count()).select_from(Span))
        assert session.get(otel.ExportLock, 1) is not None
        session.rollback()
        assert asyncio.run(otel.push(session, redis, transport)) == 0  # Collector unavailable.
        # A permanently rejected batch is skipped rather than retried forever.
        monkeypatch.setattr(otel, "BATCH", 2)
        monkeypatch.setattr(otel, "MAX_BATCHES", 1)
        assert asyncio.run(otel.push(session, redis, transport)) == 0
        monkeypatch.setattr(otel, "MAX_BATCHES", 20)
        # The permanently rejected batch does not block later batches.
        remaining = max(total - 2, 0)
        assert asyncio.run(otel.push(session, redis, transport)) == remaining
        assert len(received) == 2 + -(-remaining // 2)
        assert asyncio.run(otel.push(session, redis, transport)) == 0
        session.add(Span(project_id="test-one", kind="gateway", name="later"))
        session.commit()
        assert asyncio.run(otel.push(session, redis, transport)) == 1
    url, authorization, _ = received[2]
    assert str(url) == "https://collector.example/v1/traces" and authorization == "******"
    assert sum(len(item["scopeSpans"][0]["spans"]) for _, _, body in received[2:-1]
               for item in body["resourceSpans"]) == remaining


def token(claims):
    encode = lambda value: base64.urlsafe_b64encode(json.dumps(value).encode()).rstrip(b"=").decode()
    return f"{encode({'alg': 'RS256'})}.{encode(claims)}.signature"


@pytest.fixture
def idp(monkeypatch):
    issuer = "https://idp.example"
    configured = replace(settings, oidc_issuer=issuer, oidc_client_id="si", oidc_client_secret="s3",
                         oidc_redirect_uri="http://localhost:8000/v1/auth/sso/callback",
                         oidc_allowed_domains=("example.com",), oidc_admin_emails=("boss@example.com",),
                         oidc_project="test-one", console_url="http://console.test")
    monkeypatch.setattr(sso, "settings", configured)
    monkeypatch.setattr("si.main.settings", configured)
    monkeypatch.setattr(sso, "_discovery", {})
    state = {"claims": {}, "token_requests": []}

    def handler(request):
        if request.url.path == "/.well-known/openid-configuration":
            return httpx2.Response(200, json={"issuer": issuer, "authorization_endpoint": f"{issuer}/authorize",
                                              "token_endpoint": f"{issuer}/token"})
        form = parse_qs(request.content.decode())
        state["token_requests"].append(form)
        return httpx2.Response(200, json={"id_token": token(state["claims"])})

    monkeypatch.setattr(sso, "transport", httpx2.MockTransport(handler))
    return state


def sign_in(client, idp, **claims):
    login = client.get("/v1/auth/sso/login", follow_redirects=False)
    assert login.status_code == 302
    query = {name: values[0] for name, values in parse_qs(urlsplit(login.headers["location"]).query).items()}
    idp["claims"] = {"iss": "https://idp.example", "aud": "si", "exp": time.time() + 300,
                     "nonce": query["nonce"], "email": "ada@example.com", "email_verified": True, **claims}
    callback = client.get("/v1/auth/sso/callback", params={"code": "c", "state": query["state"]},
                          follow_redirects=False)
    assert callback.status_code == 302
    assert callback.headers["cache-control"] == "no-store"
    fragment = parse_qs(urlsplit(callback.headers["location"]).fragment)
    return query, {name: values[0] for name, values in fragment.items()}, callback


def test_sso_disabled_by_default(client):
    assert client.get("/v1/auth/sso").json() == {"enabled": False, "login_url": None}
    assert client.get("/v1/auth/sso/login", follow_redirects=False).status_code == 404


def test_sso_issues_short_lived_keys(client, database, idp):
    assert client.get("/v1/auth/sso", headers={"x-api-key": ""}).json()["enabled"] is True
    query, fragment, callback = sign_in(client, idp)
    assert query["code_challenge_method"] == "S256" and query["client_id"] == "si"
    assert callback.headers["location"].startswith("http://console.test/#")
    key = fragment["si_key"]
    me = client.get("/v1/me", headers={"x-api-key": key}).json()
    assert me["role"] == "viewer"
    with database() as session:
        stored = session.scalar(select(APIKey).where(APIKey.name == "SSO: ada@example.com"))
        assert stored.project_id == "test-one" and stored.expires_at is not None
    exchanged = idp["token_requests"][-1]
    assert exchanged["client_secret"] == ["s3"] and exchanged["code_verifier"][0]

    _, admin, _ = sign_in(client, idp, email="Boss@Example.com")
    assert client.get("/v1/me", headers={"x-api-key": admin["si_key"]}).json()["role"] == "admin"

    # A callback URL replayed in another browser (without the sign-in cookie) is refused.
    login = client.get("/v1/auth/sso/login", follow_redirects=False)
    state = parse_qs(urlsplit(login.headers["location"]).query)["state"][0]
    client.cookies.clear()
    stolen = client.get("/v1/auth/sso/callback", params={"code": "c", "state": state},
                        follow_redirects=False)
    assert "browser" in parse_qs(urlsplit(stolen.headers["location"]).fragment)["si_error"][0]

    # The state is single-use.
    query, _, _ = sign_in(client, idp)
    replay = client.get("/v1/auth/sso/callback", params={"code": "c", "state": query["state"]},
                        follow_redirects=False)
    assert "si_error" in parse_qs(urlsplit(replay.headers["location"]).fragment)


@pytest.mark.parametrize(("claims", "error"), [
    ({"email": "eve@elsewhere.com"}, "not allowed"),
    ({"aud": "other"}, "audience"),
    ({"nonce": "forged"}, "nonce"),
    ({"exp": time.time() - 3600}, "expired"),
    ({"iss": "https://evil.example"}, "issuer"),
    ({"email_verified": False}, "not verified"),
    ({"email_verified": None}, "not verified"),
    ({"email_verified": "true"}, "not verified"),
    ({"email_verified": 1}, "not verified"),
    ({"aud": ["si", "other"]}, "authorized party"),
])
def test_sso_rejects_invalid_sign_ins(client, database, idp, claims, error):
    _, fragment, _ = sign_in(client, idp, **claims)
    assert "si_key" not in fragment and error in fragment["si_error"]
    with database() as session:
        assert session.scalar(select(func.count()).select_from(APIKey).where(
            APIKey.name.like("SSO:%"))) == 0


def test_sso_rejects_missing_email_verification(idp):
    claims = {"iss": "https://idp.example", "aud": "si", "exp": time.time() + 300,
              "nonce": "nonce", "email": "boss@example.com"}
    with pytest.raises(sso.SSOError, match="not verified"):
        sso.check_claims(claims, "nonce")


def test_sso_settings_are_validated():
    configured = replace(settings, oidc_issuer="https://idp.example")
    problems = " ".join(configured.problems())
    assert "SI_OIDC_CLIENT_ID" in problems or "client" in problems.lower()


def test_retention_removes_annotation_items(client, database):
    _, run = run_once(client)
    queue = client.post("/v1/annotation-queues", json={"name": "Old"}).json()
    client.post(f"/v1/annotation-queues/{queue['id']}/items", json={"run_ids": [run["id"]]})
    with database() as session:
        assert _purge_runs(session, Run.id == run["id"])[0] == 1
        session.commit()
        assert session.scalar(select(func.count()).select_from(AnnotationItem)) == 0


def test_webhook_url_checks_follow_production(monkeypatch):
    monkeypatch.setenv("HTTP_ALLOWED_HOSTS", "hooks.example")
    events.check_url("http://hooks.example/x")
    monkeypatch.setattr(events, "settings", replace(settings, environment="production"))
    with pytest.raises(ValueError, match="https"):
        events.check_url("http://hooks.example/x")
    events.check_url("https://HOOKS.example./x")
    with pytest.raises(ValueError):
        events.check_url("ftp://hooks.example/x")
    assert Webhook.__tablename__ == "webhooks"
