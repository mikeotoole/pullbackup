# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Mike O'Toole
import logging
from datetime import datetime
from typing import Optional, Union

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from pydantic import BaseModel, Field, model_validator
from sqlmodel import Session, select

from ..config import settings
from ..db import get_session
from ..models import Run, RunState, Source, Task, TaskDue, utcnow
from ..services import cadence, dispatcher, due, freshness, fs, kuma, kuma_sync, scheduler
from ..services import source_snapshot
from ..services import advisories as advisories_svc
from ..services import monitoring as monitoring_svc
from ..services import queue_blocker as queue_blocker_svc
from ..services import capacity as capacity_svc
from ..services import quiet_window as quiet_window_svc
from ..services.runner import (
    FORBIDDEN_SYNCOID_FLAG,
    admit_run,
    lifecycle_mutation_lock,
    delete_overlap_problem,
    start_admitted_run,
    validate_zfs_destination,
    validate_zfs_source,
)

router = APIRouter(prefix="/api/tasks", tags=["tasks"])
log = logging.getLogger(__name__)


class TaskFields(BaseModel):
    """Shared task field set, with NO validation.

    Deliberately validator-free so it can be reused by the output model: destination
    enforcement is a *write* boundary. A row persisted before that boundary existed
    must still serialize, or the single task an operator needs to remediate would
    break its own detail response and the whole task list.
    """

    name: str
    source_id: int
    remote_path: str
    local_path: str
    cron: str
    enabled: bool = True
    description: str = ""
    task_type: str = "rsync"
    syncoid_recursive: bool = True
    syncoid_no_sync_snap: bool = True
    syncoid_compress: str = ""
    syncoid_extra_args: str = ""
    syncoid_force_full: bool = False
    prune_keep_hourly: Optional[int] = Field(default=None, ge=1)
    keep_daily: Optional[int] = Field(default=None, ge=0)
    keep_weekly: Optional[int] = Field(default=None, ge=0)
    keep_monthly: Optional[int] = Field(default=None, ge=0)
    archive: bool = True
    recursive: bool = True
    times: bool = True
    compress: bool = True
    delete: bool = False
    quiet: bool = False
    preserve_permissions: bool = False
    preserve_xattrs: bool = False
    delay_updates: bool = True
    use_sudo: bool = False
    bwlimit_kbps: Optional[int] = None
    exclude_patterns: str = ""
    aux_args: str = ""
    # Opt-in source ZFS snapshot (services/source_snapshot.py); "" = off.
    source_snapshot_prefix: str = ""
    # Bounds are decided by source_snapshot.age_in_bounds (via config_problem), not here.
    source_snapshot_max_age_hours: Optional[int] = None
    # IANA zone the snapshot NAMES are written in (they carry no zone).
    source_snapshot_tz: str = source_snapshot.DEFAULT_ZONE
    notify_matrix: bool = False
    notify_matrix_on_success: bool = False
    kuma_enabled: bool = False


