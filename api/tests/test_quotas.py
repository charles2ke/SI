import os
import uuid
from dataclasses import replace
from datetime import UTC, datetime

import pytest
from fastapi import HTTPException
from redis.asyncio import Redis
from redis.exceptions import ConnectionError

from si.config import settings
from si.quotas import check_request_rate, reserve, usage


def freeze(monkeypatch, moment):
    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return moment

    monkeypatch.setattr("si.quotas.datetime", Frozen)


async def test_limits_tell_clients_when_to_retry(redis, monkeypatch):
    freeze(monkeypatch, datetime(2026, 2, 27, 12, 0, 30, tzinfo=UTC))
    monkeypatch.setattr("si.quotas.settings", replace(settings, rate_limit=0))
    for limited in (lambda: check_request_rate(redis, "project"),
                    lambda: reserve(redis, "project", 1, 0)):
        with pytest.raises(HTTPException) as exc:
            await limited()
        assert (exc.value.status_code, exc.value.headers) == (429, {"Retry-After": "30"})
    monkeypatch.setattr("si.quotas.settings", settings)
    with pytest.raises(HTTPException) as exc:
        await reserve(redis, "project", 10**9, 0)
    # Monthly budgets reset at 00:00 UTC on the 1st: 1 day, 11h 59m 30s later.
    assert exc.value.detail == "Monthly token budget exceeded"
    assert exc.value.headers == {"Retry-After": str(86_400 + 43_170)}


def test_usage_reports_budgets_and_current_windows(client, redis, monkeypatch):
    freeze(monkeypatch, datetime(2026, 2, 27, 12, 0, 30, tzinfo=UTC))
    redis.usage = [1500, 0.25]
    redis.rate = 3
    report = client.get("/v1/usage", headers={"x-api-key": "viewer"})
    assert report.status_code == 200, report.text
    assert report.json() == {
        "period": "2026-02",
        "resets_at": "2026-03-01T00:00:00+00:00",
        "tokens": {"used": 1500, "limit": settings.monthly_tokens,
                   "remaining": settings.monthly_tokens - 1500},
        "cost": {"used": 0.25, "limit": settings.monthly_cost,
                 "remaining": settings.monthly_cost - 0.25},
        # This request is the only one counted in the current minute.
        "requests_per_minute": {"used": 1, "limit": settings.rate_limit},
        "model_calls_per_minute": {"used": 3, "limit": settings.rate_limit},
    }


async def test_usage_fails_closed():
    class Broken:
        async def mget(self, keys):
            raise ConnectionError("offline")
    with pytest.raises(HTTPException) as exc:
        await usage(Broken(), "project")
    assert exc.value.status_code == 503


async def test_reservation_reconciles_once(redis):
    reservation = await reserve(redis, "project", 100, 0.1)
    await reservation.reconcile(20, 0.02)
    await reservation.reconcile(20, 0.02)
    assert redis.usage[0] == 20
    assert redis.usage[1] == pytest.approx(0.02)


async def test_budget_rejected_atomically(redis):
    with pytest.raises(HTTPException) as exc:
        await reserve(redis, "project", 10**9, 0)
    assert exc.value.status_code == 429
    assert redis.usage == [0, 0]


async def test_fail_closed():
    class Broken:
        async def eval(self, *args):
            raise ConnectionError("offline")
    with pytest.raises(HTTPException) as exc:
        await reserve(Broken(), "project", 1, 0)
    assert exc.value.status_code == 503


@pytest.mark.skipif(not (os.getenv("SI_TEST_REDIS_URL") or os.getenv("REDIS_URL")),
                    reason="Requires real Redis")
async def test_real_redis_atomic_reservation():
    redis = Redis.from_url(os.getenv("SI_TEST_REDIS_URL") or os.environ["REDIS_URL"],
                           decode_responses=True)
    reservation = await reserve(redis, str(uuid.uuid4()), 100, 0.1)
    await reservation.reconcile(12, 0.01)
    assert int(await redis.get(reservation.keys[1])) == 12
    assert float(await redis.get(reservation.keys[2])) == pytest.approx(0.01)
    await redis.delete(*reservation.keys)
    await redis.aclose()


@pytest.mark.skipif(not (os.getenv("SI_TEST_REDIS_URL") or os.getenv("REDIS_URL")),
                    reason="Requires real Redis")
async def test_real_redis_usage_reads_quota_counters(monkeypatch):
    # One fixed instant keeps every call in the same minute window.
    freeze(monkeypatch, datetime.now(UTC))
    redis = Redis.from_url(os.getenv("SI_TEST_REDIS_URL") or os.environ["REDIS_URL"],
                           decode_responses=True)
    project = str(uuid.uuid4())
    reservation = await reserve(redis, project, 100, 0.1)
    await reservation.reconcile(12, 0.01)
    await check_request_rate(redis, project)
    report = await usage(redis, project)
    assert (report["tokens"]["used"], report["cost"]["used"]) == (12, pytest.approx(0.01))
    assert report["model_calls_per_minute"]["used"] == 1
    assert report["requests_per_minute"]["used"] == 1
    await redis.delete(*await redis.keys(f"si:{{{project}}}:*"))
    await redis.aclose()
