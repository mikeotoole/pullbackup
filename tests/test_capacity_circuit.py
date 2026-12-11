# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Mike O'Toole
"""Receivers are blocked on insufficient destination capacity, debt intact.

Written RED first. Incident class (Dec 7): admission handled source and
destination overlap and execution slots but not whether the destination
dataset could RECEIVE. A full or quota-limited dataset fails every receive
while the pool shows free space; raw pool free is the wrong number.

Nothing here touches real storage: the probe is replaced (tests/conftest.py
mocks it suite-wide) by `FakeZfs`, and the one test of the real probe puts a
fake `zfs` binary on PATH. Time comes from the injected clock.
"""
import asyncio
import json
from datetime import timedelta

import pytest
from fastapi import BackgroundTasks, HTTPException
from pullbackup.api import tasks as tasks_api
from pullbackup.models import CapacityCircuit, Run, Task, TaskDue
from pullbackup.services import capacity, dispatcher, due, freshness, kuma_sync, runner, scheduler
from pullbackup.services.capacity import DatasetStat as S
from sqlmodel import Session, select

from test_due_work import (  # noqa: F401  (fixtures + helpers)
    clock, debt, make_source, make_task, runs_for, set_state, sqlite_engine,
)

GB = 1 << 30
TB = 1 << 40
ROOT = "cache/docker_remote"


def put(engine, task_id, **kw):
    set_state(engine, task_id, **kw)


class FakeZfs:
    """Stands in for `zfs list`: per-dataset stats, errors and call log."""

    def __init__(self, clock):
        self.clock = clock
        self.stats: dict[str, S] = {}
        self.errors: dict[str, BaseException] = {}  # keyed by the receiver (chain[-1])
        self.hang: set[str] = set()
        self.age = 0
        self.calls: list[tuple] = []

    async def __call__(self, chain, timeout):
        self.calls.append(tuple(chain))
        target = chain[-1]
        if target in self.hang:
            await asyncio.sleep(3600)
        if target in self.errors:
            raise self.errors[target]
        present = {n: s for n, s in self.stats.items() if n in chain}
        return capacity.ProbeResult(present, self.clock.now - timedelta(seconds=self.age))

    def calls_for(self, dataset):
        return [c for c in self.calls if c[-1] == dataset]


@pytest.fixture
def zfs(clock, monkeypatch):
    fake = FakeZfs(clock)
    fake.stats = {"cache": S(10 * TB), ROOT: S(10 * TB)}
    monkeypatch.setattr(capacity, "probe_datasets", fake)
    monkeypatch.setattr(capacity.settings, "capacity_min_free_bytes", 10 * GB)
    monkeypatch.setattr(capacity.settings, "capacity_probe_timeout_seconds", 1)
    monkeypatch.setattr(capacity.settings, "capacity_probe_max_age_seconds", 60)
    monkeypatch.setattr(capacity.settings, "capacity_recheck_seconds", 300)
    monkeypatch.setattr(runner.settings, "zfs_dest_roots", f"{ROOT},tank/backup")
    return fake


@pytest.fixture
def no_start(monkeypatch):
    monkeypatch.setattr(runner, "start_admitted_run", lambda run_id: None)


def receiver(engine, tmp_path, source_id, index, leaf, clock, root=ROOT, **kw):
    tid = make_task(engine, tmp_path, source_id, index, clock.now, task_type="syncoid", **kw)
    put(engine, tid, remote_path=f"pool/{leaf}", local_path=f"{root}/{leaf}")
    return tid


def full(zfs, leaf, root=ROOT):
    zfs.stats[f"{root}/{leaf}"] = S(available=0)


def healthy(zfs, leaf, root=ROOT, available=5 * TB):
    zfs.stats[f"{root}/{leaf}"] = S(available=available)


def circuit(engine, dataset):
    with Session(engine) as s:
        return s.get(CapacityCircuit, dataset)


def wait_reason(engine, tid):
    return debt(engine, tid).wait_reason


async def dispatch():
    return await dispatcher.dispatch_due()


# ===================================================================== pure verdict


def verdict(dataset, stats, clock, age=0, need=10 * GB, monkeypatch=None):
    result = capacity.ProbeResult(stats, clock.now - timedelta(seconds=age))
    return capacity.evaluate(dataset, result, clock.now)


