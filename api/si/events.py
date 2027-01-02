"""Signed webhooks, online evaluation of live runs, and metric alerts.

Work that follows a run (scoring and notifications) is queued as the ``process_run``
worker job, so API requests never wait on webhook receivers or LLM judges. Events are
stored as ``webhook_deliveries`` rows in the database before anything is sent, so they
survive Redis outages and worker crashes and are retried until delivered or dead.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import secrets
import time
import uuid
from datetime import timedelta
from functools import lru_cache
from typing import Any
from urllib.parse import urlsplit

import httpx2
from arq.connections import ArqRedis
from sqlalchemy import delete, func, insert, select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from si import automation
from si.config import settings
from si.db import (
    AlertRule,
    Audit,
    AutomationRule,
    Feedback,
    OnlineEvalClaim,
    OnlineEvalRule,
    Run,
    SessionLocal,
    Span,
    Webhook,
    WebhookDelivery,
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
# Leave time within the worker job timeout for follow-up persistence and dispatch.
ONLINE_TIMEOUT = 30
ONLINE_BUDGET = 180
ONLINE_LEASE = timedelta(minutes=10)
# Audit entries written by the worker rather than an API key.
WORKER_KEY = "worker"
RETRY_BASE = timedelta(seconds=30)
RETRY_FACTOR = 4
RETRY_CAP = timedelta(hours=6)
ATTEMPT_TIMEOUT = 30
# Must exceed ATTEMPT_TIMEOUT: a worker that dies mid-attempt frees the delivery this much later.
DELIVERY_LEASE = timedelta(minutes=2)
DELIVERY_BATCH = 50
DELIVERY_CONCURRENCY = 10
# Stop starting batches well before the worker's 300 second job timeout.
DELIVERY_BUDGET = 120
# Conditions are checked by the database only; sessions re-read what they need.
UNSYNCED = {"synchronize_session": False}
EVENT_NAMESPACE = uuid.UUID("6f0c6a3e-4f0e-4f43-9b5e-6f0d9a0b7c11")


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


def backoff(attempts: int) -> timedelta:
    """Delay after the given number of failed attempts: 30s, 2m, 8m, 32m, ... up to 6h."""
    return min(RETRY_BASE * RETRY_FACTOR ** min(attempts - 1, 10), RETRY_CAP)


def _body(event_id: str, project_id: str, event: str, data: dict[str, Any]) -> str:
    return json.dumps({"id": event_id, "event": event, "created_at": now().isoformat(),
                       "project_id": project_id, "data": data},
                      separators=(",", ":"), default=str)


def _add_delivery(session: Session, hook: Webhook, event: str, event_id: str, body: str,
                  max_attempts: int, run_id: str | None = None) -> WebhookDelivery | None:
    """Store one delivery; None when this event is already stored or the webhook is gone."""
    if session.scalar(select(WebhookDelivery.id).where(
            WebhookDelivery.webhook_id == hook.id, WebhookDelivery.event_id == event_id)):
        return None
    delivery = WebhookDelivery(
        project_id=hook.project_id, webhook_id=hook.id, event_id=event_id, event=event, body=body,
        run_id=run_id, max_attempts=max_attempts, next_attempt_at=now())
    try:
        connection = session.connection()
        if connection.dialect.name == "sqlite":
            driver = connection.connection.driver_connection
            assert driver is not None
            if not driver.in_transaction:
                # Legacy sqlite mode does not start a DB transaction for SELECTs before SAVEPOINT.
                connection.exec_driver_sql("BEGIN")
        with session.begin_nested():
            session.add(delivery)
            session.flush()
    except IntegrityError:
        return None
    return delivery


def queue_event(session: Session, project_id: str, event: str, data: dict[str, Any], *,
                event_id: str | None = None, run_id: str | None = None) -> int:
    """Add a delivery for every subscribed webhook to the caller's transaction."""
    hooks = subscribed(session, project_id, event)
    if not hooks:
        return 0
    event_id = event_id or new_id()
    body = _body(event_id, project_id, event, data)
    return sum(_add_delivery(session, hook, event, event_id, body,
                             settings.webhook_max_attempts, run_id) is not None
               for hook in hooks)


async def nudge() -> None:
    """Ask a worker to send stored deliveries now instead of at its next poll."""
    try:
        await enqueue("deliver_webhooks")
    except Exception:  # noqa: BLE001 - the worker also polls, so the delivery is only delayed
        log.warning(json.dumps({"event": "webhook_nudge_failed"}))


