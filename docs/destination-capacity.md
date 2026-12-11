# Receive-capacity admission (ZFS destinations)

Admission used to check source/destination overlap and execution slots, not
whether the destination dataset could actually receive. A dataset that is full
(own quota, a parent's quota, space reserved away from it) fails every receive
while the pool still reports free space.

## Behaviour

* Before a `syncoid` receiver is admitted (scheduled dispatch **and** manual
  run), one bounded, read-only `zfs list -Hp` reads `available`, `used`,
  `referenced`, `quota`, `refquota`, `reservation`, `refreservation` for the
  destination dataset **and every ancestor**. Headroom is the smallest value
  in that chain (explicit quota/refquota can only lower it). Raw pool free is
  never used on its own.
* The receiver starts only if that headroom is at least
  `capacity_min_free_bytes` (`PULLBACKUP_CAPACITY_MIN_FREE_BYTES`, default 1 GiB).
* A probe that is missing, unknown, older than
  `capacity_probe_max_age_seconds` (default 60), unavailable, or slower than
  `capacity_probe_timeout_seconds` (default 10) blocks **that receiver only**
  (reason `probe_missing|probe_unknown|probe_stale|probe_unavailable|probe_timeout`).
  Unrelated destinations are probed and admitted independently.
* A blocked receiver is **debt, not an attempt**: its `TaskDue` row stays `due`
  (same occurrence, queue position, one coalesced follow-up) with
  `wait_reason = destination_capacity`; no run is created, so nothing can earn
  an UP or move `last_success`. It claims no source/destination scope, so it
  cannot block unrelated work.
* The block is a persisted `CapacityCircuit` row keyed by the destination
  dataset (survives restart). It records the limiting dataset (the common
  cause shared by every receiver below that limit; a tie goes to the
  shallowest dataset), available vs required bytes and `next_check_at`. While
  `now < next_check_at` no probe runs; after it, one recheck
  (`capacity_recheck_seconds`, default 300). Only a fresh probe that proves
  capacity deletes the circuit and lets the receiver start.
* API: `capacity` on each task, `freshness.reason = destination_capacity`,
  `freshness.cause = <limiting dataset>`. Freshness still ages normally, so an
  overdue blocked backup becomes `stale` and Kuma gets `down` with the cause
  in the message. Disabled tasks are never probed and show no block.
* Nothing deletes snapshots, frees space, forces a receive or changes
  schedules/settings.

Tests: `tests/test_capacity_circuit.py` (backend) and
`frontend/src/__tests__/capacityBlock.test.js`. The suite-wide probe is mocked
in `tests/conftest.py`; no test touches real storage.
