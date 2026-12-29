# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Mike O'Toole
from datetime import datetime, timezone
from enum import Enum
from typing import Optional
from sqlmodel import SQLModel, Field, Relationship


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class RunState(str, Enum):
    pending = "pending"
    running = "running"
    success = "success"
    failed = "failed"
    cancelled = "cancelled"


class Source(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    name: str = Field(index=True, unique=True)
    user: str
    host: str
    port: int = 22
    ssh_key_path: str  # absolute path inside the container
    description: str = ""
    created_at: datetime = Field(default_factory=utcnow)

    tasks: list["Task"] = Relationship(back_populates="source")


class Task(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    name: str = Field(index=True)
    source_id: int = Field(foreign_key="source.id")
    remote_path: str
    local_path: str
    cron: str  # "M H DOM MON DOW" — apscheduler's CronTrigger.from_crontab format
    enabled: bool = True
    description: str = ""

    # which engine runs this task. For "syncoid", remote_path/local_path are ZFS
    # dataset names (e.g. pool0/docker/eel -> cache/docker_remote/eel), not filesystem paths.
    task_type: str = "rsync"  # "rsync" | "syncoid"

    # syncoid (ZFS replication) options — used only when task_type == "syncoid"
    syncoid_recursive: bool = True       # --recursive
    syncoid_no_sync_snap: bool = True    # --no-sync-snap (replicate existing snaps, don't make new)
    syncoid_compress: str = ""           # "" | none | lz4 | zstd-fast | gzip ... -> --compress
    syncoid_extra_args: str = ""         # raw extra args, space-split
    # --force-delete: destroy a diverged/pre-existing target and do a full initial
    # send. Needed when the target dataset exists but shares NO snapshots with the
    # source ("Cowardly refusing to destroy your existing target"). DESTRUCTIVE —
    # the target is recreated from scratch. Usually a one-shot to recover an
    # out-of-sync replica; turn back off once it's tracking again.
    syncoid_force_full: bool = False     # --force-delete
    prune_keep_hourly: Optional[int] = None  # keep N newest zfs-auto-snap_hourly snaps on the dst dataset
    # Name-agnostic destination retention (services/snapshot_retention.py). All
    # NULL = off (the legacy hourly prune above applies); any set = on, and a
    # NULL one keeps nothing of that kind.
    keep_daily: Optional[int] = None
    keep_weekly: Optional[int] = None
    keep_monthly: Optional[int] = None

    # rsync flags — names mirror the TrueNAS form
    archive: bool = True
    recursive: bool = True
    times: bool = True
    compress: bool = True
    delete: bool = False
    quiet: bool = False
    preserve_permissions: bool = False
    preserve_xattrs: bool = False
    delay_updates: bool = True
    use_sudo: bool = False  # run remote rsync via `sudo /usr/bin/rsync` to read root-owned files
    bwlimit_kbps: Optional[int] = None
    exclude_patterns: str = ""  # newline-delimited
    aux_args: str = ""  # raw extra args, space-split
    # Opt-in (rsync only; "" = off, the default): back up from the newest source
    # ZFS snapshot named `<prefix>YYYY-MM-DD_HH-MM` instead of the live folder
    # (remote_path must then be the dataset root, ending in "/"). The name is
    # read in the IANA zone `source_snapshot_tz`. The run fails if no snapshot
    # is newer than the maximum age (hours). See services/source_snapshot.py
    # and docs/source-snapshots.md.
    source_snapshot_prefix: str = ""
    source_snapshot_max_age_hours: Optional[int] = None
    source_snapshot_tz: str = "UTC"

    # notifications
    notify_matrix: bool = False
    notify_matrix_on_success: bool = False
    kuma_enabled: bool = False
    kuma_monitor_id: Optional[int] = None
    kuma_push_token: Optional[str] = None

    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)

    # Watermark of the cron occurrences already accounted for: everything at or
    # before this instant has either been turned into due work or deliberately
    # ignored (task created later, schedule edited, task disabled). NULL on rows
    # that predate the column; services/due.py derives it from run history.
    schedule_baseline_at: Optional[datetime] = None
    # When the CURRENT schedule/enabled generation began (set by a schedule or
    # enable edit; NULL means "since creation"). Freshness owes nothing for
    # occurrences before it. See services/freshness.py.
    schedule_epoch_at: Optional[datetime] = None

    source: Optional[Source] = Relationship(back_populates="tasks")
    runs: list["Run"] = Relationship(back_populates="task")


class Run(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    task_id: int = Field(foreign_key="task.id", index=True)
    state: RunState = RunState.pending
    started_at: datetime = Field(default_factory=utcnow)
    finished_at: Optional[datetime] = None
    exit_code: Optional[int] = None
    bytes_transferred: Optional[int] = None
    files_transferred: Optional[int] = None
    # rsync "Number of files:" = entries the source LISTED (an unchanged
    # incremental run transfers 0 but still lists everything). None = unknown
    # (legacy rows, syncoid, unparsable log).
    files_listed: Optional[int] = None
    error_message: str = ""
    log_filename: str = ""  # relative to settings.log_dir
    # Honest coverage of a FAILED rsync attempt (services/rsync_coverage.py).
    # "" = no claim (every legacy row, every success, every ordinary failure).
    # `omitted_count` is the number of vanished entries the log proved, and
    # `prior_success_run_id` is the last COMPLETE success when this attempt
    # ended, so the evidence survives later runs. Never set on a success.
    coverage: str = ""
    omitted_count: Optional[int] = None
    prior_success_run_id: Optional[int] = None
    # Additive structured failure cause (services/run_diagnostics.py): JSON
    # {"tool","cause","exit_code"} for a nonzero exit, "" otherwise. Closed
    # vocabulary; never log text, paths or secrets. Not read by freshness.
    diagnostic: str = ""
    # The source snapshot this run copied from (services/source_snapshot.py):
    # its name and time (UTC). "" / NULL for runs of the live folder. Freshness
    # reports a success from such a run at the snapshot time, never the finish.
    source_snapshot: str = ""
    source_snapshot_at: Optional[datetime] = None

    task: Optional[Task] = Relationship(back_populates="runs")


class TaskDue(SQLModel, table=True):
    """The one outstanding due-work obligation of a task.

    A cron tick records this BEFORE any capacity or source admission, so a busy
    source leaves a retained debt instead of dropping the occurrence. The task
    id is the primary key: at most one obligation per task, and overdue
    occurrences coalesce into it rather than replaying one by one.
    """

    task_id: int = Field(primary_key=True, foreign_key="task.id")
    # EARLIEST unsatisfied occurrence; kept so scheduling is fair (oldest first).
    due_at: datetime
    # due | dispatched | retry | exhausted | blocked
    status: str = "due"
    # source_busy | destination_busy | capacity | task_active | None
    wait_reason: Optional[str] = None
    attempts: int = 0
    retry_at: Optional[datetime] = None
    last_error: str = ""
    run_id: Optional[int] = None
    # An occurrence that arrived while a run was active: coalesced to ONE follow-up.
    newer_due_at: Optional[datetime] = None
    updated_at: datetime = Field(default_factory=utcnow)
    # Scheduling ORDER, separate from `due_at` (which is occurrence identity and
    # must not move). The dispatcher admits `(queue_seq, due_at, task_id)`. A
    # failed attempt that spends a retry moves the row behind everything queued
    # at that moment; new / re-armed / follow-up debt joins the current maximum.
    queue_seq: int = 0
    # Set only while the row is HELD (`exhausted`) because the last attempt
    # finished incomplete (rsync_coverage.INCOMPLETE_VANISHED): unpaid coverage
    # debt that is not retried automatically. "" for every other row.
    coverage: str = ""
    # FROZEN queue-aware freshness allowance (services/freshness.py): written by
    # the dispatcher at most once per occurrence (`queue_grace_for`) when the
    # row is first held for a legitimate source/destination/capacity wait.
    # Nothing re-writes it for the same occurrence.
    queue_grace_seconds: int = 0
    queue_grace_for: Optional[datetime] = None


class CapacityCircuit(SQLModel, table=True):
    """An OPEN receive-capacity circuit for one destination dataset.

    Present only while the receiver is blocked (services/capacity.py). Deleted
    by a proven probe. Holds no debt: the owed occurrence stays in `TaskDue`.
    """

    dataset: str = Field(primary_key=True)
    # insufficient_capacity | probe_missing | probe_unknown | probe_stale |
    # probe_timeout | probe_unavailable
    reason: str
    # The dataset whose limit binds: the common cause for every receiver it blocks.
    limiting_dataset: str
    available_bytes: Optional[int] = None
    required_bytes: int = 0
    opened_at: datetime
    checked_at: datetime
    next_check_at: datetime
    failures: int = 0


class LowSpaceState(SQLModel, table=True):
    """Whether a syncoid task's destination is below its low-space floor (services/capacity.py).

    One row per task; written by the read-only 15-minute sweep. `low` flips
    notify exactly once per transition."""

    task_id: int = Field(primary_key=True)
    low: bool = False
    available_bytes: Optional[int] = None
    floor_bytes: int = 0
    since: datetime
    checked_at: datetime


class KumaOwed(SQLModel, table=True):
    """Uptime Kuma monitor operations still owed for one task (services/kuma_sync.py).

    Durable so a restart does not forget them; `next_attempt_at` is the
    backoff the automatic retry honours. `ops` is a comma list of the
    interval/active operations still owed; create/delete are derived from the
    task's own state (monitoring on without a monitor / off with one), so an
    empty `ops` row still means "retry this task"."""

    task_id: int = Field(primary_key=True)
    ops: str = ""
    error: str = ""
    attempts: int = 1
    first_failed_at: datetime
    next_attempt_at: datetime


class KumaOwedDelete(SQLModel, table=True):
    """A monitor delete Kuma refused when its task was deleted (services/kuma_sync.py).

    The task row is gone, so this is keyed by the monitor id and retried with
    backoff until Kuma accepts it."""

    monitor_id: int = Field(primary_key=True)
    task_id: int
    error: str = ""
    attempts: int = 1
    first_failed_at: datetime
    next_attempt_at: datetime


class DestinationObservation(SQLModel, table=True):
    """An rsync destination seen missing/empty after success `run_id` (services/freshness.py).

    One row per task. While the latest success is still `run_id` the task stays
    stale even if content reappears; only a NEWER success clears it."""

    task_id: int = Field(primary_key=True)
    run_id: int
    reason: str = ""
