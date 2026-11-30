"""Examples that wait for an editor's approval.

Revision ID: 0036
Revises: 0035
Create Date: 2026-11-30
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0036"
down_revision: str | Sequence[str] | None = "0035"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "knowledge_items",
        sa.Column("status", sa.String(12), server_default="active", nullable=False),
    )
    op.create_check_constraint(
        op.f("ck_knowledge_items_status"), "knowledge_items", "status IN ('active', 'suggested')"
    )


def downgrade() -> None:
    op.drop_constraint(op.f("ck_knowledge_items_status"), "knowledge_items", type_="check")
    op.drop_column("knowledge_items", "status")
