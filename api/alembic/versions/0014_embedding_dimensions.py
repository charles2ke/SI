"""Allow embeddings of any length and record which model produced them."""

import sqlalchemy as sa

from alembic import op

revision = "0014_embedding_dimensions"
down_revision = "0013_webhook_deliveries"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Every earlier vector has 64 dimensions, but migration 0014 cannot infer which model
    # produced it. Leave provenance unknown so it is re-embedded before semantic search.
    op.add_column("chunks", sa.Column("embedding_dimensions", sa.Integer(), nullable=False,
                                      server_default="64"))
    op.add_column("chunks", sa.Column("embedding_model", sa.String(200), nullable=True))
    if op.get_bind().dialect.name == "postgresql":
        op.execute("ALTER TABLE chunks ALTER COLUMN embedding TYPE vector")
        op.alter_column("chunks", "embedding_dimensions", server_default=None)


def downgrade() -> None:
    # The old column holds 64 dimensions only; other chunks must be re-embedded or deleted first.
    if op.get_bind().dialect.name == "postgresql":
        op.execute("ALTER TABLE chunks ALTER COLUMN embedding TYPE vector(64)")
    op.drop_column("chunks", "embedding_model")
    op.drop_column("chunks", "embedding_dimensions")
