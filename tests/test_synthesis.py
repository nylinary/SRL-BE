"""Stage 4 checks — synthesis cards, every branch of § 6.2: `python tests/test_synthesis.py`.

This is the core of the rework, so each row of the journal's table has its own check:

- the four outcomes and what each does to the point's atoms (nothing / ``Hard`` /
  ``Again`` / a probe), with the ``reviews.source`` each grade must carry;
- the probe: answered → nothing, not answered → ``Again`` from the probe, answered once;
- the synthesis card's own grade from its score, including ``Easy`` and the ``Again``
  share;
- a point whose fact has no live atom (Р24): it counts for the score, reaches no atom,
  shows no probe, and is left out of the unlock share (Р37);
- unlocking: the share, "learnt" meaning every atom of the fact (Р36), a parent waiting
  for its subtopics' synthesis cards, and an open card staying open (Р38);
- the toc card on the third consecutive ``no_structure``, made once and kept up to date;
- the picker serving open synthesis and toc cards as due, outside the new-atom limit;
- the HTTP layer of grading and probing.

The first block needs nothing; the rest needs Postgres (a *_test database, else SKIPs).
"""

from __future__ import annotations

import getpass
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from gitbook.synthesis import (  # noqa: E402
    plural_ru,
    score_of,
    synthesis_rating,
    toc_text,
)

failures: list[str] = []


def check(label: str, condition: bool, detail: str = "") -> None:
    if condition:
        print(f"  ok   {label}")
    else:
        failures.append(f"{label} {detail}".strip())
        print(f"  FAIL {label} {detail}")


# ======================================================================== pure rules

print("the synthesis grade from its checklist")
G, W, N, S = "good", "weak", "no_answer", "no_structure"
check("all recalled → Good", synthesis_rating([G, G, G], easy=False, again_share=0.3) == 3)
check("all recalled and easy → Easy", synthesis_rating([G, G], easy=True, again_share=0.3) == 4)
check("'easy' does not lift an imperfect checklist",
      synthesis_rating([G, W], easy=True, again_share=0.3) == 2)
check("score counts weak as half", score_of([G, W, N, S]) == 0.375)
check("misses at the share → Hard", synthesis_rating([G, G, G, G, G, G, G, N, S, W],
                                                     easy=False, again_share=0.3) == 2)
check("misses above the share → Again", synthesis_rating([G, N, S], easy=False,
                                                         again_share=0.3) == 1)
check("weak is not a miss", synthesis_rating([W, W, W], easy=False, again_share=0.3) == 2)

print("the toc card's wording")
check("plural: 1 аспект", plural_ru(1, "аспект", "аспекта", "аспектов") == "аспект")
check("plural: 4 аспекта", plural_ru(4, "аспект", "аспекта", "аспектов") == "аспекта")
check("plural: 11 аспектов", plural_ru(11, "аспект", "аспекта", "аспектов") == "аспектов")
check("plural: 22 аспекта", plural_ru(22, "аспект", "аспекта", "аспектов") == "аспекта")
q, a = toc_text("Декораторы", ["раз", "два"], "ru")
check("ru question", q == "Назови 2 аспекта темы «Декораторы»")
check("answer is the numbered points", a == "1. раз\n2. два")
check("en question", toc_text("Decorators", ["x"], "en")[0] == "Name the 1 aspects of “Decorators”")

# ======================================================================== the database

import psycopg  # noqa: E402

URL = os.environ.get(
    "TEST_DATABASE_URL", f"postgresql://{getpass.getuser()}@127.0.0.1:5432/qt_test"
)
DBNAME = URL.rsplit("/", 1)[-1].split("?")[0]
skip = None
if "test" not in DBNAME.lower():
    skip = f"database '{DBNAME}' is not a test database"
else:
    try:
        psycopg.connect(URL).close()
    except Exception as error:
        skip = f"PostgreSQL unavailable ({type(error).__name__})"
if skip:
    print(f"SKIP the database part: {skip}.")
    sys.exit(1 if failures else 0)

with psycopg.connect(URL, autocommit=True) as conn:
    conn.execute("DROP SCHEMA public CASCADE")
    conn.execute("CREATE SCHEMA public")

from fsrs import Card as FsrsCard  # noqa: E402
from fsrs import State  # noqa: E402
from sqlmodel import Session, select  # noqa: E402

from content import CardRepository, markdown_to_doc  # noqa: E402
from gitbook.knowledge import CardPoint, PointEvent  # noqa: E402
from gitbook.knowledge_store import (  # noqa: E402
    FactRepository,
    GraphRepository,
    TopicRepository,
)
from gitbook.migrate import upgrade_to_head  # noqa: E402
from gitbook.models import Card, Progress, Review, make_engine  # noqa: E402
from gitbook.store import ReviewStore  # noqa: E402
from gitbook.study import StudyPlanner  # noqa: E402
from gitbook.synthesis import SynthesisError, SynthesisService  # noqa: E402

