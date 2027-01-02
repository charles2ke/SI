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
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.sql.dml import Update

from si import evals, events
from si.db import (
    AlertRule,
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


@pytest.mark.parametrize("failure_site", ["completion_update", "feedback_commit"])
async def test_online_eval_persistence_failure_propagates_and_retries(
        client, database, monkeypatch, failure_site):
    agent = client.post("/v1/agents", json={"name": "agent"}).json()
    with database() as setup:
        run = Run(project_id="test-one", agent_id=agent["id"], input="x", output="x",
                  status="completed")
        rule = OnlineEvalRule(project_id="test-one", agent_id=agent["id"], name="rule",
                              scorer="contains", expected="x", sample_rate=1, enabled=True)
        setup.add_all([run, rule])
        setup.commit()
        run_id, rule_id = run.id, rule.id

    async def score(*args, **kwargs):
        return 1.0

    dispatched = []

    async def capture_dispatch(session, project_id, event, data, **kwargs):
        dispatched.append((event, data))
        session.commit()

    monkeypatch.setattr(evals, "score", score)
    monkeypatch.setattr(events, "dispatch", capture_dispatch)
    with database() as session:
        if failure_site == "completion_update":
            execute = session.execute

            def fail_completion_update(statement, *args, **kwargs):
                if (isinstance(statement, Update)
                        and statement.table.name == OnlineEvalClaim.__tablename__):
                    raise SQLAlchemyError("completion update failed")
                return execute(statement, *args, **kwargs)

            monkeypatch.setattr(session, "execute", fail_completion_update)
            failure = "completion update failed"
        else:
            commit = session.commit
            commits = 0

            def fail_feedback_commit():
                nonlocal commits
                commits += 1
                if commits == 2:
                    raise SQLAlchemyError("feedback commit failed")
                commit()

            monkeypatch.setattr(session, "commit", fail_feedback_commit)
            failure = "feedback commit failed"

        with pytest.raises(SQLAlchemyError, match=failure):
            await events.process_run(session, run_id)
        session.rollback()

    with database() as check:
        assert check.get(Run, run_id).followup_processed is False
        assert check.scalar(select(func.count()).select_from(Feedback)) == 0
        claim = check.get(OnlineEvalClaim, (rule_id, run_id))
        assert claim is not None and claim.completed is False
        claim.claimed_at = now() - events.ONLINE_LEASE - timedelta(seconds=1)
        check.commit()

        await events.process_run(check, run_id)
        assert check.get(Run, run_id).followup_processed is True
        feedback = list(check.scalars(select(Feedback).where(Feedback.run_id == run_id)))
        assert [(item.source, item.score) for item in feedback] == [(f"online:{rule_id}", 1.0)]
        assert [(event, data["online_scores"]) for event, data in dispatched] == [
            ("run.completed", [{"rule_id": rule_id, "name": "rule", "score": 1.0}])
        ]


async def test_online_eval_database_error_from_scorer_propagates_and_keeps_run_pending(
        client, database, monkeypatch):
    agent = client.post("/v1/agents", json={"name": "agent"}).json()
    with database() as setup:
        run = Run(project_id="test-one", agent_id=agent["id"], input="x", output="x",
                  status="completed")
        rule = OnlineEvalRule(project_id="test-one", agent_id=agent["id"], name="rule",
                              scorer="llm_judge", expected="x", sample_rate=1, enabled=True)
        setup.add_all([run, rule])
        setup.commit()
        run_id = run.id

    async def fail_database(*args, **kwargs):
        raise SQLAlchemyError("gateway span commit failed")

    monkeypatch.setattr(evals, "score", fail_database)
    with database() as session, pytest.raises(SQLAlchemyError, match="gateway span commit failed"):
        await events.process_run(session, run_id)

    with database() as check:
        assert check.get(Run, run_id).followup_processed is False
        assert check.scalar(select(func.count()).select_from(Feedback)) == 0
        claim = check.get(OnlineEvalClaim, (rule.id, run_id))
        assert claim is not None and claim.completed is False


async def test_run_finished_fallback_failure_is_logged_and_rolled_back(
        client, database, monkeypatch, caplog):
    async def unavailable(*args):
        raise OSError("Redis is unavailable")

    def fail_automation(*args, **kwargs):
        raise RuntimeError("fallback persistence failed")

    apply = events.automation.apply
    monkeypatch.setattr(events, "enqueue", unavailable)
    monkeypatch.setattr(events.automation, "apply", fail_automation)
    agent = client.post("/v1/agents", json={"name": "agent"}).json()
    with database() as session:
        run = Run(project_id="test-one", agent_id=agent["id"], input="x", status="completed")
        hook = Webhook(project_id="test-one", url="https://hooks.example/", events=["run.completed"],
                       secret="test", enabled=True)
        session.add_all([run, hook])
        session.commit()
        run_id = run.id

        await events.run_finished(session, session.get(Run, run_id))
        assert session.get(Run, run_id).followup_processed is False
        assert session.scalar(select(func.count()).select_from(WebhookDelivery)) == 0
        monkeypatch.setattr(events.automation, "apply", apply)
        await events.run_finished(session, session.get(Run, run_id))
        assert session.get(Run, run_id).followup_processed is True
        await events.run_finished(session, session.get(Run, run_id))
        assert session.scalar(select(func.count()).select_from(WebhookDelivery)) == 1
    assert "run_followup_fallback_failed" in caplog.text


async def test_failed_run_followup_failure_is_logged_and_rolled_back(
        client, database, monkeypatch, caplog):
    def fail_automation(*args, **kwargs):
        raise RuntimeError("failed-run followup persistence failed")

    apply = events.automation.apply
    monkeypatch.setattr(events.automation, "apply", fail_automation)
    agent = client.post("/v1/agents", json={"name": "agent"}).json()
    with database() as session:
        run = Run(project_id="test-one", agent_id=agent["id"], input="x", status="failed")
        hook = Webhook(project_id="test-one", url="https://hooks.example/", events=["run.failed"],
                       secret="test", enabled=True)
        session.add_all([run, hook])
        session.commit()
        run_id = run.id

        await events.run_finished(session, session.get(Run, run_id))
        assert session.get(Run, run_id).followup_processed is False
        assert session.scalar(select(func.count()).select_from(WebhookDelivery)) == 0
        monkeypatch.setattr(events.automation, "apply", apply)
        await events.run_finished(session, session.get(Run, run_id))
        assert session.get(Run, run_id).followup_processed is True
        await events.run_finished(session, session.get(Run, run_id))
        assert session.scalar(select(func.count()).select_from(WebhookDelivery)) == 1
    assert "run_followup_failed" in caplog.text


@pytest.mark.parametrize("status,claim", [
    ("queued", "old"), ("running", "new"), ("completed", "new"), ("interrupted", "new"),
])
async def test_failed_followup_does_not_settle_a_resumed_execution(
        client, database, status, claim):
    from si.agents import resume_run

    agent = client.post("/v1/agents", json={"name": "agent"}).json()
    with database() as setup:
        run = Run(project_id="test-one", agent_id=agent["id"], input="x",
                  status="interrupted", claim_id="old")
        setup.add_all([run, Webhook(project_id="test-one", url="https://hooks.example/",
                                   events=["*"], secret="test", enabled=True)])
        setup.commit()
        run_id = run.id
    with database() as recovery:
        stale = recovery.get(Run, run_id)
        with database() as other:
            resumed = resume_run(other, run_id)
            resumed.status, resumed.claim_id = status, claim
            other.commit()
        await events.run_finished(recovery, stale)
    with database() as check:
        run = check.get(Run, run_id)
        assert (run.status, run.claim_id, run.followup_processed) == (status, claim, False)
        assert check.scalar(select(func.count()).select_from(WebhookDelivery)) == 0


async def test_failed_followup_refreshes_payload_under_settlement_lock(client, database):
    agent = client.post("/v1/agents", json={"name": "agent"}).json()
    with database() as setup:
        run = Run(project_id="test-one", agent_id=agent["id"], input="x",
                  status="failed", error="old", claim_id="claim")
        setup.add_all([run, Webhook(project_id="test-one", url="https://hooks.example/",
                                   events=["run.failed"], secret="test", enabled=True)])
        setup.commit()
        run_id = run.id
    with database() as recovery:
        stale = recovery.get(Run, run_id)
        with database() as other:
            other.get(Run, run_id).error = "current"
            other.commit()
        await events.run_finished(recovery, stale)
    with database() as check:
        import json

        delivery = check.scalars(select(WebhookDelivery)).one()
        assert json.loads(delivery.body)["data"]["error"] == "current"
        assert check.get(Run, run_id).followup_processed is True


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


async def test_online_eval_shared_deadline_resumes_after_multiple_timeouts(
        client, database, monkeypatch):
    agent = client.post("/v1/agents", json={"name": "agent"}).json()
    with database() as session:
        run = Run(project_id="test-one", agent_id=agent["id"], input="x", status="completed")
        rules = [OnlineEvalRule(project_id="test-one", agent_id=agent["id"], name=str(i),
                                scorer="contains", expected=str(i), sample_rate=1, enabled=True,
                                created_at=now() + timedelta(seconds=i))
                 for i in range(10)]
        session.add_all([run, *rules])
        session.commit()
        run_id = run.id

    calls = []

    async def stalled(scorer, actual, expected, **kwargs):
        calls.append(expected)
        await asyncio.Event().wait()

    dispatched = []

    async def capture(session, project_id, event, data, **kwargs):
        dispatched.append(data)
        session.commit()

    monkeypatch.setattr(events, "ONLINE_TIMEOUT", 0.02)
    monkeypatch.setattr(events, "ONLINE_BUDGET", 0.07)
    monkeypatch.setattr(evals, "score", stalled)
    monkeypatch.setattr(events, "dispatch", capture)
    with database() as session:
        await asyncio.wait_for(events.process_run(session, run_id), timeout=1)
        assert not session.get(Run, run_id).followup_processed
        assert 1 <= len(calls) < 10
        assert not dispatched
        for _ in range(10):
            if session.get(Run, run_id).followup_processed:
                break
            await asyncio.wait_for(events.process_run(session, run_id), timeout=1)
        assert session.get(Run, run_id).followup_processed
        assert session.scalar(select(func.count()).select_from(OnlineEvalClaim)) == 10
    assert list(dict.fromkeys(calls)) == [str(i) for i in range(10)]
    assert dispatched[0]["online_scores"] == []


async def test_online_eval_timeout_continues_to_next_rule(client, database, monkeypatch):
    agent = client.post("/v1/agents", json={"name": "agent"}).json()
    with database() as session:
        run = Run(project_id="test-one", agent_id=agent["id"], input="x", status="completed")
        rules = [OnlineEvalRule(project_id="test-one", agent_id=agent["id"], name=str(i),
                                scorer="contains", expected=str(i), sample_rate=1, enabled=True,
                                created_at=now() + timedelta(seconds=i))
                 for i in range(2)]
        session.add_all([run, *rules])
        session.commit()
        run_id, first_id, second_id = run.id, rules[0].id, rules[1].id

    async def score(scorer, actual, expected, **kwargs):
        if expected == "0":
            await asyncio.Event().wait()
        return 1.0

    monkeypatch.setattr(events, "ONLINE_TIMEOUT", 0.02)
    monkeypatch.setattr(events, "ONLINE_BUDGET", 1)
    monkeypatch.setattr(evals, "score", score)
    with database() as session:
        result = await events.online_evaluate(session, session.get(Run, run_id))
        assert [item["rule_id"] for item in result] == [second_id]
        assert session.get(OnlineEvalClaim, (first_id, run_id)) is None
        assert session.get(OnlineEvalClaim, (second_id, run_id)).completed


async def test_budget_retry_runs_later_low_score_automation(client, database, monkeypatch):
    agent = client.post("/v1/agents", json={"name": "agent"}).json()
    queue = client.post("/v1/annotation-queues", json={"name": "review"}).json()
    response = client.post("/v1/automations", json={
        "name": "Low", "trigger": "low_score", "threshold": 0.5, "agent_id": agent["id"],
        "action": "annotation_queue", "target_id": queue["id"],
    })
    assert response.status_code == 201
    with database() as session:
        run = Run(project_id="test-one", agent_id=agent["id"], input="x", status="completed")
        rules = [OnlineEvalRule(project_id="test-one", agent_id=agent["id"], name=str(i),
                                scorer="contains", expected=str(i), sample_rate=1, enabled=True,
                                created_at=now() + timedelta(seconds=i))
                 for i in range(2)]
        session.add_all([run, *rules])
        session.commit()
        run_id = run.id

    calls = []

    async def score(scorer, actual, expected, **kwargs):
        calls.append(expected)
        if expected == "0":
            await asyncio.sleep(0.14)
            return 1.0
        await asyncio.sleep(0.13)
        return 0.0

    async def capture(session, *args, **kwargs):
        session.commit()

    monkeypatch.setattr(events, "ONLINE_TIMEOUT", 0.20)
    monkeypatch.setattr(events, "ONLINE_BUDGET", 0.23)
    monkeypatch.setattr(evals, "score", score)
    monkeypatch.setattr(events, "dispatch", capture)
    with database() as session:
        await events.process_run(session, run_id)
        assert not session.get(Run, run_id).followup_processed
        assert calls == ["0", "1"]
        assert session.scalar(select(func.count()).select_from(Feedback)) == 1
        assert client.get(f"/v1/annotation-queues/{queue['id']}").json()["counts"]["pending"] == 0
        await events.process_run(session, run_id)
        assert session.get(Run, run_id).followup_processed
    assert calls == ["0", "1", "1"]
    assert client.get(f"/v1/annotation-queues/{queue['id']}").json()["counts"]["pending"] == 1


async def test_budget_retry_does_not_repeat_settled_failure(client, database, monkeypatch):
    agent = client.post("/v1/agents", json={"name": "agent"}).json()
    with database() as session:
        run = Run(project_id="test-one", agent_id=agent["id"], input="x", status="completed")
        rules = [OnlineEvalRule(project_id="test-one", agent_id=agent["id"], name=str(i),
                                scorer="contains", expected=str(i), sample_rate=1, enabled=True,
                                created_at=now() + timedelta(seconds=i))
                 for i in range(3)]
        session.add_all([run, *rules])
        session.commit()
        run_id = run.id

    calls = []

    async def score(scorer, actual, expected, **kwargs):
        calls.append(expected)
        if expected == "0":
            raise RuntimeError("transient failure")
        await asyncio.sleep(0.14 if expected == "1" else 0.13)
        return 1.0

    async def capture(session, *args, **kwargs):
        session.commit()

    monkeypatch.setattr(events, "ONLINE_TIMEOUT", 0.20)
    monkeypatch.setattr(events, "ONLINE_BUDGET", 0.23)
    monkeypatch.setattr(evals, "score", score)
    monkeypatch.setattr(events, "dispatch", capture)
    with database() as session:
        await events.process_run(session, run_id)
        assert not session.get(Run, run_id).followup_processed
        await events.process_run(session, run_id)
        assert session.get(Run, run_id).followup_processed
        assert session.scalar(select(func.count()).select_from(Feedback)) == 2
    assert calls == ["0", "1", "2", "2"]


async def test_budget_retry_reclaims_expired_and_preserves_live_later_claims(
        client, database, monkeypatch):
    agent = client.post("/v1/agents", json={"name": "agent"}).json()
    with database() as session:
        run = Run(project_id="test-one", agent_id=agent["id"], input="x", status="completed")
        rules = [OnlineEvalRule(project_id="test-one", agent_id=agent["id"], name=str(i),
                                scorer="contains", expected=str(i), sample_rate=1, enabled=True,
                                created_at=now() + timedelta(seconds=i))
                 for i in range(3)]
        session.add_all([run, *rules])
        session.flush()
        run_id, stale_id, live_id = run.id, rules[1].id, rules[2].id
        session.add_all([
            OnlineEvalClaim(rule_id=stale_id, run_id=run_id, token="dead",
                            claimed_at=now() - events.ONLINE_LEASE - timedelta(seconds=1)),
            OnlineEvalClaim(rule_id=live_id, run_id=run_id, token="live"),
        ])
        session.commit()

    async def score(scorer, actual, expected, **kwargs):
        if expected == "0":
            await asyncio.sleep(0.14)
        elif expected == "1":
            await asyncio.sleep(0.13)
        return 1.0

    async def capture(session, *args, **kwargs):
        session.commit()

    monkeypatch.setattr(events, "ONLINE_TIMEOUT", 0.20)
    monkeypatch.setattr(events, "ONLINE_BUDGET", 0.23)
    monkeypatch.setattr(evals, "score", score)
    monkeypatch.setattr(events, "dispatch", capture)
    with database() as session:
        await events.process_run(session, run_id)
        assert not session.get(Run, run_id).followup_processed
        session.expire_all()
        assert session.scalar(select(OnlineEvalClaim.rule_id).where(
            OnlineEvalClaim.rule_id == stale_id, OnlineEvalClaim.run_id == run_id,
            OnlineEvalClaim.completed.is_(False),
            OnlineEvalClaim.claimed_at < now() - events.ONLINE_LEASE)) == stale_id
        live = session.get(OnlineEvalClaim, (live_id, run_id))
        assert live.token == "live"
        await events.process_run(session, run_id)
        assert not session.get(Run, run_id).followup_processed
        session.expire_all()
        assert session.get(OnlineEvalClaim, (stale_id, run_id)).completed
        live = session.get(OnlineEvalClaim, (live_id, run_id))
        assert live.token == "live"
        live.claimed_at = now() - events.ONLINE_LEASE - timedelta(seconds=1)
        session.commit()
        await events.process_run(session, run_id)
        session.expire_all()
        assert session.get(OnlineEvalClaim, (live_id, run_id)).completed
        assert session.get(Run, run_id).followup_processed


async def test_cancelled_online_eval_expires_claim_for_retry(client, database, monkeypatch):
    agent = client.post("/v1/agents", json={"name": "agent"}).json()
    with database() as session:
        run = Run(project_id="test-one", agent_id=agent["id"], input="x", status="completed")
        rule = OnlineEvalRule(project_id="test-one", agent_id=agent["id"], name="rule",
                              scorer="contains", expected="x", sample_rate=1, enabled=True)
        session.add_all([run, rule])
        session.commit()
        run_id, rule_id = run.id, rule.id

    started = asyncio.Event()

    async def stalled(*args, **kwargs):
        started.set()
        await asyncio.Event().wait()

    async def succeeds(*args, **kwargs):
        return 1.0

    monkeypatch.setattr(evals, "score", stalled)
    with database() as session:
        task = asyncio.create_task(events.process_run(session, run_id))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert session.scalar(select(OnlineEvalClaim.rule_id).where(
            OnlineEvalClaim.rule_id == rule_id, OnlineEvalClaim.run_id == run_id,
            OnlineEvalClaim.completed.is_(False),
            OnlineEvalClaim.claimed_at < now() - events.ONLINE_LEASE)) == rule_id
        assert not session.get(Run, run_id).followup_processed
        monkeypatch.setattr(evals, "score", succeeds)
        await events.process_run(session, run_id)
        assert session.get(Run, run_id).followup_processed
        assert session.scalar(select(func.count()).select_from(Feedback)) == 1


async def test_cancelled_old_online_owner_keeps_reclaimed_claim(client, database, monkeypatch):
    agent = client.post("/v1/agents", json={"name": "agent"}).json()
    with database() as session:
        run = Run(project_id="test-one", agent_id=agent["id"], input="x", status="completed")
        rule = OnlineEvalRule(project_id="test-one", agent_id=agent["id"], name="rule",
                              scorer="contains", expected="x", sample_rate=1, enabled=True)
        session.add_all([run, rule])
        session.commit()
        run_id, rule_id = run.id, rule.id

    started = asyncio.Event()

    async def stalled(*args, **kwargs):
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(evals, "score", stalled)
    with database() as old, database() as retry:
        task = asyncio.create_task(events.online_evaluate(old, old.get(Run, run_id)))
        await started.wait()
        claim = retry.get(OnlineEvalClaim, (rule_id, run_id))
        claim.token = "new-owner"
        retry.commit()
        claimed_at = claim.claimed_at
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        retry.expire_all()
        claim = retry.get(OnlineEvalClaim, (rule_id, run_id))
        assert claim.token == "new-owner"
        assert claim.claimed_at == claimed_at


@pytest.mark.parametrize("interruption", ["budget", "cancellation"])
async def test_interrupted_owner_keeps_overlap_followup_pending(
        client, database, monkeypatch, interruption):
    agent = client.post("/v1/agents", json={"name": "agent"}).json()
    with database() as session:
        run = Run(project_id="test-one", agent_id=agent["id"], input="x", status="completed")
        rules = [OnlineEvalRule(project_id="test-one", agent_id=agent["id"], name=str(i),
                                scorer="contains", expected=str(i), sample_rate=1, enabled=True,
                                created_at=now() + timedelta(seconds=i))
                 for i in range(2)]
        session.add_all([run, *rules])
        session.commit()
        run_id, first_id = run.id, rules[0].id

    owner_started, retry_started = asyncio.Event(), asyncio.Event()
    interrupt_owner, release_retry = asyncio.Event(), asyncio.Event()
    first_calls = 0
    dispatched = []

    class ControlledBudget:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        def expired(self):
            return interruption == "budget" and interrupt_owner.is_set()

    async def score(scorer, actual, expected, **kwargs):
        nonlocal first_calls
        if expected == "0":
            first_calls += 1
            if first_calls == 1:
                owner_started.set()
                await interrupt_owner.wait()
                raise TimeoutError
            return 0.25
        retry_started.set()
        await release_retry.wait()
        return 1.0

    async def capture(session, project_id, event, data, **kwargs):
        dispatched.append(data)
        session.commit()

    monkeypatch.setattr(events.asyncio, "timeout_at", lambda deadline: ControlledBudget())
    monkeypatch.setattr(evals, "score", score)
    monkeypatch.setattr(events, "dispatch", capture)
    with database() as owner, database() as retry, database() as final:
        owner_task = asyncio.create_task(events.process_run(owner, run_id))
        await asyncio.wait_for(owner_started.wait(), timeout=2)
        retry_task = asyncio.create_task(events.process_run(retry, run_id))
        await asyncio.wait_for(retry_started.wait(), timeout=2)
        if interruption == "budget":
            interrupt_owner.set()
            await owner_task
        else:
            owner_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await owner_task
        assert final.scalar(select(OnlineEvalClaim.rule_id).where(
            OnlineEvalClaim.rule_id == first_id, OnlineEvalClaim.run_id == run_id,
            OnlineEvalClaim.completed.is_(False),
            OnlineEvalClaim.claimed_at < now() - events.ONLINE_LEASE)) == first_id
        release_retry.set()
        await retry_task
        assert not retry.get(Run, run_id).followup_processed
        assert not dispatched
        await events.process_run(final, run_id)
        assert final.get(Run, run_id).followup_processed
        assert final.scalar(select(func.count()).select_from(Feedback)) == 2
        assert len(dispatched) == 1


async def test_cancelled_multi_rule_retry_keeps_completed_scores(client, database, monkeypatch):
    agent = client.post("/v1/agents", json={"name": "agent"}).json()
    with database() as session:
        run = Run(project_id="test-one", agent_id=agent["id"], input="x", status="completed")
        rules = [OnlineEvalRule(project_id="test-one", agent_id=agent["id"], name=str(i),
                                scorer="contains", expected=str(i), sample_rate=1, enabled=True,
                                created_at=now() + timedelta(seconds=i))
                 for i in range(2)]
        session.add_all([run, *rules])
        session.commit()
        run_id = run.id

    started = asyncio.Event()
    calls = []

    async def score(scorer, actual, expected, **kwargs):
        calls.append(expected)
        if expected == "1" and calls.count("1") == 1:
            started.set()
            await asyncio.Event().wait()
        return 1.0

    monkeypatch.setattr(evals, "score", score)
    with database() as session:
        task = asyncio.create_task(events.online_evaluate(session, session.get(Run, run_id)))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await events.online_evaluate(session, session.get(Run, run_id))
        assert calls == ["0", "1", "1"]
        assert session.scalar(select(func.count()).select_from(Feedback)) == 2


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
