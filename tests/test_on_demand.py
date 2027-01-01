"""Learning a material on request (Р90): `python tests/test_on_demand.py`.

Needs Postgres (a *_test database, else SKIPs). No network and no model. What is proved:

- adding a material asks for its contents only, and creates no topic;
- one topic's text is made from its own part of the material, one topic's cards from that
  text, and nothing is asked about the others;
- two topics of one plan share their parent; a namesake from another book is not reused
  without asking;
- a second request changes nothing and costs nothing; a card already answered is kept;
- the quick lane takes plans and texts only; the whole-material way still works.
"""

from __future__ import annotations

import getpass
import logging
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import psycopg  # noqa: E402

URL = os.environ.get(
    "TEST_DATABASE_URL", f"postgresql://{getpass.getuser()}@127.0.0.1:5432/qt_test")
DBNAME = URL.rsplit("/", 1)[-1].split("?")[0]
if "test" not in DBNAME.lower():
    print(f"SKIP: database '{DBNAME}' is not a test database.")
    sys.exit(0)
try:
    psycopg.connect(URL).close()
except Exception as error:
    print(f"SKIP: PostgreSQL unavailable ({type(error).__name__}: {str(error)[:80]})")
    sys.exit(0)

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from ai import HashEmbedder, LlmError  # noqa: E402
from auth.deps import get_current_user  # noqa: E402
from content import CardRepository  # noqa: E402
from gitbook.knowledge_store import JobRepository, SourceRepository, TopicRepository  # noqa: E402
from gitbook.migrate import upgrade_to_head  # noqa: E402
from gitbook.models import User, make_engine  # noqa: E402
from gitbook.store import ReviewStore  # noqa: E402
from knowledge_api import build_router  # noqa: E402
from pipeline.on_demand import _tidy, source_blocks  # noqa: E402
from pipeline.schemas import Outline  # noqa: E402
from pipeline.worker import _by_role, Worker  # noqa: E402
from reading import ReadingRepository  # noqa: E402

with psycopg.connect(URL, autocommit=True) as conn:
    conn.execute("DROP SCHEMA public CASCADE")
    conn.execute("CREATE SCHEMA public")
upgrade_to_head(URL)

USER = "user-test"
engine = make_engine(URL)
failures: list[str] = []


class Caught(logging.Handler):
    """The lines logged inside a ``with``."""

    def __enter__(self) -> list[str]:
        self.lines: list[str] = []
        logging.getLogger("srl").addHandler(self)
        return self.lines

    def __exit__(self, *_) -> None:
        logging.getLogger("srl").removeHandler(self)

    def emit(self, record) -> None:
        self.lines.append(record.getMessage())



def check(label: str, condition: bool, detail: str = "") -> None:
    print(f"  {'ok  ' if condition else 'FAIL'} {label} {'' if condition else detail}")
    if not condition:
        failures.append(f"{label} {detail}".strip())


print("blocks")
TEXT = "".join(f"Глава {n}. " + f"слово{n} " * 160 + "\n\n" for n in range(1, 7))
blocks = source_blocks(TEXT)
check("they cover the text whole, in order",
      "".join(TEXT[a:b] for a, b in blocks) == TEXT and len(blocks) > 3, str(blocks))
check("a short text is one block", source_blocks("мало") == [(0, 4)])
check("a text with no blank lines is still cut",
      len(source_blocks("строка текста\n" * 1000)) > 5)


def row(title, parent=None, first=None, last=None):
    return {"title": title, "scope": f"про {title}", "description": f"Поймёшь {title}.",
            "expected_facts": 3, "parent": parent,
            "blocks": [{"first": first, "last": last}] if first else []}


deep = _tidy(Outline.model_validate({"language": "ru", "topics": [
    row("А"), row("Б", "А"), row("В", "Б", 1, 99), row("Г", "Г", 2, 1), row("Д", "нет такой", 1, 1)]}),
    blocks)["topics"]
check("a third level hangs from the top one", [t["parent_key"] for t in deep] == [None, "0", "0", None, None])
check("a range past the end is cut, an empty one dropped",
      deep[2]["spans"] == [[0, len(TEXT)]] and deep[3]["spans"] == [])

