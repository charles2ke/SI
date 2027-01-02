import asyncio
import json
from datetime import UTC, datetime, timedelta

import pytest
from redis.exceptions import RedisError
from sqlalchemy import func, select

from si import agents
from si.agents import AgentExecutor, cancel_run, recover_runs, resume_run
from si.agents.tools import RegisteredTool
from si.db import Agent, Audit, Memory, Run, Span, Webhook, WebhookDelivery, as_utc, now
from si.models import ChatResponse, ToolCall, ToolSpec


def response(content="", calls=None):
    return ChatResponse(content=content, model="mock", tool_calls=calls or [], input_tokens=1, output_tokens=1)


def make_agent(database, project_id="test-one", **kwargs):
    with database() as session:
        agent = Agent(project_id=project_id, name=kwargs.pop("name", "Agent"), **kwargs)
        session.add(agent)
        session.commit()
        return agent.id


def make_run(database, agent_id, project_id="test-one", **kwargs):
    with database() as session:
        run = Run(project_id=project_id, agent_id=agent_id, input=kwargs.pop("input", "hello"), **kwargs)
        session.add(run)
        session.commit()
        return run.id


class CancelDuringCall:
    """Simulates a user cancelling while the model request is in flight."""

    def __init__(self, database, run_id, result):
        self.database = database
        self.run_id = run_id
        self.result = result
        self.calls = 0

    async def chat(self, request):
        self.calls += 1
        with self.database() as other:
            assert cancel_run(other, self.run_id).status == "cancelling"
            other.commit()
        return self.result


class Blocked:
    """A model call that stays in flight until the test releases it."""

    def __init__(self, result):
        self.result = result
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def chat(self, request):
        self.entered.set()
        await self.release.wait()
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def expire_lease(database, run_id):
    """What the database looks like once a run's executor stopped renewing its lease."""
    with database() as session:
        session.get(Run, run_id).lease_expires_at = now() - timedelta(seconds=1)
        session.commit()


class Queue:
    def __init__(self):
        self.jobs = []

    async def enqueue_job(self, name, run_id, **options):
        self.jobs.append((name, run_id, options))


@pytest.mark.parametrize("sensitive, calls", [
    (False, []),
    (False, [ToolCall(id="a", name="tool", arguments={})]),
    (True, [ToolCall(id="a", name="tool", arguments={})]),
])
async def test_running_executor_stops_at_next_checkpoint(database, sensitive, calls):
    agent_id = make_agent(database, tools=["tool"])
    run_id = make_run(database, agent_id, session_id="s")
    executed = []

    async def handler(arguments):
        executed.append(arguments)
        return "ran"

    tool = RegisteredTool(ToolSpec(name="tool", description="", parameters={}, sensitive=sensitive), handler)
    gateway = CancelDuringCall(database, run_id, response("final", calls))
    with database() as session:
        result = await AgentExecutor(session, gateway, tools={"tool": tool}).run(run_id)
        assert result.status == "cancelled"
        assert result.error == "Cancelled by request"
        assert result.output is None and result.pending_tool is None
        assert [event["type"] for event in result.events][-2:] == ["model_response", "cancelled"]
        assert result.events[-1]["data"] == {"previous_status": "running"}
        assert session.scalar(select(func.count()).select_from(Memory)) == 0
    assert executed == [] and gateway.calls == 1


async def test_cancelled_queued_run_is_never_claimed(database):
    agent_id = make_agent(database)
    run_id = make_run(database, agent_id)

    class NoCalls:
        async def chat(self, request):
            raise AssertionError("Cancelled run reached the model")

    with database() as session:
        assert cancel_run(session, run_id).status == "cancelled"
        session.commit()
        assert (await AgentExecutor(session, NoCalls()).run(run_id)).status == "cancelled"


async def test_executor_failure_after_cancel_request_is_cancelled(database):
    agent_id = make_agent(database)
    run_id = make_run(database, agent_id)

    class FailingAfterCancel:
        async def chat(self, request):
            with database() as other:
                cancel_run(other, run_id)
                other.commit()
            raise RuntimeError("provider unavailable")

    with database() as session:
        result = await AgentExecutor(session, FailingAfterCancel()).run(run_id)
        assert result.status == "cancelled"
        assert "failed" not in [event["type"] for event in result.events]


