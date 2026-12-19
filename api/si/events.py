"""Signed webhooks, online evaluation of live runs, and metric alerts.

Work that follows a run (scoring and notifications) is queued as the ``process_run``
worker job, so API requests never wait on webhook receivers or LLM judges.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import secrets
import time
from datetime import timedelta
from functools import lru_cache
from typing import Any
from urllib.parse import urlsplit

import httpx2
from arq.connections import ArqRedis
from sqlalchemy import delete, func, insert, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from si.config import settings
from si.db import (
    AlertRule,
    Feedback,
    OnlineEvalClaim,
    OnlineEvalRule,
    Run,
    Span,
    Webhook,
    as_utc,
    new_id,
    now,
)
from si.rag.network import UnsafeURLError, allowed_hosts, safe_fetch

log = logging.getLogger("si")

EVENTS = ("run.completed", "run.failed", "eval.completed", "alert.triggered", "webhook.test")
METRICS = ("error_rate", "negative_feedback_rate", "cost", "avg_latency_ms")
# Metrics computed from model spans, which are not attributed to a single agent.
PROJECT_METRICS = ("cost", "avg_latency_ms")
FAILED = ("failed", "interrupted")
ONLINE_KEY = "online"
ONLINE_TIMEOUT = 300
ONLINE_LEASE = timedelta(minutes=10)


@lru_cache(maxsize=1)
def job_queue() -> ArqRedis:
    return ArqRedis.from_url(settings.redis_url, socket_connect_timeout=5, socket_timeout=10)


async def enqueue(name: str, *args: Any) -> None:
    await job_queue().enqueue_job(name, *args, _job_id=f"{name}:{new_id()}")


def new_secret() -> str:
    return "whsec_" + secrets.token_urlsafe(32)


def check_url(url: str) -> None:
    """Webhook receivers must be explicitly allowlisted, like every other outbound host."""
    parsed = urlsplit(url)
    host = (parsed.hostname or "").lower().rstrip(".")
    if parsed.scheme not in {"http", "https"} or not host or parsed.username or parsed.password:
        raise ValueError("Webhook URL must be a credential-free HTTP(S) URL")
    if settings.production and parsed.scheme != "https":
        raise ValueError("Webhook URL must use https in production")
    if host not in {item.rstrip(".") for item in allowed_hosts()}:
        raise ValueError("Webhook host must be listed in HTTP_ALLOWED_HOSTS")


def sign(secret: str, timestamp: str, body: bytes) -> str:
    """``sha256=`` HMAC of ``"<timestamp>.<body>"``, so receivers can reject replays."""
    digest = hmac.new(secret.encode(), timestamp.encode() + b"." + body, hashlib.sha256)
    return "sha256=" + digest.hexdigest()


def subscribed(session: Session, project_id: str, event: str) -> list[Webhook]:
    hooks = session.scalars(select(Webhook).where(
        Webhook.project_id == project_id, Webhook.enabled.is_(True))).all()
    return [hook for hook in hooks if event in hook.events or "*" in hook.events]


SAFE_ERRORS = {message: message for message in (
    "Only credential-free HTTP(S) URLs are allowed", "Host is not allowlisted",
    "Host cannot be resolved", "Non-public network destinations are forbidden",
    "Too many redirects", "Redirect has no location",
    "Redirects forbidden for authenticated requests", "Response exceeds byte limit", "No response",
)}


async def deliver(session: Session, hook: Webhook, event: str, data: dict[str, Any]) -> bool:
    """POST one signed event and record the outcome on the webhook. Never raises."""
    body = json.dumps({"id": new_id(), "event": event, "created_at": now().isoformat(),
                       "project_id": hook.project_id, "data": data},
                      separators=(",", ":"), default=str).encode()
    timestamp = str(int(time.time()))
    headers = {"Content-Type": "application/json", "User-Agent": "SI-Webhooks/1",
               "X-SI-Event": event, "X-SI-Timestamp": timestamp,
               "X-SI-Signature": sign(hook.secret, timestamp, body)}
    status: int | None = None
    error: str | None = None
    received_status: list[int] = []
    try:
        await safe_fetch(hook.url, allowed_hosts=allowed_hosts(), method="POST", content=body,
                         headers=headers, max_bytes=10_000, timeout=10,
                         response_status=received_status)
        status = received_status[0]
    except httpx2.HTTPStatusError as exc:
        status, error = exc.response.status_code, f"Receiver returned HTTP {exc.response.status_code}"
    except (UnsafeURLError, ValueError) as exc:
        if (received_status and 200 <= received_status[0] < 300
                and type(exc) is ValueError and str(exc) == "Response exceeds byte limit"):
            status = received_status[0]
        else:
            # Only SI's own fixed URL-policy messages are stored and shown, never other text.
            error = SAFE_ERRORS.get(str(exc), "Delivery failed: the receiver URL was rejected")
    except Exception as exc:  # noqa: BLE001 - network failures are recorded, not raised
        error = f"Delivery failed: {type(exc).__name__}"
    if received_status and status is None:
        status = received_status[0]
    hook.last_status, hook.last_error, hook.last_delivery_at = status, error, now()
    session.commit()
    return error is None


async def dispatch(session: Session, project_id: str, event: str, data: dict[str, Any]) -> int:
    """Deliver an event to every subscribed webhook now; returns successful deliveries."""
    delivered = 0
    for hook in subscribed(session, project_id, event):
        delivered += await deliver(session, hook, event, data)
    return delivered


async def emit(session: Session, project_id: str, event: str, data: dict[str, Any]) -> None:
    """Queue an event for delivery when any webhook subscribes to it."""
    if not subscribed(session, project_id, event):
        return
    try:
        await enqueue("deliver_event", project_id, event, data)
    except Exception:  # noqa: BLE001 - notifications must not fail the request
        log.warning(json.dumps({"event": "webhook_enqueue_failed", "type": event}))


def run_payload(run: Run) -> dict[str, Any]:
    data: dict[str, Any] = {"run_id": run.id, "agent_id": run.agent_id, "status": run.status,
                            "session_id": run.session_id}
    if settings.trace_content:
        data.update(input=(run.input or "")[:4000], output=(run.output or "")[:4000])
    data["error"] = (run.error or "")[:2000] or None
    return data


def _has_followup(session: Session, run: Run) -> bool:
    event = "run.completed" if run.status == "completed" else "run.failed"
    if subscribed(session, run.project_id, event):
        return True
    return run.status == "completed" and session.scalar(select(OnlineEvalRule.id).where(
        OnlineEvalRule.project_id == run.project_id, OnlineEvalRule.agent_id == run.agent_id,
        OnlineEvalRule.enabled.is_(True)).limit(1)) is not None


async def run_finished(session: Session, run: Any) -> None:
    """Queue online evaluation and webhooks for a run that just reached a final state."""
    if run is None or run.status not in ("completed", *FAILED):
        return
    try:
        if _has_followup(session, run):
            await enqueue("process_run", run.id)
    except Exception:  # noqa: BLE001 - follow-up work must not fail the run
        session.rollback()
        log.warning(json.dumps({"event": "run_followup_enqueue_failed", "run_id": run.id}))


def sampled(rule_id: str, run_id: str, rate: float) -> bool:
    """Deterministic sampling: the same rule and run always make the same decision."""
    bucket = int.from_bytes(hashlib.sha256(f"{rule_id}:{run_id}".encode()).digest()[:8], "big")
    return bucket / 2**64 < rate


async def online_evaluate(session: Session, run: Run, redis: Any = None,
                          gateway: Any = None) -> list[dict[str, Any]]:
    """Score a completed run with every enabled, sampling rule; store scores as feedback."""
    from si.agents.runtime import ProjectGateway
    from si.evals import score

    rules = session.scalars(select(OnlineEvalRule).where(
        OnlineEvalRule.project_id == run.project_id, OnlineEvalRule.agent_id == run.agent_id,
        OnlineEvalRule.enabled.is_(True)).order_by(OnlineEvalRule.created_at)).all()
    results = []
    for rule in rules:
        source = f"online:{rule.id}"
        if not sampled(rule.id, run.id, rule.sample_rate):
            continue
        token = new_id()
        try:
            with session.begin_nested():
                session.execute(insert(OnlineEvalClaim).values(
                    rule_id=rule.id, run_id=run.id, token=token))
        except IntegrityError:
            if session.get(OnlineEvalClaim, (rule.id, run.id)) is None:
                raise
            reclaimed = session.execute(update(OnlineEvalClaim).where(
                OnlineEvalClaim.rule_id == rule.id, OnlineEvalClaim.run_id == run.id,
                OnlineEvalClaim.completed.is_(False),
                OnlineEvalClaim.claimed_at < now() - ONLINE_LEASE,
            ).values(token=token, claimed_at=now()).returning(OnlineEvalClaim.token))
            if reclaimed.scalar_one_or_none() is None:
                continue
        # Gateway calls may commit their own spans, so reserve the pair durably first.
        session.commit()
        expected = rule.expected
        if rule.scorer == "llm_judge":
            expected = {"input": run.input, "criteria": rule.expected}
        try:
            async with asyncio.timeout(ONLINE_TIMEOUT):
                value = await score(
                    rule.scorer, run.output or "", expected,
                    gateway=gateway or ProjectGateway(session, run.project_id, redis),
                    model=rule.model or "mock", project_id=run.project_id)
            completed = session.execute(update(OnlineEvalClaim).where(
                OnlineEvalClaim.rule_id == rule.id, OnlineEvalClaim.run_id == run.id,
                OnlineEvalClaim.token == token, OnlineEvalClaim.completed.is_(False),
            ).values(completed=True).returning(OnlineEvalClaim.token))
            if completed.scalar_one_or_none() is None:
                session.rollback()
                continue
            session.add(Feedback(project_id=run.project_id, run_id=run.id, key_id=ONLINE_KEY,
                                 score=min(max(value, 0.0), 1.0), comment=rule.name, source=source))
            session.commit()
        except Exception as exc:  # noqa: BLE001 - one failing rule must not stop the others
            session.rollback()
            session.execute(delete(OnlineEvalClaim).where(
                OnlineEvalClaim.rule_id == rule.id, OnlineEvalClaim.run_id == run.id,
                OnlineEvalClaim.token == token, OnlineEvalClaim.completed.is_(False)))
            session.commit()
            log.warning(json.dumps({"event": "online_eval_failed", "rule_id": rule.id,
                                    "run_id": run.id, "error": str(exc)[:200]}))
            continue
        results.append({"rule_id": rule.id, "name": rule.name, "score": value})
    return results


async def process_run(session: Session, run_id: str, redis: Any = None) -> None:
    run = session.get(Run, run_id)
    if run is None or run.status not in ("completed", *FAILED):
        return
    data = run_payload(run)
    if run.status == "completed":
        data["online_scores"] = await online_evaluate(session, run, redis)
        await dispatch(session, run.project_id, "run.completed", data)
    else:
        await dispatch(session, run.project_id, "run.failed", data)


def measure(session: Session, rule: AlertRule) -> float | None:
    """The rule's metric over its window, or None when there is nothing to measure."""
    since = now() - timedelta(minutes=rule.window_minutes)
    if rule.metric in PROJECT_METRICS:
        spans = (Span.project_id == rule.project_id, Span.created_at >= since,
                 Span.kind.in_(("gateway", "embedding")))
        if rule.metric == "cost":
            return float(session.scalar(select(func.coalesce(func.sum(Span.cost), 0))
                                        .where(*spans)) or 0)
        value = session.scalar(select(func.avg(Span.latency_ms)).where(*spans))
        return None if value is None else float(value)
    if rule.metric == "error_rate":
        statement = select(func.count(), func.count().filter(Run.status.in_(FAILED))).where(
            Run.project_id == rule.project_id, Run.created_at >= since,
            Run.status.in_(("completed", *FAILED)))
        if rule.agent_id:
            statement = statement.where(Run.agent_id == rule.agent_id)
        total, failed = session.execute(statement).one()
        return failed / total if total else None
    statement = select(func.count(), func.count().filter(Feedback.score < 0.5)).where(
        Feedback.project_id == rule.project_id, Feedback.created_at >= since)
    if rule.agent_id:
        statement = statement.join(Run, Run.id == Feedback.run_id).where(
            Run.agent_id == rule.agent_id)
    total, negative = session.execute(statement).one()
    return negative / total if total else None