OUTLINE = {"language": "ru", "dropped": "", "topics": [
    row("Итераторы"), row("Протокол итератора", "Итераторы", 1, 2),
    row("Генераторы", "Итераторы", 3, 4), row("Введение", None, 5, 5)]}
state = {"n": 0}


class Stub:
    name, configured = "stub", True

    def __init__(self):
        self.calls, self.sources, self.fail, self.same = [], {}, set(), False

    def ask(self, role, schema, instruction, *, source=None, system=None, effort=None,
            max_tokens=16000):
        self.calls.append(role)
        self.sources.setdefault(role, []).append(source)
        if role in self.fail:
            raise LlmError(f"{role}: down")
        state["n"] += 1
        n = state["n"]
        return schema.model_validate({
            "outline": lambda: OUTLINE,
            "plan": lambda: {"language": "ru", "topics": [row("Целиком")]},
            "split": lambda: {"passages": [{"heading": "Раз", "text": f"Текст {n}а."},
                                           {"heading": "Два", "text": f"Текст {n}б."}]},
            "facts": lambda: {"facts": [{"statement": f"Факт {n} про {n * 7}", "importance": "core"}]},
            "cards": lambda: {"cards": [{"fact_index": 0, "question": f"Вопрос {n}?",
                                         "answer": f"Ответ {n}"}]},
            "critic": lambda: {"verdicts": [{"card_index": 0, "ok": True}]},
            "synthesis": lambda: {"question": "Расскажи", "answer": "Вот",
                                  "points": [{"fact_index": 0, "label": "раз"}]},
            "judge": lambda: {"same": self.same, "reason": ""},
            # Everything is a duplicate of the first card: what was answered must survive it.
            "dedupe": lambda: {"groups": [{"card_indexes": [0, 1], "keep_index": 0, "reason": ""}]},
            "lists": lambda: {"cards": []}, "link": lambda: {"verdicts": []},
            "bridge": lambda: {"cards": []},
        }[role]())


settings = SimpleNamespace(
    ai_configured=True, llm_provider="stub", job_stale_seconds=900, job_poll_seconds=0.01,
    fsrs_retention=0.9, fsrs_max_interval=36500, fsrs_enable_fuzz=False,
    fsrs_parameters=None, toc_miss_streak=3, daily_new_atoms=10, learn_ahead_minutes=20, synthesis_unlock_share=0.8,
    synthesis_unlock_stability=3.0, synthesis_again_share=0.3)
llm = Stub()
worker = Worker(settings, engine, llm_factory=lambda: llm, embedder=HashEmbedder())
cards, topics = CardRepository(engine), TopicRepository(engine)
store = ReviewStore(engine, settings)
app = FastAPI()
app.include_router(build_router(settings=settings, store=store, cards=cards,
                                reading=ReadingRepository(engine)))
app.dependency_overrides[get_current_user] = lambda: User(id=USER, email="t@example.com")
http = TestClient(app)


def add(title, text=TEXT):
    return http.post("/api/sources", json={"title": title, "text": text}).json()["id"]


def ask(sid, stage, item=None):
    return http.post(f"/api/sources/{sid}/runs", json={"stage": stage, "item": item})


def items(sid):
    return {x["title"]: x for x in http.get(f"/api/sources/{sid}?text=false").json()["items"]}


def catalogue():
    return {t["title"]: t for t in http.get("/api/topics").json()["topics"]}


print("the plan, and nothing else")
# A topic of another book with the name one of ours has.
other = topics.create(USER, title="Введение", scope="другая книга", language="ru")
book = add("Книга")
check("a text cannot be asked for before the plan", ask(book, "text", "1").status_code == 409)
check("queued", ask(book, "plan").status_code == 202)
worker.run_once()
got = http.get(f"/api/sources/{book}?text=false").json()
check("one question to the AI", llm.calls == ["outline"], str(llm.calls))
check("the plan is there, the text is left out", len(got["items"]) == 4 and "text" not in got)
check("…and said to be done", got["run"]["status"] == "done" and got["on_demand"])
check("no topic was created", set(catalogue()) == {"Введение"})


def listed(sid):
    return next(x for x in http.get("/api/sources").json()["sources"] if x["id"] == sid)


