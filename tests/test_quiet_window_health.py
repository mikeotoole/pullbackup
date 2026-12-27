# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Mike O'Toole
"""Quiet window health: only HELD work is excused, until it has had its chance.

The rule: an owed occurrence is window-held when a DUE ROW exists for it, the
task has a prior success, no attempt for it failed, it is not capacity-blocked,
and it was not already stale when the window opened. Its deadline is then
max(normal deadline, window end + the task's ordinary grace), while it waits
(due / wait_reason quiet_window) AND while it runs (dispatched + active run).

Rows are the ones the dispatcher really writes: waiting = due_status 'due' with
wait_reason 'quiet_window'; running = due_status 'dispatched', active run, no
wait_reason. The projection is pure (`freshness.project`); the zone is `$TZ`.
"""
from datetime import datetime, timedelta, timezone

import pytest
from pullbackup.services import freshness, quiet_window

from test_due_work import clock  # noqa: F401  (fixture; pins TZ=UTC)

UTC = timezone.utc
H = 3600
WINDOW = "01:00-09:00"

WAITING = dict(due_status="due", wait_reason="quiet_window")  # dispatcher: row held by the window
RUNNING = dict(due_status="dispatched", active_run=True)  # dispatcher: run created, wait_reason cleared


def at(*args):
    return datetime(*args, tzinfo=UTC)


def ok(started):
    return freshness.SuccessInfo(run_id=1, started_at=started, finished_at=started + timedelta(seconds=600))


def project(cron, now, *, success, **kw):
    return freshness.project(
        cron=cron, enabled=True, now=now, epoch_at=at(2026, 1, 1),
        last_success=success, success_durations=(600,), **kw,
    )


@pytest.fixture
def window(monkeypatch, clock):  # noqa: F811
    monkeypatch.setattr(quiet_window.settings, "quiet_window", WINDOW)


def minutes(start, end, step=5):
    now = start
    while now <= end:
        yield now
        now += timedelta(minutes=step)


def grace(cron):
    return timedelta(seconds=freshness.grace_seconds(H if cron.startswith("0 *") else 24 * H, (600,)))


# cron, last success, first owed occurrence
HOURLY = ("0 * * * *", at(2026, 11, 2, 0, 0), at(2026, 11, 2, 1, 0))
DAILY = ("0 3 * * *", at(2026, 11, 1, 3, 0), at(2026, 11, 2, 3, 0))  # inside the window
DAILY_AT_OPEN = ("30 0 * * *", at(2026, 11, 1, 0, 30), at(2026, 11, 2, 0, 30))  # held when the window opens
CASES = [HOURLY, DAILY, DAILY_AT_OPEN]
IDS = ["hourly", "daily-inside", "daily-held-at-open"]
END = at(2026, 11, 2, 9, 0)


@pytest.mark.parametrize("cron, success_at, first", CASES, ids=IDS)
def test_a_waiting_held_occurrence_is_not_stale_through_the_window_then_ordinary_grace_runs(
    window, cron, success_at, first
):
    for now in minutes(first, END):
        result = project(cron, now, success=ok(success_at), **WAITING)
        assert result.state == freshness.DELAYED, now
        assert result.kuma_status != "down", now
        assert result.last_success_at == success_at + timedelta(seconds=600)  # a hold never renews it
    deadline = END + grace(cron)
    assert project(cron, deadline, success=ok(success_at), **WAITING).state == freshness.DELAYED
    late = project(cron, deadline + timedelta(seconds=1), success=ok(success_at), **WAITING)
    assert (late.state, late.reason, late.kuma_status) == (freshness.STALE, "queued", "down")
    assert late.last_success_at == success_at + timedelta(seconds=600)


@pytest.mark.parametrize("cron, success_at, first", CASES, ids=IDS)
def test_a_run_still_running_after_the_window_is_delayed_until_window_end_plus_grace(
    window, cron, success_at, first
):
    for now in (at(2026, 11, 2, 9, 1), at(2026, 11, 2, 9, 10)):
        result = project(cron, now, success=ok(success_at), **RUNNING)
        assert (result.state, result.reason) == (freshness.DELAYED, "running"), now
        assert result.kuma_status != "down", now
    deadline = END + grace(cron)
    assert project(cron, deadline, success=ok(success_at), **RUNNING).state == freshness.DELAYED
    late = project(cron, deadline + timedelta(seconds=1), success=ok(success_at), **RUNNING)
    assert (late.state, late.reason, late.kuma_status) == (freshness.STALE, "running", "down")
    assert late.last_success_at == success_at + timedelta(seconds=600)