class TaskIn(TaskFields):
    """Write model: everything accepted from a client passes the boundary checks."""

    @model_validator(mode="before")
    @classmethod
    def null_exclude_is_empty_with_a_snapshot(cls, data):
        # With a source snapshot, exclude_patterns is "" or null; null is stored as "".
        # With the setting off, null stays a type error as before.
        if isinstance(data, dict) and data.get("exclude_patterns", "") is None and data.get("source_snapshot_prefix"):
            data = {**data, "exclude_patterns": ""}
        return data

    def _validate_source_snapshot(self) -> None:
        prefix, age = self.source_snapshot_prefix, self.source_snapshot_max_age_hours
        try:
            source_snapshot.zone(self.source_snapshot_tz)
        except source_snapshot.SnapshotError as error:
            raise ValueError(str(error)) from error
        if not prefix:
            if age is not None:
                raise ValueError("source_snapshot_max_age_hours requires source_snapshot_prefix")
            return
        if self.task_type == "syncoid":
            raise ValueError("source snapshots apply to rsync tasks only")
        if age is None:
            raise ValueError("source_snapshot_max_age_hours is required with a source snapshot prefix")
        problem = source_snapshot.config_problem(self)
        if problem:
            raise ValueError(problem)

    @model_validator(mode="after")
    def validate_destination(self):
        self._validate_source_snapshot()
        if self.task_type == "syncoid":
            validate_zfs_source(self.remote_path)
            validate_zfs_destination(self.local_path)
            if any(
                a.split("=", 1)[0] == FORBIDDEN_SYNCOID_FLAG
                for a in self.syncoid_extra_args.split()
            ):
                raise ValueError(f"{FORBIDDEN_SYNCOID_FLAG} is not allowed")
        else:
            # rsync writes into the filesystem: the destination must resolve inside a
            # configured root, and no EXISTING component may be a symlink. This is the
            # same no-follow traversal the runner uses before exec, so the two
            # boundaries cannot drift; acceptance passes `create=False` because
            # validating a task must never write to disk.
            try:
                pinned = fs.walk_destination(self.local_path, create=False)
            except fs.PathNotAllowed as error:
                raise ValueError(str(error)) from error
            except OSError as error:
                # A component that exists but cannot serve as a directory — a
                # regular file in the way, a permission denial — is a property
                # of the destination the client asked for, not an internal
                # fault. Only PathNotAllowed was converted before, so these
                # escaped as an unhandled OSError and turned an ordinary bad
                # request into a 500. The runner deliberately keeps the raw
                # OSError (it records it on the failed run row for operators);
                # the translation belongs here, at the client boundary.
                raise ValueError(
                    f"destination {self.local_path!r} is not usable: {error}"
                ) from error
            if pinned is not None:
                pinned.close()
        return self


class RetentionPreviewIn(BaseModel):
    """Optional overrides so the form can preview unsaved counts."""

    keep_daily: Optional[int] = Field(default=None, ge=0)
    keep_weekly: Optional[int] = Field(default=None, ge=0)
    keep_monthly: Optional[int] = Field(default=None, ge=0)


class TaskOut(TaskFields):
    id: int
    kuma_monitor_id: Optional[int] = None
    kuma_push_token: Optional[str] = None
    next_run: Optional[str] = None
    last_run_id: Optional[int] = None
    last_run_at: Optional[datetime] = None
    last_run_state: Optional[RunState] = None
    # Derived, never stored: this task's schedule has silently stopped firing.
    #
    # INCIDENT 2026-09-06..10. `last_run_state` read `success` on every row for
    # four days while nothing executed. It was true — that WAS the last
    # completed run — and it answered a different question from the one the
    # operator was asking. This field answers the other one, and it is a
    # separate field rather than a sixth RunState precisely so a row can say
    # both things at once. See services/cadence.py.
    missed_schedule: bool = False
    # Retained due work, never stored on the task: see services/due.py.
    #
    # `queued` is true while an occurrence is owed and has not started (or is
    # waiting to retry). `last_success_at` is the finish of the newest SUCCESS
    # only, so a later failure cannot make a stale backup look fresh; the
    # separate `last_run_*` fields keep describing the latest outcome.
    queued: bool = False
    due_at: Optional[datetime] = None
    due_status: Optional[str] = None
    wait_reason: Optional[str] = None
    # While wait_reason == "quiet_window": when that window ends (UTC).
    quiet_window_until: Optional[datetime] = None
    due_queue_seq: Optional[int] = None
    retry_at: Optional[datetime] = None
    due_attempts: int = 0
    due_error: Optional[str] = None
    due_coverage: Optional[str] = None
    last_success_at: Optional[datetime] = None
    # True when `last_success_at` is a source snapshot's time ("data as of"),
    # not the time the run finished.
    last_success_is_snapshot: bool = False
    # Open receive-capacity circuit blocking this task (services/capacity.py).
    capacity: Optional["CapacityOut"] = None
    # The ONE successful-backup freshness projection (services/freshness.py),
    # shared with the UI and the Kuma pushes. Never recomputed elsewhere.
    freshness: Optional["FreshnessOut"] = None
    # Read-only explanations (services/advisories, queue_blocker, monitoring).
    # They describe; nothing here changes a setting, a deadline or an admission.
    advisories: list["AdvisoryOut"] = []
    queue_blocker: Optional["QueueBlockerOut"] = None
    monitoring: Optional["MonitoringOut"] = None


