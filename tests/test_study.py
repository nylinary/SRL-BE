"""Stage 3 checks — the study picker, the run queue, the worker, the API:
`python tests/test_study.py`.

The first block tests :func:`gitbook.study.choose` directly and needs nothing. The rest
needs Postgres (a *_test database, else SKIPs) and covers:

- the run queue: one active run per source, claiming, a crashed run reclaimed;
- the worker driving a **real handoff provider** in a temporary directory from queued to
  done, round by round — the waiting run must go back in the queue by itself as soon as
  an awaited answer appears, which is the whole point of ``waiting_on``;
- the planner on the database that run produced: order, siblings, the daily limit;
- the HTTP layer on a bare FastAPI app with the router and a fake current user.
"""

from __future__ import annotations

import getpass
import json
import os
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from gitbook.study import Atom, choose, day_start, forecast  # noqa: E402

failures: list[str] = []


def check(label: str, condition: bool, detail: str = "") -> None:
    if condition:
        print(f"  ok   {label}")
    else:
        failures.append(f"{label} {detail}".strip())
        print(f"  FAIL {label} {detail}")


# ================================================================ choose(), pure

print("choose(): due first, then new in teaching order, within the daily limit")

NOW = 1_800_000_000.0
A1 = Atom("a1", "A", "pA1", 0.0, 0.0, 1.0)
A2 = Atom("a2", "A", "pA1", 0.0, 0.0, 2.0)   # sibling of a1: same passage
A3 = Atom("a3", "A", "pA2", 1.0, 1.0, 3.0)
B1 = Atom("b1", "B", "pB1", 0.0, 0.0, 0.5)
ATOMS = [B1, A3, A2, A1]                       # deliberately out of order
POS = {"A": 1.0, "B": 2.0}


def pick(schedules=None, **kw):
    args = dict(now=NOW, new_today=0, new_limit=20, topic_position=POS)
    args.update(kw)
    return choose(ATOMS, schedules or {}, **args)


c = pick()
check("nothing graded → a new atom, first topic, first passage", (c.reason, c.atom.id) == ("new", "a1"))
check("counts report the pool", c.counts["new_available"] == 4 and c.counts["new_left"] == 20)
check("a sibling of the card just graded is skipped",
      pick(last_passage="pA1").atom.id == "a3")
check("a started topic comes before a fresh one", pick(started_topics={"B"}).atom.id == "b1")
check("a topic whose prerequisite has new atoms waits",
      pick(blocked_topics={"A"}).atom.id == "b1")
check("…unless everything is blocked (a cycle must not stall study)",
      pick(blocked_topics={"A", "B"}).atom.id == "a1")
c = pick(new_today=20)
check("the daily goal does not stop new atoms (Р48)", (c.reason, c.atom.id) == ("new", "a1"))
check("…and says the goal is met", c.counts["new_left"] == 0 and c.counts["new_today"] == 20)

print("choose(): interleaving — one pool of fresh topics and new atoms (Р49)")
import random  # noqa: E402

FRESH = [Atom(f"f{k}", f"T{k}", f"pT{k}", 0.0, 0.0, 0.0) for k in range(3)]  # 3 unread topics
OPEN = [Atom(f"o{k}", "O", f"pO{k}", float(k), float(k), 0.0) for k in range(6)]  # 6 new in O
rng = random.Random(7)
picks = [choose(FRESH + OPEN, {}, now=NOW, new_today=0, new_limit=10, started_topics={"O"},
                rng=rng).atom.topic_id for _ in range(3000)]
share = picks.count("O") / len(picks)
check("an open topic weighs one per new atom, a fresh topic one (6 of 9)",
      abs(share - 6 / 9) < 0.04, f"{share:.3f}")
check("every fresh topic gets drawn", {"T0", "T1", "T2"} <= set(picks))
check("a fresh topic does not weigh by its size",
      abs([choose(FRESH[:1] + [Atom(f"x{k}", "X", "pX", 0.0, float(k), 0.0) for k in range(9)], {},
                  now=NOW, new_today=0, new_limit=10, rng=random.Random(i)).atom.topic_id
           for i in range(2000)].count("X") / 2000 - 0.5) < 0.05)
