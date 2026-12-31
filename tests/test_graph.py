"""Stage 5 checks — the topic graph, § 6.3: `python tests/test_graph.py`.

- the weight: jaccard, cosine clipped to 0..1, the verdict, the settings' weights — and
  that the journal's first weights could not reach a bridge on the owner's numbers (Р42);
- step 9 ``link``: candidates from shared facts and from vectors, ``part_of`` pairs left
  out, every judged pair stored with its signals, a re-run that changes nothing;
- bridges: written on strong edges only, once per edge, created locked;
- opening: both topics started, a parent started through its subtopic, open for good
  (Р38);
- the picker serving an open bridge as due, in a session scoped to either topic;
- progress: mean retrievability, core twice, a fact with no card left out (Р41), list
  cards counting for their items, roll-up through ``part_of`` that survives a cycle,
  the cache;
- the HTTP layer: ``/api/graph``, ``related`` on the topic page, a bridge on the study
  screen.

The first block needs nothing; the rest needs Postgres (a *_test database, else SKIPs).
"""

from __future__ import annotations

import getpass
import math
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from gitbook.history import FRAMES, MAX_BATCHES, batches, pace  # noqa: E402
from gitbook.sky_video import Star, place, turned  # noqa: E402
from gitbook.graph import (  # noqa: E402
    DEFAULTS,
    descendants_map,
    jaccard,
    link_weight,
    ordered,
)

failures: list[str] = []


def check(label: str, condition: bool, detail: str = "") -> None:
    if condition:
        print(f"  ok   {label}")
    else:
        failures.append(f"{label} {detail}".strip())
        print(f"  FAIL {label} {detail}")


# ======================================================================== pure rules

print("the weight of a related edge")
S = SimpleNamespace(**DEFAULTS)
OLD = SimpleNamespace(**{**DEFAULTS, "link_weight_shared": 0.4,
                         "link_weight_embedding": 0.3, "link_weight_llm": 0.3})
check("jaccard", jaccard({1, 2, 3}, {3, 4}) == 0.25 and jaccard(set(), set()) == 0.0)
check("the three signals add up",
      link_weight(shared=0.5, cosine=0.5, verdict="weak", settings=S) == 0.5)
check("a negative cosine counts as 0",
      link_weight(shared=0, cosine=-0.4, verdict="none", settings=S) == 0.0)
check("an unknown verdict counts as 0",
      link_weight(shared=0, cosine=0, verdict="maybe", settings=S) == 0.0)
# The closest pair of the owner's material: no shared fact, cosine 0.879, judged strong.
check("Р42: with the defaults that pair earns a bridge",
      link_weight(shared=0, cosine=0.879, verdict="strong", settings=S) >= 0.6)
check("Р42: with 0.4/0.3/0.3 it could not (that is why they changed)",
      link_weight(shared=0, cosine=0.879, verdict="strong", settings=OLD) < 0.6)
check("a pair is stored in one order", ordered("b", "a") == ordered("a", "b") == ("a", "b"))

print("the video's orbits")
_sun, _moon = Star("s", 0, 0, True), Star("m", 0, 0, False, r=10, a=0, t=40)
_at = place([_sun, _moon])
_radius = _at[1][2]
_now, _quarter, _round = (turned([_sun, _moon], _at, s) for s in (0, 10, 40))
check("a centre stands still", _now[0] == _quarter[0])
check("a subtopic is a quarter of the way round after a quarter of its time",
      math.isclose(_quarter[1][0], _now[0][0], abs_tol=1e-6)
      and math.isclose(_quarter[1][1], _now[0][1] + _radius, abs_tol=1e-6))
check("…and back after all of it", math.dist(_now[1], _round[1]) < 1e-6)
_other = turned([_sun, _moon._replace(spin=-1)], _at, 10)[1]
check("…or the other way round, in a system that turns so (Р59)",
      math.isclose(_other[0], _quarter[1][0], abs_tol=1e-6)
      and math.isclose(_other[1], _now[0][1] - _radius, abs_tol=1e-6))

print("walking part_of")
tree = {"root": ["a", "b"], "a": ["a1"], "a1": ["root"]}       # a cycle back to root
below = descendants_map(tree, ["root", "a", "b"])
check("descendants of the root", below["root"] == {"a", "b", "a1"}, f"{below}")
check("a cycle ends instead of hanging", below["a"] == {"a1", "root", "b"}, f"{below}")
check("a leaf has none", below["b"] == set())

