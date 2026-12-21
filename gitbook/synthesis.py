"""Synthesis cards: when they open, how a checklist is graded, when a toc card appears.

Stage 4 of ``docs/REWORK.md`` — the mechanics of § 6.2, which are the core of the rework.
A synthesis card asks "tell me about topic X as a whole". It cannot be graded on a gut
feeling, so the owner grades each **point** of its checklist with one of four outcomes,
and each outcome does something precise:

=============  ======================================  ===================================
outcome        what happens to the point's atoms       what it adds to the synthesis
=============  ======================================  ===================================
good           nothing                                 1
weak           ``Hard``, ``source=from_synthesis``     0.5
no_answer      not now: the atom's own question is     0
               shown as a probe. Answered → nothing;
               not answered → ``Again``,
               ``source=from_probe`` (Р50)
no_structure   the same probe as ``no_answer``         0, and the point's ``miss_streak``
                                                       grows by one
=============  ======================================  ===================================

The synthesis itself: ``score = (good + 0.5·weak) / points``. A full score is ``Good``
(``Easy`` if the owner says so); misses (``no_answer`` + ``no_structure``) above
``SYNTHESIS_AGAIN_SHARE`` of the points are ``Again``; anything else is ``Hard``.

Recalled points are deliberately **not** written to their atoms as ``Good``: one big card
would then pump the intervals of a dozen atoms and teach the optimiser a process that did
not happen.

Decisions taken here, each argued in the journal (§ 11f):

- **Р36** — a point's "atoms" are *every* live atomic card of its fact; a derived grade
  goes to all of them, and a point counts as learnt only when all of them are.
- **Р37** — a point whose fact has no live atom (Р24) still counts toward the
  synthesis score, but its outcome reaches no atom and no probe is shown; it is left out
  of the unlock share, and a synthesis none of whose points has an atom opens at once —
  it is then the only card that teaches those facts.
- **Р38** — ``unlocked_at`` on a synthesis or toc card is ``NULL`` while locked and is
  stamped at the moment it opens, never cleared: a synthesis does not lock again when
  its atoms lapse, it simply gets graded worse.
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone

from sqlmodel import Session, select

from content import markdown_to_doc

from .knowledge import CardPoint, PointEvent, Topic, TopicEdge
from .models import Card

OUTCOMES = ("good", "weak", "no_answer", "no_structure")
# What a checklist outcome does to the point's atoms, at once. ``no_answer`` and
# ``no_structure`` are absent on purpose: they wait for the probe.
ATOM_RATING = {"weak": 2}
# Outcomes that probe the point's atom instead of grading it at once. ``no_answer`` was
# a straight ``Again`` until Р50: a point not put into words inside a big answer is not
# proof the small card is forgotten, and the instant reset sent well-known atoms back
# every day (the owner's ``__wrapped__`` card, 2026-12-21).
PROBED = ("no_answer", "no_structure")
AGAIN, HARD, GOOD, EASY = 1, 2, 3, 4
REVIEW_STATE = 2   # fsrs.State.Review


class SynthesisError(ValueError):
    """A request the mechanics refuse — the API turns it into 4xx."""

    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


@dataclass
class UnlockState:
    card_id: str
    topic_id: str | None
    unlocked: bool
    points: int = 0
    points_with_atom: int = 0
    points_learnt: int = 0
    children_pending: list[str] = field(default_factory=list)

    @property
    def share(self) -> float:
        return self.points_learnt / self.points_with_atom if self.points_with_atom else 1.0

    def as_dict(self, needed_share: float) -> dict:
        return {"unlocked": self.unlocked, "points": self.points,
                "points_with_atom": self.points_with_atom,
                "points_learnt": self.points_learnt, "share": round(self.share, 4),
                "needed_share": needed_share, "children_pending": self.children_pending}


def _now() -> float:
    return time.time()


def score_of(outcomes: list[str]) -> float:
    if not outcomes:
        return 0.0
    good = sum(1 for o in outcomes if o == "good")
    weak = sum(1 for o in outcomes if o == "weak")
    return (good + 0.5 * weak) / len(outcomes)


def synthesis_rating(outcomes: list[str], *, easy: bool, again_share: float) -> int:
    """The synthesis card's own FSRS grade from its checklist (§ 6.2)."""
    if not outcomes:
        raise SynthesisError("a checklist without points cannot be graded")
    if score_of(outcomes) == 1.0:
        return EASY if easy else GOOD
    misses = sum(1 for o in outcomes if o in ("no_answer", "no_structure"))
    return AGAIN if misses / len(outcomes) > again_share else HARD


