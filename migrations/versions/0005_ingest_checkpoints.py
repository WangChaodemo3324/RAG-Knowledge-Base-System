"""Resume asynchronous document ingest from durable stage checkpoints."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    table = "document_ingest_jobs"
    op.add_column(table, sa.Column("stage", sa.String(16), server_default="parse", nullable=False))
    op.add_column(table, sa.Column("stage_attempts", sa.Integer, server_default="0", nullable=False))
    op.add_column(table, sa.Column("last_error_stage", sa.String(16)))
    op.add_column(table, sa.Column("last_error_code", sa.String(40)))
    op.add_column(table, sa.Column("checkpoints", JSONB))
    op.add_column(table, sa.Column("publication_elapsed_ms", sa.BigInteger))
    op.execute("UPDATE document_ingest_jobs SET stage = 'publish' WHERE status = 'published'")


def downgrade() -> None:
    for column in ("publication_elapsed_ms", "checkpoints", "last_error_code", "last_error_stage", "stage_attempts", "stage"):
        op.drop_column("document_ingest_jobs", column)