check("the list of materials brings the plan for the Topics tab, without the text (Р98)",
      [x["topic_id"] for x in listed(book)["items"]] == [None] * 4
      and "text" not in listed(book) and listed(book)["chars"] == len(TEXT), str(listed(book)))
namesake = topics.create(USER, title="итераторы", scope="", language="ru")
check("a heading says which topic it will become; a topic to learn does not",
      [x["joins"] for x in listed(book)["items"]] == [namesake.id, None, None, None],
      str([x["joins"] for x in listed(book)["items"]]))
with engine.begin() as conn:
    conn.exec_driver_sql("DELETE FROM topics WHERE id = %s", (namesake.id,))
check("blocks are numbered for the AI", "[[3]]" in llm.sources["outline"][0])
check("asking again costs nothing",
      ask(book, "plan").status_code == 202 and worker.run_once().status == "done"
      and llm.calls == ["outline"])
check("it cannot be made whole", http.post(f"/api/sources/{book}/runs").status_code == 409)
check("a heading is not learnt", ask(book, "text", "0").status_code == 409)
check("nor a topic that is not there",
      [ask(book, "text", k).status_code for k in ("9", "-1", "x", None)] == [409] * 4)

print("one topic's text")
llm.calls.clear()
ask(book, "text", "1")
check("the same tap twice → one run", ask(book, "text", "1").status_code == 200)
check("another topic at the same time → its own run", ask(book, "text", "2").status_code == 202)
worker.run_once()
check("only the split was asked", set(llm.calls) <= {"split", "judge"} and llm.calls.count("split") == 1,
      str(llm.calls))
sent = llm.sources["split"][0]
check("…about its own part of the material",
      "слово1" in sent and len(sent) < len(TEXT) / 2 and "слово6" not in sent)
it = items(book)["Протокол итератора"]
check("the item has its topic and text, no cards",
      it["topic_id"] and it["passages"] == 2 and it["cards"] == 0, str(it))
cat = catalogue()
check("the topic stands under its heading",
      cat["Протокол итератора"]["parents"] == [cat["Итераторы"]["id"]])
check("…described", cat["Итераторы"]["description"] == "Поймёшь Итераторы.")
check("…and leads back to its text until it has cards",
      cat["Протокол итератора"]["draft"] == {"source_id": book, "item": "1"}
      and cat["Итераторы"]["draft"] is None)
check("the topic's page says so too",
      http.get(f"/api/topics/{it['topic_id']}").json()["draft"]["item"] == "1")
worker.run_once()
cat = catalogue()
check("the second topic went under the same heading",
      cat["Генераторы"]["parents"] == [cat["Итераторы"]["id"]]
      and sum(t.title == "Итераторы" for t in topics.list(USER)) == 1)

print("its cards")
llm.calls.clear()
ask(book, "cards", "1")
check("the quick lane leaves cards alone", worker.run_once(quick=True) is None)
ask(book, "text", "3")
check("…and takes a text queued after them",
      worker.run_once(quick=True).payload["item"] == "3")
check("a namesake is asked about, not taken",
      items(book)["Введение"]["topic_id"] not in (None, other.id))
llm.calls.clear()
llm.fail = {"critic"}
check("a failed step fails the run", worker.run_once().status == "failed")
it = items(book)["Протокол итератора"]
check("…and the item says so", it["run"]["status"] == "failed" and it["run"]["error"])
inside = JobRepository(engine).get(USER, it["run"]["id"])
check("…without the inner reason, which stays in the base (Р92)",
      it["run"]["error"] == "The run failed." and "critic" in inside.error
      and "critic: down" not in http.get(f"/api/runs/{inside.id}").text,
      http.get(f"/api/runs/{inside.id}").text)
with Caught() as lines:
    sent = http.post("/api/client-errors", json={
        "where": "upload", "app": "android", "reason": "Could not retrieve\nfile"})
    refused = http.post("/api/extract", files={"file": ("a.bin", b"\x00\x01", "application/x-thing")})
check("a failure on the phone is one line of the log", sent.status_code == 204
      and any("upload [android]: Could not retrieve file" in x for x in lines), str(lines))
check("a refused file is logged without its name",
      any("Unsupported file type" in x and "a.bin" not in x for x in lines), f"{refused.status_code} {refused.text} {lines}")
