"""HTTP API of the rework: sources and pipeline runs, topics, atoms, the study picker.

Stage 3 of ``docs/REWORK.md``; every endpoint is listed in ``docs/api-reference.md``.
Kept out of ``main.py`` so the old card API and the new knowledge API can be read (and,
at stage 8, retired) separately. :func:`build_router` takes the app's shared objects
instead of importing ``main``, which would be circular.

What the shapes follow (§ 6 of the journal), so a reader does not have to infer it:

- a **source** is material; a **run** processes it in the background (the jobs worker)
  and is polled, never awaited — a run on a real API takes minutes, on the handoff
  provider it takes as long as the driver needs to answer;
- a **topic** is what a person studies; its page shows its passages (the text), its
  facts, and for each fact the atoms made from it — including facts with **no** live
  atom, which is how a ``detail`` fact the pipeline chose not to card stops being
  invisible (Р27), and how a checklist point without an atom is flagged (Р24);
- an **atom** is graded with the ordinary ``POST /api/reviews`` (1–4, FSRS). What is
  new here is only *which* atom comes next — ``POST /api/study/next``;
- a **synthesis** card is never graded 1–4 by hand: its checklist is
  (``POST /api/study/synthesis/{id}/grade``, four outcomes per point), and a missed
  point (``no_answer`` or ``no_structure``) is followed by a probe of the atom
  (``POST /api/study/probe/{event_id}``). The mechanics are ``gitbook/synthesis.py``;
- the **graph** (stage 5) is topics as nodes with a live ``progress`` (mean
  retrievability, rolled up through subtopics) and weighted edges
  (``GET /api/graph``); a **bridge** card connects two strongly related topics and is
  graded 1–4 like an atom once it opens. The mechanics are ``gitbook/graph.py``.
"""

from __future__ import annotations

import logging
import re
import time
from datetime import datetime, timezone
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy import func
from sqlmodel import Session, select

from auth.deps import get_current_user
from content import doc_to_text, markdown_to_doc, render_doc
from extract_jobs import ExtractJobs
from gitbook.activity import PERIODS, activity
from gitbook.graph import LEARNABLE, GraphService, descendants_map, setting
from gitbook.knowledge import (
    CardPoint,
    Fact,
    FactTopic,
    Job,
    Passage,
    Source,
    Topic,
    TopicEdge,
)
from gitbook.knowledge_store import (
    GraphRepository,
    JobRepository,
    PassageRepository,
    SourceRepository,
    TopicRepository,
)
from gitbook.models import Card, Review, User
from gitbook.sky_video import MAX_STARS, Star, render
from gitbook.study import StudyPlanner
from gitbook.synthesis import SynthesisError, SynthesisService
from pipeline.on_demand import find_item

# A whole book, about 350 pages: on request (Р90) it is read whole once, for its plan.
MAX_SOURCE_CHARS = 800_000
# Made whole, a material is read by every topic's split; past this that is a book, which
# that way was not designed for.
MAX_WHOLE_CHARS = 200_000

_LONE_P = re.compile(r"^<p>(.*)</p>$", re.DOTALL)


class SourceIn(BaseModel):
    title: str = ""
    text: str


class FromFilesIn(BaseModel):
    id: UUID                     # the material's own id, made by the app
    files: list[UUID] = Field(min_length=1, max_length=30)
    name: str = Field(default="", max_length=1000)     # the first file's
    title: str = Field(default="", max_length=1000)    # typed by the person
    text: str = ""               # pasted before the file was picked


class ClientErrorIn(BaseModel):
    where: str = Field(max_length=40)
    reason: str = Field(max_length=500)
    app: str = Field(default="", max_length=120)


class ExtractUrlIn(BaseModel):
    url: str


class RunIn(BaseModel):
    # Without a stage the whole material is made at once. On request (Р90): first its plan,
    # then one topic's text, then that topic's cards.
    stage: Literal["plan", "text", "cards"] | None = None
    item: str | None = None     # the topic's key in the plan, for text and cards


class FromCardIn(BaseModel):
    card_id: str


class FromReadingIn(BaseModel):
    item_id: str


class StarIn(BaseModel):
    id: str
    x: float = Field(ge=-1e6, le=1e6, allow_inf_nan=False)
    y: float = Field(ge=-1e6, le=1e6, allow_inf_nan=False)
    big: bool = False   # a topic with subtopics
    # A star that goes round (x, y): how far out, the angle it starts at, seconds a round,
    # clockwise or, at -1, the other way.
    r: float = Field(default=0, ge=0, le=1e6, allow_inf_nan=False)
    a: float = Field(default=0, ge=-1e3, le=1e3, allow_inf_nan=False)
    t: float = Field(default=60, ge=1, le=1e6, allow_inf_nan=False)
    spin: Literal[1, -1] = 1


class SkyVideoIn(BaseModel):
    stars: list[StarIn] = Field(min_length=1, max_length=MAX_STARS)


class PointOutcome(BaseModel):
    point_id: str
    outcome: str        # good | weak | no_answer | no_structure


class GradeIn(BaseModel):
    outcomes: list[PointOutcome]
    easy: bool = False  # a perfect checklist the owner found easy → Easy instead of Good


class ProbeIn(BaseModel):
    passed: bool


class NextIn(BaseModel):
    topic_id: str | None = None          # study only this topic and its subtopics
    mode: Literal["review", "learn"] | None = None   # only due cards / only new ones (Р52)
    exclude: list[str] = Field(default_factory=list)   # the card on screen
    tz_offset_minutes: int = Field(0, ge=-14 * 60, le=14 * 60)  # minutes EAST of UTC


def _inline(html: str) -> str:
    match = _LONE_P.match(html.strip())
    return match.group(1) if match else html


def _has_answer(card: Card) -> bool:
    return bool(doc_to_text(card.answer).strip())


log = logging.getLogger("srl.api")
RUN_FAILED = "The run failed."


def log_refused(what: str, error: Exception) -> None:
    """Why a file or a link was not read: the person gets the short text, the log the cause."""
    cause = error.__cause__
    log.warning("extract refused %s: %s%s", what, error,
                f" ({type(cause).__name__}: {str(cause)[:300]})" if cause else "")


