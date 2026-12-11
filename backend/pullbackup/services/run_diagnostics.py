# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Mike O'Toole
"""Tool-correct, closed-vocabulary failure cause for a finished run, from its log.

The log is read in fixed chunks; only a ``OVERLAP``-byte tail of an unfinished
line is carried between chunks, so memory does not depend on log size. The
result never copies log text: paths, hosts, users and secrets in the log cannot
reach ``message`` or ``as_json`` because only a fixed phrase per cause is used.

Causes, strongest first (a log that proves several reports the first):

* ``enospc``     - a write failed for lack of space;
* ``transport``  - ssh / network / connection loss, authentication or host key;
* ``lineage``    - syncoid/ZFS snapshot lineage mismatch (``syncoid`` only);
* ``incomplete`` - rsync skipped or could not transfer entries (``rsync`` only);
* ``unknown``    - nonzero exit with no recognised cause. Unknown stays unknown.

``incomplete_vanished`` coverage is NOT decided here: ``rsync_coverage`` keeps
its exact all-lines-accounted-for proof and this module only forwards its claim.
"""
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from . import rsync_coverage

CAUSES = ("enospc", "transport", "lineage", "incomplete", "unknown")

CHUNK = 65536
OVERLAP = 1024

_I = re.IGNORECASE
_PATTERNS: dict[str, tuple[Optional[str], re.Pattern]] = {
    "enospc": (None, re.compile(rb"No space left on device|out of space|\bENOSPC\b", _I)),
    "transport": (
        None,
        re.compile(
            rb"Connection (?:refused|reset|timed out|closed)|Broken pipe|"
            rb"Host key verification failed|Permission denied \(publickey|"
            rb"Could not resolve hostname|No route to host|Network is unreachable|"
            rb"connection unexpectedly closed|ssh: connect to host|"
            rb"error in rsync protocol data stream|Operation timed out",
            _I,
        ),
    ),
    "lineage": (
        "syncoid",
        re.compile(
            rb"has been modified\b|most recent snapshot of \S+ does not|"
            rb"no snapshots matching|no matching snapshots?|does not match incremental source",
            _I,
        ),
    ),
    "incomplete": (
        "rsync",
        re.compile(
            rb"skipping non-regular file|some files/attrs were not transferred|"
            rb"some files vanished before|file has vanished:",
            _I,
        ),
    ),
}

_PHRASE = {
    "enospc": "no space left on device",
    "transport": "transport or connection failure",
    "lineage": "replication snapshot lineage mismatch",
    "incomplete": "coverage incomplete; entries were skipped or not transferred",
    "unknown": "",
}

_SPLIT = re.compile(rb"[\r\n]")

# A frame that PROVES the destination can no longer be written, in the exact
# shape of the run's own tool. Deliberately far narrower than the ``enospc``
# cause above: that one explains a failure after the fact from anywhere in the
# log, this one is allowed to END a still-running transfer, so it is anchored at
# the start of the line and at its end. Applied to the child's STDERR frames only
# (log_capture), because stdout carries file names a user controls.
FATAL_RECEIVE: dict[str, re.Pattern] = {
    "rsync": re.compile(
        rb"^rsync: (?:\[receiver\] )?write failed on [^\r\n]+: "
        rb"No space left on device \(28\)[ \t]*[\r\n]*$"
    ),
    "syncoid": re.compile(
        rb"^(?:CRITICAL ERROR: )?cannot receive [^:\r\n]+: out of space[ \t]*[\r\n]*$"
    ),
}


def fatal_receive_pattern(tool: str) -> Optional[re.Pattern]:
    """The proven-fatal-receive pattern for `tool`; None = nothing can prove it."""
    return FATAL_RECEIVE.get(tool)


