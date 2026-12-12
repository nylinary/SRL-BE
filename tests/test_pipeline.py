"""Pipeline checks against a stub provider: `python tests/test_pipeline.py`.

Needs Postgres (targets a *_test database, else SKIPs). No network and no model: a stub
provider returns canned answers per role, so what is under test is the pipeline's
*mechanics* — the part that must be right before a real run's output is worth judging:

- the chain source → topics → passages → facts → cards → synthesis actually lands in the
  database, with `kind`, `fact_id` and `topic_id` set and checklist points bound to core
  facts;
- `parent` in a plan becomes a `part_of` edge, not a column;
- **a second run changes nothing** — resumability comes from the data, so every step must
  recognise its own output;
- **a stop is not a failure** — when the provider withholds one role's answer, the run
  reports what it waits for, leaves downstream work undone, and finishes it on the next
  pass without redoing what was done;
- deduplication: the same statement in two passages is one fact in both topics;
- the critic's three outcomes: passed, reworded, archived (never deleted).

Output quality is not testable here — that is what stage 2's real handoff run is for.
"""

from __future__ import annotations

import getpass
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import psycopg  # noqa: E402
from sqlmodel import Session, select  # noqa: E402

from ai import AnswerPending, HashEmbedder  # noqa: E402
from content import CardRepository, doc_to_markdown  # noqa: E402
from gitbook.knowledge import CardPoint  # noqa: E402
from gitbook.knowledge_store import (  # noqa: E402
    FactRepository,
    GraphRepository,
    JobRepository,
    PassageRepository,
    SourceRepository,
    TopicRepository,
)
from gitbook.migrate import upgrade_to_head  # noqa: E402
from gitbook.models import Card, make_engine  # noqa: E402
from pipeline.steps import Context, ingest_text, run_source  # noqa: E402

URL = os.environ.get(
    "TEST_DATABASE_URL", f"postgresql://{getpass.getuser()}@127.0.0.1:5432/qt_test"
)
DBNAME = URL.rsplit("/", 1)[-1].split("?")[0]
if "test" not in DBNAME.lower():
    print(f"SKIP: database '{DBNAME}' is not a test database.")
    sys.exit(0)
try:
    psycopg.connect(URL).close()
except Exception as error:
    print(f"SKIP: PostgreSQL unavailable ({type(error).__name__}: {str(error)[:80]})")
    sys.exit(0)

with psycopg.connect(URL, autocommit=True) as conn:
    conn.execute("DROP SCHEMA public CASCADE")
    conn.execute("CREATE SCHEMA public")
upgrade_to_head(URL)

USER = "user-test"
engine = make_engine(URL)

failures: list[str] = []


def check(label: str, condition: bool, detail: str = "") -> None:
    if condition:
        print(f"  ok   {label}")
    else:
        failures.append(f"{label} {detail}".strip())
        print(f"  FAIL {label} {detail}")


# --------------------------------------------------------------- the stub provider

# One shared statement, so deduplication has something to find: it is extracted from
# both passages, and must end up as a single fact belonging to both topics.
SHARED = "Декоратор возвращает новую функцию"

ANSWERS = {
    "plan": {
        "language": "ru",
        "topics": [
            {"title": "Декораторы", "scope": "Что такое декоратор и как работает.",
             "expected_facts": 4, "parent": None},
            {"title": "Асинхронные декораторы", "scope": "Декораторы для корутин.",
             "expected_facts": 2, "parent": "Декораторы"},
        ],
        "dropped": "приветствие автора",
    },
    "split": {
        "passages": [
            {"heading": "Основа", "text": "Декоратор принимает функцию и возвращает новую."},
            {"heading": "Применение", "text": "Декоратор добавляет действия до и после."},
        ],
        "dropped": "",
    },
    "facts": {
        "facts": [
            {"statement": SHARED, "importance": "core"},
            {"statement": "Декоратор применяется через синтаксис @", "importance": "detail"},
        ],
    },
    "cards": {
        "cards": [
            {"fact_index": 0, "question": "Что возвращает декоратор?",
             "answer": "Новую функцию"},
            {"fact_index": 1, "question": "Каким синтаксисом применяется декоратор?",
             "answer": "`@`"},
        ],
    },
    "synthesis": {
        "question": "Расскажи, что такое декоратор и как он работает",
        "answer": "## Определение\nФункция, возвращающая функцию.",
        "points": [{"fact_index": 0, "label": "что возвращает декоратор"}],
    },
    # One card passes, one is reworded. The archived case is exercised separately.
    "critic": {
        "verdicts": [
            {"card_index": 0, "ok": True, "problems": [],
             "fixed_question": "", "fixed_answer": ""},
            {"card_index": 1, "ok": False, "problems": ["hint-in-question"],
             "fixed_question": "Как декоратор применяется к функции?",
             "fixed_answer": "Через `@`"},
        ],
    },
    "judge": {"same": True, "reason": "одно и то же утверждение"},
}