check("inside a drawn topic, teaching order still holds",
      {choose([A3, A1, A2], {}, now=NOW, new_today=0, new_limit=10, started_topics={"A"},
              rng=random.Random(i)).atom.id for i in range(10)} == {"a1"})
check("a topic whose only atom is on screen sits out",
      {choose([B1, A1], {}, now=NOW, new_today=0, new_limit=10, rng=random.Random(i),
              exclude={"b1"}).atom.id for i in range(10)} == {"a1"})

due = {"a3": {"due": NOW - 10}, "b1": {"due": NOW - 100}}
check("due cards come before new ones, oldest due first", pick(due).atom.id == "b1")
check("due cards ignore the daily limit", pick(due, new_today=99).reason == "due")
check("the card on screen is not shown again", pick(due, exclude={"b1"}).atom.id == "a3")
check("…unless it is the only one", pick({"b1": {"due": NOW - 1}},
                                         exclude={"b1"}, new_today=20).atom.id == "b1")

soon = {"a1": {"due": NOW + 600}, "a2": {"due": NOW + 5000},
        "a3": {"due": NOW + 9000}, "b1": {"due": NOW + 9000}}
c = pick(soon, learn_ahead_seconds=1200)
check("nothing due, nothing new → a card due within learn-ahead", (c.reason, c.atom.id) == ("ahead", "a1"))
c = pick(soon)
check("…and without learn-ahead the session is over", c.atom is None)
check("…with the time to come back", c.counts["next_due_at"] == NOW + 600)

from gitbook.study import LAST  # noqa: E402
L1 = Atom("l1", "A", None, LAST, 9.0, 0.1, kind="list")
check("a list card of a topic comes after the topic's atoms (Р27)",
      [choose([L1, A3], {}, now=NOW, new_today=0, new_limit=20).atom.id,
       choose([L1], {}, now=NOW, new_today=0, new_limit=20).atom.id] == ["a3", "l1"])

print("forecast(): each card once, on the local day of its next review")
EVENING = datetime(2026, 12, 26, 20, 0, tzinfo=timezone.utc).timestamp()   # 03:00 on the 27th at +7
DAY = 86400.0
f = forecast([EVENING - 5 * DAY, EVENING - 60, EVENING + 600, EVENING + 5 * 3600, EVENING + 29 * DAY,
              EVENING + 30 * DAY], now=EVENING)
by_day = {d["date"]: d["cards"] for d in f["days"]}
check("thirty days, today first", len(f["days"]) == 30 and f["days"][0]["date"] == "2026-12-26"
      and f["days"][-1]["date"] == "2027-01-24", str(f["days"][-1]))
check("overdue and later today both land on today", by_day["2026-12-26"] == 3, str(by_day))
check("after midnight is tomorrow", by_day["2026-12-27"] == 1)
check("the last day counts, the day after it does not", by_day["2027-01-24"] == 1 and f["total"] == 5)
f7 = forecast([EVENING - 60, EVENING + 5 * 3600], now=EVENING, tz_offset_minutes=420, days=7)
check("days are the owner's (+7: both on the 27th)", f7["days"][0] == {"date": "2026-12-27", "cards": 2}, str(f7))
check("no cards → zeros", forecast([], now=EVENING)["total"] == 0)

print("day_start(): the owner's local midnight")
t = datetime(2026, 12, 12, 22, 30, tzinfo=timezone.utc).timestamp()
utc = lambda *a: datetime(*a, tzinfo=timezone.utc).timestamp()  # noqa: E731
check("UTC", day_start(t, 0) == utc(2026, 12, 12))
check("UTC+3 is already the 13th", day_start(t, 180) == utc(2026, 12, 12, 21))
check("UTC-5 is still the 12th", day_start(t, -300) == utc(2026, 12, 12, 5))

