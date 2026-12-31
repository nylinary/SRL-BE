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
from pipeline.steps import (  # noqa: E402
    Context,
    dedupe_cards,
    ingest_text,
    run_source,
    split_topic,
    write_list_cards,
)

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
             "description": "Поймёшь, как обернуть функцию, не меняя её кода.",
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
    "dedupe": {"groups": []},
    "lists": {"cards": []},
    "link": {"verdicts": []},
    "bridge": {"cards": []},
}


PENDING = object()   # a queue slot that defers instead of answering


class StubProvider:
    """Canned answers per role, with the three knobs the tests need.

    ``withhold`` makes a role behave as "written out, not answered yet" — how the
    handoff provider behaves. ``overrides`` replaces a role's answer for the whole run.
    ``queues`` gives a different answer to each successive call of a role, which is the
    only way to make two passages yield different facts; the sentinel ``PENDING`` in a
    queue makes that one call defer while its siblings answer, which is how a run looks
    when one passage of a topic is still waiting.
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
            if payload is PENDING:
                raise AnswerPending(Path(f"/tmp/stub-{role}-pending.md"), role)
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

    Scenarios share one database and one owner, so every fact an earlier scenario left
    behind is a neighbour of this one's. Two scenarios using the same angle would collide
    at similarity 1.0 and merge silently; ``plane`` gives a scenario its own pair of
    dimensions, orthogonal to the others, so its angles mean only what it says they mean.
    """

    PLANES = 4

    def __init__(self, angles: dict[str, float], plane: int = 0) -> None:
        assert 0 <= plane < self.PLANES
        self.angles = angles
        self.axes = (2 * plane, 2 * plane + 1)

    def embed(self, texts: list[str]) -> list[list[float]]:
        import hashlib
        import math

        reserved = 2 * self.PLANES
        out = []
        for text in texts:
            vector = [0.0] * 384
            if text in self.angles:
                a = math.radians(self.angles[text])
                vector[self.axes[0]] = math.cos(a)
                vector[self.axes[1]] = math.sin(a)
                out.append(vector)
                continue
            # Anything not named gets its own dimension: orthogonal to every plane and to
            # the other unnamed texts, so similarity is 0 and the pair under test is the
            # only one in the grey band. Hashed with sha256, not hash(), which is salted
            # per process and would make this test flaky.
            digest = hashlib.sha256(text.encode("utf-8")).digest()
            vector[reserved + int.from_bytes(digest[:4], "big") % (384 - reserved)] = 1.0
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
check("step 9 waits for the whole material", "link" not in withheld.calls
      and "link" in run.skipped, str(run.skipped))

print("the same run, once the answer exists")
provider = StubProvider()
ctx = make_context(provider)
run = run_source(ctx, source)
check("nothing is waiting now", run.waiting == 0, str(run.pending))
check("no step failed", run.errors == [], str(run.errors))
check("the plan was not asked again — it is parked on the source",
      "plan" not in provider.calls, str(provider.calls))
check("the split was not asked again", "split" not in provider.calls)
check("step 9 ran once the material was done",
      ctx.jobs.has_done(USER, "link", "source_id", source.id))
check("…and asked nothing: the only pair is parent and subtopic, already part_of",
      "link" not in provider.calls, str(provider.calls))

print("what landed in the database")
topics = ctx.topics.list(USER)
check("both topics exist", len(topics) == 2, str([t.title for t in topics]))
parent = next(t for t in topics if t.title == "Декораторы")
child = next(t for t in topics if t.title == "Асинхронные декораторы")
check("the plan's parent became a part_of edge",
      ctx.graph.parents(USER, child.id) == [parent.id])
check("the topic's description was stored",
      parent.description == "Поймёшь, как обернуть функцию, не меняя её кода.")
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

print("every judge question of a passage is asked in one round")
# Found by the stage-2a measurement: with a real embedder the judge is reached often, and
# asking as we write would spend one round per statement — and persist the statements
# settled so far while reporting the step as waiting, so the next pass would see rows for
# the passage, return from its own guard, and silently drop the rest.
#
# Three anchors 90° apart, then three variants each 30° from one anchor and orthogonal to
# the others: every variant has exactly one grey-band neighbour, so a correct run asks
# three questions and writes nothing until all three are answered.
ANCHORS = ["Декоратор принимает функцию", "Обёртка вызывает оригинал",
           "Декоратор возвращает обёртку"]
VARIANTS = ["Декоратор получает функцию", "Обёртка зовёт исходную функцию",
            "Декоратор отдаёт обёртку"]
