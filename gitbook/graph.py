"""The topic graph at study time: edge weights, bridge cards opening, topic progress.

Stage 5 of ``docs/REWORK.md`` (§ 6.3), documented for people in
``docs/spaced-repetition.md`` ("Bridge cards", "Topic progress") and ``docs/pipeline.md``
(step 9, which *builds* the edges this module reads).

**The weight of a ``related`` edge** is three signals, each kept in ``signals`` so a
surprising weight can be traced rather than re-guessed::

    weight = W_shared · jaccard(facts of A, facts of B)
           + W_embedding · cosine(A, B)
           + W_llm · verdict          (strong 1, weak 0.5, none 0)

The weights are settings (``LINK_WEIGHT_*``). The journal's first draft was
0.4 / 0.3 / 0.3; measured on the owner's material the shared-facts signal is almost
always zero, which made a bridge (``weight ≥ 0.6``) arithmetically impossible, so the
defaults are 0.2 / 0.4 / 0.4 until stage 7 measures them on all of it (Р29, Р42).

**A bridge card opens** once both of its topics have been *started*: at least one
learnable card (atom or list card) of each topic, or of a subtopic, has been graded.
``unlocked_at`` is stamped once and never cleared (Р38) — the same rule as synthesis
cards, so forgetting a topic later does not take a card out of the rotation mid-schedule.

**Topic progress** is the weighted mean current retrievability of the facts of a topic
and of every topic beneath it (``part_of``, cycle-safe), core facts counting twice. A
fact's retrievability is the mean over its live learnable cards, an ungraded card
counting 0, and so does a card still in (re)learning: right after a grade, "Again"
included, FSRS puts its recall at ~100 %, so a card just failed would read as remembered.
A fact is "known" only when every card teaching it is. A fact with no
live learnable card at all is left out (Р41): nothing could ever raise it, and counting
it would cap the topic below 100 % forever. ``started`` counts the facts with at least
one graded card (learnt or being learnt), so ``facts - started`` are the new ones. Computed live, cached for
``PROGRESS_CACHE_SECONDS``; it decays by itself when nothing is reviewed.
"""

from __future__ import annotations

import threading
import time
from datetime import datetime, timezone

from fsrs import State
from sqlmodel import Session, func, select

from .knowledge import CardPoint, Fact, FactTopic, Topic, TopicEdge
from .models import Card, Review

VERDICT_SCORE = {"strong": 1.0, "weak": 0.5, "none": 0.0}

# The ``Settings`` defaults, for callers whose settings object predates stage 5 (tests
# build a bare namespace; the pipeline's context may carry none at all).
DEFAULTS = {
    "link_weight_shared": 0.2, "link_weight_embedding": 0.4, "link_weight_llm": 0.4,
    "link_candidates": 5, "link_min_cosine": 0.45, "bridge_min_weight": 0.6,
    "graph_min_weight": 0.3, "progress_cache_seconds": 60,
}


def setting(settings, name: str):
    return getattr(settings, name, DEFAULTS[name]) if settings is not None \
        else DEFAULTS[name]
LEARNABLE = ("atomic", "list")
LEARNING_STATES = (int(State.Learning), int(State.Relearning))
CORE_WEIGHT = 2.0


def jaccard(a: set, b: set) -> float:
    union = a | b
    return len(a & b) / len(union) if union else 0.0


def link_weight(*, shared: float, cosine: float, verdict: str, settings) -> float:
    """The ``related`` weight from its three signals, rounded for a stable display."""
    cos = min(1.0, max(0.0, cosine))
    value = (setting(settings, "link_weight_shared") * shared
             + setting(settings, "link_weight_embedding") * cos
             + setting(settings, "link_weight_llm") * VERDICT_SCORE.get(verdict, 0.0))
    return round(value, 4)


def ordered(a: str, b: str) -> tuple[str, str]:
    """``related`` is symmetric: store each pair once, in a fixed order."""
    return (a, b) if a < b else (b, a)