class AdvisoryOut(BaseModel):
    code: str
    severity: str
    message: str
    evidence: dict[str, Union[str, int, bool, None]] = {}
    preserved: bool = True


class FailureStateOut(BaseModel):
    due_status: str
    attempts: int = 0
    last_failure_cause: Optional[str] = None


class CapacityStateOut(BaseModel):
    reason: str
    limiting_dataset: str


class BlockerOwnerOut(BaseModel):
    task_id: int
    task_name: str
    run_id: Optional[int] = None
    run_state: Optional[str] = None
    started_at: Optional[datetime] = None
    elapsed_seconds: Optional[int] = None
    typical_max_seconds: Optional[int] = None
    over_typical: Optional[bool] = None
    failure_state: Optional[FailureStateOut] = None
    capacity_state: Optional[CapacityStateOut] = None


class BlockerCircuitOut(BaseModel):
    reason: str
    limiting_dataset: str
    available_bytes: Optional[int] = None
    required_bytes: int = 0
    next_check_at: datetime


class RecoveryPointOut(BaseModel):
    state: str
    run_id: Optional[int] = None
    finished_at: Optional[datetime] = None
    age_seconds: Optional[int] = None


class QueueBlockerOut(BaseModel):
    kind: str
    wait_reason: str
    queued_for_seconds: int
    owners: list[BlockerOwnerOut] = []
    owner_count: int = 0
    circuit: Optional[BlockerCircuitOut] = None
    recovery_point: RecoveryPointOut


class MonitoringFaultOut(BaseModel):
    kind: str
    error: Optional[str] = None
    attempts: int = 0
    at: Optional[str] = None


class MonitoringOut(BaseModel):
    state: str
    intentional_pause: bool = False
    faults: list[MonitoringFaultOut] = []

class FreshnessOut(BaseModel):
    state: str
    reason: str
    kuma_status: Optional[str] = None
    occurrence_at: Optional[datetime] = None
    deadline_at: Optional[datetime] = None
    last_success_run_id: Optional[int] = None
    last_success_started_at: Optional[datetime] = None
    last_success_at: Optional[datetime] = None
    last_success_is_snapshot: bool = False
    base_deadline_at: Optional[datetime] = None
    queue_allowance_seconds: int = 0
    within_queue_budget: bool = False
    cause: Optional[str] = None


class CapacityOut(BaseModel):
    dataset: str
    reason: str
    limiting_dataset: str
    available_bytes: Optional[int] = None
    required_bytes: int = 0
    opened_at: datetime
    checked_at: datetime
    next_check_at: datetime
    failures: int = 0


TaskOut.model_rebuild()


def _due_fields(session: Session, t: Task) -> dict:
    row = session.get(TaskDue, t.id)
    f = freshness.project_task(session, t)
    out: dict = {
        "last_success_at": f.last_success_at,
        "last_success_is_snapshot": f.last_success_is_snapshot,
        "freshness": FreshnessOut(**f.as_dict()),
    }
    out["advisories"] = [AdvisoryOut(**a.as_dict()) for a in advisories_svc.lint_task(session, t)]
    out["monitoring"] = MonitoringOut(**monitoring_svc.project(t))
    blocker = queue_blocker_svc.describe(session, t)
    if blocker is not None:
        out["queue_blocker"] = QueueBlockerOut(**blocker)
    blocked = capacity_svc.circuit_for(session, t)
    if blocked is not None:
        out["capacity"] = CapacityOut(**blocked.model_dump())
    if row is None:
        return out
    out.update(
        queued=row.status in (due.DUE, due.RETRY),
        due_at=row.due_at,
        due_status=row.status,
        wait_reason=row.wait_reason,
        due_queue_seq=row.queue_seq,
        retry_at=row.retry_at,
        due_attempts=row.attempts,
        due_error=row.last_error or None,
        due_coverage=row.coverage or None,
    )
    if row.wait_reason == quiet_window_svc.WAIT_REASON and row.status in (due.DUE, due.RETRY):
        # Live, not stored: None as soon as the window is over or switched off,
        # even before the pump has cleared the stored reason.
        out["quiet_window_until"] = quiet_window_svc.window_end(due._now())
        if out["quiet_window_until"] is None:
            # Held outside the window because the last copy would not finish before it.
            last = freshness.success_durations(session, t.id)[:1]
            out["quiet_window_until"] = quiet_window_svc.crossing_hold_end(
                due._now(), last[0] if last else None
            )
    return out