@pytest.mark.parametrize(
    "name, stats, blocked, limiting",
    [
        # A full dataset despite a nearly empty pool (the incident).
        ("full dataset, free pool", {"cache": S(10 * TB), ROOT: S(10 * TB), f"{ROOT}/a": S(0)}, True, f"{ROOT}/a"),
        # quota exhausted although `available` was not yet lowered (stale view).
        ("own quota exhausted", {"cache": S(10 * TB), f"{ROOT}/a": S(5 * TB, used=100 * GB, quota=100 * GB)}, True, f"{ROOT}/a"),
        ("own quota with room", {"cache": S(10 * TB), f"{ROOT}/a": S(5 * TB, used=50 * GB, quota=100 * GB)}, False, None),
        ("refquota exhausted", {"cache": S(10 * TB), f"{ROOT}/a": S(5 * TB, referenced=40 * GB, refquota=40 * GB)}, True, f"{ROOT}/a"),
        ("refquota 5 GB left < need", {"cache": S(10 * TB), f"{ROOT}/a": S(5 * TB, referenced=35 * GB, refquota=40 * GB)}, True, f"{ROOT}/a"),
        # A PARENT quota is the limit: the child reports plenty, the parent none.
        ("parent quota", {"cache": S(10 * TB), ROOT: S(1 * GB), f"{ROOT}/a": S(5 * TB)}, True, ROOT),
        ("parent explicit quota", {"cache": S(10 * TB), ROOT: S(5 * TB, used=1 * TB, quota=1 * TB), f"{ROOT}/a": S(5 * TB)}, True, ROOT),
        # Space reserved away from this dataset by siblings: `available` is what counts.
        ("reserved away by siblings", {"cache": S(10 * TB), ROOT: S(2 * GB, reservation=8 * TB), f"{ROOT}/a": S(2 * GB)}, True, ROOT),
        # Pool root itself is exhausted.
        ("pool exhausted", {"cache": S(0), ROOT: S(10 * TB), f"{ROOT}/a": S(10 * TB)}, True, "cache"),
        ("everything roomy", {"cache": S(10 * TB), ROOT: S(10 * TB), f"{ROOT}/a": S(10 * TB, reservation=1 * TB)}, False, None),
        # Boundary: exactly the requirement passes, one byte under does not.
        ("exactly required", {"cache": S(10 * GB), f"{ROOT}/a": S(10 * GB)}, False, None),
        ("one byte short", {"cache": S(10 * GB), f"{ROOT}/a": S(10 * GB - 1)}, True, f"{ROOT}/a"),
        # First receive: the target does not exist yet, its ancestors decide.
        ("target absent, parents roomy", {"cache": S(10 * TB), ROOT: S(10 * TB)}, False, None),
        ("target absent, parent full", {"cache": S(10 * TB), ROOT: S(0)}, True, ROOT),
        # A tie is owned by the SHALLOWEST dataset (the common cause).
        ("tie goes to the ancestor", {"cache": S(1 * GB), ROOT: S(1 * GB), f"{ROOT}/a": S(1 * GB)}, True, "cache"),
    ],
)
def test_verdict_uses_dataset_available_and_parent_limits_not_pool_free(
    name, stats, blocked, limiting, clock, zfs
):
    v = verdict(f"{ROOT}/a", stats, clock)
    assert v.ok is (not blocked), name
    if blocked:
        assert v.reason == capacity.INSUFFICIENT and v.limiting_dataset == limiting, name
        assert v.required_bytes == 10 * GB


