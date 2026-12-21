"""SQLModel tables and the engine factory (PostgreSQL).

Tables:

- ``cards`` — the content you author. ``question``/``answer`` are ProseMirror
  documents (JSONB) — the portable rich-text format the TipTap editor produces and
  every future client (web, extension, React Native) can render.
- ``progress`` — FSRS scheduling state, one row per card (keyed by ``cards.id``).
  ``card_json`` holds the serialised ``fsrs.Card``; ``due``/``state`` are denormalised
  for the picker; ``reps``/``rating_sum``/``last_rating`` back the stats aggregates.
- ``reviews`` — the raw append-only grade log.
- ``fsrs_params`` — trained FSRS weight sets; the newest is loaded at startup.
"""

from __future__ import annotations

from sqlalchemy import ForeignKey, LargeBinary, Text
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Column, Field, SQLModel
from sqlmodel.sql.sqltypes import AutoString


def _empty_doc() -> dict:
    """An empty ProseMirror document."""
    return {"type": "doc", "content": []}


def _ref(target: str, *, nullable: bool = False) -> Column:
    """A uuid-hex reference into the knowledge layer that the database enforces.

    Only the three columns the rework added to ``cards`` use this. A derived card
    without its topic, fact or edge is garbage, so all three cascade: deleting a topic
    to run the pipeline over it again (Р28 in ``docs/REWORK.md`` makes that a normal
    operation) cleans up after itself instead of leaving cards pointing into nothing.

    ``progress.question_id`` and ``reviews.question_id`` deliberately stay unenforced
    (Р31): history outliving its card is what ``restore_orphaned`` recovers after a
    ``?replace=true`` re-import. ``user_id`` stays a plain string everywhere — see the
    conventions note in ``gitbook/knowledge.py``.
    """
    return Column(
        AutoString,
        ForeignKey(target, ondelete="CASCADE"),
        nullable=nullable,
        index=True,
    )


class User(SQLModel, table=True):
    __tablename__ = "users"

    id: str = Field(primary_key=True)  # uuid hex
    email: str | None = Field(default=None, index=True)  # may be null (e.g. VK w/o email)
    name: str = ""
    avatar_url: str = ""
    provider: str = ""          # last provider used to sign in ('password' for email/pw)
    password_hash: str | None = None   # set only for email/password accounts
    is_admin: bool = False
    created_at: float = 0.0
    last_login: float = 0.0
    # New atoms a day the owner aims for (Р48): a goal, not a cap. NULL = DAILY_NEW_ATOMS.
    daily_new_goal: int | None = None


class OAuthAccount(SQLModel, table=True):
    """A (provider, subject) identity linked to a user — lets one user attach several."""

    __tablename__ = "oauth_accounts"

    id: int | None = Field(default=None, primary_key=True)
    provider: str = Field(index=True)
    subject: str = Field(index=True)   # the provider's stable user id
    user_id: str = Field(index=True)
    created_at: float = 0.0


class Card(SQLModel, table=True):
    __tablename__ = "cards"

    id: str = Field(primary_key=True)
    user_id: str = Field(default="", index=True)
    # ProseMirror/TipTap documents — the reusable rich-text content model.
    question: dict = Field(default_factory=_empty_doc, sa_column=Column(JSONB, nullable=False))
    answer: dict = Field(default_factory=_empty_doc, sa_column=Column(JSONB, nullable=False))
    theme: str = Field(default="", index=True)
    subtheme: str = ""
    tags: list[str] = Field(default_factory=list, sa_column=Column(JSONB, nullable=False))
    position: float = Field(default=0.0, index=True)  # manual ordering
    source_extract_id: str | None = Field(default=None, index=True)  # if made from a reading extract
    created_at: float = Field(default=0.0, index=True)
    updated_at: float = Field(default=0.0, index=True)

    # --- rework (see docs/REWORK.md) -------------------------------------------------
    # What the card *is*. Everything written before the rework is 'legacy' until the
    # pipeline turns it into a topic's synthesis card, so the default is deliberate.
    kind: str = Field(default="legacy", index=True)
    # 'atomic' | 'list' | 'synthesis' | 'bridge' | 'toc' | 'legacy'
    # Exactly one of these is set, depending on kind: a synthesis/toc card belongs to a
    # topic, an atomic card to a fact, a bridge card to the edge it was built from.
    topic_id: str | None = Field(default=None, sa_column=_ref("topics.id", nullable=True))
    fact_id: str | None = Field(default=None, sa_column=_ref("facts.id", nullable=True))
    edge_id: str | None = Field(default=None, sa_column=_ref("topic_edges.id", nullable=True))
    # When the card became available. Read per kind (Р38 in docs/REWORK.md):
    # - atomic / legacy: no lock — null means available now;
    # - synthesis / toc (/ bridge, stage 5): null means **locked**; stamped the moment
    #   the card opens and never cleared (gitbook/synthesis.py).
    unlocked_at: float | None = Field(default=None, index=True)
    # Superseded cards are archived, never deleted: their review history is training
    # data for the FSRS optimiser.
    archived: bool = Field(default=False, index=True)


