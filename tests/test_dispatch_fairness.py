# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Mike O'Toole
"""A repeatedly failing expensive retry must not starve its same-source siblings.

Written RED against 5ee9256c6c00. Production evidence (2026-11-11, read only,
never touched by these tests): rsync task 30 on the `reef` source owed a backup
since Nov 7, its retries exited 24 after 2.7-6 h each, and because the
dispatcher walked `TaskDue.due_at` oldest first, the retry (oldest debt) was
admitted again the moment its backoff expired and held the source for hours,
while five siblings sat in `source_busy`.

Contract under test (see docs/scheduling-fairness.md and the dispatcher
docstring): the admission order is `(queue_seq, due_at, task_id)`. A failed
attempt that spends a retry moves the row to `max(queue_seq) + 1`, behind
every row queued at that moment; a row created, re-armed or followed up joins
the CURRENT `max(queue_seq)`. Coalescing ticks never touch it.
"""
import asyncio
from datetime import timedelta

import pytest
from pullbackup import db
from pullbackup.models import Run, RunState, Task, TaskDue
from pullbackup.services import due, dispatcher, runner, scheduler
from sqlmodel import Session, select

from test_due_work import (  # noqa: F401  (fixtures + helpers)
    clock,
    debt,
    drain,
    make_source,
    make_task,
    runs_for,
    sqlite_engine,
    transfer,
    until,
)


def seq(engine, task_id):
    row = debt(engine, task_id)
    return None if row is None else row.queue_seq


def put_row(engine, task_id, **fields):
    with Session(engine) as s:
        row = s.get(TaskDue, task_id)
        for key, value in fields.items():
            setattr(row, key, value)
        s.add(row)
        s.commit()


def active_task_ids(engine):
    with Session(engine) as s:
        return [
            r.task_id
            for r in s.exec(select(Run).where(Run.state.in_([RunState.pending, RunState.running]))).all()
        ]


def all_run_order(engine, task_ids):
    """Task id of every run on these tasks, in start order."""
    with Session(engine) as s:
        runs = s.exec(select(Run).where(Run.task_id.in_(task_ids)).order_by(Run.id)).all()
        return [r.task_id for r in runs]


async def step_all(engine, transfer, clock, failing, hours=3, settle=3601):
    """Admit everything admissible, 'transfer' for `hours`, finish; return task ids.

    `settle` seconds pass after the finish, so a failed attempt's backoff
    (<= 3600s) has expired: the retry is READY again, which is the case under test.
    """
    transfer.hold()
    before = transfer.started()
    await dispatcher.dispatch_due()
    ids = sorted(active_task_ids(engine))
    assert ids, "nothing was admitted"
    await until(lambda: transfer.started() == before + len(ids))
    clock.advance(hours=hours)
    # Exit code per task, keyed by the remote path's last component.
    with Session(engine) as s:
        for t in ids:
            key = s.get(Task, t).remote_path.rsplit("/", 1)[-1]
            transfer.fail_with(24 if t in failing else 0, key=key)
    transfer.release()
    await drain()
    transfer.hold()
    clock.advance(seconds=settle)
    return ids


async def step(engine, transfer, clock, failing, hours=3, settle=3601):
    ids = await step_all(engine, transfer, clock, failing, hours, settle)
    assert len(ids) == 1, ids
    return ids[0]


