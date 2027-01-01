"""Files being read on "Add material", apart from the request that brought them (Р93).

A phone on 4G loses its connection when it moves between cells. If the text came back in the
answer to the upload, every such loss would throw away the file too. So the upload only hands
the file over; the reading goes on here whatever happens to the connection, and the app asks how
it goes by the id it chose itself before sending: after a break it can find out whether the file
had arrived. The text itself never goes to the phone: the material is made from it here (Р95).

Kept in memory: the app runs as one process, a file is read in seconds to minutes, and after a
restart the app is told "no such file" and sends it again.
"""

from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Callable

from extract import ExtractError, Extracted, extract_file, extract_url

log = logging.getLogger("srl.api")

KEEP_SECONDS = 15 * 60
"""How long a finished result waits for the app."""
MAX_PER_USER = 30
"""Files of one person held at once, read ones too: several can make one material."""
MAX_READING = 3
"""…and of them not read yet, so held whole. Over either number the oldest is dropped."""


class Cancelled(Exception):
    """The person closed the upload screen: stop at the next page."""


@dataclass
class Job:
    user_id: str
    started: float = field(default_factory=time.time)
    finished: float | None = None
    page: int = 0
    pages: int = 0
    ocr: bool = False
    result: Extracted | None = None
    error: str = ""
    cancelled: bool = False
    future: Future | None = None

    def out(self) -> dict:
        status = "reading" if self.finished is None else "failed" if self.error else "done"
        return {"status": status, "page": self.page, "pages": self.pages, "ocr": self.ocr,
                "error": self.error}


class ExtractJobs:
    def __init__(self, workers: int = 2) -> None:
        self._jobs: dict[tuple[str, str], Job] = {}
        self._lock = threading.Lock()
        self._pool = ThreadPoolExecutor(workers, thread_name_prefix="srl-extract")

    def start(self, user_id: str, job_id: str, name: str, data: bytes, ctype: str) -> Job:
        """Begin reading; the same id again is the same file, sent twice."""
        return self._start(user_id, job_id, f"a file of {len(data)} bytes, {ctype[:80]!r}",
                           lambda on_page: extract_file(name, data, ctype, on_page=on_page))

    def start_link(self, user_id: str, job_id: str, url: str) -> Job:
        return self._start(user_id, job_id, "a Google Docs link", lambda on_page: extract_url(url))

    def _start(self, user_id: str, job_id: str, what: str,
               read: Callable[[Callable], Extracted]) -> Job:
        with self._lock:
            self._sweep()
            if (found := self._jobs.get((user_id, job_id))) is not None:
                return found
            mine = [k for k in self._jobs if k[0] == user_id]
            unread = [k for k in mine if self._jobs[k].finished is None]
            for key in {*mine[:max(0, len(mine) - MAX_PER_USER + 1)],
                        *unread[:max(0, len(unread) - MAX_READING + 1)]}:
                self._drop(key)
            job = self._jobs[(user_id, job_id)] = Job(user_id)
            job.future = self._pool.submit(self._read, job, what, read)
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

    def _read(self, job: Job, what: str, read: Callable[[Callable], Extracted]) -> None:
        def on_page(page: int, pages: int, ocr: bool) -> None:
            if job.cancelled:
                raise Cancelled
            job.page, job.pages, job.ocr = page, pages, ocr

        try:
            job.result = read(on_page)
            log.warning("extracted %s: %d characters, %.1f s", what,
                        len(job.result.text), time.time() - job.started)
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
