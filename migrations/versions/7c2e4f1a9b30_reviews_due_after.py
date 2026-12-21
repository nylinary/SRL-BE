"""reviews.due_after, reviews.stability_after: what each grade scheduled

So a card's history shows the interval every grade set, not just its last one: the
owner's "it said 4 days and came back the next day" can then be checked directly.
NULL for rows written before this revision; no backfill (FSRS fuzz makes a replay
approximate, and guessed values would look like recorded ones).

Revision ID: 7c2e4f1a9b30
Revises: 5d1e9a7c3b20
Create Date: 2026-12-21 14:00:00

"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = '7c2e4f1a9b30'
down_revision: str | Sequence[str] | None = '5d1e9a7c3b20'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("reviews", sa.Column("due_after", sa.Float(), nullable=True))
    op.add_column("reviews", sa.Column("stability_after", sa.Float(), nullable=True))


def downgrade() -> None:
    op.drop_column("reviews", "stability_after")
    op.drop_column("reviews", "due_after")
