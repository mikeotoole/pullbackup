# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Mike O'Toole
"""Pure helpers for rsync tasks that back up from a source ZFS snapshot.

A task with `source_snapshot_prefix` set does not copy the live folder. Its
`remote_path` must be a dataset root ending in "/" (for example
`/mnt/pool0/gitea/`). Each run lists `<remote_path>.zfs/snapshot/` over the
task's own SSH identity (`rsync --list-only`, the same remote rsync command as
the transfer, which is derived from `use_sudo` alone), picks the newest snapshot
named `<prefix>YYYY-MM-DD_HH-MM` (the name is read in the task's time zone) and
copies `<remote_path>.zfs/snapshot/<name>/`. The trailing slash gives the
transfer the same root as the live copy, so every other option behaves as it
does for the live source.

Everything here FAILS CLOSED: any problem raises `SnapshotError` and the runner
fails the run before the destination is opened. There is no fallback to the
live folder, no search of parent directories, and no diagnosis of a missing
path: a listing that fails for any reason fails the run.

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
    """The snapshot catalogue of the dataset root `remote_path` (ends in "/")."""
    return f"{remote_path}.zfs/snapshot/"


def snapshot_source(remote_path: str, name: str) -> str:
    """What rsync copies for the chosen snapshot: its contents, as the live root's."""
    return f"{list_path(remote_path)}{name}/"


# ---------------------------------------------------------------- options


def _is_option(token: str, full: str, minimum: int) -> bool:
    """`token` (before any `=`) names long option `full`, abbreviation allowed."""
    name = token.split("=", 1)[0]
    return name.startswith("--") and len(name) >= minimum and full.startswith(name)


def _short_cluster(token: str) -> Optional[str]:
    return token[1:] if re.fullmatch(r"-[A-Za-z0-9]+", token) else None


def relative_option(aux_args: str) -> Optional[str]:
    """The first `-R` / `--relative` in the extra options, else None."""
    for token in aux_args.split():
        if _is_option(token, "--relative", 4):
            return token
        cluster = _short_cluster(token)
        if cluster and "R" in cluster:
            return token
    return None


def rsync_path_option(aux_args: str) -> Optional[str]:
    """The first `--rsync-path` in the extra options, else None."""
    for token in aux_args.split():
        if _is_option(token, "--rsync-path", 4):
            return token
    return None


def link_following_option(aux_args: str) -> Optional[str]:
    """The first option that makes rsync FOLLOW symlinks, else None.

    A snapshot can hold an absolute symlink into the live tree; following it
    would copy live data under the snapshot's name. Refused, never rewritten.
    """
    for token in aux_args.split():
        for full in ("--copy-links", "--copy-unsafe-links", "--copy-dirlinks"):
            if _is_option(token, full, 8):
                return token
        cluster = _short_cluster(token)
        if cluster and ("L" in cluster or "k" in cluster):
            return token
    return None


# Long options after which rsync exits 0 without copying into the destination.
NO_COPY_LONG_OPTIONS = (("--dry-run", 4), ("--list-only", 4), ("--only-write-batch", 4))


def no_copy_option(aux_args: str) -> Optional[str]:
    """The first option that makes rsync exit 0 WITHOUT copying, else None.

    A run with one would look like a complete snapshot backup (exit 0) while the
    destination never changed, so the snapshot's time must not be claimed.
    """
    for token in aux_args.split():
        for full, minimum in NO_COPY_LONG_OPTIONS:
            if _is_option(token, full, minimum):
                return token
        cluster = _short_cluster(token)
        if cluster and "n" in cluster:
            return token
    return None


def config_problem(remote_path: str, aux_args: str) -> Optional[str]:
    """Why a task cannot use a source snapshot, or None. API and run share this.

    Only what the stored fields can show. Whether `remote_path` really is a
    dataset root is learned when the run lists it: a listing that fails, for
    any reason, fails the run.
    """
    if not remote_path.startswith("/"):
        return "remote_path must be absolute when a source snapshot is used"
    if not remote_path.endswith("/"):
        return "remote_path must be the dataset root and end in '/' when a source snapshot is used"
    parts = remote_path.split("/")
    if ".." in parts:
        return "remote_path must not contain '..' when a source snapshot is used"
    if "." in parts:
        return "remote_path must not contain '/./' when a source snapshot is used"
    bad = relative_option(aux_args)
    if bad:
        return f"option {bad} (-R/--relative) cannot be used with a source snapshot"
    bad = rsync_path_option(aux_args)
    if bad:
        return (
            f"option {bad} cannot be used with a source snapshot: "
            "the remote rsync command comes from the use_sudo setting"
        )
    bad = link_following_option(aux_args)
    if bad:
        return f"option {bad} follows symlinks and cannot be used with a source snapshot"
    bad = no_copy_option(aux_args)
    if bad:
        return f"option {bad} makes rsync exit without copying and cannot be used with a source snapshot"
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
    matching = [e for e in entries if e.name.startswith(prefix)]
    if not matching:
        raise SnapshotError(f"no source snapshot with prefix {prefix!r}")
    stamped = [(parse_stamp(e.name, prefix, tz), e) for e in matching]  # any bad name fails the run
    at, entry = max(stamped, key=lambda pair: pair[0])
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
