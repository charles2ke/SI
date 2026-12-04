from contextlib import contextmanager
from time import perf_counter
from typing import Any

from sqlalchemy.engine import Connection, Engine
from sqlalchemy.orm import Session

from si.config import settings
from si.db import Span

REDACTED: dict[str, Any] = {"redacted": True}


def content(payload: dict[str, Any]) -> dict[str, Any]:
    """Return prompt or response content for a span, unless SI_TRACE_CONTENT=false."""
    return payload if settings.trace_content else dict(REDACTED)


def record_span(session: Session, project_id: str, kind: str, name: str,
                inputs: dict[str, Any] | None = None, outputs: dict[str, Any] | None = None,
                run_id: str | None = None, latency_ms: float = 0,
                tokens: int = 0, cost: float = 0) -> Span:
    span = Span(project_id=project_id, run_id=run_id, kind=kind, name=name,
                inputs=inputs or {}, outputs=outputs or {}, latency_ms=latency_ms,
                tokens=tokens, cost=cost)
    session.add(span)
    return span


@contextmanager
def trace(session: Session, project_id: str, kind: str, name: str, **kwargs: Any):
    started = perf_counter()
    result: dict[str, Any] = {}
    try:
        yield result
    except Exception:
        result["error"] = "operation_failed"
        raise
    finally:
        record_span(session, project_id, kind, name, outputs=result,
                    latency_ms=(perf_counter() - started) * 1000, **kwargs)


def record_request(bind: Engine | Connection, project_id: str, method: str, path: str,
                   request_id: str, status: int, latency_ms: float) -> None:
    """Persist a finished request's span in its own short transaction."""
    with Session(bind) as session:
        record_span(session, project_id, "request", method + " " + path,
                    inputs={"method": method, "path": path, "request_id": request_id},
                    outputs={"status": status}, latency_ms=latency_ms)
        session.commit()
