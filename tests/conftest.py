# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Mike O'Toole
"""Suite-wide isolation: the receive-capacity probe never reaches real storage.

Workers must not run `zfs`. Every test starts with a probe that reports ample
space for every dataset it is asked about, so tests of unrelated behaviour
(fairness, timeouts, cancellation) keep exercising syncoid tasks exactly as
before. tests/test_capacity_circuit.py replaces the probe per test to prove
the blocking behaviour.
"""
import pytest

# The module-level SQLite engine in pullbackup.db is built at import time from
# settings.db_path, which defaults to /data/pullback.db. Point it at a private
# directory BEFORE any test module imports pullbackup.db, so a plain developer
# shell (no PULLBACKUP_DATA_DIR, no /data) never reaches the real path.
import tempfile
from pathlib import Path

from pullbackup.config import settings as _settings

_SESSION_DATA_DIR = Path(tempfile.mkdtemp(prefix="pullbackup-test-session-"))
_settings.__dict__["data_dir"] = _SESSION_DATA_DIR

# Import db NOW, while data_dir is the (existing) session directory, so the
# engine binds there whatever order test modules import it in. Without this
# the engine binds to whichever per-test path is current at first import.
from pullbackup import db as _db  # noqa: E402,F401

# Record any attempt to open or create anything under /data. Audit hooks cannot
# be removed; the per-test fixture below fails the test that made the attempt.
import os  # noqa: E402
import sys  # noqa: E402

_DATA_ROOT = "/data"
DATA_ACCESS_ATTEMPTS: list = []


def _normalise(text, event):
    if event == "sqlite3.connect" and text.startswith("file:"):
        text = text[len("file:"):].split("?", 1)[0]
    text = os.path.abspath(text)
    while text.startswith("//"):
        text = text[1:]
    return text


def _audit(event, args):
    # sqlite3.connect is audited separately: SQLite opens its file in C, which
    # raises no 'open' event.
    if event in ("open", "os.mkdir", "os.rename", "os.listdir", "os.scandir", "sqlite3.connect") and args:
        target = args[0]
        if isinstance(target, (str, bytes, Path)):
            text = target.decode(errors="replace") if isinstance(target, bytes) else str(target)
            text = _normalise(text, event)
            if text == _DATA_ROOT or text.startswith(_DATA_ROOT + "/"):
                DATA_ACCESS_ATTEMPTS.append((event, text))


sys.addaudithook(_audit)

# The credential the CI workflow (.gitea/workflows/tests.yml) configures. Tests
# that exercise the authenticated surface assume it; a developer shell has no
# ambient env, so the suite supplies it itself. Tests that need another state
# (unconfigured, other values) set their own with monkeypatch, which wins.
CI_USERNAME = "ci"
CI_PASSWORD = "0123456789abcdef0123456789abcdef"


@pytest.fixture(autouse=True)
def _isolated_settings(monkeypatch, tmp_path):
    """Every test gets a private data_dir and the CI credential."""
    data_dir = tmp_path / "pullbackup-data"
    data_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setitem(_settings.__dict__, "data_dir", data_dir)
    monkeypatch.setitem(_settings.__dict__, "http_basic_username", CI_USERNAME)
    monkeypatch.setitem(_settings.__dict__, "http_basic_password", CI_PASSWORD)
    del DATA_ACCESS_ATTEMPTS[:]
    yield data_dir
    attempts = list(DATA_ACCESS_ATTEMPTS)
    del DATA_ACCESS_ATTEMPTS[:]
    assert not attempts, f"test touched /data: {attempts}"


@pytest.fixture(autouse=True)
def _capacity_probe_is_mocked(monkeypatch):
    from pullbackup.services import capacity, due

    async def ample(chain, timeout):
        return capacity.ProbeResult(
            {name: capacity.DatasetStat(available=1 << 50) for name in chain}, due._now()
        )

    monkeypatch.setattr(capacity, "probe_datasets", ample)