upgrade_to_head(URL)
engine = make_engine(URL)
USER, OTHER = "user-test", "user-other"
SETTINGS = SimpleNamespace(
    fsrs_retention=0.9, fsrs_max_interval=36500, fsrs_enable_fuzz=False,
    fsrs_parameters=None, daily_new_atoms=20, learn_ahead_minutes=0,
    synthesis_unlock_share=0.8, synthesis_unlock_stability=3.0,
    synthesis_again_share=0.3, toc_miss_streak=3,
)
store = ReviewStore(engine, SETTINGS)
cards = CardRepository(engine)
topics = TopicRepository(engine)
facts = FactRepository(engine)
graph = GraphRepository(engine)
service = SynthesisService(engine, store, SETTINGS)
NOW = time.time()


def atom(topic, fact, n: int) -> Card:
    return cards.create(USER, {"question": markdown_to_doc(f"Вопрос {fact.statement} {n}?"),
                               "answer": markdown_to_doc("Ответ"), "kind": "atomic",
                               "topic_id": topic.id, "fact_id": fact.id,
                               "position": float(n)})


def set_state(card_id: str, state: State, stability: float) -> None:
    """Put a card straight into an FSRS state — what months of reviews would produce."""
    when = datetime.fromtimestamp(NOW, tz=timezone.utc)
    fsrs_card = FsrsCard(state=state, stability=stability, difficulty=5.0, step=None
                         if state == State.Review else 0,
                         due=when + timedelta(days=stability), last_review=when)
    with Session(engine) as session:
        row = session.get(Progress, card_id) or Progress(
            question_id=card_id, user_id=USER, card_json={}, due=0, state=0)
        row.card_json = fsrs_card.to_dict()
        row.state = int(state)
        row.due = fsrs_card.due.timestamp()
        session.add(row)
        session.commit()


def reviews_of(card_id: str) -> list[tuple[int, str]]:
    with Session(engine) as session:
        return [(r.rating, r.source) for r in session.exec(
            select(Review).where(Review.question_id == card_id).order_by(Review.id)).all()]


def point_of(point_id: str) -> CardPoint:
    with Session(engine) as session:
        return session.get(CardPoint, point_id)


# A topic with four points: A (one atom), B (two atoms), C (one atom), D (no atom: Р24).
topic = topics.create(USER, title="Декораторы", scope="Что это и как работает.")
fa, fb, fc, fd = (facts.create(USER, statement=s, topic_ids=[topic.id])
                  for s in ("факт A", "факт B", "факт C", "факт D"))
a1 = atom(topic, fa, 0)
b1, b2 = atom(topic, fb, 1), atom(topic, fb, 2)
c1 = atom(topic, fc, 3)
synth = cards.create(USER, {"question": markdown_to_doc("Расскажи про декораторы"),
                            "answer": markdown_to_doc("…"), "kind": "synthesis",
                            "topic_id": topic.id})
with Session(engine) as session:
    for i, (fact, label) in enumerate([(fa, "пункт A"), (fb, "пункт B"),
                                       (fc, "пункт C"), (fd, "пункт D")]):
        session.add(CardPoint(id=f"p{i}", card_id=synth.id, fact_id=fact.id,
                              label=label, position=float(i)))
    session.commit()
PA, PB, PC, PD = "p0", "p1", "p2", "p3"

# ---------------------------------------------------------------------------- unlock

print("opening a synthesis card")
state = service.unlock_states(USER)[synth.id]
check("locked while nothing is learnt", not state.unlocked and state.points_learnt == 0)
check("a point without an atom is left out of the share (Р37)",
      state.points == 4 and state.points_with_atom == 3)
try:
    service.grade(USER, synth.id, {PA: G, PB: G, PC: G, PD: G})
    check("grading a locked card is refused", False)
except SynthesisError as error:
    check("grading a locked card is refused", error.status == 409)

set_state(a1.id, State.Review, 10)
set_state(b1.id, State.Review, 10)          # b2 still unlearnt: B is not learnt (Р36)
set_state(c1.id, State.Review, 10)
state = service.unlock_states(USER)[synth.id]
check("a fact counts only when every atom of it is learnt (Р36)",
      state.points_learnt == 2 and not state.unlocked, f"{state}")
set_state(b2.id, State.Review, 2)            # learnt, but stability under 3 days
check("stability below the threshold does not count",
      not service.unlock_states(USER)[synth.id].unlocked)