async def _send(hook: Webhook, delivery: WebhookDelivery) -> tuple[int | None, str | None]:
    """POST one signed event; returns the HTTP status and an error. Never raises."""
    body = delivery.body.encode()
    timestamp = str(int(time.time()))
    headers = {"Content-Type": "application/json", "User-Agent": "SI-Webhooks/1",
               "X-SI-Event": delivery.event, "X-SI-Event-Id": delivery.event_id,
               "X-SI-Delivery-Attempt": str(delivery.attempts), "X-SI-Timestamp": timestamp,
               "X-SI-Signature": sign(hook.secret, timestamp, body)}
    status: int | None = None
    error: str | None = None
    received_status: list[int] = []
    try:
        async with asyncio.timeout(ATTEMPT_TIMEOUT):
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
    return status, error


def _finish(session: Session, delivery: WebhookDelivery, attempts: int, **values: Any) -> bool:
    """Record an outcome unless another attempt was claimed since; audit dead deliveries."""
    finished = session.execute(update(WebhookDelivery).where(
        WebhookDelivery.id == delivery.id, WebhookDelivery.status == "pending",
        WebhookDelivery.attempts == attempts,
    ).values(**values).returning(WebhookDelivery.id),
        execution_options=UNSYNCED).scalar_one_or_none() is not None
    # Tests are audited when requested and report their result directly.
    if finished and values.get("status") == "dead" and delivery.event != "webhook.test":
        session.add(Audit(project_id=delivery.project_id, key_id=WORKER_KEY,
                          action="webhook.dead", resource_id=delivery.id))
    session.commit()
    return finished


async def attempt_delivery(session: Session, delivery_id: str, *, reserved: bool = False) -> bool:
    """Claim a due delivery, send it once and record the outcome; True when delivered.

    The claim is an atomic update, so concurrent workers never send the same attempt twice.
    A worker that dies after sending leaves the outcome unknown, and the event is sent again
    with the same event ID once its claim expires (at-least-once delivery).
    """
    delivery = session.get(WebhookDelivery, delivery_id, populate_existing=True)
    current = now()
    if (delivery is None or delivery.status != "pending"
            or (not reserved and as_utc(delivery.next_attempt_at) > current)):
        session.rollback()
        return False
    seen = delivery.attempts
    if seen >= delivery.max_attempts:
        # The worker died during the last attempt, so its outcome was never recorded.
        _finish(session, delivery, seen, status="dead",
                last_error="Delivery outcome unknown: the worker stopped")
        return False
    conditions = [WebhookDelivery.id == delivery_id, WebhookDelivery.status == "pending",
                  WebhookDelivery.attempts == seen]
    if not reserved:
        conditions.append(WebhookDelivery.next_attempt_at <= current)
    claimed = session.execute(update(WebhookDelivery).where(*conditions).values(
        attempts=seen + 1, last_attempt_at=current,
             next_attempt_at=current + DELIVERY_LEASE).returning(WebhookDelivery.id),
        execution_options=UNSYNCED)
    claimed_id = claimed.scalar_one_or_none()
    session.commit()
    if claimed_id is None:
        return False
    session.refresh(delivery)
    attempts = seen + 1
    hook = session.get(Webhook, delivery.webhook_id, populate_existing=True)
    if hook is None:
        session.rollback()
        return False
    if not hook.enabled and not (reserved and delivery.event == "webhook.test"):
        _finish(session, delivery, attempts, status="dead",
                last_error="Webhook is disabled; enable it, then replay")
        return False
    # End the transaction so no connection is held while waiting for the receiver.
    session.commit()
    status, error = await _send(hook, delivery)
    outcome: dict[str, Any] = {"last_status": status, "last_error": error}
    if error is None:
        outcome["status"] = "delivered"
    elif attempts >= delivery.max_attempts:
        outcome["status"] = "dead"
    else:
        outcome["next_attempt_at"] = now() + backoff(attempts)
    session.execute(update(Webhook).where(Webhook.id == hook.id).values(
        last_status=status, last_error=error, last_delivery_at=now()))
    _finish(session, delivery, attempts, **outcome)
    return error is None