class StubProvider:
    """Canned answers per role, with the three knobs the tests need.

    ``withhold`` makes a role behave as "written out, not answered yet" — how the
    handoff provider behaves. ``overrides`` replaces a role's answer for the whole run.
    ``queues`` gives a different answer to each successive call of a role, which is the
    only way to make two passages yield different facts.
    """

    name = "stub"
    configured = True

    def __init__(self, *, withhold: set[str] | None = None,
                 overrides: dict | None = None,
                 queues: dict | None = None) -> None:
        self.withhold = withhold or set()
        self.overrides = overrides or {}
        self.queues = {role: list(items) for role, items in (queues or {}).items()}
        self.calls: list[str] = []
        self.usage: list[dict] = []

    def model_for(self, role: str) -> str:
        return f"stub:{role}"

    def ask(self, role, schema, instruction, *, source=None, system=None,
            effort=None, max_tokens=16000):
        self.calls.append(role)
        if role in self.withhold:
            raise AnswerPending(Path(f"/tmp/stub-{role}.md"), role)
        queue = self.queues.get(role)
        if queue:
            payload = queue.pop(0)
        else:
            payload = self.overrides.get(role, ANSWERS[role])
        self.usage.append({"role": role, "model": self.model_for(role),
                           "input_tokens": 10, "output_tokens": 5, "usd": 0.0})
        return schema.model_validate(payload)

    def cost_report(self):
        return list(self.usage)


class AngleEmbedder:
    """Maps known texts to known angles, so a similarity can be *chosen*.

    The hash embedder is deterministic but has no semantics: identical strings collide
    at 1.0 and everything else is far apart, which exercises only the easy half of
    deduplication. Here cosine similarity is exactly cos(a−b), so a pair can be placed
    inside the grey band where the LLM judge is supposed to be asked.
    """

    def __init__(self, angles: dict[str, float]) -> None:
        self.angles = angles

    def embed(self, texts: list[str]) -> list[list[float]]:
        import hashlib
        import math

        out = []
        for text in texts:
            if text in self.angles:
                a = math.radians(self.angles[text])
                out.append([math.cos(a), math.sin(a)] + [0.0] * 382)
                continue
            # Anything not named gets its own dimension: orthogonal to the plane above
            # and to the other unnamed texts, so similarity is 0 and the pair under
            # test is the only one in the grey band. Hashed with sha256, not hash(),
            # which is salted per process and would make this test flaky.
            digest = hashlib.sha256(text.encode("utf-8")).digest()
            slot = 2 + int.from_bytes(digest[:4], "big") % 382
            vector = [0.0] * 384
            vector[slot] = 1.0
            out.append(vector)
        return out


def make_context(provider, embedder=None) -> Context:
    return Context(
        user_id=USER, llm=provider, embedder=embedder or HashEmbedder(), engine=engine,
        sources=SourceRepository(engine), topics=TopicRepository(engine),
        passages=PassageRepository(engine), facts=FactRepository(engine),
        graph=GraphRepository(engine), jobs=JobRepository(engine),
        cards=CardRepository(engine),
    )


MATERIAL = "Декоратор принимает функцию и возвращает новую. Применяется через @."

print(f"target: {DBNAME}")

print("a run that stops part-way")
withheld = StubProvider(withhold={"facts"})
ctx = make_context(withheld)
source = ingest_text(ctx, "Что такое декоратор?", MATERIAL)
run = run_source(ctx, source)
# Two topics, two passages each: one pass must produce all four requests, not stop at
# the first. That is what makes a handoff run take rounds, not fifty invocations.
check("the run reports every request it waits for", run.waiting == 4, str(run.waiting))
check("it asked once per passage, not once in total",
      withheld.calls.count("facts") == 4, str(withheld.calls))
check("the plan and the split still happened",
      {"plan", "reuse", "split"} <= set(run.done), str(sorted(set(run.done))))
check("passages are in the database",
      len(ctx.passages.list_for_topic(USER, ctx.topics.list(USER)[0].id)) == 2)
check("no cards were written downstream of the gap",
      ctx.cards.count(USER) == 0)
