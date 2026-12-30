# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Mike O'Toole
"""Name-agnostic, creation-time snapshot retention for syncoid destinations.

Pullbackup owns retention on the DESTINATION. It never mirrors the source:
a snapshot deleted on the source is not deleted here, and nothing in this
module (or in `runner.build_syncoid_args`) uses syncoid's
`--delete-target-snapshots`.

Selection, per destination dataset (the root and, for a recursive task, each
child separately), over ALL snapshots whatever their name, by the `creation`
property: keep the newest snapshot in each of the last `keep_daily` calendar
days, `keep_weekly` ISO weeks and `keep_monthly` calendar months THAT CONTAIN A
SNAPSHOT (a day with no snapshot does not consume a slot), in the server's
configured time zone (`TZ`, `settings.tzinfo`); the union of the three is kept.
Everything else is a candidate. Always protected, whatever the counts:

* `newest`      - the newest snapshot of the dataset (the incremental base);
* `common-base` - the newest snapshot that also exists on the source by GUID,
                  when the source listing is available. Other source-shared
                  snapshots are NOT protected;
* `hold`        - userrefs > 0;
* `clone`       - has clones;
* a dataset with `receive_resume_token` set is skipped entirely.

If the source listing fails, or the source has no snapshots, only the rules
and the newest-destination protection apply: a source deletion never causes a
destination deletion. Destroys use literal names, `zfs destroy <ds>@a,b,c`, one
dataset per call, at most `MAX_NAMES_PER_DESTROY` names, no `%`, no -r/-R/-f/-d,
planned from a fresh listing by the caller that holds the destination lock.

Held by tests/test_snapshot_retention.py.
"""
import asyncio
import logging
import re
import shlex
from dataclasses import dataclass, field
from datetime import datetime, tzinfo
from pathlib import Path
from typing import Awaitable, Callable, Optional

from ..config import settings

log = logging.getLogger(__name__)

MAX_NAMES_PER_DESTROY = 50
SOURCE_LISTING_TIMEOUT = 120.0
# One snapshot short name (the part after `@`). Anything else - a comma, a `%`,
# a space - can never be put into a literal destroy list, so it is kept.
_SAFE_SNAP = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]*")

REASONS = ("day", "week", "month", "newest", "common-base", "hold", "clone", "unsafe-name")


@dataclass(frozen=True)
class Snap:
    name: str  # short name, after `@`
    creation: int
    guid: str
    userrefs: int
    clones: bool
    order: int  # position in the creation-sorted listing: the tie-break


@dataclass
class DatasetPlan:
    dataset: str
    kept: list = field(default_factory=list)        # [(name, [reasons])], oldest first
    candidates: list = field(default_factory=list)  # names, oldest first
    skipped: Optional[str] = None                   # why the dataset was not evaluated

    def as_dict(self) -> dict:
        return {
            "dataset": self.dataset,
            "skipped": self.skipped,
            "kept": [{"name": n, "reasons": list(r)} for n, r in self.kept],
            "candidates": list(self.candidates),
        }


def retention_enabled(task) -> bool:
    return task.task_type == "syncoid" and any(
        v is not None for v in (task.keep_daily, task.keep_weekly, task.keep_monthly)
    )


def _newest_per_bucket(snaps: list, n: Optional[int], key: Callable) -> set:
    if not n or n < 0:
        return set()
    newest: dict = {}
    for s in snaps:  # ascending: a later snapshot replaces an earlier one in its bucket
        newest[key(s)] = s.name
    return {newest[k] for k in sorted(newest)[-n:]}


def select(
    snaps: list,
    *,
    daily: Optional[int],
    weekly: Optional[int],
    monthly: Optional[int],
    tz: tzinfo,
    source_guids: Optional[set] = None,
) -> tuple[list, list]:
    """Pure selection. Returns (kept [(name, reasons)], candidates [name]), oldest first."""
    ordered = sorted(snaps, key=lambda s: (s.creation, s.order))
    if not ordered:
        return [], []

    def local(s: Snap) -> datetime:
        return datetime.fromtimestamp(s.creation, tz)

    reasons: dict = {s.name: [] for s in ordered}
    for label, names in (
        ("day", _newest_per_bucket(ordered, daily, lambda s: local(s).date())),
        ("week", _newest_per_bucket(ordered, weekly, lambda s: tuple(local(s).isocalendar())[:2])),
        ("month", _newest_per_bucket(ordered, monthly, lambda s: (local(s).year, local(s).month))),
    ):
        for name in names:
            reasons[name].append(label)
    reasons[ordered[-1].name].append("newest")
    if source_guids:
        for s in reversed(ordered):
            if s.guid in source_guids:
                reasons[s.name].append("common-base")
                break
    for s in ordered:
        if s.userrefs > 0:
            reasons[s.name].append("hold")
        if s.clones:
            reasons[s.name].append("clone")
        if not _SAFE_SNAP.fullmatch(s.name) and not reasons[s.name]:
            reasons[s.name].append("unsafe-name")
    kept = [(s.name, reasons[s.name]) for s in ordered if reasons[s.name]]
    candidates = [s.name for s in ordered if not reasons[s.name]]
    return kept, candidates