@pytest.mark.parametrize("stale_result", [
    response(calls=[ToolCall(id="a", name="tool", arguments={})]),
    RuntimeError("provider unavailable"),
])
async def test_stale_executor_leaves_reclaimed_run_alone(database, monkeypatch, stale_result):
    from worker.main import startup

    monkeypatch.setattr("worker.main.SessionLocal", database)
    run_id = make_run(database, make_agent(database, tools=["tool"]))
    executed = []

    async def handler(arguments):
        executed.append(arguments)
        return "ran"

    tools = {"tool": RegisteredTool(ToolSpec(name="tool", description="", parameters={}), handler)}
    stale, current = Blocked(stale_result), Blocked(response("fresh"))
    with database() as first, database() as second:
        old = asyncio.create_task(AgentExecutor(first, stale, tools=tools).run(run_id))
        await stale.entered.wait()
        # Its lease expires, so a worker interrupts the run; a user resumes it.
        expire_lease(database, run_id)
        await startup({"redis": Queue()})
        with database() as session:
            resume_run(session, run_id)
            session.commit()
        new = asyncio.create_task(AgentExecutor(second, current, tools=tools).run(run_id))
        await current.entered.wait()
        stale.release.set()
        await old
        current.release.set()
        await new
    with database() as session:
        result = session.get(Run, run_id)
        assert executed == []
        assert (result.status, result.output, result.error, result.steps) == ("completed", "fresh", None, 1)
        assert [event["type"] for event in result.events] == [
            "started", "interrupted", "resumed", "started", "model_response", "completed"]
        assert [message["role"] for message in result.messages] == ["system", "user", "assistant"]


async def test_interrupted_executor_keeps_late_result_out_of_run(database, monkeypatch):
    from worker.main import startup

    monkeypatch.setattr("worker.main.SessionLocal", database)
    run_id = make_run(database, make_agent(database))
    gateway = Blocked(response("late"))
    with database() as session:
        task = asyncio.create_task(AgentExecutor(session, gateway).run(run_id))
        await gateway.entered.wait()
        expire_lease(database, run_id)
        await startup({"redis": Queue()})
        gateway.release.set()
        await task
    with database() as session:
        result = session.get(Run, run_id)
        assert (result.status, result.output, result.steps) == ("interrupted", None, 0)
        assert [event["type"] for event in result.events] == ["started", "interrupted"]
        assert [message["role"] for message in result.messages] == ["system", "user"]
        # The call still happened, so it is traced even though the run ignores it.
        assert session.scalar(select(func.count()).select_from(Span).where(Span.run_id == run_id)) == 1


async def test_worker_cancellation_persists_failure_webhook(database):
    run_id = make_run(database, make_agent(database))
    with database() as session:
        session.add(Webhook(project_id="test-one", url="https://hooks.example/",
                            events=["run.failed"], secret="secret"))
        session.commit()
    gateway = Blocked(response("late"))
    with database() as session:
        task = asyncio.create_task(AgentExecutor(session, gateway).run(run_id))
        await gateway.entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    with database() as session:
        run = session.get(Run, run_id)
        delivery = session.scalar(select(WebhookDelivery).where(
            WebhookDelivery.run_id == run_id))
        assert run.status == "interrupted"
        assert delivery.event == "run.failed"
        assert json.loads(delivery.body)["data"]["status"] == "interrupted"


async def test_worker_cancellation_does_not_settle_evaluation_case(database):
    run_id = make_run(database, make_agent(database), followup_processed=True)
    with database() as session:
        session.add(Webhook(project_id="test-one", url="https://hooks.example/",
                            events=["run.failed"], secret="secret"))
        session.commit()
    gateway = Blocked(response("late"))
    with database() as session:
        task = asyncio.create_task(AgentExecutor(session, gateway).run(run_id))
        await gateway.entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    with database() as session:
        run = session.get(Run, run_id)
        assert run.status == "interrupted"
        assert run.followup_processed is True
        assert session.scalar(select(func.count()).select_from(WebhookDelivery).where(
            WebhookDelivery.run_id == run_id)) == 0


