"""The knowledge layer: topics, their graph, passages, facts and checklist points.

Why these tables exist (the full rationale is in ``docs/REWORK.md``):

- ``sources`` → ``topics`` → ``passages`` → ``facts`` is the pipeline's output chain.
  A source is whatever the owner fed in (an upload, pasted text, or one legacy card);
  the AI splits it into topics, a topic's text into passages, and a passage into
  **facts** — single statements that are the unit of memory. FSRS schedules cards, but
  what a card *is about* is a fact, and a fact can belong to several topics
  (``fact_topics``), which is how overlapping themes are detected instead of guessed.
- ``topic_edges`` is the topic graph: ``part_of`` for nesting (a topic may have several
  parents), ``related``/``prerequisite`` for everything else, each with a ``weight``
  and the ``signals`` it was computed from, so a weight can always be explained.
- ``card_points`` and ``point_events`` drive the synthesis card: a point is one line of
  its checklist bound to a fact, and every grade of a point is logged — repeated
  ``no_structure`` misses are what later justify a table-of-contents card.
- ``jobs`` is the pipeline queue: each AI step is a row, so a run can be resumed,
  retried and costed instead of living inside one HTTP request.

Conventions kept from the pre-rework tables: ids are uuid hex strings, timestamps are
float epoch seconds, and ``user_id`` is a plain indexed string (no constraint), because
``users`` predates these tables and is never cascade-deleted.

Inside this layer the references **are** real foreign keys, and which ones cascade is a
deliberate split between *belonging* and *provenance*:

- ``CASCADE`` where the row is meaningless without its parent — a passage without its
  topic, an edge without an endpoint, a membership, a checklist point without its card.
- ``SET NULL`` where the reference only records **where something came from**:
  ``facts.passage_id``, ``topics.source_id``, ``passages.source_id``. Deleting the
  upload a topic was built from, or re-chunking a topic into new passages, must not
  delete the knowledge extracted from it — a fact already shared with another topic
  would vanish with it. The test suite covers exactly that case.
"""

from __future__ import annotations

from pgvector.sqlalchemy import Vector
from sqlalchemy import REAL, Column, ForeignKey, Index, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field, SQLModel
from sqlmodel.sql.sqltypes import AutoString

# Must match ``ai.embedder.DIMENSIONS``. The dimension is part of the schema: changing
# the embedding model to one with a different width needs a migration, not a setting.
EMBEDDING_DIM = 384


# The HNSW indexes below are declared on the models, not only in the migration, so
# ``alembic check`` sees the same schema the database has.

def _fk(target: str, *, nullable: bool = False, index: bool = True,
        ondelete: str = "CASCADE") -> Column:
    """A uuid-hex reference inside the knowledge layer. See the module docstring."""
    return Column(
        AutoString,
        ForeignKey(target, ondelete=ondelete),
        nullable=nullable,
        index=index,
    )


class Source(SQLModel, table=True):
    """The raw material a topic tree was built from."""

    __tablename__ = "sources"

    id: str = Field(primary_key=True)
    user_id: str = Field(default="", index=True)
    kind: str = "text"            # 'upload' | 'text' | 'pdf' | 'legacy_card'
    title: str = ""
    text: str = Field(default="", sa_column=Column(Text, nullable=False))
    meta: dict = Field(default_factory=dict, sa_column=Column(JSONB, nullable=False))
    created_at: float = Field(default=0.0, index=True)


