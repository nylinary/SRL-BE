"""The jobs worker: runs the pipeline in the background, one pass per claimed run.

Stage 3 of ``docs/REWORK.md``. The API only *queues* a run (a ``jobs`` row of kind
``run``); this worker takes it, runs :func:`pipeline.steps.run_source` over the source,
and writes back what the pass did. It lives in the web process as a daemon thread (Р7:
no Redis, no second service) and can equally run on its own with
``python -m pipeline worker`` — claiming is ``FOR UPDATE SKIP LOCKED``, so any number of
workers can poll the same table.

A pass ends in one of three states:

- ``done`` — nothing is waiting and nothing failed: the source is fully processed;
- ``waiting`` — the handoff provider wrote requests nobody has answered yet. The run
  remembers *which* (``payload.waiting_on``) and the worker puts it back in the queue
  the moment one of those answers appears, so a handoff run advances by itself as the
  driver answers files, without re-running a whole pass on a timer;
- ``failed`` — a step raised an :class:`ai.LlmError` (recorded per step, the rest of
  the pass still ran) or something unexpected escaped the pass. ``POST /api/runs/{id}/
  retry`` queues it again; every step resumes from its own output, so a retry never
  redoes finished work.
"""

from __future__ import annotations

import logging
import threading
import time
import traceback

from ai import get_embedder, get_llm
from content import CardRepository
from gitbook.knowledge_store import (
    FactRepository,
    GraphRepository,
    JobRepository,
    PassageRepository,
    SourceRepository,
    TopicRepository,
)

from .on_demand import run_stage
from .steps import Context, run_source

log = logging.getLogger("srl.worker")


