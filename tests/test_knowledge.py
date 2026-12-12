"""Checks for the knowledge layer on PostgreSQL: `python tests/test_knowledge.py`.

Same contract as the other database suites: targets ``TEST_DATABASE_URL`` (default a
local ``qt_test`` database), the name must contain "test" so the destructive reset can
never hit a real database, and if no server is reachable the suite SKIPS (exit 0).

What is actually being proved here, beyond CRUD:

- **owner isolation** — every repository takes ``user_id`` first, and another user's
  rows must be invisible, not merely unlisted;
- **reuse** — the same topic or fact arriving twice must not duplicate, and a fact
  reused across topics must gain the membership, because that overlap is the signal
  the topic graph is later built from;
- **cycle safety** — ``part_of`` is author-supplied, so the walk is fed an actual
  cycle and must still terminate;
- **cascades** — deleting a topic or a card must take the rows that only make sense
  with it, since those are real foreign keys now — the checklist and its grade log
  included (Р30), because neither can be rendered without the card;
- **the new columns on the old tables** default the way the migration promised.
"""

from __future__ import annotations

import getpass
import math
import os
import sys
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import psycopg  # noqa: E402
from sqlmodel import Session, select  # noqa: E402

from gitbook.knowledge import CardPoint, Fact, FactTopic, Passage, PointEvent  # noqa: E402
from gitbook.knowledge_store import (  # noqa: E402
    FactRepository,
    GraphRepository,
    PassageRepository,
    SourceRepository,
    TopicRepository,
)
from gitbook.migrate import upgrade_to_head  # noqa: E402
from gitbook.models import Card, Review, make_engine  # noqa: E402

URL = os.environ.get(
    "TEST_DATABASE_URL", f"postgresql://{getpass.getuser()}@127.0.0.1:5432/qt_test"
)
DBNAME = URL.rsplit("/", 1)[-1].split("?")[0]

if "test" not in DBNAME.lower():
    print(f"SKIP: database '{DBNAME}' is not a test database (name must contain 'test').")
    sys.exit(0)


def ensure_database() -> bool:
    try:
        psycopg.connect(URL).close()
        return True
    except psycopg.OperationalError:
        pass
    try:
        with psycopg.connect(URL.rsplit("/", 1)[0] + "/postgres", autocommit=True) as admin:
            admin.execute(f'CREATE DATABASE "{DBNAME}"')
        return True
    except Exception as error:
        print(f"SKIP: PostgreSQL unavailable ({type(error).__name__}: {str(error)[:80]})")
        return False


if not ensure_database():
    sys.exit(0)

with psycopg.connect(URL, autocommit=True) as conn:
    conn.execute("DROP SCHEMA public CASCADE")
    conn.execute("CREATE SCHEMA public")
upgrade_to_head(URL)

USER = "user-test"
OTHER = "user-other"

engine = make_engine(URL)
sources = SourceRepository(engine)
topics = TopicRepository(engine)
passages = PassageRepository(engine)
facts = FactRepository(engine)
graph = GraphRepository(engine)

failures: list[str] = []


def check(label: str, condition: bool, detail: str = "") -> None:
    if condition:
        print(f"  ok   {label}")
    else:
        failures.append(f"{label} {detail}".strip())
        print(f"  FAIL {label} {detail}")


def vec(angle_degrees: float) -> list[float]:
    """A unit 384-vector at a known angle, so cosine similarity is exactly cos(a−b).

    Lets the similarity assertions below state a number instead of hoping an embedding
    model puts two sentences near each other.
    """
    a = math.radians(angle_degrees)
    return [math.cos(a), math.sin(a)] + [0.0] * 382


print(f"target: {DBNAME}")

print("sources")
src = sources.create(USER, kind="text", title="Асинхронность", text="asyncio ...")
check("source round-trips", sources.get(USER, src.id) is not None)
check("another owner cannot read it", sources.get(OTHER, src.id) is None)
check("list is scoped to the owner", [s.id for s in sources.list(USER)] == [src.id])
check("another owner's list is empty", sources.list(OTHER) == [])

print("topics")
t_async = topics.create(USER, title="asyncio", scope="событийный цикл и корутины",
                        embedding=vec(0), source_id=src.id)
t_threads = topics.create(USER, title="Потоки", scope="threading и GIL",
                          embedding=vec(90))