print("the pace of the map's timeline")
DAY = 86400.0
check("nothing learnt, no timeline", pace([], 10.0).moments == [])
one = pace([(5.0, 1)], 5.0).moments
check("a single answer just now: dark until the last step",
      [m.events for m in one] == [0] * FRAMES + [1], f"{one[:2]}…{one[-2:]}")
# Ten topics in one evening, a break of 300 days, ten more in another evening.
burst = [(i * 60.0, 1) for i in range(10)] + [(300 * DAY + i * 60.0, 1) for i in range(10)]
line = pace(burst, 301 * DAY).moments
check("time never runs back and ends now", len(line) == FRAMES + 1
      and all(a.at <= b.at and a.events <= b.events for a, b in zip(line, line[1:]))
      and line[-1] == (301 * DAY, 20) and line[0] == (0.0, 0))
check("topics of one evening light one by one",
      max(b.events - a.events for a, b in zip(line, line[1:])) == 1)
pause = sum(1 for m in line if m.events == 10)
check("a long break keeps its share of the track, no more", 0.35 < pause / FRAMES < 0.5,
      f"{pause}")
# Three topics two days before the first answer, a hundred more on day 100.
grown = pace(burst, 301 * DAY, [(-2 * DAY, 3), (100 * DAY, 100)])
(a0, b0), (a1, b1) = grown.spans
last = len(grown.moments) - 1
check("the track begins with the first topics added",
      a0 == 0 and grown.moments[0] == (-2 * DAY, 0) and grown.moments[-1] == (301 * DAY, 20))
check("the calendar stands still while topics are added, and only then",
      {m.at for i, m in enumerate(grown.moments) if a1 <= i / last < b1 - 0.01} == {100 * DAY}
      and sum(m.at == 100 * DAY for m in grown.moments) <= (b1 - a1) * last + 2, str(grown.spans))
check("adding takes its own seconds on top of the learning",
      abs(grown.seconds - (1.3 * 20 ** 0.5 + 0.45 + 0.18 * 3 ** 0.5 + 0.45 + 1.8)) < 0.01, str(grown.seconds))
check("time never runs back with batches either",
      all(a.at <= b.at and a.events <= b.events for a, b in zip(grown.moments, grown.moments[1:])))
many = pace(burst, 301 * DAY, [(i * DAY, 200) for i in range(30)])
check("all the adding takes 10 s at most", abs(many.seconds - (1.3 * 20 ** 0.5 + 10)) < 0.01)
check("spans follow one another", all(a[1] <= b[0] + 1e-9 for a, b in zip(many.spans, many.spans[1:]))
      and many.spans[-1][1] <= 1)
check("topics added within an hour of one another came together",
      batches({"a": 0.0, "b": 3000.0, "c": 6000.0, "d": 20000.0}) == [(0.0, ["a", "b", "c"]), (20000.0, ["d"])])
daily = batches({f"{i:03}": i * DAY for i in range(365)})
check("a topic a day for a year: not too many batches",
      1 <= len(daily) <= MAX_BATCHES and sum(len(ids) for _, ids in daily) == 365, str(len(daily)))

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

from ai import HashEmbedder  # noqa: E402
from content import CardRepository, markdown_to_doc  # noqa: E402
from gitbook.graph import GraphService  # noqa: E402
from gitbook.knowledge import CardPoint, Topic, TopicEdge  # noqa: E402
from gitbook.knowledge_store import (  # noqa: E402
    FactRepository,
    GraphRepository,
    JobRepository,
    PassageRepository,
    SourceRepository,
    TopicRepository,
)
from gitbook.migrate import upgrade_to_head  # noqa: E402
from gitbook.models import Card, Progress, make_engine  # noqa: E402
from gitbook.store import ReviewStore  # noqa: E402
from gitbook.study import StudyPlanner  # noqa: E402
from pipeline.steps import (  # noqa: E402
    Context,
    bridge_edges,
    link_topics,
    write_bridges,
)

