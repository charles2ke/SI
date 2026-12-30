"""Index run recovery and pending follow-up queries."""

import sqlalchemy as sa

from alembic import op

revision = "0018_run_recovery_indexes"
down_revision = "0017_durable_run_followups"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index("ix_runs_recovery_status_lease", "runs",
                    ["status", "lease_expires_at", "created_at"])
    op.create_index("ix_runs_followup_pending_created", "runs", ["created_at"],
                    postgresql_where=sa.text("followup_processed IS FALSE"),
                    sqlite_where=sa.text("followup_processed IS 0"))


def downgrade() -> None:
    op.drop_index("ix_runs_followup_pending_created", table_name="runs")
    op.drop_index("ix_runs_recovery_status_lease", table_name="runs")
