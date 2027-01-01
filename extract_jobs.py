"""Files being read on "Add material", apart from the request that brought them (Р93).

A phone on 4G loses its connection when it moves between cells. If the text came back in the
answer to the upload, every such loss would throw away the file too. So the upload only hands
the file over; the reading goes on here whatever happens to the connection, and the app asks for
the result by the id it chose itself before sending: after a break it can find out whether the
file had arrived.

Kept in memory: the app runs as one process, a file is read in seconds to minutes, and after a
restart the app is told "no such file" and sends it again.
"""

from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field

from extract import ExtractError, extract_file

log = logging.getLogger("srl.api")

KEEP_SECONDS = 15 * 60
"""How long a finished result waits for the app."""
MAX_PER_USER = 3
"""Files of one person held at once; an older one is dropped."""


class Cancelled(Exception):
    """The person closed the upload screen: stop at the next page."""


@dataclass
class Job:
    user_id: str
    size: int
    started: float = field(default_factory=time.time)
    finished: float | None = None
    page: int = 0
    pages: int = 0
    ocr: bool = False
    result: dict | None = None
    error: str = ""
    cancelled: bool = False
    future: Future | None = None

    def out(self) -> dict:
        status = "reading" if self.finished is None else "failed" if self.error else "done"
        return {"status": status, "page": self.page, "pages": self.pages, "ocr": self.ocr,
                "result": self.result, "error": self.error}


class ExtractJobs:
    def __init__(self, workers: int = 2) -> None:
        self._jobs: dict[tuple[str, str], Job] = {}
        self._lock = threading.Lock()
        self._pool = ThreadPoolExecutor(workers, thread_name_prefix="srl-extract")

    def start(self, user_id: str, job_id: str, name: str, data: bytes, ctype: str) -> Job:
        """Begin reading; the same id again is the same file, sent twice."""
        with self._lock:
            self._sweep()
            if (found := self._jobs.get((user_id, job_id))) is not None:
                return found
            mine = [k for k in self._jobs if k[0] == user_id]
            for key in mine[:max(0, len(mine) - MAX_PER_USER + 1)]:
                self._drop(key)
            job = self._jobs[(user_id, job_id)] = Job(user_id, len(data))
            job.future = self._pool.submit(self._read, job, name, data, ctype)
            return job

    def get(self, user_id: str, job_id: str) -> Job | None:
        with self._lock:
            self._sweep()
            return self._jobs.get((user_id, job_id))

    def cancel(self, user_id: str, job_id: str) -> None:
        with self._lock:
            self._drop((user_id, job_id))

    def _drop(self, key: tuple[str, str]) -> None:
        job = self._jobs.pop(key, None)
        if job is not None:
            job.cancelled = True
            if job.future is not None:
                job.future.cancel()

    def _sweep(self) -> None:
        old = time.time() - KEEP_SECONDS
        for key in [k for k, j in self._jobs.items() if j.finished and j.finished < old]:
            del self._jobs[key]

    def _read(self, job: Job, name: str, data: bytes, ctype: str) -> None:
        def on_page(page: int, pages: int, ocr: bool) -> None:
            if job.cancelled:
                raise Cancelled
            job.page, job.pages, job.ocr = page, pages, ocr

        what = f"a file of {job.size} bytes, {ctype[:80]!r}"
        try:
            job.result = extract_file(name, data, ctype, on_page=on_page).out()
            log.warning("extracted %s: %d pages, %d characters, %.1f s", what, job.pages,
                        job.result["chars"], time.time() - job.started)
        except Cancelled:
            log.warning("extract cancelled: %s", what)
        except ExtractError as error:
            cause = error.__cause__
            log.warning("extract refused %s: %s%s", what, error,
                        f" ({type(cause).__name__}: {str(cause)[:300]})" if cause else "")
            job.error = str(error)
        except Exception:
            log.exception("extract crashed on %s", what)
            job.error = "Could not read the file."
        job.finished = time.time()