check("…while the material's own run stays done",
      http.get(f"/api/sources/{book}").json()["run"]["status"] == "done")
llm.fail = set()
# The learner has already answered every card there is.
mine = [c for c in cards.for_topic(USER, it["topic_id"], kind="atomic")]
for c in mine:
    store.record(USER, c.id, 3)
ask(book, "cards", "1")
check("asked again, it is finished", worker.run_once().status == "done")
it = items(book)["Протокол итератора"]
report = JobRepository(engine).get(USER, it["run"]["id"]).payload["last_pass"]
check("the run keeps the critic's verdicts (Р100)", report["critic"].get("ok", 0) >= 1, str(report))
use = {"model": "m", "input_tokens": 2, "cache_read_input_tokens": 3, "output_tokens": 5, "usd": 0.5}
check("…and sums tokens and price per role",
      _by_role([{"role": "cards", **use}, {"role": "cards", **use}], "usd")
      == {"cards": {"model": "m", "calls": 2, "input": 10, "output": 10, "usd": 1.0}})
check("two cards, both kept: they had been answered", it["cards"] == 2, str(it))
check("the other topic has none", items(book)["Генераторы"]["cards"] == 0)
check("no draft any more", catalogue()["Протокол итератора"]["draft"] is None)
before = list(llm.calls)
ask(book, "cards", "1")
worker.run_once()
check("a third time costs nothing", llm.calls == before, str(llm.calls[len(before):]))
ask(book, "cards", "2")
worker.run_once()
check("an unanswered duplicate is archived", items(book)["Генераторы"]["cards"] == 1)

print("the whole-material way")
old = add("Старый")
llm.calls.clear()
http.post(f"/api/sources/{old}/runs")
check("a material being made whole has no plan to learn from", ask(old, "plan").status_code == 409)
check("still one run to the cards", worker.run_once().status == "done"
      and {"plan", "split", "cards", "dedupe"} <= set(llm.calls), str(llm.calls))
big = add("Большой", "слово " * 50_000)
check("a book is accepted", bool(big))
check("…but not made whole", http.post(f"/api/sources/{big}/runs").status_code == 413)

print()
print("a file handed over")
upload = "/api/extract/jobs/6c1b8f0e-7d1f-4c0e-9f57-2f5d3a1b0c11"
check("an id never sent is unknown", http.get(upload).status_code == 404)
given = http.post(upload, files={"file": ("Конспект.txt", "Текст".encode(), "text/plain")})
check("the file is taken", given.status_code == 202, given.text)
for _ in range(50):
    got = http.get(upload).json()
    if got["status"] != "reading":
        break
    time.sleep(0.1)
check("…and read apart, the text stays here", got["status"] == "done" and "Текст" not in str(got), str(got))
mine = {"id": "0b9ef0a2-5b0e-4a39-8d0c-3a1f6f0f7a11", "files": [upload.rsplit("/", 1)[-1]],
        "name": "Конспект (z-lib.org).txt", "text": "Своё"}
made = http.post("/api/sources/from-files", json=mine)
check("a material is made of it, split at once", made.status_code == 201
      and made.json()["title"] == "Конспект" and made.json()["on_demand"]
      and made.json()["run"]["status"] == "pending", made.text)
check("…with what was pasted before it", http.get(f"/api/sources/{made.json()['id']}").json()["text"] == "Своё\n\nТекст")
twice = http.post("/api/sources/from-files", json=mine)
check("…once, however often it is asked", twice.status_code == 200 and twice.json()["id"] == made.json()["id"]
      and twice.json()["run"]["id"] == made.json()["run"]["id"])
check("the file is let go", http.get(upload).status_code == 404)
check("a material of files not here is refused", http.post("/api/sources/from-files", json={
    **mine, "id": "0b9ef0a2-5b0e-4a39-8d0c-3a1f6f0f7a12"}).status_code == 404)
http.post(upload, files={"file": ("a.txt", b"text", "text/plain")})
check("a file can be cancelled", http.delete(upload).status_code == 204 and http.get(upload).status_code == 404)

if failures:
    print(f"{len(failures)} check(s) failed")
    sys.exit(1)
print("all on-demand checks passed")
