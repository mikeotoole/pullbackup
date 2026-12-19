# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Mike O'Toole
"""Receive-capacity admission circuit for ZFS (syncoid) destinations.

Admission already answered "does this overlap a running destination?" and "is
there an execution slot?". It did not answer "can the destination actually
RECEIVE?". A dataset that is full (its own quota, a parent's quota, or free
space reserved away from it) fails every receive while the pool still reports
free space, so raw pool free is the wrong number. ZFS's per-dataset
`available` already folds quota, refquota, reservations and pool free into
one value; this module reads that value for the destination AND every
ancestor (the "parent limits"), recomputes the headroom from the explicit
quota/refquota where they are reported, and takes the smallest.

Contract (every line is held by tests/test_capacity_circuit.py):

* The circuit is keyed by the destination dataset the receiver writes, never
  globally. Its cause (`limiting_dataset`) names the dataset whose limit
  binds, so receivers sharing a full parent share one visible cause while a
  receiver under an unrelated limit is unaffected.
* Fail closed: a probe that is missing, unknown, stale, unavailable or timed
  out blocks THAT receiver. Capacity is "proven" only by a fresh probe whose
  smallest headroom is at least `capacity_min_free_bytes`.
* Blocked work is DEBT, not an attempt: the `TaskDue` row stays `due` with
  `wait_reason="destination_capacity"`, no `Run` is created, the occurrence
  identity and queue position are untouched, and nothing here can renew a
  success. The circuit row is persisted, so a restart keeps it.
* Rechecks are bounded: while the circuit is open and `next_check_at` has not
  passed, no probe runs. Recovery deletes the circuit only on a proven probe.
* Nothing here deletes, frees, forces or reconfigures anything. The only
  external action is one read-only `zfs list`.
"""
import asyncio
import logging
import os
import re
import signal
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Awaitable, Callable, Mapping, Optional

from sqlmodel import Session

from ..config import settings
from ..models import CapacityCircuit, Task
from . import due

log = logging.getLogger(__name__)

WAIT_REASON = "destination_capacity"

# Closed vocabulary of why a receiver is blocked.
INSUFFICIENT = "insufficient_capacity"
PROBE_MISSING = "probe_missing"
PROBE_UNKNOWN = "probe_unknown"
PROBE_STALE = "probe_stale"
PROBE_TIMEOUT = "probe_timeout"
PROBE_UNAVAILABLE = "probe_unavailable"
REASONS = (INSUFFICIENT, PROBE_MISSING, PROBE_UNKNOWN, PROBE_STALE, PROBE_TIMEOUT, PROBE_UNAVAILABLE)

# A probe stamped further in the future than this is not trusted (clock skew).
FUTURE_SKEW = timedelta(seconds=5)


@dataclass(frozen=True)
class DatasetStat:
    """One dataset as `zfs list -Hp` reports it. None = unset / not reported."""

    available: Optional[int]
    used: Optional[int] = None
    referenced: Optional[int] = None
    quota: Optional[int] = None
    refquota: Optional[int] = None
    reservation: Optional[int] = None
    refreservation: Optional[int] = None


@dataclass(frozen=True)
class ProbeResult:
    stats: Mapping[str, DatasetStat]
    probed_at: datetime
    # Chain names absent from the answer WITHOUT proof that they do not exist yet.
    unproven: frozenset = frozenset()

