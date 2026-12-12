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
        self._thread: threading.Thread | None = None

    # ----------------------------------------------------------------- one tick

    def run_once(self) -> object | None:
        """Requeue answered runs, then claim and execute one. Returns the run or None."""
        self.requeue_answered()
        job = self.jobs.claim_run(stale_seconds=self.settings.job_stale_seconds)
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
            run = run_source(ctx, source)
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
        else:
            status = JobRepository.DONE
        return self.jobs.finish_run(
            job.id, status=status, waiting_on=waiting,
            error="\n".join(run.errors),
            last_pass=_report(run, ctx, started, len(waiting)),
        )

    def _context(self, user_id: str) -> Context:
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

    def start(self) -> threading.Thread:
        """Poll in a daemon thread until :meth:`stop`."""
        if self._thread is not None and self._thread.is_alive():
            return self._thread
        self._stop.clear()
        self._thread = threading.Thread(target=self.loop, name="srl-jobs", daemon=True)
        self._thread.start()
        return self._thread

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout)

    def loop(self) -> None:
        log.info("jobs worker started (provider %s)", self.settings.llm_provider)
        while not self._stop.is_set():
            try:
                busy = self.run_once() is not None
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
        "seconds": round(time.time() - started, 2),
        "provider": getattr(ctx.llm, "name", ""),
    }


def _counts(kinds: list[str]) -> dict[str, int]:
    out: dict[str, int] = {}
    for kind in kinds:
        out[kind] = out.get(kind, 0) + 1
    return out
