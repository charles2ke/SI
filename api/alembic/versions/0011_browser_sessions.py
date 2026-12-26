"""Let agent runs share a named browser session for computer use."""

import sqlalchemy as sa

from alembic import op

revision = "0011_browser_sessions"
down_revision = "0010_otel"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("runs", sa.Column("browser_session_id", sa.String(64), nullable=True))


def downgrade() -> None:
    op.drop_column("runs", "browser_session_id")
