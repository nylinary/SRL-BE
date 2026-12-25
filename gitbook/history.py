"""How the knowledge map lit up over time: the replay behind the map's timeline.

Nothing new is stored. Each card's FSRS states are rebuilt from ``reviews`` and the topics'
progress is worked out, exactly as ``gitbook/graph.py`` does for "now", at ``FRAMES + 1``
moments between the first star lighting up and now.

**The pace.** The moments are not evenly spaced in time: a month's break would be a month of
nothing on the screen, and an evening that lit twenty topics one flash. Nor are they spaced
by activity alone, or the dates under the track would mean little. The track is shared out:
``TIME_SHARE`` of it by the calendar, ``LIGHT_SHARE`` evenly between the topics lighting up
for the first time (so they light one after another, not all at once), and the rest evenly
between the answers. Every frame is the same step along that track.
"""

from __future__ import annotations

from bisect import bisect_right
from typing import NamedTuple

FRAMES = 120
TIME_SHARE = 0.4
LIGHT_SHARE = 0.45


class Moment(NamedTuple):
    at: float        # the date this frame shows
    events: int      # how many of the events have happened by it


def pace(events: list[tuple[float, int]], now: float, frames: int = FRAMES) -> list[Moment]:
    """The moment each of ``frames + 1`` equal steps of the track shows.

    ``events`` = ``(time, topics lit for the first time)`` per answer, sorted by time and
    beginning with the first answer that lit anything. An event is shown once the track has
    passed its whole share, so frame 0 has none of them and the last frame all.
    """
    if not events:
        return []
    start = events[0][0]
    span = max(now - start, 0.0)
    lights = sum(lit for _, lit in events)
    time_share = TIME_SHARE if span > 0 else 0.0
    light_share = LIGHT_SHARE if lights else 0.0
    answer_share = 1.0 - TIME_SHARE - LIGHT_SHARE
    total = time_share + light_share + answer_share

    def by_time(ts: float) -> float:
        return time_share * (min(ts, now) - start) / span if span > 0 else 0.0

    # Where on the track each event has been fully shown.
    after, done = [], 0.0
    for ts, lit in events:
        done += answer_share / len(events)
        if lights:
            done += light_share * lit / lights
        after.append(done + by_time(ts))

    out = []
    for i in range(frames + 1):
        spot = total * i / frames
        k = len(events) if i == frames else bisect_right(after, spot)
        if i == frames:
            at = now
        elif k == 0:
            at = start
        else:
            at = events[k - 1][0]
            if span > 0:
                at += (spot - after[k - 1]) / time_share * span
            # Inside the next event's own share the calendar stands still.
            at = min(at, events[k][0] if k < len(events) else now)
        out.append(Moment(at, k))
    return out
