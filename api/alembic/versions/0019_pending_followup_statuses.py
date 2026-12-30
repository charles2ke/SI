"""Keep only recoverable terminal runs in the pending follow-up index."""

import sqlalchemy as sa

from alembic import op

revision = "0019_pending_followup_statuses"
down_revision = "0018_run_recovery_indexes"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_index("ix_runs_followup_pending_created", table_name="runs")
    op.create_index(
        "ix_runs_followup_pending_created", "runs", ["created_at"],
        postgresql_where=sa.text(
            "followup_processed IS FALSE AND status IN ('completed', 'failed', 'interrupted')"),
        sqlite_where=sa.text(
            "followup_processed IS 0 AND status IN ('completed', 'failed', 'interrupted')"),
    )


def downgrade() -> None:
    op.drop_index("ix_runs_followup_pending_created", table_name="runs")
    op.create_index(
        "ix_runs_followup_pending_created", "runs", ["created_at"],
        postgresql_where=sa.text("followup_processed IS FALSE"),
        sqlite_where=sa.text("followup_processed IS 0"),
    )
