# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Mike O'Toole
"""Turns retained due work into runs, oldest first, as capacity frees.

`due.py` decides WHAT is owed. This decides WHEN it can start. The split
matters: a cron tick used to ask "may I run right now?" and treat "no" as the
end of the story. Now the tick only records the debt, and this pump is the one
place that asks the admission questions, repeatedly, until the answer is yes.

Admission is unchanged in substance and is deliberately evaluated here from
the database, not from in-process locks, so a decision to START is made under
the same `_admission_lock` as manual admission and task edits:

  * one active run per task and per source (source serialization by default),
  * at most `max_concurrent_runs` active runs,
  * no overlapping rsync destination / syncoid dataset (`_destination_key`).

A pending row is only created for work that can start immediately, and its
execution is started in the same step, so every pending row has an owner in
`_run_owners` and the orphan watchdog can never reap queued work: queued work
is a `TaskDue` row, not a `Run` row.

Fairness: rows are walked in `(queue_seq, due_at, task_id)` order. `due_at` is
the owed occurrence's identity and never moves; `queue_seq` is the separate,
persisted scheduling tier (see `due._current_seq`). A failed attempt that
spends a retry is moved behind every row queued at that moment, so a ready
sibling runs before the next expensive retry; work that arrives later joins the
current tier and loses the tie to the older retry, so the retry waits only for
the siblings queued before it failed. Scopes claimed by an earlier row that
could not start are held for the rest of the pass, so a later sibling cannot
jump it, while an unrelated source still proceeds (no head-of-line blocking).
A running job is never interrupted to be time-sliced.

Quiet window (`quiet_window.py`, PULLBACKUP_QUIET_WINDOW): while it is open
every row that would start is HELD with `wait_reason="quiet_window"`: no run, no
attempt spent, `due_at` untouched. The pump examines it again on every pass, so
it runs once after the window ends under the same limits. Manual run-now does
not come through here.
"""
import asyncio
import logging
from datetime import timedelta
from typing import Optional

from sqlmodel import Session, select

from ..config import settings

from ..models import Run, RunState, Source, Task, TaskDue
from . import cadence, capacity, due, freshness, fs, quiet_window, runner

log = logging.getLogger(__name__)

# How often the loop re-examines the queue when nothing woke it, and how often
# it rebuilds missed occurrences from the schedule. Wake-ups (a tick, a run
# finishing, an edit) make the common case immediate; these bound the rest.
PUMP_INTERVAL_SECONDS = 15
RECONCILE_INTERVAL_SECONDS = 60

_dispatcher: Optional[asyncio.Task[None]] = None
_wake: Optional[asyncio.Event] = None
_wake_loop: Optional[asyncio.AbstractEventLoop] = None


def wake() -> None:
    """Ask the pump to run soon. Safe to call from any context, never raises."""
    event, loop = _wake, _wake_loop
    if event is None or loop is None or loop.is_closed():
        return
    try:
        loop.call_soon_threadsafe(event.set)
    except RuntimeError:
        pass


def _dest_key(task: Task):
    return runner._destination_key(task)


def _crosses_next_window(session, task, now) -> bool:
    """True when an automatic start now would run into the next quiet window.

    Judged from the task's last successful run duration (no history: False).
    """
    if not quiet_window.longest_seconds():
        return False
    last = freshness.success_durations(session, task.id)[:1]
    return quiet_window.crossing_hold_end(now, last[0] if last else None) is not None


