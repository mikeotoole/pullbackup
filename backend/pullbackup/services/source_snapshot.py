# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Mike O'Toole
"""Pure helpers for rsync tasks that back up from a source ZFS snapshot.

A task with `source_snapshot_prefix` set does not copy the live folder. Its
`remote_path` ends in "/" (for example `/mnt/pool0/gitea/`). Each run lists
`<remote_path>.zfs/snapshot/` over the task's own SSH identity (`rsync
--list-only`, the same remote rsync command as the transfer, which is derived
from `use_sudo` alone), picks the newest snapshot named
`<prefix>YYYY-MM-DD_HH-MM` (the name is read in the task's time zone) and
copies `<remote_path>.zfs/snapshot/<name>/`.

Everything here FAILS CLOSED: any problem raises `SnapshotError` and the runner
fails the run before the destination is opened. There is no fallback to the
live folder and no diagnosis of a wrong path: a listing that fails for any
reason fails the run.

A task may use only the structured options of the Gitea task (`archive`,
`recursive`, `times`, `delete`, `preserve_xattrs`, `use_sudo`, `bwlimit_kbps`),
no exclude patterns, and extra args that are `--info=...` tokens. That is one
ALLOWLIST (`config_problem`); there is no list of forbidden options.

This module does no I/O. The runner performs the listing and passes the text in.
"""
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo

# Largest clock skew tolerated between the source's snapshot clock and ours.
FUTURE_TOLERANCE = timedelta(minutes=5)
PREFIX_PATTERN = re.compile(r"[A-Za-z0-9_.:-]{1,64}")
DEFAULT_ZONE = "UTC"
_STAMP = re.compile(r"(\d{4})-(\d{2})-(\d{2})_(\d{2})-(\d{2})")
# One line of `rsync --list-only`: perms, size, date, time, name[ -> target].
_LIST_LINE = re.compile(r"^(\S{10})\s+\S+\s+\d{4}/\d{2}/\d{2}\s+\d{2}:\d{2}:\d{2}\s+(.+)$")

# The rsync booleans of the task model that are NOT in the allowlist; each must
# be off. (The allowed ones - archive, recursive, times, delete, preserve_xattrs,
# use_sudo - and bwlimit_kbps are free.)
MUST_BE_OFF = ("compress", "quiet", "preserve_permissions", "delay_updates")

# Snapshot-run `--info=` words: the output-detail flags only. Anything else (help,
# which exits 0 before copying; none/all/nonreg/skip, which can hide the warnings a
# success is judged by) is refused. Case-sensitive: GNU rsync reads words
# case-insensitively, so an upper-case spelling is refused rather than reasoned about.
INFO_WORD = re.compile(r"(?:stats[0-3]?|progress[0-2]?|name[0-2]?)")
MAX_AGE_HOURS = 24 * 365
# ONE allowlist for what reaches rsync as a path. rsync expands wildcards in a
# remote path, so a path is refused unless every character is in the set.
PATH_PATTERN = re.compile(r"/(?:[A-Za-z0-9_.-]+/)+")
NAME_PATTERN = re.compile(r"[A-Za-z0-9_.:-]+")


def age_in_bounds(hours) -> bool:
    """The ONE bounds check on a max age: a real int (not bool) in 1..MAX_AGE_HOURS.

    The API, the runner (through `config_problem` and `choose`) and the
    freshness projection all call this.
    """
    return isinstance(hours, int) and not isinstance(hours, bool) and 1 <= hours <= MAX_AGE_HOURS


def path_ok(path) -> bool:
    """`path` is an absolute directory path of plain names, no '.' or '..' segment."""
    return (
        isinstance(path, str)
        and PATH_PATTERN.fullmatch(path) is not None
        and not {".", ".."} & set(path.split("/"))
    )


class SnapshotError(Exception):
    """The source snapshot could not be chosen; the run must fail, untransferred."""


@dataclass(frozen=True)
class Entry:
    name: str
    kind: str  # "d" directory, "l" symlink, "-" regular file, anything else: other


def enabled(task) -> bool:
    """Opt-in per rsync task; an empty prefix (the default) is off."""
    return task.task_type != "syncoid" and bool(task.source_snapshot_prefix)


def zone(name: str) -> ZoneInfo:
    """The IANA zone `name`, or SnapshotError."""
    try:
        return ZoneInfo(name)
    except Exception:  # noqa: BLE001 - not found, malformed key, unreadable tz data
        raise SnapshotError(f"{name!r} is not an IANA time zone") from None


def list_path(remote_path: str) -> str:
    """The snapshot catalogue of `remote_path` (ends in "/")."""
    return f"{remote_path}.zfs/snapshot/"


