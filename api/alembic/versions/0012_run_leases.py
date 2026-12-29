"""Lease running runs so several workers can recover only abandoned ones."""

from datetime import UTC, datetime, timedelta

import sqlalchemy as sa

from alembic import op

revision = "0012_run_leases"
down_revision = "0011_browser_sessions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "runs", sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True)
    )
    # Executors from the previous release do not renew leases; give their runs time to finish.
    runs = sa.table("runs", sa.column("status", sa.String),
                    sa.column("lease_expires_at", sa.DateTime(timezone=True)))
    op.execute(runs.update().where(runs.c.status.in_(["running", "cancelling"])).values(
        lease_expires_at=datetime.now(UTC) + timedelta(minutes=10)))


def downgrade() -> None:
    op.drop_column("runs", "lease_expires_at")
