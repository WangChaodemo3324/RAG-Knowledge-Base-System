"""Track generations validated in Milvus and Elasticsearch."""

import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "index_versions",
        sa.Column("external_search_ready", sa.Boolean, server_default=sa.false(), nullable=False),
    )


def downgrade() -> None:
    op.drop_column("index_versions", "external_search_ready")