# ================================================================ the database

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
    if failures:
        sys.exit(1)
    sys.exit(0)

with psycopg.connect(URL, autocommit=True) as conn:
    conn.execute("DROP SCHEMA public CASCADE")
    conn.execute("CREATE SCHEMA public")

from ai import HashEmbedder  # noqa: E402
from ai.handoff_provider import HandoffProvider  # noqa: E402
from content import CardRepository  # noqa: E402
from gitbook.knowledge_store import (  # noqa: E402
    GraphRepository,
    JobRepository,
    SourceRepository,
    TopicRepository,
)
from gitbook.migrate import upgrade_to_head  # noqa: E402
from gitbook.models import make_engine  # noqa: E402
from gitbook.store import ReviewStore  # noqa: E402
from gitbook.study import StudyPlanner  # noqa: E402
from pipeline.worker import Worker  # noqa: E402

upgrade_to_head(URL)
engine = make_engine(URL)
USER = "user-test"
OTHER = "user-other"

handoff_dir = Path(tempfile.mkdtemp(prefix="srl-handoff-"))
SETTINGS = SimpleNamespace(
    fsrs_retention=0.9, fsrs_max_interval=36500, fsrs_enable_fuzz=False,
    fsrs_parameters=None, daily_new_atoms=20, learn_ahead_minutes=0,
    job_stale_seconds=900, job_poll_seconds=0.01, llm_provider="handoff",
    llm_handoff_dir=str(handoff_dir), embeddings_provider="hash",
    embeddings_model="", ai_configured=True,
    synthesis_unlock_share=0.8, synthesis_unlock_stability=3.0,
    synthesis_again_share=0.3, toc_miss_streak=3,
)

SHARED = "Декоратор возвращает новую функцию"
ANSWERS = {
    "plan": {"language": "ru", "dropped": "", "topics": [
        {"title": "Декораторы", "scope": "Что такое декоратор.", "expected_facts": 3,
         "parent": None},
        {"title": "Асинхронные декораторы", "scope": "Декораторы для корутин.",
         "expected_facts": 2, "parent": "Декораторы"}]},
    "split": {"dropped": "", "passages": [
        {"heading": "Основа", "text": "Декоратор принимает функцию и возвращает новую."},
        {"heading": "Применение", "text": "Декоратор добавляет действия до и после."}]},
    "facts": {"facts": [{"statement": SHARED, "importance": "core"},
                        {"statement": "Декоратор применяется через @", "importance": "detail"}]},
    "cards": {"cards": [
        {"fact_index": 0, "question": "Что возвращает декоратор?", "answer": "Новую функцию"},
        {"fact_index": 1, "question": "Каким синтаксисом применяют декоратор?", "answer": "`@`"}]},
    "synthesis": {"question": "Расскажи про декораторы", "answer": "Функция над функцией.",
                  "points": [{"fact_index": 0, "label": "что возвращает декоратор"}]},
    "critic": {"verdicts": [
        {"card_index": 0, "ok": True, "problems": [], "fixed_question": "", "fixed_answer": ""},
        {"card_index": 1, "ok": True, "problems": [], "fixed_question": "", "fixed_answer": ""}]},
    "judge": {"same": False, "reason": "разное"},
    "dedupe": {"groups": []},
    "lists": {"cards": []},
}


def answer_for(role: str, stem: str, request: str):
    """A canned answer shaped to the request, the way a driver would answer it.

    Facts differ per passage (named after the request) except ``SHARED``, which every
    passage restates — so passages of one topic yield separate atoms (siblings to
    spread), and the shared statement lands in both topics. Cards and critic answers
    cover exactly the numbered items the request lists.
    """
    import re

    if role == "facts":
        who = "Ребёнок" if "Асинхронные" in request else "Корень"
        return {"facts": [{"statement": SHARED, "importance": "core"},
                          {"statement": f"{who} {stem}", "importance": "core"}]}
    if role == "cards":
        body = request.split("### Facts", 1)[1]
        n = len(re.findall(r"^\[(\d+)\] ", body, flags=re.M))
        return {"cards": [{"fact_index": i, "question": f"Вопрос {stem} {i}?",
                           "answer": f"Ответ {i}"} for i in range(n)]}
    if role == "critic":
        n = len(re.findall(r"^\[(\d+)\] Q:", request, flags=re.M))
        return {"verdicts": [{"card_index": i, "ok": True, "problems": [],
                              "fixed_question": "", "fixed_answer": ""} for i in range(n)]}
    return ANSWERS[role]