# ---------------------------------------------------------------------------
# Command layer. ONE seam (`run_command`) carries every subprocess, so a test
# replaces it with a fake zfs/ssh and sees every argv.
# ---------------------------------------------------------------------------

CommandFn = Callable[[list, Optional[float]], Awaitable[tuple]]


async def run_command(argv: list, deadline: Optional[float]) -> tuple:
    """Run `argv` under the run's deadline. Returns (returncode, output)."""
    from . import runner

    proc = await asyncio.create_subprocess_exec(
        *argv,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        start_new_session=True,
    )
    try:
        out, _ = await runner._communicate_bounded(proc, deadline)
    except asyncio.CancelledError:
        await runner._shield_process_cleanup(proc)
        raise
    return proc.returncode, out.decode(errors="replace")


def _rows(out: str, columns: int) -> list:
    rows = []
    for line in out.splitlines():
        if not line.strip():
            continue
        cols = line.split("\t")
        if len(cols) != columns:
            raise ValueError("unparseable zfs output")
        rows.append(cols)
    return rows


async def list_destination(root: str, recursive: bool, deadline) -> dict:
    """{dataset: [Snap]} for the root (and its children when recursive), plus tokens."""
    from . import runner

    depth = ["-r"] if recursive else ["-d", "1"]
    rc, out = await run_command(
        ["zfs", "list", "-H", "-p", "-t", "snapshot", "-o", "name,creation,guid,userrefs,clones",
         "-s", "creation", *depth, root], deadline)
    if rc != 0:
        raise RuntimeError("destination snapshot listing failed")
    grouped: dict = {}
    for i, (name, creation, guid, userrefs, clones) in enumerate(_rows(out, 5)):
        dataset, _, short = name.partition("@")
        runner.validate_zfs_destination(dataset)
        if not short:
            raise ValueError("unparseable zfs output")
        grouped.setdefault(dataset, []).append(
            Snap(short, int(creation), guid, int(userrefs), clones.strip() not in ("-", ""), i))
    return grouped


async def resume_tokens(root: str, recursive: bool, deadline) -> dict:
    depth = ["-r"] if recursive else []
    rc, out = await run_command(
        ["zfs", "get", "-H", "-p", "-t", "filesystem,volume", "-o", "name,value",
         *depth, "receive_resume_token", root], deadline)
    if rc != 0:
        raise RuntimeError("resume token listing failed")
    return {name: value.strip() for name, value in _rows(out, 2)}


REASON_TAIL = 500


def _bounded_reason(text) -> str:
    """The last REASON_TAIL characters of `text`, stripped."""
    return str(text).strip()[-REASON_TAIL:]


def _unavailable(task, what: str, reason: str, rc=None):
    # Never empty: what failed, the exit code if any, then the tail of the
    # output, the whole capped at REASON_TAIL characters.
    head = what if rc is None else f"{what} (exit {rc})"
    tail = str(reason).strip()
    if tail:
        head += ": "
        tail = tail[-max(REASON_TAIL - len(head), 0):]
    reason = (head + tail)[-REASON_TAIL:]
    log.warning("source snapshot listing unavailable for task %s: %s", getattr(task, "id", None), reason)
    return None, reason


# Where zfs lives on a source host; appended to the remote PATH (not replaced).
REMOTE_SBIN_DIRS = "/usr/local/sbin:/usr/sbin:/sbin"


