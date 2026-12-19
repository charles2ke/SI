"""Make experiment exposures unique by subject, variant and prompt version."""

import sqlalchemy as sa

from alembic import op

revision = "0009_exposures"
down_revision = "0008_events"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Collapse any records created by concurrent renders before enforcing identity.
    op.execute(sa.text(
        "DELETE FROM experiment_exposures WHERE id IN ("
        "SELECT id FROM ("
        "SELECT id, row_number() OVER ("
        "PARTITION BY experiment_id, subject, variant, version "
        "ORDER BY CASE WHEN score IS NULL THEN 1 ELSE 0 END, created_at DESC, id DESC"
        ") AS duplicate_number FROM experiment_exposures"
        ") ranked WHERE duplicate_number > 1)"
    ))
    with op.batch_alter_table("experiment_exposures") as batch_op:
        batch_op.create_unique_constraint(
            "uq_experiment_exposures_identity",
            ["experiment_id", "subject", "variant", "version"],
        )


def downgrade() -> None:
    with op.batch_alter_table("experiment_exposures") as batch_op:
        batch_op.drop_constraint("uq_experiment_exposures_identity", type_="unique")