def answer_everything() -> int:
    """Play the handoff driver: answer every request on disk."""
    n = 0
    for request in sorted((handoff_dir / "pending").glob("*.md")):
        answer = handoff_dir / "answers" / f"{request.stem}.json"
        if answer.exists():
            continue
        role = request.stem.rsplit("-", 1)[0]
        payload = answer_for(role, request.stem, request.read_text(encoding="utf-8"))
        answer.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        n += 1
    return n


jobs = JobRepository(engine)
sources = SourceRepository(engine)

# ------------------------------------------------------------------ the run queue

print("the run queue")
src = sources.create(USER, title="Декораторы", text="Текст про декораторы.")
first, created = jobs.enqueue_run(USER, src.id)
again, created_again = jobs.enqueue_run(USER, src.id)
check("a run is queued", created and first.status == "pending")
check("one active run per source", not created_again and again.id == first.id)
claimed = jobs.claim_run(stale_seconds=900)
check("the worker claims it", claimed is not None and claimed.id == first.id
      and claimed.status == "running" and claimed.attempts == 1)
check("a claimed run is not claimed twice", jobs.claim_run(stale_seconds=900) is None)
stale = jobs.claim_run(stale_seconds=60, now=time.time() + 61)
check("a run left running by a dead process is reclaimed",
      stale is not None and stale.id == first.id and stale.attempts == 2)
jobs.finish_run(first.id, status="done", last_pass={"ran": {}})
check("a finished run frees the source", jobs.enqueue_run(USER, src.id)[1])
check("another owner cannot see the run", jobs.get(OTHER, first.id) is None)
check("requeue refuses a run that is not waiting",
      jobs.requeue(first.id) is None and jobs.get(USER, first.id).status == "done")
# Leave nothing queued for the worker scenario below.
for job in jobs.runs(USER):
    if job.status in JobRepository.ACTIVE:
        jobs.finish_run(job.id, status="done")

# ------------------------------------------------------- the worker, on handoff

print("the worker drives a handoff run from queued to done by itself")
worker = Worker(SETTINGS, engine, llm_factory=lambda: HandoffProvider(handoff_dir),
                embedder=HashEmbedder())
material = sources.create(USER, title="Декораторы", text="Декоратор — функция над функцией.")
run, _ = jobs.enqueue_run(USER, material.id)

job = worker.run_once()
check("pass 1 waits for the plan", job.status == "waiting"
      and job.payload["waiting_on"] and job.payload["waiting_on"][0].startswith("plan-"))
check("the pass reports itself", job.payload["last_pass"]["waiting"] == 1
      and job.payload["last_pass"]["provider"] == "handoff")
check("a waiting run with no answer stays put", worker.run_once() is None
      and jobs.get(USER, run.id).status == "waiting")

rounds = 1
while jobs.get(USER, run.id).status == "waiting" and rounds < 12:
    answer_everything()
    job = worker.run_once()          # requeues the answered run, then runs it
    rounds += 1
final = jobs.get(USER, run.id)
check("the run finishes", final.status == "done", f"status={final.status} {final.error}")
check(f"in a handful of rounds ({rounds})", 3 <= rounds <= 8)
check("every pass counted", final.attempts == rounds)
check("the last pass waits on nothing", final.payload["waiting_on"] == [])
check("a done run stays done", worker.run_once() is None)

