# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Mike O'Toole
"""Successful-backup freshness: ONE projection for the API, the UI and Kuma.

The question is "is the newest SUCCESSFUL backup recent enough for this
schedule?". It is deliberately not "did the last attempt work" (a failed retry
says nothing about the success before it) and not "is the scheduler alive"
(`scheduler.liveness` is independent, and a healthy scheduler running failing
or queued work must never make a stale backup look healthy).

The contract is documented in docs/freshness.md. In one paragraph:

* An OCCURRENCE is a cron firing as the live APScheduler trigger computes it
  (`due.next_occurrence`, zone-aware, both DST folds). It is COVERED by a
  success whose `started_at` is at or after it (less the one-second early-tick
  tolerance the scheduler already uses). The earliest uncovered occurrence
  that is already in the past is the debt; its DEADLINE is that occurrence plus
  a bounded GRACE.
* GRACE = slack + allowance. slack is 10 % of the cycle clamped to
  [10 min, 2 h]; allowance is 1.5 x the longest of the last ten successful
  durations (half a cycle when there is no history), never more than half a
  cycle. Both are bounded, so grace stays below a whole cycle for every cycle
  of an hour or more: a missed daily or weekly obligation cannot hide.
* QUEUE ALLOWANCE. A legitimately queued obligation (same-source /
  destination / global-capacity wait behind a healthy peer) may carry ONE
  finite, frozen extra allowance: the dispatcher computes it once per
  occurrence from the blocker's successful-duration history and persists it
  on the due row (`queue_grace_seconds` for `queue_grace_for`). It is capped
  per cadence (`queue_allowance_cap`), applies only while the row is `due` or
  `dispatched` with no failed attempt, and no projection, tick, retry,
  heartbeat or restart can move it. The deadline is
  `occurrence + grace + allowance`; stale beyond it. Never renews a success.
* Before the deadline an owed backup is `delayed`; after it, `stale`. Only
  `stale` is a Kuma DOWN. Attempts, retries, queue state and active runs
  choose the human-readable REASON; none of them moves the deadline or renews
  the success.

Nothing in this module reads the wall clock: callers pass `now`.
"""
from dataclasses import dataclass
from dataclasses import replace
import os
from datetime import datetime, timedelta
from typing import Iterable, Optional

from sqlmodel import Session, select

from ..models import DestinationObservation, Run, RunState, Task, TaskDue
from . import cadence, capacity, due, quiet_window, source_snapshot

# States of the projection.
CAPACITY_REASON = capacity.WAIT_REASON  # "destination_capacity"
FRESH = "fresh"
NOT_YET_DUE = "not_yet_due"
DELAYED = "delayed"
STALE = "stale"
DISABLED = "disabled"
STATES = (FRESH, NOT_YET_DUE, DELAYED, STALE, DISABLED)
# rsync destination contradicts the latest success (see destination_reason_for).
DESTINATION_MISSING = "destination_missing"
DESTINATION_UNREADABLE = "destination_unreadable"

# What Kuma is told per state. `None` means "push nothing": the monitor keeps
# whatever it last knew and its own expiry is the dead-man backstop.
KUMA_STATUS = {FRESH: "up", NOT_YET_DUE: None, DELAYED: None, STALE: "down", DISABLED: None}

SLACK_FLOOR_SECONDS = 600
SLACK_CEILING_SECONDS = 7200
SLACK_FRACTION = 0.10
ALLOWANCE_MULTIPLIER = 1.5
# Successful durations considered when sizing the allowance.
DURATION_SAMPLES = 10
# Added to the Kuma backstop so a 25-hour DST day cannot expire the monitor
# before the projection (which walks real occurrences) has spoken.
KUMA_DST_MARGIN_SECONDS = 3600
# Queue allowance: per blocker 1.5 x its longest recent success (floor below),
# summed over blockers, never more than a quarter cycle nor 6 h. With the
# existing grace this keeps the worst deadline below one whole cycle (>= 1 h).
QUEUE_CAP_FRACTION = 0.25
QUEUE_CAP_CEILING_SECONDS = 6 * 3600
QUEUE_FLOOR_SECONDS = 300

# due.py status -> why the backup is still owed. Every production status has a
# row (tests derive the set from due.py).
DUE_STATUS_REASON = {
    due.DUE: "queued",
    due.DISPATCHED: "running",
    due.RETRY: "retrying",
    due.EXHAUSTED: "retries_exhausted",
    due.BLOCKED: "blocked",
}
# Terminal non-success RunStates and what they explain. pending/running are
# "active"; success is the thing being measured.
ATTEMPT_REASON = {
    RunState.failed: "last_attempt_failed",
    RunState.cancelled: "last_attempt_cancelled",
}