def evaluate_alert(session: Session, rule: AlertRule, *,
                   enabled_only: bool = False) -> dict[str, Any] | None:
    """Update the rule's state; return the alert payload when it should fire now."""
    if session.get_bind().dialect.name == "sqlite":
        # SQLite ignores FOR UPDATE; acquire its write lock before reading the rule.
        session.execute(update(AlertRule).where(AlertRule.id == rule.id)
                        .values(last_checked_at=AlertRule.last_checked_at))
    locked_rule = session.scalar(select(AlertRule).where(AlertRule.id == rule.id)
                                 .with_for_update().execution_options(populate_existing=True))
    if locked_rule is None or (enabled_only and not locked_rule.enabled):
        session.commit()
        return None
    value = measure(session, locked_rule)
    current = now()
    locked_rule.last_value, locked_rule.last_checked_at = value, current
    breached = value is not None and value > locked_rule.threshold
    cooling = locked_rule.last_triggered_at is not None and (
        current - as_utc(locked_rule.last_triggered_at)
        < timedelta(minutes=locked_rule.cooldown_minutes))
    fire = breached and not cooling
    if fire:
        locked_rule.last_triggered_at = current
    session.commit()
    if not fire:
        return None
    return {"alert_id": locked_rule.id, "name": locked_rule.name, "metric": locked_rule.metric,
            "agent_id": locked_rule.agent_id, "value": value, "threshold": locked_rule.threshold,
            "window_minutes": locked_rule.window_minutes}


async def check_alerts(session: Session) -> int:
    """Evaluate every enabled alert rule and deliver ``alert.triggered`` for breaches."""
    fired = 0
    for rule in session.scalars(select(AlertRule).where(AlertRule.enabled.is_(True))).all():
        if payload := evaluate_alert(session, rule, enabled_only=True):
            fired += 1
            await dispatch(session, rule.project_id, "alert.triggered", payload)
    return fired