crash = sources.create(USER, title="x", text="y")
doomed, _ = jobs.enqueue_run(USER, crash.id)
with engine.begin() as conn:
    from sqlalchemy import text as sql
    conn.execute(sql("DELETE FROM sources WHERE id = :i"), {"i": crash.id})
job = worker.run_once()
check("a run whose source is gone fails, with the reason",
      job.status == "failed" and "no longer exists" in job.error)

# ------------------------------------------------------------- the planner on data

print("the planner on what the run produced")
store = ReviewStore(engine, SETTINGS)
cards = CardRepository(engine)
topics = TopicRepository(engine)
planner = StudyPlanner(engine, store, SETTINGS)
root = topics.by_title(USER, "Декораторы")
child = topics.by_title(USER, "Асинхронные декораторы")
atoms = [c for c in cards.all(USER) if c.kind == "atomic" and not c.archived]
check("the run made atoms", len(atoms) >= 2, f"{len(atoms)}")

now = time.time()
drawn = planner.next(USER, now=now)
check("over everything, a new atom is drawn from one of the fresh topics (Р49)",
      drawn.reason == "new" and drawn.atom.topic_id in {root.id, child.id})
first_pick = planner.next(USER, scope={root.id, child.id}, now=now)
check("in a topic's own session, teaching order: the root topic first",
      first_pick.reason == "new" and first_pick.atom.topic_id == root.id)
store.record(USER, first_pick.atom.id, 3)
second = planner.next(USER, now=time.time(), exclude={first_pick.atom.id})
check("next is not a sibling of the card just graded",
      second.atom is not None and second.atom.passage_id != first_pick.atom.passage_id,
      f"{second.reason}")
check("today's count moved", second.counts["new_today"] == 1)
check("a card first graded today is not one of today's reviews", second.counts["reviewed_today"] == 0)

limited = SimpleNamespace(**{**vars(SETTINGS), "daily_new_atoms": 1})
met = StudyPlanner(engine, store, limited).next(USER, now=time.time())
check("a met daily goal still gives new atoms (Р48)",
      met.reason == "new" and met.counts["new_limit"] == 1 and met.counts["new_left"] == 0)
check("the same state draws the same card",
      planner.next(USER, now=time.time()).atom.id == planner.next(USER, now=time.time()).atom.id)
from sqlmodel import Session as _S, select  # noqa: E402

from gitbook.models import User as _U  # noqa: E402
with _S(engine) as _s:
    _s.merge(_U(id=USER, name="t", daily_new_goal=7))
    _s.commit()
check("the owner's own goal wins over DAILY_NEW_ATOMS",
      planner.next(USER, now=time.time()).counts["new_limit"] == 7)
with _S(engine) as _s:
    _s.get(_U, USER).daily_new_goal = None
    _s.commit()
check("…in the owner's day, which can start after the grade",
      StudyPlanner(engine, store, limited).next(
          USER, now=time.time(), tz_offset_minutes=0).counts["new_today"] == 1)
check("another owner has nothing to study", planner.next(OTHER).reason == "none")

graph = GraphRepository(engine)
graph.upsert_edge(USER, from_topic_id=root.id, to_topic_id=child.id, kind="prerequisite")
blocked = planner.next(USER, now=time.time(), exclude={first_pick.atom.id})
check("a prerequisite with new atoms goes first (Р32: from needs to)",
      blocked.reason == "new" and blocked.atom.topic_id == child.id)

# ------------------------------------------------------------------------ the HTTP API

print("the HTTP layer")
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from auth.deps import get_current_user  # noqa: E402
from gitbook.models import User  # noqa: E402
from knowledge_api import build_router  # noqa: E402
from reading import ReadingRepository  # noqa: E402

reading = ReadingRepository(engine)
app = FastAPI()
app.include_router(build_router(settings=SETTINGS, store=store, cards=cards,
                                reading=reading))
current = {"user": User(id=USER, email="t@example.com")}
app.dependency_overrides[get_current_user] = lambda: current["user"]
http = TestClient(app)

