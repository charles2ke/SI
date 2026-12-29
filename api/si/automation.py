"""Automation rules: route failed or low-scoring runs to a review queue or a dataset."""

from __future__ import annotations

import json
import logging

from sqlalchemy import insert, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from si.db import (
    AnnotationItem,
    AnnotationQueue,
    AutomationMatch,
    AutomationRule,
    Dataset,
    DatasetVersion,
    Run,
    now,
)

log = logging.getLogger("si")
FAILED = ("failed", "interrupted")
MAX_CASES = 1000


def rules_for(session: Session, run: Run) -> list[AutomationRule]:
    return list(session.scalars(select(AutomationRule).where(
        AutomationRule.project_id == run.project_id, AutomationRule.enabled.is_(True),
        or_(AutomationRule.agent_id.is_(None), AutomationRule.agent_id == run.agent_id),
    ).order_by(AutomationRule.created_at, AutomationRule.id)))


def _route(session: Session, rule: AutomationRule, run: Run) -> str:
    if rule.action == "annotation_queue":
        # The lock keeps a manual enqueue of the same run from colliding with this one.
        queue = session.scalar(select(AnnotationQueue).where(
            AnnotationQueue.id == rule.target_id,
            AnnotationQueue.project_id == run.project_id).with_for_update())
        if queue is None:
            raise LookupError("Annotation queue not found")
        if session.scalar(select(AnnotationItem.id).where(
                AnnotationItem.queue_id == queue.id, AnnotationItem.run_id == run.id)):
            return "present"
        session.add(AnnotationItem(project_id=run.project_id, queue_id=queue.id, run_id=run.id))
        return "added"
    dataset = session.scalar(select(Dataset).where(
        Dataset.id == rule.target_id, Dataset.project_id == run.project_id)
        .with_for_update().execution_options(populate_existing=True))
    if dataset is None:
        raise LookupError("Dataset not found")
    if len(dataset.items or []) >= MAX_CASES:
        return "full"
    # The right answer is unknown, so a person fills in ``expected`` later.
    dataset.items = [*(dataset.items or []), {"input": run.input, "expected": None}]
    dataset.version += 1
    dataset.updated_at = now()
    session.add(DatasetVersion(project_id=dataset.project_id, dataset_id=dataset.id,
                               version=dataset.version, items=list(dataset.items)))
    return "added"


def apply(session: Session, run: Run, scores: list[float] | None = None) -> int:
    """Run every matching rule once for this run; return how many routed it.

    The caller commits. The match row and the routed item share its transaction, so a
    repeated job or a second low score cannot route the same run twice.
    """
    routed = 0
    for rule in rules_for(session, run):
        if rule.trigger == "run_failed":
            matches = run.status in FAILED
        else:
            matches = any(score < rule.threshold for score in scores or ())
        if not matches:
            continue
        try:
            with session.begin_nested():
                session.execute(insert(AutomationMatch).values(
                    rule_id=rule.id, run_id=run.id, outcome="added"))
                outcome = _route(session, rule, run)
                if outcome != "added":
                    match = session.get_one(AutomationMatch, (rule.id, run.id))
                    match.outcome = outcome
        except IntegrityError:
            continue
        except Exception as exc:  # noqa: BLE001 - one broken rule must not stop the others
            log.warning(json.dumps({"event": "automation_failed", "rule_id": rule.id,
                                    "run_id": run.id, "error": str(exc)[:200]}))
            continue
        routed += outcome == "added"
    return routed