set_state(b2.id, State.Review, 5)

child = topics.create(USER, title="Асинхронные декораторы")
graph.upsert_edge(USER, from_topic_id=child.id, to_topic_id=topic.id, kind="part_of")
child_synth = cards.create(USER, {"question": markdown_to_doc("Расскажи про async"),
                                  "kind": "synthesis", "topic_id": child.id})
state = service.unlock_states(USER)[synth.id]
check("a parent waits for its subtopic's synthesis",
      not state.unlocked and state.children_pending == [child.id], f"{state}")
check("…and that subtopic's card, with no points at all, is open at once (Р37)",
      service.unlock_states(USER)[child_synth.id].unlocked)
set_state(child_synth.id, State.Review, 4)
check("passed subtopic → the parent opens", service.unlock_states(USER)[synth.id].unlocked)
opened = service.refresh_unlocks(USER)
check("opening stamps unlocked_at once", set(opened) == {synth.id, child_synth.id}
      and service.refresh_unlocks(USER) == [])
set_state(a1.id, State.Relearning, 0.5)     # an atom lapses afterwards
check("an open card stays open when its atoms lapse (Р38)",
      service.unlock_states(USER)[synth.id].unlocked)
set_state(a1.id, State.Review, 10)

# --------------------------------------------------------------------------- grading

print("grading the checklist — every row of § 6.2")
result = service.grade(USER, synth.id, {PA: G, PB: W, PC: N, PD: S}, now=NOW)
by = {p["point_id"]: p for p in result["points"]}
check("good → the atom is untouched", reviews_of(a1.id) == [])
check("weak → Hard on every atom of the fact, from_synthesis",
      reviews_of(b1.id) == [(2, "from_synthesis")] and reviews_of(b2.id) == [(2, "from_synthesis")])
check("no_answer → not graded at once (Р50)", reviews_of(c1.id) == [])
check("…but probed, like no_structure", by[PC]["probe"]
      and by[PC]["probe"]["card_id"] == c1.id and by[PC]["probe"]["outcome"] == N)
check("no_answer does not grow the streak", point_of(PC).miss_streak == 0)
service.probe(USER, by[PC]["probe"]["event_id"], True)
check("no_answer probe answered → the atom stays untouched", reviews_of(c1.id) == [])
check("no_structure without an atom → no probe (Р24)", by[PD]["probe"] is None
      and not by[PD]["has_live_atom"])
check("…but the streak still grows", point_of(PD).miss_streak == 1)
check("score (1 + 0.5) / 4", result["score"] == 0.375)
check("two misses of four > 30% → the synthesis gets Again", result["rating"] == 1)
check("…recorded as a direct grade", reviews_of(synth.id) == [(1, "direct")])
check("recalled points are NOT written to atoms as Good",
      all(r[0] != 3 for c in (a1, b1, b2, c1) for r in reviews_of(c.id)))
with Session(engine) as session:
    events = session.exec(select(PointEvent).where(PointEvent.card_id == synth.id)).all()
check("one point_event per point", sorted(e.outcome for e in events) == sorted([G, W, N, S]))
check("last_outcome is denormalised", point_of(PB).last_outcome == W)

print("the probe after 'forgot the point exists'")
result = service.grade(USER, synth.id, {PA: S, PB: G, PC: G, PD: G}, now=NOW + 60)
probe = {p["point_id"]: p for p in result["points"]}[PA]["probe"]
check("no_structure with an atom → a probe of that atom", probe and probe["card_id"] == a1.id
      and probe["outcome"] == S)
check("…and the atom is not graded yet", reviews_of(a1.id) == [])
check("another outcome resets a streak", point_of(PD).miss_streak == 0)
check("one miss of four → Hard", result["rating"] == 2)
answered = service.probe(USER, probe["event_id"], True)
check("probe answered → nothing happens to the atom",
      answered["atoms_graded"] == [] and reviews_of(a1.id) == [])
try:
    service.probe(USER, probe["event_id"], False)
    check("a probe is answered once", False)
except SynthesisError as error:
    check("a probe is answered once", error.status == 409)
result = service.grade(USER, synth.id, {PA: S, PB: G, PC: G, PD: G}, now=NOW + 120)
probe = {p["point_id"]: p for p in result["points"]}[PA]["probe"]
service.probe(USER, probe["event_id"], False)
check("probe failed → Again, from_probe", reviews_of(a1.id) == [(1, "from_probe")])
with Session(engine) as session:
    flags = [e.probe_passed for e in session.exec(select(PointEvent).where(
        PointEvent.point_id == PA, PointEvent.outcome == S).order_by(PointEvent.id)).all()]
