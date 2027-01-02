import asyncio

import pytest
from arq.worker import func
from worker import main

from si import events


class FakeLockRedis:
    def __init__(self):
        self.clock = 0
        self.value = None
        self.expires = 0
        self.ttl = None

    async def set(self, key, token, *, ex, nx):
        assert key == "si:webhook-delivery-lock" and nx
        if self.value is not None and self.clock < self.expires:
            return None
        self.value = token
        self.ttl = ex
        self.expires = self.clock + ex
        return True

    async def eval(self, script, count, key, token):
        assert script == (
            "if redis.call('get', KEYS[1]) == ARGV[1] then "
            "return redis.call('del', KEYS[1]) else return 0 end"
        )
        assert count == 1 and key == "si:webhook-delivery-lock"
        if self.clock < self.expires and self.value == token:
            self.value = None
            return 1
        return 0


async def test_webhook_lock_outlives_both_arq_timeouts(monkeypatch):
    entered, release = asyncio.Event(), asyncio.Event()

    async def blocked(factory):
        entered.set()
        await release.wait()
        return 1

    monkeypatch.setattr(events, "deliver_due", blocked)
    redis = FakeLockRedis()
    first = asyncio.create_task(main.deliver_webhooks({"redis": redis}))
    try:
        await entered.wait()
        cron_job = next(job for job in main.WorkerSettings.cron_jobs
                        if job.coroutine is main.deliver_webhooks)
        queued_job = next(job for job in map(func, main.WorkerSettings.functions)
                          if job.coroutine is main.deliver_webhooks)
        for job in (queued_job, cron_job):
            timeout = (main.WorkerSettings.job_timeout if job.timeout_s is None
                       else job.timeout_s)
            assert redis.ttl > timeout
        redis.clock = main.WorkerSettings.job_timeout - 1
        assert await main.deliver_webhooks({"redis": redis}) == 0
    finally:
        release.set()
        assert await first == 1
    assert redis.value is None


async def test_webhook_lock_release_does_not_delete_successor(monkeypatch):
    entered = [asyncio.Event(), asyncio.Event()]
    release = [asyncio.Event(), asyncio.Event()]
    calls = 0

    async def blocked(factory):
        nonlocal calls
        index = calls
        calls += 1
        entered[index].set()
        await release[index].wait()
        return index + 1

    monkeypatch.setattr(events, "deliver_due", blocked)
    redis = FakeLockRedis()
    first = asyncio.create_task(main.deliver_webhooks({"redis": redis}))
    second = None
    try:
        await entered[0].wait()
        redis.clock = redis.expires
        second = asyncio.create_task(main.deliver_webhooks({"redis": redis}))
        await entered[1].wait()
        successor = redis.value
        release[0].set()
        assert await first == 1
        assert redis.value == successor
        assert await main.deliver_webhooks({"redis": redis}) == 0
    finally:
        release[0].set()
        release[1].set()
        if second is not None:
            assert await second == 2
        await first
    assert redis.value is None


@pytest.mark.parametrize("cancelled", [False, True])
async def test_webhook_lock_released_on_error_or_cancellation(monkeypatch, cancelled):
    entered = asyncio.Event()

    async def failing(factory):
        entered.set()
        if cancelled:
            await asyncio.Event().wait()
        raise RuntimeError("delivery failed")

    monkeypatch.setattr(events, "deliver_due", failing)
    redis = FakeLockRedis()
    task = asyncio.create_task(main.deliver_webhooks({"redis": redis}))
    await entered.wait()
    if cancelled:
        task.cancel()
    with pytest.raises(asyncio.CancelledError if cancelled else RuntimeError):
        await task
    assert redis.value is None


@pytest.mark.asyncio
async def test_shutdown_closes_quota_redis_client(monkeypatch):
    class FakeRedis:
        closed = False

        async def aclose(self):
            self.closed = True

    redis = FakeRedis()
    monkeypatch.setattr(main, "get_redis", lambda: redis)

    await main.shutdown({})

    assert redis.closed
