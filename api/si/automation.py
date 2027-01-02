"""Automation rules: route failed or low-scoring runs to a review queue or a dataset."""

from __future__ import annotations

import json
import logging

from sqlalchemy import insert, or_, select, tuple_
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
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


def matching_rules(session: Session, run: Run,
                   scores: list[float] | None = None) -> list[AutomationRule]:
    return [rule for rule in rules_for(session, run)
            if (run.status in FAILED if rule.trigger == "run_failed"
                else any(score < rule.threshold for score in scores or ()))]


def lock_targets(session: Session, rules: list[AutomationRule], *,
                 source_queue: tuple[str, str] | None = None) -> None:
    """Lock all destinations before matches or items, queues first and then datasets."""
    for model, action in ((AnnotationQueue, "annotation_queue"), (Dataset, "dataset")):
        targets = {(rule.project_id, rule.target_id) for rule in rules if rule.action == action}
        if model is AnnotationQueue and source_queue is not None:
            targets.add(source_queue)
        if targets:
            session.scalars(select(model).where(
                tuple_(model.project_id, model.id).in_(sorted(targets)))
                .order_by(model.project_id, model.id).with_for_update()
                .execution_options(populate_existing=True)).all()


def _lock_target(session: Session, rule: AutomationRule, run: Run) -> AnnotationQueue | Dataset:
    # Deletion locks the destination before deleting its rules; routing must do the same.
    if rule.action == "annotation_queue":
        queue = session.scalar(select(AnnotationQueue).where(
            AnnotationQueue.id == rule.target_id,
            AnnotationQueue.project_id == run.project_id).with_for_update())
        if queue is None:
            raise LookupError("Annotation queue not found")
        return queue
    dataset = session.scalar(select(Dataset).where(
        Dataset.id == rule.target_id, Dataset.project_id == run.project_id)
        .with_for_update().execution_options(populate_existing=True))
    if dataset is None:
        raise LookupError("Dataset not found")
    return dataset


def _route(session: Session, rule: AutomationRule, run: Run,
           target: AnnotationQueue | Dataset) -> str:
    if rule.action == "annotation_queue":
        queue = target
        assert isinstance(queue, AnnotationQueue)
        if session.scalar(select(AnnotationItem.id).where(
                AnnotationItem.queue_id == queue.id, AnnotationItem.run_id == run.id)):
            return "present"
        session.add(AnnotationItem(project_id=run.project_id, queue_id=queue.id, run_id=run.id))
        return "added"
    dataset = target
    assert isinstance(dataset, Dataset)
    if len(dataset.items or []) >= MAX_CASES:
        return "full"
    # The right answer is unknown, so a person fills in ``expected`` later.
    dataset.items = [*(dataset.items or []), {"input": run.input, "expected": None}]
    dataset.version += 1
    dataset.updated_at = now()
    session.add(DatasetVersion(project_id=dataset.project_id, dataset_id=dataset.id,
                               version=dataset.version, items=list(dataset.items)))
    return "added"


def apply(session: Session, run: Run, scores: list[float] | None = None, *,
          prepared_rules: list[AutomationRule] | None = None) -> int:
    """Run every matching rule once for this run; return how many routed it.

    The caller commits. The match row and the routed item share its transaction, so a
    repeated job or a second low score cannot route the same run twice. A caller passing
    prepared_rules must already hold the run and every destination lock for that snapshot.
    """
    if prepared_rules is None:
        # NO KEY UPDATE also permits existing feedback foreign-key KEY SHARE locks.
        session.execute(select(Run.id).where(Run.id == run.id)
                        .with_for_update(key_share=True)).all()
        prepared_rules = matching_rules(session, run, scores)
        lock_targets(session, prepared_rules)
    routed = 0
    for rule in prepared_rules:
        try:
            with session.begin_nested():
                target = _lock_target(session, rule, run)
                session.execute(insert(AutomationMatch).values(
                    rule_id=rule.id, run_id=run.id, outcome="added"))
                outcome = _route(session, rule, run, target)
                if outcome != "added":
                    match = session.get_one(AutomationMatch, (rule.id, run.id))
                    match.outcome = outcome
        except IntegrityError:
            # The match's unique key makes a concurrent or repeated insert idempotent.
            if session.scalar(select(AutomationMatch.rule_id).where(
                    AutomationMatch.rule_id == rule.id,
                    AutomationMatch.run_id == run.id)) is not None:
                continue
            # A rule may be deleted after the snapshot without deleting its destination.
            if session.scalar(select(AutomationRule.id).where(
                    AutomationRule.id == rule.id)) is None:
                continue
            raise
        except SQLAlchemyError:
            # Database failures must leave the owning follow-up transaction retryable.
            raise
        except Exception as exc:  # noqa: BLE001 - one broken rule must not stop the others
            log.warning(json.dumps({"event": "automation_failed", "rule_id": rule.id,
                                    "run_id": run.id, "error": str(exc)[:200]}))
            continue
        routed += outcome == "added"
    return routed
