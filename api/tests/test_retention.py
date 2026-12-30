from dataclasses import replace
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.dialects import postgresql

from si.config import settings
from si.db import Agent, Audit, Feedback, Memory, Run, Span, Webhook, WebhookDelivery
from si.retention import _purge_runs, purge


def test_run_retention_locks_selected_rows():
    statements = []

    class EmptyResult:
        def all(self):
            return []

    class Session:
        def scalars(self, statement):
            statements.append(statement)
            return EmptyResult()

    assert _purge_runs(Session(), Run.status == "interrupted") == (0, 0)
    sql = str(statements[0].compile(dialect=postgresql.dialect()))
    assert "FOR UPDATE" in sql


def test_purge_removes_only_expired_records(database, monkeypatch):
    old = datetime.now(UTC) - timedelta(days=40)
    recent = datetime.now(UTC) - timedelta(days=1)
    with database() as session:
        session.add(Agent(id="agent", project_id="test-one", name="A"))
        session.flush()
        session.add_all([
            Run(id="old-done", project_id="test-one", agent_id="agent", input="x",
                status="completed", created_at=old, followup_processed=True),
            # Runs still in flight are kept, however old.
            Run(id="old-waiting", project_id="test-one", agent_id="agent", input="x",
                status="waiting_approval", created_at=old),
            Run(id="old-cancelled-pending", project_id="test-one", agent_id="agent", input="x",
                status="cancelled", created_at=old, followup_processed=False),
            Run(id="old-cancelled-done", project_id="test-one", agent_id="agent", input="x",
                status="cancelled", created_at=old, followup_processed=True),
            Run(id="new-done", project_id="test-one", agent_id="agent", input="x",
                status="completed", created_at=recent),
            Span(id="run-span", project_id="test-one", run_id="old-done", kind="model", name="m",
                 created_at=recent),
            Span(id="old-span", project_id="test-two", kind="request", name="GET", created_at=old),
            Span(id="new-span", project_id="test-one", kind="request", name="GET", created_at=recent),
            Memory(id="old-short", project_id="test-one", session_id="s", role="user", content="x",
                   created_at=old),
            Memory(id="old-long", project_id="test-one", session_id="s", role="user", content="x",
                   long_term=True, created_at=old),
            Audit(id="old-audit", project_id="test-one", key_id="k", action="a", created_at=old),
            Audit(id="ancient-audit", project_id="test-one", key_id="k", action="a",
                  created_at=old - timedelta(days=400)),
        ])
        hook = Webhook(id="hook", project_id="test-one", url="https://hooks.example",
                       events=["*"], secret="secret", enabled=True)
        session.add(hook)
        session.add_all([
            WebhookDelivery(id="pending", project_id="test-one", webhook_id=hook.id,
                            event_id="pending-event", event="run.completed", body="{}",
                            run_id="old-done", status="pending", max_attempts=3,
                            next_attempt_at=old, created_at=old),
            WebhookDelivery(id="delivered", project_id="test-one", webhook_id=hook.id,
                            event_id="delivered-event", event="run.completed", body="{}",
                            run_id="old-done", status="delivered", max_attempts=3,
                            next_attempt_at=old, created_at=old),
        ])
        session.flush()
        session.add_all([
            Feedback(id="old-feedback", project_id="test-one", run_id="old-done", key_id="k", score=1),
            Feedback(id="new-feedback", project_id="test-one", run_id="new-done", key_id="k", score=0),
        ])
        session.commit()
    assert purge(replace(settings, retention_days=0, audit_retention_days=0), database) == {
        "spans": 0, "runs": 0, "memories": 0, "audits": 0, "webhook_deliveries": 0}
    monkeypatch.setattr("si.retention.BATCH", 1)
    counts = purge(replace(settings, retention_days=30, audit_retention_days=365), database)
    assert counts == {"spans": 2, "runs": 3, "memories": 1, "audits": 1,
                      "webhook_deliveries": 0}
    with database() as session:
        assert set(session.scalars(select(Run.id))) == {"old-waiting", "new-done"}
        assert set(session.scalars(select(Span.id))) == {"new-span"}
        assert set(session.scalars(select(Memory.id))) == {"old-long"}
        assert set(session.scalars(select(Audit.id))) == {"old-audit"}
        assert set(session.scalars(select(Feedback.id))) == {"new-feedback"}
        assert set(session.scalars(select(WebhookDelivery.id))) == {"pending"}
