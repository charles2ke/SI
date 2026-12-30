"""Recover terminal-run follow-ups after worker interruption."""

import sqlalchemy as sa

from alembic import op

revision = "0017_durable_run_followups"
down_revision = "0016_users_memberships"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "runs",
        sa.Column("followup_processed", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.add_column(
        "runs", sa.Column("followup_attempted_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.execute(sa.text(
        "UPDATE runs SET followup_processed = "
        "CASE WHEN status IN ('completed', 'failed', 'interrupted', 'cancelled') "
        "THEN TRUE ELSE FALSE END"
    ))


def downgrade() -> None:
    with op.batch_alter_table("runs") as batch:
        batch.drop_column("followup_attempted_at")
        batch.drop_column("followup_processed")