@pytest.mark.parametrize(
    "result_kind, reason",
    [
        ("none", capacity.PROBE_MISSING),
        ("empty", capacity.PROBE_MISSING),
        ("unrelated", capacity.PROBE_MISSING),  # only datasets outside the chain came back
        ("unknown_target", capacity.PROBE_UNKNOWN),
        ("unknown_parent", capacity.PROBE_UNKNOWN),
        ("negative", capacity.PROBE_UNKNOWN),
        ("stale", capacity.PROBE_STALE),
        ("future", capacity.PROBE_STALE),
    ],
)
def test_unproven_probe_results_fail_closed(result_kind, reason, clock, zfs):
    good = {"cache": S(10 * TB), ROOT: S(10 * TB), f"{ROOT}/a": S(10 * TB)}
    age = 0
    if result_kind == "none":
        result = None
    elif result_kind == "empty":
        result = capacity.ProbeResult({}, clock.now)
    elif result_kind == "unrelated":
        result = capacity.ProbeResult({"tank": S(10 * TB)}, clock.now)
    else:
        stats = dict(good)
        if result_kind == "unknown_target":
            stats[f"{ROOT}/a"] = S(None)
        elif result_kind == "unknown_parent":
            stats[ROOT] = S(None)
        elif result_kind == "negative":
            stats[ROOT] = S(-1)
        else:
            age = 61 if result_kind == "stale" else -60
        result = capacity.ProbeResult(stats, clock.now - timedelta(seconds=age))
    v = capacity.evaluate(f"{ROOT}/a", result, clock.now)
    assert v.ok is False and v.reason == reason


def test_probe_age_boundary_exactly_max_age_is_still_fresh(clock, zfs):
    stats = {f"{ROOT}/a": S(10 * TB)}
    at_limit = capacity.ProbeResult(stats, clock.now - timedelta(seconds=60))
    over = capacity.ProbeResult(stats, clock.now - timedelta(seconds=60, microseconds=1))
    assert capacity.evaluate(f"{ROOT}/a", at_limit, clock.now).ok is True
    assert capacity.evaluate(f"{ROOT}/a", over, clock.now).reason == capacity.PROBE_STALE


# ============================================================ dispatcher: block + debt


@pytest.mark.asyncio
async def test_full_dataset_blocks_the_receiver_and_keeps_the_debt_untouched(
    sqlite_engine, tmp_path, clock, zfs, no_start
):
    src = make_source(sqlite_engine)
    a = receiver(sqlite_engine, tmp_path, src, 0, "a", clock)
    full(zfs, "a")
    due.reconcile_all()
    before = debt(sqlite_engine, a)
    ident = (before.due_at, before.queue_seq, before.attempts, before.status)

    assert await dispatch() == []

    row = debt(sqlite_engine, a)
    assert (row.due_at, row.queue_seq, row.attempts, row.status) == ident
    assert row.wait_reason == capacity.WAIT_REASON == "destination_capacity"
    assert runs_for(sqlite_engine, a) == []  # no attempt, so nothing to retry or to count
    c = circuit(sqlite_engine, f"{ROOT}/a")
    assert (c.reason, c.limiting_dataset, c.available_bytes, c.required_bytes) == (
        capacity.INSUFFICIENT, f"{ROOT}/a", 0, 10 * GB,
    )


@pytest.mark.asyncio
async def test_a_blocked_receiver_does_not_block_unrelated_destinations_or_its_source_peers(
    sqlite_engine, tmp_path, clock, zfs, no_start
):
    src = make_source(sqlite_engine)
    other = make_source(sqlite_engine, "other")
    a = receiver(sqlite_engine, tmp_path, src, 0, "a", clock)  # full
    b = receiver(sqlite_engine, tmp_path, src, 1, "b", clock)  # same source, roomy dataset
    c = receiver(sqlite_engine, tmp_path, other, 2, "c", clock, root="tank/backup")  # other pool
    r = make_task(sqlite_engine, tmp_path, src, 3, clock.now)  # rsync, not a receiver
    full(zfs, "a")
    healthy(zfs, "b")
    zfs.stats["tank"] = S(5 * TB)
    zfs.stats["tank/backup"] = S(5 * TB)
    due.reconcile_all()

    await dispatch()

    assert wait_reason(sqlite_engine, a) == "destination_capacity"
    # The blocked row does not hold its source, so a same-source peer starts
    # (the global limit of 2 then holds the rest).
    started = {t for t in (b, c, r) if debt(sqlite_engine, t).status == due.DISPATCHED}
    assert len(started) == 2 and a not in started
    assert zfs.calls_for(f"{ROOT}/a") and not any(call[-1] == "pool" for call in zfs.calls)


@pytest.mark.asyncio
async def test_an_rsync_task_is_never_probed_even_with_a_dataset_shaped_path(
    sqlite_engine, tmp_path, clock, zfs, no_start
):
    src = make_source(sqlite_engine)
    r = make_task(sqlite_engine, tmp_path, src, 0, clock.now)  # task_type rsync
    put(sqlite_engine, r, local_path=f"{ROOT}/r")
    full(zfs, "r")
    due.reconcile_all()
    assert len(await dispatch()) == 1  # not blocked by a "full" dataset it never writes
    assert zfs.calls == []