check("topic round-trips", topics.get(USER, t_async.id).title == "asyncio")
check("another owner cannot read it", topics.get(OTHER, t_async.id) is None)
check("title lookup ignores case and spaces", topics.by_title(USER, "  ASYNCIO ") is not None)
check("title lookup is scoped to the owner", topics.by_title(OTHER, "asyncio") is None)
check("list is ordered and scoped",
      [t.id for t in topics.list(USER)] == [t_async.id, t_threads.id])

print("similarity search")
near = topics.find_similar(USER, vec(5), limit=5)
check("nearest topic comes first", near and near[0][0].id == t_async.id)
check("similarity is cos of the angle (5° → ≈0.996)",
      near and abs(near[0][1] - math.cos(math.radians(5))) < 1e-6,
      f"{near[0][1] if near else None}")
check("min_similarity drops the far one",
      [t.id for t, _ in topics.find_similar(USER, vec(5), min_similarity=0.9)]
      == [t_async.id])
check("search does not cross owners", topics.find_similar(OTHER, vec(5)) == [])

print("topic reuse")
same, created = topics.reuse_or_create(USER, title="asyncio")
check("same title reuses the topic", not created and same.id == t_async.id)
same2, created2 = topics.reuse_or_create(USER, title="Асинхронный Python",
                                         embedding=vec(2))
check("a near-identical embedding reuses it too", not created2 and same2.id == t_async.id)
fresh, created3 = topics.reuse_or_create(USER, title="Дескрипторы", embedding=vec(45))
check("a distant embedding makes a new topic", created3 and fresh.id != t_async.id)

print("passages")
rows = passages.bulk_create(USER, t_async.id, ["цикл событий", "корутины", "задачи"],
                            source_id=src.id)
check("bulk create keeps the order",
      [p.text for p in passages.list_for_topic(USER, t_async.id)]
      == ["цикл событий", "корутины", "задачи"])
check("passages are scoped to the owner", passages.list_for_topic(OTHER, t_async.id) == [])

print("facts")
f_loop = facts.create(USER, statement="Событийный цикл выполняет корутины в одном потоке",
                      topic_ids=[t_async.id], passage_id=rows[0].id, embedding=vec(0))
facts.create(USER, statement="asyncio.sleep не блокирует поток",
             topic_ids=[t_async.id], importance="detail")
check("facts list for their topic",
      len(facts.list_for_topic(USER, t_async.id)) == 2)
check("core facts can be counted apart from details",
      facts.count_for_topic(USER, t_async.id, importance="core") == 1,
      str(facts.count_for_topic(USER, t_async.id, importance="core")))
check("another owner sees no facts", facts.list_for_topic(OTHER, t_async.id) == [])

print("fact reuse is what records an overlap")
reused, created4 = facts.reuse_or_create(
    USER, statement="Цикл событий выполняет корутины в одном потоке",
    topic_ids=[t_threads.id], embedding=vec(1))
check("a near-identical statement is the same fact", not created4 and reused.id == f_loop.id)
check("and it now belongs to both topics",
      sorted(facts.topic_ids_of(f_loop.id)) == sorted([t_async.id, t_threads.id]))
check("attaching a membership twice adds nothing",
      facts.attach_topics(f_loop.id, [t_threads.id]) == 0)

print("graph")
edge = graph.upsert_edge(USER, from_topic_id=t_async.id, to_topic_id=t_threads.id,
                         kind="related", weight=0.4, signals={"shared_facts": 1})
again = graph.upsert_edge(USER, from_topic_id=t_async.id, to_topic_id=t_threads.id,
                          kind="related", weight=0.7, signals={"shared_facts": 2})
check("re-running the analysis updates the edge instead of duplicating it",
      len(graph.all_edges(USER, kind="related")) == 1)
check("the weight is the new one", abs(again.weight - 0.7) < 1e-6, str(again.weight))
check("the signals are the new ones", again.signals == {"shared_facts": 2})
check("the edge keeps its identity across the update", again.id == edge.id)
try:
    graph.upsert_edge(USER, from_topic_id=t_async.id, to_topic_id=t_async.id)
    check("a self-edge is refused", False)
except ValueError:
    check("a self-edge is refused", True)
