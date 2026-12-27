# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Mike O'Toole
"""Quiet window: an automatic start that cannot finish before the next window is held."""
from datetime import timedelta

import pytest
from pullbackup.models import Run, RunState, Task
from pullbackup.services import dispatcher, due, freshness, quiet_window, runner, scheduler
from sqlmodel import Session

from test_due_work import (  # noqa: F401  (fixtures + helpers)
    clock,
    debt,
    drain,
    runs_for,
    sqlite_engine,
    transfer,
    until,
)
from test_quiet_window import make, task_out, window, z

H = 3600


def seed_success(engine, task_id, seconds):
    with Session(engine) as s:
        s.add(Run(
            task_id=task_id, state=RunState.success, log_filename="old.log",
            started_at=z(2026, 11, 1, 12, 0), finished_at=z(2026, 11, 1, 12, 0) + timedelta(seconds=seconds),
        ))
        s.commit()


# ------------------------------------------------------------ the pure rule

# (zone, spec, now, duration s, expected hold end or None)
CROSSING_CASES = [
    pytest.param("UTC", "01:00-08:00", z(2026, 11, 2, 0, 30), 1 * H, z(2026, 11, 2, 8, 0), id="crosses"),
    pytest.param("UTC", "01:00-08:00", z(2026, 11, 2, 0, 30), 1800, None, id="finishes-exactly-at-start"),
    pytest.param("UTC", "01:00-08:00", z(2026, 11, 2, 0, 30), 1801, z(2026, 11, 2, 8, 0), id="one-second-over"),
    pytest.param("UTC", "01:00-08:00", z(2026, 11, 2, 0, 30), 600, None, id="fits"),
    pytest.param("UTC", "01:00-08:00", z(2026, 11, 2, 0, 30), None, None, id="no-history"),
    pytest.param("UTC", "01:00-08:00", z(2026, 11, 2, 0, 30), 0, None, id="zero-duration"),
    pytest.param("UTC", "01:00-08:00", z(2026, 11, 2, 0, 30), -5, None, id="negative-duration"),
    pytest.param("UTC", "01:00-08:00", z(2026, 11, 2, 0, 30), 17 * H, z(2026, 11, 2, 8, 0), id="exactly-the-free-period"),
    pytest.param("UTC", "01:00-08:00", z(2026, 11, 2, 0, 30), 17 * H + 1, None, id="longer-than-free-period"),
    pytest.param("UTC", "01:00-08:00", z(2026, 11, 2, 0, 30), 40 * H, None, id="much-longer"),
    pytest.param("UTC", "01:00-08:00", z(2026, 11, 2, 3, 0), 1 * H, None, id="inside-window-is-the-window-hold"),
    pytest.param("UTC", "", z(2026, 11, 2, 0, 30), 1 * H, None, id="off"),
    pytest.param("UTC", "22:00-06:00", z(2026, 11, 2, 20, 0), 3 * H, z(2026, 11, 3, 6, 0), id="wrap-crosses"),
    pytest.param("UTC", "22:00-06:00", z(2026, 11, 2, 12, 0), 3 * H, None, id="wrap-fits"),
    # Spring forward 2026-03-08: the window 01:00-08:00 Denver starts at 08:00Z, ends 14:00Z.
    pytest.param("America/Denver", "01:00-08:00", z(2026, 3, 7, 20, 0), 12 * H + 1800, z(2026, 3, 8, 14, 0), id="spring-crosses"),
    pytest.param("America/Denver", "01:00-08:00", z(2026, 3, 7, 20, 0), 12 * H, None, id="spring-fits-exactly"),
    # Free period after the short spring window is 14:00Z -> 03-09 07:00Z = 17h.
    pytest.param("America/Denver", "01:00-08:00", z(2026, 3, 8, 14, 0), 17 * H + 1, None, id="spring-long-after-window"),
    # Fall back 2026-11-01: window starts 07:00Z (first 01:00), ends 15:00Z; free period 15:00Z -> 11-02 08:00Z = 17h.
    pytest.param("America/Denver", "01:00-08:00", z(2026, 11, 1, 3, 0), 5 * H, z(2026, 11, 1, 15, 0), id="fall-crosses"),
    pytest.param("America/Denver", "01:00-08:00", z(2026, 11, 1, 3, 0), 3 * H, None, id="fall-fits"),
    pytest.param("America/Denver", "01:00-08:00", z(2026, 11, 1, 3, 0), 17 * H + 1, None, id="fall-long"),
]


@pytest.mark.parametrize("zone, spec, now, duration, expected", CROSSING_CASES)
def test_crossing_hold_end(monkeypatch, zone, spec, now, duration, expected):
    monkeypatch.setenv("TZ", zone)
    monkeypatch.setattr(quiet_window.settings, "quiet_window", spec)
    assert quiet_window.crossing_hold_end(now, duration) == expected


# ------------------------------------------------------------ the dispatcher