@dataclass(frozen=True)
class SuccessInfo:
    run_id: int
    started_at: datetime
    finished_at: datetime
    # Source-snapshot run: the snapshot time, the time its DATA is as of (the
    # run's `finished_at` is later, and no data newer than the snapshot exists).
    # None: the run copied the live folder, so `finished_at` is the data time.
    data_at: Optional[datetime] = None


@dataclass(frozen=True)
class Freshness:
    state: str
    reason: str
    kuma_status: Optional[str]
    # fresh: the NEXT obligation; delayed/stale: the occurrence that is owed;
    # not_yet_due/disabled: None.
    occurrence_at: Optional[datetime] = None
    deadline_at: Optional[datetime] = None
    last_success_run_id: Optional[int] = None
    last_success_started_at: Optional[datetime] = None
    last_success_at: Optional[datetime] = None
    # True when `last_success_at` is a source snapshot's time (the data is as of
    # then), not the time the run finished.
    last_success_is_snapshot: bool = False
    # Queue-aware audit fields. base_deadline_at = occurrence + grace (no
    # allowance); deadline_at adds the frozen allowance. within_queue_budget:
    # the base deadline has passed but the frozen allowance still covers now.
    base_deadline_at: Optional[datetime] = None
    queue_allowance_seconds: int = 0
    within_queue_budget: bool = False
    # Dataset whose limit binds, only while reason == destination_capacity.
    cause: Optional[str] = None

    def as_dict(self) -> dict:
        return {
            "state": self.state,
            "reason": self.reason,
            "kuma_status": self.kuma_status,
            "occurrence_at": self.occurrence_at,
            "deadline_at": self.deadline_at,
            "last_success_run_id": self.last_success_run_id,
            "last_success_started_at": self.last_success_started_at,
            "last_success_at": self.last_success_at,
            "last_success_is_snapshot": self.last_success_is_snapshot,
            "base_deadline_at": self.base_deadline_at,
            "queue_allowance_seconds": self.queue_allowance_seconds,
            "within_queue_budget": self.within_queue_budget,
            "cause": self.cause,
        }


def _slack(gap_seconds: float) -> float:
    return min(max(gap_seconds * SLACK_FRACTION, SLACK_FLOOR_SECONDS), SLACK_CEILING_SECONDS)


def grace_seconds(gap_seconds: float, durations: Iterable[float] = ()) -> int:
    """Bounded grace for a cycle of `gap_seconds` (see module docstring)."""
    samples = [d for d in durations if d and d > 0]
    half = gap_seconds / 2
    allowance = min(ALLOWANCE_MULTIPLIER * max(samples), half) if samples else half
    return int(_slack(gap_seconds) + allowance)


def queue_allowance_cap(gap_seconds: float) -> float:
    return min(gap_seconds * QUEUE_CAP_FRACTION, QUEUE_CAP_CEILING_SECONDS)


def queue_allowance_seconds(gap_seconds: float, blockers: Iterable[Iterable[float]]) -> int:
    """Finite allowance for a wait behind `blockers` (each: its success durations).

    A blocker with no positive duration evidence grants nothing, so an
    unproven or never-finishing peer cannot buy time.
    """
    cap = queue_allowance_cap(gap_seconds)
    total = 0.0
    for durations in blockers:
        samples = [d for d in durations if d and d > 0]
        if samples:
            total += max(ALLOWANCE_MULTIPLIER * max(samples), min(QUEUE_FLOOR_SECONDS, cap))
    return int(min(total, cap))


def kuma_expiry_seconds(cron: str) -> int:
    """Kuma push-monitor interval: the backstop, never tighter than the projection.

    cadence + the LARGEST grace the projection can grant + a DST margin. The
    old value was exactly the cadence, so a normal run that took a little
    longer than the last one, or a 25-hour day, expired the monitor.
    """
    gap = cadence.cadence_seconds(cron)
    # A quiet window silences pushes for its whole length (+ DST margin) on top.
    return int(
        gap + _slack(gap) + gap / 2 + queue_allowance_cap(gap) + KUMA_DST_MARGIN_SECONDS
        + quiet_window.longest_seconds()
    )


def _aware(value):
    return due.aware(value)


