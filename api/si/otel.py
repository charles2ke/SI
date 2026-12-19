"""OpenTelemetry export of SI trace spans as OTLP/HTTP JSON.

``GET /v1/traces/otlp`` returns a project's spans in this format, and when
``SI_OTLP_ENDPOINT`` is set the worker pushes new spans to that collector every minute.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections import defaultdict
from collections.abc import Iterable
from datetime import datetime, timedelta
from typing import Any

import httpx2
from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from si.config import settings
from si.db import Span, as_utc

log = logging.getLogger("si")
CURSOR_KEY = "si:otlp:cursor"
BATCH = 500
# Batches per push, and the size kept of content attributes, so collectors accept them.
MAX_BATCHES = 20
MAX_ATTRIBUTE = 8_000
# OTLP SpanKind: INTERNAL for SI work, CLIENT for calls to model providers.
KINDS = {"gateway": 3, "embedding": 3}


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


async def push(session: Session, redis: Any, transport: Any = None) -> int:
    """Send spans recorded since the last push to the configured collector.

    Sends batches until caught up (at most ``MAX_BATCHES`` per call). The cursor advances
    when the collector accepts a batch, or permanently rejects it (a 4xx other than 408
    or 429), so one bad batch cannot stall the export; other failures are retried later.
    """
    if not settings.otlp_endpoint:
        return 0
    sent = 0
    async with httpx2.AsyncClient(timeout=10, transport=transport) as client:
        for _ in range(MAX_BATCHES):
            statement = select(Span)
            if raw := await redis.get(CURSOR_KEY):
                created, _, last_id = (raw.decode() if isinstance(raw, bytes) else raw).partition("|")
                after = datetime.fromisoformat(created)
                statement = statement.where(or_(Span.created_at > after,
                                                and_(Span.created_at == after, Span.id > last_id)))
            spans = session.scalars(statement.order_by(Span.created_at, Span.id).limit(BATCH)).all()
            if not spans:
                break
            response = await client.post(endpoint(), content=json.dumps(to_otlp(spans)).encode(),
                                         headers=headers())
            status = response.status_code
            if status >= 300:
                log.warning(json.dumps({"event": "otlp_push_failed", "status": status,
                                        "spans": len(spans)}))
                if not 400 <= status < 500 or status in (408, 429):
                    break
            else:
                sent += len(spans)
            last = spans[-1]
            await redis.set(CURSOR_KEY, f"{as_utc(last.created_at).isoformat()}|{last.id}")
            if len(spans) < BATCH:
                break
    return sent
