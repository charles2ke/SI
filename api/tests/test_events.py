import asyncio
import importlib.util
import socket
from datetime import timedelta
from pathlib import Path

import httpx2
import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, func, select, text

from si import evals, events
from si.db import AlertRule, Feedback, OnlineEvalClaim, OnlineEvalRule, Run, Span, Webhook, now
from si.retention import _purge_runs


@pytest.mark.parametrize(("status", "body", "delivered"), [
    (201, b"ok", True),
    (204, b"", True),
    (202, b"x" * 10001, True),
    (503, b"x" * 10001, False),
])
async def test_delivery_preserves_receiver_status(database, monkeypatch, status, body, delivered):
    async def resolve(host, port, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]

    client_type = httpx2.AsyncClient
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolve)
    monkeypatch.setattr(
        httpx2, "AsyncClient",
        lambda **kwargs: client_type(
            transport=httpx2.MockTransport(lambda request: httpx2.Response(status, content=body)),
            **kwargs,
        ),
    )
    monkeypatch.setenv("HTTP_ALLOWED_HOSTS", "hooks.example")
    with database() as session:
        hook = Webhook(project_id="test-one", url="https://hooks.example/", events=["*"],
                       secret="test", enabled=True)
        session.add(hook)
        session.commit()
        assert await events.deliver(session, hook, "webhook.test", {}) is delivered
        assert hook.last_status == status
        assert hook.last_error == (None if delivered else f"Receiver returned HTTP {status}")


async def test_online_claim_prevents_simultaneous_judges_and_failure_can_retry(
        client, database, monkeypatch):
    agent = client.post("/v1/agents", json={"name": "agent"}).json()
    with database() as setup:
        run = Run(project_id="test-one", agent_id=agent["id"], input="x", output="x",
                  status="completed")
        rule = OnlineEvalRule(project_id="test-one", agent_id=agent["id"], name="rule",
                              scorer="contains", expected="x", sample_rate=1, enabled=True)
        setup.add_all([run, rule])
        setup.commit()
        run_id, rule_id = run.id, rule.id

    started, release = asyncio.Event(), asyncio.Event()
    calls = 0

    async def slow_score(*args, **kwargs):
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()
        return 1.0

    monkeypatch.setattr(evals, "score", slow_score)
    with database() as first, database() as second:
        task = asyncio.create_task(events.online_evaluate(first, first.get(Run, run_id)))
        await started.wait()
        assert await events.online_evaluate(second, second.get(Run, run_id)) == []
        release.set()
        assert len(await task) == 1
        assert calls == 1
        assert second.scalar(select(func.count()).select_from(Feedback)) == 1
        assert second.get(OnlineEvalClaim, (rule_id, run_id)) is not None

    with database() as session:
        session.delete(session.get(OnlineEvalClaim, (rule_id, run_id)))
        session.delete(session.scalar(select(Feedback)))
        session.commit()

        async def fail(*args, **kwargs):
            raise RuntimeError("judge failed")

        monkeypatch.setattr(evals, "score", fail)
        assert await events.online_evaluate(session, session.get(Run, run_id)) == []
        assert session.get(OnlineEvalClaim, (rule_id, run_id)) is None
        monkeypatch.setattr(evals, "score", slow_score)
        assert len(await events.online_evaluate(session, session.get(Run, run_id))) == 1


