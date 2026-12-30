import asyncio
import json
from dataclasses import replace
from datetime import timedelta

import httpx2
import pytest
from sqlalchemy import func, select

from si import events
from si.config import settings
from si.db import Agent, AlertRule, Audit, Run, Webhook, WebhookDelivery, as_utc, now

DEVELOPER = {"x-api-key": "developer"}
OTHER = {"x-api-key": "other"}
DATA = {"value": 1}


@pytest.fixture
def receiver(monkeypatch):
    """A receiver whose next answers can be set; it records every request."""
    class Receiver:
        def __init__(self):
            self.answers = []
            self.requests = []

    state = Receiver()

    async def fetch(url, **kwargs):
        state.requests.append({"url": url, **kwargs})
        await asyncio.sleep(0)
        status = state.answers.pop(0) if state.answers else 200
        kwargs["response_status"].append(status)
        if status >= 300:
            request = httpx2.Request("POST", url)
            raise httpx2.HTTPStatusError("no", request=request,
                                         response=httpx2.Response(status, request=request))
        return {}

    async def enqueue(name, *args):
        pass

    monkeypatch.setattr(events, "safe_fetch", fetch)
    monkeypatch.setattr(events, "enqueue", enqueue)
    monkeypatch.setenv("HTTP_ALLOWED_HOSTS", "hooks.example")
    return state


def add_hook(database, **values):
    with database() as session:
        hook = Webhook(project_id="test-one", url="https://hooks.example/", events=["*"],
                       secret="secret", **values)
        session.add(hook)
        session.commit()
        return hook.id


async def queue(database, **options):
    with database() as session:
        await events.dispatch(session, "test-one", "eval.completed", DATA, **options)
        return session.scalar(select(WebhookDelivery.id).order_by(
            WebhookDelivery.created_at.desc()).limit(1))


def read(database, delivery_id):
    with database() as session:
        return session.get(WebhookDelivery, delivery_id)


def make_due(database, delivery_id, **values):
    with database() as session:
        delivery = session.get(WebhookDelivery, delivery_id)
        for name, value in {"next_attempt_at": now(), **values}.items():
            setattr(delivery, name, value)
        session.commit()


def postgres_only(database):
    with database() as session:
        if session.get_bind().dialect.name != "postgresql":
            pytest.skip("Needs independent database connections")


def test_backoff_grows_and_is_capped():
    assert [events.backoff(n).total_seconds() for n in range(1, 6)] == [30, 120, 480, 1920, 7680]
    assert events.backoff(6) == events.backoff(500) == timedelta(hours=6)


async def test_retry_keeps_event_id_and_body_and_is_signed(database, receiver):
    add_hook(database)
    receiver.answers = [503]
    delivery_id = await queue(database)
    assert await events.deliver_due(database) == 0
    delivery = read(database, delivery_id)
    assert (delivery.status, delivery.attempts, delivery.last_status) == ("pending", 1, 503)
    assert timedelta(seconds=20) < as_utc(delivery.next_attempt_at) - now() < timedelta(seconds=31)
    # Not due yet, so another poll sends nothing.
    assert await events.deliver_due(database) == 0 and len(receiver.requests) == 1

    make_due(database, delivery_id)
    assert await events.deliver_due(database) == 1
    delivery = read(database, delivery_id)
    assert (delivery.status, delivery.attempts, delivery.last_error) == ("delivered", 2, None)
    first, second = receiver.requests
    assert first["content"] == second["content"]
    assert first["headers"]["X-SI-Event-Id"] == second["headers"]["X-SI-Event-Id"]
    assert json.loads(second["content"])["id"] == second["headers"]["X-SI-Event-Id"]
    assert [item["headers"]["X-SI-Delivery-Attempt"] for item in receiver.requests] == ["1", "2"]
    assert second["headers"]["X-SI-Signature"] == events.sign(
        "secret", second["headers"]["X-SI-Timestamp"], second["content"])


async def test_retries_are_bounded_then_dead_audited_and_replayable(
        client, database, receiver, monkeypatch):
    monkeypatch.setattr(events, "settings", replace(settings, webhook_max_attempts=2))
    hook_id = add_hook(database)
    receiver.answers = [500, 500]
    delivery_id = await queue(database)
    await events.deliver_due(database)
    make_due(database, delivery_id)
    await events.deliver_due(database)
    dead = client.get("/v1/webhook-deliveries", params={"status": "dead"}).json()
    assert [item["id"] for item in dead] == [delivery_id]
    assert dead[0]["attempts"] == dead[0]["max_attempts"] == 2
    assert dead[0]["last_error"] == "Receiver returned HTTP 500"
    assert dead[0]["next_attempt_at"] is None and "body" not in dead[0]
    make_due(database, delivery_id)
    assert await events.deliver_due(database) == 0 and len(receiver.requests) == 2

    replayed = client.post(f"/v1/webhook-deliveries/{delivery_id}/replay")
    assert replayed.status_code == 200, replayed.text
    assert (replayed.json()["status"], replayed.json()["max_attempts"]) == ("pending", 4)
    assert client.post(f"/v1/webhook-deliveries/{delivery_id}/replay").status_code == 409
    assert await events.deliver_due(database) == 1
    assert len({item["headers"]["X-SI-Event-Id"] for item in receiver.requests}) == 1
    with database() as session:
        actions = session.scalars(select(Audit.action).where(
            Audit.resource_id == delivery_id).order_by(Audit.created_at)).all()
    assert actions == ["webhook.dead", "webhook.replay"]
    client.patch(f"/v1/webhooks/{hook_id}", json={"enabled": False})
    assert client.post(f"/v1/webhook-deliveries/{delivery_id}/replay").status_code == 409


