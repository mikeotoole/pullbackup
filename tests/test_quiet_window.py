# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Mike O'Toole
"""Quiet window (N-175): no automatic copy STARTS while Proxmox VMs back up.

Time is injected through `due._now` (the `clock` fixture); the schedule zone is
`$TZ`. The window is `settings.quiet_window` (PULLBACKUP_QUIET_WINDOW).
"""
from datetime import datetime, timedelta, timezone

import pytest
from pullbackup.api import tasks as tasks_api
from pullbackup.config import ConfigurationError, load_settings, parse_quiet_window
from pullbackup.models import Run, RunState, Task
from pullbackup.services import dispatcher, due, freshness, quiet_window, runner, scheduler
from sqlmodel import Session

from test_due_work import (  # noqa: F401  (fixtures + helpers)
    TEST_HTTP_PASSWORD,
    TEST_HTTP_USERNAME,
    clock,
    debt,
    drain,
    make_source,
    make_task,
    runs_for,
    set_state,
    sqlite_engine,
    transfer,
    until,
)

UTC = timezone.utc


def z(*args):
    return datetime(*args, tzinfo=UTC)


# ------------------------------------------------------------ the window maths

# (zone, spec, now (UTC), expected end (UTC) or None when `now` is not inside)
WINDOW_CASES = [
    pytest.param("UTC", "01:00-08:00", z(2026, 11, 2, 3, 0), z(2026, 11, 2, 8, 0), id="inside"),
    pytest.param("UTC", "01:00-08:00", z(2026, 11, 2, 1, 0), z(2026, 11, 2, 8, 0), id="start-is-inside"),
    pytest.param("UTC", "01:00-08:00", z(2026, 11, 2, 0, 59, 59), None, id="before"),
    pytest.param("UTC", "01:00-08:00", z(2026, 11, 2, 8, 0), None, id="end-is-outside"),
    pytest.param("UTC", "01:00-08:00", z(2026, 11, 2, 12, 0), None, id="after"),
    pytest.param("UTC", "22:00-06:00", z(2026, 11, 2, 23, 0), z(2026, 11, 3, 6, 0), id="wrap-before-midnight"),
    pytest.param("UTC", "22:00-06:00", z(2026, 11, 3, 2, 0), z(2026, 11, 3, 6, 0), id="wrap-after-midnight"),
    pytest.param("UTC", "22:00-06:00", z(2026, 11, 3, 6, 0), None, id="wrap-end-is-outside"),
    pytest.param("UTC", "22:00-06:00", z(2026, 11, 3, 12, 0), None, id="wrap-midday"),
    pytest.param("UTC", "22:00-06:00", z(2026, 12, 31, 23, 30), z(2027, 1, 1, 6, 0), id="wrap-over-new-year"),
    pytest.param("UTC", "", z(2026, 11, 2, 3, 0), None, id="off"),
    pytest.param("UTC", "   ", z(2026, 11, 2, 3, 0), None, id="blank-is-off"),
    # The schedule zone, not UTC: 01:00-08:00 Denver on 2026-11-02 (MST, UTC-7).
    pytest.param("America/Denver", "01:00-08:00", z(2026, 11, 2, 10, 0), z(2026, 11, 2, 15, 0), id="zone-inside"),
    pytest.param("America/Denver", "01:00-08:00", z(2026, 11, 2, 3, 0), None, id="zone-utc-hour-is-not-local"),
    # Spring forward 2026-03-08 (02:00 MST -> 03:00 MDT at 09:00Z): the window is 6h long.
    pytest.param("America/Denver", "01:00-08:00", z(2026, 3, 8, 9, 30), z(2026, 3, 8, 14, 0), id="spring-inside"),
    pytest.param("America/Denver", "01:00-08:00", z(2026, 3, 8, 13, 59), z(2026, 3, 8, 14, 0), id="spring-last-minute"),
    pytest.param("America/Denver", "01:00-08:00", z(2026, 3, 8, 14, 0), None, id="spring-end-is-outside"),
    # An end that does not exist (02:30) lands after the gap, never before the start.
    pytest.param("America/Denver", "01:00-02:30", z(2026, 3, 8, 9, 0), z(2026, 3, 8, 9, 30), id="spring-end-in-gap"),
    # A start that does not exist (02:30) opens after the gap, not before it.
    pytest.param("America/Denver", "02:30-04:00", z(2026, 3, 8, 8, 45), None, id="spring-start-in-gap-not-before-it"),
    pytest.param("America/Denver", "02:30-04:00", z(2026, 3, 8, 9, 30), z(2026, 3, 8, 10, 0), id="spring-start-in-gap-opens-after"),
    # Fall back 2026-11-01 (02:00 MDT -> 01:00 MST at 08:00Z): the window is 4h long.
    pytest.param("America/Denver", "00:00-03:00", z(2026, 11, 1, 8, 30), z(2026, 11, 1, 10, 0), id="fall-repeated-hour"),
    pytest.param("America/Denver", "00:00-03:00", z(2026, 11, 1, 9, 59), z(2026, 11, 1, 10, 0), id="fall-last-minute"),
    pytest.param("America/Denver", "00:00-03:00", z(2026, 11, 1, 10, 0), None, id="fall-end-is-outside"),
    # A wall-clock window inside the repeated hour opens in each repetition.
    pytest.param("America/Denver", "01:00-01:30", z(2026, 11, 1, 7, 10), z(2026, 11, 1, 7, 30), id="fall-first-pass"),
    pytest.param("America/Denver", "01:00-01:30", z(2026, 11, 1, 7, 45), None, id="fall-between-passes"),
    pytest.param("America/Denver", "01:00-01:30", z(2026, 11, 1, 8, 10), z(2026, 11, 1, 8, 30), id="fall-second-pass"),
    # Wrap across the spring-forward night.
    pytest.param("America/Denver", "22:00-06:00", z(2026, 3, 8, 8, 0), z(2026, 3, 8, 12, 0), id="spring-wrap"),
]