class Topic(SQLModel, table=True):
    """A node of the topic graph.

    ``scope`` is one or two sentences saying what belongs to the topic and what does
    not — it is what keeps the AI's later splits from drifting. ``description`` is for the
    owner: one short sentence under the title (Р69), '' where nobody wrote one.
    ``depth_status`` says
    whether the topic still wants splitting (``open``), has stopped yielding new facts
    (``saturated``), or is small enough to be a single card (``leaf``).
    """

    __tablename__ = "topics"
    __table_args__ = (
        Index(
            "ix_topics_embedding_hnsw",
            "embedding",
            postgresql_using="hnsw",
            postgresql_ops={"embedding": "vector_cosine_ops"},
        ),
    )

    id: str = Field(primary_key=True)
    user_id: str = Field(default="", index=True)
    title: str = Field(default="", index=True)
    scope: str = Field(default="", sa_column=Column(Text, nullable=False))
    description: str = Field(
        default="", sa_column=Column(Text, nullable=False, server_default="")
    )
    language: str = "ru"
    embedding: list[float] | None = Field(
        default=None, sa_column=Column(Vector(EMBEDDING_DIM), nullable=True)
    )
    depth_status: str = "open"    # 'open' | 'saturated' | 'leaf'
    visibility: str = "private"   # 'private' | 'public'
    source_id: str | None = Field(
        default=None, sa_column=_fk("sources.id", nullable=True, ondelete="SET NULL")
    )
    position: float = Field(default=0.0, index=True)
    created_at: float = Field(default=0.0, index=True)
    updated_at: float = Field(default=0.0, index=True)


class TopicEdge(SQLModel, table=True):
    """A weighted link between two topics.

    ``signals`` keeps the parts the weight was made of (shared facts, embedding
    cosine, the LLM's verdict) so a surprising weight can be traced rather than
    re-guessed. One (from, to, kind) triple exists at most once.
    """

    __tablename__ = "topic_edges"
    __table_args__ = (
        UniqueConstraint("from_topic_id", "to_topic_id", "kind", name="uq_topic_edges_pair"),
        {"comment": "Topic graph; weight formula in docs/REWORK.md §6.3."},
    )

    id: str = Field(primary_key=True)
    user_id: str = Field(default="", index=True)
    from_topic_id: str = Field(sa_column=_fk("topics.id"))
    to_topic_id: str = Field(sa_column=_fk("topics.id"))
    kind: str = Field(default="related", index=True)  # 'part_of' | 'related' | 'prerequisite'
    weight: float = Field(default=0.0, sa_column=Column(REAL, nullable=False, index=True))
    signals: dict = Field(default_factory=dict, sa_column=Column(JSONB, nullable=False))
    created_at: float = Field(default=0.0, index=True)


class Passage(SQLModel, table=True):
    """A meaningful chunk of a topic's text — the unit facts are extracted from."""

    __tablename__ = "passages"

    id: str = Field(primary_key=True)
    user_id: str = Field(default="", index=True)
    topic_id: str = Field(sa_column=_fk("topics.id"))
    position: float = Field(default=0.0, index=True)
    text: str = Field(default="", sa_column=Column(Text, nullable=False))
    source_id: str | None = Field(
        default=None, sa_column=_fk("sources.id", nullable=True, ondelete="SET NULL")
    )
    # Where in the source this came from, e.g. {"start": 1200, "end": 1850}.
    source_span: dict = Field(default_factory=dict, sa_column=Column(JSONB, nullable=False))
    created_at: float = Field(default=0.0, index=True)


class Fact(SQLModel, table=True):
    """One atomic statement — the unit of memory. Cards and points point at facts.

    ``importance`` separates what the owner must know (``core``) from what merely
    fills the topic in (``detail``); topic progress is computed from core facts, so a
    long tail of details cannot drag a topic's score down.
    """

    __tablename__ = "facts"
    __table_args__ = (
        Index(
            "ix_facts_embedding_hnsw",
            "embedding",
            postgresql_using="hnsw",
            postgresql_ops={"embedding": "vector_cosine_ops"},
        ),
    )

    id: str = Field(primary_key=True)
    user_id: str = Field(default="", index=True)
    statement: str = Field(default="", sa_column=Column(Text, nullable=False))
    # Provenance only: re-chunking a topic, or deleting the source, must not delete
    # the fact — it may already be shared with another topic.
    passage_id: str | None = Field(
        default=None, sa_column=_fk("passages.id", nullable=True, ondelete="SET NULL")
    )
    embedding: list[float] | None = Field(
        default=None, sa_column=Column(Vector(EMBEDDING_DIM), nullable=True)
    )
    importance: str = Field(default="core", index=True)  # 'core' | 'detail'
    created_at: float = Field(default=0.0, index=True)


