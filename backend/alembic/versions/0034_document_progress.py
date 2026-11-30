"""Where the reading of a document has got to, so the library can show progress.

Revision ID: 0034
Revises: 0033
Create Date: 2026-11-24
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0034"
down_revision: str | Sequence[str] | None = "0033"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("documents", sa.Column("progress_stage", sa.String(16), nullable=True))
    op.add_column("documents", sa.Column("progress_done", sa.Integer(), nullable=True))
    op.add_column("documents", sa.Column("progress_total", sa.Integer(), nullable=True))
    op.add_column(
        "documents", sa.Column("progress_started_at", sa.DateTime(timezone=True), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("documents", "progress_started_at")
    op.drop_column("documents", "progress_total")
    op.drop_column("documents", "progress_done")
    op.drop_column("documents", "progress_stage")