def project(
    *,
    data_max_age: Optional[timedelta] = None,
    data_age_invalid: bool = False,
    snapshot_at: Optional[datetime] = None,
    destination_reason: str = "",
    **inputs,
) -> Freshness:
    """The projection, with the ONE data-freshness rule of a source-snapshot task.

    `data_max_age` is not None only when the task's source-snapshot setting is
    on; `snapshot_at` is the snapshot time of its latest successful snapshot run.
    `data_age_invalid` is True when the setting is on but the stored maximum age
    is outside `source_snapshot.age_in_bounds`: the task is then stale
    (`snapshot_age_invalid`), never fresh. Applied LAST, over every state except a disabled task: with the setting on, a
    task with no such run, or whose snapshot is older than the maximum age, is
    stale (no UP), whatever the schedule says (outstanding, in grace, after a
    schedule change). A state that is already stale keeps its own reason. The
    owed occurrence, deadline and audit fields of the schedule projection stay.
    """
    result = _project(**inputs)
    if destination_reason and result.state != DISABLED:
        # Precedence over a schedule reason: the destination is the root cause
        # the operator can act on; Kuma is down either way.
        return replace(result, state=STALE, reason=destination_reason, kuma_status=KUMA_STATUS[STALE])
    if (data_max_age is None and not data_age_invalid) or result.state in (DISABLED, STALE):
        return result
    if data_age_invalid:
        reason = "snapshot_age_invalid"
    elif snapshot_at is None:
        reason = "no_snapshot_success"
    elif _aware(inputs["now"]) - _aware(snapshot_at) > data_max_age:
        reason = "snapshot_too_old"
    else:
        return result
    return replace(result, state=STALE, reason=reason, kuma_status=KUMA_STATUS[STALE])


def _project(
    *,
    cron: str,
    enabled: bool,
    now: datetime,
    epoch_at: datetime,
    last_success: Optional[SuccessInfo],
    success_durations: Iterable[float] = (),
    due_status: Optional[str] = None,
    active_run: bool = False,
    latest_attempt: Optional[tuple] = None,
    due_coverage: str = "",
    queue_allowance_seconds: Optional[int] = None,
    queue_allowance_for: Optional[datetime] = None,
    attempts: int = 0,
    wait_reason: str = "",
    capacity_cause: Optional[str] = None,
) -> Freshness:
    """The schedule projection. Pure: every input is a value the caller read.

    Two separate things for a task that backs up from a source snapshot
    (`last_success.data_at`). SCHEDULE DEBT is as for any success: the run pays
    its occurrence by its own `started_at`, even when the snapshot is older than
    that occurrence (intended). `last_success_at` reports the snapshot time as
    history; `project` (above) applies the data-freshness rule on top of this.
    """
    now = _aware(now)
    identity = {}
    if last_success is not None:
        data_at = last_success.data_at
        identity = dict(
            last_success_run_id=last_success.run_id,
            last_success_started_at=_aware(last_success.started_at),
            last_success_at=_aware(data_at or last_success.finished_at or last_success.started_at),
            last_success_is_snapshot=data_at is not None,
        )
    if not enabled:
        return Freshness(DISABLED, "disabled", KUMA_STATUS[DISABLED], **identity)
    if due._trigger(cron) is None:
        return Freshness(STALE, "invalid_schedule", KUMA_STATUS[STALE], **identity)

    epoch = _aware(epoch_at)
    started = None if last_success is None else _aware(last_success.started_at)
    after = epoch if started is None else max(epoch, started + due.TICK_EARLY_TOLERANCE)
    first = due.next_occurrence(cron, after)

    if first is None or first > now:
        if last_success is None:
            return Freshness(NOT_YET_DUE, "no_history", KUMA_STATUS[NOT_YET_DUE])
        if started < epoch:
            # Nothing has succeeded under THIS schedule yet (edited/re-enabled).
            return Freshness(NOT_YET_DUE, "schedule_changed", KUMA_STATUS[NOT_YET_DUE], **identity)
        return Freshness(FRESH, "covered", KUMA_STATUS[FRESH], occurrence_at=first, **identity)

    following = due.next_occurrence(cron, first)
    # NOMINAL gap, never smaller than the cron's cadence: the repeated hour of
    # a fall-back day puts two occurrences of a daily cron one hour apart, and
    # sizing grace from that hour would flap a perfectly healthy daily task.
    spacing = (following - first).total_seconds() if following is not None else 0
    gap = max(spacing, cadence.cadence_seconds(cron))
    base_deadline = first + timedelta(seconds=grace_seconds(gap, success_durations))
    allowance = 0
    if (
        due_status in (due.DUE, due.DISPATCHED)
        and not attempts  # a failed attempt forfeits the allowance for good
        and queue_allowance_seconds
        and queue_allowance_seconds > 0
        and queue_allowance_for is not None
        and abs((_aware(queue_allowance_for) - first).total_seconds()) <= due.TICK_EARLY_TOLERANCE.total_seconds()
    ):
        allowance = int(min(queue_allowance_seconds, queue_allowance_cap(gap)))
    deadline = base_deadline + timedelta(seconds=allowance)
    audit = dict(
        base_deadline_at=base_deadline,
        queue_allowance_seconds=allowance,
        within_queue_budget=bool(allowance) and base_deadline < now <= deadline,
    )
    reason = _owed_reason(
        first, due_status, active_run, latest_attempt,
        default="never_succeeded" if last_success is None else "missed",
        due_coverage=due_coverage, wait_reason=wait_reason,
    )
    # Planned hold (quiet window). An owed occurrence the window holds is not
    # late until the window end plus the task's ordinary grace, while it waits
    # (DUE) and while it runs (DISPATCHED / active run). Excused ONLY when: a
    # DUE row exists (the dispatcher wrote it), the task has succeeded before,
    # no attempt for it failed, it is not capacity-blocked, and it was not
    # already stale when the window opened (normal deadline after the window
    # start, first due before the window end). A missing row ('missed'),
    # failed/retry/exhausted/blocked, never-succeeded keep the normal deadline.
    if (
        last_success is not None
        and capacity_cause is None  # the dispatcher relabels capacity-blocked rows quiet_window
        and due_status in (due.DUE, due.DISPATCHED)
        and not attempts
        and reason in (DUE_STATUS_REASON[due.DUE], DUE_STATUS_REASON[due.DISPATCHED])
        and not (
            latest_attempt is not None
            and latest_attempt[0] in ATTEMPT_REASON
            and _aware(latest_attempt[1]) >= first - due.TICK_EARLY_TOLERANCE  # type: ignore[operator]
        )
    ):
        held = quiet_window.holding_window(first)
        if held is not None and held[1] > first and deadline > held[0]:
            deadline = max(deadline, held[1] + timedelta(seconds=grace_seconds(gap, success_durations)))
    # The common cause is shown only while the reason IS the capacity block.
    cause = capacity_cause if reason == CAPACITY_REASON else None
    if now <= deadline:
        if reason in ("never_succeeded", "missed"):
            reason = "awaiting_start"
        return Freshness(DELAYED, reason, KUMA_STATUS[DELAYED], first, deadline, **identity, **audit, cause=cause)
    return Freshness(STALE, reason, KUMA_STATUS[STALE], first, deadline, **identity, **audit, cause=cause)


