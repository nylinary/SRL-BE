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

from .history import batches, pace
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
        self._cache: dict[str, tuple[float, float, dict, dict]] = {}
        self._history: dict[str, tuple[float, tuple[float, int], dict]] = {}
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
        if now is not None:
            return self._progress(user_id, now)[0]
        return self._current(user_id)[0]

    def _current(self, user_id: str) -> tuple[dict[str, dict], dict]:
        """:meth:`_progress` right now, from the cache while it holds."""
        stamp, last = time.time(), self._last_graded_at(user_id)
        with self._lock:
            hit = self._cache.get(user_id)
        if hit is not None and hit[1] == last \
                and stamp - hit[0] < setting(self.settings, "progress_cache_seconds"):
            return hit[2], hit[3]
        value, parts = self._progress(user_id, stamp)
        with self._lock:
            self._cache[user_id] = (stamp, last, value, parts)
        return value, parts

    def after(self, user_id: str, card_id: str, states: dict[str, int]) -> dict[str, dict]:
        """``{rating: {topic_id: progress as in :meth:`progress`}}`` — what each rating of
        this card would make of the topics it counts in (Р66).

        ``states`` is the FSRS state each rating would leave the card in. The app gets it
        with the card and changes its screens the moment the rating is tapped, by the same
        rules: right after a grade a learnt card is recalled at 100 %, one in (re)learning
        counts 0. Topics the card does not count in are absent.
        """
        value, parts = self._current(user_id)
        rolled, recall = parts["rolled"], parts["recall"]
        mine = {f: ids for f, ids in parts["teaching"].items() if card_id in ids}
        if not mine:
            return {name: {} for name in states}
        touched = {t: [f for f in mine if f in facts] for t, facts in rolled.items()
                   if any(f in facts for f in mine)}
        out: dict[str, dict] = {}
        for name, state in states.items():
            r = 0.0 if state in LEARNING_STATES else 1.0
            fact_r = {f: sum(r if c == card_id else recall.get(c, 0.0) for c in ids)
                      / len(ids) for f, ids in mine.items()}
            out[name] = {}
            for topic_id, facts in touched.items():
                score, total = parts["scores"][topic_id]
                was, known, started = value[topic_id], 0, 0
                for f in facts:
                    weight = CORE_WEIGHT if rolled[topic_id][f] == "core" else 1.0
                    before = parts["fact_r"][f]
                    score += weight * (fact_r[f] - before)
                    known += (fact_r[f] >= 0.9) - (before >= 0.9)
                    started += f not in parts["started"]
                out[name][topic_id] = {
                    "progress": round(score / total, 4), "facts": was["facts"],
                    "known": was["known"] + known, "started": was["started"] + started}
        return out

    def _last_graded_at(self, user_id: str) -> float:
        with Session(self.engine) as session:
            return float(session.exec(
                select(func.max(Review.reviewed_at)).where(Review.user_id == user_id)
            ).one() or 0.0)

    def invalidate(self, user_id: str) -> None:
        with self._lock:
            self._cache.pop(user_id, None)
            self._history.pop(user_id, None)

    def _taught(self, user_id: str) -> tuple[list[str], dict[str, list[str]],
                                             dict[str, dict[str, str]]]:
        """What progress is made of: the topics' ids, ``{fact: [cards teaching it]}`` and
        ``{topic: {fact: importance}}`` with the facts of the topics beneath it (Р41: a
        fact nothing teaches is in neither)."""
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

        own: dict[str, dict[str, str]] = {}
        for topic_id, fact_id, importance in links:
            if fact_id in teaching:
                own.setdefault(topic_id, {})[fact_id] = importance
        below = descendants_map(self.children(user_id), topic_ids)
        rolled: dict[str, dict[str, str]] = {}
        for topic_id in topic_ids:
            facts = dict(own.get(topic_id, {}))
            for sub in below.get(topic_id, ()):
                facts.update(own.get(sub, {}))
            rolled[topic_id] = facts
        return topic_ids, teaching, rolled

    def _progress(self, user_id: str, now: float) -> tuple[dict[str, dict], dict]:
        """Every topic's progress, and what it was made of (for :meth:`after`)."""
        topic_ids, teaching, rolled = self._taught(user_id)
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

        out: dict[str, dict] = {}
        scores: dict[str, tuple[float, float]] = {}
        for topic_id in topic_ids:
            facts = rolled[topic_id]
            if not facts:
                out[topic_id] = {"progress": None, "facts": 0, "known": 0, "started": 0}
                continue
            weights = {f: CORE_WEIGHT if imp == "core" else 1.0 for f, imp in facts.items()}
            total = sum(weights.values())
            score = sum(weights[f] * fact_r[f] for f in facts)
            scores[topic_id] = (score, total)
            out[topic_id] = {"progress": round(score / total, 4), "facts": len(facts),
                             "known": sum(1 for f in facts if fact_r[f] >= 0.9),
                             "started": sum(1 for f in facts if f in started)}
        return out, {"teaching": teaching, "rolled": rolled, "recall": recall,
                     "fact_r": fact_r, "started": started, "scores": scores}

    # --------------------------------------------------------------- history

    def history(self, user_id: str) -> dict:
        """The map's timeline: ``{times, topics, added, seconds}`` (``gitbook/history.py``).

        ``times`` are the moments of the frames, from the first topic added to now;
        ``topics`` is ``{topic_id: [progress in % at each of them]}`` for the topics that
        were lit at any. ``added`` = ``[{from, to, topics}]``: the topics that came together
        and the stretch of the track, 0 to 1, on which they appear; every topic is in one.
        ``seconds`` is how long the replay runs. Frame 0 is the empty sky. All are empty while
        nothing has been learnt. Cached like ``progress``, and until a topic is added or removed.

        It follows the cards as they are today: answers to cards since deleted or archived
        are not in it, so the last frame is the map as it is now.
        """
        with Session(self.engine) as session:
            topics = session.exec(select(func.count()).select_from(Topic).where(
                Topic.user_id == user_id)).one()
        stamp, last = time.time(), (self._last_graded_at(user_id), topics)
        with self._lock:
            hit = self._history.get(user_id)
        if hit is not None and hit[1] == last \
                and stamp - hit[0] < setting(self.settings, "progress_cache_seconds"):
            return hit[2]
        value = self._replay(user_id, stamp)
        with self._lock:
            self._history[user_id] = (stamp, last, value)
        return value

    def _replay(self, user_id: str, now: float) -> dict:
        topic_ids, teaching, rolled = self._taught(user_id)
        facts_of: dict[str, list[str]] = {}
        for fact_id, ids in teaching.items():
            for card_id in ids:
                facts_of.setdefault(card_id, []).append(fact_id)
        topics_of: dict[str, list[str]] = {}
        for topic_id, facts in rolled.items():
            for fact_id in facts:
                topics_of.setdefault(fact_id, []).append(topic_id)

        # Every answer in order, each with the state it left its card in and the topics it
        # lit for the first time. The track begins with the first answer that lit one.
        steps = [s for s in self.store.replay(user_id, set(facts_of)) if s[0] <= now]
        seen: set[str] = set()
        events: list[tuple[float, int]] = []
        lit_at: dict[str, float] = {}
        first = 0
        for i, (ts, card_id, state) in enumerate(steps):
            lit = set() if state.state in LEARNING_STATES else {
                t for f in facts_of[card_id] for t in topics_of.get(f, ())} - seen
            seen |= lit
            lit_at.update(dict.fromkeys(lit, ts))
            if not seen:
                first = i + 1
            else:
                events.append((ts, len(lit)))

        # What each card adds to each topic at full recall, in percent.
        total = {t: sum(CORE_WEIGHT if imp == "core" else 1.0 for imp in rolled[t].values())
                 for t in seen}
        shares: dict[str, list[tuple[str, float]]] = {}
        for card_id in {s[1] for s in steps}:
            mine: dict[str, float] = {}
            for fact_id in facts_of[card_id]:
                for topic_id in topics_of.get(fact_id, ()):
                    if topic_id in seen:
                        weight = CORE_WEIGHT if rolled[topic_id][fact_id] == "core" else 1.0
                        mine[topic_id] = mine.get(topic_id, 0.0) \
                            + 100 * weight / len(teaching[fact_id]) / total[topic_id]
            shares[card_id] = list(mine.items())

        factor, decay = self.store.forgetting_curve(user_id)
        known: dict[str, tuple[float, float]] = {}     # card → last review, factor / S
        applied = 0
        times: list[float] = []
        lines: dict[str, list[int]] = {t: [] for t in topic_ids if t in seen}
        came = batches(self._born(user_id, topic_ids, lit_at, now)) if events else []
        track = pace(events, now, [(at, len(ids)) for at, ids in came])
        for at, count in track.moments:
            upto = first + count if count else 0
            for _, card_id, state in steps[applied:upto]:
                if state.state in LEARNING_STATES or not state.stability:
                    known.pop(card_id, None)
                else:
                    known[card_id] = (state.last_review.timestamp(), factor / state.stability)
            applied = max(applied, upto)
            score = dict.fromkeys(lines, 0.0)
            for card_id, (last, slope) in known.items():
                days = (at - last) // 86400
                r = (1 + slope * days) ** decay if days > 0 else 1.0
                for topic_id, share in shares[card_id]:
                    score[topic_id] += r * share
            times.append(round(at, 3))
            for topic_id, line in lines.items():
                line.append(round(score[topic_id]))
        return {"times": times, "topics": {t: v for t, v in lines.items() if any(v)},
                "added": [{"from": round(a, 5), "to": round(b, 5), "topics": ids}
                          for (a, b), (_, ids) in zip(track.spans, came)],
                "seconds": round(track.seconds, 2)}

    def _born(self, user_id: str, topic_ids: list[str], lit_at: dict[str, float],
              now: float) -> dict[str, float]:
        """When each topic came to the map: when it was made, or the first of its subtopics
        was (a section is sometimes made after what is in it), or it first lit up (cards can
        be moved to a new topic with their answers), whichever is earlier."""
        with Session(self.engine) as session:
            made = dict(session.exec(
                select(Topic.id, Topic.created_at).where(Topic.user_id == user_id)).all())
        own = {t: min((x for x in (made.get(t), lit_at.get(t)) if x), default=None)
               for t in topic_ids}
        earliest = min((x for x in own.values() if x), default=now)
        below = descendants_map(self.children(user_id), topic_ids)
        return {t: min(now, min((own[x] for x in (t, *below.get(t, ())) if own.get(x)),
                                default=earliest)) for t in topic_ids}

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
