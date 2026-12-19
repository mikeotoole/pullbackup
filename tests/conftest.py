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
    monkeypatch.setitem(_settings.__dict__, "data_dir", data_dir)
    monkeypatch.setitem(_settings.__dict__, "http_basic_username", CI_USERNAME)
    monkeypatch.setitem(_settings.__dict__, "http_basic_password", CI_PASSWORD)
    yield data_dir


@pytest.fixture(autouse=True)
def _capacity_probe_is_mocked(monkeypatch):
    from pullbackup.services import capacity, due

    async def ample(chain, timeout):
        return capacity.ProbeResult(
            {name: capacity.DatasetStat(available=1 << 50) for name in chain}, due._now()
        )

    monkeypatch.setattr(capacity, "probe_datasets", ample)