@pytest.mark.parametrize("zone, spec, now, expected", WINDOW_CASES)
def test_window_end(monkeypatch, zone, spec, now, expected):
    monkeypatch.setenv("TZ", zone)
    monkeypatch.setattr(quiet_window.settings, "quiet_window", spec)
    assert quiet_window.window_end(now) == expected


def test_window_end_with_an_explicit_spec_ignores_the_setting(monkeypatch):
    monkeypatch.setenv("TZ", "UTC")
    monkeypatch.setattr(quiet_window.settings, "quiet_window", "")
    assert quiet_window.window_end(z(2026, 11, 2, 3, 0), "01:00-08:00") == z(2026, 11, 2, 8, 0)


# ------------------------------------------------------------ the setting

VALID = ["", "  ", "01:00-08:00", "22:00-06:00", "00:00-23:59", "23:59-00:00", " 01:00-08:00 "]
INVALID = [
    "25:00-08:00", "01:60-08:00", "01:00-24:00", "01:00-08", "1:00-8:00", "01:00", "08:00",
    "01:00-01:00", "abc", "-", "01:00 - 08:00", "01:00–08:00", "01:00-08:00,10:00-11:00",
    "０１:００-０８:００", "01:00-08:00\n10:00-11:00", "+1:00-08:00", "01:00-08:00x",
]


@pytest.mark.parametrize("value", VALID)
def test_a_valid_window_loads(value):
    loaded = load_settings(
        {
            "PULLBACKUP_HTTP_BASIC_USERNAME": TEST_HTTP_USERNAME,
            "PULLBACKUP_HTTP_BASIC_PASSWORD": TEST_HTTP_PASSWORD,
            "PULLBACKUP_QUIET_WINDOW": value,
        },
        env_file=None,
    )
    assert loaded.quiet_window == value


@pytest.mark.parametrize("value", INVALID)
def test_an_invalid_window_fails_at_startup_and_names_the_variable(value):
    with pytest.raises(ConfigurationError) as raised:
        load_settings(
            {
                "PULLBACKUP_HTTP_BASIC_USERNAME": TEST_HTTP_USERNAME,
                "PULLBACKUP_HTTP_BASIC_PASSWORD": TEST_HTTP_PASSWORD,
                "PULLBACKUP_QUIET_WINDOW": value,
            },
            env_file=None,
        )
    assert "PULLBACKUP_QUIET_WINDOW" in str(raised.value)
    assert "HH:MM-HH:MM" in str(raised.value)