def fatal_receive(tool: str, cleanup_proven: bool) -> "Diagnostic":
    """The diagnosis of a run the runner ended on a proven fatal receive error."""
    tail = (
        "process group terminated"
        if cleanup_proven
        else "process group termination NOT proven"
    )
    return Diagnostic(
        tool=tool,
        cause="enospc",
        message=f"{tool} fatal receive error: {_PHRASE['enospc']}; {tail}",
        exit_code=-1,
    )


@dataclass(frozen=True)
class Diagnostic:
    tool: str = ""
    cause: str = ""  # "" = nothing failed; otherwise one of CAUSES
    message: str = ""
    coverage: rsync_coverage.Coverage = field(default_factory=lambda: rsync_coverage.NO_CLAIM)
    exit_code: Optional[int] = None

    def as_json(self) -> str:
        if not self.cause:
            return ""
        return json.dumps({"tool": self.tool, "cause": self.cause, "exit_code": self.exit_code})


def _scan(tool: str, path: Path) -> set[str]:
    wanted = {c: p for c, (only, p) in _PATTERNS.items() if only in (None, tool)}
    found: set[str] = set()
    carry = b""
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(CHUNK)
            if not chunk:
                break
            parts = _SPLIT.split(carry + chunk)
            carry = parts.pop()
            for line in parts:
                for cause, pat in wanted.items():
                    if cause not in found and pat.search(line):
                        found.add(cause)
            for cause, pat in wanted.items():
                if cause not in found and pat.search(carry):
                    found.add(cause)
            carry = carry[-OVERLAP:]
    return found


_NONREGULAR = re.compile(rb"skipping non-regular file", _I)


def _skipped_nonregular(path: Path) -> bool:
    """True when the log shows a skipped nonregular entry; raises OSError when
    the log cannot be read, so the caller fails closed instead of certifying."""
    return "incomplete" in _scan_only(path, _NONREGULAR)


def unverifiable(tool: str, exit_code: Optional[int], why: str) -> Diagnostic:
    """Exit 0 whose completeness cannot be proven: a cause, never a success."""
    tool = tool or "unknown"
    return Diagnostic(
        tool=tool,
        cause="unknown",
        message=f"{tool} exited {exit_code}: {why}; completeness cannot be proven",
        exit_code=exit_code,
    )


def _scan_only(path: Path, pat: re.Pattern) -> set[str]:
    carry = b""
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(CHUNK)
            if not chunk:
                return set()
            parts = _SPLIT.split(carry + chunk)
            carry = parts.pop()
            if any(pat.search(line) for line in parts) or pat.search(carry):
                return {"incomplete"}
            carry = carry[-OVERLAP:]


def classify(task_type: str, exit_code: Optional[int], log_path: Path) -> Diagnostic:
    tool = task_type or "unknown"
    if exit_code == 0:
        # rsync logs a skipped symlink/device at info level and still exits 0.
        # That is not a complete backup: report it as incomplete.
        try:
            skipped = tool == "rsync" and _skipped_nonregular(Path(log_path))
        except OSError:
            return unverifiable(tool, exit_code, "the run log could not be read")
        if skipped:
            return Diagnostic(
                tool=tool,
                cause="incomplete",
                message=f"{tool} exited 0: {_PHRASE['incomplete']}",
                exit_code=exit_code,
            )
        return Diagnostic(tool=tool, exit_code=exit_code)
    try:
        found = _scan(tool, Path(log_path))
    except OSError:
        found = set()
    cause = next((c for c in CAUSES[:-1] if c in found), "unknown")
    claim = rsync_coverage.NO_CLAIM
    if tool == "rsync":
        claim = rsync_coverage.classify_rsync(exit_code, Path(log_path))
    message = f"{tool} exited {exit_code}"
    if claim.coverage:
        cause, message = "incomplete", claim.message
    elif _PHRASE[cause]:
        message = f"{message}: {_PHRASE[cause]}"
    return Diagnostic(tool=tool, cause=cause, message=message, coverage=claim, exit_code=exit_code)
