"""Repositories over the knowledge layer — the only code that queries those tables.

Same shape as :class:`content.CardRepository`: each repository holds the engine, opens
a short-lived ``Session`` per call, and takes ``user_id`` first so a query cannot
accidentally reach across owners.

Two things here are not plain CRUD and are the reason this module exists:

- **Reuse by similarity.** Before the pipeline creates a topic or a fact it asks
  whether a near-identical one already exists (``find_similar``), which is a cosine
  nearest-neighbour search over the ``vector`` column. Without it every run would
  duplicate the owner's knowledge instead of adding to it.
- **Graph walks.** ``part_of`` edges form a directed graph the owner (and the AI) may
  make cyclic, so every walk carries a visited set. A missing guard here would be an
  infinite loop in the progress roll-up, not a wrong number.
"""

from __future__ import annotations

import time
import uuid

from sqlalchemy import func
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlmodel import Session, select

from .knowledge import (
    Fact,
    FactTopic,
    Passage,
    Source,
    Topic,
    TopicEdge,
)

# How close two embeddings must be to count as the same thing. Deliberately high: a
# false merge silently loses knowledge, a false split only costs a duplicate card the
# owner can merge later. Tuned by measurement in stage 2 — see docs/REWORK.md.
SIMILARITY_REUSE = 0.92


def _new_id() -> str:
    return uuid.uuid4().hex


class SourceRepository:
    """The raw material the pipeline was given."""

    def __init__(self, engine) -> None:
        self.engine = engine

    def create(self, user_id: str, *, kind: str = "text", title: str = "",
               text: str = "", meta: dict | None = None) -> Source:
        row = Source(
            id=_new_id(), user_id=user_id, kind=kind, title=title.strip(),
            text=text, meta=dict(meta or {}), created_at=time.time(),
        )
        with Session(self.engine) as session:
            session.add(row)
            session.commit()
            session.refresh(row)
            return row

    def get(self, user_id: str, source_id: str) -> Source | None:
        with Session(self.engine) as session:
            row = session.get(Source, source_id)
        return row if row is not None and row.user_id == user_id else None

    def list(self, user_id: str) -> list[Source]:
        with Session(self.engine) as session:
            return list(session.exec(
                select(Source).where(Source.user_id == user_id)
                .order_by(Source.created_at.desc())
            ).all())


class TopicRepository:
    """Topic nodes: create, reuse, and the plain reads the API needs."""

    def __init__(self, engine) -> None:
        self.engine = engine

    def create(self, user_id: str, *, title: str, scope: str = "",
               language: str = "ru", embedding: list[float] | None = None,
               source_id: str | None = None, depth_status: str = "open",
               position: float | None = None) -> Topic:
        now = time.time()
        row = Topic(
            id=_new_id(), user_id=user_id, title=title.strip(), scope=scope.strip(),
            language=language, embedding=embedding, source_id=source_id,
            depth_status=depth_status,
            position=now if position is None else float(position),
            created_at=now, updated_at=now,
        )
        with Session(self.engine) as session:
            session.add(row)
            session.commit()
            session.refresh(row)
            return row

    def get(self, user_id: str, topic_id: str) -> Topic | None:
        with Session(self.engine) as session:
            row = session.get(Topic, topic_id)
        return row if row is not None and row.user_id == user_id else None

    def list(self, user_id: str) -> list[Topic]:
        with Session(self.engine) as session:
            return list(session.exec(
                select(Topic).where(Topic.user_id == user_id)
                .order_by(Topic.position, Topic.created_at)
            ).all())

    def by_title(self, user_id: str, title: str) -> Topic | None:
        """Exact (case-insensitive) title match — the cheap half of reuse."""
        with Session(self.engine) as session:
            return session.exec(
                select(Topic).where(
                    Topic.user_id == user_id,
                    func.lower(Topic.title) == title.strip().lower(),
                )
            ).first()

    def find_similar(self, user_id: str, embedding: list[float], *,
                     limit: int = 5, min_similarity: float = 0.0,
                     ) -> list[tuple[Topic, float]]:
        """Nearest topics by cosine similarity, closest first.

        Returns ``(topic, similarity)`` where similarity is ``1 - cosine_distance``,
        so 1.0 is identical. Topics without an embedding are skipped.
        """
        distance = Topic.embedding.cosine_distance(embedding)
        with Session(self.engine) as session:
            rows = session.exec(
                select(Topic, distance.label("distance"))
                .where(Topic.user_id == user_id, Topic.embedding.isnot(None))
                .order_by(distance)
                .limit(limit)
            ).all()
        out = [(topic, 1.0 - float(dist)) for topic, dist in rows]
        return [pair for pair in out if pair[1] >= min_similarity]

    def reuse_or_create(self, user_id: str, *, title: str, scope: str = "",
                        embedding: list[float] | None = None,
                        **kwargs) -> tuple[Topic, bool]:
        """Find the topic this already is, or make it. Returns ``(topic, created)``.

        Title first (exact, cheap, and what the owner sees), then embedding distance
        above :data:`SIMILARITY_REUSE`. Keeps one topic per idea across pipeline runs.
        """
        existing = self.by_title(user_id, title)
        if existing is not None:
            return existing, False
        if embedding is not None:
            near = self.find_similar(user_id, embedding, limit=1,
                                     min_similarity=SIMILARITY_REUSE)
            if near:
                return near[0][0], False
        return self.create(user_id, title=title, scope=scope,
                           embedding=embedding, **kwargs), True

    def update(self, user_id: str, topic_id: str, data: dict) -> Topic | None:
        with Session(self.engine) as session:
            row = session.get(Topic, topic_id)
            if row is None or row.user_id != user_id:
                return None
            for field in ("title", "scope", "language", "embedding",
                          "depth_status", "visibility", "position"):
                if field in data and data[field] is not None:
                    setattr(row, field, data[field])
            row.updated_at = time.time()
            session.add(row)
            session.commit()
            session.refresh(row)
            return row

    def delete(self, user_id: str, topic_id: str) -> bool:
        """Delete the topic; its passages, facts, memberships and edges cascade."""
        with Session(self.engine) as session:
            row = session.get(Topic, topic_id)
            if row is None or row.user_id != user_id:
                return False
            session.delete(row)
            session.commit()
            return True


