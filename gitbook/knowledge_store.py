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

from sqlalchemy import func, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import defer
from sqlmodel import Session, select

from .knowledge import (
    Fact,
    FactTopic,
    Job,
    Passage,
    Source,
    Topic,
    TopicEdge,
)

# How close two embeddings must be to merge **without asking anyone**. Effectively
# "the same text": the measurement in docs/REWORK.md § 11b found no lower value that is
# safe. Five facts differing only in the identifier they name — `__name__`, `__module__`,
# `__qualname__` … — score 0.87 to 0.98, because the identifier is the one thing an
# embedding of a sentence does not carry, and it is the whole content of the fact. Any
# threshold low enough to catch real paraphrases also merges those, silently, and a false
# merge loses knowledge with no trace. So the embedder only *finds candidates* now; the
# judge decides, at a tenth of a cent a question.
SIMILARITY_REUSE = 0.999


def _new_id() -> str:
    return uuid.uuid4().hex


class SourceRepository:
    """The raw material the pipeline was given."""

    def __init__(self, engine) -> None:
        self.engine = engine

    def create(self, user_id: str, *, kind: str = "text", title: str = "",
               text: str = "", meta: dict | None = None, id: str | None = None) -> Source:
        row = Source(
            id=id or _new_id(), user_id=user_id, kind=kind, title=title.strip(),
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

    def listing(self, user_id: str) -> list[tuple[Source, int]]:
        """As :meth:`list`, with each text's length instead of the text: the app asks for the
        list after every grade, and a text can be a whole book."""
        with Session(self.engine) as session:
            return [(source, int(chars)) for source, chars in session.exec(
                select(Source, func.length(Source.text)).where(Source.user_id == user_id)
                .options(defer(Source.text)).order_by(Source.created_at.desc())).all()]

    def merge_meta(self, user_id: str, source_id: str, extra: dict) -> Source | None:
        """Merge keys into ``meta``. Used to park a step's answer on its source.

        The topic plan lives here: it is the one pipeline answer with no table of its
        own, and re-asking for it on every resume would be paid for every time.
        """
        with Session(self.engine) as session:
            row = session.get(Source, source_id)
            if row is None or row.user_id != user_id:
                return None
            row.meta = {**(row.meta or {}), **extra}
            session.add(row)
            session.commit()
            session.refresh(row)
            return row


class TopicRepository:
    """Topic nodes: create, reuse, and the plain reads the API needs."""

    def __init__(self, engine) -> None:
        self.engine = engine

    def create(self, user_id: str, *, title: str, scope: str = "",
               description: str = "", language: str = "ru", embedding: list[float] | None = None,
               source_id: str | None = None, depth_status: str = "open",
               position: float | None = None) -> Topic:
        now = time.time()
        row = Topic(
            id=_new_id(), user_id=user_id, title=title.strip(), scope=scope.strip(),
            description=description.strip(),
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
            for field in ("title", "scope", "description", "language",
                          "embedding", "depth_status", "visibility", "position"):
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

    def list_for_source(self, user_id: str, source_id: str) -> list[Passage]:
        with Session(self.engine) as session:
            return list(session.exec(
                select(Passage)
                .where(Passage.user_id == user_id, Passage.source_id == source_id)
                .order_by(Passage.position, Passage.created_at)
            ).all())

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

    def list_for_passage(self, user_id: str, passage_id: str) -> list[Fact]:
        """Facts extracted from one passage — how the pipeline knows a step is done."""
        with Session(self.engine) as session:
            return list(session.exec(
                select(Fact)
                .where(Fact.user_id == user_id, Fact.passage_id == passage_id)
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

    def set_embedding(self, user_id: str, fact_id: str, embedding: list[float]) -> bool:
        """Replace a fact's vector, leaving everything else alone.

        A stored vector is only comparable to vectors from the *same* model, so changing
        the embedder means re-embedding every row (``python -m pipeline reembed``) before
        any similarity answer means anything. Nothing else moves: the statement, its
        topics and its cards' review history stay as they are.
        """
        with Session(self.engine) as session:
            row = session.get(Fact, fact_id)
            if row is None or row.user_id != user_id:
                return False
            row.embedding = embedding
            session.add(row)
            session.commit()
            return True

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

    def path(self, user_id: str, topic_id: str, *, max_depth: int = 12) -> list[str]:
        """The topics this one lies in, root first, without the topic itself.

        A topic with several parents follows one of them, the same on every call: the
        first by id. Cycles and depth are bounded as in :meth:`descendants`.
        """
        seen: set[str] = {topic_id}
        out: list[str] = []
        node = topic_id
        for _ in range(max_depth):
            above = sorted(p for p in self.parents(user_id, node) if p not in seen)
            if not above:
                break
            node = above[0]
            seen.add(node)
            out.append(node)
        return out[::-1]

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


class JobRepository:
    """The pipeline's run log: one row per step attempt.

    The rows are not what makes a run resumable — the data is (a topic that already has
    passages has been split). They are what makes a run *accountable*: which steps ran,
    which are still waiting for an answer, which failed and with what error. Stage 3's
    API reads the same table to show a run's progress.
    """

    # A step that has produced its output; anything else may be retried.
    DONE = "done"
    WAITING = "waiting"   # the handoff provider has written a request; nobody answered yet
    FAILED = "failed"
    RUNNING = "running"

    def __init__(self, engine) -> None:
        self.engine = engine

    def record(self, user_id: str, *, kind: str, status: str,
               payload: dict | None = None, error: str = "",
               attempts: int = 1) -> Job:
        """Append one attempt. Jobs are a log, so nothing is overwritten."""
        now = time.time()
        row = Job(
            id=_new_id(), user_id=user_id, kind=kind, status=status,
            payload=dict(payload or {}), error=error[:4000], attempts=attempts,
            created_at=now, started_at=now,
            finished_at=now if status in (self.DONE, self.FAILED) else 0.0,
        )
        with Session(self.engine) as session:
            session.add(row)
            session.commit()
            session.refresh(row)
            return row

    def list(self, user_id: str, *, kind: str | None = None,
             status: str | None = None, limit: int = 500) -> list[Job]:
        with Session(self.engine) as session:
            statement = select(Job).where(Job.user_id == user_id)
            if kind:
                statement = statement.where(Job.kind == kind)
            if status:
                statement = statement.where(Job.status == status)
            return list(session.exec(
                statement.order_by(Job.created_at).limit(limit)
            ).all())

    def has_done(self, user_id: str, kind: str, key: str, value: str) -> bool:
        """Has this step already finished for this thing?

        Most steps are resumable from their own output: a passage that has facts has
        been read. A step whose output is an *edit* — the critic rewords and archives
        cards, it creates nothing — has no such trace, so for those the log is the
        resume point. Without this a critic that ran once would be re-run on every
        later pass, judging cards it had already corrected.
        """
        with Session(self.engine) as session:
            rows = session.exec(
                select(Job.payload).where(
                    Job.user_id == user_id, Job.kind == kind, Job.status == self.DONE
                )
            ).all()
        return any((payload or {}).get(key) == value for payload in rows)

    # ------------------------------------------------------------ the run queue
    #
    # A *run* is one row of kind ``run``: "process this source until nothing is left".
    # It shares the table with the step log above but never its kind, so the two cannot
    # be confused — ``has_done`` looks up step kinds, the worker claims only ``run``.
    # Its life:
    #
    #   pending ─claim─▶ running ─pass─▶ done | waiting | failed
    #      ▲                                    │
    #      └──────── answers arrived / retry ───┘
    #
    # ``attempts`` counts passes. ``payload`` carries ``source_id`` plus what the last
    # pass reported (``last_pass``) and, while waiting, which handoff requests it waits
    # on (``waiting_on``) — so the worker requeues it the moment one is answered instead
    # of re-running the whole pass on a timer.

    RUN = "run"
    PENDING = "pending"
    ACTIVE = ("pending", "running", "waiting")

    # Runs the learner waits for with the screen open; the worker has a lane for them (Р90).
    QUICK = ("plan", "text")

    def enqueue_run(self, user_id: str, source_id: str, *, stage: str | None = None,
                    item: str | None = None) -> tuple[Job, bool]:
        """Queue a run of the pipeline over a source. Returns ``(run, created)``.

        At most one active run per source: two passes over the same source at once
        would race each other's "does my output exist yet?" guards and write twice. On
        request (Р90: ``stage`` and, past the plan, the plan's ``item``) that is one per
        item, so one topic's cards do not keep another's text waiting. The advisory lock makes the check-then-insert atomic across web workers.
        """
        with Session(self.engine) as session:
            session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"),
                            {"k": f"run:{source_id}"})
            active = session.exec(
                select(Job).where(
                    Job.user_id == user_id, Job.kind == self.RUN,
                    Job.status.in_(self.ACTIVE),
                    Job.payload["source_id"].astext == source_id,
                    Job.payload["item"].astext == item if item is not None
                    else Job.payload["item"].astext.is_(None),
                )
            ).first()
            if active is not None:
                return active, False
            now = time.time()
            payload = {"source_id": source_id}
            if stage:
                payload["stage"] = stage
            if item is not None:
                payload["item"] = item
            row = Job(id=_new_id(), user_id=user_id, kind=self.RUN, status=self.PENDING,
                      payload=payload, attempts=0, created_at=now)
            session.add(row)
            session.commit()
            session.refresh(row)
            return row, True

    def get(self, user_id: str, job_id: str) -> Job | None:
        with Session(self.engine) as session:
            row = session.get(Job, job_id)
        return row if row is not None and row.user_id == user_id else None

    def runs(self, user_id: str, *, source_id: str | None = None,
             limit: int | None = 50, items: bool = True) -> list[Job]:
        """Runs, newest first. ``items=False`` leaves out the runs of single topics."""
        with Session(self.engine) as session:
            statement = select(Job).where(Job.user_id == user_id, Job.kind == self.RUN)
            if source_id:
                statement = statement.where(Job.payload["source_id"].astext == source_id)
            if not items:
                statement = statement.where(Job.payload["item"].astext.is_(None))
            return list(session.exec(
                statement.order_by(Job.created_at.desc()).limit(limit)).all())

    def claim_run(self, *, stale_seconds: float, now: float | None = None,
                  quick: bool = False) -> Job | None:
        """Take the oldest runnable run, or ``None``. Safe with several workers.

        Runnable means ``pending``, or ``running`` for longer than ``stale_seconds`` —
        a process that died mid-pass leaves its row ``running`` forever otherwise, and
        since every step resumes from its own output, picking the run up again is safe.
        ``quick`` takes only the runs of :data:`QUICK`.
        ``FOR UPDATE SKIP LOCKED`` lets two workers poll without taking the same row.
        """
        now = time.time() if now is None else now
        with Session(self.engine) as session:
            claimed = session.execute(text("""
                UPDATE jobs SET status = 'running', started_at = :now,
                                attempts = attempts + 1, error = ''
                WHERE id = (
                    SELECT id FROM jobs
                    WHERE kind = 'run' AND (
                        status = 'pending'
                        OR (status = 'running' AND started_at < :stale))
                      AND (NOT :quick OR payload->>'stage' = ANY(:stages))
                    ORDER BY created_at
                    LIMIT 1
                    FOR UPDATE SKIP LOCKED)
                RETURNING id
            """), {"now": now, "stale": now - stale_seconds, "quick": quick,
                   "stages": list(self.QUICK)}).first()
            session.commit()
            if claimed is None:
                return None
            return session.get(Job, claimed[0])

    def finish_run(self, job_id: str, *, status: str, last_pass: dict | None = None,
                   waiting_on: list[str] | None = None, error: str = "") -> Job | None:
        """Close a pass: its outcome, what it reported, what it waits on."""
        with Session(self.engine) as session:
            row = session.get(Job, job_id)
            if row is None:
                return None
            payload = dict(row.payload or {})
            if last_pass is not None:
                payload["last_pass"] = last_pass
            payload["waiting_on"] = list(waiting_on or [])
            row.payload = payload
            row.status = status
            row.error = error[:4000]
            row.finished_at = time.time()
            session.add(row)
            session.commit()
            session.refresh(row)
            return row

    def waiting_runs(self) -> list[Job]:
        """Every run waiting for an answer, across owners — the worker's to recheck."""
        with Session(self.engine) as session:
            return list(session.exec(
                select(Job).where(Job.kind == self.RUN, Job.status == self.WAITING)
            ).all())

    def requeue(self, job_id: str, *, from_statuses: tuple[str, ...] = ("waiting",),
                user_id: str | None = None) -> Job | None:
        """Put a run back in the queue if it is in one of ``from_statuses``."""
        with Session(self.engine) as session:
            row = session.get(Job, job_id)
            if row is None or row.kind != self.RUN or row.status not in from_statuses:
                return None
            if user_id is not None and row.user_id != user_id:
                return None
            row.status = self.PENDING
            session.add(row)
            session.commit()
            session.refresh(row)
            return row

    def summary(self, user_id: str) -> dict[str, dict[str, int]]:
        """``{kind: {status: count}}`` — the shape a run report prints."""
        with Session(self.engine) as session:
            rows = session.exec(
                select(Job.kind, Job.status, func.count())
                .where(Job.user_id == user_id)
                .group_by(Job.kind, Job.status)
            ).all()
        out: dict[str, dict[str, int]] = {}
        for kind, status, count in rows:
            out.setdefault(kind, {})[status] = int(count)
        return out
