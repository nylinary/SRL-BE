"""Picking the next card: FSRS decides *when*, session discipline decides *which*.

Stage 3 of ``docs/REWORK.md`` (§ 6.4), documented for people in
``docs/spaced-repetition.md``. The old picker (``POST /api/questions/random``) takes a
flat pool of big cards in due order; atoms need more than that, because a topic is now
dozens of small cards that only make sense learnt in order:

1. **Due first.** Every atom whose FSRS due time has passed, oldest due first. Reviews
   are never held back by the daily limit — skipping a due card is what breaks FSRS.
2. **Then new atoms, towards a daily goal.** The goal is the owner's own
   (``users.daily_new_goal``, else ``DAILY_NEW_ATOMS``, 10) and is a *goal*, not a cap
   (Р48): past it new atoms keep coming, and the client shows "12 of 10". The day is the
   owner's calendar day: the client sends its UTC offset, because "10 a day" counted
   over a rolling 24 hours drifts with the time of day one studies.
3. **Which new atom.** In a session over everything (home's "Start") one draw from a
   common pool (Р49): every topic not started yet counts **1** (drawing it means reading
   its text and its first atom), every new atom of a started topic counts **1** too.
   So with 7 new atoms in the one open topic and 29 unopened topics, a new topic comes
   29 times in 36; each topic opened adds its atoms to the pool and practice grows. A
   drawn started topic gives its next atom in teaching order. In a session scoped to one
   topic: teaching order only — a topic already started before a fresh one; then topic
   position; inside a topic, passage order, then card order. A topic whose
   ``prerequisite`` still has new atoms waits (Р32: an edge ``from → to`` of kind
   ``prerequisite`` reads "*from* needs *to*", the same direction as ``part_of``).
4. **No two cards of one passage in a row** — Anki's "bury siblings", for the same
   reason: the second card is answered from the first one's afterglow, not from memory.
5. **Learn ahead.** With nothing due and no new atom left at all, a card due within
   ``LEARN_AHEAD_MINUTES`` is shown now instead of making the owner wait out a
   ten-minute learning step.

A session can also be only one half of that (Р52, the catalog's two buttons): ``mode``
``"review"`` takes just the scheduled cards, ``"learn"`` just the new ones plus those still
in their first learning steps (:func:`in_mode`).

And one thing the response *adds*: before the first atom of a topic nobody has started,
the topic's own text comes with the card (``intro``) — "read this in two minutes" — so
the atoms land on an explanation rather than out of nowhere.

The pool is atoms plus every **open** synthesis and table-of-contents card (stage 4,
``gitbook/synthesis.py``). Those are never "new": a synthesis card is due from the moment
it opens (``unlocked_at``), a toc card from the moment it is made, and from their first
grade on FSRS schedules them like any card — so they come through the due queue and the
daily new-atom limit does not apply to them. **Bridge** cards (stage 5,
``gitbook/graph.py``) join the same way once both of their topics are started; a
topic-scoped session includes a bridge when either of its topics is in scope.
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, or_
from sqlmodel import Session, select

from .knowledge import Fact, Passage, Topic, TopicEdge
from .models import Card, Review


# Cards that start "new" and are introduced under the daily limit: atoms, and the list
# cards of step 7b (Р27), which are learnt the same way — one question, graded 1–4.
LEARNABLE = ("atomic", "list")
LAST = 1e9
# How far ahead ``StudyPlanner.upcoming`` looks: a day covers a phone left overnight.
UPCOMING_SECONDS = 86400


@dataclass(frozen=True)
class Atom:
    """What the picker needs to know about one card of the pool.

    Named for what most of the pool is; ``kind`` says otherwise for a synthesis or toc
    card, which has no passage and is never new (see the module docstring).
    """

    id: str
    topic_id: str | None
    passage_id: str | None
    passage_position: float = 0.0
    position: float = 0.0
    created_at: float = 0.0
    kind: str = "atomic"
    other_topic_id: str | None = None   # a bridge card's second topic


@dataclass
class Choice:
    atom: Atom | None
    reason: str                  # 'due' | 'new' | 'ahead' | 'none'
    counts: dict = field(default_factory=dict)


def day_start(now: float, tz_offset_minutes: int = 0) -> float:
    """Epoch of the owner's local midnight for ``now``.

    ``tz_offset_minutes`` is minutes *east* of UTC (Moscow is +180). The browser's
    ``Date.getTimezoneOffset()`` has the opposite sign; the client negates it.
    """
    shift = timedelta(minutes=tz_offset_minutes)
    local = datetime.fromtimestamp(now, tz=timezone.utc) + shift
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
    return (midnight - shift).timestamp()


def choose(
    atoms: list[Atom],
    schedules: dict[str, dict],
    *,
    now: float,
    new_today: int,
    new_limit: int,
    reviewed_today: int = 0,
    last_passage: str | None = None,
    exclude: set[str] | frozenset[str] = frozenset(),
    topic_position: dict[str, float] | None = None,
    started_topics: set[str] | None = None,
    blocked_topics: set[str] | None = None,
    learn_ahead_seconds: float = 0.0,
    rng: random.Random | None = None,
) -> Choice:
    """The pure decision. Everything it needs is passed in, so it is tested directly.

    ``schedules`` is ``{card_id: {"due": epoch, ...}}`` for cards with FSRS state; an
    atom missing from it has never been graded, i.e. is new.

    ``rng`` turns on interleaving: the new atom's topic is drawn with it from the common
    pool (Р49, :func:`_draw_topic`). Without it new atoms come in teaching order.
    ``new_limit`` is the daily goal: it is reported, never enforced.
    """
    topic_position = topic_position or {}
    started_topics = started_topics or set()
    blocked_topics = blocked_topics or set()

    due, new, upcoming = [], [], []
    for atom in atoms:
        schedule = schedules.get(atom.id)
        if schedule is None:
            new.append(atom)
        elif schedule["due"] <= now:
            due.append(atom)
        else:
            upcoming.append(atom)
    due.sort(key=lambda a: schedules[a.id]["due"])
    upcoming.sort(key=lambda a: schedules[a.id]["due"])

    new_left = max(0, new_limit - new_today)
    counts = {
        "due": len(due),
        "new_available": len(new),
        "new_today": new_today,
        "reviewed_today": reviewed_today,
        "new_limit": new_limit,
        "new_left": new_left,
        "next_due_at": schedules[upcoming[0].id]["due"] if upcoming else None,
    }

    if due:
        return Choice(_spread(due, last_passage, exclude), "due", counts)

    if new:
        # A prerequisite blocks only while something else is available: a cycle of
        # prerequisites, or a scope that cut the prerequisite away, must not stall study.
        open_new = [a for a in new if a.topic_id not in blocked_topics] or new
        if rng is not None:
            open_new = _draw_topic(open_new, started_topics, rng, exclude)
        open_new.sort(key=lambda a: (
            0 if a.topic_id in started_topics else 1,
            topic_position.get(a.topic_id or "", 0.0),
            a.topic_id or "",
            a.passage_position,
            a.position,
            a.created_at,
        ))
        return Choice(_spread(open_new, last_passage, exclude), "new", counts)

    if upcoming and learn_ahead_seconds > 0:
        soon = [a for a in upcoming if schedules[a.id]["due"] <= now + learn_ahead_seconds]
        if soon:
            return Choice(_spread(soon, last_passage, exclude), "ahead", counts)

    return Choice(None, "none", counts)


def _draw_topic(new: list[Atom], started: set[str], rng: random.Random,
                exclude) -> list[Atom]:
    """The new atoms of one topic, drawn from the common pool (Р49).

    Weights: a topic not started yet — 1, whatever its size (it stands for reading its
    text); a started topic — one per new atom. Weighting fresh topics by size would make
    a session of many unread topics almost all reading and no practice; one ticket per
    topic lets practice take over as topics open. A topic whose only atom is the one on
    screen sits out.
    """
    by_topic: dict[str, list[Atom]] = {}
    for atom in new:
        by_topic.setdefault(atom.topic_id or "", []).append(atom)
    names = sorted(t for t, atoms in by_topic.items()
                   if any(a.id not in exclude for a in atoms)) or sorted(by_topic)
    weights = [len(by_topic[t]) if t in started else 1 for t in names]
    return by_topic[rng.choices(names, weights=weights)[0]]


def _spread(queue: list[Atom], last_passage: str | None, exclude) -> Atom:
    """The first card that is neither on screen nor a sibling of the one just graded.

    Falls back rather than refusing: when every candidate is a sibling, a sibling in a
    row is better than an empty session.
    """
    for atom in queue:
        if atom.id in exclude:
            continue
        if last_passage is not None and atom.passage_id == last_passage:
            continue
        return atom
    for atom in queue:
        if atom.id not in exclude:
            return atom
    return queue[0]


def in_mode(card: Atom, schedule: dict | None, mode: str | None) -> bool:
    """Whether a session of this ``mode`` may show the card (Р52).

    ``"review"`` — every card with a schedule. ``"learn"`` — new cards, and new cards that
    have not left the first learning steps yet (state ``Learning``): a card answered "Good"
    once comes back in ten minutes, and learning it is not finished before that. A forgotten
    card (``Relearning``) and an open synthesis, toc or bridge card are reviews only.
    ``None`` — everything.
    """
    if mode == "review":
        return schedule is not None
    if mode == "learn":
        return schedule is None or (schedule["state"] == 1 and card.kind in LEARNABLE)
    return True


def forecast(due: list[float], *, now: float, tz_offset_minutes: int = 0,
             days: int = 30) -> dict:
    """Cards to repeat on each of the next ``days`` local days, today first.

    ``due`` holds one due time per card, so every card is counted once, on the day its
    next review falls. Whatever is overdue lands on today: that is when it will be asked.
    """
    shift = timedelta(minutes=tz_offset_minutes)
    today = (datetime.fromtimestamp(now, tz=timezone.utc) + shift).date()
    counts = [0] * days
    for ts in due:
        day = (datetime.fromtimestamp(max(ts, now), tz=timezone.utc) + shift).date()
        index = (day - today).days
        if index < days:
            counts[index] += 1
    return {
        "days": [{"date": (today + timedelta(days=i)).isoformat(), "cards": n}
                 for i, n in enumerate(counts)],
        "total": sum(counts),
    }


class StudyPlanner:
    """Loads what :func:`choose` needs from the database, for one owner."""

    def __init__(self, engine, store, settings, synthesis=None, graph=None) -> None:
        self.engine = engine
        self.store = store
        self.settings = settings
        if synthesis is None:
            from .synthesis import SynthesisService

            synthesis = SynthesisService(engine, store, settings)
        if graph is None:
            from .graph import GraphService

            graph = GraphService(engine, store, settings)
        self.synthesis = synthesis
        self.graph = graph

    def atoms(self, user_id: str, *, now: float) -> list[Atom]:
        """Live, unlocked atomic cards with their passage — the whole pool."""
        with Session(self.engine) as session:
            rows = session.exec(
                select(Card.id, Card.topic_id, Fact.passage_id, Passage.position,
                       Card.position, Card.created_at, Card.kind)
                .select_from(Card)
                .outerjoin(Fact, Fact.id == Card.fact_id)
                .outerjoin(Passage, Passage.id == Fact.passage_id)
                .where(
                    Card.user_id == user_id,
                    Card.kind.in_(LEARNABLE),
                    Card.archived == False,  # noqa: E712 - SQL, not Python
                    or_(Card.unlocked_at.is_(None), Card.unlocked_at <= now),
                )
            ).all()
        # A list card has no passage of its own: it gathers details from the whole
        # topic, so it is taught after the topic's atoms.
        return [Atom(id=r[0], topic_id=r[1], passage_id=r[2],
                     passage_position=LAST if r[6] == "list" else float(r[3] or 0.0),
                     position=float(r[4] or 0.0), created_at=float(r[5] or 0.0),
                     kind=r[6]) for r in rows]

    def opened(self, user_id: str, *, now: float) -> list[tuple[Atom, float]]:
        """Open synthesis, toc and bridge cards, each with the moment it opened."""
        with Session(self.engine) as session:
            rows = session.exec(
                select(Card.id, Card.topic_id, Card.kind, Card.position,
                       Card.created_at, Card.unlocked_at, TopicEdge.from_topic_id,
                       TopicEdge.to_topic_id)
                .select_from(Card)
                .outerjoin(TopicEdge, TopicEdge.id == Card.edge_id)
                .where(
                    Card.user_id == user_id,
                    Card.kind.in_(("synthesis", "toc", "bridge")),
                    Card.archived == False,  # noqa: E712 - SQL, not Python
                    Card.unlocked_at.isnot(None), Card.unlocked_at <= now,
                )
            ).all()
        out = []
        for r in rows:
            other = None
            if r[2] == "bridge":
                other = r[7] if r[6] == r[1] else r[6]
            out.append((Atom(id=r[0], topic_id=r[1], passage_id=None, kind=r[2],
                             position=float(r[3] or 0.0), created_at=float(r[4] or 0.0),
                             other_topic_id=other), float(r[5])))
        return out

    def introduced_since(self, user_id: str, since: float, atom_ids: set[str]) -> int:
        """Atoms whose very first grade is after ``since`` — today's new atoms."""
        if not atom_ids:
            return 0
        with Session(self.engine) as session:
            rows = session.exec(
                select(Review.question_id)
                .where(Review.user_id == user_id)
                .group_by(Review.question_id)
                .having(func.min(Review.reviewed_at) >= since)
            ).all()
        return sum(1 for card_id in rows if card_id in atom_ids)

    def reviewed_since(self, user_id: str, since: float,
                       card_ids: set[str] | None = None) -> int:
        """Cards learnt before ``since`` and graded again after it — today's reviews.

        The home ring fills with it while reviews are left (``due`` counts down).
        ``card_ids`` limits it to those cards (a topic-scoped session, home's topic picker).
        """
        with Session(self.engine) as session:
            rows = session.exec(
                select(Review.question_id)
                .where(Review.user_id == user_id)
                .group_by(Review.question_id)
                .having(func.min(Review.reviewed_at) < since)
                .having(func.max(Review.reviewed_at) >= since)
            ).all()
        if card_ids is not None:
            return sum(1 for card_id in rows if card_id in card_ids)
        return len(rows)

    def last_graded(self, user_id: str) -> str | None:
        with Session(self.engine) as session:
            return session.exec(
                select(Review.question_id).where(Review.user_id == user_id)
                .order_by(Review.reviewed_at.desc(), Review.id.desc()).limit(1)
            ).first()

    def topic_positions(self, user_id: str) -> dict[str, float]:
        with Session(self.engine) as session:
            rows = session.exec(
                select(Topic.id, Topic.position).where(Topic.user_id == user_id)
            ).all()
        return {topic_id: float(position or 0.0) for topic_id, position in rows}

    def daily_goal(self, user_id: str) -> int:
        """The owner's daily goal of new atoms; ``DAILY_NEW_ATOMS`` when unset."""
        from .models import User

        with Session(self.engine) as session:
            goal = session.exec(select(User.daily_new_goal).where(User.id == user_id)).first()
        return int(goal) if goal is not None else self.settings.daily_new_atoms

    def prerequisites(self, user_id: str) -> list[tuple[str, str]]:
        """``(needs, needed)`` pairs — see Р32 for the direction."""
        with Session(self.engine) as session:
            rows = session.exec(
                select(TopicEdge.from_topic_id, TopicEdge.to_topic_id).where(
                    TopicEdge.user_id == user_id, TopicEdge.kind == "prerequisite")
            ).all()
        return [(a, b) for a, b in rows]

    def pool(self, user_id: str, *, now: float) -> tuple[list[Atom], dict, dict]:
        """Every card study can show now, the stored schedules, and the same schedules
        with the open synthesis/toc/bridge cards added: those are due from the moment they
        opened until FSRS has a schedule of its own for them."""
        self.synthesis.refresh_unlocks(user_id, now)
        self.graph.refresh_unlocks(user_id, now)
        cards = self.atoms(user_id, now=now)
        schedules = self.store.schedules(user_id)
        pool_schedules = dict(schedules)
        for card, opened_at in self.opened(user_id, now=now):
            cards.append(card)
            pool_schedules.setdefault(card.id, {"due": opened_at, "state": 0, "reps": 0})
        return cards, schedules, pool_schedules

    def available(self, user_id: str, *, now: float,
                  pool: tuple | None = None) -> dict[str, dict[str, set[str]]]:
        """``{topic_id: {"review": card ids, "learn": card ids}}`` — what a session of each
        mode would show right now, by the card's own topic (a bridge under both of its).

        Read from the same pool as :meth:`next`, so a button lit by these numbers never
        opens an empty session, and they add up to home's "to review". ``learn`` includes
        the learning-step cards that learn-ahead would show. ``pool`` is :meth:`pool`'s
        answer, when the caller has it already.
        """
        cards, _, schedules = pool or self.pool(user_id, now=now)
        soon = now + self.settings.learn_ahead_minutes * 60
        out: dict[str, dict[str, set[str]]] = {}
        for card in cards:
            schedule = schedules.get(card.id)
            for topic_id in {card.topic_id, card.other_topic_id} - {None}:
                sets = out.setdefault(topic_id, {"review": set(), "learn": set()})
                if schedule is not None and schedule["due"] <= now:
                    sets["review"].add(card.id)
                if in_mode(card, schedule, "learn") and (
                        schedule is None or schedule["due"] <= soon):
                    sets["learn"].add(card.id)
        return out

    def upcoming(self, pool: tuple, *, now: float) -> list[dict]:
        """The cards that come due within ``UPCOMING_SECONDS``, soonest first, each with the
        moment and its topics (Р66). The app counts them in at that very moment by itself,
        so a screen does not wait for the server to say that reviews are ready."""
        cards, _, schedules = pool
        out = [{"id": c.id, "due": schedules[c.id]["due"],
                "topics": [t for t in (c.topic_id, c.other_topic_id) if t]}
               for c in cards if c.id in schedules
               and now < schedules[c.id]["due"] <= now + UPCOMING_SECONDS]
        return sorted(out, key=lambda row: row["due"])

    def forecast(self, user_id: str, *, days: int = 30, tz_offset_minutes: int = 0,
                 now: float | None = None) -> dict:
        """The profile's review calendar: :func:`forecast` over the cards study would show.
        New cards have no due time and are not in it."""
        import time

        now = time.time() if now is None else now
        cards, _, schedules = self.pool(user_id, now=now)
        return forecast([schedules[c.id]["due"] for c in cards if c.id in schedules],
                        now=now, tz_offset_minutes=tz_offset_minutes, days=days)

    def next(self, user_id: str, *, scope: set[str] | None = None,
             mode: str | None = None,
             exclude: set[str] | frozenset[str] = frozenset(),
             tz_offset_minutes: int = 0, now: float | None = None) -> Choice:
        """The next atom for this owner, optionally only from the topics in ``scope``
        and only to review or only to learn (``mode``, see :func:`in_mode`)."""
        import time

        now = time.time() if now is None else now
        everything, schedules, pool_schedules = self.pool(user_id, now=now)

        started = {a.topic_id for a in everything if a.id in schedules and a.topic_id}
        has_new = {a.topic_id for a in everything if a.id not in schedules and a.topic_id}
        # Over the whole pool, not the scope: a prerequisite outside the scope still
        # has to be learnt first. ``choose`` lifts the block if nothing else is left.
        blocked = {needs for needs, needed in self.prerequisites(user_id)
                   if needed in has_new and needs != needed}

        pool = everything if scope is None else [
            a for a in everything
            if a.topic_id in scope or (a.other_topic_id and a.other_topic_id in scope)]
        pool = [a for a in pool if in_mode(a, pool_schedules.get(a.id), mode)]
        last = self.last_graded(user_id)
        last_passage = next((a.passage_id for a in everything if a.id == last), None)
        since = day_start(now, tz_offset_minutes)
        new_today = self.introduced_since(
            user_id, since, {a.id for a in everything if a.kind in LEARNABLE})
        # Reviews done today in the scope, so a topic's ring and "due" row add up; the daily
        # goal of new atoms stays one for the whole day (``new_today`` is not scoped).
        reviewed_today = self.reviewed_since(
            user_id, since,
            None if scope is None and mode is None else {a.id for a in pool})
        # Interleaving only over everything; a topic's own session keeps teaching order.
        # Seeded by the day's progress, not the clock, so the same state draws the same
        # card: home's "next topic" is the card "Start" opens, and it moves on with a grade.
        rng = None if scope is not None else random.Random(
            f"{user_id}:{int(since)}:{new_today}:{reviewed_today}")

        return choose(
            pool, pool_schedules, now=now, new_today=new_today,
            new_limit=self.daily_goal(user_id),
            reviewed_today=reviewed_today, last_passage=last_passage,
            exclude=exclude, topic_position=self.topic_positions(user_id),
            started_topics=started, blocked_topics=blocked,
            learn_ahead_seconds=self.settings.learn_ahead_minutes * 60,
            rng=rng,
        )