ANGLES = dict(zip(ANCHORS, (0.0, 90.0, 180.0)))
ANGLES.update(zip(VARIANTS, (30.0, 120.0, 210.0)))
ONE_TOPIC = {"language": "ru",
             "topics": [{"title": "Обёртки", "scope": "Обёртки и декораторы.",
                         "expected_facts": 3, "parent": None}],
             "dropped": ""}
FACT_QUEUES = [
    {"facts": [{"statement": t, "importance": "core"} for t in ANCHORS]},
    {"facts": [{"statement": t, "importance": "core"} for t in VARIANTS]},
]

held = StubProvider(withhold={"judge"}, overrides={"plan": ONE_TOPIC},
                    queues={"facts": [dict(q) for q in FACT_QUEUES]})
ctx = make_context(held, AngleEmbedder(ANGLES, plane=1))
round_source = ingest_text(ctx, "Обёртки", MATERIAL)
run = run_source(ctx, round_source)
wrappers = next(t for t in ctx.topics.list(USER) if t.title == "Обёртки")

check("all three questions were asked in the same round",
      held.calls.count("judge") == 3, str(held.calls))
check("and the step is waiting, not finished", bool(run.pending), str(run.pending))
check("nothing from the second passage was written",
      len(ctx.facts.list_for_topic(USER, wrappers.id)) == 3,
      str([f.statement for f in ctx.facts.list_for_topic(USER, wrappers.id)]))

answered = StubProvider(overrides={"plan": ONE_TOPIC,
                                   "judge": {"same": False, "reason": "иное"}},
                        queues={"facts": [dict(FACT_QUEUES[1])]})
ctx = make_context(answered, AngleEmbedder(ANGLES, plane=1))
run_source(ctx, round_source)
check("once answered, the deferred statements land",
      len(ctx.facts.list_for_topic(USER, wrappers.id)) == 6,
      str(len(ctx.facts.list_for_topic(USER, wrappers.id))))
check("and the first passage was not re-read",
      answered.calls.count("facts") == 1, str(answered.calls))

print("two statements of one passage that restate each other")
# The stored facts know nothing about a duplicate *inside* the batch being planned, so
# this pair is only caught if in-batch candidates are planned alongside the stored ones.
# Found by the second real run: the five "wraps copies __name__ / __module__ / …" facts
# are each other's nearest neighbours, not anything already in the table.
TWIN_A = "Обёртка получает имя оригинальной функции"
TWIN_B = "Имя оригинальной функции переносится на обёртку"
twins = StubProvider(
    overrides={"plan": {"language": "ru",
                        "topics": [{"title": "Имена обёрток", "scope": "Имена.",
                                    "expected_facts": 2, "parent": None}],
                        "dropped": ""},
               "judge": {"same": True, "reason": "одно и то же"}},
    queues={"facts": [
        {"facts": [{"statement": TWIN_A, "importance": "core"},
                   {"statement": TWIN_B, "importance": "core"}]},
    ]},
)
ctx = make_context(twins, AngleEmbedder({TWIN_A: 0.0, TWIN_B: 25.0}, plane=2))
twin_source = ingest_text(ctx, "Имена обёрток", MATERIAL)
run_source(ctx, twin_source)
names = next(t for t in ctx.topics.list(USER) if t.title == "Имена обёрток")
kept = ctx.facts.list_for_topic(USER, names.id)
check("the judge was asked about the pair inside the passage",
      "judge" in twins.calls, str(twins.calls))
written = [f.statement for f in kept]
check("and the second wording was not written again",
      TWIN_A in written and TWIN_B not in written, str(written))
twin_fact = next(f for f in kept if f.statement == TWIN_A)
check("the surviving fact carries a card",
      len(ctx.cards.for_facts(USER, [twin_fact.id])) >= 1)

print("a topic whose passage is still waiting gets no synthesis card")
# Found by the second run of card 1: the topic loop asked for the synthesis card as soon
# as the topic had **any** core fact, so a topic whose second passage was still waiting
# for an answer got its checklist built from half its facts — and ``write_synthesis``
# returns early for good once the card exists, so those points would never arrive.
HALF_A = "Параметр декоратора передаётся через верхний уровень вложенности"
HALF_B = "Декоратор с параметрами разворачивается в два вызова подряд"
half = StubProvider(
    overrides={"plan": {"language": "ru",
                        "topics": [{"title": "Декоратор с параметрами",
                                    "scope": "Аргументы самого декоратора.",
                                    "expected_facts": 2, "parent": None}],
                        "dropped": ""}},
    queues={"facts": [{"facts": [{"statement": HALF_A, "importance": "core"}]},
                      PENDING]},
)
ctx = make_context(half, AngleEmbedder({HALF_A: 0.0, HALF_B: 90.0}, plane=3))
half_source = ingest_text(ctx, "Декоратор с параметрами", MATERIAL)
run = run_source(ctx, half_source)
params = next(t for t in ctx.topics.list(USER) if t.title == "Декоратор с параметрами")
check("the run is waiting for the second passage", run.waiting == 1, str(run.pending))
check("the synthesis card was not asked for",
      "synthesis" not in half.calls, str(half.calls))