def _freeze_queue_allowance(session, row, task, reason, active_ids, dests_by_task) -> None:
    """Freeze ONE finite freshness allowance for this occurrence (see freshness.py).

    Only for a first-attempt `due` row held by a legitimate wait on ACTIVE
    work (peer on the same source, a containing destination, or global
    capacity). Written once per occurrence: an existing value for the same
    occurrence is never recomputed, so ticks, passes and restarts cannot
    extend it. A blocker without success history grants nothing.
    """
    if row.status != due.DUE or row.attempts > 0:
        return
    if reason not in ("source_busy", "destination_busy", "capacity"):
        return
    occurrence = due.aware(row.due_at)
    frozen = due.aware(row.queue_grace_for)
    if frozen is not None and abs((frozen - occurrence).total_seconds()) <= due.TICK_EARLY_TOLERANCE.total_seconds():
        return
    blockers: list[int] = []
    try:
        key = _dest_key(task)
    except Exception:
        key = None
    for task_id in dict.fromkeys(active_ids):
        other = session.get(Task, task_id)
        if other is None:
            continue
        peer_due = session.get(TaskDue, other.id)
        if peer_due is not None and (peer_due.attempts or 0) > 0:
            # A blocker that is itself a failed retry is churn, not healthy
            # predicted service: it buys no allowance.
            continue
        if reason == "source_busy" and other.source_id == task.source_id:
            blockers.append(other.id)
        elif reason == "destination_busy" and key is not None and other.id in dests_by_task \
                and runner._conflicts(key, dests_by_task[other.id]):
            blockers.append(other.id)
        elif reason == "capacity":
            blockers.append(other.id)
    histories = [freshness.success_durations(session, tid) for tid in dict.fromkeys(blockers)]
    if reason == "capacity" and histories:
        # Predicted wait = the soonest-free slot: the cheapest blocker alone.
        gap = cadence.cadence_seconds(task.cron)
        histories = [min(histories, key=lambda h: freshness.queue_allowance_seconds(gap, [h]))]
    gap = cadence.cadence_seconds(task.cron)
    row.queue_grace_seconds = freshness.queue_allowance_seconds(gap, histories)
    row.queue_grace_for = occurrence
    session.add(row)


