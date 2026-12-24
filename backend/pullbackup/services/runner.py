# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Mike O'Toole
import asyncio
import logging
import os
import re
import signal
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import Optional

from sqlmodel import Session, select

from ..config import settings
from ..db import engine
from ..models import Run, RunState, Source, Task, TaskDue, utcnow
from . import due, fs, log_capture, run_diagnostics, snapshot_retention, source_snapshot

FORBIDDEN_SYNCOID_FLAG = "--delete-target-snapshots"

# concurrency control
_global_sem = asyncio.Semaphore(settings.max_concurrent_runs)
_source_locks: dict[int, asyncio.Lock] = {}
# Destinations currently being written, as containment keys (see
# `_destination_key`). Two runs may never hold overlapping keys at the same
# time: rsync with `--delete` racing another writer in the same tree, or two
# syncoid replications into one dataset, is data loss rather than throughput.
#
# This is a SEPARATE exclusion from the source lock and it is the thing that
# makes raising `max_concurrent_runs` safe. Before it existed the global limit
# of 1 was the only reason two tasks pointing at one directory could not
# overlap — which meant the price of not corrupting a destination was that one
# long transfer stopped every other backup in the system.
_active_destinations: dict[int, tuple[str, ...]] = {}
# Bound lazily, per running loop, by `_destination_condition`. A module-level
# `asyncio.Condition()` would attach to whichever loop first awaited it and
# raise "bound to a different event loop" for every loop after that — harmless
# in the single-loop deployment, but it makes this exclusion untestable and
# would turn any future second loop into failed runs rather than a clear error.
_destination_cv: Optional[asyncio.Condition] = None
_destination_cv_loop: Optional[asyncio.AbstractEventLoop] = None

# This process-local lock assumes the supported single-Uvicorn-process deployment.
_admission_lock = asyncio.Lock()
_execution_tasks: set[asyncio.Task[int]] = set()
# run id -> the execution this process owns for it.
#
# This is the ONLY thing a cancellation request is allowed to consult. Looking a
# run up by pid would be unsound in both directions: pids are recycled, and a
# run's pid is not knowable until after the exec. Keying on the run id means a
# request can signal exactly the execution this application started for that
# exact row, and nothing else — including nothing at all when the row is pending,
# terminal, or belongs to a previous process.
#
# Entries are added when execution takes ownership of a pending row and removed
# in a `finally`, so both exits (natural completion and cancellation) release
# them. A leaked entry would be an unbounded dict AND a stale handle a later
# cancellation could act on.
_run_owners: dict[int, "RunOwner"] = {}
# The watchdog loop, when running. One per process; `start_watchdog` refuses to
# create a second, because two sweeps racing on the same rows would each see
# the other's half-finished terminalization.
_watchdog: Optional[asyncio.Task[None]] = None
log = logging.getLogger(__name__)
_ZFS_DATASET = re.compile(
    r"[A-Za-z0-9][A-Za-z0-9_.:%-]*(?:/[A-Za-z0-9][A-Za-z0-9_.:%-]*)*"
)
_SSH_HOST = re.compile(
    r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*"
)
_SSH_USER = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]*")
# The kernel resolves this to the inode the descriptor holds, which is why it is
# immune to a rename/symlink swap of the pathname that was validated.
FD_PATH_PREFIX = "/proc/self/fd"


@dataclass(frozen=True)
class RunAdmission:
    accepted: bool
    run_id: Optional[int] = None
    reason: Optional[str] = None

    def accepted_run_id(self) -> int:
        if not self.accepted or self.run_id is None:
            raise RuntimeError("accepted run admission missing run id")
        return self.run_id


class RunNotOwnedError(RuntimeError):
    """Execution was invoked for a row that it did not transition from pending."""


class RunTimeout(RuntimeError):
    """A run exceeded its configured execution ceiling and was killed.

    Raised and handled entirely inside `_execute_run`. It exists as a distinct
    type rather than a flag so the timeout path cannot be confused with a
    cancellation: both terminate the same process group, but a timeout is a
    FAILURE (nobody asked for it, and the backup did not happen) while a
    cancellation is an operator decision. Recording a timeout as `cancelled`
    would tell an operator scanning history that someone chose to stop a
    transfer that actually wedged.
    """


class RunFatalReceive(RuntimeError):
    """A positively classified fatal receive error ended a still-live run.

    Raised by `_await_bounded` AFTER the process group was reaped; `cleanup_proven`
    says whether the group was proven empty. A FAILURE, never a cancellation.
    """

    def __init__(self, cleanup_proven: bool):
        super().__init__("proven fatal receive error")
        self.cleanup_proven = cleanup_proven


# Bound on the KILL sweep that proves a fatal run's group is empty.
FATAL_REAP_SECONDS = 10.0
# Poll interval while owners are held for a group that could not be proven gone.
FATAL_HOLD_POLL_SECONDS = 1.0
# How long a leader that printed a proven fatal line may take to exit by itself.
FATAL_EXIT_GRACE_SECONDS = 1.0


class CancelOutcome(str, Enum):
    """What a cancellation request actually achieved. Every value is honest.

    ``cancelled``
        This process owned the run, signalled its process group, and the row
        reached a terminal state as a result.
    ``already_finished``
        The run was terminal by the time the request was serviced — either it
        never was active, or it completed while the request was in flight. The
        accompanying ``state`` is the state it actually reached, which may be
        ``success``: a run that finished normally must never be reported as
        cancelled.
    ``not_owned``
        The row exists and is active, but this process holds no execution for
        it. That is a pending row not yet started, or a row left by a previous
        process. Terminalizing it would be claiming an effect on something we
        cannot signal.
    ``still_running``
        This process owned the run and signalled it, but the execution had not
        unwound by the time the request gave up waiting, so the row is STILL
        active. A stop that has not stopped anything is not a terminal outcome
        and must never be dressed up as one.
    ``not_found``
        No such run.
    """

    cancelled = "cancelled"
    already_finished = "already_finished"
    not_owned = "not_owned"
    still_running = "still_running"
    not_found = "not_found"


@dataclass(frozen=True)
class CancelResult:
    outcome: CancelOutcome
    state: Optional[RunState] = None


@dataclass
class RunOwner:
    """This process's handle on one executing run."""

    execution: asyncio.Task[int]
    # Set once the execution has finished its own terminalization, so a caller
    # can wait for the row to settle rather than polling it.
    settled: asyncio.Event
    # True once a cancellation has been requested for this run, so the execution
    # records `cancelled` rather than `failed` when it unwinds.
    cancel_requested: bool = False


@asynccontextmanager
async def lifecycle_mutation_lock():
    """Serialize task/source mutation with run admission in this process."""
    async with _admission_lock:
        yield


def reconcile_stale_runs() -> int:
    """Fail active rows that cannot belong to this application process."""
    with Session(engine) as session:
        stale_runs = session.exec(
            select(Run).where(Run.state.in_([RunState.pending, RunState.running]))
        ).all()
        finished_at = utcnow()
        for run in stale_runs:
            run.state = RunState.failed
            run.finished_at = finished_at
            run.exit_code = -1
            run.error_message = "interrupted by application restart"
            session.add(run)
        session.commit()
        return len(stale_runs)


async def admit_run(task_id: int) -> RunAdmission:
    """Atomically create a pending run when the task's source is idle."""
    async with _admission_lock:
        with Session(engine) as session:
            task = session.get(Task, task_id)
            if not task:
                raise ValueError(f"task {task_id} not found")

            active_states = [RunState.pending, RunState.running]
            active_task = session.exec(
                select(Run).where(
                    Run.task_id == task.id,
                    Run.state.in_(active_states),
                )
            ).first()
            if active_task:
                return RunAdmission(accepted=False, reason="task_active")

            active_source = session.exec(
                select(Run)
                .join(Task, Run.task_id == Task.id)
                .where(
                    Task.source_id == task.source_id,
                    Run.state.in_(active_states),
                )
            ).first()
            if active_source:
                return RunAdmission(accepted=False, reason="source_active")

            # A manual run is not a way around the capacity circuit: it would
            # only fail the same receive (or fill the pool further).
            from . import capacity, due
            decision = await capacity.admit(session, task, due._now())
            if not decision.ok:
                return RunAdmission(accepted=False, reason=capacity.WAIT_REASON)

            run = _new_pending_run(session, task)
            return RunAdmission(accepted=True, run_id=run.id)


def _new_pending_run(session: Session, task: Task) -> Run:
    """Create the pending row. The caller holds `_admission_lock`."""
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    run = Run(
        task_id=task.id,
        state=RunState.pending,
        log_filename=f"task-{task.id}-{ts}.log",
    )
    session.add(run)
    session.commit()
    session.refresh(run)
    if run.id is None:
        raise RuntimeError("accepted run admission missing run id")
    return run


