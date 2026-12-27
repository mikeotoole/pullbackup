# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Mike O'Toole
"""Who is holding a queued backup back, for how long, and what is at risk.

A queued obligation said only `source busy`: nothing named the run holding the
source, how long it had been going, whether it was itself failing, or when the
waiting task last had a COMPLETE backup. This module answers those four
questions from rows that already exist. It is a READ: it never writes, never
moves a deadline and never grants or removes freshness allowance (that stays in
`freshness.py` / `dispatcher._freeze_queue_allowance`).

Honesty rules (held by tests/test_task_insights.py):

* The owner is whatever the admission pass would actually have named: an
  ACTIVE run holding the scope; otherwise an older QUEUED row that claimed it
  first (`queued_ahead`, no run, elapsed unknown); otherwise `unknown`. A
  missing owner is a value, never a guess.
* Failure state is a closed vocabulary only: the owner's debt status, its
  attempt count, the capacity circuit reason, and the failure cause token from
  `run_diagnostics`. An unrecognised cause is reported as `unrecognized`;
  log text, error messages, paths and hosts are never read into the output.
* The recovery point is the newest SUCCESSFUL run of the WAITING task.
  Failed, cancelled and partial attempts are not recovery points; with no
  success the state is `none_recorded`.
* Elapsed time that cannot be trusted (a start in the future) is `null`.
"""
import json
from datetime import datetime
from typing import Optional

from sqlmodel import Session, select

from ..models import Run, RunState, Task, TaskDue
from . import capacity, due, freshness, run_diagnostics

MAX_OWNERS = 5

# due.wait_reason values the dispatcher writes, and the blocker kind each means.
# (It also writes "quiet_window", deliberately NOT a blocker kind: a task held
# for the quiet window is waiting on the clock, not on another run.)
KIND_FOR_REASON = {
    "source_busy": "active_run",
    "destination_busy": "active_run",
    "capacity": "slot_limit",
    "task_active": "self",
    "destination_capacity": "capacity_circuit",
}
WAIT_REASONS = tuple(KIND_FOR_REASON)
KINDS = ("active_run", "queued_ahead", "slot_limit", "self", "capacity_circuit", "unknown")

_ACTIVE = (RunState.pending, RunState.running)


def _failure_cause(session: Session, task_id: int) -> Optional[str]:
    run = session.exec(
        select(Run).where(Run.task_id == task_id, Run.state == RunState.failed).order_by(Run.started_at.desc())
    ).first()
    if run is None or not run.diagnostic:
        return None
    try:
        cause = json.loads(run.diagnostic).get("cause")
    except Exception:  # noqa: BLE001 - any malformed diagnostic is "unrecognized"
        return "unrecognized"
    return cause if isinstance(cause, str) and cause in run_diagnostics.CAUSES else "unrecognized"


def _owner(session: Session, task: Task, run: Optional[Run], now: datetime) -> dict:
    row = session.get(TaskDue, task.id)
    attempts = 0 if row is None else (row.attempts or 0)
    cause = _failure_cause(session, task.id)
    failure = None
    if row is not None and (attempts or cause):
        failure = {"due_status": row.status, "attempts": attempts, "last_failure_cause": cause}
    circuit = capacity.circuit_for(session, task)
    elapsed = None
    if run is not None:
        seconds = int((now - due.aware(run.started_at)).total_seconds())
        elapsed = seconds if seconds >= 0 else None
    durations = [d for d in freshness.success_durations(session, task.id) if d and d > 0]
    typical = int(max(durations)) if durations else None
    return {
        "task_id": task.id,
        "task_name": task.name,
        "run_id": None if run is None else run.id,
        "run_state": None if run is None else run.state.value,
        "started_at": None if run is None else due.aware(run.started_at).isoformat(),
        "elapsed_seconds": elapsed,
        "typical_max_seconds": typical,
        "over_typical": None if typical is None or elapsed is None else elapsed > typical,
        "failure_state": failure,
        "capacity_state": None if circuit is None else {
            "reason": circuit.reason, "limiting_dataset": circuit.limiting_dataset},
    }


