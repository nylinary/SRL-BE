"""Profile activity, pure (no database): `python tests/test_activity.py`.

- minutes are credited per answer from the gap to the previous one, capped, and a new
  sitting starts after a long pause;
- days are the owner's local days (the UTC offset moves a late-evening answer);
- week/month are per day, year per month; new cards are counted on their first grade;
- the streak survives a today with nothing done yet, and breaks on a missed day.
"""

from __future__ import annotations

import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from gitbook.activity import activity, credited_seconds  # noqa: E402

failures: list[str] = []


def check(label: str, condition: bool, detail: str = "") -> None:
    print(f"  {'ok  ' if condition else 'FAIL'} {label} {'' if condition else detail}")
    if not condition:
        failures.append(label)


def ts(s: str) -> float:
    return datetime.fromisoformat(s).replace(tzinfo=timezone.utc).timestamp()


print("minutes")
check("first answer of a sitting, then gaps, capped",
      credited_seconds([0, 20, 400, 2000]) == [30.0, 20.0, 120.0, 30.0], str(credited_seconds([0, 20, 400, 2000])))

NOW = ts("2026-12-13T12:00:00")
rows = [("a", ts("2026-12-13T09:00:00")), ("b", ts("2026-12-13T09:00:40")),
        ("a", ts("2026-12-12T21:30:00")),                       # 04:30 next day at +7
        ("c", ts("2026-12-11T10:00:00")), ("c", ts("2026-11-02T10:00:00"))]
first = {"a": ts("2026-12-12T21:30:00"), "b": ts("2026-12-13T09:00:40"), "c": ts("2026-11-02T10:00:00")}

print("a week")
w = activity(rows, first, now=NOW, period="week")
by = {b["start"]: b for b in w["buckets"]}
check("seven days ending today", len(w["buckets"]) == 7 and w["to"] == "2026-12-13")
check("answers per day", by["2026-12-13"]["reviews"] == 2 and by["2026-12-12"]["reviews"] == 1)
check("minutes per day", by["2026-12-13"]["minutes"] == round(70 / 60, 1), str(by["2026-12-13"]))
check("new cards on their first grade", by["2026-12-13"]["new"] == 1 and by["2026-12-12"]["new"] == 1)
check("totals", w["totals"]["reviews"] == 4 and w["totals"]["active_days"] == 3, str(w["totals"]))
check("streak 11–13 Dec", w["streak"] == 3, str(w["streak"]))

print("the owner's day")
e = activity(rows, first, now=NOW, tz_offset_minutes=420, period="week")
be = {b["start"]: b for b in e["buckets"]}
check("21:30 UTC is the next day at +7", be["2026-12-13"]["reviews"] == 3 and be["2026-12-12"]["reviews"] == 0)
check("a missed day breaks the streak", e["streak"] == 1, str(e["streak"]))

print("a year")
y = activity(rows, first, now=NOW, period="year")
check("twelve months ending this one", len(y["buckets"]) == 12 and y["buckets"][-1]["start"] == "2026-12-01")
check("per month", y["buckets"][-1]["reviews"] == 4 and y["buckets"][-2]["reviews"] == 1)

print("a period back")
pw = activity(rows, first, now=NOW, period="week", offset=1)
check("the week before", pw["from"] == "2026-11-30" and pw["to"] == "2026-12-06" and pw["offset"] == 1, f"{pw['from']}..{pw['to']}")
check("nothing that week", pw["totals"]["reviews"] == 0)
check("streak and calendar still end today", pw["streak"] == 3 and pw["calendar"][-1]["date"] == "2026-12-13")
pm = activity(rows, first, now=NOW, period="month", offset=1)
check("thirty days before", pm["to"] == "2026-11-13" and pm["totals"]["reviews"] == 1, f"{pm['to']} {pm['totals']}")
py = activity(rows, first, now=NOW, period="year", offset=1)
check("the twelve months before", py["buckets"][-1]["start"] == "2025-12-01" and py["to"] == "2025-12-31"
      and py["totals"]["reviews"] == 0, f"{py['from']}..{py['to']}")

print("streak with nothing today")
s = activity([("a", ts("2026-12-12T10:00:00"))], {}, now=NOW, period="week")
check("yesterday still counts", s["streak"] == 1)
check("calendar is twelve weeks", len(s["calendar"]) == 84 and s["calendar"][-1]["date"] == "2026-12-13")
try:
    activity([], {}, now=NOW, period="decade")
    check("an unknown period is refused", False)
except ValueError:
    check("an unknown period is refused", True)

print()
if failures:
    print(f"{len(failures)} FAILED")
    sys.exit(1)
print("all activity checks passed")