def snapshot_source(remote_path: str, name: str) -> str:
    """What rsync copies for the chosen snapshot: its contents, as the live root's."""
    return f"{list_path(remote_path)}{name}/"


def config_problem(task) -> Optional[str]:
    """Why a task cannot use a source snapshot, or None. API and run share this.

    Static: reads only the task's own fields, never the network.
    """
    path = task.remote_path
    age = task.source_snapshot_max_age_hours
    prefix = task.source_snapshot_prefix
    if not age_in_bounds(age):
        return f"source_snapshot_max_age_hours must be 1-{MAX_AGE_HOURS} when a source snapshot is used"
    if not path_ok(path):
        return (
            "remote_path must be an absolute directory path ending in '/', of letters, digits, "
            "'_', '.' and '-' only, with no '.' or '..' segment, when a source snapshot is used"
        )
    if not isinstance(prefix, str) or not PREFIX_PATTERN.fullmatch(prefix):
        return "source_snapshot_prefix must be 1-64 of A-Z a-z 0-9 _ . : -"
    if not (task.archive or task.recursive):
        return "archive or recursive must be on when a source snapshot is used (a directory is otherwise skipped)"
    for name in MUST_BE_OFF:
        if getattr(task, name):
            return f"option {name} must be off when a source snapshot is used"
    if task.exclude_patterns not in ("", None):
        return "exclude_patterns must be empty when a source snapshot is used"
    for token in (task.aux_args or "").split():
        words = token[len("--info="):].split(",") if token.startswith("--info=") else None
        if words is None or not all(INFO_WORD.fullmatch(w) for w in words):
            return (
                f"extra argument {token!r} is not allowed with a source snapshot "
                "(only --info= with stats, progress or name words)"
            )
    return None


# ---------------------------------------------------------------- listing


def parse_listing(text: str) -> list[Entry]:
    """Entries of an `rsync --list-only` listing. An unknown line is an error."""
    entries = []
    for line in text.splitlines():
        if not line.strip():
            continue
        m = _LIST_LINE.match(line)
        if not m:
            raise SnapshotError("the snapshot listing could not be parsed")
        name = m.group(2)
        if m.group(1)[0] == "l" and " -> " in name:
            name = name.split(" -> ", 1)[0]  # GNU rsync shows the link target
        if name != ".":
            entries.append(Entry(name, m.group(1)[0]))
    return entries


def parse_stamp(name: str, prefix: str, tz: ZoneInfo) -> datetime:
    """Snapshot time (UTC) of `<prefix>YYYY-MM-DD_HH-MM` read in zone `tz`.

    A wall time that does not exist in `tz` (the skipped hour of a spring-forward
    day) is an error. A wall time that exists twice (the repeated hour of a
    fall-back day) is read as the EARLIER instant, so the data is never claimed
    to be newer than it is.
    """
    m = _STAMP.fullmatch(name[len(prefix):])
    if not name.startswith(prefix) or not m:
        raise SnapshotError(f"snapshot name {name!r} does not parse as {prefix}YYYY-MM-DD_HH-MM")
    try:
        naive = datetime(*map(int, m.groups()))
    except ValueError:
        raise SnapshotError(f"snapshot name {name!r} has an invalid date") from None
    utc = naive.replace(tzinfo=tz, fold=0).astimezone(timezone.utc)
    if utc.astimezone(tz).replace(tzinfo=None) != naive:
        raise SnapshotError(f"snapshot name {name!r} is a time that does not exist in {tz.key}")
    return utc


def choose(entries: list[Entry], prefix: str, tz: ZoneInfo, now: datetime, max_age_hours: int):
    """Newest snapshot named with `prefix`, or SnapshotError. Returns (name, at UTC)."""
    if not age_in_bounds(max_age_hours):
        raise SnapshotError(f"the maximum age must be 1-{MAX_AGE_HOURS} hours")
    matching = [e for e in entries if e.name.startswith(prefix)]
    if not matching:
        raise SnapshotError(f"no source snapshot with prefix {prefix!r}")
    stamped = [(parse_stamp(e.name, prefix, tz), e) for e in matching]  # any bad name fails the run
    at, entry = max(stamped, key=lambda pair: pair[0])
    if not NAME_PATTERN.fullmatch(entry.name):
        raise SnapshotError(f"snapshot name {entry.name!r} has characters that are not allowed")
    if entry.kind != "d":
        raise SnapshotError(f"newest snapshot {entry.name} is not a directory")
    if at > now + FUTURE_TOLERANCE:
        raise SnapshotError(f"newest snapshot {entry.name} is dated in the future")
    age = now - at
    if age > timedelta(hours=max_age_hours):
        raise SnapshotError(
            f"newest snapshot {entry.name} is {int(age.total_seconds() // 3600)}h old, "
            f"older than the {max_age_hours}h maximum"
        )
    return entry.name, at