check("min_weight filters", graph.all_edges(USER, min_weight=0.9) == [])
check("edges are scoped to the owner", graph.all_edges(OTHER) == [])
check("shared facts are counted per other topic",
      graph.shared_fact_counts(USER, t_async.id) == {t_threads.id: 1},
      str(graph.shared_fact_counts(USER, t_async.id)))

print("nesting and cycles")
child = topics.create(USER, title="Корутины", embedding=vec(10))
grandchild = topics.create(USER, title="async for", embedding=vec(11))
graph.upsert_edge(USER, from_topic_id=child.id, to_topic_id=t_async.id, kind="part_of",
                  weight=1.0)
graph.upsert_edge(USER, from_topic_id=grandchild.id, to_topic_id=child.id,
                  kind="part_of", weight=1.0)
check("parents are the topics it is part of", graph.parents(USER, child.id) == [t_async.id])
check("children are read the other way", graph.children(USER, t_async.id) == [child.id])
check("descendants go all the way down, nearest first",
      graph.descendants(USER, t_async.id) == [child.id, grandchild.id],
      str(graph.descendants(USER, t_async.id)))
# A cycle the owner (or the AI) could plausibly create: the grandchild also claims the
# top topic as its child. A walk without a visited set would never return.
graph.upsert_edge(USER, from_topic_id=t_async.id, to_topic_id=grandchild.id,
                  kind="part_of", weight=1.0)
walked = graph.descendants(USER, t_async.id)
check("a cycle terminates and lists each topic once",
      sorted(walked) == sorted([child.id, grandchild.id]), str(walked))

print("new columns on the tables that already held data")
with Session(engine) as session:
    card = Card(id=uuid.uuid4().hex, user_id=USER, theme="asyncio",
                created_at=time.time(), updated_at=time.time())
    session.add(card)
    session.add(Review(user_id=USER, question_id=card.id, rating=3,
                       reviewed_at=time.time()))
    session.commit()
    card_id = card.id
    stored = session.get(Card, card_id)
    check("a card without a kind is 'legacy'", stored.kind == "legacy", stored.kind)
    check("a card starts unarchived", stored.archived is False)
    check("a card starts with no topic, fact or edge",
          (stored.topic_id, stored.fact_id, stored.edge_id) == (None, None, None))
    review = session.exec(select(Review).where(Review.question_id == card_id)).one()
    check("a grade is 'direct' unless said otherwise", review.source == "direct",
          review.source)

print("checklist points hang off the card")
with Session(engine) as session:
    point = CardPoint(id=uuid.uuid4().hex, card_id=card_id, fact_id=f_loop.id,
                      label="Цикл событий — один поток", position=0.0)
    session.add(point)
    session.add(PointEvent(user_id=USER, card_id=card_id, point_id=point.id,
                           outcome="no_structure", probe_passed=True,
                           created_at=time.time()))
    session.commit()
    point_id = point.id
with Session(engine) as session:
    session.delete(session.get(Card, card_id))
    session.commit()
check("deleting a card takes its checklist with it",
      Session(engine).get(CardPoint, point_id) is None)
with Session(engine) as session:
    kept = session.exec(select(PointEvent).where(PointEvent.card_id == card_id)).all()
check("and its grade log, which cannot be read without it (Р30)", kept == [])

print("cascades inside the knowledge layer")
check("the topic has passages and facts before deletion",
      passages.list_for_topic(USER, t_async.id) != [])
check("delete reports success", topics.delete(USER, t_async.id) is True)
check("another owner cannot delete", topics.delete(OTHER, t_threads.id) is False)
with Session(engine) as session:
    left_passages = session.exec(
        select(Passage).where(Passage.topic_id == t_async.id)).all()
    left_memberships = session.exec(
        select(FactTopic).where(FactTopic.topic_id == t_async.id)).all()
    # The shared fact itself must survive: it still belongs to the other topic.
    shared = session.get(Fact, f_loop.id)
check("its passages are gone", left_passages == [])
check("its fact memberships are gone", left_memberships == [])
check("a fact shared with another topic survives", shared is not None)
check("and so do the edges' endpoints check out",
      all(e.from_topic_id != t_async.id and e.to_topic_id != t_async.id
          for e in graph.all_edges(USER)))

print()
if failures:
    print(f"{len(failures)} check(s) failed")
    sys.exit(1)
print("all knowledge-layer checks passed")