check("and it is reported as skipped, not done",
      "synthesis" in run.skipped and "synthesis" not in run.done, str(run.skipped))
check("so the topic has no synthesis card yet",
      ctx.cards.for_topic(USER, params.id, kind="synthesis") == [])

print("and gets one, complete, once that passage answers")
rest = StubProvider(
    queues={"facts": [{"facts": [{"statement": HALF_B, "importance": "core"}]}]},
    overrides={"synthesis": {
        "question": "Расскажи, как декоратору передают аргументы",
        "answer": "## Вложенность\nЛишний уровень.",
        "points": [{"fact_index": 0, "label": "лишний уровень вложенности"},
                   {"fact_index": 1, "label": "во что разворачивается"}],
    }},
)
ctx = make_context(rest, AngleEmbedder({HALF_A: 0.0, HALF_B: 90.0}, plane=3))
run = run_source(ctx, half_source)
check("nothing is waiting now", run.waiting == 0, str(run.pending))
synthesis = ctx.cards.for_topic(USER, params.id, kind="synthesis")
check("the synthesis card exists now", len(synthesis) == 1, str(len(synthesis)))
with Session(engine) as session:
    labels = [point.label for point in session.exec(
        select(CardPoint).where(CardPoint.card_id == synthesis[0].id)
        .order_by(CardPoint.position)).all()]
check("its checklist covers both passages, not just the first",
      len(labels) == 2, str(labels))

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

print("cards across a whole material are compared once (Р23)")
check("a finished run compared its cards", "dedupe" in again.calls or
      JobRepository(engine).has_done(USER, "dedupe", "source_id", source.id))
calls_before = list(again.calls)
run_source(make_context(again), source)
check("and does not compare them again", again.calls.count("dedupe")
      == calls_before.count("dedupe"))
check("the run that was still waiting did not compare yet", "dedupe" not in withheld.calls,
      str(withheld.calls))

# Two facts each taught by one card, the second card a duplicate across topics, and a
# checklist point on the second fact: the duplicate goes, the point must not be orphaned.
dtopic = ctx.topics.create(USER, title="Контекстные менеджеры")
dother = ctx.topics.create(USER, title="ContextDecorator")
keep_fact = ctx.facts.create(USER, statement="Экземпляр применяют со скобками",
                             topic_ids=[dtopic.id], embedding=[1.0] + [0.0] * 383)
gone_fact = ctx.facts.create(USER, statement="Класс применяют как @atomic()",
                             topic_ids=[dother.id], embedding=[0.0, 1.0] + [0.0] * 382)
keep_card = ctx.cards.create(USER, {"kind": "atomic", "topic_id": dtopic.id,
                                    "fact_id": keep_fact.id})
gone_card = ctx.cards.create(USER, {"kind": "atomic", "topic_id": dother.id,
                                    "fact_id": gone_fact.id})
dsynth = ctx.cards.create(USER, {"kind": "synthesis", "topic_id": dother.id})
with Session(engine) as session:
    session.add(CardPoint(id="dedupe-point", card_id=dsynth.id, fact_id=gone_fact.id,
                          label="форма применения"))
    session.commit()
judged = StubProvider(overrides={"dedupe": {"groups": [
    {"card_indexes": [0, 1], "keep_index": 0, "reason": "одно и то же"},
    {"card_indexes": [0, 7], "keep_index": 7, "reason": "индекс выдуман"},
]}})
counts = dedupe_cards(make_context(judged), source, [dtopic, dother])
check("the duplicate is archived, the kept card is not",
      ctx.cards.get(USER, gone_card.id).archived and not ctx.cards.get(USER, keep_card.id).archived)
check("an invented index is ignored", counts == {"groups": 1, "archived": 1, "merged_facts": 1},
      str(counts))
with Session(engine) as session:
    point = session.get(CardPoint, "dedupe-point")
check("the checklist point now stands for the kept fact, same id",
      point.fact_id == keep_fact.id)
check("the kept fact joins the dropped fact's topic",
      sorted(ctx.facts.topic_ids_of(keep_fact.id)) == sorted([dtopic.id, dother.id]))
check("the dropped fact leaves its topics and loses its vector",
      ctx.facts.topic_ids_of(gone_fact.id) == []
      and ctx.facts.get(USER, gone_fact.id).embedding is None)