upgrade_to_head(URL)
engine = make_engine(URL)
USER = "user-test"
SETTINGS = SimpleNamespace(
    fsrs_retention=0.9, fsrs_max_interval=36500, fsrs_enable_fuzz=False,
    fsrs_parameters=None, daily_new_atoms=0, learn_ahead_minutes=0,
    synthesis_unlock_share=0.8, synthesis_unlock_stability=3.0,
    synthesis_again_share=0.3, toc_miss_streak=3, **DEFAULTS,
)
store = ReviewStore(engine, SETTINGS)
cards = CardRepository(engine)
topics = TopicRepository(engine)
facts = FactRepository(engine)
graph = GraphRepository(engine)
service = GraphService(engine, store, SETTINGS)
NOW = time.time()


def unit(angle: float) -> list[float]:
    """A vector at this angle in one plane: cosine between two is cos(difference)."""
    v = [0.0] * 384
    v[0], v[1] = math.cos(math.radians(angle)), math.sin(math.radians(angle))
    return v


class LinkJudge:
    """Answers ``link`` from the prompt itself: strong for the one pair named, weak for
    the rest — so the test controls the verdict without knowing the pair order."""

    name = "stub"
    configured = True

    def __init__(self, strong: set[frozenset[str]], bridge_cards: int = 1) -> None:
        self.strong = strong
        self.bridge_cards = bridge_cards
        self.calls: list[str] = []
        self.prompts: dict[str, str] = {}

    def model_for(self, role):
        return f"stub:{role}"

    def ask(self, role, schema, instruction, *, source=None, **_):
        self.calls.append(role)
        self.prompts[role] = source or ""
        if role == "link":
            label = dict(re.findall(r"^(T\d+): (.+)$", source, re.M))
            verdicts = []
            for i, a, b in re.findall(r"^\[(\d+)\] (T\d+) — (T\d+)$", source, re.M):
                pair = frozenset({label[a], label[b]})
                verdicts.append({"pair_index": int(i), "reason": "тест",
                                 "relation": "strong" if pair in self.strong else "weak"})
            return schema.model_validate({"verdicts": verdicts})
        if role == "bridge":
            return schema.model_validate({"cards": [
                {"question": f"Чем отличается мост {n}?", "answer": "Ответ"}
                for n in range(self.bridge_cards)]})
        raise AssertionError(role)

    def cost_report(self):
        return []


def context(llm) -> Context:
    return Context(
        user_id=USER, llm=llm, embedder=HashEmbedder(), engine=engine,
        sources=SourceRepository(engine), topics=topics,
        passages=PassageRepository(engine), facts=facts, graph=graph,
        jobs=JobRepository(engine), cards=cards, settings=SETTINGS,
    )


def atom(topic, fact, n: int = 0) -> Card:
    return cards.create(USER, {"question": markdown_to_doc(f"Вопрос {fact.statement} {n}?"),
                               "answer": markdown_to_doc("Ответ"), "kind": "atomic",
                               "topic_id": topic.id, "fact_id": fact.id,
                               "position": float(n)})


def set_state(card_id: str, *, stability: float, days_ago: float) -> None:
    """Put a card in Review, last seen ``days_ago``: R = (1 + F·t/S)^D."""
    last = datetime.fromtimestamp(NOW, tz=timezone.utc) - timedelta(days=days_ago)
    fsrs_card = FsrsCard(state=State.Review, stability=stability, difficulty=5.0, step=None,
                         due=last + timedelta(days=stability), last_review=last)
    with Session(engine) as session:
        row = session.get(Progress, card_id) or Progress(
            question_id=card_id, user_id=USER, card_json={}, due=0, state=0)
        row.card_json = fsrs_card.to_dict()
        row.state = int(State.Review)
        row.due = fsrs_card.due.timestamp()
        session.add(row)
        session.commit()


def forget(card_id: str) -> None:
    with Session(engine) as session:
        row = session.get(Progress, card_id)
        if row is not None:
            session.delete(row)
            session.commit()


# Four topics. Async and universal decorators are close by vector (≈ 0.88, the owner's
# closest pair); "Декораторы" is async's parent; "Сериализация" is far from all of them.
parent = topics.create(USER, title="Декораторы", scope="Что это.", embedding=unit(-60),
                       position=0)
async_t = topics.create(USER, title="Асинхронный декоратор", scope="Для корутин.",
                        embedding=unit(0), position=1)
universal = topics.create(USER, title="Универсальный декоратор", scope="Для обоих.",
                          embedding=unit(28.4), position=2)
far = topics.create(USER, title="Сериализация", scope="pickle и json.",
                    embedding=unit(150), position=3)