@pytest.mark.asyncio
async def test_incident_replay_failing_oldest_retry_yields_and_still_gets_turns(
    sqlite_engine, tmp_path, clock, transfer
):
    """Several sources, multi-hour attempts, many new ticks, restart, manual admission."""
    reef = make_source(sqlite_engine, "reef")
    other = make_source(sqlite_engine, "other")
    clock.now = clock.now.replace(hour=12)
    ancient = clock.now - timedelta(days=4)
    a = make_task(sqlite_engine, tmp_path, reef, 0, clock.now, schedule_baseline_at=ancient)
    sibs = [make_task(sqlite_engine, tmp_path, reef, i, clock.now, schedule_baseline_at=clock.now - timedelta(days=1, minutes=i)) for i in (1, 2, 3)]
    e = make_task(sqlite_engine, tmp_path, other, 4, clock.now)
    due.reconcile_all()
    assert debt(sqlite_engine, a).due_at < debt(sqlite_engine, sibs[0]).due_at

    order = []
    for round_no in range(10):
        # New cron ticks for everyone on every round: must never reset an entitlement.
        for t in (a, *sibs, e):
            await scheduler._execute(t)
        if round_no == 3:
            # Restart: in-process state is gone, the database is all that is left.
            runner._source_locks.clear()
            due.reconcile_all()
        # Two slots: the reef task and, independently, the other source's task.
        # Only the reef task is the failing one; run them as separate steps so
        # each gets its own exit code.
        order.extend(await step_all(sqlite_engine, transfer, clock, failing={a}))
    assert e in order  # the unrelated source progressed while reef was contended
    on_reef = [t for t in order if t != e]
    # The retry still gets bounded turns...
    assert on_reef.count(a) >= 3, order
    # ...and between two attempts of `a` every sibling that was ready ran, and
    # none was starved or ran away.
    attempts = [i for i, t in enumerate(on_reef) if t == a]
    for lo, hi in zip(attempts, attempts[1:]):
        between = on_reef[lo + 1 : hi]
        assert set(between) == set(sibs), (order, between)
        assert all(between.count(s_) <= 2 for s_ in sibs), (order, between)
    # The first attempt is still the oldest debt; the second is NOT.
    assert on_reef[0] == a
    assert on_reef[1] != a


@pytest.mark.asyncio
async def test_ready_sibling_goes_before_a_ready_failed_retry_and_retry_goes_next(
    sqlite_engine, tmp_path, clock, transfer
):
    src = make_source(sqlite_engine)
    a = make_task(sqlite_engine, tmp_path, src, 0, clock.now, schedule_baseline_at=clock.now - timedelta(days=3))
    b = make_task(sqlite_engine, tmp_path, src, 1, clock.now)
    due.reconcile_all()
    assert await step(sqlite_engine, transfer, clock, {a}) == a
    owed = debt(sqlite_engine, a)
    assert owed.status == due.RETRY and owed.attempts == 1
    assert owed.queue_seq == 1  # behind everything that was queued at failure time
    assert debt(sqlite_engine, b).queue_seq == 0
    assert due.aware(owed.retry_at) <= clock.now  # backoff long expired: it IS ready
    # b first (queue_seq), then a, although a's due_at is days older.
    assert await step(sqlite_engine, transfer, clock, {a}) == b
    assert await step(sqlite_engine, transfer, clock, {a}) == a
    assert debt(sqlite_engine, a).attempts == 2


@pytest.mark.asyncio
async def test_new_sibling_work_created_after_the_failure_cannot_starve_the_retry(
    sqlite_engine, tmp_path, clock, transfer
):
    src = make_source(sqlite_engine)
    a = make_task(sqlite_engine, tmp_path, src, 0, clock.now, schedule_baseline_at=clock.now - timedelta(days=3))
    due.reconcile_all()
    assert await step(sqlite_engine, transfer, clock, {a}) == a
    fresh = make_task(sqlite_engine, tmp_path, src, 1, clock.now, schedule_baseline_at=clock.now - timedelta(minutes=5))
    due.reconcile_all()
    # fresh joined the current epoch; the retry (older due_at) wins the tie, so
    # a stream of new sibling occurrences cannot hold it back indefinitely.
    assert debt(sqlite_engine, fresh).queue_seq == debt(sqlite_engine, a).queue_seq
    assert await step(sqlite_engine, transfer, clock, {a}) == a


@pytest.mark.asyncio
async def test_failed_retry_not_yet_due_does_not_hold_the_source_from_a_ready_sibling(
    sqlite_engine, tmp_path, clock, transfer
):
    src = make_source(sqlite_engine)
    a = make_task(sqlite_engine, tmp_path, src, 0, clock.now, schedule_baseline_at=clock.now - timedelta(days=3))
    b = make_task(sqlite_engine, tmp_path, src, 1, clock.now)
    due.reconcile_all()
    assert await step(sqlite_engine, transfer, clock, {a}, hours=0, settle=0) == a
    assert due.aware(debt(sqlite_engine, a).retry_at) > clock.now
    assert await step(sqlite_engine, transfer, clock, set(), hours=0) == b