def _to_out(t: Task, session: Session) -> TaskOut:
    last = session.exec(
        select(Run).where(Run.task_id == t.id).order_by(Run.started_at.desc())
    ).first()
    next_run = scheduler.next_run_at(t)
    return TaskOut(
        **{k: getattr(t, k) for k in TaskFields.model_fields.keys()},
        **_due_fields(session, t),
        id=t.id,
        kuma_monitor_id=t.kuma_monitor_id,
        kuma_push_token=t.kuma_push_token,
        next_run=None if next_run is None else next_run.isoformat(),
        last_run_id=last.id if last else None,
        last_run_at=last.started_at if last else None,
        last_run_state=last.state if last else None,
        missed_schedule=cadence.schedule_is_missed(
            cron=t.cron,
            enabled=t.enabled,
            next_run=next_run,
            # Reuses the row already loaded above rather than issuing a second
            # query per task: the newest run is the only one that can be
            # non-terminal, because admission refuses a new run while one is
            # active for the task's source.
            has_active_run=bool(
                last is not None
                and last.state in (RunState.pending, RunState.running)
            ),
            # When work last STOPPED, not when it last started.
            #
            # ai-review finding on PR #47, confirmed by measurement: keying on
            # `started_at` flags an hourly task the instant a legitimately
            # two-hour transfer SUCCEEDS, because by then its start is older
            # than cadence + grace. This deployment has real multi-hour pulls,
            # so that false positive would fire on every one of them — and a
            # flag that cries wolf on healthy work is worse than no flag, given
            # that the incident's whole cost was nobody watching this screen.
            #
            # Falls back to `started_at` when there is no finish time (an
            # active row, or one written before the field was reliably set).
            # That direction is the safe one: it can only make a task look MORE
            # silent than it was, so a wedge cannot hide behind a missing
            # timestamp.
            #
            # Falls back to the task's creation time when there is no run at
            # all, so a task judged from when it began being scheduled. A
            # brand-new task is not flagged before its first window arrives;
            # one created days ago that has still never run IS flagged, which
            # is correct — it is enabled, scheduled, and backing nothing up.
            last_activity_at=(
                (last.finished_at or last.started_at) if last else t.created_at
            ),
        ),
    )


def _has_active_run(session: Session, task_id: int) -> bool:
    return session.exec(
        select(Run).where(
            Run.task_id == task_id,
            Run.state.in_([RunState.pending, RunState.running]),
        )
    ).first() is not None


# Fields whose value cannot reach a run that is already in flight.
#
# The runner loads its Task/Source snapshot inside `_execute_run` and builds the
# argv from it BEFORE spawning the subprocess, so nothing written to the row
# afterwards changes the command that is executing. That makes the question
# "which fields are safe to edit mid-run?" one of *semantics*, not timing:
#
#   * `name` and `description` are labels.
#   * `cron` and `enabled` decide FUTURE scheduling only — `scheduler.upsert_job`
#     re-registers the job and never touches a running execution.
#   * the notification flags are read by `notify.dispatch` after the run is
#     terminal, so editing one mid-run simply chooses how THIS run is reported,
#     which is the operator's call to make.
#   * `kuma_enabled` creates/removes a monitor; again a reporting decision.
#
# Everything else either shapes the command (paths, task type, rsync/syncoid
# flags and arguments, bandwidth, pruning) or decides whose data is being copied
# (`source_id`). Those stay locked while a run is active, because letting the
# stored row disagree with the transfer in flight is how a history stops
# describing what actually happened.
#
# tests/test_run_cancellation.py asserts this set plus its complement covers
# every TaskFields field, so a field added later cannot silently default into
# whichever behaviour the code happens to give it.
ACTIVE_RUN_SAFE_FIELDS = frozenset({
    "name",
    "description",
    "cron",
    "enabled",
    "notify_matrix",
    "notify_matrix_on_success",
    "kuma_enabled",
})