def test_a_success_after_the_window_is_fresh_and_renews_last_success(window):
    run = ok(at(2026, 11, 2, 9, 3))
    result = project(HOURLY[0], at(2026, 11, 2, 9, 20), success=run)
    assert result.state == freshness.FRESH
    assert result.last_success_at == run.finished_at


def test_no_due_row_inside_the_window_is_stale_missed_exactly_as_without_a_window(window, monkeypatch):
    # Hourly success 00:00, nothing owed on record at 05:00: reason 'missed', down.
    result = project(HOURLY[0], at(2026, 11, 2, 5, 0), success=ok(HOURLY[1]))
    assert (result.state, result.reason, result.kuma_status) == (freshness.STALE, "missed", "down")
    monkeypatch.setattr(quiet_window.settings, "quiet_window", "")
    assert result == project(HOURLY[0], at(2026, 11, 2, 5, 0), success=ok(HOURLY[1]))


def test_an_active_run_without_a_due_row_is_not_excused(window):
    result = project(HOURLY[0], at(2026, 11, 2, 5, 0), success=ok(HOURLY[1]), active_run=True)
    assert (result.state, result.kuma_status) == (freshness.STALE, "down")


def test_a_never_succeeded_held_row_is_stale(window):
    for row in (WAITING, RUNNING):
        result = freshness.project(
            cron=HOURLY[0], enabled=True, now=at(2026, 11, 2, 5, 0), epoch_at=at(2026, 11, 2, 0, 30),
            last_success=None, success_durations=(), **row,
        )
        assert (result.state, result.kuma_status) == (freshness.STALE, "down"), row


# Every other reason an owed occurrence can be late stays exactly as without a window:
# the same Freshness as the projection with the setting empty, and stale / down.
OTHER_REASONS = {
    "failed_then_retry": dict(attempts=1, due_status="retry"),
    "failed_then_requeued": dict(attempts=1, due_status="due", wait_reason="quiet_window"),
    "failed_then_running": dict(attempts=1, due_status="dispatched", active_run=True),
    "exhausted": dict(attempts=3, due_status="exhausted"),
    "blocked": dict(due_status="blocked"),
    "capacity_waiting": dict(due_status="due", wait_reason="destination_capacity"),
    "last_attempt_failed_row_due": dict(due_status="due", wait_reason="quiet_window",
                                        latest_attempt=("failed", at(2026, 11, 2, 1, 0))),
    "last_attempt_cancelled_row_due": dict(due_status="due", wait_reason="quiet_window",
                                           latest_attempt=("cancelled", at(2026, 11, 2, 1, 5))),
    "destination_missing": dict(destination_reason=freshness.DESTINATION_MISSING, **WAITING),
    "snapshot_too_old": dict(data_max_age=timedelta(hours=1), snapshot_at=at(2026, 11, 1, 0, 0), **WAITING),
    "snapshot_age_invalid": dict(data_age_invalid=True, **WAITING),
    "no_snapshot_success": dict(data_max_age=timedelta(hours=1), **WAITING),
}
OVERRIDES = {"destination_missing", "snapshot_too_old", "snapshot_age_invalid", "no_snapshot_success"}


@pytest.mark.parametrize("name", sorted(OTHER_REASONS))
def test_another_reason_stays_stale_and_down_and_equals_the_no_window_projection(window, monkeypatch, name):
    now = at(2026, 11, 2, 5, 0)
    result = project(HOURLY[0], now, success=ok(HOURLY[1]), **OTHER_REASONS[name])
    assert (result.state, result.kuma_status) == (freshness.STALE, "down"), name
    monkeypatch.setattr(quiet_window.settings, "quiet_window", "")
    without = project(HOURLY[0], now, success=ok(HOURLY[1]), **OTHER_REASONS[name])
    assert (without.state, without.kuma_status) == (freshness.STALE, "down"), name
    assert result.last_success_at == without.last_success_at
    if name in OVERRIDES:
        # The destination / snapshot verdict overrides the schedule one and is
        # applied whatever the hold says: stale / down either way (the carried
        # schedule fields differ, the verdict does not).
        return
    assert result == without, name


