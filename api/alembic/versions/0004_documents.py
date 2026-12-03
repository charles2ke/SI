"""Track the documents that chunks were indexed from."""

import sqlalchemy as sa

from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "documents",
        sa.Column("collection_id", sa.String(length=36), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("source", sa.String(length=20), nullable=False),
        sa.Column("bytes", sa.Integer(), nullable=False),
        sa.Column("chunks", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("project_id", sa.String(length=36), nullable=False),
        sa.ForeignKeyConstraint(["collection_id"], ["collections.id"]),
        sa.ForeignKeyConstraint(["project_id"], ["projects.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_documents_collection_id", "documents", ["collection_id"])
    op.create_index("ix_documents_project_id", "documents", ["project_id"])
    # Existing chunks keep a null document_id; they still belong to their collection.
    with op.batch_alter_table("chunks") as batch:
        batch.add_column(sa.Column("document_id", sa.String(length=36), nullable=True))
        batch.create_foreign_key("fk_chunks_document_id", "documents", ["document_id"], ["id"])
        batch.create_index("ix_chunks_document_id", ["document_id"])


def downgrade() -> None:
    with op.batch_alter_table("chunks") as batch:
        batch.drop_index("ix_chunks_document_id")
        batch.drop_constraint("fk_chunks_document_id", type_="foreignkey")
        batch.drop_column("document_id")
    op.drop_index("ix_documents_project_id", table_name="documents")
    op.drop_index("ix_documents_collection_id", table_name="documents")
    op.drop_table("documents")