class PassageRepository:
    """Chunks of a topic's text — what facts are extracted from."""

    def __init__(self, engine) -> None:
        self.engine = engine

    def create(self, user_id: str, *, topic_id: str, text: str,
               source_id: str | None = None, source_span: dict | None = None,
               position: float | None = None) -> Passage:
        now = time.time()
        row = Passage(
            id=_new_id(), user_id=user_id, topic_id=topic_id, text=text,
            source_id=source_id, source_span=dict(source_span or {}),
            position=now if position is None else float(position),
            created_at=now,
        )
        with Session(self.engine) as session:
            session.add(row)
            session.commit()
            session.refresh(row)
            return row

    def bulk_create(self, user_id: str, topic_id: str, texts: list[str], *,
                    source_id: str | None = None) -> list[Passage]:
        """Create passages in the given order, one commit for the whole batch."""
        now = time.time()
        rows = [
            Passage(id=_new_id(), user_id=user_id, topic_id=topic_id, text=text,
                    source_id=source_id, source_span={}, position=float(i),
                    created_at=now)
            for i, text in enumerate(texts)
        ]
        with Session(self.engine) as session:
            session.add_all(rows)
            session.commit()
            for row in rows:
                session.refresh(row)
            return rows

    def list_for_topic(self, user_id: str, topic_id: str) -> list[Passage]:
        with Session(self.engine) as session:
            return list(session.exec(
                select(Passage)
                .where(Passage.user_id == user_id, Passage.topic_id == topic_id)
                .order_by(Passage.position)
            ).all())