graph.upsert_edge(USER, from_topic_id=async_t.id, to_topic_id=parent.id, kind="part_of")

f_async = facts.create(USER, statement="async-декоратор объявляет обёртку через async def",
                       topic_ids=[async_t.id])
f_async2 = facts.create(USER, statement="обёртка ждёт корутину через await",
                        topic_ids=[async_t.id], importance="detail")
f_uni = facts.create(USER, statement="универсальный проверяет iscoroutinefunction",
                     topic_ids=[universal.id])
# One fact shared with the far topic: a candidate by facts, not by vector.
f_shared = facts.create(USER, statement="functools.wraps сохраняет имя",
                        topic_ids=[universal.id, far.id], importance="detail")
f_parent = facts.create(USER, statement="декоратор возвращает новую функцию",
                        topic_ids=[parent.id])
f_bare = facts.create(USER, statement="факт без карточки", topic_ids=[async_t.id])

# ------------------------------------------------------------------------- step 9

print("step 9: linking topics")
judge = LinkJudge(strong={frozenset({async_t.title, universal.title})})
ctx = context(judge)
counts = link_topics(ctx, SimpleNamespace(title="Декораторы"), [async_t, universal])
related = {frozenset({e.from_topic_id, e.to_topic_id}): e
           for e in graph.all_edges(USER, kind="related")}
check("one call judges every pair", judge.calls == ["link"], f"{judge.calls}")
check("the close pair is linked", frozenset({async_t.id, universal.id}) in related)
check("a part_of pair is not a candidate",
      frozenset({async_t.id, parent.id}) not in related, f"{counts}")
check("a far topic is a candidate through a shared fact",
      frozenset({universal.id, far.id}) in related)
check("…and only through it: async and the far topic share nothing",
      frozenset({async_t.id, far.id}) not in related)
strong = related[frozenset({async_t.id, universal.id})]
sig = strong.signals
check("signals are kept", sig["llm"] == "strong" and abs(sig["cosine"] - 0.8796) < 0.001
      and sig["shared_facts"] == 0 and sig["weights"] == [0.2, 0.4, 0.4], f"{sig}")
check("the strong pair is above the bridge cut", strong.weight >= 0.6, f"{strong.weight}")
by_fact = related[frozenset({universal.id, far.id})]
check("the shared-fact pair: jaccard and a weak verdict",
      by_fact.signals["shared_facts"] == 1 and by_fact.signals["shared"] == 0.5
      and by_fact.weight < 0.6, f"{by_fact.signals} {by_fact.weight}")
check("the judge sees titles and facts, not ids",
      "Асинхронный декоратор" in judge.prompts["link"]
      and "async def" in judge.prompts["link"] and async_t.id not in judge.prompts["link"])
before = len(graph.all_edges(USER, kind="related"))
link_topics(ctx, SimpleNamespace(title="Декораторы"), [async_t, universal])
check("a re-run updates in place", len(graph.all_edges(USER, kind="related")) == before)

print("step 9: bridge cards")
edges = bridge_edges(ctx, [async_t, universal])
check("only the strong edge earns bridges", [e.id for e in edges] == [strong.id])
made = write_bridges(ctx, strong)
check("a bridge card is written", len(made) == 1 and made[0].kind == "bridge"
      and made[0].edge_id == strong.id and made[0].topic_id == strong.from_topic_id)
check("…created locked (Р38)", made[0].unlocked_at is None)
check("…with both topics' facts in the prompt",
      "async def" in judge.prompts["bridge"] and "iscoroutinefunction" in judge.prompts["bridge"])
check("a second call writes nothing", write_bridges(ctx, strong) == [])
bridge = made[0]

# ------------------------------------------------------------------------ opening

print("opening a bridge")
a_async = atom(async_t, f_async, 0)
a_async2 = atom(async_t, f_async2, 1)
a_uni = atom(universal, f_uni, 0)
a_parent = atom(parent, f_parent, 0)
check("locked while neither topic is started", service.refresh_unlocks(USER, NOW) == [])
set_state(a_async.id, stability=10, days_ago=0)
check("locked with one topic started", service.refresh_unlocks(USER, NOW) == [])
check("a parent counts as started through its subtopic",
      parent.id in service.started_topics(USER))