class Worker:
    """Claims runs from ``jobs`` and executes them.

    ``llm_factory`` builds a provider **per pass**: the handoff provider remembers what
    it asked during its life (``asked_pending``), and that list must describe one pass.
    The embedder, by contrast, is built once — the local model is a few hundred MB and
    loading it per run would dominate the run.
    """

    def __init__(self, settings, engine, *, llm_factory=None, embedder=None) -> None:
        self.settings = settings
        self.engine = engine
        self.jobs = JobRepository(engine)
        self._llm_factory = llm_factory or (lambda: get_llm(settings))
        self._embedder = embedder
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._embedder_lock = threading.Lock()

    # ----------------------------------------------------------------- one tick

    def run_once(self, *, quick: bool = False) -> object | None:
        """Requeue answered runs, then claim and execute one. Returns the run or None.

        ``quick``: only a plan or one topic's text."""
        self.requeue_answered()
        job = self.jobs.claim_run(stale_seconds=self.settings.job_stale_seconds,
                                  quick=quick)
        if job is None:
            return None
        return self.process(job)

    def requeue_answered(self) -> int:
        """Waiting runs whose awaited answers have (partly) arrived go back in the queue.

        Partly is enough: a pass after any new answer can only move further, and it
        writes whatever new requests the answer unlocks — the next round of the handoff.
        """
        waiting = self.jobs.waiting_runs()
        if not waiting:
            return 0
        probe = self._llm_factory()
        answered = getattr(probe, "answered", None)
        moved = 0
        for job in waiting:
            stems = (job.payload or {}).get("waiting_on") or []
            if answered is None or not stems or answered(stems):
                if self.jobs.requeue(job.id):
                    moved += 1
        return moved

    def process(self, job) -> object:
        source_id = (job.payload or {}).get("source_id", "")
        ctx = self._context(job.user_id)
        source = ctx.sources.get(job.user_id, source_id)
        if source is None:
            return self.jobs.finish_run(job.id, status=JobRepository.FAILED,
                                        error=f"source {source_id} no longer exists")
        started = time.time()
        try:
            stage = (job.payload or {}).get("stage")
            run = run_stage(ctx, source, stage, job.payload.get("item")) if stage \
                else run_source(ctx, source)
        except Exception as error:  # a bug or an outage, not an expected stop
            log.exception("run %s crashed", job.id)
            return self.jobs.finish_run(
                job.id, status=JobRepository.FAILED,
                error=f"{type(error).__name__}: {error}\n{traceback.format_exc(limit=5)}")

        asked = getattr(ctx.llm, "asked_pending", None)
        waiting = [p.stem for p in (asked() if asked else run.pending)]
        if run.pending:
            status = JobRepository.WAITING
        elif run.errors:
            status = JobRepository.FAILED
            log.warning("run %s failed: %s", job.id, "; ".join(run.errors))
        else:
            status = JobRepository.DONE
        return self.jobs.finish_run(
            job.id, status=status, waiting_on=waiting,
            error="\n".join(run.errors),
            last_pass=_report(run, ctx, started, len(waiting)),
        )

    def _context(self, user_id: str) -> Context:
        with self._embedder_lock:
            if self._embedder is None:
                self._embedder = get_embedder(self.settings.embeddings_provider,
                                              self.settings.embeddings_model)
        engine = self.engine
        return Context(
            user_id=user_id, llm=self._llm_factory(), embedder=self._embedder,
            engine=engine, sources=SourceRepository(engine),
            topics=TopicRepository(engine), passages=PassageRepository(engine),
            facts=FactRepository(engine), graph=GraphRepository(engine),
            jobs=self.jobs, cards=CardRepository(engine), settings=self.settings,
        )

    # --------------------------------------------------------------- the loop

    def start(self) -> None:
        """Poll in two daemon threads until :meth:`stop`.

        One takes any run. The other takes only plans and texts: a topic's cards are made
        for minutes, and someone who opened the next topic must not wait for them (Р90)."""
        if any(t.is_alive() for t in self._threads):
            return
        self._stop.clear()
        self._threads = [
            threading.Thread(target=self.loop, name="srl-jobs", daemon=True),
            threading.Thread(target=self.loop, kwargs={"quick": True},
                             name="srl-jobs-quick", daemon=True),
        ]
        for thread in self._threads:
            thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        for thread in self._threads:
            thread.join(timeout)

    def loop(self, *, quick: bool = False) -> None:
        log.info("jobs worker started (provider %s)", self.settings.llm_provider)
        while not self._stop.is_set():
            try:
                busy = self.run_once(quick=quick) is not None
            except Exception:  # the database blinked; keep the thread alive
                log.exception("jobs worker tick failed")
                busy = False
            if not busy:
                self._stop.wait(self.settings.job_poll_seconds)


def _report(run, ctx: Context, started: float, waiting: int) -> dict:
    """What one pass did, in the shape ``GET /api/runs/{id}`` shows."""
    usage = ctx.llm.cost_report() if hasattr(ctx.llm, "cost_report") else []
    estimated = any(row.get("estimated") for row in usage)
    money = "projected_usd" if estimated else "usd"
    return {
        "ran": _counts(run.done),
        "skipped": _counts(run.skipped),
        "errors": list(run.errors),
        "waiting": waiting,
        "calls": len(usage),
        "usd": round(sum(row.get(money) or 0.0 for row in usage), 6),
        "usd_estimated": estimated,
        "roles": _by_role(usage, money),
        "critic": dict(run.judged),
        "seconds": round(time.time() - started, 2),
        "provider": getattr(ctx.llm, "name", ""),
    }


def _by_role(usage: list[dict], money: str) -> dict[str, dict]:
    """Each role's model, calls, tokens and price, to compare one model with another."""
    out: dict[str, dict] = {}
    for row in usage:
        one = out.setdefault(str(row.get("role")), {
            "model": row.get("model"), "calls": 0, "input": 0, "output": 0, "usd": 0.0})
        one["calls"] += 1
        one["input"] += sum(row.get(k) or 0 for k in (
            "input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
        one["output"] += row.get("output_tokens") or 0
        one["usd"] = round(one["usd"] + (row.get(money) or 0.0), 6)
    return out


def _counts(kinds: list[str]) -> dict[str, int]:
    out: dict[str, int] = {}
    for kind in kinds:
        out[kind] = out.get(kind, 0) + 1
    return out