async def list_source_guids(task, source, deadline) -> tuple:
    """(guids, error): guids is {source dataset: {guid}} read-only over ssh, or
    None when unavailable, in which case `error` is a bounded reason (last
    REASON_TAIL characters) and a warning was logged. `error` is None when the
    listing is available.

    None (any failure) means "no source protection", never "delete".
    """
    from . import runner

    try:
        remote = runner.validate_zfs_source(task.remote_path)
        user = runner.validate_ssh_user(source.user)
        host = runner.validate_ssh_host(source.host)
        depth = ["-r"] if task.syncoid_recursive else ["-d", "1"]
        # ssh runs ONE string through the source account's shell, whose
        # non-interactive PATH can omit the sbin dirs where zfs lives. Every
        # piece is validated above or a literal; the dataset is shell-quoted.
        remote_cmd = (
            f'PATH="$PATH:{REMOTE_SBIN_DIRS}"; export PATH; '
            f"exec zfs list -H -p -t snapshot -o name,guid {' '.join(depth)} {shlex.quote(remote)}"
        )
        argv = ["ssh", "-i", source.ssh_key_path]
        if source.port and source.port != 22:
            argv += ["-p", str(source.port)]
        argv += [
            "-o", "StrictHostKeyChecking=accept-new",
            "-o", f"UserKnownHostsFile={settings.data_dir / 'known_hosts'}",
            "-o", "BatchMode=yes", "-o", "ConnectTimeout=15",
            "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=2",
            f"{user}@{host}", remote_cmd,
        ]
        loop = asyncio.get_running_loop()
        bound = loop.time() + SOURCE_LISTING_TIMEOUT
        listing_deadline = bound if deadline is None else min(deadline, bound)
        rc, out = await run_command(argv, listing_deadline)
        if rc != 0:
            return _unavailable(task, "ssh zfs list failed", out, rc)
        guids: dict = {}
        try:
            rows = _rows(out, 2)
        except ValueError as e:
            return _unavailable(task, "unparseable output", f"{e}: {_bounded_reason(out)}")
        for name, guid in rows:
            dataset, _, _ = name.partition("@")
            guids.setdefault(dataset, set()).add(guid)
        return guids, None
    except runner.RunTimeout as e:
        # Only the listing's own bound is "unavailable"; the run's deadline
        # expiring is still the run's timeout.
        if deadline is not None and asyncio.get_running_loop().time() >= deadline:
            raise
        return _unavailable(task, "listing timed out", f"{type(e).__name__}: {e}")
    except asyncio.CancelledError:
        raise
    except Exception as e:  # noqa: BLE001 - every failure is "unavailable"
        return _unavailable(task, "listing error", f"{type(e).__name__}: {e}")


async def plan_task(task, source, deadline: Optional[float] = None) -> dict:
    """Fresh listing -> {"datasets": [DatasetPlan], "source_listing": bool,
    "source_listing_error": bounded reason or None}. Destroys nothing."""
    from . import runner

    root = runner.validate_zfs_destination(task.local_path)
    remote_root = runner.validate_zfs_source(task.remote_path)
    recursive = bool(task.syncoid_recursive)
    snaps = await list_destination(root, recursive, deadline)
    tokens = await resume_tokens(root, recursive, deadline)
    source_guids, source_listing_error = await list_source_guids(task, source, deadline)
    tz = settings.tzinfo
    plans = []
    for dataset in sorted(snaps):
        plan = DatasetPlan(dataset)
        plans.append(plan)
        if tokens.get(dataset, "?") != "-":
            plan.skipped = "resume-token-set" if dataset in tokens else "resume-token-unknown"
            continue
        guids = None
        if source_guids is not None:
            guids = source_guids.get(remote_root + dataset[len(root):], set())
        plan.kept, plan.candidates = select(
            snaps[dataset], daily=task.keep_daily, weekly=task.keep_weekly,
            monthly=task.keep_monthly, tz=tz, source_guids=guids)
    return {"datasets": plans, "source_listing": source_guids is not None,
            "source_listing_error": source_listing_error}


def destroy_argvs(dataset: str, names: list) -> list:
    """The literal destroy argvs for `names` on `dataset`: no flags, no `%`."""
    out = []
    for i in range(0, len(names), MAX_NAMES_PER_DESTROY):
        chunk = names[i:i + MAX_NAMES_PER_DESTROY]
        if any(not _SAFE_SNAP.fullmatch(n) for n in chunk):
            raise ValueError("unsafe snapshot name in destroy list")
        out.append(["zfs", "destroy", f"{dataset}@{','.join(chunk)}"])
    return out


async def apply_task(task, source, emit: Callable[[str], None], deadline: Optional[float], trigger: str) -> dict:
    """Plan from a fresh listing and destroy the candidates. The caller holds the
    task's destination lock. Every destroyed name goes through `emit` (the run log)."""
    result = await plan_task(task, source, deadline)
    why = f": {result['source_listing_error']}" if result["source_listing_error"] else ""
    emit(f"\n# retention ({trigger}): source listing "
         f"{'available' if result['source_listing'] else 'unavailable (source never causes deletion)'}{why}\n")
    for plan in result["datasets"]:
        if plan.skipped:
            emit(f"# retention: {plan.dataset} skipped: {plan.skipped}\n")
            continue
        emit(f"# retention: {plan.dataset}: keep {len(plan.kept)}, destroy {len(plan.candidates)}\n")
        for argv in destroy_argvs(plan.dataset, plan.candidates):
            rc, out = await run_command(argv, deadline)
            names = argv[2].partition("@")[2].split(",")
            emit(f"destroy {argv[2]}: rc={rc} {out.strip()}\n")
            if rc == 0:
                for n in names:
                    emit(f"destroyed {plan.dataset}@{n}\n")
    return result


def file_emitter(path: Path) -> Callable[[str], None]:
    def emit(text: str) -> None:
        with open(path, "ab") as logf:
            logf.write(text.encode())
    return emit
