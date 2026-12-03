import calendar
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import lru_cache
from typing import Any

from fastapi import HTTPException
from redis.asyncio import Redis
from redis.exceptions import RedisError

from si.config import settings


@lru_cache(maxsize=1)
def get_redis() -> Redis:
    return Redis.from_url(settings.redis_url, decode_responses=True)


RESERVE = """
local rate = tonumber(redis.call('GET', KEYS[1]) or '0')
local tokens = tonumber(redis.call('GET', KEYS[2]) or '0')
local cost = tonumber(redis.call('GET', KEYS[3]) or '0')
if rate >= tonumber(ARGV[1]) then return 1 end
if tokens + tonumber(ARGV[2]) > tonumber(ARGV[3]) then return 2 end
if cost + tonumber(ARGV[4]) > tonumber(ARGV[5]) then return 3 end
redis.call('INCR', KEYS[1])
redis.call('EXPIRE', KEYS[1], 60)
redis.call('INCRBY', KEYS[2], ARGV[2])
redis.call('INCRBYFLOAT', KEYS[3], ARGV[4])
redis.call('EXPIREAT', KEYS[2], ARGV[6])
redis.call('EXPIREAT', KEYS[3], ARGV[6])
return 0
"""
RECONCILE = """
redis.call('INCRBY', KEYS[1], ARGV[1])
redis.call('INCRBYFLOAT', KEYS[2], ARGV[2])
return 0
"""

REQUEST_RATE = """
if tonumber(redis.call('GET', KEYS[1]) or '0') >= tonumber(ARGV[1]) then return 1 end
redis.call('INCR', KEYS[1])
redis.call('EXPIRE', KEYS[1], 60)
return 0
"""


def _minute(now: datetime) -> int:
    return int(now.timestamp()) // 60


def _month_end(now: datetime) -> int:
    """Unix time at which this month's token and cost budgets reset."""
    return calendar.timegm((now.year + (now.month == 12), now.month % 12 + 1, 1, 0, 0, 0))


def _quota_keys(project_id: str, now: datetime) -> list[str]:
    month = now.strftime("%Y-%m")
    return [f"si:{{{project_id}}}:rate:{_minute(now)}",
            f"si:{{{project_id}}}:tokens:{month}", f"si:{{{project_id}}}:cost:{month}"]


def _request_rate_key(project_id: str, now: datetime) -> str:
    return f"si:{{{project_id}}}:http-rate:{_minute(now)}"


def _retry_after(now: datetime, reset: int) -> dict[str, str]:
    return {"Retry-After": str(max(1, reset - int(now.timestamp())))}


async def check_request_rate(redis: Any, project_id: str) -> None:
    now = datetime.now(UTC)
    try:
        exceeded = await redis.eval(
            REQUEST_RATE, 1, _request_rate_key(project_id, now), settings.rate_limit,
        )
    except RedisError as exc:
        raise HTTPException(503, "Quota service unavailable") from exc
    if exceeded:
        raise HTTPException(429, "Rate limit exceeded",
                            headers=_retry_after(now, (_minute(now) + 1) * 60))


@dataclass
class Reservation:
    redis: Any
    keys: list[str]
    tokens: int
    cost: float
    settled: bool = False

    async def reconcile(self, tokens: int, cost: float) -> None:
        if self.settled:
            return
        try:
            await self.redis.eval(RECONCILE, 2, *self.keys[1:],
                                  tokens - self.tokens, cost - self.cost)
            self.settled = True
        except RedisError as exc:
            raise HTTPException(503, "Quota service unavailable") from exc


async def reserve(redis: Any, project_id: str, tokens: int, cost: float) -> Reservation:
    now = datetime.now(UTC)
    expiry = _month_end(now)
    keys = _quota_keys(project_id, now)
    try:
        result = await redis.eval(RESERVE, 3, *keys, settings.rate_limit, tokens,
                                  settings.monthly_tokens, cost, settings.monthly_cost, expiry)
    except RedisError as exc:
        raise HTTPException(503, "Quota service unavailable") from exc
    if result:
        reset = (_minute(now) + 1) * 60 if int(result) == 1 else expiry
        raise HTTPException(429, ["", "Rate limit exceeded", "Monthly token budget exceeded",
                                  "Monthly cost budget exceeded"][int(result)],
                            headers=_retry_after(now, reset))
    return Reservation(redis, keys, tokens, cost)


async def usage(redis: Any, project_id: str) -> dict[str, Any]:
    """Current consumption against the configured budgets and per-minute limits."""
    now = datetime.now(UTC)
    try:
        values = await redis.mget([*_quota_keys(project_id, now),
                                   _request_rate_key(project_id, now)])
    except RedisError as exc:
        raise HTTPException(503, "Quota service unavailable") from exc
    model_calls, tokens, cost, requests = (float(value or 0) for value in values)
    return {
        "period": now.strftime("%Y-%m"),
        "resets_at": datetime.fromtimestamp(_month_end(now), UTC).isoformat(),
        "tokens": {"used": int(tokens), "limit": settings.monthly_tokens,
                   "remaining": max(0, settings.monthly_tokens - int(tokens))},
        "cost": {"used": round(cost, 6), "limit": settings.monthly_cost,
                 "remaining": round(max(0.0, settings.monthly_cost - cost), 6)},
        # The per-minute windows count the request that asked for this report.
        "requests_per_minute": {"used": int(requests), "limit": settings.rate_limit},
        "model_calls_per_minute": {"used": int(model_calls), "limit": settings.rate_limit},
    }
