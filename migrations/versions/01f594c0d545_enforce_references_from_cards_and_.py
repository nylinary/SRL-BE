"""enforce the references cards and point_events added

Three columns the rework added to ``cards`` (``topic_id``, ``fact_id``, ``edge_id``) and
both columns of ``point_events`` were plain strings: the database let a card point at a
topic that no longer exists.

Р28 (see ``docs/REWORK.md``) made "delete a topic and run the pipeline over it again" a
normal operation rather than a last resort, and stage 7 does it for the whole corpus, so
these references have to clean up after themselves. All five cascade: a derived card
without its topic, fact or edge is garbage, and a checklist grade cannot even be
displayed once its card and point are gone (Р30).

``progress.question_id`` and ``reviews.question_id`` point at ``cards.id`` just as
loosely and are deliberately left that way (Р31): history outliving its card is what
``CardRepository.restore_orphaned`` recovers after a ``?replace=true`` re-import. The
pipeline's own re-runs therefore have to delete that history explicitly.

Constraints are named explicitly — Postgres' own defaults would be the same, but naming
them is what makes ``downgrade`` runnable.

Revision ID: 01f594c0d545
Revises: 80606cda3394
Create Date: 2026-12-12 21:00:53.240093

"""
from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = '01f594c0d545'
down_revision: str | Sequence[str] | None = '80606cda3394'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


# (constraint name, table, column, referenced table)
REFERENCES = [
    ("cards_topic_id_fkey", "cards", "topic_id", "topics"),
    ("cards_fact_id_fkey", "cards", "fact_id", "facts"),
    ("cards_edge_id_fkey", "cards", "edge_id", "topic_edges"),
    ("point_events_card_id_fkey", "point_events", "card_id", "cards"),
    ("point_events_point_id_fkey", "point_events", "point_id", "card_points"),
]


def upgrade() -> None:
    """Upgrade schema."""
    for name, table, column, target in REFERENCES:
        op.create_foreign_key(
            name, table, target, [column], ["id"], ondelete="CASCADE",
        )


def downgrade() -> None:
    """Downgrade schema."""
    for name, table, _column, _target in reversed(REFERENCES):
        op.drop_constraint(name, table, type_="foreignkey")
