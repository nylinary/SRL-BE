"""Social sign-in that the app collects by polling, for Expo Go (dev only).

Android browsers did not hand the OAuth callback's ``exp://``/``srl://`` link back to
Expo Go (Firefox stayed on a blank tab, 17–18.12), so Expo Go takes the token another
way: it asks for a poll id, opens the provider's page with ``?poll=<id>``, and polls
``/api/auth/poll/<id>`` until the callback has left the token there. One process
(uvicorn without workers), so a dict is enough; entries live 10 minutes.

Only where ``MOBILE_DEV_REDIRECTS`` is on: whoever holds a poll id gets the session of
whoever signs in with it, so it must not exist in prod.
"""

from __future__ import annotations

import secrets
import threading
import time

TTL = 600

_lock = threading.Lock()
_entries: dict[str, tuple[float, str | None]] = {}   # id -> (expires_at, token or None)


def _sweep(now: float) -> None:
    for key in [k for k, (exp, _) in _entries.items() if exp < now]:
        del _entries[key]


def start() -> str:
    now = time.time()
    poll_id = secrets.token_urlsafe(32)
    with _lock:
        _sweep(now)
        _entries[poll_id] = (now + TTL, None)
    return poll_id


def known(poll_id: str | None) -> bool:
    if not poll_id:
        return False
    with _lock:
        _sweep(time.time())
        return poll_id in _entries


def deliver(poll_id: str, token: str) -> bool:
    with _lock:
        entry = _entries.get(poll_id)
        if not entry or entry[0] < time.time():
            return False
        _entries[poll_id] = (entry[0], token)
        return True


def collect(poll_id: str) -> tuple[bool, str | None]:
    """(still known, token). The token is handed out once."""
    with _lock:
        _sweep(time.time())
        entry = _entries.get(poll_id)
        if not entry:
            return False, None
        if entry[1] is None:
            return True, None
        del _entries[poll_id]
        return True, entry[1]