jobs = JobRepository(engine).summary(USER)
check("the waiting steps are recorded as waiting",
      jobs.get("facts", {}).get("waiting") == 4, str(jobs.get("facts")))

print("the same run, once the answer exists")
provider = StubProvider()
ctx = make_context(provider)
run = run_source(ctx, source)
check("nothing is waiting now", run.waiting == 0, str(run.pending))
check("no step failed", run.errors == [], str(run.errors))
check("the plan was not asked again — it is parked on the source",
      "plan" not in provider.calls, str(provider.calls))
check("the split was not asked again", "split" not in provider.calls)

print("what landed in the database")
topics = ctx.topics.list(USER)
check("both topics exist", len(topics) == 2, str([t.title for t in topics]))
parent = next(t for t in topics if t.title == "Декораторы")
child = next(t for t in topics if t.title == "Асинхронные декораторы")
check("the plan's parent became a part_of edge",
      ctx.graph.parents(USER, child.id) == [parent.id])
check("the topic's scope was stored", parent.scope.startswith("Что такое декоратор"))
check("the source language was stored", parent.language == "ru")

facts = ctx.facts.list_for_topic(USER, parent.id)
check("facts were extracted", len(facts) == 2, str([f.statement for f in facts]))
check("one is core, the other a detail",
      sorted(f.importance for f in facts) == ["core", "detail"])

print("deduplication, cheap tier: identical statements")
# Both passages state the same two things, and both topics were split the same way, so
# four drafts of each statement arrive. One fact must come out of that.
shared = [f for f in facts if f.statement == SHARED]
check("a statement repeated four times is one fact", len(shared) == 1, str(len(shared)))
check("and it belongs to both topics",
      sorted(ctx.facts.topic_ids_of(shared[0].id)) == sorted([parent.id, child.id]),
      str(ctx.facts.topic_ids_of(shared[0].id)))
check("the judge was NOT asked — the embedder settled it",
      "judge" not in provider.calls, str(provider.calls))

print("cards")
atoms = ctx.cards.for_topic(USER, parent.id, kind="atomic")
check("atomic cards were written", len(atoms) >= 2, str(len(atoms)))
check("each is bound to a fact", all(c.fact_id for c in atoms))
check("each is bound to its topic", all(c.topic_id == parent.id for c in atoms))
check("none is a legacy card", all(c.kind == "atomic" for c in atoms))
check("the critic's rewording was applied",
      any("Как декоратор применяется" in doc_to_markdown(c.question) for c in atoms),
      str([doc_to_markdown(c.question) for c in atoms]))

print("synthesis card and its checklist")
synthesis = ctx.cards.for_topic(USER, parent.id, kind="synthesis")
check("exactly one synthesis card per topic", len(synthesis) == 1)
with Session(engine) as session:
    points = session.exec(
        select(CardPoint).where(CardPoint.card_id == synthesis[0].id)).all()
check("it has checklist points", len(points) == 1, str(len(points)))
check("the point is bound to a core fact", points[0].fact_id == shared[0].id)
check("the point's label is not the answer", points[0].label == "что возвращает декоратор")

print("a second full run changes nothing")
before = (ctx.cards.count(USER), len(ctx.facts.list_for_topic(USER, parent.id)),
          len(ctx.passages.list_for_topic(USER, parent.id)), len(points))
again = StubProvider()
ctx = make_context(again)
run = run_source(ctx, source)
with Session(engine) as session:
    points_after = session.exec(
        select(CardPoint).where(CardPoint.card_id == synthesis[0].id)).all()
after = (ctx.cards.count(USER), len(ctx.facts.list_for_topic(USER, parent.id)),
         len(ctx.passages.list_for_topic(USER, parent.id)), len(points_after))
check("counts are identical", before == after, f"{before} → {after}")
check("and no step was asked again except the free ones",
      not {"plan", "split", "facts", "cards", "synthesis"} & set(again.calls),
      str(again.calls))

