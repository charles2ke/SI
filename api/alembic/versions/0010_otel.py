"""Track OTLP export per span and serialize exporters."""

import sqlalchemy as sa

from alembic import op

revision = "0010_otel"
down_revision = "0009_exposures"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Replay existing spans: a legacy Redis cursor cannot identify late commits.
    op.add_column(
        "spans", sa.Column("otlp_exported", sa.Boolean(), server_default=sa.false(), nullable=False)
    )
    op.create_index("ix_spans_otlp_pending", "spans", ["otlp_exported", "created_at", "id"])
    op.create_table("otlp_export_lock", sa.Column("id", sa.Integer(), primary_key=True))
    op.execute("INSERT INTO otlp_export_lock (id) VALUES (1)")


def downgrade() -> None:
    op.drop_table("otlp_export_lock")
    op.drop_index("ix_spans_otlp_pending", table_name="spans")
    op.drop_column("spans", "otlp_exported")