def _owed_reason(occurrence, due_status, active_run, latest_attempt, *, default, due_coverage="", wait_reason="") -> str:
    """Why an owed backup has not been delivered. Evidence only: never changes state."""
    if due_status == due.BLOCKED:
        return DUE_STATUS_REASON[due.BLOCKED]
    if due_status == due.EXHAUSTED:
        if due_coverage:
            return "coverage_incomplete"
        return DUE_STATUS_REASON[due.EXHAUSTED]
    if due_status in (due.DUE, due.RETRY) and wait_reason == CAPACITY_REASON and not active_run:
        return CAPACITY_REASON
    if active_run or due_status == due.DISPATCHED:
        return DUE_STATUS_REASON[due.DISPATCHED]
    if due_status == due.RETRY:
        return DUE_STATUS_REASON[due.RETRY]
    if due_status == due.DUE:
        return DUE_STATUS_REASON[due.DUE]
    if latest_attempt is not None:
        state, started_at = latest_attempt
        if state in ATTEMPT_REASON and _aware(started_at) >= occurrence - due.TICK_EARLY_TOLERANCE:
            return ATTEMPT_REASON[state]
    return default


# ------------------------------------------------------------------ loader


def success_durations(session: Session, task_id: int) -> list:
    """Durations (s) of the task's last DURATION_SAMPLES successful runs."""
    runs = session.exec(
        select(Run)
        .where(Run.task_id == task_id, Run.state == RunState.success)
        .order_by(Run.finished_at.desc())
        .limit(DURATION_SAMPLES)
    ).all()
    return [(_aware(r.finished_at or r.started_at) - _aware(r.started_at)).total_seconds() for r in runs]