print("deduplication, expensive tier: the grey band")
# Two wordings of one fact, placed 30° apart: above the "different" threshold, below the
# "same" one. This is the only band where the judge is worth its cost.
VARIANT = "Декоратор отдаёт новую обёрнутую функцию"
grey = StubProvider(
    overrides={"plan": {
        "language": "ru",
        "topics": [{"title": "Замыкания", "scope": "Замыкания и обёртки.",
                    "expected_facts": 2, "parent": None}],
        "dropped": "",
    }},
    queues={"facts": [
        {"facts": [{"statement": SHARED, "importance": "core"}]},
        {"facts": [{"statement": VARIANT, "importance": "core"}]},
    ]},
)
ctx = make_context(grey, AngleEmbedder({SHARED: 0.0, VARIANT: 30.0}))
grey_source = ingest_text(ctx, "Замыкания", MATERIAL)
run_source(ctx, grey_source)
closures = next(t for t in ctx.topics.list(USER) if t.title == "Замыкания")
check("the judge was asked about the grey band", "judge" in grey.calls, str(grey.calls))
check("and its 'same' verdict merged the two wordings",
      len(ctx.facts.list_for_topic(USER, closures.id)) == 1,
      str([f.statement for f in ctx.facts.list_for_topic(USER, closures.id)]))

print("the same band, when the judge says they differ")
apart = StubProvider(
    overrides={
        "plan": {"language": "ru",
                 "topics": [{"title": "Корутины", "scope": "Корутины.",
                             "expected_facts": 2, "parent": None}],
                 "dropped": ""},
        "judge": {"same": False, "reason": "разные утверждения"},
    },
    queues={"facts": [
        {"facts": [{"statement": "Корутина приостанавливается на await",
                    "importance": "core"}]},
        {"facts": [{"statement": "Корутина возобновляется циклом событий",
                    "importance": "core"}]},
    ]},
)
ctx = make_context(apart, AngleEmbedder({
    "Корутина приостанавливается на await": 0.0,
    "Корутина возобновляется циклом событий": 30.0,
}))
apart_source = ingest_text(ctx, "Корутины", MATERIAL)
run_source(ctx, apart_source)
coroutines = next(t for t in ctx.topics.list(USER) if t.title == "Корутины")
check("a 'different' verdict keeps both facts",
      len(ctx.facts.list_for_topic(USER, coroutines.id)) == 2,
      str([f.statement for f in ctx.facts.list_for_topic(USER, coroutines.id)]))

print("the critic archives what it cannot fix")
unfixable = StubProvider(
    overrides={
        "plan": {"language": "ru",
                 "topics": [{"title": "Менеджеры контекста",
                             "scope": "with и __enter__.", "expected_facts": 2,
                             "parent": None}],
                 "dropped": ""},
        "split": {"passages": [{"heading": "Протокол",
                                "text": "__enter__ и __exit__ образуют протокол."}],
                  "dropped": ""},
        "facts": {"facts": [
            {"statement": "__enter__ вызывается при входе в with", "importance": "core"},
            {"statement": "__exit__ вызывается при выходе из with", "importance": "core"},
        ]},
        "critic": {"verdicts": [
            {"card_index": 0, "ok": False, "problems": ["unsupported"],
             "fixed_question": "", "fixed_answer": ""},
            {"card_index": 1, "ok": True, "problems": [],
             "fixed_question": "", "fixed_answer": ""},
        ]},
    },
)
ctx = make_context(unfixable)
fresh = ingest_text(ctx, "Менеджеры контекста", "__enter__ и __exit__.")
run_source(ctx, fresh)
managers = next(t for t in ctx.topics.list(USER) if t.title == "Менеджеры контекста")
cards_here = ctx.cards.for_topic(USER, managers.id, kind="atomic")
archived = [c for c in cards_here if c.archived]
check("an unfixable card is archived", len(archived) == 1,
      str([(doc_to_markdown(c.question), c.archived) for c in cards_here]))
with Session(engine) as session:
    check("and not deleted — its history would go with it",
          session.get(Card, archived[0].id) is not None)
check("the card the critic passed is untouched",
      len([c for c in cards_here if not c.archived]) == 1)

print("the critic does not re-judge a passage it already judged")
before_calls = list(unfixable.calls)
run_source(ctx, fresh)
check("a second pass asks the critic nothing",
      unfixable.calls.count("critic") == before_calls.count("critic"),
      str(unfixable.calls))
check("and does not un-archive or re-archive anything",
      len([c for c in ctx.cards.for_topic(USER, managers.id, kind="atomic")
           if c.archived]) == 1)

print("the run log")
summary = JobRepository(engine).summary(USER)
check("every step appears in the log",
      {"plan", "reuse", "split", "facts", "cards", "critic", "synthesis"}
      <= set(summary), str(sorted(summary)))
check("the log holds both outcomes of the facts step",
      {"waiting", "done"} <= set(summary["facts"]), str(summary["facts"]))

print()
if failures:
    print(f"{len(failures)} check(s) failed")
    for failure in failures:
        print(f"  - {failure}")
    sys.exit(1)
print("all pipeline checks passed")
