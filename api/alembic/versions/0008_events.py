"""Claim online evaluations before invoking a scorer."""

import sqlalchemy as sa

from alembic import op

revision = "0008_events"
down_revision = "0007"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "online_eval_claims",
        sa.Column("rule_id", sa.String(36), nullable=False),
        sa.Column("run_id", sa.String(36), nullable=False),
        sa.Column("token", sa.String(36), nullable=False),
        sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("completed", sa.Boolean(), nullable=False),
        sa.ForeignKeyConstraint(["rule_id"], ["online_eval_rules.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["run_id"], ["runs.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("rule_id", "run_id"),
    )
    op.execute(
        "INSERT INTO online_eval_claims (rule_id, run_id, token, claimed_at, completed) "
        "SELECT r.id, f.run_id, r.id, MIN(f.created_at), true FROM feedback f "
        "JOIN online_eval_rules r ON f.source = 'online:' || r.id "
        "JOIN runs ON runs.id = f.run_id GROUP BY r.id, f.run_id"
    )


def downgrade() -> None:
    op.drop_table("online_eval_claims")