set_state(a_uni.id, stability=10, days_ago=0)
check("open once both are started", service.refresh_unlocks(USER, NOW) == [bridge.id])
forget(a_uni.id)
service.refresh_unlocks(USER, NOW)
check("…and stays open when one is forgotten (Р38)",
      cards.get(USER, bridge.id).unlocked_at is not None)
set_state(a_uni.id, stability=10, days_ago=0)

print("the picker serves an open bridge")
planner = StudyPlanner(engine, store, SETTINGS, graph=service)
pick = planner.next(USER, now=NOW + 1)
check("due from the moment it opened", pick.atom is not None and pick.atom.id == bridge.id
      and pick.reason == "due", f"{pick}")
check("in a session scoped to its other topic",
      planner.next(USER, scope={universal.id}, now=NOW + 1).atom.id == bridge.id)
check("not in an unrelated topic's session",
      planner.next(USER, scope={far.id}, now=NOW + 1).atom is None)

# ----------------------------------------------------------------------- progress

print("topic progress")
# async: f_async (core, R=1 now), f_async2 (detail, never graded → 0), f_bare (no card,
# left out: Р41). Weighted: (2·1 + 1·0) / 3.
forget(a_async2.id)
p = service.progress(USER, now=NOW)
check("mean retrievability, core twice, unlearnt 0",
      abs(p[async_t.id]["progress"] - 2 / 3) < 1e-3 and p[async_t.id]["facts"] == 2,
      f"{p[async_t.id]}")
check("a fact with no card is left out (Р41)", p[async_t.id]["facts"] == 2)
check("known counts facts at R ≥ 0.9", p[async_t.id]["known"] == 1)
check("started counts facts with a graded card", p[async_t.id]["started"] == 1, f"{p[async_t.id]}")
set_state(a_async2.id, stability=10, days_ago=10)    # R = 0.9 by FSRS's definition
p = service.progress(USER, now=NOW)
check("retrievability decays with time",
      abs(p[async_t.id]["progress"] - (2 + 0.9) / 3) < 0.01, f"{p[async_t.id]}")
check("the parent rolls up its subtopic",
      p[parent.id]["facts"] == 3, f"{p[parent.id]}")      # f_parent + async's two
relearn = FsrsCard(state=State.Relearning, stability=0.5, difficulty=7.0, step=0,
                   due=datetime.fromtimestamp(NOW + 60, tz=timezone.utc),
                   last_review=datetime.fromtimestamp(NOW, tz=timezone.utc))
with Session(engine) as session:
    row = session.get(Progress, a_async2.id)
    row.card_json, row.state = relearn.to_dict(), int(State.Relearning)
    session.add(row)
    session.commit()
p = service.progress(USER, now=NOW)
check("a card just failed (Relearning) counts 0, not FSRS's ~100 %",
      abs(p[async_t.id]["progress"] - 2 / 3) < 1e-3 and p[async_t.id]["known"] == 1,
      f"{p[async_t.id]}")
set_state(a_async2.id, stability=10, days_ago=10)
p = service.progress(USER, now=NOW)
check("a topic with nothing taught has no progress yet",
      p[far.id] == {"progress": None, "facts": 0, "known": 0, "started": 0}, f"{p[far.id]}")

f_l1 = facts.create(USER, statement="pickle: байты", topic_ids=[far.id],
                    importance="detail")
f_l2 = facts.create(USER, statement="json: текст", topic_ids=[far.id], importance="detail")
listing = cards.create(USER, {"question": markdown_to_doc("Назови 2 формата"),
                              "answer": markdown_to_doc("pickle, json"), "kind": "list",
                              "topic_id": far.id})
with Session(engine) as session:
    session.add(CardPoint(id="li1", card_id=listing.id, fact_id=f_l1.id, label="pickle"))
    session.add(CardPoint(id="li2", card_id=listing.id, fact_id=f_l2.id, label="json"))
    session.commit()
set_state(listing.id, stability=10, days_ago=0)
p = service.progress(USER, now=NOW)
check("a list card counts for each of its items",
      p[far.id]["facts"] == 2 and p[far.id]["progress"] == 1.0, f"{p[far.id]}")

graph.upsert_edge(USER, from_topic_id=parent.id, to_topic_id=async_t.id, kind="part_of")
p = service.progress(USER, now=NOW)
check("a part_of cycle still computes",
      p[parent.id]["facts"] == 3 and p[async_t.id]["facts"] == 3, f"{p[async_t.id]}")