r = http.post("/api/sources", json={"title": "Новое", "text": "Материал."})
check("POST /api/sources → 201", r.status_code == 201 and r.json()["chars"] == 9)
new_id = r.json()["id"]
check("an empty source is refused", http.post("/api/sources", json={"text": " "}).status_code == 400)
r = http.post(f"/api/sources/{new_id}/runs")
check("starting a run → 202, queued", r.status_code == 202 and r.json()["status"] == "pending")
r2 = http.post(f"/api/sources/{new_id}/runs")
check("starting it again → 200, the same run", r2.status_code == 200
      and r2.json()["id"] == r.json()["id"] and r2.json()["created"] is False)
check("GET /api/runs/{id}", http.get(f"/api/runs/{r.json()['id']}").json()["status"] == "pending")
check("retrying an active run → 409", http.post(f"/api/runs/{r.json()['id']}/retry").status_code == 409)
check("the source shows its latest run", http.get(f"/api/sources/{new_id}").json()["run"]["id"]
      == r.json()["id"])
produced = http.get(f"/api/sources/{material.id}").json()["produced"]
check("a processed source reports what it produced",
      produced["topics"] == 2 and produced["atoms"] >= 2 and produced["synthesis"] >= 1,
      str(produced))

SETTINGS.ai_configured = False
r = http.get(f"/api/sources/{material.id}/text").json()
check("a material reads as its topics' texts, a parent before its subtopic (Р71)",
      [x["title"] for x in r["topics"]][:2] == ["Декораторы", "Асинхронные декораторы"]
      and all(p["html"] for x in r["topics"] for p in x["passages"]) and r["html"] == "",
      str([x["title"] for x in r["topics"]]))
r = http.get(f"/api/sources/{new_id}/text").json()
check("…and before it has topics, as the text that was added",
      r["topics"] == [] and "Материал." in r["html"], str(r))
check("a source of nobody → 404", http.get("/api/sources/nope/text").status_code == 404)
check("no AI configured → 503", http.post(f"/api/sources/{material.id}/runs").status_code == 503)
SETTINGS.ai_configured = True

listing = {t["title"]: t for t in http.get("/api/topics").json()["topics"]}
check("GET /api/topics lists both topics", set(listing) >= {"Декораторы", "Асинхронные декораторы"})
check("…with nesting", listing["Асинхронные декораторы"]["parents"] == [root.id])
check("…and study counts", listing["Декораторы"]["atoms"] >= 1
      and listing["Декораторы"]["new"] < listing["Декораторы"]["atoms"])

detail = http.get(f"/api/topics/{root.id}").json()
check("GET /api/topics/{id}: passages in order",
      [p["heading"] for p in detail["passages"]] == ["Основа", "Применение"])
check("…facts with their atoms", all("has_live_atom" in f for f in detail["facts"])
      and any(f["atoms"] for f in detail["facts"]))
check("…the shared fact knows it is in two topics",
      any(f["statement"] == SHARED and f["topics"] == 2 for f in detail["facts"]))
check("…the synthesis card and its points (Р24 flag)",
      detail["synthesis"] and all("has_live_atom" in p for p in detail["synthesis"]["points"]))
check("…the child topic", [c["id"] for c in detail["children"]] == [child.id])
shelf, second, first = (topics.create(USER, title=t, position=p)
                        for t, p in (("Полка", 1.0), ("Вторая", 3.0), ("Первая", 2.0)))
for t in (second, first):
    graph.upsert_edge(USER, from_topic_id=t.id, to_topic_id=shelf.id, kind="part_of")
check("…its subtopics in the catalogue's order, whichever was linked first",
      [c["id"] for c in http.get(f"/api/topics/{shelf.id}").json()["children"]] == [first.id, second.id])

atom_id = first_pick.atom.id
r = http.get(f"/api/atoms/{atom_id}")
check("GET /api/atoms/{id}: the card, its fact and passage",
      r.status_code == 200 and r.json()["fact"] and r.json()["passage"]
      and r.json()["progress"]["count"] == 1)
