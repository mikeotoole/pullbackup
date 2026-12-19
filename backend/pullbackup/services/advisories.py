# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Mike O'Toole
"""Read-only lint of a task's settings: what they really do, versus what they say.

Root cause (Dec 7 recovery): `syncoid_force_full` is labelled like a one-off
"full send" but is passed to syncoid as `--force-delete`; `prune_keep_hourly`
reads like "keep N hourly snapshots" but prunes one family on the ROOT dataset
only; cadence and service time were never compared. This module says so, next
to the task, WITHOUT changing anything.

Contract (held by tests/test_task_insights.py):

* Read-only. Nothing here writes, commits, flushes or mutates a Task; every
  advisory carries `preserved=True`: the configuration is the operator's
  intent and is explained, never overridden. Warnings never touch freshness,
  the Kuma status, admission, retries or the schedule.
* Derived, not restated. Flag findings are read from the argv that
  `runner.build_syncoid_args` / `runner.build_rsync_args` would actually exec
  (so `syncoid_extra_args` / `aux_args` count), and retention findings from
  `runner.prune_scope`. If the argv cannot be built the result is the explicit
  unknown `argv_unverifiable`, never a silent pass.
* No leakage. The argv is inspected and discarded; evidence values are numbers,
  booleans or short closed tokens. Never a path, host, key, token or argument.
* Unknown history is explicit (`demand_history_unknown`), and failed or
  cancelled runs are never service history.
* Staggering is not claimed to guarantee throughput: runs on one source are
  serialized and the global limit still applies, so moving start times apart
  redistributes load without adding capacity.
"""
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional

from sqlmodel import Session, select

from ..models import Source, Task
from . import cadence, capacity, due, freshness, runner

CODES = (
    "syncoid_force_delete",
    "retention_ignored",
    "retention_descendants_not_pruned",
    "retention_other_families_not_pruned",
    "rsync_times_not_preserved",
    "rsync_links_not_copied",
    "rsync_directories_not_copied",
    "argv_unverifiable",
    "schedule_invalid",
    "schedule_dom_and_dow",
    "schedule_same_slot_same_source",
    "cadence_shorter_than_service",
    "source_demand_exceeds_cycle",
    "demand_history_unknown",
    "destination_space_low",
)
SEVERITIES = ("warning", "info")


@dataclass(frozen=True)
class Advisory:
    code: str
    severity: str
    message: str
    evidence: dict = field(default_factory=dict)
    # The setting is left exactly as configured. Constant by design.
    preserved: bool = True

    def as_dict(self) -> dict:
        return {
            "code": self.code,
            "severity": self.severity,
            "message": self.message,
            "evidence": dict(self.evidence),
            "preserved": self.preserved,
        }


class _NoFd:
    """Stands in for the pinned destination: lint never opens or creates one."""

    def fileno(self) -> int:
        return 0


def effective_argv(task: Task, source: Optional[Source]) -> Optional[list]:
    """The argv the runner would exec, or None when it cannot be built."""
    if source is None:
        return None
    try:
        if task.task_type == "syncoid":
            return list(runner.build_syncoid_args(task, source))
        return list(runner.build_rsync_args(task, source, destination=_NoFd()))
    except Exception:  # noqa: BLE001 - an unbuildable argv is the unknown, reported below
        return None


_ARCHIVE = frozenset("rlptgoD")
_LONG = {"--recursive": "r", "--times": "t", "--links": "l", "--copy-links": "L", "--dirs": "d",
         "--size-only": "size-only", "--checksum": "checksum"}
_LONG_NO = {"--no-recursive": "r", "--no-r": "r", "--no-times": "t", "--no-t": "t",
            "--no-links": "l", "--no-l": "l", "--no-dirs": "d", "--no-d": "d"}


