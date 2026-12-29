"""Agent releases with labels, automation rules, and evaluator templates."""

import sqlalchemy as sa

from alembic import op

revision = "0015_releases_automation"
down_revision = "0014_embedding_dimensions"
branch_labels = None
depends_on = None


def _scoped() -> tuple[sa.Column, sa.Column]:
    return (sa.Column("id", sa.String(36), nullable=False),
            sa.Column("project_id", sa.String(36), nullable=False))


def upgrade() -> None:
    op.create_table(
        "agent_releases",
        sa.Column("agent_id", sa.String(36), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("config", sa.JSON(), nullable=False),
        sa.Column("notes", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        *_scoped(),
        sa.ForeignKeyConstraint(["project_id"], ["projects.id"]),
        sa.ForeignKeyConstraint(["agent_id"], ["agents.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("agent_id", "version"),
    )
    op.create_index("ix_agent_releases_project_id", "agent_releases", ["project_id"])
    op.create_table(
        "agent_labels",
        sa.Column("agent_id", sa.String(36), nullable=False),
        sa.Column("label", sa.String(50), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        *_scoped(),
        sa.ForeignKeyConstraint(["project_id"], ["projects.id"]),
        sa.ForeignKeyConstraint(["agent_id"], ["agents.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("agent_id", "label"),
    )
    op.create_index("ix_agent_labels_project_id", "agent_labels", ["project_id"])
    op.create_table(
        "automation_rules",
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("agent_id", sa.String(36), nullable=True),
        sa.Column("trigger", sa.String(20), nullable=False),
        sa.Column("threshold", sa.Float(), nullable=False),
        sa.Column("action", sa.String(20), nullable=False),
        sa.Column("target_id", sa.String(36), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        *_scoped(),
        sa.ForeignKeyConstraint(["project_id"], ["projects.id"]),
        sa.ForeignKeyConstraint(["agent_id"], ["agents.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    for column in ("project_id", "agent_id", "target_id"):
        op.create_index(f"ix_automation_rules_{column}", "automation_rules", [column])
    op.create_table(
        "automation_matches",
        sa.Column("rule_id", sa.String(36), nullable=False),
        sa.Column("run_id", sa.String(36), nullable=False),
        sa.Column("outcome", sa.String(20), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["rule_id"], ["automation_rules.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["run_id"], ["runs.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("rule_id", "run_id"),
    )
    op.create_index("ix_automation_matches_run_id", "automation_matches", ["run_id"])
    op.add_column("runs", sa.Column("release_version", sa.Integer(), nullable=True))
    op.add_column("online_eval_rules", sa.Column("template", sa.String(50), nullable=True))


def downgrade() -> None:
    op.drop_column("online_eval_rules", "template")
    op.drop_column("runs", "release_version")
    op.drop_table("automation_matches")
    op.drop_table("automation_rules")
    op.drop_table("agent_labels")
    op.drop_table("agent_releases")