synth_id = detail["synthesis"]["card_id"]
check("a synthesis card is not an atom", http.get(f"/api/atoms/{synth_id}").status_code == 404)

nxt = http.post("/api/study/next", json={"tz_offset_minutes": 180}).json()
check("POST /api/study/next returns a card and counts",
      nxt["card"] is not None and nxt["counts"]["new_limit"] == 20)
fresh = http.post("/api/study/next", json={"topic_id": child.id}).json()
started_child = any(c.id in store.schedules(USER) for c in atoms if c.topic_id == child.id)
check("the first atom of an unstarted topic comes with its text",
      fresh["reason"] == "new" and fresh["intro"] is not None
      and fresh["intro"]["topic_id"] == child.id and fresh["intro"]["passages"]
      if not started_child else True, json.dumps(fresh)[:200])
check("…and with the topics it lies in, root first",
      fresh["intro"]["path"] == [{"id": root.id, "title": root.title}]
      if not started_child else True, json.dumps(fresh)[:200])
check("a root topic has an empty path", graph.path(USER, root.id) == [])
check("scope to an unknown topic → 404",
      http.post("/api/study/next", json={"topic_id": "nope"}).status_code == 404)

fc = http.get("/api/forecast?days=400")
check("GET /api/forecast refuses too long a span", fc.status_code == 400)
fc = http.get("/api/forecast?days=366").json()
scheduled = [c.id for c in planner.pool(USER, now=time.time())[0] if c.id in store.schedules(USER)]
check("GET /api/forecast counts every scheduled card of the pool once, new ones not",
      len(fc["days"]) == 366 and len(scheduled) > 0 and fc["total"] >= len(scheduled), str(fc["total"]))
check("…and today holds at least what is due now",
      fc["days"][0]["cards"] >= http.post("/api/study/next", json={}).json()["counts"]["due"])

current["user"] = User(id=OTHER, email="o@example.com")
check("…and an empty forecast for another owner", http.get("/api/forecast").json()["total"] == 0)
check("another owner gets 404 on the topic", http.get(f"/api/topics/{root.id}").status_code == 404)
check("…on the atom", http.get(f"/api/atoms/{atom_id}").status_code == 404)
check("…on the run", http.get(f"/api/runs/{run.id}").status_code == 404)
check("…and an empty topic list", http.get("/api/topics").json()["topics"] == [])

# A card learnt "yesterday" and graded again now is one of today's reviews.
since = time.time() - 3600
before = planner.reviewed_since(USER, since)
old_card = next(c.id for c in atoms if c.id not in store.schedules(USER))
store.record(USER, old_card, 3, now=datetime.fromtimestamp(since - 86400, tz=timezone.utc))
store.record(USER, old_card, 3)
check("a card learnt before today and graded again is one of today's reviews",
      planner.reviewed_since(USER, since) == before + 1)
check("…counted in a scope that holds the card, not in one without it (home's topic picker)",
      planner.reviewed_since(USER, since, {old_card}) == 1
      and planner.reviewed_since(USER, since, {"elsewhere"}) == 0)

print("study by topic: review only, learn only (Р52)")


def ask(**body):
    return http.post("/api/study/next", json=body).json()


def row(topic_id):
    return next(t for t in http.get("/api/topics").json()["topics"] if t["id"] == topic_id)


current["user"] = User(id=USER, email="t@example.com")
root_ids = [c.id for c in atoms if c.topic_id == root.id]
child_ids = [c.id for c in atoms if c.topic_id == child.id]
check("both topics have cards to test with", len(root_ids) >= 1 and len(child_ids) >= 1)
# Every card learnt long ago and due; a fresh copy of the schedule is what matters here.
long_ago = datetime.now(timezone.utc) - timedelta(days=60)
for cid in root_ids + child_ids:
    store.record(USER, cid, 4, now=long_ago)
