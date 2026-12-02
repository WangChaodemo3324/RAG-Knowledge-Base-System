"""Persist object-backed documents and asynchronous index jobs."""

import sqlalchemy as sa
from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("index_versions", sa.Column("content_revision", sa.BigInteger, server_default="0", nullable=False))
    op.add_column("documents", sa.Column("source_object_key", sa.String(255)))
    op.create_table(
        "document_ingest_jobs",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("object_key", sa.String(255), nullable=False, unique=True),
        sa.Column("file_name", sa.String(500), nullable=False),
        sa.Column("file_hash", sa.String(64), nullable=False),
        sa.Column("file_size", sa.BigInteger, nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("attempts", sa.Integer, nullable=False),
        sa.Column("available_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("dispatched_at", sa.DateTime(timezone=True)),
        sa.Column("lease_until", sa.DateTime(timezone=True)),
        sa.Column("claim_token", sa.String(32)),
        sa.Column("error", sa.Text, nullable=False),
    )
    op.create_index("ix_ingest_jobs_dispatch", "document_ingest_jobs", ["status", "available_at", "dispatched_at"])
    op.create_index("ix_ingest_jobs_document", "document_ingest_jobs", ["file_name", "id"])


def downgrade() -> None:
    op.drop_table("document_ingest_jobs")
    op.drop_column("documents", "source_object_key")
    op.drop_column("index_versions", "content_revision")