def test_the_window_is_off_by_default():
    loaded = load_settings(
        {
            "PULLBACKUP_HTTP_BASIC_USERNAME": TEST_HTTP_USERNAME,
            "PULLBACKUP_HTTP_BASIC_PASSWORD": TEST_HTTP_PASSWORD,
        },
        env_file=None,
    )
    assert loaded.quiet_window == ""
    assert parse_quiet_window(loaded.quiet_window) is None


# ------------------------------------------------------------ the dispatcher

TASK_TYPES = ["rsync", "syncoid"]


@pytest.fixture
def window(monkeypatch, clock):
    """01:00-08:00 UTC, clock at 02:00:30 inside it."""
    monkeypatch.setattr(runner.settings, "quiet_window", "01:00-08:00")
    clock.now = z(2026, 11, 2, 2, 0, 30)
    return clock


def make(engine, tmp_path, task_type, clock, index=0, **fields):
    bin_dir = tmp_path / "bin"
    if task_type == "syncoid" and not (bin_dir / "syncoid").exists():
        (bin_dir / "syncoid").write_text((bin_dir / "rsync").read_text())
        (bin_dir / "syncoid").chmod(0o755)
    src = make_source(engine, f"s{index}")
    task = make_task(engine, tmp_path, src, index, clock.now, task_type=task_type, **fields)
    if task_type == "syncoid":
        set_state(engine, task, remote_path=f"pool/app{index}", local_path=f"cache/docker_remote/app{index}")
    return task


@pytest.mark.parametrize("task_type", TASK_TYPES)
@pytest.mark.asyncio
async def test_a_scheduled_tick_inside_the_window_is_held_then_runs_once(
    sqlite_engine, tmp_path, window, transfer, task_type
):
    task = make(sqlite_engine, tmp_path, task_type, window)
    await scheduler._execute(task)
    await scheduler._execute(task)  # a second tick while held coalesces
    window.advance(minutes=30)
    await dispatcher.dispatch_due()

    assert runs_for(sqlite_engine, task) == []
    assert transfer.started() == 0
    row = debt(sqlite_engine, task)
    assert (row.status, row.attempts, row.wait_reason) == (due.DUE, 0, quiet_window.WAIT_REASON)
    held_occurrence = due.aware(row.due_at)

    window.now = z(2026, 11, 2, 8, 0, 5)
    transfer.release()
    await dispatcher.dispatch_due()
    await drain()
    await dispatcher.dispatch_due()
    await drain()

    runs = runs_for(sqlite_engine, task)
    assert [r.state for r in runs] == [RunState.success]
    assert transfer.started() == 1
    assert held_occurrence <= z(2026, 11, 2, 2, 1)  # the occurrence that was held is the one that ran
    assert debt(sqlite_engine, task) is None


@pytest.mark.parametrize("task_type", TASK_TYPES)
@pytest.mark.asyncio
async def test_a_retry_inside_the_window_is_held_without_spending_an_attempt(
    sqlite_engine, tmp_path, window, transfer, task_type
):
    window.now = z(2026, 11, 2, 0, 30, 30)  # before the window: a failure now makes a retry
    task = make(sqlite_engine, tmp_path, task_type, window)
    transfer.fail_with(23)
    transfer.release()
    await scheduler._execute(task)
    await drain()
    row = debt(sqlite_engine, task)
    assert (row.status, row.attempts) == (due.RETRY, 1)
    assert len(runs_for(sqlite_engine, task)) == 1

    window.now = z(2026, 11, 2, 3, 0, 0)  # retry_at passed, window open
    await dispatcher.dispatch_due()
    await dispatcher.dispatch_due()
    row = debt(sqlite_engine, task)
    assert len(runs_for(sqlite_engine, task)) == 1
    assert (row.status, row.attempts, row.wait_reason) == (due.RETRY, 1, quiet_window.WAIT_REASON)

    window.now = z(2026, 11, 2, 8, 0, 1)
    await dispatcher.dispatch_due()
    await drain()
    runs = runs_for(sqlite_engine, task)
    assert len(runs) == 2  # exactly one run after the window, not one per held pass
    assert debt(sqlite_engine, task).attempts == 2  # the failed run after the window spends normally


