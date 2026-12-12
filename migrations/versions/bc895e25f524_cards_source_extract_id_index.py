"""add the cards.source_extract_id index the old migration list missed

Drift the baseline caught. ``Card.source_extract_id`` is declared ``index=True``, but the
old hand-written list only ran ``ALTER TABLE cards ADD COLUMN IF NOT EXISTS
source_extract_id`` — ``create_all`` never adds an index to a table that already exists,
so every live database has the column without its index. ``alembic check`` on a stamped
copy of production is what surfaced it.

Idempotent on purpose: a database built from the baseline already has the index (the
baseline creates it), a live one does not.

Revision ID: bc895e25f524
Revises: 03ad3972cb8c
Create Date: 2026-12-12

"""
from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'bc895e25f524'
down_revision: Union[str, Sequence[str], None] = '03ad3972cb8c'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("CREATE INDEX IF NOT EXISTS ix_cards_source_extract_id "
               "ON cards (source_extract_id)")


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ix_cards_source_extract_id")