async def test_deliveries_are_admin_only_scoped_and_paged(client, database, receiver):
    hook_id = add_hook(database)
    ids = [await queue(database) for _ in range(3)]
    path = "/v1/webhook-deliveries"
    assert client.get(path, headers=DEVELOPER).status_code == 403
    assert client.get(path, headers=OTHER).json() == []
    assert client.post(f"{path}/{ids[0]}/replay", headers=OTHER).status_code == 404
    assert client.post(f"{path}/{ids[0]}/replay", headers=DEVELOPER).status_code == 403
    first = client.get(path, params={"limit": 2, "webhook_id": hook_id}).json()
    rest = client.get(path, params={"before": first[-1]["id"]}).json()
    assert {item["id"] for item in first + rest} == set(ids) and len(rest) == 1
    assert client.get(path, params={"status": "nope"}).status_code == 422
    assert client.delete(f"/v1/webhooks/{hook_id}").status_code == 204
    assert client.get(path).json() == []


async def test_disabled_webhook_stops_pending_deliveries(client, database, receiver):
    hook_id = add_hook(database)
    delivery_id = await queue(database)
    client.patch(f"/v1/webhooks/{hook_id}", json={"enabled": False})
    assert await events.deliver_due(database) == 0
    assert receiver.requests == []
    assert read(database, delivery_id).status == "dead"
    assert "disabled" in read(database, delivery_id).last_error


async def test_disabled_test_hook_only_allows_reserved_test_not_replay(client, database, receiver):
    hook_id = add_hook(database, enabled=False)
    assert client.post(f"/v1/webhooks/{hook_id}/test").json()["delivered"] is True
    with database() as session:
        delivery_id = session.scalar(select(WebhookDelivery.id))
    client.patch(f"/v1/webhooks/{hook_id}", json={"enabled": True})
    assert client.post(f"/v1/webhook-deliveries/{delivery_id}/replay").status_code == 200
    client.patch(f"/v1/webhooks/{hook_id}", json={"enabled": False})
    assert await events.deliver_due(database) == 0
    assert len(receiver.requests) == 1
    assert read(database, delivery_id).status == "dead"


async def test_worker_crash_during_an_attempt(database, receiver, monkeypatch):
    add_hook(database)
    delivery_id = await queue(database)

    async def crash(hook, delivery):
        raise asyncio.CancelledError

    with monkeypatch.context() as patch, database() as session:
        patch.setattr(events, "_send", crash)
        with pytest.raises(asyncio.CancelledError):
            await events.attempt_delivery(session, delivery_id)
    # Its claim still holds, so nobody sends the event until that expires.
    assert await events.deliver_due(database) == 0
    make_due(database, delivery_id)
    assert await events.deliver_due(database) == 1

    # A crash during the last attempt ends the delivery instead of retrying forever.
    delivery_id = await queue(database)
    make_due(database, delivery_id, attempts=6, max_attempts=6)
    assert await events.deliver_due(database) == 0
    assert read(database, delivery_id).status == "dead"
    assert len(receiver.requests) == 1


async def test_run_event_survives_redis_outage(database, receiver, monkeypatch):
    add_hook(database)

    async def down(name, *args):
        raise ConnectionError("redis is down")

    monkeypatch.setattr(events, "enqueue", down)
    with database() as session:
        agent = Agent(project_id="test-one", name="A")
        session.add(agent)
        session.flush()
        run = Run(project_id="test-one", agent_id=agent.id, input="x", status="completed")
        session.add(run)
        session.commit()
        await events.run_finished(session, run)
        # The job reached Redis after all: the same event is not stored twice.
        await events.process_run(session, run.id)
    assert await events.deliver_due(database) == 1
    assert json.loads(receiver.requests[0]["content"])["event"] == "run.completed"


async def test_concurrent_workers_send_each_delivery_once(database, receiver):
    postgres_only(database)
    add_hook(database)
    for _ in range(30):
        await queue(database)
    counts = await asyncio.gather(*(
        asyncio.to_thread(lambda: asyncio.run(events.deliver_due(database))) for _ in range(4)))
    assert sum(counts) == 30
    ids = [item["headers"]["X-SI-Event-Id"] for item in receiver.requests]
    assert len(ids) == len(set(ids)) == 30


async def test_concurrent_alert_checks_notify_once(database, receiver):
    postgres_only(database)
    add_hook(database)
    with database() as session:
        agent = Agent(project_id="test-one", name="A")
        session.add(agent)
        session.flush()
        session.add(Run(project_id="test-one", agent_id=agent.id, input="x", status="failed"))
        session.add(AlertRule(project_id="test-one", name="Errors", metric="error_rate",
                              threshold=0.5, window_minutes=60))
        session.commit()

    def check():
        with database() as session:
            return asyncio.run(events.check_alerts(session))

    assert sum(await asyncio.gather(*(asyncio.to_thread(check) for _ in range(6)))) == 1
    with database() as session:
        assert session.scalar(select(func.count()).select_from(WebhookDelivery)) == 1


def test_invalid_attempt_limit_is_reported():
    problems = replace(settings, webhook_max_attempts=0).problems()
    assert any("SI_WEBHOOK_MAX_ATTEMPTS" in item for item in problems)