def rsync_effective_flags(argv: list) -> set:
    """Transfer-shaping flags actually present, in order, `-a` expanded.

    The tail of the argv is `-e <ssh> <remote> <destination>`; everything
    before it is options (task flags, then `aux_args`), so a later `--no-*`
    removes an earlier `-a` exactly as rsync reads them.
    """
    flags: set = set()
    for token in argv[1:-4]:
        if token.startswith("--"):
            name = token.split("=", 1)[0]
            if name == "--archive":
                flags |= _ARCHIVE
            elif name in _LONG:
                flags.add(_LONG[name])
            elif name in _LONG_NO:
                flags.discard(_LONG_NO[name])
        elif token.startswith("-") and len(token) > 1:
            for ch in token[1:]:
                if ch == "a":
                    flags |= _ARCHIVE
                elif ch == "c":
                    flags.add("checksum")
                else:
                    flags.add(ch)
    return flags


def _settings(task: Task, source: Optional[Source]) -> list:
    out: list = []
    argv = effective_argv(task, source)
    if argv is None:
        out.append(Advisory(
            "argv_unverifiable", "info",
            "The command this task would run could not be built from its current settings, so "
            "flag-level findings (force-delete, link and time coverage) are NOT assessed. "
            "Editing the task will show the error.",
            {"task_type": "syncoid" if task.task_type == "syncoid" else "rsync"},
        ))
    elif task.task_type == "syncoid":
        if "--force-delete" in argv:
            via = [n for n, on in (("syncoid_force_full", task.syncoid_force_full),
                                   ("syncoid_extra_args", "--force-delete" in task.syncoid_extra_args.split())) if on]
            out.append(Advisory(
                "syncoid_force_delete", "warning",
                "syncoid is run with --force-delete. The option labelled \"force full\" is passed to syncoid as "
                "--force-delete: a diverged or pre-existing destination dataset can be destroyed and recreated "
                "from a full send, on every run while it stays set, not once.",
                {"via": "+".join(via) or "unknown"},
            ))
    else:
        flags = rsync_effective_flags(argv)
        if not ({"t", "size-only", "checksum"} & flags):
            out.append(Advisory(
                "rsync_times_not_preserved", "warning",
                "Modification times are not preserved (no -t / -a in the command). Without them rsync cannot "
                "tell an unchanged file from a changed one by time and size, so files can be re-copied on "
                "every run.", {}))
        if not ({"l", "L"} & flags):
            out.append(Advisory(
                "rsync_links_not_copied", "warning",
                "Symbolic links are not copied (no -l / -a in the command): they are skipped, so a restore "
                "will not contain them.", {}))
        if not ({"r", "d"} & flags):
            out.append(Advisory(
                "rsync_directories_not_copied", "warning",
                "Subdirectories are not copied (no -r / -a in the command): only the top level is "
                "transferred.", {}))

    scope = runner.prune_scope(task)
    if task.prune_keep_hourly and scope is None and not runner.snapshot_retention.retention_enabled(task):
        out.append(Advisory(
            "retention_ignored", "warning",
            "The hourly snapshot retention count has no effect on this task: snapshot pruning does not run "
            "for it (it runs only for ZFS replication tasks).", {"keep": int(task.prune_keep_hourly)}))
    elif scope is not None:
        if task.syncoid_recursive and not scope.covers_descendants:
            out.append(Advisory(
                "retention_descendants_not_pruned", "warning",
                "This task replicates child datasets, but retention prunes only the root destination "
                "dataset. Child dataset snapshots are never pruned by this setting.",
                {"keep": scope.keep}))
        out.append(Advisory(
            "retention_other_families_not_pruned", "warning",
            f"Retention prunes only snapshots named {runner.PRUNE_FAMILY_PREFIX}* (the hourly family). "
            "Every other snapshot family, including ones syncoid creates itself, is kept indefinitely.",
            {"keep": scope.keep, "creates_sync_snapshots": not task.syncoid_no_sync_snap}))
    return out