@pytest.mark.parametrize("task_type", TASK_TYPES)
@pytest.mark.asyncio
async def test_catch_up_after_restart_inside_the_window_is_held_as_one_run(
    sqlite_engine, tmp_path, window, transfer, task_type
):
    task = make(
        sqlite_engine, tmp_path, task_type, window, cron="0 * * * *",
        schedule_baseline_at=window.now - timedelta(hours=3),
    )
    assert due.reconcile_all() == 1
    first_missed = due.aware(debt(sqlite_engine, task).due_at)
    await dispatcher.dispatch_due()
    assert runs_for(sqlite_engine, task) == []
    row = debt(sqlite_engine, task)
    assert (row.status, row.wait_reason) == (due.DUE, quiet_window.WAIT_REASON)
    assert due.aware(row.due_at) == first_missed  # nothing lost, nothing moved

    window.now = z(2026, 11, 2, 8, 0, 5)
    transfer.release()
    await dispatcher.dispatch_due()
    await drain()
    assert len(runs_for(sqlite_engine, task)) == 1
    assert transfer.started() == 1


@pytest.mark.asyncio
async def test_a_held_task_does_not_hold_its_source_or_capacity_against_nothing(
    sqlite_engine, tmp_path, window, transfer
):
    """Everything is held while the window is open; after it, the existing limits apply."""
    src = make_source(sqlite_engine)
    ids = [make_task(sqlite_engine, tmp_path, src, i, window.now) for i in range(3)]
    for task in ids:
        await scheduler._execute(task)
    assert transfer.started() == 0
    window.now = z(2026, 11, 2, 8, 0, 5)
    await dispatcher.dispatch_due()
    await until(lambda: transfer.started() == 1)  # one source: serialised as before
    assert sum(len(runs_for(sqlite_engine, t)) for t in ids) == 1
    transfer.release()
    await drain()


@pytest.mark.asyncio
async def test_outside_the_window_and_with_it_off_nothing_changes(
    sqlite_engine, tmp_path, window, transfer, monkeypatch
):
    transfer.release()
    window.now = z(2026, 11, 2, 12, 0, 30)  # outside 01:00-08:00
    outside = make(sqlite_engine, tmp_path, "rsync", window, index=0)
    await scheduler._execute(outside)
    await drain()
    assert len(runs_for(sqlite_engine, outside)) == 1

    window.now = z(2026, 11, 2, 2, 0, 30)  # inside, but the setting is empty
    monkeypatch.setattr(runner.settings, "quiet_window", "")
    off = make(sqlite_engine, tmp_path, "rsync", window, index=1)
    await scheduler._execute(off)
    await drain()
    assert len(runs_for(sqlite_engine, off)) == 1


@pytest.mark.asyncio
async def test_a_wrapping_window_holds_after_midnight(sqlite_engine, tmp_path, window, transfer, monkeypatch):
    monkeypatch.setattr(runner.settings, "quiet_window", "22:00-06:00")
    window.now = z(2026, 11, 3, 2, 0, 30)
    task = make(sqlite_engine, tmp_path, "rsync", window)
    await scheduler._execute(task)
    assert runs_for(sqlite_engine, task) == []
    window.now = z(2026, 11, 3, 6, 0, 5)
    transfer.release()
    await dispatcher.dispatch_due()
    await drain()
    assert len(runs_for(sqlite_engine, task)) == 1


def _admit_that_crosses_into_the_window(monkeypatch, clock):
    """The first admission takes long enough for the window to open mid-pass."""
    from pullbackup.services import capacity

    real = capacity.admit
    calls = []

    async def slow_admit(session, task, now):
        calls.append(task.id)
        if len(calls) == 1:
            clock.now = z(2026, 11, 2, 1, 0, 1)
        return await real(session, task, now)

    monkeypatch.setattr(capacity, "admit", slow_admit)
    return calls