@pytest.mark.asyncio
async def test_shared_parent_limit_blocks_every_receiver_below_it_with_one_cause(
    sqlite_engine, tmp_path, clock, zfs, no_start
):
    src = make_source(sqlite_engine)
    other = make_source(sqlite_engine, "other")
    a = receiver(sqlite_engine, tmp_path, src, 0, "a", clock)
    b = receiver(sqlite_engine, tmp_path, other, 1, "b", clock)
    u = receiver(sqlite_engine, tmp_path, make_source(sqlite_engine, "third"), 2, "u", clock, root="tank/backup")
    zfs.stats[ROOT] = S(1 * GB)  # the shared parent is the constraint
    healthy(zfs, "a"); healthy(zfs, "b")
    zfs.stats["tank"] = S(5 * TB); zfs.stats["tank/backup"] = S(5 * TB)
    due.reconcile_all()

    await dispatch()

    assert wait_reason(sqlite_engine, a) == wait_reason(sqlite_engine, b) == "destination_capacity"
    assert circuit(sqlite_engine, f"{ROOT}/a").limiting_dataset == ROOT
    assert circuit(sqlite_engine, f"{ROOT}/b").limiting_dataset == ROOT
    assert debt(sqlite_engine, u).status == due.DISPATCHED  # unrelated pool proceeds
    assert circuit(sqlite_engine, "tank/backup/u") is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure, reason",
    [
        ("timeout", capacity.PROBE_TIMEOUT),
        ("hang", capacity.PROBE_TIMEOUT),
        ("unavailable", capacity.PROBE_UNAVAILABLE),
        ("unknown", capacity.PROBE_UNKNOWN),
        ("missing", capacity.PROBE_MISSING),
        ("stale", capacity.PROBE_STALE),
        ("no_stats", capacity.PROBE_MISSING),
    ],
)
async def test_a_failed_probe_blocks_only_its_own_receiver(
    failure, reason, sqlite_engine, tmp_path, clock, zfs, no_start
):
    src = make_source(sqlite_engine)
    other = make_source(sqlite_engine, "other")
    a = receiver(sqlite_engine, tmp_path, src, 0, "a", clock)
    b = receiver(sqlite_engine, tmp_path, other, 1, "b", clock)
    healthy(zfs, "a"); healthy(zfs, "b")
    ds = f"{ROOT}/a"
    if failure == "timeout":
        zfs.errors[ds] = asyncio.TimeoutError()
    elif failure == "hang":
        zfs.hang.add(ds)
    elif failure == "unavailable":
        zfs.errors[ds] = FileNotFoundError("zfs")
    elif failure == "unknown":
        zfs.errors[ds] = capacity.ProbeError(capacity.PROBE_UNKNOWN)
    elif failure == "missing":
        zfs.errors[ds] = capacity.ProbeError(capacity.PROBE_MISSING)
    elif failure == "stale":
        zfs.age = 3600
    elif failure == "no_stats":
        del zfs.stats[ds]
        zfs.stats.pop("cache"); zfs.stats.pop(ROOT)
    due.reconcile_all()

    await dispatch()

    if failure == "stale":  # age is global in the fake: both are stale, both blocked
        assert wait_reason(sqlite_engine, b) == "destination_capacity"
    else:
        assert debt(sqlite_engine, b).status == due.DISPATCHED
    assert wait_reason(sqlite_engine, a) == "destination_capacity"
    assert circuit(sqlite_engine, ds).reason == reason
    assert runs_for(sqlite_engine, a) == []
    assert debt(sqlite_engine, a).attempts == 0