common = ask()["counts"]["due"]
check("the root's due_total is what its review session holds",
      row(root.id)["due_total"] == ask(topic_id=root.id, mode="review")["counts"]["due"] > 0)
check("…and the topic page says the same",
      http.get(f"/api/topics/{root.id}").json()["due_total"] == row(root.id)["due_total"])
r = ask(topic_id=root.id)
check("a topic's own session starts with what is due, though new cards wait (Р70)",
      r["reason"] == "due" and r["counts"]["due"] > 0, str(r["counts"]))
r = ask(topic_id=child.id, mode="review")
mine = r["counts"]["due"]
check("a child's review holds only its own cards",
      r["reason"] == "due" and 0 < mine < common and r["counts"]["new_available"] == 0, f"{mine}/{common}")
seen = set()
while r["reason"] == "due" and len(seen) < 50:
    seen.add(r["card"]["id"])
    if r["card"]["kind"] == "synthesis":
        http.post(f"/api/study/synthesis/{r['card']['id']}/grade", json={
            "outcomes": [{"point_id": p["point_id"], "outcome": "good"} for p in r["card"]["checklist"]]})
    else:
        store.record(USER, r["card"]["id"], 4)
    r = ask(topic_id=child.id, mode="review", exclude=[r["card"]["id"]])
check("reviewed in the topic, they leave the common pool too (8 → 3)",
      len(seen) == mine and ask()["counts"]["due"] == common - mine,
      f"{common} - {mine} -> {ask()['counts']['due']}")
check("…and the topic has nothing to review", row(child.id)["due_total"] == 0)
check("a review session never turns to new cards", r["reason"] in ("none", "ahead"))

from gitbook.study import in_mode  # noqa: E402
A = Atom(id="a", topic_id="t", passage_id=None)
S = Atom(id="s", topic_id="t", passage_id=None, kind="synthesis")
check("learn takes new cards and first learning steps, not reviews or relearning",
      in_mode(A, None, "learn") and in_mode(A, {"due": 0, "state": 1}, "learn")
      and not in_mode(A, {"due": 0, "state": 2}, "learn")
      and not in_mode(A, {"due": 0, "state": 3}, "learn")
      and not in_mode(S, {"due": 0, "state": 1}, "learn"))
check("review takes every scheduled card, no new ones",
      in_mode(A, {"due": 0, "state": 1}, "review") and in_mode(S, {"due": 0, "state": 0}, "review")
      and not in_mode(A, None, "review"))
check("no new card left → learn is empty although reviews are due",
      row(root.id)["learn_total"] == 0 and row(root.id)["due_total"] > 0
      and ask(topic_id=root.id, mode="learn")["reason"] == "none")
with _S(engine) as _s:   # one card becomes new again
    from gitbook.models import Progress as _P
    for p in _s.exec(select(_P).where(_P.user_id == USER, _P.question_id == root_ids[0])).all():
        _s.delete(p)
    _s.commit()
r = ask(topic_id=root.id, mode="learn")
check("learn gives the new card first, though reviews are due",
      r["reason"] == "new" and r["card"]["id"] == root_ids[0]
      and row(root.id)["learn_total"] == 1 and row(root.id)["due_total"] > 0)
store.record(USER, root_ids[0], 3)
SETTINGS.learn_ahead_minutes = 20
r = ask(topic_id=root.id, mode="learn")
check("after one Good it stays in learn until its second step",
      r["reason"] == "ahead" and r["card"]["id"] == root_ids[0] and row(root.id)["learn_total"] == 1)
store.record(USER, root_ids[0], 3)
check("learnt → learn is over", ask(topic_id=root.id, mode="learn")["reason"] == "none"
      and row(root.id)["learn_total"] == 0)
check("an unknown mode is refused",
      http.post("/api/study/next", json={"mode": "x"}).status_code == 422)

print()
if failures:
    print(f"{len(failures)} FAILED:")
    for f in failures:
        print(f"  - {f}")
    sys.exit(1)
print("all study, queue, worker and API checks passed")