async def deliver_due(factory: Any = SessionLocal) -> int:
    """Send every due delivery, a bounded number at a time; returns how many were delivered."""
    gate = asyncio.Semaphore(DELIVERY_CONCURRENCY)

    async def one(delivery_id: str) -> bool:
        async with gate:
            with factory() as session:
                return await attempt_delivery(session, delivery_id)

    delivered = 0
    deadline = time.monotonic() + DELIVERY_BUDGET
    while time.monotonic() < deadline:
        with factory() as session:
            due = session.scalars(select(WebhookDelivery.id).where(
                WebhookDelivery.status == "pending", WebhookDelivery.next_attempt_at <= now(),
            ).order_by(WebhookDelivery.next_attempt_at).limit(DELIVERY_BATCH)).all()
        if not due:
            break
        results = await asyncio.gather(*(one(item) for item in due), return_exceptions=True)
        delivered += sum(result is True for result in results)
        failures = [result for result in results if isinstance(result, BaseException)]
        if failures:
            # Database trouble: leave the rest to the next poll instead of spinning.
            log.warning(json.dumps({"event": "webhook_delivery_error",
                                    "error": type(failures[0]).__name__, "count": len(failures)}))
            break
    return delivered


async def deliver(session: Session, hook: Webhook, event: str, data: dict[str, Any]) -> bool:
    """Send one event now, without retries, and record the outcome on the webhook."""
    event_id = new_id()
    delivery = _add_delivery(session, hook, event, event_id,
                             _body(event_id, hook.project_id, event, data), 1)
    if delivery is not None:
        # Keep the worker's due query away from this row until this request claims it.
        delivery.next_attempt_at = now() + DELIVERY_LEASE
    session.commit()
    if delivery is None:
        return False
    delivered = await attempt_delivery(session, delivery.id, reserved=True)
    session.refresh(hook)
    return delivered


def replay(session: Session, delivery: WebhookDelivery) -> bool:
    """Queue a finished delivery again with the same event ID and body. The caller commits."""
    return session.execute(update(WebhookDelivery).where(
        WebhookDelivery.id == delivery.id, WebhookDelivery.status != "pending",
    ).values(status="pending", next_attempt_at=now(),
             max_attempts=WebhookDelivery.attempts + settings.webhook_max_attempts,
             ).returning(WebhookDelivery.id),
        execution_options=UNSYNCED).scalar_one_or_none() is not None


async def dispatch(session: Session, project_id: str, event: str, data: dict[str, Any], *,
                   event_id: str | None = None, run_id: str | None = None) -> int:
    """Store an event for every subscribed webhook and wake a worker to send it."""
    queued = queue_event(session, project_id, event, data, event_id=event_id, run_id=run_id)
    session.commit()
    if queued:
        await nudge()
    return queued


async def emit(session: Session, project_id: str, event: str, data: dict[str, Any]) -> None:
    """Like dispatch, but never fails the request that caused the event."""
    try:
        await dispatch(session, project_id, event, data)
    except Exception:  # noqa: BLE001 - notifications must not fail the request
        session.rollback()
        log.warning(json.dumps({"event": "webhook_enqueue_failed", "type": event}))


def run_payload(run: Run) -> dict[str, Any]:
    data: dict[str, Any] = {"run_id": run.id, "agent_id": run.agent_id, "status": run.status,
                            "session_id": run.session_id}
    if settings.trace_content:
        data.update(input=(run.input or "")[:4000], output=(run.output or "")[:4000])
    data["error"] = (run.error or "")[:2000] or None
    return data


def run_event(run: Run) -> tuple[str, str]:
    """The run's webhook event and an ID that stays the same if this work is repeated."""
    event = "run.completed" if run.status == "completed" else "run.failed"
    return event, str(uuid.uuid5(EVENT_NAMESPACE, f"{event}:{run.id}:{run.claim_id}"))


def settle_failed_run(session: Session, run: Run, *,
                      prepared_rules: list[AutomationRule] | None = None) -> None:
    """Persist failure webhooks and automations in the transaction that settles a run."""
    if run.status not in FAILED:
        return
    event, event_id = run_event(run)
    queue_event(session, run.project_id, event, run_payload(run),
                event_id=event_id, run_id=run.id)
    automation.apply(session, run, prepared_rules=prepared_rules)


def _has_followup(session: Session, run: Run) -> bool:
    if subscribed(session, run.project_id, run_event(run)[0]):
        return True
    if run.status in FAILED and any(
            rule.trigger == "run_failed" for rule in automation.rules_for(session, run)):
        return True
    return run.status == "completed" and session.scalar(select(OnlineEvalRule.id).where(
        OnlineEvalRule.project_id == run.project_id, OnlineEvalRule.agent_id == run.agent_id,
        OnlineEvalRule.enabled.is_(True)).limit(1)) is not None


