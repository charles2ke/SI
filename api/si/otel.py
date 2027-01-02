"""OpenTelemetry export of SI trace spans as OTLP/HTTP JSON.

``GET /v1/traces/otlp`` returns a project's spans in this format, and when
``SI_OTLP_ENDPOINT`` is set the worker pushes new spans to that collector every minute.
"""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
from collections import defaultdict
from collections.abc import Iterable
from datetime import datetime, timedelta
from typing import Any

import httpx2
from sqlalchemy import Integer, or_, select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Mapped, Session, mapped_column

from si.config import settings
from si.db import Base, Span, as_utc

log = logging.getLogger("si")
CURSOR_KEY = "si:otlp:cursor"
BATCH = 500
# Batches per push, and the size kept of content attributes, so collectors accept them.
MAX_BATCHES = 20
MAX_ATTRIBUTE = 8_000
# OTLP SpanKind: INTERNAL for SI work, CLIENT for calls to model providers.
KINDS = {"gateway": 3, "embedding": 3}

class ExportLock(Base):
    __tablename__ = "otlp_export_lock"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)


def _nanos(value: datetime) -> str:
    return str(int(as_utc(value).timestamp() * 1_000_000_000))


def _attribute(key: str, value: Any) -> dict[str, Any]:
    if isinstance(value, bool):
        wrapped: dict[str, Any] = {"boolValue": value}
    elif isinstance(value, int):
        wrapped = {"intValue": str(value)}
    elif isinstance(value, float):
        wrapped = {"doubleValue": value}
    else:
        wrapped = {"stringValue": value if isinstance(value, str) else json.dumps(value, default=str)}
    return {"key": key, "value": wrapped}


def trace_id(span: Span) -> str:
    """Spans of one run share a trace; other spans are their own trace."""
    if span.kind == "external":
        return str(span.inputs["trace_id"])
    return hashlib.md5((span.run_id or span.id).encode(), usedforsecurity=False).hexdigest()