async def test_crashed_online_claim_is_reclaimed_and_old_owner_cannot_finish(
        client, database, monkeypatch):
    agent = client.post("/v1/agents", json={"name": "agent"}).json()
    with database() as setup:
        run = Run(project_id="test-one", agent_id=agent["id"], input="x", status="completed")
        rule = OnlineEvalRule(project_id="test-one", agent_id=agent["id"], name="rule",
                              scorer="contains", expected="x", sample_rate=1, enabled=True)
        setup.add_all([run, rule])
        setup.commit()
        run_id, rule_id = run.id, rule.id

    started, release = asyncio.Event(), asyncio.Event()
    calls = 0

    async def score(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            started.set()
            await release.wait()
        return 1.0

    monkeypatch.setattr(evals, "score", score)
    with database() as old, database() as retry:
        task = asyncio.create_task(events.online_evaluate(old, old.get(Run, run_id)))
        await started.wait()
        retry.get(OnlineEvalRule, rule_id).sample_rate = 0
        claim = retry.get(OnlineEvalClaim, (rule_id, run_id))
        claim.claimed_at = now() - events.ONLINE_LEASE - timedelta(seconds=1)
        retry.commit()
        assert len(await events.online_evaluate(retry, retry.get(Run, run_id))) == 1
        release.set()
        assert await task == []
        assert retry.scalar(select(func.count()).select_from(Feedback)) == 1


async def test_process_run_reuses_persisted_online_scores(client, database, monkeypatch):
    agent = client.post("/v1/agents", json={"name": "agent"}).json()
    with database() as session:
        run = Run(project_id="test-one", agent_id=agent["id"], input="x",
                  output="x", status="completed")
        rule = OnlineEvalRule(project_id="test-one", agent_id=agent["id"], name="rule",
                              scorer="contains", expected="x", sample_rate=1, enabled=True)
        session.add_all([run, rule])
        session.flush()
        session.add_all([
            OnlineEvalClaim(rule_id=rule.id, run_id=run.id, token="done", completed=True),
            Feedback(project_id="test-one", run_id=run.id, key_id="online",
                     score=0.75, comment=rule.name, source=f"online:{rule.id}"),
        ])
        session.commit()
        run_id, rule_id = run.id, rule.id

    dispatched = []

    async def capture_dispatch(session, project_id, event, data, **kwargs):
        dispatched.append(data)
        session.commit()

    monkeypatch.setattr(events, "dispatch", capture_dispatch)
    with database() as session:
        await events.process_run(session, run_id)
    assert dispatched[0]["online_scores"] == [
        {"rule_id": rule_id, "name": "rule", "score": 0.75}
    ]


def test_online_claim_migration_backfills_existing_feedback():
    path = Path(__file__).parents[1] / "alembic/versions/0008_events.py"
    spec = importlib.util.spec_from_file_location("events_migration", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE online_eval_rules (id VARCHAR(36) PRIMARY KEY)"))
        connection.execute(text("CREATE TABLE runs (id VARCHAR(36) PRIMARY KEY)"))
        connection.execute(text(
            "CREATE TABLE feedback (run_id VARCHAR(36), source VARCHAR(80), created_at DATETIME)"
        ))
        connection.execute(text("INSERT INTO online_eval_rules VALUES ('rule')"))
        connection.execute(text("INSERT INTO runs VALUES ('run')"))
        connection.execute(text(
            "INSERT INTO feedback VALUES "
            "('run', 'online:rule', '2025-01-01'), ('run', 'online:rule', '2025-01-02'), "
            "('run', 'user', '2025-01-01')"
        ))
        migration.op = Operations(MigrationContext.configure(connection))
        migration.upgrade()
        rows = connection.execute(text(
            "SELECT rule_id, run_id, completed FROM online_eval_claims"
        )).all()
        assert rows == [("rule", "run", 1)]
        migration.downgrade()
    engine.dispose()


def test_online_claims_removed_with_rules_and_runs(client, database):
    agent = client.post("/v1/agents", json={"name": "agent"}).json()
    with database() as session:
        rule = OnlineEvalRule(project_id="test-one", agent_id=agent["id"], name="rule",
                              scorer="contains", expected="x", sample_rate=1, enabled=True)
        runs = [Run(project_id="test-one", agent_id=agent["id"], input="x", status="completed",
                    followup_processed=True) for _ in range(2)]
        session.add_all([rule, *runs])
        session.flush()
        session.add_all([OnlineEvalClaim(rule_id=rule.id, run_id=run.id, token="token")
                         for run in runs])
        session.commit()
        rule_id, first_id, second_id = rule.id, runs[0].id, runs[1].id
        _purge_runs(session, Run.id == first_id)
        assert session.get(OnlineEvalClaim, (rule_id, first_id)) is None

    assert client.delete(f"/v1/online-evals/{rule_id}").status_code == 204
    with database() as session:
        assert session.get(OnlineEvalClaim, (rule_id, second_id)) is None
        rule = OnlineEvalRule(project_id="test-one", agent_id=agent["id"], name="another",
                              scorer="contains", expected="x", sample_rate=1, enabled=True)
        session.add(rule)
        session.flush()
        session.add(OnlineEvalClaim(rule_id=rule.id, run_id=second_id, token="token"))
        session.commit()
        rule_id = rule.id
    assert client.delete(f"/v1/agents/{agent['id']}").status_code == 204
    with database() as session:
        assert session.get(OnlineEvalClaim, (rule_id, second_id)) is None


def test_project_alerts_include_embedding_spans(database):
    with database() as session:
        session.add_all([
            Span(project_id="test-one", kind="gateway", name="chat", cost=2, latency_ms=10),
            Span(project_id="test-one", kind="embedding", name="embed", cost=1, latency_ms=20),
            Span(project_id="test-one", kind="tool", name="tool", cost=50, latency_ms=500),
            Span(project_id="test-two", kind="embedding", name="other", cost=50, latency_ms=500),
        ])
        session.commit()
        for metric, expected in (("cost", 3), ("avg_latency_ms", 15)):
            rule = AlertRule(project_id="test-one", name=metric, metric=metric, threshold=0,
                             window_minutes=60, cooldown_minutes=60)
            assert events.measure(session, rule) == expected


def test_alert_refreshes_stale_rule_before_measuring(database):
    with database() as first, database() as second:
        rule = AlertRule(project_id="test-one", name="spend", metric="cost", threshold=0,
                         window_minutes=60, cooldown_minutes=60, enabled=True)
        first.add_all([rule, Span(project_id="test-one", kind="embedding", name="embed", cost=1)])
        first.commit()
        stale = second.get(AlertRule, rule.id)
        assert events.evaluate_alert(first, rule) is not None
        assert events.evaluate_alert(second, stale) is None
        assert stale.last_value == 1

        rule.threshold = 2
        first.commit()
        assert events.evaluate_alert(second, stale) is None
        assert stale.threshold == 2
        rule.enabled = False
        first.commit()
        assert events.evaluate_alert(second, stale, enabled_only=True) is None
        assert stale.enabled is False
