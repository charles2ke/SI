"""Store spans that other applications export to SI as OTLP/HTTP JSON."""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from math import isfinite
from typing import Any

from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.orm import Session

from si.config import settings
from si.db import Span, now
from si.otel import MAX_ATTRIBUTE
from si.tracing import content

KIND = "external"
MAX_SPANS = 2000
MAX_ATTRIBUTES = 128
MAX_DEPTH = 8
MAX_ITEMS = 1000
NAMESPACE = uuid.UUID("6f1d1a52-6f0b-4f0e-9a35-0d6c4f1c9b7e")
# Token counts in the OpenTelemetry, OpenInference and older Vercel AI SDK conventions.
TOTAL_TOKENS = ("gen_ai.usage.total_tokens", "llm.token_count.total", "ai.usage.totalTokens")
PART_TOKENS = (
    ("gen_ai.usage.input_tokens", "gen_ai.usage.output_tokens"),
    ("gen_ai.usage.prompt_tokens", "gen_ai.usage.completion_tokens"),
    ("llm.token_count.prompt", "llm.token_count.completion"),
    ("ai.usage.promptTokens", "ai.usage.completionTokens"),
)


def _text(value: Any, limit: int) -> str:
    # PostgreSQL cannot store NUL characters or unpaired surrogates.
    return str(value).replace("\x00", "")[:limit].encode("utf-8", "replace").decode()


def _items(value: Any) -> list[dict[str, Any]]:
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _value(wrapped: Any, depth: int = 0) -> Any:
    """Unwrap an OTLP ``AnyValue``; anything unexpected is kept as text."""
    if not isinstance(wrapped, dict) or not wrapped or depth > MAX_DEPTH:
        return None
    name, value = next(iter(wrapped.items()))
    if name in ("arrayValue", "kvlistValue"):
        values = value.get("values") if isinstance(value, dict) else None
        if name == "kvlistValue":
            return _attributes(values, depth + 1)
        return [_value(item, depth + 1) for item in _items(values)[:MAX_ITEMS]]
    if name == "intValue":
        text = str(value)
        if re.fullmatch(r"-?\d+", text):
            negative = text.startswith("-")
            digits = text[1:] if negative else text
            digits = digits.lstrip("0") or "0"
            maximum = "9223372036854775808" if negative else "9223372036854775807"
            if len(digits) < len(maximum) or (
                    len(digits) == len(maximum) and digits <= maximum):
                return int(("-" if negative else "") + digits)
        return _text(value, MAX_ATTRIBUTE)
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value if -(2**63) <= value < 2**63 else _text(value, MAX_ATTRIBUTE)
    if isinstance(value, float) and isfinite(value):
        return value
    return _text(value, MAX_ATTRIBUTE)


def _attributes(value: Any, depth: int = 0) -> dict[str, Any]:
    return {_text(item.get("key", ""), 200): _value(item.get("value"), depth)
            for item in _items(value)[:MAX_ATTRIBUTES]}


def _hex(value: Any, length: int) -> str:
    text = str(value or "").lower()
    if not re.fullmatch(rf"[0-9a-f]{{{length}}}", text) or not text.strip("0"):
        raise ValueError("Invalid trace or span ID")
    return text


def _tokens(attributes: dict[str, Any]) -> int:
    def number(name: str) -> int:
        value = attributes.get(name)
        return int(value) if isinstance(value, int | float) and 0 <= value < 2**31 else 0
    total = next((number(name) for name in TOTAL_TOKENS if number(name)), 0)
    parts = (sum(number(name) for name in pair) for pair in PART_TOKENS)
    return min(total or next((value for value in parts if value), 0), 2**31 - 1)


def _row(project_id: str, service: str, scope: str, span: dict[str, Any]) -> dict[str, Any]:
    trace, identity = _hex(span.get("traceId"), 32), _hex(span.get("spanId"), 16)
    parent = str(span.get("parentSpanId") or "")
    start, end = int(span["startTimeUnixNano"]), int(span["endTimeUnixNano"])
    if not (0 <= start <= 2**64 - 1 and 0 <= end <= 2**64 - 1) or start <= 0 or end < start:
        raise ValueError("Invalid span times")
    attributes = _attributes(span.get("attributes"))
    status = span.get("status")
    status = status if isinstance(status, dict) else {}
    failed = status.get("code") in (2, "STATUS_CODE_ERROR")
    # A fast client clock must not place spans in the future, ahead of everything else.
    ended = min(datetime.fromtimestamp(end / 1e9, UTC), now())
    return {
        # Exporters retry, so one span always gets the same ID.
        "id": str(uuid.uuid5(NAMESPACE, f"{project_id}/{trace}/{identity}")),
        "project_id": project_id,
        # Groups the trace; SI's own run IDs contain dashes, so the two never collide.
        "run_id": trace,
        "kind": KIND,
        "name": _text(span.get("name") or "span", 200),
        "inputs": {"trace_id": trace, "span_id": identity,
                   "parent_span_id": _hex(parent, 16) if parent.strip("0") else None,
                   "service": service, "scope": scope, "attributes": content(attributes)},
        "outputs": {"error": (_text(status.get("message") or "failed", 500)
                              if settings.trace_content else "failed")} if failed else {},
        "latency_ms": (end - start) / 1e6,
        "tokens": _tokens(attributes),
        # SI did not make the call, so it is neither priced nor counted against budgets.
        "cost": 0.0,
        "created_at": ended,
        # Never push received spans on: a shared collector could send them back.
        "otlp_exported": True,
    }


def _spans(payload: Any) -> Iterator[tuple[str, str, dict[str, Any]]]:
    if not isinstance(payload, dict) or not isinstance(payload.get("resourceSpans"), list):
        raise ValueError("Expected an OTLP ExportTraceServiceRequest")  # noqa: TRY004 - reported as a 400
    for resource in _items(payload["resourceSpans"]):
        described = resource.get("resource")
        service = _attributes(described.get("attributes")).get("service.name", "") if isinstance(
            described, dict) else ""
        for scoped in _items(resource.get("scopeSpans")):
            scope = scoped.get("scope")
            name = scope.get("name", "") if isinstance(scope, dict) else ""
            for span in _items(scoped.get("spans")):
                yield _text(service, 200), _text(name, 200), span


def ingest(session: Session, project_id: str, payload: Any) -> int:
    """Add the request's spans, skipping known ones; returns how many were malformed."""
    found = list(_spans(payload))
    if len(found) > MAX_SPANS:
        raise ValueError(f"Send at most {MAX_SPANS} spans per request")
    rows, rejected = [], 0
    for service, scope, span in found:
        try:
            rows.append(_row(project_id, service, scope, span))
        except (KeyError, TypeError, ValueError, OverflowError, AttributeError, OSError):
            rejected += 1
    if rows:
        dialect = postgresql if session.get_bind().dialect.name == "postgresql" else sqlite
        statement = dialect.insert(Span).on_conflict_do_nothing(index_elements=["id"])
        session.execute(statement, rows)
    session.commit()
    return rejected