def span_id(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()[:16]


def to_otlp_span(span: Span) -> dict[str, Any]:
    end = as_utc(span.created_at)
    start = end - timedelta(milliseconds=max(span.latency_ms or 0, 0))
    attributes = [_attribute("si.kind", span.kind), _attribute("si.tokens", int(span.tokens or 0)),
                  _attribute("si.cost", float(span.cost or 0)),
                  _attribute("si.latency_ms", float(span.latency_ms or 0))]
    if span.run_id:
        attributes.append(_attribute("si.run_id", span.run_id))
    if span.kind == "gateway":
        attributes += [_attribute("gen_ai.request.model", span.name),
                       _attribute("gen_ai.usage.total_tokens", int(span.tokens or 0))]
    # Content is already redacted at record time when SI_TRACE_CONTENT=false.
    for name, value in (("si.inputs", span.inputs), ("si.outputs", span.outputs)):
        if value:
            text = value if isinstance(value, str) else json.dumps(value, default=str)
            attributes.append(_attribute(name, text[:MAX_ATTRIBUTE]))
    failed = isinstance(span.outputs, dict) and "error" in span.outputs
    otlp: dict[str, Any] = {
        "traceId": trace_id(span),
        "spanId": span_id(span.id),
        "name": f"{span.kind} {span.name}",
        "kind": KINDS.get(span.kind, 1),
        "startTimeUnixNano": _nanos(start),
        "endTimeUnixNano": _nanos(end),
        "attributes": attributes,
        "status": {"code": 2, "message": str(span.outputs["error"])[:500]} if failed
        else {"code": 1},
    }
    if span.kind == "external":
        # Received spans keep the identity and parent their application gave them.
        otlp.update(spanId=span.inputs["span_id"], name=span.name)
        if span.inputs["parent_span_id"]:
            otlp["parentSpanId"] = span.inputs["parent_span_id"]
    return otlp


def to_otlp(spans: Iterable[Span]) -> dict[str, Any]:
    """Group spans by project into an OTLP ``ExportTraceServiceRequest``."""
    by_project: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for span in spans:
        by_project[span.project_id].append(to_otlp_span(span))
    return {"resourceSpans": [
        {"resource": {"attributes": [_attribute("service.name", "si"),
                                     _attribute("si.project_id", project)]},
         "scopeSpans": [{"scope": {"name": "si", "version": "1"}, "spans": items}]}
        for project, items in by_project.items()
    ]}


def endpoint() -> str:
    url = settings.otlp_endpoint.rstrip("/")
    return url if url.endswith("/v1/traces") else url + "/v1/traces"


def headers() -> dict[str, str]:
    """Parse ``SI_OTLP_HEADERS`` in the ``OTEL_EXPORTER_OTLP_HEADERS`` ``k=v,k2=v2`` format."""
    parsed = {"Content-Type": "application/json"}
    for pair in settings.otlp_headers.split(","):
        name, _, value = pair.partition("=")
        if name.strip() and value.strip():
            parsed[name.strip()] = value.strip()
    return parsed


def _lock_exporter(session: Session) -> bool:
    if session.get_bind().dialect.name != "sqlite":
        return session.scalar(
            select(ExportLock.id).where(ExportLock.id == 1).with_for_update(skip_locked=True)
        ) is not None
    connection = session.connection()
    timeout = connection.exec_driver_sql("PRAGMA busy_timeout").scalar_one()
    try:
        # A blocking SQLite write would freeze the event loop while another push
        # waits for its HTTP response. Let the next scheduled push retry instead.
        connection.exec_driver_sql("PRAGMA busy_timeout=0")
        try:
            result = session.execute(
                update(ExportLock).where(ExportLock.id == 1).values(id=1).returning(ExportLock.id)
            )
        except OperationalError as error:
            code = getattr(error.orig, "sqlite_errorcode", None)
            if code is not None and code & 0xff in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                return False
            raise
        if result.scalar_one_or_none() is None:
            raise RuntimeError("OTLP export lock is missing; run database migrations")
        return True
    finally:
        connection.exec_driver_sql(f"PRAGMA busy_timeout={int(timeout)}")


async def push(session: Session, redis: Any, transport: Any = None) -> int:
    """Send unprocessed spans using a dedicated session, committing each batch.

    The database lock serializes exporters across workers. An accepted or permanently
    rejected batch is marked processed; transient failures are retried. Delivery is
    at least once: a crash after the HTTP response but before commit can resend spans.
    The old Redis cursor is deliberately ignored, including on upgrade, because spans
    can commit after that cursor has passed them.
    """
    if not settings.otlp_endpoint:
        return 0
    if session.in_transaction():
        raise ValueError("OTLP push requires a dedicated session with no active transaction")
    sent = 0
    async with httpx2.AsyncClient(timeout=10, transport=transport) as client:
        try:
            if not _lock_exporter(session):
                session.rollback()
                return 0
            session.execute(
                update(Span).where(
                    Span.otlp_exported.is_(False),
                    Span.kind == "request",
                    Span.name == "POST /v1/otel/traces",
                ).values(otlp_exported=True)
            )
            # Commit filtered spans even when there is nothing else to export.
            session.commit()
        except BaseException:
            session.rollback()
            raise
        for _ in range(MAX_BATCHES):
            try:
                if not _lock_exporter(session):
                    session.rollback()
                    break
                spans = session.scalars(
                    select(Span).where(
                        Span.otlp_exported.is_(False),
                        or_(Span.kind != "request", Span.name != "POST /v1/otel/traces"))
                    .order_by(Span.created_at, Span.id).limit(BATCH)
                ).all()
                if not spans:
                    session.rollback()
                    break
                response = await client.post(endpoint(), content=json.dumps(to_otlp(spans)).encode(),
                                             headers=headers())
                status = response.status_code
                if status >= 300:
                    log.warning(json.dumps({"event": "otlp_push_failed", "status": status,
                                            "spans": len(spans)}))
                    if not 400 <= status < 500 or status in (408, 429):
                        session.rollback()
                        break
                else:
                    sent += len(spans)
                count = len(spans)
                for span in spans:
                    span.otlp_exported = True
                session.commit()
                if count < BATCH:
                    break
            except BaseException:
                session.rollback()
                raise
    return sent