def _unsafe_active_changes(task: Task, data: TaskIn) -> list[str]:
    """Locked fields whose value would actually CHANGE. Sorted, for a stable 409.

    Keyed on a changed value rather than on the field's presence in the payload,
    because the form PATCHes the whole task rather than a diff: a lock on
    presence would reject every edit the UI can make.
    """
    return sorted(
        field
        for field, value in data.model_dump().items()
        if field not in ACTIVE_RUN_SAFE_FIELDS and getattr(task, field) != value
    )


@router.get("", response_model=list[TaskOut])
def list_tasks(session: Session = Depends(get_session)):
    return [_to_out(t, session) for t in session.exec(select(Task)).all()]


@router.post("", response_model=TaskOut, status_code=201)
async def create_task(data: TaskIn, session: Session = Depends(get_session)):
    async with lifecycle_mutation_lock():
        if not session.get(Source, data.source_id):
            raise HTTPException(400, "source not found")
        problem = delete_overlap_problem(session, Task(**data.model_dump()))
        if problem:
            raise HTTPException(422, problem)
        t = Task(**data.model_dump())
        session.add(t)
        session.commit()
        session.refresh(t)
    await _sync_kuma(t, session)
    scheduler.upsert_job(t)
    return _to_out(t, session)


@router.get("/{task_id}", response_model=TaskOut)
def get_task(task_id: int, session: Session = Depends(get_session)):
    t = session.get(Task, task_id)
    if not t:
        raise HTTPException(404)
    return _to_out(t, session)


@router.patch("/{task_id}", response_model=TaskOut)
async def update_task(task_id: int, data: TaskIn, session: Session = Depends(get_session)):
    async with lifecycle_mutation_lock():
        t = session.get(Task, task_id)
        if not t:
            raise HTTPException(404)
        problem = delete_overlap_problem(
            session, Task(**data.model_dump()), exclude_id=task_id
        )
        if problem:
            raise HTTPException(422, problem)
        if _has_active_run(session, task_id):
            unsafe = _unsafe_active_changes(t, data)
            if unsafe:
                raise HTTPException(
                    409,
                    "a run is pending or running for this task; these fields "
                    "cannot be changed until it finishes: " + ", ".join(unsafe),
                )
        prev_cron = t.cron
        prev_enabled = t.enabled
        prev_kuma = t.kuma_enabled
        for k, v in data.model_dump().items():
            setattr(t, k, v)
        t.updated_at = utcnow()
        session.add(t)
        session.flush()
        # An edit that changes WHEN the task runs (or turns it off/on) sets an
        # explicit baseline: nothing is backfilled for the old schedule or the
        # disabled interval, and debt owed under the old schedule is dropped.
        # The task write and this invalidation commit in ONE transaction so a
        # crash exposes either the whole old state or the whole new state.
        due.on_task_edited(
            session,
            t,
            schedule_changed=(t.cron != prev_cron or t.enabled != prev_enabled),
        )
        session.commit()
        session.refresh(t)
        dispatcher.wake()
        await _sync_kuma(t, session, prev_kuma=prev_kuma, prev_cron=prev_cron, prev_enabled=prev_enabled)
        scheduler.upsert_job(t)
        return _to_out(t, session)