check("…but stays, as the provenance of its archived card",
      ctx.cards.get(USER, gone_card.id).fact_id == gone_fact.id)

print("uncarded detail facts that form a list become one card (Р27)")
ltopic = ctx.topics.create(USER, title="functools.wraps")
lpassage = ctx.passages.create(USER, topic_id=ltopic.id, text="wraps копирует атрибуты.",
                               position=4.0)
items = [ctx.facts.create(USER, statement=f"wraps копирует {a}", topic_ids=[ltopic.id],
                          importance="detail", passage_id=lpassage.id)
         for a in ("__module__", "__qualname__", "__annotations__")]
carded = ctx.facts.create(USER, statement="wraps копирует __doc__", topic_ids=[ltopic.id],
                          importance="detail", passage_id=lpassage.id)
ctx.cards.create(USER, {"kind": "atomic", "topic_id": ltopic.id, "fact_id": carded.id})
lister = StubProvider(overrides={"lists": {"cards": [
    {"fact_indexes": [0, 1, 2, 9], "question": "Назови 3 атрибута, которые копирует wraps",
     "answer": "- `__module__`\n- `__qualname__`\n- `__annotations__`",
     "item_labels": ["`__module__`", "`__qualname__`", "`__annotations__`", "?"]},
    {"fact_indexes": [1], "question": "одиночка", "answer": "x", "item_labels": ["x"]},
]}})
lctx = make_context(lister)
made = write_list_cards(lctx, ltopic)
check("one list card, the one-item 'list' ignored", len(made) == 1, str(len(made)))
check("…kind list, bound to its topic, no single fact",
      made[0].kind == "list" and made[0].topic_id == ltopic.id and made[0].fact_id is None)
check("…taught after the topic's passages", made[0].position == 5.0)
with Session(engine) as session:
    lpoints = session.exec(select(CardPoint).where(CardPoint.card_id == made[0].id)
                           .order_by(CardPoint.position)).all()
check("the detail fact that has its own card is not a list item",
      carded.id not in {p.fact_id for p in lpoints})
check("each item is a line bound to its fact, an invented index dropped",
      [p.fact_id for p in lpoints] == [f.id for f in items]
      and lpoints[1].label == "`__qualname__`", str([p.label for p in lpoints]))
check("a topic with a list card is not asked again",
      write_list_cards(lctx, ltopic) == [] and lister.calls.count("lists") == 1)
few = ctx.topics.create(USER, title="Одна мелочь")
ctx.facts.create(USER, statement="мелочь", topic_ids=[few.id], importance="detail")
check("fewer than two loose details → no question asked",
      write_list_cards(lctx, few) == [] and lister.calls.count("lists") == 1)

print("a passage cut off after a colon is asked again, then joined")
CUT = {"heading": "Сколько способов", "text": "Есть два (три) способа:"}
WAYS = {"heading": "Способы", "text": "1. Декоратор с if\n2. Класс с `__call__`"}
again_split = StubProvider(queues={"split": [
    {"passages": [CUT], "dropped": ""},
    {"passages": [{"heading": "Сколько способов",
                   "text": "Есть два (три) способа:\n\n1. Декоратор с if\n2. Класс"}],
     "dropped": ""},
]})
sctx = make_context(again_split)
stopic = sctx.topics.create(USER, title="Контекстный менеджер и декоратор")
ssource = ingest_text(sctx, "Способы", "Есть два (три) способа:\n\n1. Декоратор с if\n2. Класс")
got = split_topic(sctx, stopic, ssource)
check("the split is asked a second time", again_split.calls.count("split") == 2,
      str(again_split.calls))
check("and the passage keeps the list it announced",
      len(got) == 1 and got[0].text.endswith("2. Класс"), str([p.text for p in got]))

stubborn = StubProvider(overrides={"split": {"passages": [CUT, WAYS], "dropped": ""}})
tctx = make_context(stubborn)
ttopic = tctx.topics.create(USER, title="Упрямая нарезка")
got = split_topic(tctx, ttopic, ingest_text(tctx, "Упрямая", "Есть два (три) способа: ..."))
check("asked once more, no further", stubborn.calls.count("split") == 2, str(stubborn.calls))
check("a repeated cut joins the announcement with the next passage",
      len(got) == 1 and got[0].text.startswith("Есть два (три) способа:")
      and "`__call__`" in got[0].text, str([p.text for p in got]))

print("the run log")
summary = JobRepository(engine).summary(USER)
check("every step appears in the log",
      {"plan", "reuse", "split", "facts", "cards", "critic", "synthesis", "lists", "dedupe"}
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
