"""How much of a stored sleep session's window was actually spent sleeping.

Health Auto Export's aggregated sleep (*Aggregate Data* on) is one summary per
day: ``sleepStart`` is the first asleep moment, ``sleepEnd`` the last, and the
stage hours are summed over everything in between. A nap taken hours after
waking is folded into the same row, so its window runs from the evening before
to the end of the nap, e.g. 22:10–13:50 for a 7.0 h night plus a 1.0 h nap. A
reader that treats that window as one asleep stretch (Body Battery charging
at the sleep rate) would charge the whole morning.

Rows folded from per-stage segments (``from_segments``) have exact windows: the
fold splits periods at ``SLEEP_SESSION_GAP``. For aggregated rows the gap's
position is unknown, so the best available bound is the recorded time itself:
``total_sleep_h + awake_h`` from ``sleep_start``. Pure, DB-free.
"""

from __future__ import annotations

import datetime as dt

# A window longer than sleep + awake time by more than this holds a gap the
# summary cannot place (typically a merged nap). Smaller excesses (the Watch
# briefly off during the night) are left alone.
SLEEP_WINDOW_SLACK = dt.timedelta(hours=1)


def window_excess(
    sleep_start: dt.datetime | None,
    sleep_end: dt.datetime | None,
    total_sleep_h: float | None,
    awake_h: float | None,
) -> dt.timedelta | None:
    """Window length minus recorded sleep + awake time; ``None`` if unknown."""
    if sleep_start is None or sleep_end is None or total_sleep_h is None:
        return None
    recorded = dt.timedelta(hours=total_sleep_h + (awake_h or 0.0))
    return (sleep_end - sleep_start) - recorded


def has_merged_gap(
    sleep_start: dt.datetime | None,
    sleep_end: dt.datetime | None,
    total_sleep_h: float | None,
    awake_h: float | None,
    from_segments: bool,
) -> bool:
    """True for an aggregated row whose window spans more than its recorded time
    by over ``SLEEP_WINDOW_SLACK`` — a gap (usually a later nap) folded in."""
    if from_segments:
        return False
    excess = window_excess(sleep_start, sleep_end, total_sleep_h, awake_h)
    return excess is not None and excess > SLEEP_WINDOW_SLACK


def capped_sleep_end(
    sleep_start: dt.datetime,
    sleep_end: dt.datetime,
    total_sleep_h: float | None,
    awake_h: float | None,
    from_segments: bool,
) -> dt.datetime:
    """``sleep_end``, or for a row with a merged gap ``sleep_start`` plus the
    recorded sleep + awake time. An approximation: it assumes the extra sleep
    came after the main one (a nap later in the day), as it usually does."""
    if not has_merged_gap(sleep_start, sleep_end, total_sleep_h, awake_h, from_segments):
        return sleep_end
    return sleep_start + dt.timedelta(hours=total_sleep_h + (awake_h or 0.0))