@pytest.mark.parametrize("row", [WAITING, RUNNING], ids=["waiting", "running"])
def test_an_occurrence_already_stale_when_the_window_opened_stays_stale(window, row):
    # Hourly owed 00:00 (deadline 00:40), window opens 01:00: already stale.
    result = project(HOURLY[0], at(2026, 11, 2, 3, 0), success=ok(at(2026, 11, 1, 23, 0)), **row)
    assert (result.state, result.kuma_status) == (freshness.STALE, "down")
    # Daily owed Nov 1 03:00 (a whole window earlier), last success two days ago.
    result = project(DAILY[0], at(2026, 11, 2, 5, 0), success=ok(at(2026, 10, 31, 3, 0)), **row)
    assert (result.state, result.kuma_status) == (freshness.STALE, "down")


@pytest.mark.parametrize("row", [WAITING, RUNNING], ids=["waiting", "running"])
def test_a_later_window_never_excuses_an_older_missed_occurrence(window, row):
    # Owed 01:00 Nov 2, still waiting on Nov 3 02:00 (inside the NEXT window): the
    # window it was held for ended Nov 2 09:00; its grace expired long ago.
    result = project(HOURLY[0], at(2026, 11, 3, 2, 0), success=ok(HOURLY[1]), **row)
    assert (result.state, result.kuma_status) == (freshness.STALE, "down")


def test_empty_setting_is_unchanged_for_held_row_shapes(monkeypatch, clock):  # noqa: F811
    monkeypatch.setattr(quiet_window.settings, "quiet_window", "")
    for row in (WAITING, RUNNING):
        result = project(HOURLY[0], at(2026, 11, 2, 5, 0), success=ok(HOURLY[1]), **row)
        assert result.state == freshness.STALE
        assert result.deadline_at == at(2026, 11, 2, 1, 0) + grace(HOURLY[0])
    assert freshness.kuma_expiry_seconds("0 * * * *") == H + 600 + H // 2 + H // 4 + H


def test_a_queue_allowance_still_applies_when_it_is_the_later_deadline(window):
    result = project(
        HOURLY[0], at(2026, 11, 2, 5, 0), success=ok(HOURLY[1]), **WAITING,
        queue_allowance_seconds=900, queue_allowance_for=at(2026, 11, 2, 1, 0),
    )
    assert result.queue_allowance_seconds > 0
    assert result.deadline_at == END + grace(HOURLY[0])  # window end + grace is later than first + grace + allowance


@pytest.mark.parametrize("row", [WAITING, RUNNING], ids=["waiting", "running"])
def test_dst_spring_forward_hold_ends_at_the_real_end(monkeypatch, clock, row):  # noqa: F811
    # Denver 01:00-09:00 on 2026-03-08: 01:00 MST = 08:00Z, end 09:00 MDT = 15:00Z (7h long).
    monkeypatch.setenv("TZ", "America/Denver")
    monkeypatch.setattr(quiet_window.settings, "quiet_window", WINDOW)
    success = ok(at(2026, 3, 8, 7, 0))
    g = grace(HOURLY[0])
    for now in minutes(at(2026, 3, 8, 8, 0), at(2026, 3, 8, 15, 0)):
        assert project(HOURLY[0], now, success=success, **row).state == freshness.DELAYED, now
    assert project(HOURLY[0], at(2026, 3, 8, 15, 0) + g, success=success, **row).state == freshness.DELAYED
    assert project(HOURLY[0], at(2026, 3, 8, 15, 0) + g + timedelta(seconds=1), success=success, **row).state == freshness.STALE


@pytest.mark.parametrize("row", [WAITING, RUNNING], ids=["waiting", "running"])
def test_dst_fall_back_hold_ends_at_the_real_end(monkeypatch, clock, row):  # noqa: F811
    # Denver 2026-11-01: 01:00 MDT = 07:00Z, end 09:00 MST = 16:00Z (9h long).
    monkeypatch.setenv("TZ", "America/Denver")
    monkeypatch.setattr(quiet_window.settings, "quiet_window", WINDOW)
    success = ok(at(2026, 11, 1, 6, 0))
    g = grace(HOURLY[0])
    for now in minutes(at(2026, 11, 1, 7, 0), at(2026, 11, 1, 16, 0)):
        assert project(HOURLY[0], now, success=success, **row).state == freshness.DELAYED, now
    assert project(HOURLY[0], at(2026, 11, 1, 16, 0) + g, success=success, **row).state == freshness.DELAYED
    assert project(HOURLY[0], at(2026, 11, 1, 16, 0) + g + timedelta(seconds=1), success=success, **row).state == freshness.STALE


