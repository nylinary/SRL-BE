"""users.daily_new_goal: the owner's daily goal of new atoms

Р48 (see ``docs/REWORK.md``): new atoms a day are a goal the owner picks, not a cap
from the environment. NULL means "not chosen yet" and falls back to ``DAILY_NEW_ATOMS``
(10), so existing users need no backfill.

Revision ID: 5d1e9a7c3b20
Revises: 01f594c0d545
Create Date: 2026-12-17 23:10:00

"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = '5d1e9a7c3b20'
down_revision: str | Sequence[str] | None = '01f594c0d545'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("users", sa.Column("daily_new_goal", sa.Integer(), nullable=True))


def downgrade() -> None:
    op.drop_column("users", "daily_new_goal")
