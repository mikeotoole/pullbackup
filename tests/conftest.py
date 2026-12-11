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


@pytest.fixture(autouse=True)
def _capacity_probe_is_mocked(monkeypatch):
    from pullbackup.services import capacity, due

    async def ample(chain, timeout):
        return capacity.ProbeResult(
            {name: capacity.DatasetStat(available=1 << 50) for name in chain}, due._now()
        )

    monkeypatch.setattr(capacity, "probe_datasets", ample)
