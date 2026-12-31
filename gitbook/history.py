"""How the knowledge map grew and lit up over time: the replay behind the map's timeline.

Nothing new is stored. Each card's FSRS states are rebuilt from ``reviews`` and the topics'
progress is worked out, exactly as ``gitbook/graph.py`` does for "now", at evenly spaced
steps of the track between the first topic added and now.

**The track has two kinds of stretches.** While topics are being added (``batches``) the
calendar stands still, so the map is seen growing; the rest is the learning.

**The pace of the learning.** The moments are not evenly spaced in time: a month's break would
be a month of nothing on the screen, and an evening that lit twenty topics one flash. Nor are
they spaced by activity alone, or the dates under the track would mean little. The stretch is
shared out: ``TIME_SHARE`` of it by the calendar, ``LIGHT_SHARE`` evenly between the topics
lighting up for the first time (so they light one after another, not all at once), and the
rest evenly between the answers.
"""

from __future__ import annotations

import math
from bisect import bisect_right
from typing import NamedTuple

FRAMES = 120             # at least; a long track has STEPS_A_SECOND of them
STEPS_A_SECOND = 12
TIME_SHARE = 0.4
LIGHT_SHARE = 0.45

# Topics added less than this many seconds after one another came together; so do more
# distant ones when there would be more batches than this.
TOGETHER = 3600.0
MAX_BATCHES = 40
MAX_GROWING = 10.0       # seconds of the replay all the batches take, at most


class Moment(NamedTuple):
    at: float        # the date this frame shows
    events: int      # how many of the events have happened by it


class Track(NamedTuple):
    moments: list[Moment]
    spans: list[tuple[float, float]]     # where on the track (0 to 1) each batch is added
    seconds: float                       # how long the replay runs


def replay_seconds(stars: int) -> float:
    """How long the learning takes: 1.5 s for a topic or a few, never over 10 s."""
    return min(10.0, max(1.5, 1.3 * math.sqrt(stars)))


def growing_seconds(counts: list[int]) -> list[float]:
    """How long each batch of so many topics takes to be added."""
    out = [min(3.4, 0.45 + 0.18 * math.sqrt(n)) for n in counts]
    return [s * min(1.0, MAX_GROWING / sum(out)) for s in out]


def batches(born: dict[str, float]) -> list[tuple[float, list[str]]]:
    """The topics that came together: ``(when the first of them did, their ids)``."""
    order = sorted(born, key=lambda t: (born[t], t))
    gap = TOGETHER
    while True:
        out: list[tuple[float, list[str]]] = []
        before = -math.inf
        for topic_id in order:
            if born[topic_id] - before < gap:
                out[-1][1].append(topic_id)
            else:
                out.append((born[topic_id], [topic_id]))
            before = born[topic_id]
        if len(out) <= MAX_BATCHES:
            return out
        gap *= 2


def pace(events: list[tuple[float, int]], now: float,
         added: list[tuple[float, int]] = ()) -> Track:
    """The moment each of the equal steps of the track shows.

    ``events`` = ``(time, topics lit for the first time)`` per answer, sorted by time and
    beginning with the first answer that lit anything; ``added`` = ``(time, topics)`` per
    batch, sorted too. An event is shown once the track has passed its whole share, so frame
    0 has none of them and the last frame all. Topics added at the moment of an event come
    before it.
    """
    if not events:
        return Track([], [], 0.0)
    start = min(events[0][0], added[0][0]) if added else events[0][0]
    span = max(now - start, 0.0)
    lights = sum(lit for _, lit in events)
    time_share = TIME_SHARE if span > 0 else 0.0
    light_share = LIGHT_SHARE if lights else 0.0
    answer_share = 1.0 - TIME_SHARE - LIGHT_SHARE
    total = time_share + light_share + answer_share

    def by_time(ts: float) -> float:
        return time_share * (min(ts, now) - start) / span if span > 0 else 0.0

    # Where on the stretch of learning each event has been fully shown, and each batch comes.
    after, done = [], 0.0
    stops: list[float] = []
    for ts, lit in events:
        while len(stops) < len(added) and added[len(stops)][0] <= ts:
            stops.append(done + by_time(added[len(stops)][0]))
        done += answer_share / len(events)
        if lights:
            done += light_share * lit / lights
        after.append(done + by_time(ts))
    stops += [done + by_time(ts) for ts, _ in added[len(stops):]]

    def moment(spot: float) -> Moment:
        k = bisect_right(after, spot)
        if k == 0:
            at = start + (spot / time_share * span if span > 0 else 0.0)
        else:
            at = events[k - 1][0]
            if span > 0:
                at += (spot - after[k - 1]) / time_share * span
        # Inside the next event's own share the calendar stands still.
        return Moment(min(at, events[k][0] if k < len(events) else now), k)

    learning = replay_seconds(lights)
    growing = growing_seconds([n for _, n in added]) if added else []
    seconds = learning + sum(growing)
    spans, passed = [], 0.0
    for stop, took in zip(stops, growing):
        begins = stop / total * learning + passed
        spans.append((begins / seconds, (begins + took) / seconds))
        passed += took

    frames = max(FRAMES, round(seconds * STEPS_A_SECOND))
    out = []
    for i in range(frames):
        spot, held = seconds * i / frames, None
        for (begins, ends), took, (ts, _), stop in zip(spans, growing, added, stops):
            if i / frames >= ends:
                spot -= took
            elif i / frames >= begins:
                held = Moment(ts, bisect_right(after, stop))
        out.append(held or moment(max(0.0, spot) / learning * total))
    return Track([*out, Moment(now, len(events))], spans, seconds)