def descendants_map(children: dict[str, list[str]], roots, *,
                    max_depth: int = 12) -> dict[str, set[str]]:
    """Every topic beneath each root, in memory, with a visited set against cycles.

    The in-memory twin of ``GraphRepository.descendants``: the progress roll-up needs it
    for every topic at once, and a query per node per topic would be quadratic.
    """
    out: dict[str, set[str]] = {}
    for root in roots:
        seen: set[str] = {root}
        frontier = [root]
        for _ in range(max_depth):
            nxt = []
            for node in frontier:
                for child in children.get(node, ()):
                    if child not in seen:
                        seen.add(child)
                        nxt.append(child)
            if not nxt:
                break
            frontier = nxt
        seen.discard(root)
        out[root] = seen
    return out


class GraphService:
    """Reads over the graph for one owner: progress, bridge unlocks, the map."""

    def __init__(self, engine, store, settings) -> None:
        self.engine = engine
        self.store = store
        self.settings = settings
        self._cache: dict[str, tuple[float, float, dict]] = {}
        self._lock = threading.Lock()

    # ------------------------------------------------------------- structure

    def children(self, user_id: str) -> dict[str, list[str]]:
        with Session(self.engine) as session:
            rows = session.exec(select(TopicEdge.from_topic_id, TopicEdge.to_topic_id).where(
                TopicEdge.user_id == user_id, TopicEdge.kind == "part_of")).all()
        out: dict[str, list[str]] = {}
        for child, parent in rows:
            out.setdefault(parent, []).append(child)
        return out

    # -------------------------------------------------------------- progress

    def progress(self, user_id: str, now: float | None = None) -> dict[str, dict]:
        """``{topic_id: {progress, facts, known, started}}`` for every topic of the owner.

        ``progress`` is 0..1, or ``None`` when neither the topic nor its subtopics have a
        fact with a live card yet. ``facts`` is how many facts were counted, ``known``
        how many of them are at retrievability ≥ 0.9 right now — a number a person can
        read next to the percentage. ``started`` is how many have a graded card.

        The cache also ends with the owner's next grade, so the home screen's counts are
        right as soon as a session ends, not up to a minute later.
        """
        stamp = time.time()
        last = self._last_graded_at(user_id) if now is None else 0.0
        with self._lock:
            hit = self._cache.get(user_id)
        if now is None and hit is not None and hit[1] == last \
                and stamp - hit[0] < setting(self.settings, "progress_cache_seconds"):
            return hit[2]
        value = self._progress(user_id, stamp if now is None else now)
        if now is None:
            with self._lock:
                self._cache[user_id] = (stamp, last, value)
        return value

    def _last_graded_at(self, user_id: str) -> float:
        with Session(self.engine) as session:
            return float(session.exec(
                select(func.max(Review.reviewed_at)).where(Review.user_id == user_id)
            ).one() or 0.0)

    def invalidate(self, user_id: str) -> None:
        with self._lock:
            self._cache.pop(user_id, None)

    def _progress(self, user_id: str, now: float) -> dict[str, dict]:
        with Session(self.engine) as session:
            topic_ids = list(session.exec(
                select(Topic.id).where(Topic.user_id == user_id)).all())
            links = session.exec(
                select(FactTopic.topic_id, FactTopic.fact_id, Fact.importance)
                .join(Fact, Fact.id == FactTopic.fact_id)
                .where(Fact.user_id == user_id)).all()
            cards = session.exec(select(Card.id, Card.kind, Card.fact_id).where(
                Card.user_id == user_id, Card.kind.in_(LEARNABLE),
                Card.archived == False)).all()  # noqa: E712 - SQL, not Python
            list_ids = [c[0] for c in cards if c[1] == "list"]
            items = session.exec(select(CardPoint.card_id, CardPoint.fact_id).where(
                CardPoint.card_id.in_(list_ids))).all() if list_ids else []

        teaching: dict[str, list[str]] = {}
        for card_id, kind, fact_id in cards:
            if kind == "atomic" and fact_id:
                teaching.setdefault(fact_id, []).append(card_id)
        for card_id, fact_id in items:
            teaching.setdefault(fact_id, []).append(card_id)

        recall = self.store.retrievabilities(
            user_id, [c for ids in teaching.values() for c in ids],
            datetime.fromtimestamp(now, tz=timezone.utc))
        schedules = self.store.schedules(user_id)
        # A card still in (re)learning counts 0: FSRS puts R at ~100 % right after any
        # grade, "Again" included, so a card just failed would read as remembered.
        for card_id, row in schedules.items():
            if card_id in recall and row["state"] in LEARNING_STATES:
                recall[card_id] = 0.0
        fact_r = {fid: sum(recall.get(c, 0.0) for c in ids) / len(ids)
                  for fid, ids in teaching.items()}
        graded = set(schedules)
        started = {fid for fid, ids in teaching.items() if any(c in graded for c in ids)}

        own: dict[str, dict[str, str]] = {}
        for topic_id, fact_id, importance in links:
            if fact_id in fact_r:          # Р41: a fact nothing teaches is not counted
                own.setdefault(topic_id, {})[fact_id] = importance
        below = descendants_map(self.children(user_id), topic_ids)

        out: dict[str, dict] = {}
        for topic_id in topic_ids:
            facts: dict[str, str] = dict(own.get(topic_id, {}))
            for sub in below.get(topic_id, ()):
                facts.update(own.get(sub, {}))
            if not facts:
                out[topic_id] = {"progress": None, "facts": 0, "known": 0, "started": 0}
                continue
            weights = {f: CORE_WEIGHT if imp == "core" else 1.0 for f, imp in facts.items()}
            total = sum(weights.values())
            score = sum(weights[f] * fact_r[f] for f in facts) / total
            out[topic_id] = {"progress": round(score, 4), "facts": len(facts),
                             "known": sum(1 for f in facts if fact_r[f] >= 0.9),
                             "started": sum(1 for f in facts if f in started)}
        return out

    # ---------------------------------------------------------------- bridges

    def started_topics(self, user_id: str) -> set[str]:
        """Topics with a graded learnable card of their own or of a subtopic."""
        schedules = self.store.schedules(user_id)
        with Session(self.engine) as session:
            rows = session.exec(select(Card.id, Card.topic_id).where(
                Card.user_id == user_id, Card.kind.in_(LEARNABLE),
                Card.topic_id.isnot(None))).all()
        direct = {topic for card_id, topic in rows if card_id in schedules}
        started = set(direct)
        # A parent counts as started once any topic beneath it is.
        parents: dict[str, list[str]] = {}
        for parent, kids in self.children(user_id).items():
            for kid in kids:
                parents.setdefault(kid, []).append(parent)
        frontier = list(direct)
        while frontier:
            nxt = []
            for node in frontier:
                for parent in parents.get(node, ()):
                    if parent not in started:
                        started.add(parent)
                        nxt.append(parent)
            frontier = nxt
        return started

    def bridges(self, user_id: str) -> list[tuple[Card, TopicEdge]]:
        with Session(self.engine) as session:
            rows = session.exec(
                select(Card, TopicEdge).join(TopicEdge, TopicEdge.id == Card.edge_id)
                .where(Card.user_id == user_id, Card.kind == "bridge",
                       Card.archived == False)).all()  # noqa: E712
        return [(card, edge) for card, edge in rows]

    def refresh_unlocks(self, user_id: str, now: float | None = None) -> list[str]:
        """Stamp ``unlocked_at`` on every bridge card whose two topics are both started."""
        now = time.time() if now is None else now
        locked = [(c, e) for c, e in self.bridges(user_id) if c.unlocked_at is None]
        if not locked:
            return []
        started = self.started_topics(user_id)
        ready = [c.id for c, e in locked
                 if e.from_topic_id in started and e.to_topic_id in started]
        if not ready:
            return []
        with Session(self.engine) as session:
            for card_id in ready:
                card = session.get(Card, card_id)
                if card is not None and card.unlocked_at is None:
                    card.unlocked_at = now
                    session.add(card)
            session.commit()
        return ready