async def run_finished(session: Session, run: Any) -> None:
    """Queue online evaluation and webhooks for a run that just reached a final state."""
    if run is None or run.followup_processed or run.status not in ("completed", *FAILED):
        return
    run_id = run.id
    if run.status in FAILED:
        try:
            with session.no_autoflush:
                locked = session.execute(update(Run).where(
                    Run.id == run_id, Run.status == run.status,
                    Run.claim_id == run.claim_id, Run.followup_processed.is_(False)
                ).values(status=run.status).returning(Run.id),
                    execution_options=UNSYNCED).scalar_one_or_none()
            if locked is None:
                session.rollback()
                return
            run = session.get(Run, run_id, populate_existing=True)
            settle_failed_run(session, run)
            run.followup_processed = True
            session.commit()
        except Exception as exc:  # noqa: BLE001 - keep failed-run followups retryable
            session.rollback()
            log.warning(json.dumps({"event": "run_followup_failed", "run_id": run_id,
                                    "error": str(exc)[:200]}))
        return
    try:
        if _has_followup(session, run):
            await enqueue("process_run", run.id)
            run.followup_attempted_at = now()
        else:
            run.followup_processed = True
        session.commit()
    except Exception:  # noqa: BLE001 - follow-up work must not fail the run
        session.rollback()
        log.warning(json.dumps({"event": "run_followup_enqueue_failed", "run_id": run_id}))
        run = session.get(Run, run_id)
        if run is None:
            return
        if run.status == "completed" and session.scalar(select(OnlineEvalRule.id).where(
                OnlineEvalRule.project_id == run.project_id,
                OnlineEvalRule.agent_id == run.agent_id,
                OnlineEvalRule.enabled.is_(True)).limit(1)) is not None:
            run.followup_attempted_at = now()
            session.commit()
            return
        # Redis is down: skip online evaluation but keep the notification.
        event, event_id = run_event(run)
        try:
            queue_event(session, run.project_id, event, run_payload(run),
                        event_id=event_id, run_id=run.id)
            automation.apply(session, run)
            run.followup_processed = True
            session.commit()
        except Exception as exc:  # noqa: BLE001 - keep failed fallback work retryable
            session.rollback()
            log.warning(json.dumps({"event": "run_followup_fallback_failed",
                                    "run_id": run_id, "error": str(exc)[:200]}))


def sampled(rule_id: str, run_id: str, rate: float) -> bool:
    """Deterministic sampling: the same rule and run always make the same decision."""
    bucket = int.from_bytes(hashlib.sha256(f"{rule_id}:{run_id}".encode()).digest()[:8], "big")
    return bucket / 2**64 < rate