async def test_direct_recovery_commits_interrupted_failure_followup(database):
    run_id = make_run(database, make_agent(database), status="running")
    with database() as session:
        session.add(Webhook(project_id="test-one", url="https://hooks.example/",
                            events=["run.failed"], secret="secret"))
        session.commit()
        session.get(Run, run_id).lease_expires_at = now() - timedelta(seconds=1)
        session.commit()

    with database() as session:
        settled, _ = recover_runs(session)
        assert [run.id for run in settled] == [run_id]

    with database() as session:
        run = session.get(Run, run_id)
        delivery = session.scalar(select(WebhookDelivery).where(
            WebhookDelivery.run_id == run_id))
        assert run.status == "interrupted"
        assert run.followup_processed is True
        assert delivery.event == "run.failed"


async def test_direct_recovery_does_not_settle_evaluation_case(database):
    run_id = make_run(
        database, make_agent(database), status="running", followup_processed=True,
    )
    with database() as session:
        session.add(Webhook(project_id="test-one", url="https://hooks.example/",
                            events=["run.failed"], secret="secret"))
        session.commit()
        session.get(Run, run_id).lease_expires_at = now() - timedelta(seconds=1)
        session.commit()

    with database() as session:
        settled, _ = recover_runs(session)
        assert [run.id for run in settled] == [run_id]

    with database() as session:
        run = session.get(Run, run_id)
        assert run.status == "interrupted"
        assert run.followup_processed is True
        assert session.scalar(select(func.count()).select_from(WebhookDelivery).where(
            WebhookDelivery.run_id == run_id)) == 0


async def test_recovery_requeues_unprocessed_terminal_followups(database, monkeypatch):
    from worker.main import startup

    monkeypatch.setattr("worker.main.SessionLocal", database)
    run_id = make_run(database, make_agent(database), status="completed", output="done")
    with database() as session:
        session.add(Webhook(project_id="test-one", url="https://hooks.example/",
                            events=["run.completed"], secret="secret"))
        session.commit()
    queued = []

    async def enqueue(name, *args):
        queued.append((name, *args))

    monkeypatch.setattr("si.events.enqueue", enqueue)
    await startup({"redis": Queue()})
    assert queued == [("process_run", run_id)]
    with database() as session:
        run = session.get(Run, run_id)
        assert run.followup_processed is False
        assert run.followup_attempted_at is not None


async def test_deleted_run_drops_late_trace_and_settlement(client, database, monkeypatch):
    from worker.main import startup

    monkeypatch.setattr("worker.main.SessionLocal", database)
    agent_id = make_agent(database)
    run_id = make_run(database, agent_id)
    gateway = Blocked(response("late"))
    with database() as session:
        task = asyncio.create_task(AgentExecutor(session, gateway).run(run_id))
        await gateway.entered.wait()
        expire_lease(database, run_id)
        await startup({"redis": Queue()})
        deleted = client.delete(f"/v1/agents/{agent_id}")
        assert deleted.status_code == 204, deleted.text
        gateway.release.set()
        assert await task is None
    with database() as session:
        assert session.get(Run, run_id) is None
        assert session.scalar(select(func.count()).select_from(Span).where(Span.run_id == run_id)) == 0


@pytest.mark.parametrize("status", ["queued", "waiting_approval", "interrupted"])
def test_cancel_paused_runs_immediately_and_idempotently(client, database, status):
    agent_id = make_agent(database)
    pending = {"id": "a", "name": "python", "arguments": {}, "approved": None, "remaining": []}
    run_id = make_run(database, agent_id, status=status,
                      pending_tool=pending if status != "queued" else None)
    cancelled = client.post(f"/v1/runs/{run_id}/cancel")
    assert cancelled.status_code == 200, cancelled.text
    body = cancelled.json()
    assert body["status"] == "cancelled"
    assert body["error"] == "Cancelled by request"
    assert body["pending_tool"] is None
    assert body["events"][-1]["type"] == "cancelled"
    assert body["events"][-1]["data"] == {"previous_status": status}
    again = client.post(f"/v1/runs/{run_id}/cancel").json()
    assert again["status"] == "cancelled" and len(again["events"]) == len(body["events"])
    with database() as session:
        assert session.scalar(select(func.count()).select_from(Audit).where(
            Audit.action == "run.cancel", Audit.resource_id == run_id)) == 2
    stream = client.get(f"/v1/runs/{run_id}/events")
    assert '"cancelled"' in stream.text and stream.text.endswith("data: [DONE]\n\n")


def test_cancel_running_run_requests_cooperative_stop(client, database):
    agent_id = make_agent(database)
    run_id = make_run(database, agent_id, status="running")
    for _ in range(2):
        response = client.post(f"/v1/runs/{run_id}/cancel")
        assert response.status_code == 200
        assert response.json()["status"] == "cancelling"
        assert response.json()["events"] == []