@pytest.mark.asyncio
async def test_coalescing_ticks_and_reconciles_never_reset_the_entitlement(
    sqlite_engine, tmp_path, clock, transfer
):
    src = make_source(sqlite_engine)
    a = make_task(sqlite_engine, tmp_path, src, 0, clock.now, schedule_baseline_at=clock.now - timedelta(days=3))
    b = make_task(sqlite_engine, tmp_path, src, 1, clock.now)
    due.reconcile_all()
    await step(sqlite_engine, transfer, clock, {a})
    before = debt(sqlite_engine, a)
    for _ in range(5):
        clock.advance(minutes=1)
        await scheduler._execute(a)
        due.reconcile_all()
    after = debt(sqlite_engine, a)
    assert (after.queue_seq, due.aware(after.due_at), after.attempts) == (
        before.queue_seq,
        due.aware(before.due_at),
        before.attempts,
    )
    assert after.queue_seq > debt(sqlite_engine, b).queue_seq


@pytest.mark.asyncio
async def test_infrastructure_requeue_keeps_the_position_and_exhaustion_rearm_joins_the_current_epoch(
    sqlite_engine, tmp_path, clock, transfer
):
    src = make_source(sqlite_engine)
    a = make_task(sqlite_engine, tmp_path, src, 0, clock.now, schedule_baseline_at=clock.now - timedelta(days=3))
    b = make_task(sqlite_engine, tmp_path, src, 1, clock.now)
    due.reconcile_all()
    await step(sqlite_engine, transfer, clock, {a})
    pos = seq(sqlite_engine, a)
    # watchdog/restart failure: nothing was tried, so nothing is spent or moved
    with Session(sqlite_engine) as s:
        run = s.exec(select(Run).where(Run.task_id == a)).first()
        run.error_message = "run reclaimed by the watchdog"
        row = s.get(TaskDue, a)
        row.status, row.run_id = due.DISPATCHED, run.id
        s.add(row)
        s.add(run)
        s.commit()
        due.apply_run_outcome(s, row, run)
        s.commit()
    assert seq(sqlite_engine, a) == pos
    # exhausted debt re-armed by a later cron occurrence is a NEW obligation: it
    # joins the current epoch instead of keeping an arbitrarily old position.
    put_row(sqlite_engine, a, status=due.EXHAUSTED, attempts=6, queue_seq=0)
    put_row(sqlite_engine, b, queue_seq=7)
    clock.advance(days=1)
    due.reconcile_all()
    assert debt(sqlite_engine, a).status == due.DUE
    assert seq(sqlite_engine, a) == 7


@pytest.mark.asyncio
async def test_order_survives_restart_and_a_manual_run_never_doubles_the_source(
    sqlite_engine, tmp_path, clock, transfer
):
    src = make_source(sqlite_engine)
    a = make_task(sqlite_engine, tmp_path, src, 0, clock.now, schedule_baseline_at=clock.now - timedelta(days=3))
    b = make_task(sqlite_engine, tmp_path, src, 1, clock.now)
    c = make_task(sqlite_engine, tmp_path, src, 2, clock.now)
    due.reconcile_all()
    await step(sqlite_engine, transfer, clock, {a})
    # "Restart": new in-process admission state; only the database remains.
    runner._source_locks.clear()
    persisted = {t: seq(sqlite_engine, t) for t in (a, b, c)}
    assert persisted[a] > persisted[b] == persisted[c] == 0
    # An operator starts c by hand while a and b are queued.
    transfer.hold()
    admission = await runner.admit_run(c)
    assert admission.accepted
    manual = asyncio.create_task(runner.execute_run(admission.run_id))
    await until(lambda: len(active_task_ids(sqlite_engine)) == 1)
    await dispatcher.dispatch_due()
    assert active_task_ids(sqlite_engine) == [c]  # source exclusion intact, nothing doubled
    assert debt(sqlite_engine, b).wait_reason == "source_busy"
    transfer.fail_with(0)
    transfer.release()
    await manual
    await drain()
    transfer.hold()
    with Session(sqlite_engine) as s:
        due.settle_all(s)
    assert debt(sqlite_engine, c) is None  # manual success paid c's debt
    assert await step(sqlite_engine, transfer, clock, {a}) == b
    assert await step(sqlite_engine, transfer, clock, {a}) == a
    assert all_run_order(sqlite_engine, [a, b, c]) == [a, c, b, a]