def _source_lock(source_id: int) -> asyncio.Lock:
    lock = _source_locks.get(source_id)
    if lock is None:
        lock = asyncio.Lock()
        _source_locks[source_id] = lock
    return lock


def _destination_key(task: Task) -> tuple[str, ...]:
    """Return the destination this task writes, as path components.

    A tuple of components rather than a string, so containment is a prefix
    comparison on whole names. `("a", "bc")` and `("a", "bcd")` do not conflict,
    while a plain `startswith` on the joined strings would say they do; the
    reverse trap (`/dest/photos` vs `/dest/photos-old`) is the one that matters
    in practice, because falsely serializing two unrelated backups is exactly
    the defect being fixed.

    rsync destinations are canonicalized through the same resolver the
    destination boundary uses, so two rows spelling one directory differently —
    a trailing slash, a `..`, a symlinked parent — produce the SAME key. Keying
    on the raw `local_path` string would let a rename of the row defeat the
    exclusion without moving a single byte on disk.

    syncoid destinations are ZFS dataset names, already validated and already
    canonical, and are split on `/` for the same ancestor/descendant
    containment: a recursive replication of `tank/app` covers `tank/app/db`.

    The two namespaces are kept apart by a leading discriminator so a dataset
    named like a path can never collide with a real directory.
    """
    if task.task_type == "syncoid":
        dataset = validate_zfs_destination(task.local_path)
        return ("zfs", *dataset.split("/"))
    return ("fs", *fs.resolve_destination(task.local_path).parts)


class DestinationOverlapError(Exception):
    """A delete-enabled rsync destination contains (or is) another task's."""


def delete_overlap_problem(
    session: Session, task: Task, exclude_id: Optional[int] = None
) -> Optional[str]:
    """Why `task` may not be stored/run next to the other tasks, or None.

    An rsync task with `delete` on removes everything in its destination that
    the source lacks, including the destinations of OTHER tasks stored beneath
    it. The rule is one-way: refuse when a delete-enabled rsync task's
    destination equals or contains another task's destination (whole-component
    comparison after canonicalisation; `backups` vs `backups-2` do not
    overlap), from either side of the pair. A delete task INSIDE a plain
    parent is fine. A syncoid destination is compared by the filesystem path
    its dataset mounts at (read-only `zfs get mountpoint`); an unreadable
    mountpoint refuses (fail closed), `none` is unmounted and cannot overlap.
    Disabled other tasks count. A row whose destination cannot be resolved
    is skipped here: the destination boundary refuses it on its own.
    """
    mine_deletes = task.task_type != "syncoid" and bool(task.delete)
    try:
        _destination_key(task)
    except (ValueError, OSError, fs.PathNotAllowed):
        return None
    mine_parts: dict[str, Optional[tuple[str, ...]]] = {}
    for other in session.exec(select(Task)).all():
        if other.id == exclude_id and exclude_id is not None:
            continue
        other_deletes = other.task_type != "syncoid" and bool(other.delete)
        if not (mine_deletes or other_deletes):
            continue
        try:
            _destination_key(other)
        except (ValueError, OSError, fs.PathNotAllowed):
            continue
        # Only reached when one of the pair is a delete-enabled rsync task, the
        # sole case where a ZFS dataset's mountpoint matters.
        try:
            if "mine" not in mine_parts:
                mine_parts["mine"] = _filesystem_parts(task)
            mine = mine_parts["mine"]
            theirs = _filesystem_parts(other)
        except ZfsMountpointUnresolved as exc:
            return (
                f"cannot check this task's destination against task {other.name!r} "
                f"({other.local_path!r}) because a ZFS mountpoint is unresolved "
                f"({exc}); refusing rather than risk rsync --delete removing it"
            )
        if mine is None or theirs is None:
            continue  # an unmounted dataset has no path for --delete to reach
        # Directional: only the delete task's destination and what lies under it
        # is at risk. A delete task under a plain parent is safe.
        if mine_deletes and theirs[: len(mine)] == mine:
            return (
                f"delete is on and this task's destination {task.local_path!r} "
                f"equals or contains the destination of task {other.name!r} "
                f"({other.local_path!r}); rsync --delete would remove it"
            )
        if other_deletes and mine[: len(theirs)] == theirs:
            return (
                f"this task's destination {task.local_path!r} is the same as or inside "
                f"the destination of task {other.name!r} ({other.local_path!r}), which "
                f"has delete on and would remove it"
            )
    return None


class ZfsMountpointUnresolved(Exception):
    """A syncoid destination's mountpoint could not be read."""