check("probe_passed is logged", flags == [True, False])
good_event = next(e.id for e in events if e.outcome == G)
try:
    service.probe(USER, good_event, True)
    check("only a missed point is probed", False)
except SynthesisError as error:
    check("only a missed point is probed", error.status == 409)

print("refusals")
for label, outcomes in [("a missing point", {PA: G, PB: G, PC: G}),
                        ("an unknown outcome", {PA: G, PB: G, PC: G, PD: "meh"})]:
    try:
        service.grade(USER, synth.id, outcomes)
        check(f"{label} is refused", False)
    except SynthesisError as error:
        check(f"{label} is refused", error.status == 400)
try:
    service.grade(OTHER, synth.id, {PA: G, PB: G, PC: G, PD: G})
    check("another owner's card → 404", False)
except SynthesisError as error:
    check("another owner's card → 404", error.status == 404)

print("the table-of-contents card")
check("streak is two before the third miss", point_of(PA).miss_streak == 2)
result = service.grade(USER, synth.id, {PA: S, PB: G, PC: G, PD: G}, now=NOW + 180)
check("third consecutive no_structure → a toc card", result["toc"] and result["toc"]["created"])
toc = cards.get(USER, result["toc"]["card_id"])
check("…kind toc, of this topic, open at once",
      toc.kind == "toc" and toc.topic_id == topic.id and toc.unlocked_at is not None)
from content import doc_to_text  # noqa: E402
check("…asking for the points", doc_to_text(toc.question) == "Назови 4 аспекта темы «Декораторы»")
check("…the topic's streaks start over", all(point_of(p).miss_streak == 0 for p in (PA, PB, PC, PD)))
for i in range(3):
    result = service.grade(USER, synth.id, {PA: G, PB: G, PC: G, PD: S}, now=NOW + 240 + i)
check("a second streak updates the same toc card",
      result["toc"] == {"card_id": toc.id, "created": False})

print("the picker serves open synthesis and toc cards")
planner = StudyPlanner(engine, store, SimpleNamespace(**{**vars(SETTINGS), "daily_new_atoms": 0}))
with Session(engine) as session:     # make every atom not due, so only the rest compete
    for row in session.exec(select(Progress)).all():
        row.due = NOW + 10 * 86400
        session.add(row)
    session.commit()
choice = planner.next(USER, now=NOW + 300)
check("a never-graded toc card is due, despite a new-atom limit of zero",
      choice.reason == "due" and choice.atom.id == toc.id, f"{choice}")
store.record(USER, toc.id, 3)
check("…and once graded, FSRS schedules it", planner.next(USER, now=NOW + 300).atom is None
      or planner.next(USER, now=NOW + 300).atom.id != toc.id)

print("the HTTP layer")
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from auth.deps import get_current_user  # noqa: E402
from gitbook.models import User  # noqa: E402
from knowledge_api import build_router  # noqa: E402

app = FastAPI()
app.include_router(build_router(settings=SETTINGS, store=store, cards=cards, reading=None))
app.dependency_overrides[get_current_user] = lambda: User(id=USER, email="t@example.com")
http = TestClient(app)

body = {"outcomes": [{"point_id": PA, "outcome": S}, {"point_id": PB, "outcome": G},
                     {"point_id": PC, "outcome": G}, {"point_id": PD, "outcome": G}]}
r = http.post(f"/api/study/synthesis/{synth.id}/grade", json=body)
check("POST …/grade → 200", r.status_code == 200, r.text[:200])
probe = next(p for p in r.json()["points"] if p["point_id"] == PA)["probe"]
check("…the probe carries the atom to show", probe["card"]["id"] == a1.id
      and probe["card"]["question_html"])
r = http.post(f"/api/study/probe/{probe['event_id']}", json={"passed": False})
check("POST /api/study/probe → 200", r.status_code == 200 and r.json()["atoms_graded"])
check("a point graded twice → 400", http.post(
    f"/api/study/synthesis/{synth.id}/grade",
    json={"outcomes": body["outcomes"] + [{"point_id": PA, "outcome": G}]}).status_code == 400)
check("a locked or unknown card → 404", http.post(
    "/api/study/synthesis/nope/grade", json=body).status_code == 404)
detail = http.get(f"/api/topics/{topic.id}").json()
check("the topic page shows the unlock state",
      detail["synthesis"]["unlocked"] and detail["synthesis"]["unlock"]["points_with_atom"] == 3)
check("…and the toc card", detail["toc"]["card_id"] == toc.id)

print()
if failures:
    print(f"{len(failures)} FAILED:")
    for f in failures:
        print(f"  - {f}")
    sys.exit(1)
print("all synthesis checks passed")