@pytest.mark.asyncio
async def test_rechecks_are_bounded_and_recovery_needs_a_fresh_proven_probe(
    sqlite_engine, tmp_path, clock, zfs, no_start
):
    src = make_source(sqlite_engine)
    a = receiver(sqlite_engine, tmp_path, src, 0, "a", clock)
    full(zfs, "a")
    due.reconcile_all()
    await dispatch()
    assert len(zfs.calls_for(f"{ROOT}/a")) == 1
    first = circuit(sqlite_engine, f"{ROOT}/a")

    # Space returns, but the circuit is not rechecked before its window ends.
    healthy(zfs, "a")
    clock.advance(seconds=299)
    for _ in range(3):
        await dispatch()
    assert len(zfs.calls_for(f"{ROOT}/a")) == 1
    assert wait_reason(sqlite_engine, a) == "destination_capacity"

    # Window over, but the probe is STALE: still blocked, window re-armed.
    clock.advance(seconds=2)
    zfs.age = 3600
    await dispatch()
    assert len(zfs.calls_for(f"{ROOT}/a")) == 2
    c = circuit(sqlite_engine, f"{ROOT}/a")
    assert c.reason == capacity.PROBE_STALE and c.failures == 2
    assert c.opened_at == first.opened_at and due.aware(c.next_check_at) > clock.now

    # Fresh, proven capacity after the next window: the receiver starts once.
    zfs.age = 0
    clock.advance(seconds=301)
    started = await dispatch()
    assert len(started) == 1 and circuit(sqlite_engine, f"{ROOT}/a") is None
    assert debt(sqlite_engine, a).status == due.DISPATCHED and debt(sqlite_engine, a).wait_reason is None
    assert len(runs_for(sqlite_engine, a)) == 1


@pytest.mark.asyncio
async def test_one_occurrence_one_run_ticks_during_the_block_do_not_duplicate_or_lose_it(
    sqlite_engine, tmp_path, clock, zfs, no_start
):
    src = make_source(sqlite_engine)
    a = receiver(sqlite_engine, tmp_path, src, 0, "a", clock)
    full(zfs, "a")
    due.reconcile_all()
    await dispatch()
    row = debt(sqlite_engine, a)
    ident = (row.due_at, row.queue_seq)
    for _ in range(3):
        clock.advance(seconds=60)
        await scheduler._execute(a)
        await dispatch()
    row = debt(sqlite_engine, a)
    assert (row.due_at, row.queue_seq) == ident and row.attempts == 0
    assert runs_for(sqlite_engine, a) == []
    with Session(sqlite_engine) as s:
        assert len(s.exec(select(TaskDue)).all()) == 1

    healthy(zfs, "a")
    clock.advance(seconds=301)
    await asyncio.gather(dispatch(), dispatch(), dispatch())
    assert len(runs_for(sqlite_engine, a)) == 1  # racing dispatchers start it once


@pytest.mark.asyncio
async def test_concurrent_dispatch_while_blocked_probes_once_and_starts_nothing(
    sqlite_engine, tmp_path, clock, zfs, no_start
):
    src = make_source(sqlite_engine)
    a = receiver(sqlite_engine, tmp_path, src, 0, "a", clock)
    full(zfs, "a")
    due.reconcile_all()
    results = await asyncio.gather(*(dispatch() for _ in range(5)))
    assert results == [[]] * 5
    assert len(zfs.calls_for(f"{ROOT}/a")) == 1
    assert runs_for(sqlite_engine, a) == []


@pytest.mark.asyncio
async def test_the_circuit_survives_a_restart_and_gates_without_probing(
    sqlite_engine, tmp_path, clock, zfs, no_start
):
    src = make_source(sqlite_engine)
    a = receiver(sqlite_engine, tmp_path, src, 0, "a", clock)
    full(zfs, "a")
    due.reconcile_all()
    await dispatch()
    # "Restart": nothing in memory is carried over; only the database remains.
    zfs.calls.clear()
    healthy(zfs, "a")
    dispatcher._wake = dispatcher._wake_loop = None
    assert await dispatch() == []
    assert zfs.calls == []  # the persisted next_check_at decided, not process memory
    assert wait_reason(sqlite_engine, a) == "destination_capacity"
    clock.advance(seconds=301)
    assert len(await dispatch()) == 1  # recovery after restart


@pytest.mark.asyncio
async def test_a_corrupt_far_future_recheck_time_is_not_trusted(
    sqlite_engine, tmp_path, clock, zfs, no_start
):
    src = make_source(sqlite_engine)
    a = receiver(sqlite_engine, tmp_path, src, 0, "a", clock)
    full(zfs, "a")
    due.reconcile_all()
    await dispatch()
    with Session(sqlite_engine) as s:
        c = s.get(CapacityCircuit, f"{ROOT}/a")
        c.next_check_at = clock.now + timedelta(days=3650)
        s.add(c); s.commit()
    healthy(zfs, "a")
    assert len(await dispatch()) == 1  # re-probed, proven, started