async def dispatch_due() -> list[int]:
    """Start every due obligation that can start now. Returns started run ids."""
    started: list[int] = []
    async with runner._admission_lock:
        now = due._now()
        with Session(due._engine()) as session:
            due.settle_all(session, now)

            active = session.exec(
                select(Run).where(Run.state.in_([RunState.pending, RunState.running]))
            ).all()
            active_tasks: set[int] = set()
            active_sources: set[int] = set()
            dests: list[tuple[str, ...]] = []
            for run in active:
                task = session.get(Task, run.task_id)
                if task is None:
                    continue
                active_tasks.add(task.id)
                active_sources.add(task.source_id)
                try:
                    dests.append(_dest_key(task))
                except Exception:
                    log.warning("active run %s has no destination key", run.id)
            dests_by_task: dict[int, tuple[str, ...]] = {}
            for run in active:
                owner = session.get(Task, run.task_id)
                if owner is None:
                    continue
                try:
                    dests_by_task[owner.id] = _dest_key(owner)
                except Exception:
                    pass
            count = len(active)
            # Everything that holds a slot: already-active runs, then peers
            # admitted earlier in THIS pass (they block later siblings too).
            active_ids: list[int] = [run.task_id for run in active]
            limit = settings.max_concurrent_runs

            rows = sorted(
                session.exec(select(TaskDue)).all(),
                key=lambda r: (r.queue_seq, due.aware(r.due_at), r.task_id),
            )
            claimed_sources: set[int] = set()
            claimed_dests: list[tuple[str, ...]] = []
            quiet_until = quiet_window.window_end(now)
            for row in rows:
                if row.status != due.DISPATCHED:
                    owner = session.get(Task, row.task_id)
                    if owner is not None and not owner.enabled:
                        # Disabling stops NEW admission. Debt that outlived the
                        # disable (a tick that committed after it) is stale:
                        # drop it here, under the admission lock. A DISPATCHED
                        # row is left to its in-flight run, which is never killed.
                        session.delete(row)
                        continue
                if row.status == due.DISPATCHED or row.status in (due.EXHAUSTED, due.BLOCKED):
                    continue
                retry_at = due.aware(row.retry_at)
                if row.status == due.RETRY and retry_at is not None and retry_at > now:
                    continue
                task = session.get(Task, row.task_id)
                source = session.get(Source, task.source_id) if task else None
                if task is None or source is None:
                    continue
                if quiet_until is not None or _crosses_next_window(session, task, now):
                    # Quiet window: an automatic start is HELD, not refused. A
                    # start outside it is held too when the task's last
                    # successful duration says it would run into the next
                    # window. The
                    # row stays debt (same due_at, no attempt spent, no scope
                    # claimed: nothing in it can start) and is re-examined by
                    # every pass, so it starts once the window has ended.
                    if row.wait_reason != quiet_window.WAIT_REASON:
                        row.wait_reason = quiet_window.WAIT_REASON
                        row.updated_at = now
                        session.add(row)
                    continue
                # An unsafe or unusable destination is NOT dropped here: the
                # run is still created and fails in `_execute_run` with the
                # real error on a visible history row, exactly as before. We
                # just cannot compute an exclusion key for it (it never
                # reaches a subprocess, so it cannot overlap anything).
                key = None
                try:
                    runner.validate_destination(task, source)
                    key = _dest_key(task)
                except Exception:
                    key = None

                reason = None
                if task.id in active_tasks:
                    reason = "task_active"
                elif task.source_id in active_sources or task.source_id in claimed_sources:
                    reason = "source_busy"
                elif key is not None and any(
                    runner._conflicts(key, held) for held in (*dests, *claimed_dests)
                ):
                    reason = "destination_busy"
                elif count >= limit:
                    reason = "capacity"

                if reason is None:
                    # Last gate, and only for work that would otherwise START:
                    # can the destination dataset actually receive? A blocked
                    # receiver stays DEBT (same row, no run, no attempt) and,
                    # unlike a busy peer, claims NO scope: it cannot start, so
                    # it must not hold its source or destination against
                    # unrelated work.
                    decision = await capacity.admit(session, task, now)
                    if not decision.ok:
                        if row.wait_reason != capacity.WAIT_REASON:
                            row.wait_reason = capacity.WAIT_REASON
                            row.updated_at = now
                            session.add(row)
                        continue

                if reason is not None:
                    # An older blocked row keeps its scopes against younger ones.
                    claimed_sources.add(task.source_id)
                    if key is not None:
                        claimed_dests.append(key)
                    _freeze_queue_allowance(session, row, task, reason, active_ids, dests_by_task)
                    if row.wait_reason != reason:
                        row.wait_reason = reason
                        row.updated_at = now
                        session.add(row)
                    continue

                # Admission above may have awaited (a zfs probe, up to ~11 s
                # each), so the pass-start sample can be stale: the window may
                # have opened meanwhile. Re-evaluate at the moment of creating
                # the run; a row held here spent nothing and claims no scope.
                if reason is None and (
                    quiet_window.window_end(due._now()) is not None
                    or _crosses_next_window(session, task, due._now())
                ):
                    if row.wait_reason != quiet_window.WAIT_REASON:
                        row.wait_reason = quiet_window.WAIT_REASON
                        row.updated_at = now
                        session.add(row)
                    continue

                run = runner._new_pending_run(session, task)
                row.status, row.run_id, row.wait_reason = due.DISPATCHED, run.id, None
                row.retry_at, row.updated_at = None, now
                session.add(row)
                active_tasks.add(task.id)
                active_sources.add(task.source_id)
                active_ids.append(task.id)
                if key is not None:
                    dests.append(key)
                    dests_by_task[task.id] = key
                count += 1
                started.append(run.id)
            session.commit()
        # Ownership is taken in the same critical section as the pending row.
        for run_id in started:
            runner.start_admitted_run(run_id)
    return started


async def _loop() -> None:
    global _wake, _wake_loop
    _wake = asyncio.Event()
    _wake_loop = asyncio.get_running_loop()
    loop = asyncio.get_running_loop()
    next_reconcile = 0.0
    while True:
        try:
            if loop.time() >= next_reconcile:
                due.reconcile_all()
                next_reconcile = loop.time() + RECONCILE_INTERVAL_SECONDS
            await dispatch_due()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("due dispatch pass failed; continuing")
        try:
            await asyncio.wait_for(_wake.wait(), timeout=PUMP_INTERVAL_SECONDS)
        except asyncio.TimeoutError:
            pass
        _wake.clear()


def start_dispatcher() -> asyncio.Task[None]:
    global _dispatcher
    if _dispatcher is not None and not _dispatcher.done():
        return _dispatcher
    _dispatcher = asyncio.create_task(_loop())
    return _dispatcher


async def stop_dispatcher() -> None:
    global _dispatcher, _wake, _wake_loop
    dispatcher, _dispatcher = _dispatcher, None
    _wake = _wake_loop = None
    if dispatcher is None:
        return
    dispatcher.cancel()
    try:
        await dispatcher
    except asyncio.CancelledError:
        pass