@router.post("/{task_id}/retention/preview")
async def retention_preview(
    task_id: int,
    data: Optional[RetentionPreviewIn] = None,
    session: Session = Depends(get_session),
):
    """What retention WOULD keep and destroy. Read-only: lists snapshots (and the
    source's GUIDs) and issues no destroy. Counts in the body override the stored
    ones so the form can preview before saving."""
    from ..services import runner, snapshot_retention

    t = session.get(Task, task_id)
    if not t:
        raise HTTPException(404)
    if t.task_type != "syncoid":
        raise HTTPException(400, "retention applies only to ZFS replication tasks")
    source = session.get(Source, t.source_id)
    if not source:
        raise HTTPException(400, "source not found")
    probe = Task(**{k: getattr(t, k) for k in TaskFields.model_fields})
    probe.id = t.id
    if data is not None:
        for k, v in data.model_dump(exclude_unset=True).items():
            setattr(probe, k, v)
    if not snapshot_retention.retention_enabled(probe):
        raise HTTPException(400, "set at least one of keep_daily, keep_weekly, keep_monthly")
    try:
        deadline = runner._run_deadline(settings.run_timeout_seconds)
        result = await snapshot_retention.plan_task(probe, source, deadline)
    except Exception as e:  # noqa: BLE001 - a listing failure is reported, not a 500
        log.warning("retention preview failed for task %s: %s", task_id, e)
        raise HTTPException(502, "could not list destination snapshots")
    return {
        "source_listing": result["source_listing"],
        "source_listing_error": result["source_listing_error"],
        "datasets": [p.as_dict() for p in result["datasets"]],
    }


@router.delete("/{task_id}", status_code=204)
async def delete_task(task_id: int, session: Session = Depends(get_session)):
    async with lifecycle_mutation_lock():
        t = session.get(Task, task_id)
        if not t:
            raise HTTPException(404)
        if _has_active_run(session, task_id):
            raise HTTPException(409, "task cannot be deleted while a run is pending or running")
        if t.kuma_monitor_id and (k := kuma.client()):
            try:
                await k.delete(t.kuma_monitor_id)
            except Exception as e:
                log.warning("kuma delete failed: %s", kuma_sync.safe_error(e))
                # The task row goes away, so the owed delete is keyed by the
                # monitor id and retried (kuma_sync.retry_owed) until accepted.
                kuma_sync.record_delete_failure(task_id, t.kuma_monitor_id, e)
        kuma_sync.clear_sync_failure(task_id)
        scheduler.remove_job(task_id)
        due.forget_task(session, task_id)
        # Delete child runs first: Run.task_id is NOT NULL with no ORM cascade, so deleting the
        # parent task alone would try to NULL the FK and raise IntegrityError (the silent-500 that
        # made the UI "do nothing"). Also clean up each run's on-disk log.
        runs = session.exec(select(Run).where(Run.task_id == task_id)).all()
        for r in runs:
            if r.log_filename:
                try:
                    (settings.log_dir / r.log_filename).unlink(missing_ok=True)
                except Exception as e:
                    log.warning("run log unlink failed for %s: %s", r.log_filename, e)
            session.delete(r)
        session.delete(t)
        session.commit()


@router.post("/{task_id}/run", status_code=202)
async def run_now(task_id: int, bg: BackgroundTasks, session: Session = Depends(get_session)):
    if not session.get(Task, task_id):
        raise HTTPException(404)
    admission = await admit_run(task_id)
    if not admission.accepted:
        if admission.reason == "destination_capacity":
            raise HTTPException(409, "the destination has insufficient receive capacity; the backup stays owed and will start when capacity is proven")
        scope = "task" if admission.reason == "task_active" else "source"
        raise HTTPException(409, f"a run is already pending or running for this {scope}")
    start_admitted_run(admission.accepted_run_id())
    return {"queued": True}