@pytest.mark.asyncio
async def test_a_syncoid_start_whose_admission_crosses_into_the_window_is_held(
    sqlite_engine, tmp_path, window, transfer, monkeypatch
):
    window.now = z(2026, 11, 2, 0, 59, 59)
    task = make(sqlite_engine, tmp_path, "syncoid", window)
    calls = _admit_that_crosses_into_the_window(monkeypatch, window)
    await scheduler._execute(task)
    await dispatcher.dispatch_due()

    assert calls  # the pass really went through the slow admission
    assert runs_for(sqlite_engine, task) == []
    assert transfer.started() == 0
    row = debt(sqlite_engine, task)
    assert (row.status, row.attempts, row.wait_reason) == (due.DUE, 0, quiet_window.WAIT_REASON)

    window.now = z(2026, 11, 2, 8, 0, 5)
    transfer.release()
    await dispatcher.dispatch_due()
    await drain()
    assert len(runs_for(sqlite_engine, task)) == 1
    assert transfer.started() == 1


@pytest.mark.asyncio
async def test_an_rsync_row_after_a_slow_syncoid_admission_is_held_too(
    sqlite_engine, tmp_path, window, transfer, monkeypatch
):
    window.now = z(2026, 11, 2, 0, 59, 59)
    slow = make(sqlite_engine, tmp_path, "syncoid", window, index=0)
    later = make(sqlite_engine, tmp_path, "rsync", window, index=1)
    calls = _admit_that_crosses_into_the_window(monkeypatch, window)
    await scheduler._execute(slow)
    await scheduler._execute(later)
    await dispatcher.dispatch_due()

    assert calls
    for task in (slow, later):
        assert runs_for(sqlite_engine, task) == []
        row = debt(sqlite_engine, task)
        assert (row.status, row.attempts, row.wait_reason) == (due.DUE, 0, quiet_window.WAIT_REASON)
    assert transfer.started() == 0

    window.now = z(2026, 11, 2, 8, 0, 5)
    transfer.release()
    await dispatcher.dispatch_due()
    await drain()
    await dispatcher.dispatch_due()
    await drain()
    assert [len(runs_for(sqlite_engine, t)) for t in (slow, later)] == [1, 1]


@pytest.mark.asyncio
async def test_a_run_already_in_progress_when_the_window_opens_is_left_alone(
    sqlite_engine, tmp_path, window, transfer
):
    window.now = z(2026, 11, 2, 0, 59, 30)
    task = make(sqlite_engine, tmp_path, "rsync", window)
    await scheduler._execute(task)
    await until(lambda: transfer.started() == 1)
    window.now = z(2026, 11, 2, 1, 5, 0)  # the window opened under it
    await dispatcher.dispatch_due()
    await dispatcher.dispatch_due()
    assert [r.state for r in runs_for(sqlite_engine, task)] in ([RunState.pending], [RunState.running])
    transfer.release()
    await drain()
    assert [r.state for r in runs_for(sqlite_engine, task)] == [RunState.success]


@pytest.mark.parametrize("task_type", TASK_TYPES)
@pytest.mark.asyncio
async def test_manual_run_now_still_starts_inside_the_window(
    sqlite_engine, tmp_path, window, transfer, task_type
):
    task = make(sqlite_engine, tmp_path, task_type, window)
    admission = await runner.admit_run(task)
    assert admission.accepted
    runner.start_admitted_run(admission.accepted_run_id())
    transfer.release()
    await drain()
    assert [r.state for r in runs_for(sqlite_engine, task)] == [RunState.success]


# ------------------------------------------------------------ API and freshness


def task_out(engine, task_id):
    with Session(engine) as s:
        return tasks_api._to_out(s.get(Task, task_id), s)


@pytest.mark.asyncio
async def test_the_task_api_says_it_is_waiting_for_the_window_and_until_when(
    sqlite_engine, tmp_path, window, transfer
):
    task = make(sqlite_engine, tmp_path, "rsync", window)
    await scheduler._execute(task)
    out = task_out(sqlite_engine, task)
    assert out.wait_reason == "quiet_window"
    assert out.quiet_window_until == z(2026, 11, 2, 8, 0)
    assert out.queued is True

    window.now = z(2026, 11, 2, 8, 0, 5)  # window over, the pump has not run yet
    assert task_out(sqlite_engine, task).quiet_window_until is None

    other = make(sqlite_engine, tmp_path, "rsync", window, index=1)
    assert task_out(sqlite_engine, other).quiet_window_until is None  # owes nothing


