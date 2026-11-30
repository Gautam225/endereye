"""Whether each example query still runs on the space's data.

Revision ID: 0035
Revises: 0034
Create Date: 2026-11-30
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0035"
down_revision: str | Sequence[str] | None = "0034"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("knowledge_items", sa.Column("check_error", sa.Text(), nullable=True))
    op.add_column(
        "knowledge_items", sa.Column("checked_at", sa.DateTime(timezone=True), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("knowledge_items", "checked_at")
    op.drop_column("knowledge_items", "check_error")
