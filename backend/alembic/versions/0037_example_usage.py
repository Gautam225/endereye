"""How often each example query is shown to the AI and used in an answer.

Revision ID: 0037
Revises: 0036
Create Date: 2026-11-30
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0037"
down_revision: str | Sequence[str] | None = "0036"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    for name in ("shown_count", "used_count"):
        op.add_column(
            "knowledge_items",
            sa.Column(name, sa.Integer(), nullable=False, server_default="0"),
        )
    op.add_column(
        "knowledge_items", sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("knowledge_items", "last_used_at")
    op.drop_column("knowledge_items", "used_count")
    op.drop_column("knowledge_items", "shown_count")