check("the path to a topic stops at a cycle", graph.path(USER, async_t.id) == [parent.id])
with Session(engine) as session:
    for e in session.exec(select(TopicEdge).where(TopicEdge.from_topic_id == parent.id,
                                                  TopicEdge.kind == "part_of")).all():
        session.delete(e)
    session.commit()

cached = service.progress(USER)
forget(a_async.id)
check("cached for a minute", service.progress(USER) == cached)
service.invalidate(USER)
check("…and recomputed after invalidate",
      service.progress(USER)[async_t.id] != cached[async_t.id])
set_state(a_async.id, stability=10, days_ago=0)
service.invalidate(USER)

# ------------------------------------------------------------------------ the HTTP API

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

body = http.get("/api/graph").json()
node = {n["id"]: n for n in body["nodes"]}
check("GET /api/graph: every topic with its progress",
      len(node) == 4 and node[async_t.id]["progress"] is not None)
check("…and its own live cards, without its subtopics'", all(
    n["cards"] == len([c for c in cards.for_topic(USER, t) if c.kind in ("atomic", "list")
                       and not c.archived]) for t, n in node.items())
      and node[async_t.id]["cards"] > 0, str({t: n["cards"] for t, n in node.items()}))
kinds = {(e["kind"], frozenset({e["from"], e["to"]})): e for e in body["edges"]}
check("…part_of edges always",
      ("part_of", frozenset({async_t.id, parent.id})) in kinds)
check("…the strong edge with its bridge count",
      kinds[("related", frozenset({async_t.id, universal.id}))]["bridges"] == 1)
strong_only = http.get("/api/graph", params={"min_weight": 0.6}).json()
check("…related edges below the cut are left out",
      [e["kind"] for e in strong_only["edges"] if e["kind"] == "related"] == ["related"]
      and strong_only["min_weight"] == 0.6)

page = http.get(f"/api/topics/{universal.id}").json()
rel = {r["topic_id"]: r for r in page["related"]}
check("topic page: related topics with weight and bridges",
      async_t.id in rel and rel[async_t.id]["bridges"][0]["card_id"] == bridge.id
      and rel[async_t.id]["bridges"][0]["unlocked"])
check("topic page: progress", page["progress"]["facts"] >= 1)
check("topic list: progress",
      any(t["progress"] is not None for t in http.get("/api/topics").json()["topics"]))
listed = {t["id"]: t for t in http.get("/api/topics").json()["topics"]}
check("a parent's facts_total counts its subtopics' facts too",
      listed[parent.id]["facts"] == 1 and listed[parent.id]["facts_total"] == 4
      and listed[async_t.id]["facts_total"] == listed[async_t.id]["facts"] == 3,
      str({k: (v["facts"], v["facts_total"]) for k, v in listed.items()}))

nxt = http.post("/api/study/next", json={"topic_id": universal.id}).json()
check("the study screen names both topics of a bridge",
      nxt["card"]["id"] == bridge.id and nxt["card"]["kind"] == "bridge"
      and {t["id"] for t in nxt["card"]["bridge"]["topics"]} == {async_t.id, universal.id},
      str(nxt)[:300])

act = http.get("/api/activity", params={"period": "month", "tz_offset_minutes": 420})
check("GET /api/activity: thirty days, calendar, focus", act.status_code == 200
      and len(act.json()["buckets"]) == 30 and len(act.json()["calendar"]) == 84
      and "weakest_topic" in act.json(), act.text[:200])
check("…an unknown period → 400", http.get("/api/activity", params={"period": "x"}).status_code == 400)

print()
print("the map's timeline")
with Session(engine) as session:
    for row in session.exec(select(Progress)).all():
        session.delete(row)
    session.commit()
service.invalidate(USER)
check("empty while nothing is learnt", service.history(USER) == {
    "times": [], "topics": {}, "added": [], "seconds": 0.0})
THEN = datetime.fromtimestamp(NOW, tz=timezone.utc) - timedelta(days=30)
# Two topics made before the first answer, the parent after its subtopic; the rest just now.
with Session(engine) as session:
    for topic, days in ((async_t, 5), (parent, -3), (universal, -40)):
        row = session.get(Topic, topic.id)
        row.created_at = THEN.timestamp() - days * 86400
        session.add(row)
    session.commit()