@pytest.mark.asyncio
async def test_disabled_tasks_are_never_probed_and_never_show_a_block(
    sqlite_engine, tmp_path, clock, zfs, no_start
):
    src = make_source(sqlite_engine)
    a = receiver(sqlite_engine, tmp_path, src, 0, "a", clock)
    full(zfs, "a")
    due.reconcile_all()
    await dispatch()
    assert circuit(sqlite_engine, f"{ROOT}/a") is not None
    zfs.calls.clear()
    put(sqlite_engine, a, enabled=False)
    await dispatch()
    assert zfs.calls == [] and debt(sqlite_engine, a) is None  # stale debt dropped
    with Session(sqlite_engine) as s:
        task = s.get(Task, a)
        out = tasks_api._due_fields(s, task)
        assert out["freshness"].state == freshness.DISABLED
        assert capacity.circuit_for(s, task) is None
        assert out.get("capacity") is None


# ===================================================== truth: freshness / API / Kuma


def _prior_success(engine, task_id, started):
    from pullbackup.models import RunState
    with Session(engine) as s:
        s.add(Run(task_id=task_id, state=RunState.success, started_at=started,
                  finished_at=started + timedelta(seconds=60)))
        s.commit()


@pytest.mark.asyncio
async def test_blocked_work_is_overdue_truthfully_never_up_and_never_renews_success(
    sqlite_engine, tmp_path, clock, zfs, no_start
):
    src = make_source(sqlite_engine)
    a = receiver(sqlite_engine, tmp_path, src, 0, "a", clock, cron="0 * * * *")
    clock.now = clock.now.replace(hour=9, minute=0, second=30)
    old = clock.now - timedelta(hours=1)
    _prior_success(sqlite_engine, a, old)
    set_state(sqlite_engine, a, schedule_baseline_at=clock.now - timedelta(hours=1),
              schedule_epoch_at=old - timedelta(days=1))
    full(zfs, "a")
    due.reconcile_all()
    await dispatch()

    sent = []

    async def push(token, status, msg):
        sent.append((status, msg))
        return type("R", (), {"ok": True, "attempts": 1, "error": None})()

    set_state(sqlite_engine, a, kuma_enabled=True, kuma_push_token="tok")
    for minutes, state in ((5, freshness.DELAYED), (20, freshness.STALE)):
        clock.now = clock.now.replace(hour=9, minute=0, second=30) + timedelta(minutes=minutes)
        with Session(sqlite_engine) as s:
            f = freshness.project_task(s, s.get(Task, a), now=clock.now)
            api = tasks_api._due_fields(s, s.get(Task, a))
        assert f.state == state and f.reason == "destination_capacity"
        assert f.cause == f"{ROOT}/a" and f.kuma_status != "up"
        assert f.last_success_at == old + timedelta(seconds=60)  # strict success untouched
        assert api["freshness"].model_dump() == f.as_dict()
        assert api["wait_reason"] == "destination_capacity" and api["queued"] is True
        cap = api["capacity"]
        assert (cap.reason, cap.limiting_dataset, cap.dataset) == (capacity.INSUFFICIENT, f"{ROOT}/a", f"{ROOT}/a")
        assert cap.required_bytes == 10 * GB and cap.next_check_at is not None
        outcome = await kuma_sync.sync_task(a, push=push, now=clock.now)
        assert outcome.status == f.kuma_status
    assert sent and all(status == "down" for status, _ in sent)
    assert "destination_capacity" in sent[-1][1] and f"{ROOT}/a" in sent[-1][1]
    assert runs_for(sqlite_engine, a)[0].state.value == "success" and len(runs_for(sqlite_engine, a)) == 1