def plural_ru(n: int, one: str, few: str, many: str) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return one
    if n % 10 in (2, 3, 4) and n % 100 not in (12, 13, 14):
        return few
    return many


def toc_text(title: str, labels: list[str], language: str) -> tuple[str, str]:
    """Question and answer (Markdown) of a table-of-contents card. No LLM: the points
    already are the table of contents, the card only asks for them back."""
    n = len(labels)
    answer = "\n".join(f"{i}. {label}" for i, label in enumerate(labels, 1))
    if language == "ru":
        word = plural_ru(n, "аспект", "аспекта", "аспектов")
        return f"Назови {n} {word} темы «{title}»", answer
    return f"Name the {n} aspects of “{title}”", answer


class SynthesisService:
    """Unlocking, checklist grading, probes and toc cards for one database."""

    def __init__(self, engine, store, settings) -> None:
        self.engine = engine
        self.store = store
        self.settings = settings

    # ------------------------------------------------------------------ reads

    def live_atoms(self, user_id: str, fact_ids: list[str]) -> dict[str, list[Card]]:
        """``{fact_id: [live atomic cards]}``, each list in card order."""
        ids = [f for f in dict.fromkeys(fact_ids) if f]
        if not ids:
            return {}
        with Session(self.engine) as session:
            rows = session.exec(
                select(Card).where(
                    Card.user_id == user_id, Card.kind == "atomic",
                    Card.archived == False,  # noqa: E712 - SQL
                    Card.fact_id.in_(ids))
                .order_by(Card.position, Card.created_at)
            ).all()
        out: dict[str, list[Card]] = {}
        for card in rows:
            out.setdefault(card.fact_id, []).append(card)
        return out

    def points(self, card_id: str) -> list[CardPoint]:
        with Session(self.engine) as session:
            return list(session.exec(
                select(CardPoint).where(CardPoint.card_id == card_id)
                .order_by(CardPoint.position)).all())

    def synthesis_card(self, user_id: str, card_id: str) -> Card | None:
        with Session(self.engine) as session:
            card = session.get(Card, card_id)
        if card is None or card.user_id != user_id or card.kind != "synthesis":
            return None
        return card

    def unlock_states(self, user_id: str) -> dict[str, UnlockState]:
        """Where every live synthesis card of this owner stands against its unlock rule.

        Open when it was stamped open before (Р38), or when both hold:

        - at least ``SYNTHESIS_UNLOCK_SHARE`` of the points that have atoms are learnt —
          every live atom of the point's fact in FSRS ``Review`` with stability of at
          least ``SYNTHESIS_UNLOCK_STABILITY`` days (Р36, Р37);
        - every subtopic's synthesis card is passed (in ``Review``): a parent topic's
          synthesis opens after its subtopics' (§ 6.2).
        """
        with Session(self.engine) as session:
            cards = list(session.exec(select(Card).where(
                Card.user_id == user_id, Card.kind == "synthesis",
                Card.archived == False)).all())  # noqa: E712
            if not cards:
                return {}
            points = list(session.exec(select(CardPoint).where(
                CardPoint.card_id.in_([c.id for c in cards]))).all())
            children = session.exec(select(TopicEdge.to_topic_id, TopicEdge.from_topic_id)
                                    .where(TopicEdge.user_id == user_id,
                                           TopicEdge.kind == "part_of")).all()

        atoms = self.live_atoms(user_id, [p.fact_id for p in points])
        state = self.store.stabilities(
            user_id, [c.id for rows in atoms.values() for c in rows] + [c.id for c in cards])
        synthesis_of = {c.topic_id: c.id for c in cards}
        kids: dict[str, list[str]] = {}
        for parent, child in children:
            kids.setdefault(parent, []).append(child)

        def learnt(card_id: str) -> bool:
            s = state.get(card_id)
            return s is not None and s[0] == REVIEW_STATE \
                and s[1] >= self.settings.synthesis_unlock_stability

        out: dict[str, UnlockState] = {}
        for card in cards:
            mine = [p for p in points if p.card_id == card.id]
            with_atom = [p for p in mine if atoms.get(p.fact_id)]
            done = [p for p in with_atom if all(learnt(a.id) for a in atoms[p.fact_id])]
            pending = []
            for child in kids.get(card.topic_id, []):
                child_card = synthesis_of.get(child)
                if child_card is None or child == card.topic_id:
                    continue
                s = state.get(child_card)
                if s is None or s[0] != REVIEW_STATE:
                    pending.append(child)
            row = UnlockState(card_id=card.id, topic_id=card.topic_id, unlocked=False,
                              points=len(mine), points_with_atom=len(with_atom),
                              points_learnt=len(done), children_pending=pending)
            row.unlocked = card.unlocked_at is not None or (
                row.share >= self.settings.synthesis_unlock_share and not pending)
            out[card.id] = row
        return out

    def refresh_unlocks(self, user_id: str, now: float | None = None) -> list[str]:
        """Stamp ``unlocked_at`` on every synthesis card that has just become open."""
        now = _now() if now is None else now
        ready = [cid for cid, s in self.unlock_states(user_id).items() if s.unlocked]
        opened: list[str] = []
        with Session(self.engine) as session:
            for card_id in ready:
                card = session.get(Card, card_id)
                if card is not None and card.unlocked_at is None:
                    card.unlocked_at = now
                    session.add(card)
                    opened.append(card_id)
            session.commit()
        return opened

    # ----------------------------------------------------------------- grading

    def grade(self, user_id: str, card_id: str, outcomes: dict[str, str], *,
              easy: bool = False, now: float | None = None) -> dict:
        """Grade a synthesis card by its checklist. See the module docstring's table.

        ``outcomes`` must name every point of the card exactly once. Returns what was
        done, including the probes to show for ``no_structure`` points.
        """
        now = _now() if now is None else now
        card = self.synthesis_card(user_id, card_id)
        if card is None:
            raise SynthesisError("synthesis card not found", 404)
        if card.unlocked_at is None and card_id not in self.refresh_unlocks(user_id, now):
            raise SynthesisError("this synthesis card is still locked", 409)

        points = self.points(card.id)
        if not points:
            raise SynthesisError("this synthesis card has no checklist", 409)
        wanted = {p.id for p in points}
        if set(outcomes) != wanted:
            raise SynthesisError("grade every point of the checklist exactly once")
        bad = {o for o in outcomes.values() if o not in OUTCOMES}
        if bad:
            raise SynthesisError(f"unknown outcome(s): {', '.join(sorted(bad))}")

        atoms = self.live_atoms(user_id, [p.fact_id for p in points])
        when = datetime.fromtimestamp(now, tz=timezone.utc)
        results: list[dict] = []
        reached_streak: list[str] = []

        with Session(self.engine) as session:
            events: dict[str, PointEvent] = {}
            for point in points:
                outcome = outcomes[point.id]
                row = session.get(CardPoint, point.id)
                row.last_outcome = outcome
                row.miss_streak = row.miss_streak + 1 if outcome == "no_structure" else 0
                if row.miss_streak >= self.settings.toc_miss_streak:
                    reached_streak.append(row.id)
                session.add(row)
                event = PointEvent(user_id=user_id, card_id=card.id, point_id=point.id,
                                   outcome=outcome, created_at=now)
                session.add(event)
                events[point.id] = event
            session.commit()
            event_ids = {pid: e.id for pid, e in events.items()}

        for point in points:
            outcome = outcomes[point.id]
            fact_atoms = atoms.get(point.fact_id, [])
            graded = []
            if outcome in ATOM_RATING:
                for atom in fact_atoms:
                    self.store.record(user_id, atom.id, ATOM_RATING[outcome], now=when,
                                      source="from_synthesis")
                    graded.append({"card_id": atom.id, "rating": ATOM_RATING[outcome]})
            probe = None
            if outcome in PROBED and fact_atoms:
                probe = {"event_id": event_ids[point.id], "card_id": fact_atoms[0].id,
                         "outcome": outcome}
            results.append({"point_id": point.id, "label": point.label,
                            "outcome": outcome, "atoms_graded": graded, "probe": probe,
                            "has_live_atom": bool(fact_atoms)})

        ordered = [outcomes[p.id] for p in points]
        rating = synthesis_rating(ordered, easy=easy,
                                  again_share=self.settings.synthesis_again_share)
        progress = self.store.record(user_id, card.id, rating, now=when, source="direct")

        toc = self.ensure_toc(user_id, card, now=now) if reached_streak else None
        return {"card_id": card.id, "rating": rating, "score": round(score_of(ordered), 4),
                "progress": progress, "points": results, "toc": toc}

    def probe(self, user_id: str, event_id: int, passed: bool, *,
              now: float | None = None) -> dict:
        """The answer to "and this one, do you remember it?" after a probed miss."""
        now = _now() if now is None else now
        with Session(self.engine) as session:
            event = session.get(PointEvent, event_id)
            if event is None or event.user_id != user_id:
                raise SynthesisError("checklist event not found", 404)
            if event.outcome not in PROBED:
                raise SynthesisError("only a missed point is probed", 409)
            if event.probe_passed is not None:
                raise SynthesisError("this probe is already answered", 409)
            point = session.get(CardPoint, event.point_id)
            fact_id = point.fact_id if point is not None else None
            event.probe_passed = bool(passed)
            session.add(event)
            session.commit()
        graded = []
        if not passed and fact_id:
            when = datetime.fromtimestamp(now, tz=timezone.utc)
            for atom in self.live_atoms(user_id, [fact_id]).get(fact_id, []):
                self.store.record(user_id, atom.id, AGAIN, now=when, source="from_probe")
                graded.append({"card_id": atom.id, "rating": AGAIN})
        return {"event_id": event_id, "passed": bool(passed), "atoms_graded": graded}

    # ---------------------------------------------------------------- toc card

    def ensure_toc(self, user_id: str, synthesis: Card, *, now: float | None = None) -> dict:
        """Create the topic's table-of-contents card, or bring it up to date.

        Reached when a point's ``miss_streak`` hits ``TOC_MISS_STREAK``: the owner knows
        the facts but keeps forgetting the topic *has* them, which is a structural gap a
        card about one fact cannot fix. The toc card lives under FSRS on its own; the
        streaks of the topic's points start over. One toc card per topic — a second
        streak updates its list (the points may have changed) and keeps its history.
        """
        now = _now() if now is None else now
        points = self.points(synthesis.id)
        with Session(self.engine) as session:
            topic = session.get(Topic, synthesis.topic_id) if synthesis.topic_id else None
            title = topic.title if topic is not None else (synthesis.theme or "")
            language = topic.language if topic is not None else "ru"
            question, answer = toc_text(title, [p.label for p in points], language)

            existing = session.exec(select(Card).where(
                Card.user_id == user_id, Card.kind == "toc",
                Card.topic_id == synthesis.topic_id,
                Card.archived == False)).first()  # noqa: E712
            created = existing is None
            if created:
                existing = Card(
                    id=uuid.uuid4().hex, user_id=user_id, kind="toc",
                    topic_id=synthesis.topic_id, theme=title, tags=[],
                    question=markdown_to_doc(question), answer=markdown_to_doc(answer),
                    position=now, created_at=now, updated_at=now, unlocked_at=now)
            else:
                existing.question = markdown_to_doc(question)
                existing.answer = markdown_to_doc(answer)
                existing.updated_at = now
            session.add(existing)
            for point in points:
                row = session.get(CardPoint, point.id)
                row.miss_streak = 0
                session.add(row)
            session.commit()
            return {"card_id": existing.id, "created": created}