def _zfs_mountpoint(dataset: str) -> Optional[str]:
    """The `mountpoint` property of the nearest existing ancestor-or-self.

    Read-only `zfs get`. Returns the raw property value for `dataset`, or for its
    closest existing ancestor with the remaining names appended when a receive
    target does not exist yet (the property is inherited). Raises
    ZfsMountpointUnresolved when zfs is missing, slow, or nothing exists.
    """
    import subprocess

    names = dataset.split("/")
    for cut in range(len(names), 0, -1):
        name = "/".join(names[:cut])
        try:
            proc = subprocess.run(
                ["zfs", "get", "-H", "-o", "value", "mountpoint", name],
                capture_output=True, text=True, timeout=10, check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise ZfsMountpointUnresolved(type(exc).__name__) from None
        if proc.returncode != 0:
            # Inherit from the parent only when zfs says THIS name is absent (a
            # receive target not created yet), as capacity.zfs_probe does. Any
            # other failure (permission, I/O) must not be papered over with an
            # inherited value for a dataset that may exist elsewhere.
            if f"cannot open '{name}': dataset does not exist" in proc.stderr:
                continue
            raise ZfsMountpointUnresolved(f"zfs get failed for {name}")
        value = proc.stdout.strip()
        if value.startswith("/"):
            rest = names[cut:]
            return "/".join([value.rstrip("/") or "", *rest]) or "/"
        return value
    raise ZfsMountpointUnresolved("dataset and ancestors not readable")


def _filesystem_parts(task: Task) -> Optional[tuple[str, ...]]:
    """Path components a task writes under, or None when it has no path.

    rsync: the resolved destination. syncoid: the dataset's mountpoint (`none`
    means unmounted -> None; `legacy`/unknown values are unresolved, fail closed).
    """
    if task.task_type != "syncoid":
        return fs.resolve_destination(task.local_path).parts
    value = _zfs_mountpoint(validate_zfs_destination(task.local_path))
    if value == "none":
        return None
    if not value or not value.startswith("/"):
        raise ZfsMountpointUnresolved(f"mountpoint {value!r}")
    return Path(os.path.normpath(value)).parts


def _conflicts(left: tuple[str, ...], right: tuple[str, ...]) -> bool:
    """True when one destination contains the other, in either direction.

    Equality, ancestor, and descendant all conflict. Only a genuine divergence
    at some component is safe to run concurrently.
    """
    shared = min(len(left), len(right))
    return left[:shared] == right[:shared]


def _destination_condition() -> asyncio.Condition:
    """Return the destination condition for the running loop.

    The supported deployment is a single Uvicorn event loop, so a loop change
    means either a fresh loop after the previous one is gone (tests, an
    in-process restart) or a second loop running concurrently — and those two
    are NOT interchangeable here.

    Rebinding is therefore allowed only when no destination is currently held.
    An empty map proves there is no holder to forget. If entries exist, some
    run believes it owns a destination and this code cannot tell whether that
    run is finished or still copying bytes, so it refuses rather than guesses:
    clearing the map on loop identity alone would drop a live holder and let an
    overlapping writer straight through, which is the corruption this exclusion
    exists to prevent. Failing loudly costs one run; guessing wrong costs a
    destination.
    """
    global _destination_cv, _destination_cv_loop
    loop = asyncio.get_running_loop()
    if _destination_cv is not None and _destination_cv_loop is loop:
        return _destination_cv
    if _active_destinations:
        raise RuntimeError(
            "destination exclusion cannot be rebound to a different event loop "
            f"while {len(_active_destinations)} destination(s) are held. "
            "Forgetting them would allow two runs to write the same "
            "destination concurrently. This process is expected to run a "
            "single event loop."
        )
    _destination_cv = asyncio.Condition()
    _destination_cv_loop = loop
    return _destination_cv


@asynccontextmanager
async def _destination_exclusion(run_id: int, key: tuple[str, ...]):
    """Hold `key` for the duration of a run, waiting out any overlapping run.

    A condition variable rather than a per-destination lock, because the unit of
    exclusion is CONTAINMENT, not identity: `tank/app` must block `tank/app/db`,
    and those are two different keys that no single lock object can cover.

    Waiting — never dropping. A run that finds its destination busy stays
    admitted and starts when the destination frees, so a task that shares a
    destination with a long one is delayed rather than silently skipped. A drop
    would be a quieter version of the very defect this fixes.
    """
    condition = _destination_condition()
    async with condition:
        await condition.wait_for(
            lambda: not any(
                _conflicts(key, held)
                for holder, held in _active_destinations.items()
                if holder != run_id
            )
        )
        _active_destinations[run_id] = key
    try:
        yield
    finally:
        # Released under the condition so a waiter cannot miss the wakeup, and
        # unconditionally, so a cancelled or failed run never leaves its
        # destination permanently claimed — a leak here would wedge every task
        # sharing that path until the process restarts.
        async with condition:
            _active_destinations.pop(run_id, None)
            condition.notify_all()



def _ssh_command(source: Source) -> str:
    return (
        f"ssh -i {source.ssh_key_path} -p {source.port} "
        "-o StrictHostKeyChecking=accept-new "
        "-o BatchMode=yes "
        "-o ServerAliveInterval=30"
    )


def _remote_rsync_args(task: Task) -> list[str]:
    """The remote rsync command, derived from `use_sudo` alone.

    ONE definition shared by the transfer (`build_rsync_args`) and the source
    snapshot listing, so the two cannot run different remote programs. The
    value is a single argv element: the space inside it is fine since we exec
    directly (no shell). Requires the remote user to have NOPASSWD sudo for
    /usr/bin/rsync.
    """
    return ["--rsync-path=sudo /usr/bin/rsync"] if task.use_sudo else []


def build_rsync_args(
    task: Task,
    source: Source,
    *,
    destination: fs.PinnedDestination,
    remote_path: Optional[str] = None,
) -> list[str]:
    # `destination` is an OPEN DESCRIPTOR for the already-validated directory, not a
    # pathname. rsync is pointed at /proc/self/fd/N, which the kernel resolves to that
    # exact inode, so a symlink swap landing after validation cannot redirect the
    # transfer. `destination` is keyword-only and required: there is no pathname
    # fallback for a caller to reach for.
    #
    # `remote_path` overrides `task.remote_path` ONLY for a source-snapshot run
    # (services/source_snapshot.py), which passes the chosen snapshot's path.
    args = ["rsync"]
    if task.archive:
        args.append("-a")
    else:
        if task.recursive:
            args.append("-r")
        if task.times:
            args.append("-t")
        if task.preserve_permissions:
            args.append("-p")
    if task.compress:
        args.append("-z")
    if task.preserve_xattrs:
        args.append("-X")
    if task.delete:
        args.append("--delete")
    if task.quiet:
        args.append("-q")
    else:
        args.append("--info=stats2,progress2")
    if task.delay_updates:
        args.append("--delay-updates")
    if task.bwlimit_kbps:
        args.append(f"--bwlimit={task.bwlimit_kbps}")
    for line in task.exclude_patterns.splitlines():
        line = line.strip()
        if line:
            args.append(f"--exclude={line}")
    args.extend(_remote_rsync_args(task))
    if task.aux_args.strip():
        args.extend(task.aux_args.split())

    args.extend(["-e", _ssh_command(source)])

    remote = f"{source.user}@{source.host}:{task.remote_path if remote_path is None else remote_path}"
    args.extend([remote, f"{FD_PATH_PREFIX}/{destination.fileno()}/"])
    return args


def build_syncoid_args(task: Task, source: Source) -> list[str]:
    """syncoid (ZFS replication). remote_path/local_path are ZFS dataset names."""
    user = validate_ssh_user(source.user)
    host = validate_ssh_host(source.host)
    remote_dataset = validate_zfs_source(task.remote_path)
    destination = validate_zfs_destination(task.local_path)
    args = ["syncoid"]
    if task.syncoid_recursive:
        args.append("--recursive")
    if task.syncoid_no_sync_snap:
        args.append("--no-sync-snap")
    if task.syncoid_compress and task.syncoid_compress != "none":
        args.append(f"--compress={task.syncoid_compress}")
    if task.syncoid_force_full:
        # Destroy a diverged/pre-existing target and do a full initial send.
        # Recovers a replica that shares no snapshots with the source (syncoid
        # otherwise "cowardly refuses to destroy your existing target").
        args.append("--force-delete")
    args.append(f"--sshkey={source.ssh_key_path}")
    if source.port and source.port != 22:
        args.append(f"--sshport={source.port}")
    # Match the rsync path's SSH behaviour. syncoid's ssh otherwise strict-checks
    # against the ephemeral /root/.ssh/known_hosts, so a container recreate breaks
    # every task with "Host key verification failed". accept-new + a known_hosts
    # in the persistent /data volume learns the host key once and keeps it.
    args.append("--sshoption=StrictHostKeyChecking=accept-new")
    args.append(f"--sshoption=UserKnownHostsFile={settings.data_dir / 'known_hosts'}")
    args.append("--sshoption=BatchMode=yes")
    args.append("--sshoption=ServerAliveInterval=30")
    if task.syncoid_extra_args.strip():
        extra = task.syncoid_extra_args.split()
        # Pullbackup never mirrors source deletions onto the destination.
        if any(a.split("=", 1)[0] == FORBIDDEN_SYNCOID_FLAG for a in extra):
            raise ValueError(f"{FORBIDDEN_SYNCOID_FLAG} is not allowed: destination retention never mirrors the source")
        args.extend(extra)
    src = f"{user}@{host}:{remote_dataset}"  # remote ZFS dataset
    args.extend([src, destination])                          # local ZFS dataset
    return args


def validate_destination(task: Task, source: Source) -> None:
    """Reject an unsafe destination without writing anything.

    Runs before the concurrency semaphore so a bad row fails fast, and stays
    side-effect free: a run that is validated but never executed must not leave an
    empty directory behind. Uses the same no-follow traversal as execution.
    """
    if task.task_type == "syncoid":
        build_syncoid_args(task, source)
        return
    pinned = fs.walk_destination(task.local_path, create=False)
    if pinned is not None:
        pinned.close()


def build_command(task: Task, source: Source) -> list[str]:
    """Build a command for `task`, validating and materializing its destination.

    For rsync the destination is opened root-relative with no-follow semantics
    (creating missing components), then closed again. Use this for inspecting the
    argv; callers that actually execute must use `pinned_command`, which keeps the
    descriptor open across the exec so the argument cannot dangle.
    """
    if task.task_type == "syncoid":
        return build_syncoid_args(task, source)
    with fs.open_destination(task.local_path, create=True) as destination:
        return build_rsync_args(task, source, destination=destination)


@contextmanager
def pinned_command(task: Task, source: Source, *, remote_path: Optional[str] = None):
    """Yield `(args, pass_fds)` with the destination descriptor held open.

    The descriptor must outlive `create_subprocess_exec`: rsync resolves
    `/proc/self/fd/N` in its own process, so the fd has to be inherited and still
    open at exec time. Closing it earlier would leave a dangling argument.
    """
    if task.task_type == "syncoid":
        # ZFS receive creates its own dataset; there is no filesystem path to pin.
        yield build_syncoid_args(task, source), ()
        return
    # `create=True`: making the directory is itself a write, so it happens through
    # the same root-relative, no-follow traversal as the transfer.
    with fs.open_destination(task.local_path, create=True) as destination:
        yield (
            build_rsync_args(task, source, destination=destination, remote_path=remote_path),
            (destination.fileno(),),
        )


def validate_zfs_destination(dataset: str) -> str:
    """Return a safe configured ZFS destination descendant or fail closed."""
    if not _ZFS_DATASET.fullmatch(dataset):
        raise ValueError("ZFS destination has an invalid dataset name")
    allowed_roots = settings.zfs_dest_roots_list
    if not allowed_roots:
        raise ValueError("ZFS destination roots are not configured")
    for root in allowed_roots:
        if not _ZFS_DATASET.fullmatch(root):
            raise ValueError("ZFS destination root configuration is invalid")
        if dataset.startswith(f"{root}/"):
            return dataset
    raise ValueError("ZFS destination is outside configured roots")


def validate_zfs_source(dataset: str) -> str:
    """Return a source ZFS dataset name or reject executable syntax."""
    if not _ZFS_DATASET.fullmatch(dataset):
        raise ValueError("ZFS source has an invalid dataset name")
    return dataset


def validate_ssh_host(host: str) -> str:
    """Return a DNS-name/IPv4-shaped SSH host or reject executable syntax."""
    if len(host) > 253 or not _SSH_HOST.fullmatch(host):
        raise ValueError("SSH host has an invalid name")
    return host


def validate_ssh_user(user: str) -> str:
    """Return a portable SSH username or reject executable syntax."""
    if len(user) > 255 or not _SSH_USER.fullmatch(user):
        raise ValueError("SSH user has an invalid name")
    return user


# The ONE snapshot family `prune_keep_hourly` ever touches, as a name prefix
# under the destination ROOT dataset (`<dataset>@<prefix>`). Child datasets and
# every other family are never matched. The settings lint reads this constant
# and `prune_scope`, so what it warns about cannot drift from what pruning does.
PRUNE_FAMILY_PREFIX = "zfs-auto-snap_hourly-"


@dataclass(frozen=True)
class PruneScope:
    keep: int
    family_prefix: str
    covers_descendants: bool = False


def prune_scope(task: Task) -> Optional[PruneScope]:
    """What post-run pruning will do for `task`, or None when it will do nothing.

    This is the runner's own decision (`_execute_run` calls it), not a
    description of it: pruning runs only for a syncoid task with a retention
    count, and only over `PRUNE_FAMILY_PREFIX` on the root destination dataset.
    """
    if (
        task.task_type == "syncoid"
        and task.prune_keep_hourly
        and not snapshot_retention.retention_enabled(task)
    ):
        return PruneScope(keep=task.prune_keep_hourly, family_prefix=PRUNE_FAMILY_PREFIX)
    return None


# ---------------------------------------------------------------------------
# Name-agnostic retention (services/snapshot_retention.py), wired into the run.
# ---------------------------------------------------------------------------

async def _low_destination_space(task: Task) -> bool:
    """True when the destination's `available` is below the task's low-space
    floor. One read-only probe; any failure answers False (no retention on a
    guess)."""
    from . import capacity

    try:
        dataset = validate_zfs_destination(task.local_path)
        timeout = max(1, int(settings.capacity_probe_timeout_seconds))
        result = await asyncio.wait_for(
            capacity.probe_datasets((dataset,), float(timeout)), timeout + 1
        )
        stat = result.stats.get(dataset)
        if stat is None or stat.available is None:
            return False
        with Session(engine) as session:
            return stat.available < capacity.low_space_floor(session, task)
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001
        return False


_recovery_tasks: set = set()


async def _run_retention(task: Task, source: Source, emit, deadline, trigger: str) -> None:
    """Run name-agnostic retention; a failure is logged and never fails the run.
    A timeout is the caller's to handle (RunTimeout propagates)."""
    try:
        await snapshot_retention.apply_task(task, source, emit, deadline, trigger)
    except (RunTimeout, asyncio.CancelledError):
        raise
    except Exception as e:  # noqa: BLE001
        emit(f"\n# retention error: {e}\n")


def schedule_retention_recovery(task_id: int) -> None:
    """Fire one retention-only pass for a task whose destination is too full to
    receive. At most one in flight per task; takes the destination exclusion."""
    if task_id in _recovery_tasks:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    _recovery_tasks.add(task_id)
    job = loop.create_task(_retention_recovery(task_id))
    job.add_done_callback(lambda _t: _recovery_tasks.discard(task_id))


async def _retention_recovery(task_id: int) -> None:
    with Session(engine) as session:
        task = session.get(Task, task_id)
        source = session.get(Source, task.source_id) if task else None
        if not task or not source or not snapshot_retention.retention_enabled(task):
            return
        session.expunge_all()
    try:
        key = _destination_key(task)
        log_path = settings.log_dir / (
            f"retention-task-{task_id}-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}.log"
        )
        # Run ids are positive; a negative holder id can never collide with one.
        async with _destination_exclusion(-task_id, key):
            deadline = _run_deadline(settings.run_timeout_seconds)
            await snapshot_retention.apply_task(
                task, source, snapshot_retention.file_emitter(log_path), deadline, "destination_full"
            )
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 - recovery is best effort and retried on the next probe
        log.exception("retention recovery for task %s failed", task_id)


async def _prune_zfs_hourly(
    dataset: str, keep: int, log_path: Path, deadline: Optional[float] = None
) -> None:
    """Keep the N newest zfs-auto-snap_hourly snapshots on `dataset`, destroy older ones.
    Mirrors the user's syncoid script: anchored to `<dataset>@zfs-auto-snap_hourly-`.

    `deadline` is the run's absolute loop deadline, shared with the transfer.
    It is not optional in practice: pruning runs AFTER the transfer but still
    inside the destination exclusion, the concurrency permit, the source lock,
    AND the ownership entry — so a `zfs list`/`zfs destroy` that blocks on a
    suspended pool wedges the run exactly as the hung transfer did in
    September, with the watchdog unable to help because the run is legitimately
    owned. Found by review on the first version of this fix, which bounded only
    the transfer.
    """
    if keep < 1:
        raise ValueError("prune retention must be at least 1")
    dataset = validate_zfs_destination(dataset)
    proc = await asyncio.create_subprocess_exec(
        "zfs", "list", "-H", "-t", "snapshot", "-o", "name", "-s", "creation", "-r", dataset,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        start_new_session=True,
    )
    try:
        out, _ = await _communicate_bounded(proc, deadline)
    except asyncio.CancelledError:
        await _shield_process_cleanup(proc)
        raise
    prefix = f"{dataset}@{PRUNE_FAMILY_PREFIX}"
    snaps = [ln for ln in out.decode(errors="replace").splitlines() if ln.startswith(prefix)]
    excess = len(snaps) - keep
    with open(log_path, "ab") as logf:
        logf.write(f"\n# prune: {len(snaps)} hourly snaps on {dataset}, keep {keep} -> destroy {max(0, excess)}\n".encode())
        for s in snaps[: max(0, excess)]:
            p = await asyncio.create_subprocess_exec(
                "zfs", "destroy", s,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                start_new_session=True,
            )
            try:
                o, _ = await _communicate_bounded(p, deadline)
            except asyncio.CancelledError:
                await _shield_process_cleanup(p)
                raise
            logf.write(f"destroy {s}: rc={p.returncode} {o.decode(errors='replace').strip()}\n".encode())


_SYNCOID_BYTES = re.compile(r"(\d[\d.]*)\s*([KMGT]?)i?B(?:ytes)?\s+(?:sent|received|transferred)", re.I)
_STATS_FILES = re.compile(r"Number of regular files transferred:\s+([\d,]+)")
_STATS_BYTES = re.compile(r"Total transferred file size:\s+([\d,]+)\s+bytes")
# syncoid announces each send as "Sending incremental a ... b (~ 34.4 MB):" (or
# "Sending oldest full snapshot ... (~ 4.2 GB):", or "... (~ 3.2 GB remaining):"
# when resuming). Binary units, as syncoid prints them.
_SYNCOID_SEND_SIZE = re.compile(r"\(~\s*([\d.]+)\s*([KMGTP]?)B(?:\s+remaining)?\)\s*:")
_SYNCOID_UNITS = {"": 1, "K": 1 << 10, "M": 1 << 20, "G": 1 << 30, "T": 1 << 40, "P": 1 << 50}


def _parse_syncoid_bytes(log_text: str) -> Optional[int]:
    """Sum of syncoid's announced send sizes (an estimate), or None when none."""
    total = None
    for number, unit in _SYNCOID_SEND_SIZE.findall(log_text):
        try:
            size = int(float(number) * _SYNCOID_UNITS[unit])
        except ValueError:
            continue
        total = (total or 0) + size
    return total


_STATS_LISTED = re.compile(r"^Number of files:\s+([\d,]+)(?: \(([^)\n]*)\))?", re.M)


def _parse_listed(log_text: str) -> Optional[int]:
    """Non-directory entries rsync listed ('Number of files:'), even when none transferred.

    rsync counts the root directory itself, so an empty source reports
    'Number of files: 1 (dir: 1)'; with the '(reg: .., dir: ..)' breakdown the
    directories are left out. Without a breakdown (old rsync) the total is used.
    """
    m = _STATS_LISTED.search(log_text)
    if not m:
        return None
    total = int(m.group(1).replace(",", ""))
    if not m.group(2):
        return total
    dirs = sum(int(n.replace(",", "")) for n in re.findall(r"\bdir:\s*([\d,]*\d)", m.group(2)))
    return max(total - dirs, 0)


def _parse_stats(log_text: str) -> tuple[Optional[int], Optional[int]]:
    files = bytes_ = None
    m = _STATS_FILES.search(log_text)
    if m:
        files = int(m.group(1).replace(",", ""))
    m = _STATS_BYTES.search(log_text)
    if m:
        bytes_ = int(m.group(1).replace(",", ""))
    return files, bytes_


async def _terminate_process_group(proc: asyncio.subprocess.Process) -> None:
    """Terminate and reap the isolated process group for a cancelled run."""
    if proc.returncode is not None:
        await proc.wait()
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    try:
        await asyncio.wait_for(proc.wait(), timeout=5)
    except TimeoutError:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        await proc.wait()


async def _shield_process_cleanup(proc: asyncio.subprocess.Process) -> None:
    """Finish process cleanup even if the execution task is cancelled again."""
    cleanup = asyncio.create_task(_terminate_process_group(proc))
    while True:
        try:
            await asyncio.shield(cleanup)
            return
        except asyncio.CancelledError:
            if cleanup.done():
                cleanup.result()
                return


def _run_deadline(timeout: int) -> Optional[float]:
    """The absolute loop time by which a run must be finished, or None.

    A single deadline for the whole run rather than a per-subprocess timeout.
    Per-subprocess bounds would let a run with a transfer plus a prune take up
    to twice its configured ceiling, and — worse — a prune with many `zfs
    destroy` calls could take the ceiling EACH, which is unbounded again by
    another name. What the operator configures is how long a run may take.
    """
    if timeout <= 0:
        return None
    return asyncio.get_running_loop().time() + timeout


def _remaining(deadline: Optional[float]) -> Optional[float]:
    """Seconds left before `deadline`, or None when unbounded. Never negative."""
    if deadline is None:
        return None
    return max(0.0, deadline - asyncio.get_running_loop().time())


async def _reap_fatal_group(proc: asyncio.subprocess.Process) -> bool:
    """Terminate the group of a run ended on a proven fatal receive error.

    Returns True only when the group is PROVEN empty. First the one existing
    TERM -> 5s -> KILL path (`_shield_process_cleanup`), which only covers a
    leader that is still alive; then a KILL sweep of the same group, because a
    TERM-immune descendant (a stuck ssh, a `zfs receive`) outlives a leader that
    died of TERM and would keep writing after ownership was released. The group
    id stays reserved while any member lives, so signalling it cannot reach an
    unrelated process. Bounded, and the result is reported honestly: False means
    something in the group was still signalable at the bound.
    """
    await _shield_process_cleanup(proc)
    loop = asyncio.get_running_loop()
    stop = loop.time() + FATAL_REAP_SECONDS
    while True:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            return True
        if loop.time() >= stop:
            return False
        await asyncio.sleep(0.05)


async def _hold_until_group_gone(proc: Optional[asyncio.subprocess.Process]) -> None:
    """Keep sweeping KILL at an un-reaped group until it is proven empty.

    Used only after an UNPROVEN fatal reap, while the run's owners are still
    held. Returns once `killpg` reports no such group (proof)."""
    if proc is None:
        return
    while True:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            return
        await asyncio.sleep(FATAL_HOLD_POLL_SECONDS)


async def _await_bounded_or_fatal(
    proc: asyncio.subprocess.Process,
    remaining: Optional[float],
    timeout: int,
    fatal: asyncio.Event,
) -> int:
    """`_await_bounded` that also ends the run when `fatal` is set while the
    child is still alive. A natural exit that wins the race keeps its own exit
    code (no reap, ordinary classification); the wall ceiling is unchanged."""
    wait_task = asyncio.ensure_future(proc.wait())
    fatal_task = asyncio.ensure_future(fatal.wait())
    try:
        done, _ = await asyncio.wait(
            {wait_task, fatal_task},
            timeout=remaining,
            return_when=asyncio.FIRST_COMPLETED,
        )
    except asyncio.CancelledError:
        await _shield_process_cleanup(proc)
        raise
    finally:
        for task in (wait_task, fatal_task):
            if not task.done():
                task.cancel()
        await asyncio.gather(wait_task, fatal_task, return_exceptions=True)
    if wait_task in done and not wait_task.cancelled():
        return wait_task.result()
    if fatal_task in done:
        # The tool usually exits by itself right after printing its fatal line;
        # give it a moment so a natural exit keeps its own exit code and is
        # classified the ordinary way. Only a still-live group is reaped.
        try:
            return await asyncio.wait_for(proc.wait(), FATAL_EXIT_GRACE_SECONDS)
        except TimeoutError:
            pass
        log.error("proven fatal receive error; terminating the run's process group")
        proven = await _shield_fatal_reap(proc)
        raise RunFatalReceive(proven)
    log.error(
        "run subprocess exceeded the %ss execution timeout; terminating "
        "its process group",
        timeout,
    )
    await _shield_process_cleanup(proc)
    raise RunTimeout(timeout)


async def _shield_fatal_reap(proc: asyncio.subprocess.Process) -> bool:
    """`_reap_fatal_group`, finished even if the execution task is cancelled.

    A cancellation that arrives meanwhile is not lost: the reap completes (the
    group is never abandoned half-killed) and the cancellation is then re-raised,
    so an operator cancel still ends as `cancelled`."""
    cleanup = asyncio.create_task(_reap_fatal_group(proc))
    cancelled = False
    while True:
        try:
            proven = await asyncio.shield(cleanup)
            break
        except asyncio.CancelledError:
            cancelled = True
            if cleanup.done():
                proven = cleanup.result()
                break
    if cancelled:
        raise asyncio.CancelledError()
    return proven


async def _await_bounded(
    proc: asyncio.subprocess.Process,
    deadline: Optional[float],
    timeout: int,
    fatal: Optional[asyncio.Event] = None,
) -> int:
    """Wait for `proc`, killing its process group if the run's deadline passes.

    The missing ceiling from the 2026-09 incident. `proc.wait()` alone is
    unbounded, and a subprocess stuck on a dead network path or a refused
    `zfs receive` never returns — so the execution slot, and with it every
    subsequent admission for that source, is held until somebody restarts the
    application.

    `deadline is None` restores the unbounded wait verbatim. Deliberately a
    plain `proc.wait()` rather than `wait_for(..., timeout=None)` so there is
    nothing between the caller and the pre-fix behaviour on that path.

    On expiry the group is torn down through `_terminate_process_group` — the
    same TERM -> 5s -> KILL escalation cancellation uses. There is exactly one
    kill path in this module on purpose: a second one would inevitably drift,
    and the failure mode of drift here is a timeout that reaps the direct child
    while leaving the ssh, or the `zfs send | zfs receive` pipeline, running
    against the destination.

    Cancellation arriving DURING the bounded wait is re-raised untouched after
    the same shielded cleanup the unbounded path used, so an operator cancel
    and an application shutdown behave exactly as they did before.
    """
    remaining = _remaining(deadline)
    if fatal is not None:
        return await _await_bounded_or_fatal(proc, remaining, timeout, fatal)
    if remaining is None:
        return await proc.wait()
    try:
        return await asyncio.wait_for(proc.wait(), remaining)
    except TimeoutError:
        log.error(
            "run subprocess exceeded the %ss execution timeout; terminating "
            "its process group",
            timeout,
        )
        await _shield_process_cleanup(proc)
        raise RunTimeout(timeout) from None
    except asyncio.CancelledError:
        await _shield_process_cleanup(proc)
        raise


async def _communicate_bounded(
    proc: asyncio.subprocess.Process, deadline: Optional[float]
) -> tuple[bytes, Optional[bytes]]:
    """`proc.communicate()` under the run's deadline, killing the group on expiry.

    The prune path reads a subprocess's output rather than only waiting on it,
    so it needs its own bounded form. Same deadline, same single kill path.
    """
    remaining = _remaining(deadline)
    if remaining is None:
        return await proc.communicate()
    try:
        return await asyncio.wait_for(proc.communicate(), remaining)
    except TimeoutError:
        log.error(
            "run subprocess exceeded the execution deadline during pruning; "
            "terminating its process group"
        )
        await _shield_process_cleanup(proc)
        raise RunTimeout("prune") from None


async def _select_source_snapshot(
    task: Task, source: Source, deadline: Optional[float]
) -> tuple[str, datetime]:
    """The newest matching source snapshot `(name, time UTC)`, or `SnapshotError`.

    Lists `<remote_path>.zfs/snapshot/` with the transfer's SSH identity and
    remote rsync command (`_remote_rsync_args`, from `use_sudo` alone): no new
    remote privilege. Fails closed: any problem raises, nothing searches
    elsewhere or falls back to the live folder.
    """
    # A stored task that would be refused today fails here, before anything runs.
    problem = source_snapshot.config_problem(task)
    if problem:
        raise source_snapshot.SnapshotError(problem)
    tz = source_snapshot.zone(task.source_snapshot_tz)
    argv = [
        "rsync",
        "--list-only",
        *_remote_rsync_args(task),
        "-e",
        _ssh_command(source),
        f"{source.user}@{source.host}:{source_snapshot.list_path(task.remote_path)}",
    ]
    proc = await asyncio.create_subprocess_exec(
        *argv,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    try:
        out, _err = await _communicate_bounded(proc, deadline)
    except asyncio.CancelledError:
        await _shield_process_cleanup(proc)
        raise
    if proc.returncode != 0:
        raise source_snapshot.SnapshotError(
            f"could not list source snapshots (rsync exit {proc.returncode})"
        )
    entries = source_snapshot.parse_listing((out or b"").decode(errors="replace"))
    return source_snapshot.choose(
        entries,
        task.source_snapshot_prefix,
        tz,
        utcnow(),
        task.source_snapshot_max_age_hours or 0,
    )


async def _execute_run(run_id: int) -> int:
    """Execute a run that was already admitted and return its id."""
    with Session(engine) as session:
        run = session.get(Run, run_id)
        if not run:
            raise ValueError(f"run {run_id} not found")
        task = session.get(Task, run.task_id)
        if not task:
            raise ValueError(f"task {run.task_id} not found")
        source = session.get(Source, task.source_id)
        if not source:
            raise ValueError(f"source {task.source_id} not found")
        # Validate the destination before admitting the run to the semaphore, so an
        # unsafe row fails fast exactly as it did before. This does NOT create the
        # directory: the handle used for the exec is opened later, in
        # `pinned_command`, so a run that never executes writes nothing.
        validate_destination(task, source)
        # Computed here, inside the validated block, so the key is derived from
        # the same canonicalization the boundary just accepted.
        destination_key = _destination_key(task)
        log_path = settings.log_dir / run.log_filename

    # Acquisition order is fixed everywhere: destination, then the global limit,
    # then the source. A single order is what makes this deadlock-free.
    #
    # The destination is taken OUTSIDE the semaphore deliberately. A run waiting
    # for a busy destination holds no concurrency permit, so it cannot occupy a
    # slot that an unrelated backup could be using — which is the whole point of
    # the change.
    async with (
        _destination_exclusion(run_id, destination_key),
        _global_sem,
        _source_lock(source.id),
    ):
        with Session(engine) as session:
            run = session.get(Run, run_id)
            if not run:
                raise ValueError(f"run {run_id} not found")
            if run.state != RunState.pending:
                raise RunNotOwnedError(f"run {run_id} is not pending")
            run.state = RunState.running
            run.started_at = utcnow()
            session.add(run)
            session.commit()

        # The rsync destination directory is created inside `pinned_command` via the
        # same root-relative no-follow traversal that produces the handed-to-rsync
        # descriptor; syncoid's target is a ZFS dataset `zfs receive` creates itself.

        # Read once, here, rather than at each use. A run is bounded by the
        # ceiling that was configured when it STARTED; a reload mid-transfer
        # must not retroactively shorten a transfer that is already copying.
        #
        # ONE deadline for the whole run, not one per subprocess. The prune
        # that follows a syncoid transfer shares it, so a run cannot spend its
        # full ceiling on the transfer and then its full ceiling again on
        # pruning — which would be the same unboundedness wearing a bound's
        # clothing.
        timeout = settings.run_timeout_seconds
        deadline = _run_deadline(timeout)

        exit_code: Optional[int] = None
        proc: Optional[asyncio.subprocess.Process] = None
        cancellation: Optional[asyncio.CancelledError] = None
        timed_out_after: Optional[int] = None
        capture_failed = False
        fatal_receive: Optional[RunFatalReceive] = None
        snapshot_error: Optional[str] = None
        chosen: Optional[tuple[str, datetime]] = None
        try:
            # A stored row that would be refused at the API fails here, before
            # anything is opened or transferred: --delete must never reach
            # another task's destination.
            with Session(engine) as session:
                overlap = delete_overlap_problem(session, task, exclude_id=task.id)
            if overlap:
                raise DestinationOverlapError(overlap)
            # Source-snapshot task: choose the snapshot BEFORE the destination is
            # opened, so a failure here leaves the destination untouched and no
            # transfer (hence no --delete) ever starts. SnapshotError is handled
            # below; there is no live-folder fallback.
            if source_snapshot.enabled(task):
                chosen = await _select_source_snapshot(task, source, deadline)
                with Session(engine) as session:
                    stored = session.get(Run, run_id)
                    stored.source_snapshot, stored.source_snapshot_at = chosen
                    session.add(stored)
                    session.commit()
            # The destination descriptor is opened here and stays open across
            # `create_subprocess_exec`, because rsync dereferences /proc/self/fd/N
            # in its own process. For rsync this also performs the no-follow
            # directory creation that used to be a separate pathname `mkdir`.
            with pinned_command(
                task,
                source,
                remote_path=None
                if chosen is None
                else source_snapshot.snapshot_source(task.remote_path, chosen[0]),
            ) as (args, pass_fds):
                with open(log_path, "wb") as logf:
                    logf.write(f"# pullbackup run {run_id} ({task.task_type})\n# args: {' '.join(args)}\n\n".encode())
                    if chosen is not None:
                        logf.write(
                            f"# source snapshot selected: {chosen[0]} (taken {chosen[1]:%Y-%m-%d %H:%M} UTC); "
                            f"copying from it has started\n\n".encode()
                        )
                    logf.flush()
                    if snapshot_retention.retention_enabled(task) and await _low_destination_space(task):
                        # Recovery BEFORE the transfer: a destination under its
                        # low-space floor frees what retention allows first.
                        # Written through this handle so the lines are not
                        # overwritten by the transfer log that follows.
                        await _run_retention(
                            task, source, lambda text: logf.write(text.encode()), deadline, "low_space"
                        )
                        logf.flush()

                    # Separate pipes, framed into the log (log_capture): one
                    # merged fd let unterminated progress glue onto diagnostics.
                    capture = log_capture.LogCapture(
                        logf, fatal=run_diagnostics.fatal_receive_pattern(task.task_type)
                    )
                    out_fd, err_fd = await capture.open()
                    try:
                        proc = await asyncio.create_subprocess_exec(
                            *args,
                            stdout=out_fd,
                            stderr=err_fd,
                            start_new_session=True,
                            pass_fds=pass_fds,
                        )
                    except BaseException:
                        await capture.settle()
                        raise
                    capture.release_child_ends()
                    try:
                        exit_code = await _await_bounded(
                            proc, deadline, timeout, capture.fatal_event
                        )
                    finally:
                        # `_await_bounded` has reaped the group on timeout and
                        # cancellation, so the pipes reach EOF; settle is bounded.
                        await capture.settle()
                        capture_failed = capture.failed
        except RunTimeout:
            # The bound that did not exist during the 2026-09 incident. The
            # subprocess group has already been terminated by `_await_bounded`,
            # through the SAME TERM -> 5s -> KILL path a cancellation uses —
            # there is deliberately only one kill path in this module, so a
            # timeout cannot leave the ssh or the `zfs send | zfs receive`
            # pipeline behind when a cancellation would not.
            timed_out_after = timeout
            with open(log_path, "ab") as logf:
                logf.write(
                    f"\n# runner timeout after {timeout}s; subprocess group "
                    f"terminated\n".encode()
                )
            exit_code = -1
        except DestinationOverlapError as e:
            snapshot_error = f"destination overlap: {e}"
            with open(log_path, "wb") as logf:
                logf.write(
                    f"# pullbackup run {run_id} ({task.task_type})\n"
                    f"# {snapshot_error}\n# no transfer was started\n".encode()
                )
            exit_code = -1
        except source_snapshot.SnapshotError as e:
            # Fail closed: nothing was transferred and the destination was not
            # opened. The message is the operator's whole explanation.
            snapshot_error = f"source snapshot: {e}"
            with open(log_path, "wb") as logf:
                logf.write(
                    f"# pullbackup run {run_id} ({task.task_type})\n"
                    f"# {snapshot_error}\n# no transfer was started\n".encode()
                )
            exit_code = -1
        except RunFatalReceive as fatal:
            # A positively classified fatal receive error ended the run; the
            # group was reaped (and proven empty or not) before this raised, so
            # the owners below are released only after that.
            fatal_receive = fatal
            with open(log_path, "ab") as logf:
                logf.write(
                    b"\n# runner: proven fatal receive error; subprocess group "
                    + (b"terminated" if fatal.cleanup_proven else b"termination NOT proven")
                    + b"\n"
                )
            exit_code = -1
        except asyncio.CancelledError as exc:
            cancellation = exc
            if proc is not None:
                await _shield_process_cleanup(proc)
            with open(log_path, "ab") as logf:
                logf.write(b"\n# runner cancelled; subprocess group terminated\n")
            exit_code = -1
        except Exception as e:  # subprocess launch / FS error
            if exit_code == 0:
                # Capture teardown (including closing the sink) can fail after
                # the child exits. Keep its status; don't append to a failed sink.
                capture_failed = True
            else:
                with open(log_path, "ab") as logf:
                    logf.write(f"\n# runner error: {e}\n".encode())
                exit_code = -1

        # Read and qualify transfer output before maintenance can act on it or
        # append to it. Missing evidence must not masquerade as a clean log.
        stats_error = False
        try:
            files, bytes_ = _parse_stats(log_text := log_path.read_text(errors="replace"))
            listed = _parse_listed(log_text) if task.task_type == "rsync" else None
            if task.task_type == "syncoid" and bytes_ is None:
                bytes_ = _parse_syncoid_bytes(log_text)
        except (OSError, ValueError):
            files = bytes_ = listed = None
            stats_error = True

        qualification = None
        if exit_code == 0:
            if capture_failed:
                qualification = run_diagnostics.unverifiable(
                    task.task_type, 0, "the run log could not be fully captured"
                )
            elif stats_error:
                qualification = run_diagnostics.unverifiable(
                    task.task_type, 0, "the run log could not be read or processed"
                )
            else:
                try:
                    qualification = run_diagnostics.classify(task.task_type, 0, log_path)
                except Exception:
                    qualification = run_diagnostics.unverifiable(
                        task.task_type, 0, "the run log could not be classified"
                    )
        verified_complete = qualification is not None and not qualification.cause

        # Out of space: a proven fatal receive (its group reaped) or a failed
        # transfer whose log classifies as enospc. Classified HERE, before any
        # retention text is appended to the log, and reused below.
        failure_diag = None
        if (
            exit_code != 0
            and cancellation is None
            and timed_out_after is None
            and fatal_receive is None
            and snapshot_error is None
        ):
            try:
                failure_diag = run_diagnostics.classify(task.task_type, exit_code, log_path)
            except Exception:  # noqa: BLE001
                failure_diag = None
        out_of_space = (
            cancellation is None
            and timed_out_after is None
            and (
                (fatal_receive is not None and fatal_receive.cleanup_proven)
                or (failure_diag is not None and failure_diag.cause == "enospc")
                or (exit_code == 0 and qualification is not None and qualification.cause == "enospc")
            )
        )

        # Name-agnostic retention (replaces the legacy hourly prune for tasks
        # that set it): after every verified transfer, and on the out-of-space
        # path so a full replica recovers without a successful transfer.
        retention_trigger = None
        if snapshot_retention.retention_enabled(task) and cancellation is None:
            if verified_complete:
                retention_trigger = "after_transfer"
            elif out_of_space:
                retention_trigger = "out_of_space"
        if retention_trigger is not None:
            try:
                await _run_retention(
                    task, source, snapshot_retention.file_emitter(log_path), deadline, retention_trigger
                )
            except RunTimeout:
                with open(log_path, "ab") as logf:
                    logf.write(
                        f"\n# runner timeout after {timeout}s during retention; "
                        f"subprocess group terminated\n".encode()
                    )
                if verified_complete:
                    # Same as a hung legacy prune: the run did not finish.
                    timed_out_after = timeout
                    exit_code = -1

        # Syncoid: optional legacy hourly prune on the destination root dataset.
        if verified_complete and prune_scope(task) is not None:
            try:
                await _prune_zfs_hourly(
                    task.local_path, task.prune_keep_hourly, log_path, deadline
                )
            except RunTimeout:
                # A hung prune is a wedge, not a cosmetic post-step failure.
                # It holds the destination, the concurrency permit, the source
                # lock and the ownership entry exactly as the transfer does, so
                # swallowing it into the generic handler below would leave the
                # run `success` while its resources stayed held — the September
                # incident with a friendlier state name. The transfer DID
                # succeed, but the run did not finish, so the run is failed.
                timed_out_after = timeout
                with open(log_path, "ab") as logf:
                    logf.write(
                        f"\n# runner timeout after {timeout}s during prune; "
                        f"subprocess group terminated\n".encode()
                    )
                exit_code = -1
            except Exception as e:
                with open(log_path, "ab") as logf:
                    logf.write(f"\n# prune error: {e}\n".encode())

        with Session(engine) as session:
            run = session.get(Run, run_id)
            run.finished_at = utcnow()
            run.exit_code = exit_code
            run.bytes_transferred = bytes_
            run.files_transferred = files
            run.files_listed = listed
            run.state = RunState.success if verified_complete else RunState.failed
            if cancellation is not None:
                # An OPERATOR cancellation gets its own terminal state, because
                # `failed` would misreport a deliberate stop as a broken
                # transfer. A cancellation from anywhere else — application
                # shutdown, in particular — keeps `failed`: there the run really
                # was interrupted rather than stopped on purpose, and an
                # operator reading the history needs to tell the two apart.
                if _cancel_was_requested(run_id):
                    run.state = RunState.cancelled
                run.error_message = "run cancelled"
            elif timed_out_after is not None:
                # `failed`, never `cancelled`: nobody asked for this and the
                # backup did not happen. The bound is named in the message
                # because the operator's next decision is exactly "was this a
                # wedge, or is this transfer legitimately longer than the
                # ceiling I configured" — and they cannot make it from a bare
                # "timed out".
                run.state = RunState.failed
                run.error_message = (
                    f"run exceeded the {timed_out_after}s execution timeout "
                    f"and its process group was terminated"
                )
            elif fatal_receive is not None:
                # `failed`: a proven fatal receive error, with the tool's real
                # cause. Never success and never `cancelled`.
                run.state = RunState.failed
                fatal_diag = run_diagnostics.fatal_receive(
                    task.task_type, fatal_receive.cleanup_proven
                )
                run.error_message = fatal_diag.message
                run.diagnostic = fatal_diag.as_json()
            elif snapshot_error is not None:
                run.state = RunState.failed
                run.error_message = snapshot_error
            elif qualification is not None and not verified_complete:
                run.error_message = qualification.message
                run.diagnostic = qualification.as_json()
            elif exit_code != 0:
                diagnosis = failure_diag or run_diagnostics.classify(task.task_type, exit_code, log_path)
                run.error_message = diagnosis.message
                run.diagnostic = diagnosis.as_json()
                claim = diagnosis.coverage
                if claim.coverage:
                    # Still `failed`: 24 is never success. The claim only
                    # records WHY and how much, and lets due.py hold the
                    # debt instead of rescanning the whole tree.
                    run.coverage = claim.coverage
                    run.omitted_count = claim.omitted
                    run.prior_success_run_id = session.exec(
                        select(Run.id)
                        .where(Run.task_id == run.task_id, Run.state == RunState.success)
                        .order_by(Run.finished_at.desc())
                    ).first()
            session.add(run)
            # Settle the due obligation in the SAME transaction that makes the
            # run terminal, so a success clears the debt it satisfied
            # atomically and a failure schedules its retry with it.
            owed = session.exec(
                select(TaskDue).where(TaskDue.run_id == run_id)
            ).first()
            if owed is not None:
                due.apply_run_outcome(session, owed, run)
            session.commit()

        # fire-and-forget notifications
        from . import notify
        asyncio.create_task(notify.dispatch(run_id))
        if fatal_receive is not None and not fatal_receive.cleanup_proven:
            # The run row is already terminal and honest. The group could not
            # be proven gone, so a writer may still be alive: KEEP the
            # destination, global slot and source held (an overlapping run
            # against a live writer is the harm) until a later sweep proves
            # the group empty. A cancellation or process exit ends the wait;
            # in-memory ownership then dies with this process and startup
            # recovery owns what remains.
            await _hold_until_group_gone(proc)
        if cancellation is not None:
            raise cancellation
        return run_id


def _cancel_was_requested(run_id: int) -> bool:
    """True when an operator asked for this specific run to stop.

    The distinction matters at terminalization: an operator cancellation is
    ``cancelled``, while any other interruption (application shutdown, a crashed
    owner) stays ``failed``. Both write ``error_message = "run cancelled"``, so
    the state is the only thing that tells them apart in the history.
    """
    owner = _run_owners.get(run_id)
    return owner is not None and owner.cancel_requested


def _terminalize_owned_run(run_id: int, error_message: str) -> bool:
    """Fail an active run when its execution owner exits before terminalization."""
    with Session(engine) as session:
        run = session.get(Run, run_id)
        if not run or run.state not in (RunState.pending, RunState.running):
            return False
        run.state = (
            RunState.cancelled
            if error_message == "run cancelled" and _cancel_was_requested(run_id)
            else RunState.failed
        )
        run.finished_at = utcnow()
        run.exit_code = -1
        run.error_message = error_message
        session.add(run)
        session.commit()
        return True


def _terminalize_cancelled_run(run_id: int) -> bool:
    return _terminalize_owned_run(run_id, "run cancelled")


async def execute_run(run_id: int) -> int:
    """Execute an admitted run and terminalize it if its owner exits early.

    Ownership is registered here rather than in ``start_admitted_run`` so that
    every path into execution — the HTTP "run now", the scheduler, and the
    ``run_task`` convenience wrapper — is cancellable by id. The ``finally``
    releases the entry on BOTH exits, so the map holds exactly the runs this
    process can actually signal.
    """
    owner = RunOwner(
        execution=asyncio.current_task(),  # type: ignore[arg-type]
        settled=asyncio.Event(),
    )
    _run_owners[run_id] = owner
    try:
        return await _execute_run(run_id)
    except asyncio.CancelledError:
        _terminalize_cancelled_run(run_id)
        raise
    except RunNotOwnedError:
        raise
    except Exception as error:
        _terminalize_owned_run(
            run_id,
            f"run owner failed: {type(error).__name__}: {error}",
        )
        raise
    finally:
        # Pop before signalling, so a waiter that wakes on `settled` can never
        # observe a stale owner for a run that has already finished.
        if _run_owners.get(run_id) is owner:
            del _run_owners[run_id]
        owner.settled.set()
        # A finished run frees its source, destination and slot: tell the pump.
        from . import dispatcher
        dispatcher.wake()


# How long a cancellation waits for the execution to unwind. `_terminate_process_group`
# already bounds its own TERM->KILL escalation at 5s; this is the outer bound that
# covers the log write and the terminal database commit that follow it.
CANCEL_SETTLE_TIMEOUT_SECONDS = 30


async def cancel_run(run_id: int) -> CancelResult:
    """Stop the run this process owns for ``run_id``, or explain why it cannot.

    Deliberately never terminalizes a row it cannot prove it owns: the only
    thing that makes a run cancellable is an entry in ``_run_owners``, which is
    written by ``execute_run`` itself. A pending row, a row left behind by a
    previous process, and an unknown id all get an honest non-cancelled outcome
    with the row untouched.

    The completion-vs-cancel race is resolved by reading the row AFTER the
    execution has settled rather than by asserting what the request intended. A
    run that finished normally while the request was in flight reports
    ``already_finished`` with ``success`` — never ``cancelled``. A run that is
    still active after the wait reports ``still_running``: the request achieved
    nothing terminal and says so.
    """

    def _state() -> Optional[RunState]:
        with Session(engine) as session:
            run = session.get(Run, run_id)
            return None if run is None else run.state

    state = _state()
    if state is None:
        return CancelResult(outcome=CancelOutcome.not_found)
    if state not in (RunState.pending, RunState.running):
        return CancelResult(outcome=CancelOutcome.already_finished, state=state)

    owner = _run_owners.get(run_id)
    if owner is None:
        return CancelResult(outcome=CancelOutcome.not_owned, state=state)

    owner.cancel_requested = True
    owner.execution.cancel()
    try:
        await asyncio.wait_for(
            owner.settled.wait(), timeout=CANCEL_SETTLE_TIMEOUT_SECONDS
        )
    except TimeoutError:
        log.error("run %s did not settle within the cancellation timeout", run_id)

    settled_state = _state()
    if settled_state == RunState.cancelled:
        return CancelResult(outcome=CancelOutcome.cancelled, state=settled_state)
    if settled_state in (RunState.pending, RunState.running):
        # The signal was sent but the execution has not unwound, so the row is
        # still active. Reporting this as `already_finished` would produce the
        # self-contradictory "already finished (running)" and tell an operator
        # the transfer stopped while it is still copying bytes.
        return CancelResult(outcome=CancelOutcome.still_running, state=settled_state)
    return CancelResult(outcome=CancelOutcome.already_finished, state=settled_state)


def start_admitted_run(run_id: int) -> asyncio.Task[int]:
    """Start and retain application ownership of an already-admitted run."""
    execution_coro = execute_run(run_id)
    try:
        execution = asyncio.create_task(execution_coro)
    except BaseException:
        execution_coro.close()
        _terminalize_owned_run(run_id, "failed to start admitted run")
        raise
    _execution_tasks.add(execution)

    def execution_done(completed: asyncio.Task[int]) -> None:
        _execution_tasks.discard(completed)
        if completed.cancelled():
            return
        if error := completed.exception():
            log.error(
                "admitted run %s failed",
                run_id,
                exc_info=(type(error), error, error.__traceback__),
            )

    execution.add_done_callback(execution_done)
    return execution


# How long after a run's start the watchdog will consider it orphaned.
#
# The window exists because `admit_run` and `execute_run` are two steps and
# there is a real gap between them: `start_admitted_run` schedules the
# execution task, and ownership is registered when that task first gets the
# loop. A sweep landing inside that window sees an active row with no owner —
# which is also, exactly, the orphan signature. Without a grace period the
# watchdog would be racing every run the system starts.
#
# Five minutes, which is enormous compared to the microseconds that gap
# actually takes, because the cost of being wrong in the two directions is
# wildly asymmetric: too short kills healthy runs at random, too long delays
# reclaiming a wedge by a few minutes after it has already been wedged for
# however long it took to notice. The incident ran four days.
ORPHAN_GRACE_SECONDS = 300


async def sweep_orphaned_runs() -> list[int]:
    """Fail active rows this process is provably not executing. Returns their ids.

    Gap 2 from the 2026-09 incident. A row stuck non-terminal blocks admission
    for its whole source scope, so until something terminalizes it no backup
    for that source can start. `reconcile_stale_runs` does exactly this job and
    does it correctly — but only at startup, which is why clearing the incident
    required a human running RestartStack. This is the same reconciliation as a
    control loop.

    The liveness signal is `_run_owners`, and deliberately nothing else:

      * A **pid** is unsound in both directions. Pids are recycled, so "that
        pid is alive" does not mean "that run is alive", and a run has no pid
        at all until after its exec — so a pid-keyed sweep would kill every run
        in the window before it spawns.
      * **Elapsed time** cannot distinguish a wedge from a long transfer. The
        production instance has legitimate multi-hour pulls; the execution
        timeout is the setting that bounds those, with a ceiling an operator
        chooses. Duration is not evidence of death.

    An entry in `_run_owners` is written by `execute_run` itself and removed in
    its `finally`, so there is no state in which a live execution is missing
    from the map. Its absence, past the grace window, is proof.

    Rows younger than `ORPHAN_GRACE_SECONDS` are left alone regardless: see
    the constant for why.
    """
    cutoff = utcnow() - timedelta(seconds=ORPHAN_GRACE_SECONDS)
    reclaimed: list[int] = []
    with Session(engine) as session:
        active = session.exec(
            select(Run).where(Run.state.in_([RunState.pending, RunState.running]))
        ).all()
        for run in active:
            if run.id in _run_owners:
                continue
            started_at = run.started_at
            if started_at is not None:
                # SQLite hands back naive datetimes; `utcnow()` is aware.
                # Comparing the two raises rather than returning a wrong
                # answer, which would take the watchdog down on its first
                # sweep — so normalize before comparing.
                if started_at.tzinfo is None:
                    started_at = started_at.replace(tzinfo=timezone.utc)
                if started_at > cutoff:
                    continue
            run.state = RunState.failed
            run.finished_at = utcnow()
            run.exit_code = -1
            run.error_message = (
                "run reclaimed by the watchdog: no execution owns it in this "
                "process, so it cannot be running"
            )
            session.add(run)
            reclaimed.append(run.id)
        if reclaimed:
            session.commit()
    if reclaimed:
        log.error(
            "watchdog reclaimed %s orphaned run(s): %s. Admission for their "
            "sources was blocked until now.",
            len(reclaimed),
            ", ".join(str(run_id) for run_id in reclaimed),
        )
    return reclaimed


async def _watchdog_loop() -> None:
    """Sweep for orphaned runs forever, surviving a failing sweep.

    A loop that dies on its first exception would leave the system in exactly
    the state this guard exists to prevent, silently. A transient
    `database is locked` must cost one sweep, not the watchdog.
    """
    while True:
        try:
            await asyncio.sleep(settings.watchdog_interval_seconds)
            await sweep_orphaned_runs()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("watchdog sweep failed; continuing")


def start_watchdog() -> asyncio.Task[None]:
    """Start the orphaned-run watchdog, or return the one already running."""
    global _watchdog
    if _watchdog is not None and not _watchdog.done():
        return _watchdog
    _watchdog = asyncio.create_task(_watchdog_loop())
    return _watchdog


async def stop_watchdog() -> None:
    """Cancel and await the watchdog, leaving no task behind."""
    global _watchdog
    watchdog = _watchdog
    _watchdog = None
    if watchdog is None:
        return
    watchdog.cancel()
    try:
        await watchdog
    except asyncio.CancelledError:
        pass


async def shutdown_execution_tasks() -> None:
    """Cancel and await all application-owned executions during shutdown."""
    executions = tuple(_execution_tasks)
    for execution in executions:
        execution.cancel()
    if executions:
        await asyncio.gather(*executions, return_exceptions=True)


async def run_task(task_id: int) -> int:
    """Admit and execute one task run. Returns the Run id."""
    admission = await admit_run(task_id)
    if not admission.accepted:
        raise RuntimeError(f"run admission denied: {admission.reason}")
    return await execute_run(admission.accepted_run_id())