class ReadingItem(SQLModel, table=True):
    """Incremental-reading tree: documents (roots) and their nested extracts.

    A ``document`` (parent_id=None) holds imported text (TXT/PDF). An ``extract`` is a
    selection lifted from its parent's text; extracts can themselves be extracted from,
    giving an unbounded hierarchy. Cards are then made from extracts (answer = the text).
    """

    __tablename__ = "reading_items"

    id: str = Field(primary_key=True)
    user_id: str = Field(default="", index=True)
    parent_id: str | None = Field(default=None, index=True)
    kind: str = "extract"                 # 'document' | 'extract'
    title: str = ""
    content: str = Field(default="", sa_column=Column(Text, nullable=False))
    source_kind: str = ""                 # 'text' | 'pdf' (documents only)
    position: float = Field(default=0.0, index=True)
    created_at: float = 0.0
    updated_at: float = 0.0


class ReadingBlob(SQLModel, table=True):
    """The original bytes of an uploaded PDF, so the client can render it as-is.

    Kept out of ``reading_items`` so the tree/content queries never haul megabytes of
    binary. One row per PDF document, keyed by the item id; deleted with its item.
    """

    __tablename__ = "reading_blobs"

    item_id: str = Field(primary_key=True)
    data: bytes = Field(sa_column=Column(LargeBinary, nullable=False))


class Progress(SQLModel, table=True):
    __tablename__ = "progress"

    question_id: str = Field(primary_key=True)
    user_id: str = Field(default="", index=True)
    card_json: dict = Field(sa_column=Column(JSONB, nullable=False))
    due: float = Field(index=True)
    state: int
    reps: int = 0
    rating_sum: int = 0
    last_rating: int = 0
    last_review: float = 0.0
    theme: str = ""
    subtheme: str = ""
    section: str = ""
    question_text: str = ""


class Review(SQLModel, table=True):
    __tablename__ = "reviews"

    id: int | None = Field(default=None, primary_key=True)
    user_id: str = Field(default="", index=True)
    question_id: str = Field(index=True)
    rating: int
    reviewed_at: float
    # Where the grade came from. The weight optimiser must be able to drop grades the
    # owner did not give directly: a rating derived from a synthesis checklist, or from
    # the probe shown after a structural miss, is not an independent recall event.
    source: str = Field(default="direct", index=True)  # direct|from_synthesis|from_probe
    # What this grade scheduled: the card's next due time and FSRS stability right
    # after it. Without them "I graded it Easy for 4 days and it came back tomorrow"
    # can only be answered by replaying FSRS, and fuzz makes that replay approximate.
    # NULL on rows written before the columns existed.
    due_after: float | None = Field(default=None)
    stability_after: float | None = Field(default=None)


class FsrsParams(SQLModel, table=True):
    __tablename__ = "fsrs_params"

    id: int | None = Field(default=None, primary_key=True)
    user_id: str = Field(default="", index=True)
    weights: list[float] = Field(sa_column=Column(JSONB, nullable=False))
    desired_retention: float
    review_count: int
    trained_at: float


# The knowledge layer's tables live in ``gitbook/knowledge.py``; importing it here
# registers them with the same ``SQLModel.metadata`` that Alembic diffs against, so
# nothing has to remember to import that module separately.
from gitbook import knowledge as knowledge  # noqa: E402,F401  (side effect: registration)


def normalise_dsn(database_url: str) -> str:
    """Force the psycopg (v3) driver — SQLAlchemy defaults ``postgresql://`` to psycopg2."""
    for prefix in ("postgresql+psycopg://", "postgresql+psycopg2://"):
        if database_url.startswith(prefix):
            return database_url
    if database_url.startswith("postgres://"):
        return "postgresql+psycopg://" + database_url[len("postgres://"):]
    if database_url.startswith("postgresql://"):
        return "postgresql+psycopg://" + database_url[len("postgresql://"):]
    return database_url


def make_engine(database_url: str):
    """A pooled engine. Creates nothing: the schema is owned by Alembic.

    Before the rework this function also ran ``create_all`` plus a hand-written list of
    ``ADD COLUMN IF NOT EXISTS`` statements on every boot. Schema changes now live in
    ``migrations/`` — see ``gitbook/migrate.py`` and ``docs/data-model.md``.
    """
    from sqlmodel import create_engine

    return create_engine(normalise_dsn(database_url), pool_pre_ping=True)