@pytest.mark.parametrize("status", ["completed", "failed"])
def test_cancel_finished_run_conflicts(client, database, status):
    run_id = make_run(database, make_agent(database), status=status)
    response = client.post(f"/v1/runs/{run_id}/cancel")
    assert response.status_code == 409
    assert status in response.json()["detail"]


def test_run_lifecycle_actions_are_scoped_and_role_checked(client, database):
    run_id = make_run(database, make_agent(database), status="interrupted")
    for action in ("cancel", "resume"):
        assert client.post(f"/v1/runs/{run_id}/{action}", headers={"x-api-key": "viewer"}).status_code == 403
        assert client.post(f"/v1/runs/{run_id}/{action}", headers={"x-api-key": "other"}).status_code == 404
    with database() as session:
        assert session.get(Run, run_id).status == "interrupted"


def test_resume_requires_fresh_approval_for_in_flight_sensitive_tool(client, database):
    agent_id = make_agent(database, tools=["memory_store"])
    call = {"id": "call-1", "name": "memory_store", "arguments": {"content": "remember me"}}
    run_id = make_run(
        database, agent_id, status="interrupted", session_id="s1", steps=1,
        error="Worker interrupted; inspect persisted events before retrying",
        messages=[
            {"role": "system", "content": "You are helpful."},
            {"role": "user", "content": "hello"},
            {"role": "assistant", "content": "", "tool_calls": [call]},
        ],
        pending_tool={**call, "approved": True, "remaining": []},
    )
    resumed = client.post(f"/v1/runs/{run_id}/resume", json={"background": False})
    assert resumed.status_code == 200, resumed.text
    body = resumed.json()
    assert body["status"] == "waiting_approval"
    assert body["error"] is None
    assert "claim_id" not in body
    assert body["pending_tool"]["approved"] is None
    assert [event["type"] for event in body["events"]][-3:] == ["resumed", "started", "approval_required"]
    assert body["events"][-3]["data"] == {"pending_tool": "memory_store"}
    with database() as session:
        assert session.scalar(select(func.count()).select_from(Memory)) == 0

    approved = client.post(f"/v1/runs/{run_id}/approve", json={"approved": True})
    assert approved.json()["status"] == "completed", approved.text
    with database() as session:
        stored = session.scalars(select(Memory.content).where(Memory.content == "remember me")).all()
        assert stored == ["remember me"]


def test_resume_enqueues_by_default_and_rejects_other_states(client, database, monkeypatch):
    enqueued = []

    async def enqueue(run_id):
        enqueued.append(run_id)

    monkeypatch.setattr("si.main.enqueue_run", enqueue)
    agent_id = make_agent(database)
    run_id = make_run(database, agent_id, status="interrupted")
    resumed = client.post(f"/v1/runs/{run_id}/resume")
    assert resumed.status_code == 200
    assert resumed.json()["status"] == "queued"
    assert enqueued == [run_id]
    conflict = client.post(f"/v1/runs/{run_id}/resume")
    assert conflict.status_code == 409
    assert "queued" in conflict.json()["detail"]


def test_approve_conflict_is_reported_not_server_error(client, database):
    run_id = make_run(database, make_agent(database), status="waiting_approval", pending_tool=None)
    response = client.post(f"/v1/runs/{run_id}/approve", json={"approved": True})
    assert response.status_code == 409


def test_list_runs_filters_orders_and_omits_transcripts(client, database):
    first_agent = make_agent(database, name="First")
    second_agent = make_agent(database, name="Second")
    start = datetime(2025, 1, 1, tzinfo=UTC)
    oldest = make_run(database, first_agent, status="completed", created_at=start,
                      messages=[{"role": "user", "content": "secret transcript"}],
                      events=[{"type": "completed", "data": {}}])
    middle = make_run(database, first_agent, status="failed", created_at=start + timedelta(minutes=1))
    newest = make_run(database, second_agent, status="completed", session_id="chat",
                      created_at=start + timedelta(minutes=2))
    make_run(database, make_agent(database, project_id="test-two"), project_id="test-two")

    def ids(**params):
        response = client.get("/v1/runs", params=params)
        assert response.status_code == 200, response.text
        return [run["id"] for run in response.json()]

    listed = client.get("/v1/runs").json()
    assert [run["id"] for run in listed] == [newest, middle, oldest]
    assert "messages" not in listed[0] and "events" not in listed[0] and "claim_id" not in listed[0]
    assert "secret transcript" not in client.get("/v1/runs").text
    assert ids(agent_id=first_agent) == [middle, oldest]
    assert ids(status="completed") == [newest, oldest]
    assert ids(session_id="chat") == [newest]
    assert ids(limit=1) == [newest]
    assert client.get("/v1/runs", params={"status": "unknown"}).status_code == 422
    assert client.get("/v1/runs", params={"limit": 0}).status_code == 422