class FactTopic(SQLModel, table=True):
    """A fact's membership in a topic. The same fact in two topics is the overlap."""

    __tablename__ = "fact_topics"

    # ``primary_key`` lives on the Column here: SQLModel refuses it beside sa_column.
    fact_id: str = Field(
        sa_column=Column(
            AutoString,
            ForeignKey("facts.id", ondelete="CASCADE"),
            primary_key=True,
        )
    )
    topic_id: str = Field(
        sa_column=Column(
            AutoString,
            ForeignKey("topics.id", ondelete="CASCADE"),
            primary_key=True,
            index=True,
        )
    )


class CardPoint(SQLModel, table=True):
    """One line of a synthesis card's checklist, bound to the fact it stands for.

    ``miss_streak`` counts consecutive ``no_structure`` outcomes — the point the owner
    keeps forgetting exists at all. ``last_outcome`` is a denormalised copy of the most
    recent ``point_events`` row, so rendering a checklist is one query.
    """

    __tablename__ = "card_points"

    id: str = Field(primary_key=True)
    card_id: str = Field(sa_column=_fk("cards.id"))
    fact_id: str | None = Field(default=None, sa_column=_fk("facts.id", nullable=True))
    label: str = Field(default="", sa_column=Column(Text, nullable=False))
    position: float = Field(default=0.0, index=True)
    miss_streak: int = 0
    last_outcome: str = ""        # 'good' | 'weak' | 'no_answer' | 'no_structure' | ''


class PointEvent(SQLModel, table=True):
    """Append-only log of checklist grades — the evidence behind every derived card.

    ``probe_passed`` records what happened after a ``no_structure`` miss, when the
    atom's own question is shown: did the owner actually know the answer once reminded
    the point exists? That is what separates a structural gap from a knowledge gap.

    Append-only within a card's life, but **not** beyond it (Р30 in ``docs/REWORK.md``):
    both references cascade. What makes an event useful — rendering a checklist, counting
    ``miss_streak``, justifying a ``toc`` card — needs the live card and point; once they
    are gone the row cannot even be displayed. The signal the FSRS optimiser needs is in
    ``reviews``, whose ``source`` column exists precisely so derived grades can be told
    apart there.
    """

    __tablename__ = "point_events"

    id: int | None = Field(default=None, primary_key=True)
    user_id: str = Field(default="", index=True)
    card_id: str = Field(sa_column=_fk("cards.id"))
    # Р23 — the per-topic card-deduplication pass — rewrites checklists on purpose, so
    # it has to decide whether a point that survives rewriting keeps its id. If it does
    # not, its grades go with it.
    point_id: str = Field(sa_column=_fk("card_points.id"))
    outcome: str = ""             # 'good' | 'weak' | 'no_answer' | 'no_structure'
    probe_passed: bool | None = None
    created_at: float = Field(default=0.0, index=True)


class Job(SQLModel, table=True):
    """One step of the AI pipeline, so a run survives a restart and can be costed."""

    __tablename__ = "jobs"

    id: str = Field(primary_key=True)
    user_id: str = Field(default="", index=True)
    kind: str = Field(default="", index=True)
    payload: dict = Field(default_factory=dict, sa_column=Column(JSONB, nullable=False))
    status: str = Field(default="pending", index=True)  # pending|running|done|failed
    attempts: int = 0
    error: str = Field(default="", sa_column=Column(Text, nullable=False))
    created_at: float = Field(default=0.0, index=True)
    started_at: float = 0.0
    finished_at: float = 0.0