def _recovery_point(session: Session, task: Task, now: datetime) -> dict:
    run = session.exec(
        select(Run).where(Run.task_id == task.id, Run.state == RunState.success).order_by(Run.finished_at.desc())
    ).first()
    if run is None:
        return {"state": "none_recorded", "run_id": None, "finished_at": None, "age_seconds": None}
    finished = due.aware(run.source_snapshot_at or run.finished_at or run.started_at)
    age = int((now - finished).total_seconds())
    return {"state": "known", "run_id": run.id, "finished_at": finished.isoformat(),
            "age_seconds": age if age >= 0 else None}


def _conflicts(session: Session, task: Task, other: Task, reason: str) -> bool:
    from . import runner  # late: runner imports a wide graph

    if other.id == task.id:
        return False
    if reason == "source_busy":
        return other.source_id == task.source_id
    try:
        return runner._conflicts(runner._destination_key(task), runner._destination_key(other))
    except Exception:  # noqa: BLE001 - no key means no provable overlap
        return False


def describe(session: Session, task: Task, now: Optional[datetime] = None) -> Optional[dict]:
    """The blocker of `task`'s waiting obligation, or None when it is not waiting."""
    now = due.aware(now or due._now())
    row = session.get(TaskDue, task.id)
    if row is None or row.status not in (due.DUE, due.RETRY) or row.wait_reason not in KIND_FOR_REASON:
        return None
    reason = row.wait_reason
    kind = KIND_FOR_REASON[reason]
    out = {
        "kind": kind,
        "wait_reason": reason,
        "queued_for_seconds": max(0, int((now - due.aware(row.due_at)).total_seconds())),
        "owners": [],
        "owner_count": 0,
        "circuit": None,
        "recovery_point": _recovery_point(session, task, now),
    }
    if kind == "capacity_circuit":
        circuit = capacity.circuit_for(session, task)
        if circuit is not None:
            out["circuit"] = {
                "reason": circuit.reason,
                "limiting_dataset": circuit.limiting_dataset,
                "available_bytes": circuit.available_bytes,
                "required_bytes": circuit.required_bytes,
                "next_check_at": due.aware(circuit.next_check_at).isoformat(),
            }
        return out

    active = session.exec(select(Run).where(Run.state.in_(_ACTIVE)).order_by(Run.started_at)).all()
    holders: list = []
    for run in active:
        owner = session.get(Task, run.task_id)
        if owner is None:
            continue
        if kind == "self":
            hit = owner.id == task.id
        elif kind == "slot_limit":
            hit = True
        else:
            hit = _conflicts(session, task, owner, reason)
        if hit:
            holders.append((owner, run))
    if not holders and kind == "active_run":
        # Nothing running holds the scope: an older queued row claimed it first.
        ahead = []
        for other_row in session.exec(select(TaskDue)).all():
            if other_row.task_id == task.id or other_row.status not in (due.DUE, due.RETRY):
                continue
            if (other_row.queue_seq, due.aware(other_row.due_at), other_row.task_id) >= (
                    row.queue_seq, due.aware(row.due_at), row.task_id):
                continue
            other = session.get(Task, other_row.task_id)
            if other is not None and other.enabled and _conflicts(session, task, other, reason):
                ahead.append((other_row, other))
        ahead.sort(key=lambda p: (p[0].queue_seq, due.aware(p[0].due_at), p[0].task_id))
        if ahead:
            out["kind"] = "queued_ahead"
            out["owner_count"] = len(ahead)
            out["owners"] = [_owner(session, o, None, now) for _, o in ahead[:MAX_OWNERS]]
            return out
        out["kind"] = "unknown"
        return out
    if not holders:
        out["kind"] = "unknown"
        return out
    owners = [_owner(session, t, r, now) for t, r in holders]
    # Longest-running first; an unknown elapsed sorts last.
    owners.sort(key=lambda o: -(o["elapsed_seconds"] if o["elapsed_seconds"] is not None else -1))
    out["owner_count"] = len(owners)
    out["owners"] = owners[:MAX_OWNERS]
    return out