async def _sync_kuma(t: Task, session: Session, prev_kuma: bool = False, prev_cron: str = "", prev_enabled: bool = True):
    k = kuma.client()
    if not k:
        return
    interval = kuma.cron_interval_seconds(t.cron)
    performed = False
    try:
        if t.kuma_enabled and (not t.kuma_monitor_id or not t.kuma_push_token):
            # One monitor per task: with an id already persisted (a create
            # that was cut short) only the FINISHING steps are owed; a second
            # monitor is never added and none is deleted.
            owed_ops: list[str] = []
            if not t.kuma_monitor_id:
                def _persist_id(mid: int) -> None:
                    # Immediately after `add`, before any further Kuma call.
                    t.kuma_monitor_id = mid
                    session.add(t)
                    session.commit()

                # The "pullback: " prefix is the CURRENT product identifier and is
                # renamed in tranche 2 together with the TaskForm help text that
                # describes it. tests/test_naming_tranche1.py reads this exact
                # literal and requires the UI text to agree, so the two cannot
                # drift and the UI cannot misdescribe monitors that already exist
                # in a user's Uptime Kuma instance.
                mon_id, token = await k.create_push_monitor(
                    f"pullback: {t.name}", interval, on_added=_persist_id)
                _persist_id(mon_id)
            else:
                mon_id = t.kuma_monitor_id
                token = await k.finish_push_monitor(mon_id)
                owed_ops.append("interval")  # the cron may have changed meanwhile
            t.kuma_push_token = token
            session.add(t)
            session.commit()
            if not t.enabled:
                # A disabled task's monitor must not sit active (and alarm).
                owed_ops.append("active")
            for i, op in enumerate(owed_ops):
                try:
                    if op == "interval":
                        await k.update_interval(mon_id, interval)
                    else:
                        await k.set_active(mon_id, False)
                except Exception as e:
                    kuma_sync.record_sync_failure(t.id, e, tuple(owed_ops[i:]))
                    log.warning("kuma sync for task %s failed: %s", t.id, kuma_sync.safe_error(e))
                    return
            performed = True
        elif t.kuma_enabled and t.kuma_monitor_id and (
                t.cron != prev_cron or t.enabled != prev_enabled or kuma_sync.pending_ops(t.id)):
            # Owed operations = this edit's plus any a previous sync left
            # unfinished. Operator pause intent: only a real enabled-flag
            # transition (or an owed, previously refused one) pauses/resumes;
            # a plain cron edit leaves a Kuma-paused monitor paused.
            owed = set(kuma_sync.pending_ops(t.id))
            if t.cron != prev_cron or t.enabled != prev_enabled:
                owed.add("interval")
            if t.enabled != prev_enabled:
                owed.add("active")
            todo = [op for op in ("interval", "active") if op in owed]
            for i, op in enumerate(todo):
                try:
                    if op == "interval":
                        await k.update_interval(t.kuma_monitor_id, interval)
                    else:
                        await k.set_active(t.kuma_monitor_id, t.enabled)
                except Exception as e:
                    kuma_sync.record_sync_failure(t.id, e, tuple(todo[i:]))
                    log.warning("kuma sync for task %s failed: %s", t.id, kuma_sync.safe_error(e))
                    return
            performed = True
        elif (not t.kuma_enabled) and t.kuma_monitor_id:
            await k.delete(t.kuma_monitor_id)
            t.kuma_monitor_id = None
            t.kuma_push_token = None
            session.add(t)
            session.commit()
            performed = True
    except Exception as e:
        # Visible: recorded for GET /api/system/scheduler (`kuma_failures`)
        # and persisted until the owed operation succeeds: retried
        # automatically with backoff (kuma_sync.retry_owed), on a later sync
        # of this task, or by tools/kuma_reconcile. The error text is the
        # exception class only (it can embed the monitor URL).
        kuma_sync.record_sync_failure(t.id, e)
        log.warning("kuma sync for task %s failed: %s", t.id, kuma_sync.safe_error(e))
    else:
        # Clear only when a monitor operation actually ran and succeeded: a
        # no-op edit (e.g. a rename) must not erase an unrepaired failure.
        if performed:
            kuma_sync.clear_sync_failure(t.id)
        if t.kuma_enabled and t.kuma_push_token:
            await kuma_sync.sync_task(t.id)
