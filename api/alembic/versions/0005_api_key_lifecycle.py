"""Track API key creation, last use and expiry; index time-ordered listings."""

import sqlalchemy as sa

from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None

INDEXES = {
    "ix_runs_project_created": "runs",
    "ix_spans_project_created": "spans",
    "ix_audits_project_created": "audits",
}


def upgrade() -> None:
    # Keys issued before this migration have no creation time and never expire.
    for column in ("created_at", "last_used_at", "expires_at"):
        op.add_column("api_keys", sa.Column(column, sa.DateTime(timezone=True), nullable=True))
    for name, table in INDEXES.items():
        op.create_index(name, table, ["project_id", "created_at"])


def downgrade() -> None:
    for name, table in INDEXES.items():
        op.drop_index(name, table_name=table)
    with op.batch_alter_table("api_keys") as batch:
        batch.drop_column("expires_at")
        batch.drop_column("last_used_at")
        batch.drop_column("created_at")