@pytest.mark.parametrize("cron", ["0 * * * *", "0 3 * * *", "*/15 * * * *", "0 3 * * 0"])
def test_kuma_push_expiry_outlasts_the_longest_silence_the_window_causes(monkeypatch, clock, cron):  # noqa: F811
    monkeypatch.setattr(quiet_window.settings, "quiet_window", "")
    plain = freshness.kuma_expiry_seconds(cron)
    monkeypatch.setattr(quiet_window.settings, "quiet_window", WINDOW)
    assert freshness.kuma_expiry_seconds(cron) - plain == 9 * H  # nominal 8h + one DST hour
    monkeypatch.setattr(quiet_window.settings, "quiet_window", "22:00-06:00")  # wraps midnight
    assert freshness.kuma_expiry_seconds(cron) - plain == 9 * H


@pytest.mark.parametrize(
    "spec, instant, expected",
    [
        ("01:00-09:00", at(2026, 11, 2, 0, 30), (at(2026, 11, 2, 1, 0), at(2026, 11, 2, 9, 0))),  # next to open
        ("01:00-09:00", at(2026, 11, 2, 5, 0), (at(2026, 11, 2, 1, 0), at(2026, 11, 2, 9, 0))),  # open now
        ("01:00-09:00", at(2026, 11, 2, 9, 0), (at(2026, 11, 3, 1, 0), at(2026, 11, 3, 9, 0))),  # end is outside
        ("22:00-06:00", at(2026, 11, 2, 23, 0), (at(2026, 11, 2, 22, 0), at(2026, 11, 3, 6, 0))),  # wraps
        ("", at(2026, 11, 2, 5, 0), None),
    ],
)
def test_holding_window_is_the_earliest_window_ending_after_the_instant(monkeypatch, clock, spec, instant, expected):  # noqa: F811
    assert quiet_window.holding_window(instant, spec) == expected


# Fall-back, Denver 2026-11-01: 01:30 happens twice (07:30Z MDT, 08:30Z MST). The
# dispatcher holds until the LATEST end (`window_end`), so health must too.
@pytest.mark.parametrize("spec", ["00:00-01:30", "22:00-01:30"])
def test_holding_window_end_in_the_repeated_hour_is_the_latest_end_like_window_end(monkeypatch, clock, spec):  # noqa: F811
    monkeypatch.setenv("TZ", "America/Denver")
    monkeypatch.setattr(quiet_window.settings, "quiet_window", spec)
    held = quiet_window.holding_window(at(2026, 11, 1, 6, 0), spec)
    assert held[1] == at(2026, 11, 1, 8, 30)
    assert quiet_window.window_end(at(2026, 11, 1, 8, 20), spec) == held[1]


@pytest.mark.parametrize("row", [WAITING, RUNNING], ids=["waiting", "running"])
@pytest.mark.parametrize("spec", ["00:00-01:30", "22:00-01:30"])
def test_window_end_in_the_repeated_hour_holds_until_the_dispatcher_does(monkeypatch, clock, row, spec):  # noqa: F811
    monkeypatch.setenv("TZ", "America/Denver")
    monkeypatch.setattr(quiet_window.settings, "quiet_window", spec)
    success = ok(at(2026, 11, 1, 5, 0))
    g = grace(HOURLY[0])
    end = at(2026, 11, 1, 8, 30)
    for now in (at(2026, 11, 1, 8, 0), at(2026, 11, 1, 8, 20), end, end + g):
        result = project(HOURLY[0], now, success=success, **row)
        assert (result.state, result.kuma_status) != (freshness.STALE, "down"), now
    assert project(HOURLY[0], end + g + timedelta(seconds=1), success=success, **row).state == freshness.STALE


# The dispatcher marks EVERY undispatched row quiet_window inside the window, even
# one blocked on destination capacity, so the open circuit (capacity_cause) is the
# only signal: such a row is not excused and is stale exactly as without a window.
@pytest.mark.parametrize("cause", ["pool/ds", "pool"])
def test_capacity_blocked_row_labelled_quiet_window_is_not_excused(window, monkeypatch, cause):
    now = at(2026, 11, 2, 5, 0)
    result = project(HOURLY[0], now, success=ok(HOURLY[1]), capacity_cause=cause, **WAITING)
    assert (result.state, result.kuma_status) == (freshness.STALE, "down")
    monkeypatch.setattr(quiet_window.settings, "quiet_window", "")
    without = project(HOURLY[0], now, success=ok(HOURLY[1]), capacity_cause=cause, **WAITING)
    assert result.deadline_at == without.deadline_at
