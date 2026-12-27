# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Mike O'Toole
"""The daily quiet window: a stretch of the day in which no copy is STARTED.

`PULLBACKUP_QUIET_WINDOW` (e.g. `01:00-08:00`, wall-clock times in the app's
schedule time zone, `settings.tzinfo`, the zone cron schedules use). The window
may wrap midnight (`22:00-06:00`). Empty (the default) is off.

Only the dispatcher asks (`dispatcher.dispatch_due`), the one place that turns
retained due work into a run, so every AUTOMATIC start (scheduled occurrence,
retry, catch-up after restart, queued follow-up) is held the same way. A held
row stays debt: no attempt is spent, `due_at` is untouched, and several
occurrences that arrive meanwhile are already one coalesced row per task, so it
runs once after the window. Manual run-now goes through `runner.admit_run`, not
the dispatcher, and is never held. A run already started is never touched.

Instants, not wall times: a window is evaluated as UTC intervals built from the
local wall times, so a DST change shortens or lengthens it exactly as the clock
does (a wall time skipped by spring-forward lands on the instant after the
gap; a repeated wall time of fall-back opens a window in each repetition).

Crossing rule: an automatic start OUTSIDE the window is also held while the
task's last successful run duration says it would run into the next window's
start (`crossing_hold_end`); it starts after that window. A task whose last
duration is longer than the whole free period between two windows is never
held for this (it could never fit, so it would starve); no history, a manual
run and an empty setting are unaffected, and a run already going is never
touched.
"""
from datetime import date, datetime, time, timedelta, timezone
from typing import Optional

from ..config import settings, parse_quiet_window

WAIT_REASON = "quiet_window"


def _instants(day: date, minute: int, tz) -> tuple[datetime, datetime]:
    """UTC instants of local wall time `minute` on `day`: (first, second) fold.

    A repeated wall time (fall-back) has two distinct instants. A wall time that
    does not exist (spring-forward gap) has one: both are the instant after the
    gap, so it is not stretched backwards over the gap.
    """
    naive = datetime.combine(day, time(minute // 60, minute % 60))
    first = naive.replace(tzinfo=tz, fold=0).astimezone(timezone.utc)
    second = naive.replace(tzinfo=tz, fold=1).astimezone(timezone.utc)
    exists = first.astimezone(tz).replace(tzinfo=None) == naive
    return (first, second) if exists else (first, first)


def longest_seconds(spec: Optional[str] = None) -> int:
    """Longest a window can hold, in seconds (nominal length + one DST hour); 0 when off."""
    parsed = parse_quiet_window(settings.quiet_window if spec is None else spec)
    if parsed is None:
        return 0
    start, end = parsed
    return ((end - start) % 1440) * 60 + 3600


def holding_window(instant: datetime, spec: Optional[str] = None) -> Optional[tuple[datetime, datetime]]:
    """(start, end) UTC of the earliest window that ends after `instant`, or None if off.

    The window an occurrence owed at `instant` waits for: the one open at that
    instant, else the next one to open.
    """
    parsed = parse_quiet_window(settings.quiet_window if spec is None else spec)
    if parsed is None:
        return None
    start, end = parsed
    tz = settings.tzinfo
    if instant.tzinfo is None:
        instant = instant.replace(tzinfo=timezone.utc)
    instant = instant.astimezone(timezone.utc)
    today = instant.astimezone(tz).date()
    wraps = end < start
    found: list[tuple[datetime, datetime]] = []
    for offset in (-1, 0, 1, 2):
        day = today + timedelta(days=offset)
        starts = _instants(day, start, tz)
        ends = _instants(day + timedelta(days=1 if wraps else 0), end, tz)
        for fold in (0, 1):
            if ends[fold] > instant and starts[fold] < ends[fold]:
                found.append((starts[fold], ends[fold]))
    if not found:
        return None
    first = min(found, key=lambda w: w[1])
    # Fall-back repeats a wall time: fold intervals overlapping the earliest one
    # are the SAME window, and (like `window_end`, which the dispatcher holds
    # by) it lasts until the latest of their ends.
    latest = max((w[1] for w in found if w[0] < first[1]), default=first[1])
    return (first[0], max(latest, first[1]))


def window_end(now: datetime, spec: Optional[str] = None) -> Optional[datetime]:
    """When the quiet window containing `now` ends (UTC), or None if `now` is outside / off."""
    parsed = parse_quiet_window(settings.quiet_window if spec is None else spec)
    if parsed is None:
        return None
    start, end = parsed
    tz = settings.tzinfo
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    now = now.astimezone(timezone.utc)
    today = now.astimezone(tz).date()
    wraps = end < start
    best: Optional[datetime] = None
    for offset in (-1, 0, 1):
        day = today + timedelta(days=offset)
        starts = _instants(day, start, tz)
        ends = _instants(day + timedelta(days=1 if wraps else 0), end, tz)
        for fold in (0, 1):
            if starts[fold] <= now < ends[fold] and (best is None or ends[fold] > best):
                best = ends[fold]
    return best


def crossing_hold_end(now: datetime, duration: Optional[float], spec: Optional[str] = None) -> Optional[datetime]:
    """When to hold an automatic start OUTSIDE the window because it cannot finish first.

    `duration` is the task's last successful run duration in seconds. Returns the
    end (UTC) of the next window when a start at `now` would run into that
    window's start, else None. None too (start as now) when the window is off,
    `now` is inside it (the window hold owns that), there is no usable history,
    or the task is longer than the whole free period between two windows: it
    could never fit, so holding it would only starve it.
    """
    if duration is None or duration <= 0:
        return None
    if window_end(now, spec) is not None:
        return None
    nxt = holding_window(now, spec)
    if nxt is None:
        return None
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    if now + timedelta(seconds=duration) <= nxt[0]:
        return None
    after = holding_window(nxt[1], spec)
    if after is None or duration > (after[0] - nxt[1]).total_seconds():
        return None
    return nxt[1]