for days, card, rating in ((0, a_async, 4), (10, a_uni, 4), (20, a_uni, 1), (29, a_async, 3)):
    store.record(USER, card.id, rating, now=THEN + timedelta(days=days))
hist = http.get("/api/graph/history").json()
lines = hist["topics"]
live = {n["id"]: n["progress"] for n in http.get("/api/graph").json()["nodes"]}
check("one value per moment, from the first topic added to now",
      len(hist["times"]) == FRAMES + 1
      and hist["times"][0] == round(THEN.timestamp() - 5 * 86400, 3)
      and all(len(v) == FRAMES + 1 for v in lines.values()), str(hist["times"][:2]))
check("dark at the start", all(v[0] == 0 for v in lines.values()))
check("ends as the map is now",
      all(abs(v[-1] / 100 - live[t]) <= 0.006 for t, v in lines.items()), f"{lines} {live}")
first_lit = {t: next(i for i, x in enumerate(v) if x) for t, v in lines.items()}
check("in the order they were learnt, a parent with its subtopic",
      set(lines) == {async_t.id, parent.id, universal.id}
      and first_lit[async_t.id] == first_lit[parent.id] < first_lit[universal.id],
      str(first_lit))
came = {t: b["from"] for b in hist["added"] for t in b["topics"]}
check("every topic is added once", sorted(t for b in hist["added"] for t in b["topics"]) == sorted(live))
check("a parent comes with its first subtopic, not when it was made itself",
      came[async_t.id] == came[parent.id] == 0, str(hist["added"]))
check("a topic is on the map before it lights up, whenever it was made",
      all(came[t] * FRAMES <= i for t, i in first_lit.items()), f"{came} {first_lit}")
check("a failed card goes dark again", lines[universal.id][-1] == 0)
stars = [{"id": t, "x": i * 100.0, "y": i * 50.0, "big": i == 0} for i, t in enumerate(live)]
stars[1] |= {"x": 0.0, "y": 0.0, "r": 40.0, "a": 1.0, "t": 30.0, "spin": -1}      # goes round the first
video = http.post("/api/graph/video", json={"stars": stars})
check("the video is an MP4", video.status_code == 200
      and video.headers["content-type"] == "video/mp4" and video.content[4:8] == b"ftyp")
check("…a position that is no number → 422", http.post(
    "/api/graph/video", json={"stars": [{"id": "a", "x": "nan", "y": 0}]}).status_code == 422)

print()
print("what a rating will change, told ahead (Р66)")
service.invalidate(USER)
with Session(engine) as session:
    cards = list(session.exec(select(Card.id).where(
        Card.user_id == USER, Card.archived == False)).all())  # noqa: E712
wrong, checked = [], 0
for name, rating in (("again", 1), ("good", 3), ("hard", 2), ("good", 3), ("easy", 4), ("again", 1)):
    for card_id in cards:
        snap = store.snapshot(USER, card_id)
        told = service.after(USER, card_id, snap["states"])[name]
        before = service.progress(USER)
        store.record(USER, card_id, rating)
        checked += bool(told)
        if {**before, **told} != service.progress(USER) \
                or store.schedules(USER)[card_id]["state"] != snap["states"][name]:
            wrong.append((card_id, name))
check("every topic's progress and the card's state come true, whatever the rating",
      checked >= 12 and not wrong, f"{checked} {wrong}")
body = http.get("/api/topics").json()
check("the cards that come due within a day, soonest first, with their topics",
      body["upcoming"] and body["upcoming"] == sorted(body["upcoming"], key=lambda r: r["due"])
      and {r["id"] for r in body["upcoming"]} <= set(cards)
      and all(body["now"] < r["due"] <= body["now"] + 86400 and r["topics"]
              for r in body["upcoming"]), str(body["upcoming"]))
with Session(engine) as session:
    row = session.get(Progress, a_async.id)
    row.due = time.time() - 60
    session.add(row)
    session.commit()
told = http.post("/api/study/next", json={"topic_id": async_t.id}).json()["card"]
check("study/next brings it with the card",
      set(told["after"]) == {"again", "hard", "good", "easy"}
      and set(told["after"]["good"]) == {"state", "due_in", "topics"}
      and async_t.id in told["after"]["good"]["topics"], str(told.get("after"))[:300])

print()
if failures:
    print(f"{len(failures)} FAILED:")
    for f in failures:
        print(f"  - {f}")
    sys.exit(1)
print("all graph checks passed")