async def test_executor_cancellation_finishes_requested_cancellation(database):
    run_id = make_run(database, make_agent(database))

    class CancelledByWorker:
        async def chat(self, request):
            with database() as other:
                run = other.get(Run, run_id)
                run.status = "cancelling"
                other.commit()
            raise asyncio.CancelledError

    with database() as session, pytest.raises(asyncio.CancelledError):
        await AgentExecutor(session, CancelledByWorker()).run(run_id)
    with database() as session:
        run = session.get(Run, run_id)
        assert run.status == "cancelled"
        assert run.events[-1]["type"] == "cancelled"


async def test_worker_ignores_runs_that_are_not_queued(database, monkeypatch):
    from worker.main import execute_agent

    run_id = make_run(database, make_agent(database), status="interrupted")

    async def never(session, identity):
        raise AssertionError("Interrupted runs must be resumed explicitly")

    monkeypatch.setattr("worker.main.SessionLocal", database)
    monkeypatch.setattr("si.agents.execute_run", never)
    await execute_agent({}, run_id)


async def test_worker_startup_recovers_each_status(database, monkeypatch):
    from worker.main import startup

    agent_id = make_agent(database)
    running = make_run(database, agent_id, status="running")
    cancelling = make_run(database, agent_id, status="cancelling")
    queued = make_run(database, agent_id, status="queued",
                      created_at=now() - timedelta(minutes=2))
    make_run(database, agent_id, status="queued")  # Its queue job has not had time to start.
    waiting = make_run(database, agent_id, status="waiting_approval")

    queue = Queue()
    monkeypatch.setattr("worker.main.SessionLocal", database)
    await startup({"redis": queue})
    assert [job[:2] for job in queue.jobs] == [("execute_agent", queued)]
    assert queue.jobs[0][2]["_job_id"].startswith(f"recover:{queued}:")
    # The job is not sent again while it may still be waiting in the queue.
    await startup({"redis": queue})
    assert len(queue.jobs) == 1
    with database() as session:
        assert session.get(Run, running).status == "interrupted"
        assert session.get(Run, running).events[-1]["type"] == "interrupted"
        assert session.get(Run, cancelling).status == "cancelled"
        assert session.get(Run, queued).status == "queued"
        assert session.get(Run, waiting).status == "waiting_approval"


@pytest.mark.parametrize("error", [RedisError("unavailable"), OSError("unavailable")])
async def test_recovery_continues_after_queue_error(database, monkeypatch, error):
    from worker.main import startup

    monkeypatch.setattr("worker.main.SessionLocal", database)
    agent_id = make_agent(database)
    old = now() - timedelta(minutes=2)
    failed = make_run(database, agent_id, created_at=old)
    later = make_run(database, agent_id, created_at=old + timedelta(seconds=1))
    completed = make_run(database, agent_id, status="completed", output="done")
    with database() as session:
        session.add(Webhook(project_id="test-one", url="https://hooks.example/",
                            events=["run.completed"], secret="secret"))
        session.commit()
    followups = []

    async def enqueue(name, *args):
        followups.append((name, *args))

    monkeypatch.setattr("si.events.enqueue", enqueue)

    class FailingQueue(Queue):
        async def enqueue_job(self, name, run_id, **options):
            if run_id == failed:
                raise error
            await super().enqueue_job(name, run_id, **options)

    queue = FailingQueue()
    await startup({"redis": queue})
    assert [job[1] for job in queue.jobs] == [later]
    assert followups == [("process_run", completed)]
    with database() as session:
        assert session.get(Run, failed).lease_expires_at is None
        assert session.get(Run, later).lease_expires_at is not None
    retry = Queue()
    await startup({"redis": retry})
    assert [job[1] for job in retry.jobs] == [failed]