class FactRepository:
    """Facts and their topic memberships — the unit FSRS ultimately schedules."""

    def __init__(self, engine) -> None:
        self.engine = engine

    def create(self, user_id: str, *, statement: str, topic_ids: list[str],
               passage_id: str | None = None, embedding: list[float] | None = None,
               importance: str = "core") -> Fact:
        row = Fact(
            id=_new_id(), user_id=user_id, statement=statement.strip(),
            passage_id=passage_id, embedding=embedding, importance=importance,
            created_at=time.time(),
        )
        with Session(self.engine) as session:
            session.add(row)
            session.flush()
            for topic_id in dict.fromkeys(topic_ids):
                session.add(FactTopic(fact_id=row.id, topic_id=topic_id))
            session.commit()
            session.refresh(row)
            return row

    def get(self, user_id: str, fact_id: str) -> Fact | None:
        with Session(self.engine) as session:
            row = session.get(Fact, fact_id)
        return row if row is not None and row.user_id == user_id else None

    def list_for_topic(self, user_id: str, topic_id: str) -> list[Fact]:
        with Session(self.engine) as session:
            return list(session.exec(
                select(Fact)
                .join(FactTopic, FactTopic.fact_id == Fact.id)
                .where(Fact.user_id == user_id, FactTopic.topic_id == topic_id)
                .order_by(Fact.created_at)
            ).all())

    def find_similar(self, user_id: str, embedding: list[float], *,
                     limit: int = 5, min_similarity: float = 0.0,
                     ) -> list[tuple[Fact, float]]:
        """Nearest facts by cosine similarity — how duplicate statements are caught."""
        distance = Fact.embedding.cosine_distance(embedding)
        with Session(self.engine) as session:
            rows = session.exec(
                select(Fact, distance.label("distance"))
                .where(Fact.user_id == user_id, Fact.embedding.isnot(None))
                .order_by(distance)
                .limit(limit)
            ).all()
        out = [(fact, 1.0 - float(dist)) for fact, dist in rows]
        return [pair for pair in out if pair[1] >= min_similarity]

    def reuse_or_create(self, user_id: str, *, statement: str, topic_ids: list[str],
                        embedding: list[float] | None = None,
                        **kwargs) -> tuple[Fact, bool]:
        """The same statement said twice is one fact in two topics, not two facts.

        On reuse the existing fact gains the new topics, which is exactly how the
        overlap between topics comes to be recorded.
        """
        if embedding is not None:
            near = self.find_similar(user_id, embedding, limit=1,
                                     min_similarity=SIMILARITY_REUSE)
            if near:
                fact = near[0][0]
                self.attach_topics(fact.id, topic_ids)
                return fact, False
        return self.create(user_id, statement=statement, topic_ids=topic_ids,
                           embedding=embedding, **kwargs), True

    def attach_topics(self, fact_id: str, topic_ids: list[str]) -> int:
        """Add memberships, ignoring the ones already there. Returns rows added.

        The count comes from ``RETURNING`` rather than ``rowcount``, which the session
        reports as ``-1`` for an insert and would make "nothing to add" look like a
        write.
        """
        wanted = [t for t in dict.fromkeys(topic_ids) if t]
        if not wanted:
            return 0
        statement = (
            pg_insert(FactTopic.__table__)
            .values([{"fact_id": fact_id, "topic_id": t} for t in wanted])
            .on_conflict_do_nothing(index_elements=["fact_id", "topic_id"])
            .returning(FactTopic.__table__.c.topic_id)
        )
        with Session(self.engine) as session:
            added = session.exec(statement).all()
            session.commit()
            return len(added)

    def topic_ids_of(self, fact_id: str) -> list[str]:
        with Session(self.engine) as session:
            return list(session.exec(
                select(FactTopic.topic_id).where(FactTopic.fact_id == fact_id)
            ).all())

    def count_for_topic(self, user_id: str, topic_id: str, *,
                        importance: str | None = None) -> int:
        with Session(self.engine) as session:
            statement = (
                select(func.count())
                .select_from(Fact)
                .join(FactTopic, FactTopic.fact_id == Fact.id)
                .where(Fact.user_id == user_id, FactTopic.topic_id == topic_id)
            )
            if importance:
                statement = statement.where(Fact.importance == importance)
            return int(session.exec(statement).one())

    def delete(self, user_id: str, fact_id: str) -> bool:
        with Session(self.engine) as session:
            row = session.get(Fact, fact_id)
            if row is None or row.user_id != user_id:
                return False
            session.delete(row)
            session.commit()
            return True