def build_router(*, settings, store, cards, reading) -> APIRouter:
    engine = store.engine
    sources = SourceRepository(engine)
    topics = TopicRepository(engine)
    passages = PassageRepository(engine)
    graph = GraphRepository(engine)
    jobs = JobRepository(engine)
    synthesis = SynthesisService(engine, store, settings)
    graph_view = GraphService(engine, store, settings)
    planner = StudyPlanner(engine, store, settings, synthesis, graph_view)
    router = APIRouter()

    # ------------------------------------------------------------- serialisers

    def run_out(job) -> dict:
        payload = job.payload or {}
        last_pass = payload.get("last_pass")
        return {
            "id": job.id,
            "source_id": payload.get("source_id"),
            "stage": payload.get("stage"),  # plan|text|cards; null: the whole material
            "item": payload.get("item"),
            "status": job.status,          # pending|running|waiting|done|failed
            "passes": job.attempts,
            # What went wrong inside stays in `jobs.error` and the log (Р92).
            "last_pass": {k: v for k, v in last_pass.items() if k != "errors"} if last_pass else None,
            "waiting_on": len(payload.get("waiting_on") or []),
            "error": RUN_FAILED if job.error else "",
            "created_at": job.created_at,
            "started_at": job.started_at or None,
            "finished_at": job.finished_at or None,
        }

    def _has_passages(source) -> bool:
        with Session(engine) as session:
            return session.exec(select(Passage.id).where(
                Passage.user_id == source.user_id, Passage.source_id == source.id).limit(1)).first() is not None

    def source_out(source, *, with_text: bool = False, chars: int | None = None) -> dict:
        on_demand = bool((source.meta or {}).get("on_demand"))
        # On request the material's own run is its plan; the topics' runs are their own.
        latest = jobs.runs(source.user_id, source_id=source.id, limit=1, items=not on_demand)
        out = {
            "id": source.id,
            "kind": source.kind,
            "title": source.title,
            "chars": len(source.text or "") if chars is None else chars,
            "created_at": source.created_at,
            "run": run_out(latest[0]) if latest else None,
            # Topics can come without any run (seeded dev data): the client shows "done" then.
            "on_demand": on_demand,
            # Pages with no text layer that were not recognized either (Р95).
            "skipped": (source.meta or {}).get("skipped", 0),
            "has_topics": bool(latest and latest[0].status == "done") or _has_passages(source),
        }
        if with_text:
            out["text"] = source.text
        return out

    def atom_card(card: Card, user_id: str, *, with_after: bool = False) -> dict:
        """``with_after`` adds what each rating will change (Р66): ``{rating: {state,
        due_in, topics}}``. The app shows it on every screen at the tap, without waiting
        for the answer."""
        snapshot = store.snapshot(user_id, card.id, datetime.now(timezone.utc))
        after = {}
        if with_after:
            made = graph_view.after(user_id, card.id, snapshot["states"])
            after = {"after": {name: {"state": state, "due_in": snapshot["preview"][name],
                                      "topics": made[name]}
                               for name, state in snapshot["states"].items()}}
        return {
            "id": card.id,
            "kind": card.kind,
            "topic_id": card.topic_id,
            "fact_id": card.fact_id,
            "question_html": _inline(render_doc(card.question)),
            "question_text": doc_to_text(card.question),
            "answer_html": render_doc(card.answer) if _has_answer(card) else "",
            "progress": snapshot["progress"],
            "preview": snapshot["preview"],
            **after,
        }

    def passage_out(p: Passage) -> dict:
        heading = (p.source_span or {}).get("heading", "")
        return {"id": p.id, "position": p.position, "heading": heading,
                "text": p.text, "html": render_doc(markdown_to_doc(p.text))}

    def plan_items(source) -> list[dict]:
        """The plan of a material learnt on request, and how far each topic has got (Р90)."""
        meta = source.meta or {}
        plan, built = meta.get("plan") or {}, meta.get("built") or {}
        runs: dict[str, object] = {}
        for job in jobs.runs(source.user_id, source_id=source.id, limit=None):
            runs.setdefault((job.payload or {}).get("item"), job)     # newest first
        ids = list(built.values())
        rows = plan.get("topics") or []
        # A heading becomes the topic of the same title, if there is one (``ensure_topic``).
        headings = {k: rows[int(k)]["title"].strip().lower()
                    for k in {r.get("parent_key") for r in rows} if k and k not in built}
        with Session(engine) as session:
            namesakes = dict(session.exec(select(func.lower(Topic.title), Topic.id).where(
                Topic.user_id == source.user_id,
                func.lower(Topic.title).in_(list(headings.values())))).all()) if headings else {}
            alive = set(session.exec(select(Topic.id).where(
                Topic.user_id == source.user_id, Topic.id.in_(ids))).all())
            parts: dict[str, set[str]] = {}
            for topic_id, passage_id in session.exec(select(Passage.topic_id, Passage.id).where(
                    Passage.user_id == source.user_id, Passage.topic_id.in_(ids))).all():
                parts.setdefault(topic_id, set()).add(passage_id)
            cards = dict(session.exec(select(Card.topic_id, func.count()).where(
                Card.user_id == source.user_id, Card.archived == False,  # noqa: E712
                Card.kind.in_(("atomic", "list")), Card.topic_id.in_(ids))
                .group_by(Card.topic_id)).all())
            busy = {built.get(key) for key, job in runs.items()
                    if job.status in JobRepository.ACTIVE and job.payload.get("stage") == "cards"}
            waited = [p for t in busy for p in parts.get(t, ())]
            ready = set(session.exec(select(Job.payload["passage_id"].astext).where(
                Job.user_id == source.user_id, Job.kind == "critic", Job.status == "done",
                Job.payload["passage_id"].astext.in_(waited))).all()) if waited else set()
        out = []
        for n, row in enumerate(rows):
            key = str(n)
            topic_id = built.get(key) if built.get(key) in alive else None
            job = runs.get(key)
            mine = parts.get(topic_id, set())
            out.append({
                "key": key, "parent": row.get("parent_key"),
                "title": row["title"], "description": row["description"],
                "topic_id": topic_id,
                "joins": namesakes.get(headings.get(key)),    # the topic it will become
                "passages": len(mine),
                "cards": int(cards.get(topic_id, 0)),
                "passages_ready": len(mine & ready),    # only while its cards are being made
                "run": job and {"id": job.id, "stage": job.payload.get("stage"),
                                "status": job.status, "error": RUN_FAILED if job.error else ""},
            })
        return out

    def drafts(user_id: str) -> dict[str, dict]:
        """Topics of plans learnt on request, by topic: where "Learn" leads while a topic has
        no cards yet. Only the sources' meta is read, their texts are long."""
        with Session(engine) as session:
            rows = session.exec(select(Source.id, Source.meta).where(
                Source.user_id == user_id,
                Source.meta["on_demand"].astext == "true")).all()
        return {topic_id: {"source_id": source_id, "item": key}
                for source_id, meta in rows
                for key, topic_id in (meta.get("built") or {}).items()
                if find_item(meta, key)}

    def produced_by(user_id: str, source_id: str) -> dict:
        """What a source has turned into so far — the run screen's numbers."""
        with Session(engine) as session:
            topic_ids = list(session.exec(select(Topic.id).where(
                Topic.user_id == user_id, Topic.source_id == source_id)).all())
            passage_ids = list(session.exec(select(Passage.id).where(
                Passage.user_id == user_id, Passage.source_id == source_id)).all())
            fact_ids = list(session.exec(select(Fact.id).where(
                Fact.user_id == user_id, Fact.passage_id.in_(passage_ids))).all()) \
                if passage_ids else []
            atoms = session.exec(select(Card.archived, func.count()).where(
                Card.user_id == user_id, Card.kind == "atomic",
                Card.fact_id.in_(fact_ids)).group_by(Card.archived)).all() \
                if fact_ids else []
            synthesis = session.exec(select(func.count()).select_from(Card).where(
                Card.user_id == user_id, Card.kind == "synthesis",
                Card.topic_id.in_(topic_ids))).one() if topic_ids else 0
            lists = session.exec(select(func.count()).select_from(Card).where(
                Card.user_id == user_id, Card.kind == "list", Card.archived == False,  # noqa: E712
                Card.topic_id.in_(topic_ids))).one() if topic_ids else 0
            bridges = session.exec(select(func.count()).select_from(Card).where(
                Card.user_id == user_id, Card.kind == "bridge", Card.archived == False,  # noqa: E712
                Card.topic_id.in_(topic_ids))).one() if topic_ids else 0
        by_archived = {bool(a): int(n) for a, n in atoms}
        return {"topics": len(topic_ids), "passages": len(passage_ids),
                "facts": len(fact_ids), "atoms": by_archived.get(False, 0),
                "atoms_archived": by_archived.get(True, 0),
                "synthesis": int(synthesis), "lists": int(lists),
                "bridges": int(bridges)}

    # ------------------------------------------------------- sources and runs

    def ingest(user: User, *, kind: str, title: str, text: str, meta: dict | None = None,
               id: str | None = None):
        if not text.strip():
            raise HTTPException(status_code=400, detail="The material is empty.")
        if len(text) > MAX_SOURCE_CHARS:
            raise HTTPException(
                status_code=413,
                detail=f"Too long: at most {MAX_SOURCE_CHARS} characters per source.")
        return sources.create(user.id, kind=kind, title=title.strip() or "Untitled",
                              text=text, meta=meta or {}, id=id)

    @router.get("/api/sources")
    def list_sources(user: User = Depends(get_current_user)):
        """A material learnt on request comes with its plan: the Topics tab shows what is not
        made yet too (Р98)."""
        return {"sources": [{
            **source_out(s, chars=chars),
            **({"items": plan_items(s)} if (s.meta or {}).get("on_demand") else {}),
        } for s, chars in sources.listing(user.id)]}

    @router.post("/api/sources", status_code=201)
    def create_source(body: SourceIn, user: User = Depends(get_current_user)):
        return source_out(ingest(user, kind="text", title=body.title, text=body.text))

    @router.post("/api/extract")
    async def extract_upload(file: UploadFile = File(...),
                             user: User = Depends(get_current_user)):
        """Text out of a file (PDF, TXT/MD, DOCX, image via OCR) for the add screen.

        Stores nothing: the client puts the text into the box and creates the source
        with ``POST /api/sources`` as for pasted text (docs/extraction.md)."""
        from starlette.concurrency import run_in_threadpool

        from extract import MAX_UPLOAD_BYTES, ExtractError, extract_file

        data = await file.read(MAX_UPLOAD_BYTES + 1)
        try:
            result = await run_in_threadpool(
                extract_file, file.filename or "", data, file.content_type or "")
        except ExtractError as error:
            status = 413 if len(data) > MAX_UPLOAD_BYTES else 400
            log_refused(f"a file of {len(data)} bytes, {(file.content_type or '')[:80]!r}", error)
            raise HTTPException(status_code=status, detail=str(error)) from error
        return result.out()

    files = ExtractJobs()

    @router.post("/api/extract/jobs/{job_id}", status_code=202)
    async def start_extract(job_id: UUID, file: UploadFile = File(...),
                            user: User = Depends(get_current_user)):
        """Hand a file over to be read apart from this request (Р93); the id is the app's own.
        How it goes is asked with ``GET``, and ``/api/sources/from-files`` makes a material of
        what was read. Sending the same id again changes nothing."""
        from extract import MAX_UPLOAD_BYTES

        data = await file.read(MAX_UPLOAD_BYTES + 1)
        if len(data) > MAX_UPLOAD_BYTES:
            raise HTTPException(status_code=413, detail="File too large (max 20 MB).")
        return files.start(user.id, str(job_id), file.filename or "", data,
                           file.content_type or "").out()

    @router.post("/api/extract/jobs/{job_id}/link", status_code=202)
    def start_extract_link(job_id: UUID, body: ExtractUrlIn,
                           user: User = Depends(get_current_user)):
        """The same for a Google Docs link."""
        return files.start_link(user.id, str(job_id), body.url).out()

    @router.post("/api/sources/from-files", status_code=201)
    def source_from_files(body: FromFilesIn, user: User = Depends(get_current_user)):
        """A material out of files already read here, and its split into topics started at once:
        the text never goes to the phone (Р95). The app makes the id, so a request repeated
        after a lost answer finds the same material: one material, one plan. 404: some of the
        files are not here any more, send them again."""
        from sqlalchemy.exc import IntegrityError

        from extract import title_of

        source = sources.get(user.id, body.id.hex)
        created = source is None
        if source is None:
            read = [files.get(user.id, str(f)) for f in body.files]
            if not all(job and job.result for job in read):
                raise HTTPException(status_code=404, detail="Not found")
            if not settings.ai_configured:
                log.error("a material was refused: the AI provider is not configured")
                raise HTTPException(status_code=503, detail="Making cards is unavailable.")
            results = [job.result for job in read]
            skipped = sum(r.skipped for r in results)
            title = body.title.strip() or (
                results[0].title if results[0].kind == "gdoc" else title_of(body.name))
            try:
                source = ingest(
                    user, id=body.id.hex, kind=results[0].kind, title=title,
                    text="\n\n".join(t for t in (body.text.strip(), *(r.text for r in results)) if t),
                    meta={"on_demand": True, **({"skipped": skipped} if skipped else {})})
            except IntegrityError:              # the same request, twice at once
                source, created = sources.get(user.id, body.id.hex), False
                if source is None:
                    raise HTTPException(status_code=409, detail="Conflict") from None
        if not jobs.runs(user.id, source_id=source.id, limit=1):
            jobs.enqueue_run(user.id, source.id, stage="plan")
        for f in body.files:
            files.cancel(user.id, str(f))
        out = source_out(source)
        return out if created else JSONResponse(status_code=200, content=out)

    @router.get("/api/extract/jobs/{job_id}")
    def get_extract(job_id: UUID, user: User = Depends(get_current_user)):
        job = files.get(user.id, str(job_id))
        if job is None:
            raise HTTPException(status_code=404, detail="Not found")
        return job.out()

    @router.delete("/api/extract/jobs/{job_id}", status_code=204)
    def cancel_extract(job_id: UUID, user: User = Depends(get_current_user)):
        files.cancel(user.id, str(job_id))

    @router.post("/api/client-errors", status_code=204)
    def client_error(body: ClientErrorIn, user: User = Depends(get_current_user)):
        """A failure the server can't see by itself (the app could not open a file): one log
        line. Stored nowhere; the person is shown "Unknown error" (Р92)."""
        line = " ".join(f"{body.where} [{body.app}]: {body.reason}".split())
        logging.getLogger("srl.client").warning("user %s, %s", user.id, line)

    @router.post("/api/extract/url")
    def extract_link(body: ExtractUrlIn, user: User = Depends(get_current_user)):
        """Text of a Google Docs document opened to anyone with the link."""
        from extract import ExtractError, extract_url

        try:
            return extract_url(body.url).out()
        except ExtractError as error:
            log_refused("a Google Docs link", error)
            raise HTTPException(status_code=400, detail=str(error)) from error

    @router.post("/api/sources/from-card", status_code=201)
    def source_from_card(body: FromCardIn, user: User = Depends(get_current_user)):
        """An existing card's answer becomes material (Р28: the card is material only)."""
        from content import doc_to_markdown

        card = cards.get(user.id, body.card_id)
        if card is None:
            raise HTTPException(status_code=404, detail="Card not found")
        for existing in sources.list(user.id):
            if (existing.meta or {}).get("card_id") == card.id:
                return JSONResponse(status_code=200, content=source_out(existing))
        return source_out(ingest(
            user, kind="legacy_card", title=doc_to_text(card.question),
            text=doc_to_markdown(card.answer),
            meta={"card_id": card.id, "theme": card.theme, "subtheme": card.subtheme}))

    @router.post("/api/sources/from-reading", status_code=201)
    def source_from_reading(body: FromReadingIn, user: User = Depends(get_current_user)):
        item = reading.get(user.id, body.item_id)
        if item is None:
            raise HTTPException(status_code=404, detail="Not found")
        kind = "pdf" if item.source_kind == "pdf" else "upload"
        return source_out(ingest(user, kind=kind, title=item.title, text=item.content,
                                 meta={"reading_item_id": item.id}))

    @router.get("/api/sources/{source_id}")
    def get_source(source_id: str, text: bool = True,
                   user: User = Depends(get_current_user)):
        """``text=false`` leaves the material's text out, for a screen that polls."""
        source = sources.get(user.id, source_id)
        if source is None:
            raise HTTPException(status_code=404, detail="Not found")
        plan = (source.meta or {}).get("plan")
        return {
            **source_out(source, with_text=text),
            "plan": plan,
            "items": plan_items(source) if (source.meta or {}).get("on_demand") else [],
            "produced": produced_by(user.id, source.id),
            "runs": [run_out(j) for j in jobs.runs(user.id, source_id=source.id)],
        }

    @router.get("/api/sources/{source_id}/text")
    def source_text(source_id: str, user: User = Depends(get_current_user)):
        """The material to read (Р71): the texts its topics open with, a topic's subtopics
        right after it. Before there are any, the text as it was added."""
        source = sources.get(user.id, source_id)
        if source is None:
            raise HTTPException(status_code=404, detail="Not found")
        parts: dict[str, list[dict]] = {}
        for p in passages.list_for_source(user.id, source_id):
            parts.setdefault(p.topic_id, []).append(passage_out(p))
        catalogue = topics.list(user.id)
        kids: dict[str, list[str]] = {}
        nested: set[str] = set()
        edges = {(e.from_topic_id, e.to_topic_id)
                 for e in graph.all_edges(user.id, kind="part_of")}
        for child, parent in edges:
            kids.setdefault(parent, []).append(child)
            nested.add(child)
        place = {t.id: i for i, t in enumerate(catalogue)}
        titles = {t.id: t.title for t in catalogue}
        order: list[str] = []
        seen: set[str] = set()

        def walk(topic_id: str) -> None:
            if topic_id in seen or topic_id not in place:
                return
            seen.add(topic_id)
            order.append(topic_id)
            for kid in sorted(kids.get(topic_id, ()), key=lambda i: place.get(i, 0)):
                walk(kid)

        for t in catalogue:
            if t.id not in nested:
                walk(t.id)
        for t in catalogue:   # a circle of topics has no root
            walk(t.id)
        return {
            "id": source.id,
            "title": source.title,
            "topics": [{"id": i, "title": titles[i], "passages": parts[i]}
                       for i in order if i in parts],
            "html": "" if parts else render_doc(markdown_to_doc(source.text or "")),
        }

    @router.post("/api/sources/{source_id}/runs", status_code=202)
    def start_run(source_id: str, body: RunIn | None = None,
                  user: User = Depends(get_current_user)):
        """Queue the pipeline over this source: whole, or one stage of it on request (Р90).
        One active run per source and topic.

        Safe to call again at any time: every step resumes from its own output, so a
        second run over a processed source does nothing and costs nothing.
        """
        source = sources.get(user.id, source_id)
        if source is None:
            raise HTTPException(status_code=404, detail="Not found")
        stage, item = (body.stage, body.item) if body else (None, None)
        meta = source.meta or {}
        on_demand = bool(meta.get("on_demand"))
        if stage is None:
            if on_demand:
                raise HTTPException(status_code=409,
                                    detail="This material is learnt topic by topic.")
            if len(source.text) > MAX_WHOLE_CHARS:
                raise HTTPException(status_code=413, detail=(
                    f"Too long to make whole: at most {MAX_WHOLE_CHARS} characters."))
        elif stage == "plan":
            item = None
            if not on_demand and (_has_passages(source) or meta.get("plan")
                                  or jobs.runs(user.id, source_id=source_id, limit=1)):
                raise HTTPException(status_code=409,
                                    detail="This material is already being made whole.")
        elif not on_demand or find_item(meta, item) is None:
            raise HTTPException(status_code=409, detail="The plan has no such topic to learn.")
        if not settings.ai_configured:
            log.error("a run was refused: the AI provider is not configured")
            raise HTTPException(status_code=503, detail="Making cards is unavailable.")
        if stage == "plan" and not on_demand:
            sources.merge_meta(user.id, source_id, {"on_demand": True})
        job, created = jobs.enqueue_run(user.id, source_id, stage=stage, item=item)
        body = {**run_out(job), "created": created}
        return body if created else JSONResponse(status_code=200, content=body)

    @router.get("/api/runs/{run_id}")
    def get_run(run_id: str, user: User = Depends(get_current_user)):
        job = jobs.get(user.id, run_id)
        if job is None or job.kind != JobRepository.RUN:
            raise HTTPException(status_code=404, detail="Not found")
        out = run_out(job)
        source_id = out["source_id"]
        out["produced"] = produced_by(user.id, source_id) if source_id else None
        return out

    @router.post("/api/runs/{run_id}/retry")
    def retry_run(run_id: str, user: User = Depends(get_current_user)):
        job = jobs.requeue(run_id, from_statuses=("failed", "waiting", "done"),
                           user_id=user.id)
        if job is None:
            existing = jobs.get(user.id, run_id)
            if existing is None or existing.kind != JobRepository.RUN:
                raise HTTPException(status_code=404, detail="Not found")
            raise HTTPException(status_code=409,
                                detail=f"The run is {existing.status}, not finished.")
        return run_out(job)

    # ------------------------------------------------------------------ topics

    @router.get("/api/topics")
    def list_topics(user: User = Depends(get_current_user)):
        now = time.time()
        rows = topics.list(user.id)
        parents: dict[str, list[str]] = {}
        for edge in graph.all_edges(user.id, kind="part_of"):
            parents.setdefault(edge.from_topic_id, []).append(edge.to_topic_id)
        with Session(engine) as session:
            fact_counts = session.exec(
                select(FactTopic.topic_id, Fact.importance, func.count())
                .join(Fact, Fact.id == FactTopic.fact_id)
                .where(Fact.user_id == user.id)
                .group_by(FactTopic.topic_id, Fact.importance)).all()
            fact_links = session.exec(
                select(FactTopic.topic_id, FactTopic.fact_id)
                .join(Fact, Fact.id == FactTopic.fact_id)
                .where(Fact.user_id == user.id)).all()
            live = session.exec(
                select(Card.id, Card.topic_id, Card.kind).where(
                    Card.user_id == user.id, Card.archived == False,  # noqa: E712
                    Card.kind.in_(("atomic", "list", "synthesis")))).all()
        schedules = store.schedules(user.id)
        progress = graph_view.progress(user.id)
        draft = drafts(user.id)

        facts_by: dict[str, dict[str, int]] = {}
        for topic_id, importance, n in fact_counts:
            facts_by.setdefault(topic_id, {})[importance] = int(n)
        stats: dict[str, dict[str, int]] = {}
        synthesis: dict[str, str] = {}
        for card_id, topic_id, kind in live:
            if kind == "synthesis":
                synthesis[topic_id] = card_id
                continue
            s = stats.setdefault(topic_id, {"atoms": 0, "new": 0, "due": 0, "learned": 0})
            s["atoms"] += 1
            schedule = schedules.get(card_id)
            if schedule is None:
                s["new"] += 1
                continue
            if schedule["due"] <= now:
                s["due"] += 1
            if schedule["state"] == 2:   # fsrs.State.Review: out of the learning steps
                s["learned"] += 1

        # The whole subtree's numbers, for a topic shown with its subtopics folded in
        # (the mobile Topics carousel): distinct facts (a fact may sit in several
        # subtopics), and what "Review" and "Learn" would show across the topic and
        # everything beneath it.
        fact_ids: dict[str, set[str]] = {}
        for topic_id, fact_id in fact_links:
            fact_ids.setdefault(topic_id, set()).add(fact_id)
        kids: dict[str, list[str]] = {}
        for child, ups in parents.items():
            for up in ups:
                kids.setdefault(up, []).append(child)
        below = descendants_map(kids, [t.id for t in rows])

        pool = planner.pool(user.id, now=now)
        available = planner.available(user.id, now=now, pool=pool)

        def subtree(topic_id: str) -> list[str]:
            return [topic_id, *(s for s in below.get(topic_id, ()) if s != topic_id)]

        return {"topics": [{
            "id": t.id,
            "title": t.title,
            "scope": t.scope,
            "description": t.description,
            "parents": parents.get(t.id, []),
            "source_id": t.source_id,
            "position": t.position,
            "facts": sum(facts_by.get(t.id, {}).values()),
            "core_facts": facts_by.get(t.id, {}).get("core", 0),
            **stats.get(t.id, {"atoms": 0, "new": 0, "due": 0, "learned": 0}),
            "synthesis_card_id": synthesis.get(t.id),
            # Has its text but no cards yet: "Learn" opens the text, which offers them (Р90).
            "draft": None if stats.get(t.id) else draft.get(t.id),
            "progress": progress.get(t.id, {}).get("progress"),
            "facts_total": len(set().union(*(fact_ids.get(x, set()) for x in subtree(t.id)))),
            **study_totals(available, subtree(t.id)),
        } for t in rows],
            # What the app needs to stay right between two answers (Р66): the cards that
            # come due next, and the server's clock to compare the phone's with.
            "upcoming": planner.upcoming(pool, now=now),
            "now": now}

    def study_totals(available: dict, topic_ids: list[str]) -> dict:
        """Cards a review / a learn session over these topics would show now (Р52). Sets,
        because a bridge between two of the topics is one card."""
        def count(mode: str) -> int:
            return len(set().union(*(available[t][mode] for t in topic_ids if t in available)))
        return {"due_total": count("review"), "learn_total": count("learn")}

    @router.get("/api/topics/{topic_id}")
    def get_topic(topic_id: str, user: User = Depends(get_current_user)):
        topic = topics.get(user.id, topic_id)
        if topic is None:
            raise HTTPException(status_code=404, detail="Not found")
        titles = {t.id: t.title for t in topics.list(user.id)}
        kids = set(graph.children(user.id, topic.id))
        schedules = store.schedules(user.id)

        with Session(engine) as session:
            facts = list(session.exec(
                select(Fact).join(FactTopic, FactTopic.fact_id == Fact.id)
                .where(Fact.user_id == user.id, FactTopic.topic_id == topic.id)
                .order_by(Fact.created_at)).all())
            fact_ids = [f.id for f in facts]
            shared = dict(session.exec(
                select(FactTopic.fact_id, func.count()).where(
                    FactTopic.fact_id.in_(fact_ids)).group_by(FactTopic.fact_id)
            ).all()) if fact_ids else {}
            atoms = list(session.exec(select(Card).where(
                Card.user_id == user.id, Card.kind == "atomic",
                Card.fact_id.in_(fact_ids)).order_by(Card.position, Card.created_at)
            ).all()) if fact_ids else []
            synth = session.exec(select(Card).where(
                Card.user_id == user.id, Card.kind == "synthesis",
                Card.topic_id == topic.id, Card.archived == False)).first()  # noqa: E712
            points = list(session.exec(select(CardPoint).where(
                CardPoint.card_id == synth.id).order_by(CardPoint.position)).all()) \
                if synth else []
            toc = session.exec(select(Card).where(
                Card.user_id == user.id, Card.kind == "toc",
                Card.topic_id == topic.id, Card.archived == False)).first()  # noqa: E712
            list_cards = list(session.exec(select(Card).where(
                Card.user_id == user.id, Card.kind == "list",
                Card.topic_id == topic.id, Card.archived == False)  # noqa: E712
                .order_by(Card.created_at)).all())
            list_items = list(session.exec(select(CardPoint).where(
                CardPoint.card_id.in_([c.id for c in list_cards]))
                .order_by(CardPoint.position)).all()) if list_cards else []
        in_list = {p.fact_id: p.card_id for p in list_items}
        unlock = synthesis.unlock_states(user.id).get(synth.id) if synth else None
        related = related_of(user.id, topic.id, titles)

        atoms_by: dict[str, list[dict]] = {}
        for card in atoms:
            schedule = schedules.get(card.id)
            atoms_by.setdefault(card.fact_id, []).append({
                "id": card.id,
                "question_text": doc_to_text(card.question),
                "archived": card.archived,
                "state": None if schedule is None else schedule["state"],
                "due": None if schedule is None else schedule["due"],
            })
        live_atom = {fid for fid, rows in atoms_by.items()
                     if any(not r["archived"] for r in rows)}

        return {
            "id": topic.id,
            "title": topic.title,
            "scope": topic.scope,
            "description": topic.description,
            "source_id": topic.source_id,
            "draft": None if live_atom or list_cards else drafts(user.id).get(topic.id),
            "parents": [{"id": i, "title": titles.get(i, "")}
                        for i in graph.parents(user.id, topic.id)],
            # In the catalogue's order, which `titles` keeps: the edges have none of their own.
            "children": [{"id": i, "title": title} for i, title in titles.items() if i in kids],
            **study_totals(planner.available(user.id, now=time.time()),
                           [topic.id, *graph.descendants(user.id, topic.id)]),
            "passages": [passage_out(p) for p in passages.list_for_topic(user.id, topic.id)],
            "facts": [{
                "id": f.id,
                "statement": f.statement,
                "importance": f.importance,
                "passage_id": f.passage_id,
                "topics": int(shared.get(f.id, 1)),
                "atoms": atoms_by.get(f.id, []),
                "has_live_atom": f.id in live_atom,
                "list_card_id": in_list.get(f.id),   # Р27: taught as an item of a list
            } for f in facts],
            "lists": [{
                "card_id": c.id,
                "question_text": doc_to_text(c.question),
                "items": [{"fact_id": p.fact_id, "label": p.label}
                          for p in list_items if p.card_id == c.id],
            } for c in list_cards],
            "synthesis": None if synth is None else {
                "card_id": synth.id,
                "question_text": doc_to_text(synth.question),
                "unlocked": bool(unlock and unlock.unlocked),
                "unlock": unlock.as_dict(settings.synthesis_unlock_share) if unlock else None,
                "points": [{
                    "id": p.id, "label": p.label, "fact_id": p.fact_id,
                    "has_live_atom": p.fact_id in live_atom,   # Р24
                    "miss_streak": p.miss_streak, "last_outcome": p.last_outcome,
                } for p in points],
            },
            "toc": None if toc is None else {
                "card_id": toc.id, "question_text": doc_to_text(toc.question)},
            "progress": graph_view.progress(user.id).get(
                topic.id, {"progress": None, "facts": 0, "known": 0}),
            "related": related,
        }

    def related_of(user_id: str, topic_id: str, titles: dict[str, str]) -> list[dict]:
        """The topic's ``related`` edges above the map's cut, strongest first, each with
        its bridge cards. A bridge is listed here on both of its topics' pages."""
        edges = graph.edges_of(user_id, topic_id, kind="related",
                               min_weight=setting(settings, "graph_min_weight"))
        with Session(engine) as session:
            bridge_rows = list(session.exec(select(Card).where(
                Card.user_id == user_id, Card.kind == "bridge",
                Card.archived == False,  # noqa: E712
                Card.edge_id.in_([e.id for e in edges]))).all()) if edges else []
        out = []
        for e in edges:
            other = e.to_topic_id if e.from_topic_id == topic_id else e.from_topic_id
            out.append({
                "edge_id": e.id, "topic_id": other, "title": titles.get(other, ""),
                "weight": e.weight, "signals": e.signals,
                "bridges": [{"card_id": c.id, "question_text": doc_to_text(c.question),
                             "unlocked": c.unlocked_at is not None}
                            for c in bridge_rows if c.edge_id == e.id],
            })
        return out

    # ---------------------------------------------------------------- activity

    @router.get("/api/activity")
    def get_activity(period: str = "week", tz_offset_minutes: int = 0, offset: int = 0,
                     user: User = Depends(get_current_user)):
        """The profile screen: answers, estimated minutes and new cards per day (week,
        month) or month (year), a twelve-week calendar, the streak — plus the period's
        focus topic and the started topic remembered worst. ``offset`` = how many periods
        back (the profile's ‹ › arrows). See ``gitbook/activity.py``.
        """
        if period not in PERIODS:
            raise HTTPException(status_code=400, detail=f"period: {', '.join(PERIODS)}")
        if not -14 * 60 <= tz_offset_minutes <= 14 * 60:
            raise HTTPException(status_code=400, detail="tz_offset_minutes out of range")
        if not 0 <= offset <= 520:
            raise HTTPException(status_code=400, detail="offset out of range")
        now = time.time()
        step = {"week": 7, "month": 30, "year": 366}[period]
        since = now - (400 + offset * step) * 86400
        with Session(engine) as session:
            rows = session.exec(select(Review.question_id, Review.reviewed_at).where(
                Review.user_id == user.id, Review.source == "direct",
                Review.reviewed_at >= since)).all()
            first = dict(session.exec(
                select(Review.question_id, func.min(Review.reviewed_at))
                .where(Review.user_id == user.id).group_by(Review.question_id)).all())
            homes = dict(session.exec(select(Card.id, Card.topic_id).where(
                Card.user_id == user.id, Card.topic_id.isnot(None))).all())
        out = activity([(q, float(ts)) for q, ts in rows],
                       {q: float(ts) for q, ts in first.items() if ts and ts >= since},
                       now=now, tz_offset_minutes=tz_offset_minutes, period=period,
                       offset=offset)

        def local_midnight(day: str) -> float:
            return datetime.fromisoformat(day).replace(tzinfo=timezone.utc).timestamp() \
                - tz_offset_minutes * 60
        start, stop = local_midnight(out["from"]), local_midnight(out["to"]) + 86400
        per_topic: dict[str, int] = {}
        for q, ts in rows:
            if start <= ts < stop and homes.get(q):
                per_topic[homes[q]] = per_topic.get(homes[q], 0) + 1
        titles = {t.id: t.title for t in topics.list(user.id)}
        progress = graph_view.progress(user.id)
        focus = max(per_topic.items(), key=lambda kv: kv[1], default=None)
        started = graph_view.started_topics(user.id)
        weakest = min(((tid, p["progress"]) for tid, p in progress.items()
                       if tid in started and p["progress"] is not None),
                      key=lambda kv: kv[1], default=None)
        out["focus_topic"] = None if focus is None else {
            "id": focus[0], "title": titles.get(focus[0], ""), "reviews": focus[1]}
        out["weakest_topic"] = None if weakest is None else {
            "id": weakest[0], "title": titles.get(weakest[0], ""), "progress": weakest[1]}
        return out

    @router.get("/api/forecast")
    def get_forecast(days: int = 30, tz_offset_minutes: int = 0,
                     user: User = Depends(get_current_user)):
        """The profile's review calendar: cards to repeat on each of the next ``days``
        days, today (with everything overdue) first. See ``gitbook/study.py``."""
        if not 1 <= days <= 366:
            raise HTTPException(status_code=400, detail="days out of range")
        if not -14 * 60 <= tz_offset_minutes <= 14 * 60:
            raise HTTPException(status_code=400, detail="tz_offset_minutes out of range")
        return planner.forecast(user.id, days=days, tz_offset_minutes=tz_offset_minutes)

    # ------------------------------------------------------------------- graph

    @router.get("/api/graph")
    def get_graph(min_weight: float | None = None, user: User = Depends(get_current_user)):
        """The knowledge map: every topic with its live progress, and the edges.

        ``part_of`` and ``prerequisite`` edges are always included; ``related`` ones from
        ``min_weight`` up (default ``GRAPH_MIN_WEIGHT``). Each edge says how many bridge
        cards it carries. ``cards`` is the topic's own live cards, without its subtopics':
        the app's map puts a subtopic with fewer of them closer to its topic (Р56).
        """
        cut = setting(settings, "graph_min_weight") if min_weight is None else min_weight
        progress = graph_view.progress(user.id)
        with Session(engine) as session:
            edges = list(session.exec(select(TopicEdge).where(
                TopicEdge.user_id == user.id,
                (TopicEdge.kind != "related") | (TopicEdge.weight >= cut))).all())
            bridged = dict(session.exec(
                select(Card.edge_id, func.count()).where(
                    Card.user_id == user.id, Card.kind == "bridge",
                    Card.archived == False, Card.edge_id.isnot(None))  # noqa: E712
                .group_by(Card.edge_id)).all())
            counts = dict(session.exec(
                select(Card.topic_id, func.count()).where(
                    Card.user_id == user.id, Card.kind.in_(LEARNABLE),
                    Card.archived == False)  # noqa: E712
                .group_by(Card.topic_id)).all())
        return {
            "nodes": [{
                "id": t.id, "title": t.title, "source_id": t.source_id,
                "cards": int(counts.get(t.id, 0)),
                **progress.get(t.id, {"progress": None, "facts": 0, "known": 0}),
            } for t in topics.list(user.id)],
            "edges": [{
                "id": e.id, "from": e.from_topic_id, "to": e.to_topic_id,
                "kind": e.kind, "weight": e.weight, "signals": e.signals,
                "bridges": int(bridged.get(e.id, 0)),
            } for e in edges],
            "min_weight": cut,
        }

    @router.get("/api/graph/history")
    def get_graph_history(user: User = Depends(get_current_user)):
        """The map's timeline: when topics were added and every topic's progress at each
        step from the first one added to now. See ``gitbook/history.py`` for how the steps are spaced."""
        return graph_view.history(user.id)

    @router.post("/api/graph/video")
    def make_graph_video(body: SkyVideoIn, user: User = Depends(get_current_user)):
        """The timeline as an MP4. The app sends where its stars stand; when they came and how
        they lit up comes from the history here. Takes a few seconds (``gitbook/sky_video.py``)."""
        history = graph_view.history(user.id)
        if not history["topics"]:
            raise HTTPException(status_code=409, detail="Nothing learnt yet")
        video = render([Star(s.id, s.x, s.y, s.big, s.r, s.a, s.t, s.spin) for s in body.stars], history)
        return Response(video, media_type="video/mp4", headers={
            "Content-Disposition": 'attachment; filename="learny-map.mp4"'})

    # ------------------------------------------------------------------- atoms

    @router.get("/api/atoms/{card_id}")
    def get_atom(card_id: str, user: User = Depends(get_current_user)):
        """One atom as the study screen shows it, plus where it came from."""
        card = cards.get(user.id, card_id)
        if card is None or card.kind not in ("atomic", "list"):
            raise HTTPException(status_code=404, detail="Not found")
        return {**atom_card(card, user.id), **origin(user.id, card)}

    def origin(user_id: str, card: Card) -> dict:
        """The fact an atom tests and the passage it was cut from — shown after
        answering, so a wrong answer is corrected against the text, not the card."""
        with Session(engine) as session:
            fact = session.get(Fact, card.fact_id) if card.fact_id else None
            passage = session.get(Passage, fact.passage_id) \
                if fact is not None and fact.passage_id else None
            topic = session.get(Topic, card.topic_id) if card.topic_id else None
        return {
            "archived": card.archived,
            "fact": None if fact is None or fact.user_id != user_id else {
                "id": fact.id, "statement": fact.statement, "importance": fact.importance},
            "passage": None if passage is None or passage.user_id != user_id
            else passage_out(passage),
            "topic": None if topic is None or topic.user_id != user_id else {
                "id": topic.id, "title": topic.title},
        }

    # ------------------------------------------------------------------- study

    @router.post("/api/study/next")
    def study_next(body: NextIn, user: User = Depends(get_current_user)):
        """The next atom: due first, then new ones within the daily limit (§ 6.4).

        ``card`` is ``null`` when the session is over for now — nothing due and no new
        atom left today; ``counts.next_due_at`` says when to come back.
        """
        scope = None
        if body.topic_id:
            if topics.get(user.id, body.topic_id) is None:
                raise HTTPException(status_code=404, detail="Topic not found")
            scope = {body.topic_id, *graph.descendants(user.id, body.topic_id)}

        choice = planner.next(user.id, scope=scope, mode=body.mode,
                              exclude=set(body.exclude),
                              tz_offset_minutes=body.tz_offset_minutes)
        out = {"reason": choice.reason, "counts": choice.counts,
               "card": None, "intro": None}
        if choice.atom is None:
            return out
        card = cards.get(user.id, choice.atom.id)
        out["card"] = study_card(user.id, card)
        if choice.reason == "new" and card.topic_id and not topic_started(user.id, card):
            topic = topics.get(user.id, card.topic_id)
            if topic is not None:
                above = [topics.get(user.id, i) for i in graph.path(user.id, topic.id)]
                out["intro"] = {
                    "topic_id": topic.id, "title": topic.title, "scope": topic.scope,
                    "description": topic.description,
                    "path": [{"id": t.id, "title": t.title} for t in above if t is not None],
                    "passages": [passage_out(p)
                                 for p in passages.list_for_topic(user.id, topic.id)],
                }
        return out

    def study_card(user_id: str, card: Card) -> dict:
        """A card for the study screen. A synthesis card brings its checklist."""
        # A synthesis card has no single rating: its checklist decides (and grades its atoms).
        body = {**atom_card(card, user_id, with_after=card.kind != "synthesis"),
                **origin(user_id, card)}
        if card.kind == "bridge" and card.edge_id:
            with Session(engine) as session:
                edge = session.get(TopicEdge, card.edge_id)
            if edge is not None and edge.user_id == user_id:
                body["bridge"] = {"edge_id": edge.id, "weight": edge.weight, "topics": [
                    {"id": t.id, "title": t.title} for t in
                    (topics.get(user_id, edge.from_topic_id),
                     topics.get(user_id, edge.to_topic_id)) if t is not None]}
        if card.kind == "synthesis":
            live = synthesis.live_atoms(user_id, [p.fact_id for p in
                                                  synthesis.points(card.id)])
            body["checklist"] = [{"point_id": p.id, "label": p.label,
                                  "has_live_atom": bool(live.get(p.fact_id))}
                                 for p in synthesis.points(card.id)]
        return body

    @router.post("/api/study/synthesis/{card_id}/grade")
    def grade_synthesis(card_id: str, body: GradeIn, user: User = Depends(get_current_user)):
        """Grade a synthesis card by its checklist — every point, one outcome each.

        Returns the synthesis card's own grade and new progress, what each outcome did
        to the point's atoms, the **probes** to show now (a ``no_answer`` or
        ``no_structure`` point with an atom, Р50: show ``probe.card``, then post the
        answer to ``/api/study/probe``), and
        the toc card if a point has just been forgotten ``TOC_MISS_STREAK`` times running.
        """
        outcomes: dict[str, str] = {}
        for row in body.outcomes:
            if row.point_id in outcomes:
                raise HTTPException(status_code=400, detail="a point is graded twice")
            outcomes[row.point_id] = row.outcome
        try:
            result = synthesis.grade(user.id, card_id, outcomes, easy=body.easy)
        except SynthesisError as error:
            raise HTTPException(status_code=error.status, detail=str(error)) from error
        for point in result["points"]:
            if point["probe"]:
                probe_card = cards.get(user.id, point["probe"]["card_id"])
                point["probe"]["card"] = atom_card(probe_card, user.id)
        return result

    @router.post("/api/study/probe/{event_id}")
    def answer_probe(event_id: int, body: ProbeIn, user: User = Depends(get_current_user)):
        """After "forgot the point exists": did the owner know the atom once reminded?
        Not answered → the atom gets ``Again`` (``source=from_probe``)."""
        try:
            return synthesis.probe(user.id, event_id, body.passed)
        except SynthesisError as error:
            raise HTTPException(status_code=error.status, detail=str(error)) from error

    def topic_started(user_id: str, card: Card) -> bool:
        """Has any atom of this card's topic been graded? Until then, show the text."""
        schedules = store.schedules(user_id)
        return any(c.id in schedules for c in cards.for_topic(user_id, card.topic_id,
                                                              kind="atomic"))

    return router