@pytest.mark.asyncio
async def test_a_start_that_would_cross_the_window_is_held_and_runs_after_it(
    sqlite_engine, tmp_path, window, transfer
):
    window.now = z(2026, 11, 1, 12, 0, 0)
    task = make(sqlite_engine, tmp_path, "rsync", window, cron="30 0 * * *",
                schedule_baseline_at=z(2026, 11, 1, 12, 0))
    seed_success(sqlite_engine, task, 2 * H)
    window.now = z(2026, 11, 2, 0, 30, 20)
    await scheduler._execute(task)
    await dispatcher.dispatch_due()

    assert len(runs_for(sqlite_engine, task)) == 1  # only the seeded success
    assert transfer.started() == 0
    row = debt(sqlite_engine, task)
    assert (row.status, row.attempts, row.wait_reason) == (due.DUE, 0, quiet_window.WAIT_REASON)
    out = task_out(sqlite_engine, task)
    assert (out.wait_reason, out.quiet_window_until) == ("quiet_window", z(2026, 11, 2, 8, 0))

    # Excused by freshness exactly like the window hold: DELAYED to window end + grace.
    with Session(sqlite_engine) as s:
        held = freshness.project_task(s, s.get(Task, task), window.now)
    assert held.state == freshness.DELAYED
    assert held.deadline_at == z(2026, 11, 2, 8, 0) + timedelta(seconds=freshness.grace_seconds(24 * H, (2 * H,)))

    window.now = z(2026, 11, 2, 8, 0, 5)
    transfer.release()
    await dispatcher.dispatch_due()
    await drain()
    assert [r.state for r in runs_for(sqlite_engine, task)].count(RunState.success) == 2
    assert transfer.started() == 1
    assert debt(sqlite_engine, task) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("history, setting", [
    pytest.param(600, "01:00-08:00", id="fits"),
    pytest.param(18 * H, "01:00-08:00", id="longer-than-free-period"),
    pytest.param(None, "01:00-08:00", id="no-history"),
    pytest.param(2 * H, "", id="setting-empty"),
])
async def test_these_starts_are_not_held(sqlite_engine, tmp_path, window, transfer, monkeypatch, history, setting):
    monkeypatch.setattr(runner.settings, "quiet_window", setting)
    window.now = z(2026, 11, 2, 0, 30, 20)
    task = make(sqlite_engine, tmp_path, "rsync", window)
    if history is not None:
        seed_success(sqlite_engine, task, history)
    transfer.release()
    await scheduler._execute(task)
    await drain()
    states = [r.state for r in runs_for(sqlite_engine, task)]
    assert states.count(RunState.success) == (1 if history is None else 2)


@pytest.mark.asyncio
async def test_a_long_task_held_by_the_window_starts_when_it_ends(sqlite_engine, tmp_path, window, transfer):
    task = make(sqlite_engine, tmp_path, "rsync", window)  # clock 02:00:30, inside
    seed_success(sqlite_engine, task, 20 * H)
    await scheduler._execute(task)
    assert transfer.started() == 0
    window.now = z(2026, 11, 2, 8, 0, 5)
    transfer.release()
    await dispatcher.dispatch_due()
    await drain()
    assert transfer.started() == 1


@pytest.mark.asyncio
async def test_a_due_row_that_would_cross_is_held_without_spending_an_attempt(
    sqlite_engine, tmp_path, window, transfer
):
    window.now = z(2026, 11, 2, 0, 10, 0)
    task = make(sqlite_engine, tmp_path, "rsync", window)
    seed_success(sqlite_engine, task, 2 * H)
    await scheduler._execute(task)
    await dispatcher.dispatch_due()
    row = debt(sqlite_engine, task)
    assert (row.attempts, row.wait_reason) == (0, quiet_window.WAIT_REASON)
    assert transfer.started() == 0


@pytest.mark.asyncio
async def test_manual_run_now_ignores_the_crossing_hold(sqlite_engine, tmp_path, window, transfer):
    window.now = z(2026, 11, 2, 0, 30, 0)
    task = make(sqlite_engine, tmp_path, "rsync", window)
    seed_success(sqlite_engine, task, 2 * H)
    admission = await runner.admit_run(task)
    assert admission.accepted
    runner.start_admitted_run(admission.accepted_run_id())
    transfer.release()
    await drain()
    assert [r.state for r in runs_for(sqlite_engine, task)].count(RunState.success) == 2


@pytest.mark.asyncio
async def test_a_run_already_going_is_not_stopped_by_the_crossing_rule(sqlite_engine, tmp_path, window, transfer):
    window.now = z(2026, 11, 2, 0, 30, 0)
    task = make(sqlite_engine, tmp_path, "rsync", window)
    admission = await runner.admit_run(task)
    runner.start_admitted_run(admission.accepted_run_id())
    await until(lambda: transfer.started() == 1)
    seed_success(sqlite_engine, task, 2 * H)
    await dispatcher.dispatch_due()
    transfer.release()
    await drain()
    assert [r.state for r in runs_for(sqlite_engine, task)].count(RunState.success) >= 1


@pytest.mark.asyncio
async def test_a_start_that_only_crosses_after_a_slow_admission_is_held(
    sqlite_engine, tmp_path, window, transfer, monkeypatch
):
    """At pass start 40 min fits before 01:00; the admission takes the clock to 00:30."""
    from pullbackup.services import capacity

    window.now = z(2026, 11, 2, 0, 10, 0)
    task = make(sqlite_engine, tmp_path, "rsync", window)
    seed_success(sqlite_engine, task, 40 * 60)
    real = capacity.admit
    calls = []

    async def slow_admit(session, task, now):
        calls.append(task.id)
        window.now = z(2026, 11, 2, 0, 30, 0)
        return await real(session, task, now)

    monkeypatch.setattr(capacity, "admit", slow_admit)
    await scheduler._execute(task)
    await dispatcher.dispatch_due()
    assert calls
    assert transfer.started() == 0
    row = debt(sqlite_engine, task)
    assert (row.status, row.attempts, row.wait_reason) == (due.DUE, 0, quiet_window.WAIT_REASON)