@pytest.mark.asyncio
async def test_schedule_edit_and_disable_start_a_fresh_generation_without_the_old_position(
    sqlite_engine, tmp_path, clock, transfer
):
    from test_due_work import _edit

    src = make_source(sqlite_engine)
    a = make_task(sqlite_engine, tmp_path, src, 0, clock.now, schedule_baseline_at=clock.now - timedelta(days=3))
    due.reconcile_all()
    await step(sqlite_engine, transfer, clock, {a})
    assert seq(sqlite_engine, a) == 1
    await _edit(sqlite_engine, a, cron="30 4 * * *")
    assert debt(sqlite_engine, a) is None  # old generation, and its queue position, are gone
    await _edit(sqlite_engine, a, enabled=False)
    due.reconcile_all()
    await dispatcher.dispatch_due()
    assert debt(sqlite_engine, a) is None
    assert runs_for(sqlite_engine, a)[-1].state == RunState.failed
    assert len(runs_for(sqlite_engine, a)) == 1  # no resurrected attempt


@pytest.mark.asyncio
async def test_follow_up_after_success_and_cancel_semantics(sqlite_engine, tmp_path, clock, transfer):
    src = make_source(sqlite_engine)
    a = make_task(sqlite_engine, tmp_path, src, 0, clock.now, schedule_baseline_at=clock.now - timedelta(days=3))
    b = make_task(sqlite_engine, tmp_path, src, 1, clock.now)
    due.reconcile_all()
    put_row(sqlite_engine, b, queue_seq=4)
    transfer.hold()
    await dispatcher.dispatch_due()
    await until(lambda: transfer.started() == 1)
    assert active_task_ids(sqlite_engine) == [a]
    # an occurrence arrives behind the active run: ONE follow-up
    clock.advance(minutes=2)
    await scheduler._execute(a)
    assert debt(sqlite_engine, a).newer_due_at is not None
    transfer.fail_with(0)
    transfer.release()
    await drain()
    follow = debt(sqlite_engine, a)
    assert follow is not None and follow.status == due.DUE and follow.attempts == 0
    assert follow.queue_seq == 4  # follow-up debt joins the current epoch


@pytest.mark.asyncio
async def test_api_exposes_queue_position_and_distinguishes_waiting_behind_a_sibling(
    sqlite_engine, tmp_path, clock, transfer
):
    from pullbackup.api import tasks as tasks_api

    src = make_source(sqlite_engine)
    a = make_task(sqlite_engine, tmp_path, src, 0, clock.now, schedule_baseline_at=clock.now - timedelta(days=3))
    b = make_task(sqlite_engine, tmp_path, src, 1, clock.now)
    c = make_task(sqlite_engine, tmp_path, src, 2, clock.now)
    due.reconcile_all()
    await step(sqlite_engine, transfer, clock, {a})
    transfer.hold()
    await dispatcher.dispatch_due()
    await until(lambda: transfer.started() == 2)
    assert active_task_ids(sqlite_engine) == [b]
    with Session(sqlite_engine) as s:
        out = {t.id: t for t in tasks_api.list_tasks(s)}
    assert out[a].due_queue_seq == 1 and out[c].due_queue_seq == 0
    assert out[c].wait_reason == "source_busy" and out[c].due_status == "due"
    assert out[a].wait_reason == "source_busy" and out[a].due_status == "retry"
    transfer.release()
    await drain()


def test_init_db_adds_queue_seq_to_an_existing_taskdue_table(tmp_path, monkeypatch):
    from sqlalchemy import create_engine
    from pullbackup.config import settings

    engine = create_engine(f"sqlite:///{tmp_path / 'old.db'}")
    with engine.connect() as conn:
        conn.exec_driver_sql("CREATE TABLE task (id INTEGER PRIMARY KEY)")
        conn.exec_driver_sql(
            "CREATE TABLE taskdue (task_id INTEGER PRIMARY KEY, due_at DATETIME, status VARCHAR,"
            " wait_reason VARCHAR, attempts INTEGER, retry_at DATETIME, last_error VARCHAR,"
            " run_id INTEGER, newer_due_at DATETIME, updated_at DATETIME)"
        )
        conn.exec_driver_sql("INSERT INTO taskdue (task_id, due_at, status, attempts) VALUES (30, '2026-11-07', 'retry', 3)")
        conn.commit()
    monkeypatch.setattr(db, "engine", engine)
    db._ensure_columns()
    with engine.connect() as conn:
        cols = {r[1] for r in conn.exec_driver_sql("PRAGMA table_info(taskdue)").fetchall()}
        assert "queue_seq" in cols
        assert conn.exec_driver_sql("SELECT queue_seq FROM taskdue").scalar() == 0