def _normal(cron: str) -> str:
    return " ".join(cron.split())


def _schedule_and_demand(session: Session, task: Task, now: Optional[datetime]) -> list:
    out: list = []
    if due._trigger(task.cron) is None:
        out.append(Advisory(
            "schedule_invalid", "warning",
            "The cron expression is not valid for the scheduler, so this task will never fire.", {}))
        return out
    fields = task.cron.split()
    if len(fields) == 5 and fields[2] not in ("*", "?") and fields[4] not in ("*", "?"):
        nxt = due.next_occurrence(task.cron, now or due._now())
        out.append(Advisory(
            "schedule_dom_and_dow", "warning",
            "Both day-of-month and day-of-week are restricted. This scheduler fires only when BOTH match "
            "(classic cron fires when EITHER does), so the task runs far less often than a cron reader "
            "expects.",
            {"next_effective_at": None if nxt is None else nxt.isoformat()}))

    peers = [
        p for p in session.exec(select(Task).where(Task.source_id == task.source_id, Task.enabled == True)).all()  # noqa: E712
        if p.id != task.id
    ]
    same = [p for p in peers if _normal(p.cron) == _normal(task.cron)]
    if same:
        out.append(Advisory(
            "schedule_same_slot_same_source", "info",
            f"{len(same)} other enabled task(s) on this source share this exact schedule. Runs on one "
            "source are serialized, so they queue behind each other. Staggering their start times does not "
            "guarantee more throughput: it only changes who waits.",
            {"peer_count": len(same)}))

    durations = freshness.success_durations(session, task.id)
    samples = [d for d in durations if d and d > 0]
    gap = cadence.cadence_seconds(task.cron)
    if not samples:
        out.append(Advisory(
            "demand_history_unknown", "info",
            "No successful run is recorded for this task, so its service time cannot be compared with its "
            "cadence. This is unknown, not a pass.", {"samples": 0}))
    elif max(samples) >= gap:
        out.append(Advisory(
            "cadence_shorter_than_service", "warning",
            "The longest of this task's recent successful runs took at least as long as its schedule "
            "interval, so runs overlap their next due time and the backlog cannot clear.",
            {"longest_success_seconds": int(max(samples)), "cadence_seconds": int(gap), "samples": len(samples)}))

    with_history, without, demand = 0, 0, 0.0
    for t in [task, *peers]:
        d = [x for x in freshness.success_durations(session, t.id) if x and x > 0]
        if d:
            with_history += 1
            demand += max(d) / cadence.cadence_seconds(t.cron)
        else:
            without += 1
    if with_history >= 2 and demand >= 1.0:
        out.append(Advisory(
            "source_demand_exceeds_cycle", "warning",
            "On this source the longest recent successful runs of its enabled tasks add up to more than one "
            "cycle of their schedules. Runs on a source are serialized, so some will queue; staggering "
            "their start times does not guarantee throughput.",
            {"demand_percent": int(demand * 100), "tasks_with_history": with_history,
             "tasks_without_history": without}))
    return out


def lint_task(session: Session, task: Task, now: Optional[datetime] = None) -> list:
    """Every advisory for `task`, in vocabulary order. Never writes."""
    source = session.get(Source, task.source_id)
    found = _settings(task, source)
    low = capacity.low_space_state(session, task)
    if low is not None:
        gib = 1 << 30
        found.append(Advisory(
            capacity.LOW_SPACE_CODE, "warning",
            f"The destination is low on space: {(low.available_bytes or 0) // gib} GiB available, below the "
            f"{low.floor_bytes // gib} GiB floor (the larger of the configured floor and twice the biggest "
            "recent transfer). Retention frees only what its rules allow.",
            {"available_bytes": low.available_bytes, "floor_bytes": low.floor_bytes}))
    if task.enabled:
        found += _schedule_and_demand(session, task, now)
    return sorted(found, key=lambda a: CODES.index(a.code))