@pytest.mark.asyncio
async def test_waiting_for_the_window_alone_is_not_unhealthy_before_the_normal_limit(
    sqlite_engine, tmp_path, window, transfer
):
    """The hold moves the deadline to window end + ordinary grace (N-175 follow-up):
    a held task is DELAYED up to it and STALE after it."""
    window.now = z(2026, 11, 2, 0, 30, 0)
    task = make(
        sqlite_engine, tmp_path, "rsync", window, cron="0 1 * * *",
        schedule_baseline_at=z(2026, 11, 1, 12, 0),
    )
    with Session(sqlite_engine) as s:
        s.add(Run(
            task_id=task, state=RunState.success, log_filename="old.log",
            started_at=z(2026, 11, 1, 1, 0), finished_at=z(2026, 11, 1, 1, 10),
        ))
        s.commit()
    window.now = z(2026, 11, 2, 1, 0, 20)
    await scheduler._execute(task)  # the 01:00 occurrence, inside the window
    assert len(runs_for(sqlite_engine, task)) == 1  # only the seeded success: nothing started
    assert debt(sqlite_engine, task).wait_reason == quiet_window.WAIT_REASON

    with Session(sqlite_engine) as s:
        held = freshness.project_task(s, s.get(Task, task), window.now)
    assert held.state == freshness.DELAYED
    assert held.kuma_status == freshness.KUMA_STATUS[freshness.DELAYED]
    assert held.deadline_at > window.now
    assert held.deadline_at == z(2026, 11, 2, 8, 0) + timedelta(seconds=freshness.grace_seconds(24 * 3600, (600,)))
    # Past the held deadline the task is stale.
    late_at = held.deadline_at + timedelta(seconds=1)
    with Session(sqlite_engine) as s:
        late = freshness.project_task(s, s.get(Task, task), late_at)
    assert late.state == freshness.STALE
    assert late.deadline_at == held.deadline_at


@pytest.mark.asyncio
async def test_a_run_started_after_the_window_keeps_the_held_deadline_while_it_runs(
    sqlite_engine, tmp_path, window, transfer
):
    """Rows the real dispatcher writes: held ('due' + quiet_window), then
    'dispatched' with an active run after the window. Delayed until window end +
    grace while running, stale after; success then renews last_success_at."""
    window.now = z(2026, 11, 2, 0, 30, 0)
    task = make(
        sqlite_engine, tmp_path, "rsync", window, cron="0 1 * * *",
        schedule_baseline_at=z(2026, 11, 1, 12, 0),
    )
    with Session(sqlite_engine) as s:
        s.add(Run(
            task_id=task, state=RunState.success, log_filename="old.log",
            started_at=z(2026, 11, 1, 1, 0), finished_at=z(2026, 11, 1, 1, 10),
        ))
        s.commit()
    window.now = z(2026, 11, 2, 1, 0, 20)
    await scheduler._execute(task)
    assert debt(sqlite_engine, task).wait_reason == quiet_window.WAIT_REASON

    window.now = z(2026, 11, 2, 8, 0, 5)  # the window (01:00-08:00) is over
    await dispatcher.dispatch_due()
    await until(lambda: transfer.started() == 1)
    row = debt(sqlite_engine, task)
    assert (row.status, row.wait_reason) == (due.DISPATCHED, None)
    grace = timedelta(seconds=freshness.grace_seconds(24 * 3600, (600,)))
    end = z(2026, 11, 2, 8, 0)
    for now in (z(2026, 11, 2, 8, 1), z(2026, 11, 2, 8, 10)):
        with Session(sqlite_engine) as s:
            running = freshness.project_task(s, s.get(Task, task), now)
        assert (running.state, running.reason) == (freshness.DELAYED, "running")
        assert running.deadline_at == end + grace
        assert running.last_success_at == z(2026, 11, 1, 1, 10)
    with Session(sqlite_engine) as s:
        late = freshness.project_task(s, s.get(Task, task), end + grace + timedelta(seconds=1))
    assert (late.state, late.reason, late.kuma_status) == (freshness.STALE, "running", "down")
    assert late.last_success_at == z(2026, 11, 1, 1, 10)

    transfer.release()
    await drain()
