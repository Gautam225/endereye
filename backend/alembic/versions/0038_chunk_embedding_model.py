"""Which embedding model made each chunk's vector.

Vectors from different models cannot be compared, so search only compares a question with the
chunks made by the same model, and a re-embed job moves the rest over. Existing chunks were all
made by the original local model.

Revision ID: 0038
Revises: 0037
Create Date: 2026-12-02
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0038"
down_revision: str | Sequence[str] | None = "0037"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ORIGINAL_MODEL = "BAAI/bge-small-en-v1.5"


def upgrade() -> None:
    op.add_column(
        "chunks",
        sa.Column(
            "embedding_model",
            sa.String(length=120),
            nullable=False,
            server_default=ORIGINAL_MODEL,
        ),
    )


def downgrade() -> None:
    op.drop_column("chunks", "embedding_model")