def destination_reason_for(task: Task, last_success_files: Optional[int]) -> str:
    """Why an rsync task's destination contradicts its latest success NOW, else "".

    `last_success_files` is the latest success's LISTED count (Run.files_listed,
    rsync "Number of files:", not the transferred count: an unchanged
    incremental run transfers 0). Only the destination directory itself is
    looked at (first entry, no walk). A source that legitimately listed nothing
    (0 / unknown) never contradicts an empty destination. Syncoid is out of scope.
    """
    if task.task_type != "rsync" or not last_success_files or last_success_files <= 0:
        return ""
    try:
        with os.scandir(task.local_path) as entries:
            for _ in entries:
                return ""
    except (FileNotFoundError, NotADirectoryError):
        return DESTINATION_MISSING
    except OSError:
        return DESTINATION_UNREADABLE
    return DESTINATION_MISSING


def _destination_reason(session: Session, task: Task, success_id: Optional[int], listed: Optional[int]) -> str:
    """destination_reason_for plus memory: a missing/empty observation sticks to
    the success it was seen after, so restored content alone never clears it;
    only a newer success does."""
    obs = session.get(DestinationObservation, task.id)
    eligible = success_id is not None and task.task_type == "rsync" and bool(listed and listed > 0)
    if not task.enabled:
        # Disabled: project() shows disabled regardless; keep the latch so
        # re-enabling after a restore is still stale until a new success.
        return ""
    if obs is not None and (not eligible or obs.run_id != success_id):
        session.delete(obs)
        session.commit()
        obs = None
    if not eligible:
        return ""
    if obs is not None:
        return obs.reason
    reason = destination_reason_for(task, listed)
    if reason == DESTINATION_MISSING:
        session.add(DestinationObservation(task_id=task.id, run_id=success_id, reason=reason))
        session.commit()
    return reason


def project_task(session: Session, task: Task, now: Optional[datetime] = None) -> Freshness:
    """Read the schema and project. The only place that touches the database."""
    now = now or due._now()
    successes = session.exec(
        select(Run)
        .where(Run.task_id == task.id, Run.state == RunState.success)
        .order_by(Run.finished_at.desc())
        .limit(DURATION_SAMPLES)
    ).all()
    last_success = None
    durations = []
    last_files = None
    for index, run in enumerate(successes):
        finished = _aware(run.finished_at or run.started_at)
        durations.append((finished - _aware(run.started_at)).total_seconds())
        if index == 0:
            last_files = run.files_listed
            last_success = SuccessInfo(
                run.id,
                _aware(run.started_at),
                finished,
                None if run.source_snapshot_at is None else _aware(run.source_snapshot_at),
            )
    active = session.exec(
        select(Run.id).where(Run.task_id == task.id, Run.state.in_([RunState.pending, RunState.running]))
    ).first() is not None
    attempt = session.exec(
        select(Run)
        .where(Run.task_id == task.id, Run.state.in_([RunState.failed, RunState.cancelled]))
        .order_by(Run.started_at.desc())
    ).first()
    row = session.get(TaskDue, task.id)
    blocked = capacity.circuit_for(session, task)
    snapshot_on = source_snapshot.enabled(task)
    snapshot_run = None
    if snapshot_on:
        snapshot_run = session.exec(
            select(Run)
            .where(Run.task_id == task.id, Run.state == RunState.success, Run.source_snapshot_at.is_not(None))
            .order_by(Run.finished_at.desc())
        ).first()
    return project(
        cron=task.cron,
        enabled=task.enabled,
        now=now,
        epoch_at=_aware(task.schedule_epoch_at or task.created_at),
        last_success=last_success,
        success_durations=durations,
        due_status=None if row is None else row.status,
        active_run=active,
        latest_attempt=None if attempt is None else (attempt.state, _aware(attempt.started_at)),
        due_coverage="" if row is None else row.coverage,
        queue_allowance_seconds=None if row is None else row.queue_grace_seconds,
        queue_allowance_for=None if row is None else row.queue_grace_for,
        attempts=0 if row is None else (row.attempts or 0),
        wait_reason="" if row is None else (row.wait_reason or ""),
        capacity_cause=None if blocked is None else blocked.limiting_dataset,
        data_max_age=(
            timedelta(hours=task.source_snapshot_max_age_hours)
            if snapshot_on and source_snapshot.age_in_bounds(task.source_snapshot_max_age_hours)
            else None
        ),
        data_age_invalid=snapshot_on and not source_snapshot.age_in_bounds(task.source_snapshot_max_age_hours),
        snapshot_at=None if snapshot_run is None else _aware(snapshot_run.source_snapshot_at),
        destination_reason=_destination_reason(
            session, task, None if last_success is None else last_success.run_id, last_files
        ),
    )