async def online_evaluate(session: Session, run: Run, redis: Any = None,
                          gateway: Any = None, *,
                          progress: dict[str, bool] | None = None) -> list[dict[str, Any]]:
    """Score sampled rules within a shared budget, preserving progress for follow-up retries."""
    from si.agents.runtime import ProjectGateway
    from si.evals import score
    from si.evals.templates import TEMPLATES, expected_for

    deadline = asyncio.get_running_loop().time() + ONLINE_BUDGET
    rules = session.scalars(select(OnlineEvalRule).where(
        OnlineEvalRule.project_id == run.project_id, OnlineEvalRule.agent_id == run.agent_id,
        OnlineEvalRule.enabled.is_(True)).order_by(OnlineEvalRule.created_at)).all()
    results = []
    for rule in rules:
        if asyncio.get_running_loop().time() >= deadline:
            if progress is not None:
                progress["pending"] = True
            break
        source = f"online:{rule.id}"
        claim = session.get(OnlineEvalClaim, (rule.id, run.id))
        if claim is None and not sampled(rule.id, run.id, rule.sample_rate):
            continue
        if claim is not None and claim.completed:
            continue
        expected = rule.expected
        if rule.template in TEMPLATES:
            try:
                expected = expected_for(TEMPLATES[rule.template], question=run.input,
                                        messages=run.messages)
            except ValueError:
                # For example a RAG evaluator on a run that searched nothing: leave it unscored.
                continue
        elif rule.scorer == "llm_judge":
            expected = {"input": run.input, "criteria": rule.expected}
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
            ).values(token=token, claimed_at=now()).returning(OnlineEvalClaim.token),
                execution_options=UNSYNCED)
            if reclaimed.scalar_one_or_none() is None:
                continue
        # Gateway calls may commit their own spans, so reserve the pair durably first.
        session.commit()
        budget_timeout = asyncio.timeout_at(deadline)
        try:
            async with budget_timeout:
                async with asyncio.timeout(ONLINE_TIMEOUT):
                    value = await score(
                        rule.scorer, run.output or "", expected,
                        gateway=gateway or ProjectGateway(session, run.project_id, redis),
                        model=rule.model or "mock", project_id=run.project_id)
        except SQLAlchemyError:
            session.rollback()
            raise
        except (Exception, asyncio.CancelledError) as exc:
            session.rollback()
            budget_expired = isinstance(exc, TimeoutError) and budget_timeout.expired()
            owned = (
                OnlineEvalClaim.rule_id == rule.id, OnlineEvalClaim.run_id == run.id,
                OnlineEvalClaim.token == token, OnlineEvalClaim.completed.is_(False))
            if budget_expired or isinstance(exc, asyncio.CancelledError):
                # Keep the incomplete claim visible to overlapping follow-ups while
                # making it immediately reclaimable by the next worker.
                session.execute(update(OnlineEvalClaim).where(*owned).values(
                    claimed_at=now() - ONLINE_LEASE - timedelta(seconds=1)))
            elif progress is not None:
                # Persist failed attempts too, so a later budget slice reaches new rules.
                session.execute(update(OnlineEvalClaim).where(*owned).values(completed=True))
            else:
                session.execute(delete(OnlineEvalClaim).where(*owned))
            session.commit()
            if isinstance(exc, asyncio.CancelledError):
                raise
            if budget_expired:
                if progress is not None:
                    progress["pending"] = True
                break
            log.warning(json.dumps({"event": "online_eval_failed", "rule_id": rule.id,
                                    "run_id": run.id, "error": str(exc)[:200]}))
            continue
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
        results.append({"rule_id": rule.id, "name": rule.name, "score": value})
    return results


async def process_run(session: Session, run_id: str, redis: Any = None) -> None:
    run = session.get(Run, run_id)
    if run is None or run.followup_processed or run.status not in ("completed", *FAILED):
        return
    data = run_payload(run)
    if run.status == "completed":
        progress: dict[str, bool] = {}
        await online_evaluate(session, run, redis, progress=progress)
        if progress.get("pending"):
            session.rollback()
            return
        if session.scalar(select(OnlineEvalClaim.run_id).join(
                OnlineEvalRule, OnlineEvalRule.id == OnlineEvalClaim.rule_id).where(
                OnlineEvalClaim.run_id == run.id, OnlineEvalRule.enabled.is_(True),
                OnlineEvalClaim.completed.is_(False)).limit(1)) is not None:
            session.rollback()
            return
        # Read the stored scores: a repeated job skips rules that already scored this run.
        feedback = list(session.scalars(select(Feedback).where(
            Feedback.run_id == run.id, Feedback.source.startswith("online:")
        ).order_by(Feedback.created_at)))
        data["online_scores"] = [
            {"rule_id": item.source.removeprefix("online:"),
             "name": item.comment or "", "score": item.score}
            for item in feedback
        ]
        scores = [item.score for item in feedback]
        automation.apply(session, run, scores)
    else:
        automation.apply(session, run)
    run.followup_processed = True
    event, event_id = run_event(run)
    await dispatch(session, run.project_id, event, data, event_id=event_id, run_id=run.id)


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
    """Update the rule's state; return the alert payload when it should fire now.

    Firing stores the webhook deliveries in the same transaction as the cooldown, so
    concurrent checks notify once and a crash loses neither. Callers wake the worker.
    """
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
    payload = None
    if breached and not cooling:
        locked_rule.last_triggered_at = current
        payload = {
            "alert_id": locked_rule.id, "name": locked_rule.name, "metric": locked_rule.metric,
            "agent_id": locked_rule.agent_id, "value": value, "threshold": locked_rule.threshold,
            "window_minutes": locked_rule.window_minutes}
        queue_event(session, locked_rule.project_id, "alert.triggered", payload)
    session.commit()
    return payload


async def check_alerts(session: Session) -> int:
    """Evaluate every enabled alert rule and queue ``alert.triggered`` for breaches."""
    fired = 0
    for rule in session.scalars(select(AlertRule).where(AlertRule.enabled.is_(True))).all():
        if evaluate_alert(session, rule, enabled_only=True):
            fired += 1
    if fired:
        await nudge()
    return fired
