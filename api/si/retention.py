"""Delete traces, finished runs, memories, webhook deliveries and audits past retention.

Runs hourly in the worker when SI_RETENTION_DAYS or SI_AUDIT_RETENTION_DAYS is set, or on
demand with ``python -m si.retention``. Long-term memories, agents, prompts, documents and
evaluations are kept until deleted through the API.
"""

import json
import logging
from datetime import timedelta
from typing import Any, cast

from sqlalchemy import ColumnElement, CursorResult, Delete, delete, or_, select
from sqlalchemy.orm import Session

from si.config import Settings, settings
from si.db import (
    AnnotationItem,
    Audit,
    AutomationMatch,
    Feedback,
    Memory,
    OnlineEvalClaim,
    Project,
    Run,
    SessionLocal,
    Span,
    WebhookDelivery,
    now,
)

BATCH = 5000
logger = logging.getLogger("si")


def _delete(session: Session, statement: Delete) -> int:
    result = session.execute(statement, execution_options={"synchronize_session": False})
    return cast(CursorResult[Any], result).rowcount


def _purge(session: Session, model: Any, *conditions: ColumnElement[bool]) -> int:
    # Small batches keep locks and transactions short on large tables.
    total = 0
    while ids := session.scalars(select(model.id).where(*conditions).limit(BATCH)).all():
        total += _delete(session, delete(model).where(model.id.in_(ids), *conditions))
        session.commit()
    return total


def _purge_runs(session: Session, *conditions: ColumnElement[bool]) -> tuple[int, int]:
    runs = spans = 0
    while ids := session.scalars(
        select(Run.id).where(
            or_(Run.followup_processed.is_(True), Run.status == "cancelled"), *conditions)
        .limit(BATCH).with_for_update(skip_locked=True)
    ).all():
        spans += _delete(session, delete(Span).where(Span.run_id.in_(ids)))
        # Feedback describes the run, so it is removed with it.
        _delete(session, delete(Feedback).where(Feedback.run_id.in_(ids)))
        _delete(session, delete(AnnotationItem).where(AnnotationItem.run_id.in_(ids)))
        _delete(session, delete(OnlineEvalClaim).where(OnlineEvalClaim.run_id.in_(ids)))
        _delete(session, delete(AutomationMatch).where(AutomationMatch.run_id.in_(ids)))
        # Webhook deliveries have independent retention; deleting a run must not expire
        # a delivery that was created after the run or may still need replay.
        runs += _delete(session, delete(Run).where(Run.id.in_(ids)))
        session.commit()
    return runs, spans


def purge(config: Settings | None = None, session_factory: Any = SessionLocal) -> dict[str, int]:
    """Delete expired records and return how many of each kind were removed."""
    from si.agents import ACTIVE_RUN_STATUSES

    config = config or settings
    counts = {"spans": 0, "runs": 0, "memories": 0, "audits": 0,
              "webhook_deliveries": 0}
    if not config.retention_days and not config.audit_retention_days:
        return counts
    current = now()
    with session_factory() as session:
        # Filtering per project uses the (project_id, created_at) indexes.
        for project_id in session.scalars(select(Project.id)).all():
            if config.retention_days:
                cutoff = current - timedelta(days=config.retention_days)
                runs, run_spans = _purge_runs(
                    session, Run.project_id == project_id, Run.created_at < cutoff,
                    Run.status.not_in(ACTIVE_RUN_STATUSES))
                counts["runs"] += runs
                counts["spans"] += run_spans + _purge(
                    session, Span, Span.project_id == project_id, Span.created_at < cutoff)
                counts["memories"] += _purge(
                    session, Memory, Memory.project_id == project_id,
                    Memory.created_at < cutoff, Memory.long_term.is_(False))
                counts["webhook_deliveries"] += _purge(
                    session, WebhookDelivery, WebhookDelivery.project_id == project_id,
                    WebhookDelivery.created_at < cutoff, WebhookDelivery.status != "pending")
            if config.audit_retention_days:
                cutoff = current - timedelta(days=config.audit_retention_days)
                counts["audits"] += _purge(
                    session, Audit, Audit.project_id == project_id, Audit.created_at < cutoff)
    if any(counts.values()):
        logger.info(json.dumps({"event": "retention_purge", **counts}))
    return counts


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    print(json.dumps(purge()))