async def test_failed_enqueue_preserves_a_newer_recovery_lease(database, monkeypatch):
    from worker.main import startup

    monkeypatch.setattr("worker.main.SessionLocal", database)
    run_id = make_run(database, make_agent(database),
                      created_at=now() - timedelta(minutes=2))
    newer = now() + timedelta(minutes=10)

    class ChangedLeaseQueue:
        async def enqueue_job(self, name, queued_id, **options):
            with database() as session:
                session.get(Run, queued_id).lease_expires_at = newer
                session.commit()
            raise RedisError("unavailable")

    await startup({"redis": ChangedLeaseQueue()})
    with database() as session:
        assert as_utc(session.get(Run, run_id).lease_expires_at) == newer


async def test_recovery_leaves_runs_with_a_live_lease_alone(database, monkeypatch):
    from worker.main import startup

    monkeypatch.setattr("worker.main.SessionLocal", database)
    run_id = make_run(database, make_agent(database))
    gateway = Blocked(response("done"))
    with database() as session:
        task = asyncio.create_task(AgentExecutor(session, gateway).run(run_id))
        await gateway.entered.wait()
        await startup({"redis": Queue()})  # Another worker starts while this one is busy.
        gateway.release.set()
        await task
    with database() as session:
        run = session.get(Run, run_id)
        assert (run.status, run.output) == ("completed", "done")


async def test_heartbeat_renews_the_lease_until_the_run_changes_owner(database, monkeypatch):
    monkeypatch.setattr(agents, "HEARTBEAT_SECONDS", 0.01)
    renewed = asyncio.Event()
    loop = asyncio.get_running_loop()
    renew = agents.renew_lease

    def spy(*args):
        result = renew(*args)
        loop.call_soon_threadsafe(renewed.set)
        return result

    run_id = make_run(database, make_agent(database))
    gateway = Blocked(response("done"))
    with database() as session:
        task = asyncio.create_task(AgentExecutor(session, gateway).run(run_id))
        await gateway.entered.wait()
        expire_lease(database, run_id)
        monkeypatch.setattr(agents, "renew_lease", spy)
        await asyncio.wait_for(renewed.wait(), 5)
        with database() as other:
            run = other.get(Run, run_id)
            assert as_utc(run.lease_expires_at) > now()
            claim = run.claim_id
            assert renew(database, run_id, "someone-else") is False
        gateway.release.set()
        await task
    assert renew(database, run_id, claim) is False  # Finished runs keep no lease alive.


async def test_concurrent_workers_execute_a_run_once(database):
    with database() as session:
        if session.get_bind().dialect.name != "postgresql":
            pytest.skip("Needs independent database connections")
    agent_id = make_agent(database)
    run_ids = [make_run(database, agent_id) for _ in range(5)]
    calls = []

    class Counting:
        async def chat(self, request):
            calls.append(request)
            await asyncio.sleep(0.02)
            return response("done")

    def worker():
        async def drain():
            async def one(run_id):
                with database() as session:
                    await AgentExecutor(session, Counting()).run(run_id)
            await asyncio.gather(*(one(run_id) for run_id in run_ids))
        asyncio.run(drain())

    await asyncio.gather(*(asyncio.to_thread(worker) for _ in range(4)))
    assert len(calls) == len(run_ids)
    with database() as session:
        for run_id in run_ids:
            run = session.get(Run, run_id)
            assert (run.status, run.steps) == ("completed", 1)
            assert [event["type"] for event in run.events].count("started") == 1


async def test_concurrent_recovery_settles_each_run_once(database):
    with database() as session:
        if session.get_bind().dialect.name != "postgresql":
            pytest.skip("Needs independent database connections")
    agent_id = make_agent(database)
    abandoned = {make_run(database, agent_id, status="running") for _ in range(10)}
    old = now() - timedelta(minutes=5)
    waiting = {make_run(database, agent_id, created_at=old) for _ in range(10)}

    def recover():
        with database() as session:
            settled, queued = recover_runs(session)
            return [run.id for run in settled], [run_id for run_id, _ in queued]

    results = await asyncio.gather(*(asyncio.to_thread(recover) for _ in range(4)))
    assert sorted(item for settled, _ in results for item in settled) == sorted(abandoned)
    assert sorted(item for _, queued in results for item in queued) == sorted(waiting)