class ProbeError(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class Verdict:
    ok: bool
    reason: Optional[str] = None
    limiting_dataset: Optional[str] = None
    available_bytes: Optional[int] = None
    required_bytes: int = 0


@dataclass
class Decision:
    ok: bool
    verdict: Verdict
    probed: bool = False
    circuit: Optional[CapacityCircuit] = field(default=None, repr=False)


ProbeFn = Callable[[tuple, float], Awaitable[ProbeResult]]


def required_bytes() -> int:
    return max(1, int(settings.capacity_min_free_bytes))


def chain_for(dataset: str) -> tuple:
    """The destination and every ancestor, root first: `a/b/c` -> a, a/b, a/b/c."""
    parts = dataset.split("/")
    return tuple("/".join(parts[: i + 1]) for i in range(len(parts)))


def headroom(stat: DatasetStat) -> Optional[int]:
    """Bytes this dataset can still take, or None when it cannot be known.

    `available` is authoritative (it already includes reservations and pool
    free); explicit quota/refquota headroom can only lower it further.
    """
    if stat.available is None or stat.available < 0:
        return None
    value = stat.available
    if stat.quota is not None and stat.quota > 0 and stat.used is not None:
        value = min(value, stat.quota - stat.used)
    if stat.refquota is not None and stat.refquota > 0 and stat.referenced is not None:
        value = min(value, stat.refquota - stat.referenced)
    return max(0, value)


def evaluate(dataset: str, result: Optional[ProbeResult], now: datetime) -> Verdict:
    """Pure verdict from one probe result. Anything unproven is a block."""
    need = required_bytes()

    def blocked(reason, limiting=None, available=None) -> Verdict:
        return Verdict(False, reason, limiting or dataset, available, need)

    if result is None or not result.stats:
        return blocked(PROBE_MISSING)
    age = due.aware(now) - due.aware(result.probed_at)
    if age > timedelta(seconds=max(1, int(settings.capacity_probe_max_age_seconds))) or age < -FUTURE_SKEW:
        return blocked(PROBE_STALE)
    if result.unproven & set(chain_for(dataset)):
        return blocked(PROBE_MISSING)
    present = [name for name in chain_for(dataset) if name in result.stats]
    if not present:
        return blocked(PROBE_MISSING)
    best: Optional[tuple] = None
    for name in present:  # root first: a tie is owned by the shallowest dataset
        room = headroom(result.stats[name])
        if room is None:
            return blocked(PROBE_UNKNOWN, name)
        if best is None or room < best[0]:
            best = (room, name)
    room, name = best
    if room < need:
        return blocked(INSUFFICIENT, name, room)
    return Verdict(True, None, name, room, need)


def _int(value: str) -> Optional[int]:
    value = value.strip()
    if value in ("-", "none", ""):
        return None
    return int(value)


_GONE_LINE = re.compile(r"cannot open '([^']+)': dataset does not exist")


async def zfs_probe(chain: tuple, timeout: float) -> ProbeResult:
    """One bounded read-only `zfs list` for the chain. Never mutates anything."""
    proc = await asyncio.create_subprocess_exec(
        "zfs", "list", "-Hp", "-o",
        "name,available,used,referenced,quota,refquota,reservation,refreservation",
        *chain,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except BaseException:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        try:
            await asyncio.wait_for(proc.wait(), 2)
        except Exception:  # noqa: BLE001
            pass
        raise
    stats: dict[str, DatasetStat] = {}
    for line in out.decode(errors="replace").splitlines():
        cols = line.split("\t")
        if len(cols) != 8:
            raise ProbeError(PROBE_UNKNOWN)
        try:
            stats[cols[0]] = DatasetStat(*(_int(c) for c in cols[1:]))
        except ValueError:
            raise ProbeError(PROBE_UNKNOWN) from None
    if not stats:
        raise ProbeError(PROBE_UNAVAILABLE if proc.returncode else PROBE_MISSING)
    missing = [name for name in chain if name not in stats]
    if not missing:
        if proc.returncode:  # every name listed yet zfs reports an error: unreadable
            raise ProbeError(PROBE_UNAVAILABLE)
        return ProbeResult(stats, due._now())
    # A missing name is a not-yet-created receive target only when the missing
    # names are the TAIL of the chain and zfs said "does not exist" for each.
    tail = tuple(chain[len(chain) - len(missing):])
    gone: set[str] = set()
    clean = True
    for line in err.decode(errors="replace").splitlines():
        if not line.strip():
            continue
        match = _GONE_LINE.fullmatch(line)
        if match is None or match.group(1) not in tail:
            clean = False  # any other diagnostic vetoes the whole answer
            break
        gone.add(match.group(1))
    contiguous = tuple(missing) == tail
    unproven = frozenset(
        name for name in missing
        if not (clean and contiguous and proc.returncode and name in gone)
    )
    return ProbeResult(stats, due._now(), unproven)


# Tests replace this name; production uses the read-only probe above.
probe_datasets: ProbeFn = zfs_probe


def _classify(error: BaseException) -> str:
    if isinstance(error, ProbeError):
        return error.reason if error.reason in REASONS else PROBE_UNKNOWN
    if isinstance(error, asyncio.TimeoutError):
        return PROBE_TIMEOUT
    return PROBE_UNAVAILABLE


async def _probe(dataset: str, now: datetime) -> Verdict:
    timeout = max(1, int(settings.capacity_probe_timeout_seconds))
    try:
        # The outer wait_for bounds a probe function that ignores `timeout`.
        result = await asyncio.wait_for(probe_datasets(chain_for(dataset), float(timeout)), timeout + 1)
    except asyncio.CancelledError:
        raise
    except BaseException as e:  # noqa: BLE001 - every failure is a classified block
        log.warning("capacity probe for %s failed: %s", dataset, type(e).__name__)
        return Verdict(False, _classify(e), dataset, None, required_bytes())
    return evaluate(dataset, result, now)


def destination_dataset(task: Task) -> Optional[str]:
    """The ZFS dataset a syncoid task receives into, or None (not a receiver)."""
    if task.task_type != "syncoid":
        return None
    from . import runner

    return runner.validate_zfs_destination(task.local_path)


def _open_circuit(session: Session, dataset: str, verdict: Verdict, now: datetime,
                  existing: Optional[CapacityCircuit]) -> CapacityCircuit:
    row = existing or CapacityCircuit(dataset=dataset, opened_at=now)
    row.reason = verdict.reason or PROBE_UNKNOWN
    row.limiting_dataset = verdict.limiting_dataset or dataset
    row.available_bytes = verdict.available_bytes
    row.required_bytes = verdict.required_bytes
    row.checked_at = now
    row.next_check_at = now + timedelta(seconds=max(1, int(settings.capacity_recheck_seconds)))
    row.failures = (existing.failures if existing else 0) + 1
    session.add(row)
    return row


async def admit(session: Session, task: Task, now: datetime) -> Decision:
    """May this receiver start? Caller holds the admission lock.

    Non-receivers and invalid destinations are not this module's concern and
    pass through (an invalid destination fails visibly in the run, as before).
    """
    try:
        dataset = destination_dataset(task)
    except Exception:  # noqa: BLE001 - validation failure is reported by the run
        dataset = None
    if dataset is None:
        return Decision(True, Verdict(True))
    now = due.aware(now)
    circuit = session.get(CapacityCircuit, dataset)
    recheck = timedelta(seconds=max(1, int(settings.capacity_recheck_seconds)))
    if circuit is not None:
        next_check = due.aware(circuit.next_check_at)
        # Open and not yet due for a recheck: blocked, no probe. A next_check
        # beyond one recheck interval (clock moved, row edited) is not trusted.
        if next_check is not None and now < next_check <= now + recheck:
            verdict = Verdict(False, circuit.reason, circuit.limiting_dataset,
                              circuit.available_bytes, circuit.required_bytes)
            return Decision(False, verdict, False, circuit)
    verdict = await _probe(dataset, now)
    if verdict.ok:
        if circuit is not None:
            session.delete(circuit)  # recovery: only a proven probe closes it
            circuit = None
        decision = Decision(True, verdict, True, None)
    else:
        circuit = _open_circuit(session, dataset, verdict, now, circuit)
        decision = Decision(False, verdict, True, circuit)
        if verdict.reason == INSUFFICIENT:
            # A full replica must be able to recover by itself: this freshly
            # probed block is bounded by `capacity_recheck_seconds`, so the
            # retention-only pass it schedules is too.
            from . import runner

            runner.schedule_retention_recovery(task.id)
    session.commit()
    return decision


def circuit_for(session: Session, task: Task) -> Optional[CapacityCircuit]:
    """The open circuit that blocks this task, for display. Enabled tasks only."""
    if not task.enabled:
        return None
    try:
        dataset = destination_dataset(task)
    except Exception:  # noqa: BLE001
        return None
    return None if dataset is None else session.get(CapacityCircuit, dataset)


# ---------------------------------------------------------------------------
# Low-space alert. Read-only: one `zfs list` per syncoid destination, never a
# destroy. Distinct from the admission circuit above: the circuit blocks a
# receiver that cannot receive AT ALL (`capacity_min_free_bytes`); this warns,
# per task, while there is still room to act (`low_space_floor`).
# ---------------------------------------------------------------------------

LOW_SPACE_CODE = "destination_space_low"


def low_space_floor(session: Session, task: Task) -> int:
    """max(configured floor, 2x the largest transfer of the last 10 successes)."""
    from sqlmodel import select

    from ..models import Run, RunState

    sizes = session.exec(
        select(Run.bytes_transferred)
        .where(Run.task_id == task.id, Run.state == RunState.success)
        .order_by(Run.finished_at.desc())
        .limit(10)
    ).all()
    largest = max((s for s in sizes if s), default=0)
    return max(int(settings.low_space_floor_bytes), 2 * largest)


async def low_space_sweep(*, probe: Optional[ProbeFn] = None, now: Optional[datetime] = None,
                          send: Optional[Callable[[str], Awaitable[None]]] = None) -> list:
    """Probe each enabled syncoid destination; notify ONCE on entering low and
    ONCE on recovery. Returns the transitions as (task_id, "low" | "recovered").
    A probe that fails or reports no `available` changes nothing (unknown is not
    a transition)."""
    from sqlmodel import select

    from .. import db
    from ..models import LowSpaceState
    from . import notify

    probe = probe or probe_datasets
    send = send or notify._matrix_send
    moment = due.aware(now or due._now())
    timeout = max(1, int(settings.capacity_probe_timeout_seconds))
    transitions: list = []
    with Session(db.engine) as session:
        for task in session.exec(select(Task).where(Task.enabled == True)).all():  # noqa: E712
            try:
                dataset = destination_dataset(task)
                if dataset is None:
                    continue
                result = await asyncio.wait_for(probe((dataset,), float(timeout)), timeout + 1)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - unknown, not a transition
                continue
            stat = result.stats.get(dataset) if result is not None else None
            if stat is None or stat.available is None:
                continue
            floor = low_space_floor(session, task)
            low = stat.available < floor
            row = session.get(LowSpaceState, task.id)
            if row is None:
                row = LowSpaceState(task_id=task.id, low=False, since=moment, checked_at=moment)
            changed = row.low != low
            if changed:
                row.since = moment
            row.low, row.available_bytes, row.floor_bytes, row.checked_at = low, stat.available, floor, moment
            session.add(row)
            session.commit()
            if changed:
                transitions.append((task.id, "low" if low else "recovered"))
                if task.notify_matrix:
                    gib = 1 << 30
                    if low:
                        body = (f"pullback: destination for task '{task.name}' is LOW on space: "
                                f"{stat.available / gib:.0f} GiB available on {dataset}, floor {floor / gib:.0f} GiB")
                    else:
                        body = (f"pullback: destination for task '{task.name}' recovered: "
                                f"{stat.available / gib:.0f} GiB available on {dataset}, floor {floor / gib:.0f} GiB")
                    await send(body)
    return transitions


async def low_space_sweep_job() -> None:
    try:
        await low_space_sweep()
    except Exception:  # noqa: BLE001 - a sweep failure must never reach the scheduler
        log.exception("low-space sweep failed")


def low_space_state(session: Session, task: Task):
    """The stored LowSpaceState when this task's destination is currently low, else None.

    Only enabled tasks are swept, so a disabled task's stored state is stale and not shown.
    """
    from ..models import LowSpaceState

    if not task.enabled:
        return None
    row = session.get(LowSpaceState, task.id)
    return row if row is not None and row.low else None