@pytest.mark.asyncio
async def test_a_capacity_cause_is_cleared_when_the_receiver_recovers(
    sqlite_engine, tmp_path, clock, zfs, no_start
):
    src = make_source(sqlite_engine)
    a = receiver(sqlite_engine, tmp_path, src, 0, "a", clock)
    full(zfs, "a")
    due.reconcile_all()
    await dispatch()
    healthy(zfs, "a")
    clock.advance(seconds=301)
    await dispatch()
    with Session(sqlite_engine) as s:
        f = freshness.project_task(s, s.get(Task, a), now=clock.now)
        assert f.cause is None and f.reason != "destination_capacity"
        assert tasks_api._due_fields(s, s.get(Task, a)).get("capacity") is None


# ====================================================================== manual runs


@pytest.mark.asyncio
async def test_manual_run_cannot_force_a_receive_into_a_blocked_destination(
    sqlite_engine, tmp_path, clock, zfs, no_start
):
    src = make_source(sqlite_engine)
    a = receiver(sqlite_engine, tmp_path, src, 0, "a", clock)
    full(zfs, "a")
    adm = await runner.admit_run(a)
    assert adm.accepted is False and adm.reason == "destination_capacity"
    assert runs_for(sqlite_engine, a) == []
    with Session(sqlite_engine) as s:
        with pytest.raises(HTTPException) as e:
            await tasks_api.run_now(a, BackgroundTasks(), s)
    assert e.value.status_code == 409 and "capacity" in e.value.detail
    healthy(zfs, "a")
    clock.advance(seconds=301)
    assert (await runner.admit_run(a)).accepted is True


# ===================================================================== the real probe


def _fake_zfs(tmp_path, monkeypatch, body):
    bin_dir = tmp_path / "zbin"
    bin_dir.mkdir()
    script = bin_dir / "zfs"
    script.write_text("#!/bin/sh\necho \"$@\" >> \"$ZFS_ARGV_LOG\"\n" + body)
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:/bin:/usr/bin")
    monkeypatch.setenv("ZFS_ARGV_LOG", str(tmp_path / "zfs_argv.log"))
    return tmp_path / "zfs_argv.log"


@pytest.mark.asyncio
async def test_the_real_probe_is_one_read_only_list_and_parses_unset_and_missing(
    tmp_path, monkeypatch, clock
):
    log = _fake_zfs(tmp_path, monkeypatch, (
        "printf 'cache\\t900\\t100\\t50\\t-\\t0\\t0\\t0\\n'\n"
        f"printf '{ROOT}\\t800\\t10\\t10\\t1000\\tnone\\t-\\t0\\n'\n"
        f"echo \"cannot open '{ROOT}/new': dataset does not exist\" >&2\n"
        "exit 1\n"  # the not-yet-created target makes zfs exit 1 after listing the rest
    ))
    result = await capacity.zfs_probe(capacity.chain_for(f"{ROOT}/new"), 5)
    assert not result.unproven
    assert set(result.stats) == {"cache", ROOT}
    assert result.stats[ROOT] == S(800, 10, 10, 1000, None, None, 0)
    assert result.stats["cache"].quota is None and result.probed_at == clock.now
    argv = log.read_text().split()
    assert argv[0] == "list" and not set(argv) & {
        "destroy", "set", "create", "receive", "send", "rollback", "snapshot", "clone", "promote",
    }


def test_a_chain_name_with_unproven_absence_blocks_the_receiver(clock, zfs):
    stats = {"cache": S(10 * TB), f"{ROOT}/a": S(10 * TB)}  # ROOT is a gap, not proven absent
    result = capacity.ProbeResult(stats, clock.now, unproven=frozenset({ROOT}))
    v = capacity.evaluate(f"{ROOT}/a", result, clock.now)
    assert v.ok is False and v.reason == capacity.PROBE_MISSING


