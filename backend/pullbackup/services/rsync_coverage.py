# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Mike O'Toole
"""Classify an rsync run that exited 24 from its log, conservatively.

rsync exit 24 means "some source files vanished before they could be
transferred". It is NOT success: those files were not copied this run. It is
also not necessarily a fatal transfer error. This module decides, from the
run's own log, whether the ONLY thing wrong was vanished files, so the run can
be recorded as an honest *incomplete* outcome instead of an opaque failure.

The rule is deliberately a proof, not a heuristic. A run is
``incomplete_vanished`` only when ALL of these hold:

* the exit code is exactly 24;
* the log has at least one exact ``file has vanished: "<path>"`` line;
* the log has the rsync code-24 summary warning (so a truncated log is not
  accepted);
* EVERY line is one of: a vanished line, that warning, a blank line, a runner
  header line, or a known rsync progress/statistics line.

Any other line (a permission, I/O, disk, transport or protocol diagnostic, an
unknown or malformed line, an over-long line, undecodable noise that is not
inside a vanished path) means the run stays an ordinary failure. Unknowns fail;
they are never filtered out.

The scan streams the file in fixed chunks and keeps at most ``MAX_LINE`` bytes
of an in-progress line, so memory is independent of log size. Paths are never
copied into the result: only the count is.
"""
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

INCOMPLETE_VANISHED = "incomplete_vanished"
COVERAGE_VALUES = ("", INCOMPLETE_VANISHED)

MAX_LINE = 16384
CHUNK = 65536

_VANISHED_PREFIX = b'file has vanished: "'
_WARNING = re.compile(
    rb"rsync warning: some files vanished before they could be transferred "
    rb"\(code 24\) at \S+ \[(?:generator|sender|receiver)=[0-9A-Za-z.\-]*\]"
)
_HEADER = re.compile(rb"# pullbackup run \d+ \([a-z]+\)|# args: [^\n]*")
_NUM = rb"[\d,.]+[KMGT]?"
_COUNT = rb"[\d,]+"
_PAREN = rb"(?: \([a-z]+: [\d,]+(?:, [a-z]+: [\d,]+)*\))?"
_PROGRESS = re.compile(
    rb"\s*" + _NUM + rb"\s+\d+%\s+\S+/s\s+\d+:\d\d:\d\d"
    rb"(?:\s+\(xfr#\d+, (?:to|ir)-chk=\d+/\d+\))?\s*"
)
# Every accepted statistics line is matched in FULL (anchored grammar), never by
# prefix, so a diagnostic appended to or glued after a benign line is rejected.
_STATS = tuple(
    re.compile(x)
    for x in (
        rb"Number of files: " + _COUNT + _PAREN,
        rb"Number of created files: " + _COUNT + _PAREN,
        rb"Number of deleted files: " + _COUNT + _PAREN,
        rb"Number of regular files transferred: " + _COUNT,
        rb"Total file size: " + _NUM + rb" bytes",
        rb"Total transferred file size: " + _NUM + rb" bytes",
        rb"Literal data: " + _NUM + rb" bytes",
        rb"Matched data: " + _NUM + rb" bytes",
        rb"File list size: " + _COUNT,
        rb"File list generation time: [\d.,]+ seconds?",
        rb"File list transfer time: [\d.,]+ seconds?",
        rb"Total bytes sent: " + _NUM,
        rb"Total bytes received: " + _NUM,
        rb"sent " + _NUM + rb" bytes\s+received " + _NUM + rb" bytes\s+" + _NUM + rb" bytes/sec",
        rb"total size is " + _NUM + rb"\s+speedup is [\d.,]+(?: \(DRY RUN\))?",
        rb"sending incremental file list",
        rb"receiving incremental file list",
    )
)


@dataclass(frozen=True)
class Coverage:
    coverage: str = ""  # "" = no claim; an ordinary failure/success
    omitted: Optional[int] = None  # vanished-entry count, only with a coverage claim
    message: str = ""


NO_CLAIM = Coverage()


def _vanished_line(line: bytes) -> bool:
    return line.startswith(_VANISHED_PREFIX) and line.endswith(b'"') and len(line) > len(_VANISHED_PREFIX) + 1


def _benign(line: bytes) -> bool:
    if not line.strip():
        return True
    if _WARNING.fullmatch(line):
        return True
    if _HEADER.fullmatch(line):
        return True
    if _PROGRESS.fullmatch(line):
        return True
    return any(g.fullmatch(line) for g in _STATS)


def _scan(path: Path) -> Optional[tuple[int, int]]:
    """(vanished lines, summary warnings) when every line is accounted for, else None."""
    vanished = warnings = 0
    pending = b""

    def take(line: bytes) -> bool:
        nonlocal vanished, warnings
        if _vanished_line(line):
            vanished += 1
        elif _WARNING.fullmatch(line):
            warnings += 1
        elif not _benign(line):
            return False
        return True

    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(CHUNK)
            if not chunk:
                break
            parts = re.split(rb"[\r\n]", pending + chunk)
            pending = parts.pop()
            for line in parts:
                if len(line) > MAX_LINE or not take(line):
                    return None
            if len(pending) > MAX_LINE:
                return None
    if pending and (len(pending) > MAX_LINE or not take(pending)):
        return None
    return vanished, warnings


def classify_rsync(exit_code: Optional[int], log_path: Path) -> Coverage:
    """Return the coverage claim the log proves for this exit code (usually none)."""
    if exit_code != 24:
        return NO_CLAIM
    try:
        scanned = _scan(Path(log_path))
    except OSError:
        return NO_CLAIM
    if scanned is None:
        return NO_CLAIM
    vanished, warnings = scanned
    if vanished < 1 or warnings < 1:
        return NO_CLAIM
    return Coverage(
        INCOMPLETE_VANISHED,
        vanished,
        f"rsync exited 24: {vanished} source entr{'y' if vanished == 1 else 'ies'} "
        "vanished during the transfer; coverage incomplete",
    )
