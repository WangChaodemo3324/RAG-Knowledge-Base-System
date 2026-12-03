"""Serialize archived generation per conversation with a fenced lease."""

import sqlalchemy as sa
from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("conversations", sa.Column("generation_request_id", sa.String(80), nullable=True))
    op.add_column("conversations", sa.Column("generation_owner", sa.String(32), nullable=True))
    op.add_column("conversations", sa.Column("generation_expires_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    for column in ("generation_expires_at", "generation_owner", "generation_request_id"):
        op.drop_column("conversations", column)
