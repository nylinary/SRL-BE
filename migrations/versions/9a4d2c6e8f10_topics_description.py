"""topics.description: one short sentence under the topic's title

Р69 (see ``docs/REWORK.md``). ``scope`` is written for the AI ("what belongs and what does
not"); this is what the owner reads. Existing topics start with an empty string.

Revision ID: 9a4d2c6e8f10
Revises: 7c2e4f1a9b30
Create Date: 2026-12-31 03:40:00

"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = '9a4d2c6e8f10'
down_revision: str | Sequence[str] | None = '7c2e4f1a9b30'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("topics", sa.Column("description", sa.Text(), nullable=False,
                                      server_default=""))


def downgrade() -> None:
    op.drop_column("topics", "description")
