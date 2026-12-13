"""The owner's study activity over time, for the profile screen (REWORK.md Р13, stage 6).

Everything is computed from ``reviews`` — nothing new is stored. Only grades the owner
gave (``source='direct'``) count as activity: a grade derived from a synthesis checklist
or a probe is bookkeeping of the same moment, not another card answered.

**Minutes are an estimate.** Answer time is not recorded, so a review is credited with
the gap since the previous review, capped at ``GAP_CAP`` seconds; the first review of a
sitting (a gap over ``SITTING_BREAK``) gets ``FIRST_CREDIT``. Good enough to compare a
week with the last one, not a stopwatch.

Days are the owner's calendar days: the client sends its UTC offset, as for the daily
new-card limit (``gitbook/study.py``).
"""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

GAP_CAP = 120.0        # one answer is credited at most two minutes
SITTING_BREAK = 600.0  # a longer pause starts a new sitting
FIRST_CREDIT = 30.0
CALENDAR_DAYS = 84     # twelve weeks for the activity calendar
PERIODS = ("week", "month", "year")


def _local(ts: float, shift: timedelta) -> datetime:
    return datetime.fromtimestamp(ts, tz=timezone.utc) + shift


def credited_seconds(times: list[float]) -> list[float]:
    """Seconds credited to each review, ``times`` sorted ascending."""
    out: list[float] = []
    prev: float | None = None
    for ts in times:
        gap = None if prev is None else ts - prev
        out.append(FIRST_CREDIT if gap is None or gap > SITTING_BREAK else min(gap, GAP_CAP))
        prev = ts
    return out


def activity(reviews: list[tuple[str, float]], first_seen: dict[str, float], *,
             now: float, tz_offset_minutes: int = 0, period: str = "week",
             offset: int = 0) -> dict:
    """``reviews`` = ``(card_id, reviewed_at)`` of direct grades; ``first_seen`` = each
    card's first grade ever (what makes a card "new" on that day). ``offset`` steps the
    period back (1 = the week, 30 days or 12 months before); the streak and the
    calendar always end today."""
    if period not in PERIODS:
        raise ValueError(f"period must be one of {', '.join(PERIODS)}")
    if offset < 0:
        raise ValueError("offset must be >= 0")
    shift = timedelta(minutes=tz_offset_minutes)
    today = _local(now, shift).date()
    if period == "year":
        end = today.replace(year=today.year - offset, day=1) if offset else today
    else:
        end = today - timedelta(days=(7 if period == "week" else 30) * offset)
    reviews = sorted(reviews, key=lambda r: r[1])
    credit = credited_seconds([ts for _, ts in reviews])

    per_day_reviews: Counter = Counter()
    per_day_seconds: defaultdict = defaultdict(float)
    for (_, ts), sec in zip(reviews, credit):
        day = _local(ts, shift).date()
        per_day_reviews[day] += 1
        per_day_seconds[day] += sec
    per_day_new: Counter = Counter(_local(ts, shift).date() for ts in first_seen.values())

    if period == "year":
        months = []
        y, m = end.year, end.month
        for _ in range(12):
            months.append((y, m))
            y, m = (y, m - 1) if m > 1 else (y - 1, 12)
        months.reverse()
        buckets = [{
            "start": f"{y:04d}-{m:02d}-01",
            "reviews": sum(n for d, n in per_day_reviews.items() if (d.year, d.month) == (y, m)),
            "minutes": round(sum(s for d, s in per_day_seconds.items()
                                 if (d.year, d.month) == (y, m)) / 60, 1),
            "new": sum(n for d, n in per_day_new.items() if (d.year, d.month) == (y, m)),
        } for y, m in months]
        first_day = datetime(months[0][0], months[0][1], 1).date()
    else:
        span = 7 if period == "week" else 30
        days = [end - timedelta(days=i) for i in range(span - 1, -1, -1)]
        buckets = [{
            "start": d.isoformat(), "reviews": per_day_reviews.get(d, 0),
            "minutes": round(per_day_seconds.get(d, 0.0) / 60, 1), "new": per_day_new.get(d, 0),
        } for d in days]
        first_day = days[0]

    last_day = days[-1] if period != "year" else end
    if period == "year" and offset:   # the year ends with its last month's last day
        nxt = datetime(end.year + (end.month == 12), end.month % 12 + 1, 1).date()
        last_day = nxt - timedelta(days=1)
    in_period = [d for d in per_day_reviews if first_day <= d <= last_day]
    streak, day = 0, today
    if per_day_reviews.get(day, 0) == 0:
        day -= timedelta(days=1)          # today not studied yet does not break a streak
    while per_day_reviews.get(day, 0) > 0:
        streak += 1
        day -= timedelta(days=1)

    calendar = [{"date": (today - timedelta(days=i)).isoformat(),
                 "reviews": per_day_reviews.get(today - timedelta(days=i), 0)}
                for i in range(CALENDAR_DAYS - 1, -1, -1)]
    return {
        "period": period,
        "from": first_day.isoformat(),
        "to": last_day.isoformat(),
        "offset": offset,
        "buckets": buckets,
        "totals": {
            "reviews": sum(b["reviews"] for b in buckets),
            "minutes": round(sum(b["minutes"] for b in buckets), 1),
            "new": sum(b["new"] for b in buckets),
            "active_days": len(in_period),
        },
        "streak": streak,
        "calendar": calendar,
    }
