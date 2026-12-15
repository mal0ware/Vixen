"""When a scheduled post should run, including after Vixen was offline.

Catch-up policy, the same for every scheduled job:
- A one-off post that is late by no more than `grace` runs now, marked late.
- A one-off post that is later than that is skipped and reported, not posted
  hours out of context.
- A repeating post never floods: however many runs were missed, it runs at
  most once now (if the latest missed run is within `grace`) and then moves
  to the next future slot.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

DEFAULT_GRACE = timedelta(minutes=30)


@dataclass(frozen=True)
class Decision:
    run_now: bool
    late: bool
    skipped_runs: int
    next_due: datetime | None  # None: the job is finished


def decide(
    due: datetime,
    now: datetime,
    repeat: timedelta | None = None,
    grace: timedelta = DEFAULT_GRACE,
) -> Decision:
    if now < due:
        return Decision(False, False, 0, due)
    if repeat is None or repeat <= timedelta(0):
        on_time = now - due <= grace
        return Decision(on_time, on_time and now > due, 0 if on_time else 1, None)
    missed = int((now - due) / repeat)  # whole periods since `due`
    latest = due + missed * repeat  # most recent slot that has passed
    run = now - latest <= grace
    next_due = latest + repeat
    skipped = missed + (0 if run else 1)
    return Decision(run, run and now > latest, skipped, next_due)


def parse_every(text: str) -> timedelta | None:
    """'30m', '2h', '1d', '1w', or 'never'/'' for a one-off."""
    text = text.strip().lower()
    if text in ("", "never", "once", "none"):
        return None
    units = {"m": "minutes", "h": "hours", "d": "days", "w": "weeks"}
    if len(text) < 2 or text[-1] not in units or not text[:-1].isdigit():
        raise ValueError("use a number and a unit, like 30m, 2h, 1d or 1w")
    n = int(text[:-1])
    if n <= 0:
        raise ValueError("the interval must be positive")
    delta = timedelta(**{units[text[-1]]: n})
    if delta < timedelta(minutes=10):
        raise ValueError("the shortest repeat is 10 minutes")
    return delta