_ROWS = (
    "printf 'cache\\t900\\t100\\t50\\t-\\t0\\t0\\t0\\n'\n"
    f"printf '{ROOT}\\t800\\t10\\t10\\t-\\t-\\t0\\t0\\n'\n"
)
_ROW_A = f"printf '{ROOT}/a\\t800\\t10\\t10\\t-\\t-\\t0\\t0\\n'\n"
_GONE = lambda n: f"echo \"cannot open '{n}': dataset does not exist\" >&2\n"  # noqa: E731


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case, body, admitted",
    [
        # (a) a zfs error that is not 'does not exist' drops the receiver: fail closed
        ("io error drops target", "printf 'cache\\t900\\t1\\t1\\t-\\t-\\t0\\t0\\n'\n"
         f"echo \"cannot open '{ROOT}/a': I/O error\" >&2\nexit 1\n", False),
        ("no stderr at all", "printf 'cache\\t900\\t1\\t1\\t-\\t-\\t0\\t0\\n'\nexit 1\n", False),
        # (b) a gap: ancestor ROOT missing while the target is present
        ("gap in chain", "printf 'cache\\t900\\t1\\t1\\t-\\t-\\t0\\t0\\n'\n" + _ROW_A + _GONE(ROOT) + "exit 1\n", False),
        # missing ancestor AND target, only the target proven
        ("only one of two missing proven", "printf 'cache\\t900\\t1\\t1\\t-\\t-\\t0\\t0\\n'\n"
         + _GONE(f"{ROOT}/a") + "exit 1\n", False),
        # nonzero exit although every name listed
        ("nonzero with full chain", _ROWS + _ROW_A + "exit 1\n", False),
        # (c) a real first receive: contiguous missing tail, each proven
        ("first receive", _ROWS + _GONE(f"{ROOT}/a") + "exit 1\n", True),
        ("two missing proven", "printf 'cache\\t900\\t1\\t1\\t-\\t-\\t0\\t0\\n'\n"
         + _GONE(ROOT) + _GONE(f"{ROOT}/a") + "exit 1\n", True),
        ("all present, clean exit", _ROWS + _ROW_A, True),
        # mixed diagnostics: any line that is not a does-not-exist line for a tail name vetoes
        ("tail proven plus unknown I/O diagnostic", _ROWS + _GONE(f"{ROOT}/a")
         + "echo 'internal error: Input/output error' >&2\nexit 1\n", False),
        ("tail proven plus error on present ancestor", _ROWS + _GONE(f"{ROOT}/a")
         + f"echo \"cannot open '{ROOT}': I/O error\" >&2\nexit 1\n", False),
        ("tail name has two diagnostics", _ROWS + _GONE(f"{ROOT}/a")
         + f"echo \"cannot open '{ROOT}/a': permission denied\" >&2\nexit 1\n", False),
        ("does-not-exist line with suffix", _ROWS
         + f"echo \"cannot open '{ROOT}/a': dataset does not exist (extra)\" >&2\nexit 1\n", False),
        ("proven line for a name outside the tail", _ROWS + _GONE(f"{ROOT}/a") + _GONE("cache")
         + "exit 1\n", False),
    ],
)
async def test_missing_chain_entries_are_admitted_only_with_proof_of_absence(
    case, body, admitted, tmp_path, monkeypatch, clock
):
    _fake_zfs(tmp_path, monkeypatch, body)
    monkeypatch.setattr(capacity.settings, "capacity_min_free_bytes", 1)  # fake rows are tiny
    monkeypatch.setattr(capacity, "probe_datasets", capacity.zfs_probe)
    v = await capacity._probe(f"{ROOT}/a", clock.now)
    assert v.ok is admitted, case
    if not admitted:
        assert v.reason in (capacity.PROBE_MISSING, capacity.PROBE_UNAVAILABLE), case


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body, exc",
    [
        ("exit 1\n", capacity.ProbeError),  # nothing listed, nonzero: unavailable
        ("printf 'garbage\\n'\n", capacity.ProbeError),
        ("printf 'cache\\tabc\\t1\\t1\\t-\\t-\\t-\\t-\\n'\n", capacity.ProbeError),
        ("sleep 30\n", asyncio.TimeoutError),
    ],
)
async def test_the_real_probe_is_bounded_and_rejects_unreadable_output(tmp_path, monkeypatch, body, exc):
    _fake_zfs(tmp_path, monkeypatch, body)
    with pytest.raises(exc):
        await capacity.zfs_probe(("cache",), 0.5)


@pytest.mark.asyncio
async def test_a_missing_zfs_binary_blocks_as_unavailable(tmp_path, monkeypatch, clock):
    monkeypatch.setenv("PATH", str(tmp_path))  # no zfs on PATH
    monkeypatch.setattr(capacity, "probe_datasets", capacity.zfs_probe)
    v = await capacity._probe(f"{ROOT}/a", clock.now)
    assert (v.ok, v.reason) == (False, capacity.PROBE_UNAVAILABLE)