class GraphRepository:
    """The topic graph: weighted edges, neighbours, and cycle-safe walks."""

    def __init__(self, engine) -> None:
        self.engine = engine

    def upsert_edge(self, user_id: str, *, from_topic_id: str, to_topic_id: str,
                    kind: str = "related", weight: float = 0.0,
                    signals: dict | None = None) -> TopicEdge:
        """Create the edge or refresh its weight and signals.

        Recomputing the graph must be idempotent: a second run of the same analysis
        updates the weight in place instead of piling up duplicate edges, which is
        what the ``uq_topic_edges_pair`` constraint guarantees.
        """
        if from_topic_id == to_topic_id:
            raise ValueError("an edge from a topic to itself is meaningless")
        values = {
            "id": _new_id(), "user_id": user_id, "from_topic_id": from_topic_id,
            "to_topic_id": to_topic_id, "kind": kind, "weight": float(weight),
            "signals": dict(signals or {}), "created_at": time.time(),
        }
        statement = (
            pg_insert(TopicEdge.__table__)
            .values(**values)
            .on_conflict_do_update(
                constraint="uq_topic_edges_pair",
                set_={"weight": float(weight), "signals": dict(signals or {})},
            )
            .returning(TopicEdge.__table__)
        )
        with Session(self.engine) as session:
            row = session.exec(statement).one()
            session.commit()
            return TopicEdge(**row._mapping)

    def edges_of(self, user_id: str, topic_id: str, *, kind: str | None = None,
                 min_weight: float = 0.0, incoming: bool = True) -> list[TopicEdge]:
        """Every edge touching the topic (both directions unless ``incoming`` is off)."""
        with Session(self.engine) as session:
            statement = select(TopicEdge).where(
                TopicEdge.user_id == user_id, TopicEdge.weight >= min_weight
            )
            if incoming:
                statement = statement.where(
                    (TopicEdge.from_topic_id == topic_id)
                    | (TopicEdge.to_topic_id == topic_id)
                )
            else:
                statement = statement.where(TopicEdge.from_topic_id == topic_id)
            if kind:
                statement = statement.where(TopicEdge.kind == kind)
            return list(session.exec(statement.order_by(TopicEdge.weight.desc())).all())

    def all_edges(self, user_id: str, *, kind: str | None = None,
                  min_weight: float = 0.0) -> list[TopicEdge]:
        with Session(self.engine) as session:
            statement = select(TopicEdge).where(
                TopicEdge.user_id == user_id, TopicEdge.weight >= min_weight
            )
            if kind:
                statement = statement.where(TopicEdge.kind == kind)
            return list(session.exec(statement.order_by(TopicEdge.weight.desc())).all())

    def parents(self, user_id: str, topic_id: str) -> list[str]:
        """Topics this one is ``part_of``. A topic may legitimately have several."""
        return [e.to_topic_id for e in
                self.edges_of(user_id, topic_id, kind="part_of", incoming=False)]

    def children(self, user_id: str, topic_id: str) -> list[str]:
        with Session(self.engine) as session:
            return list(session.exec(
                select(TopicEdge.from_topic_id).where(
                    TopicEdge.user_id == user_id,
                    TopicEdge.to_topic_id == topic_id,
                    TopicEdge.kind == "part_of",
                )
            ).all())

    def descendants(self, user_id: str, topic_id: str, *, max_depth: int = 12,
                    ) -> list[str]:
        """Every subtopic beneath this one, nearest first, each listed once.

        Breadth-first with a visited set: ``part_of`` is author-supplied, so a cycle
        (A part of B part of A) is possible and must not hang the roll-up. ``max_depth``
        is a second belt — a pathological tree costs a bounded number of queries.
        """
        seen: set[str] = {topic_id}
        out: list[str] = []
        frontier = [topic_id]
        for _ in range(max_depth):
            if not frontier:
                break
            nxt: list[str] = []
            for node in frontier:
                for child in self.children(user_id, node):
                    if child in seen:
                        continue
                    seen.add(child)
                    out.append(child)
                    nxt.append(child)
            frontier = nxt
        return out

    def shared_fact_counts(self, user_id: str, topic_id: str) -> dict[str, int]:
        """How many facts this topic shares with each other topic.

        The raw signal behind the ``related`` weight: topics that keep explaining the
        same facts are linked whether or not anyone said so.
        """
        mine = FactTopic.__table__.alias("mine")
        theirs = FactTopic.__table__.alias("theirs")
        with Session(self.engine) as session:
            rows = session.exec(
                select(theirs.c.topic_id, func.count())
                .select_from(
                    mine.join(theirs, mine.c.fact_id == theirs.c.fact_id)
                    .join(Fact.__table__, Fact.__table__.c.id == mine.c.fact_id)
                )
                .where(
                    mine.c.topic_id == topic_id,
                    theirs.c.topic_id != topic_id,
                    Fact.__table__.c.user_id == user_id,
                )
                .group_by(theirs.c.topic_id)
            ).all()
        return {topic: int(count) for topic, count in rows}

    def delete_edge(self, user_id: str, edge_id: str) -> bool:
        with Session(self.engine) as session:
            row = session.get(TopicEdge, edge_id)
            if row is None or row.user_id != user_id:
                return False
            session.delete(row)
            session.commit()
            return True
