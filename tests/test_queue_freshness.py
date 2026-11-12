# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Mike O'Toole
"""Bounded queue-aware freshness allowance (docs/freshness.md, "Queue allowance").

Incident shape (2026-11-11, read only): an hourly syncoid task became `stale`
10.5 minutes after its slot because a healthy longer same-source peer was
running. The contract: the dispatcher FREEZES one finite allowance per
obligation (`TaskDue.queue_grace_seconds`, for occurrence `queue_grace_for`)
the first time it holds the row for a legitimate wait; the one shared
projection adds it to the deadline. Observations never extend it.

Every clock is injected; nothing reads wall time.
"""
import asyncio
from datetime import timedelta, timezone, datetime

import pytest
from pullbackup import db
from pullbackup.api import tasks as tasks_api
from pullbackup.models import Run, RunState, Task, TaskDue
from pullbackup.services import dispatcher, due, freshness, kuma_sync
from sqlmodel import Session

from test_due_work import clock, make_source, make_task, sqlite_engine  # noqa: F401
from test_freshness import at, ok, project, H, D, denver, _add_run, _project  # noqa: F401

CRON_H = "0 * * * *"


def q(cron, now, allowance, for_at, *, status=due.DUE, durations=(60,), success=None, **kw):
    return project(
        cron, now,
        success=success or ok(at(2026, 6, 1, 8, 0, 5), 60),
        durations=durations, due_status=status,
        queue_allowance_seconds=allowance, queue_allowance_for=for_at, **kw,
    )


# ------------------------------------------------------------- pure contract


def test_allowance_moves_the_deadline_and_the_wait_is_delayed_inside_it_not_fresh():
    occ = at(2026, 6, 1, 10, 0)
    base = occ + timedelta(seconds=freshness.grace_seconds(H, (60,)))  # 10:11:30
    now = at(2026, 6, 1, 10, 20)
    assert now > base
    assert project(CRON_H, now, success=ok(at(2026, 6, 1, 9, 0, 5), 60), durations=(60,),
                   due_status=due.DUE).state == "stale"  # baseline: no allowance
    f = q(CRON_H, now, 900, occ, success=ok(at(2026, 6, 1, 9, 0, 5), 60))
    assert (f.state, f.reason, f.kuma_status) == ("delayed", "queued", None)
    assert f.deadline_at == base + timedelta(seconds=900)
    assert f.base_deadline_at == base and f.queue_allowance_seconds == 900
    assert f.within_queue_budget is True
    assert f.occurrence_at == occ


def test_same_wait_beyond_the_frozen_budget_is_stale_and_says_so():
    occ = at(2026, 6, 1, 10, 0)
    base = occ + timedelta(seconds=freshness.grace_seconds(H, (60,)))
    f = q(CRON_H, base + timedelta(seconds=901), 900, occ, success=ok(at(2026, 6, 1, 9, 0, 5), 60))
    assert (f.state, f.reason, f.kuma_status) == ("stale", "queued", "down")
    assert f.queue_allowance_seconds == 900 and f.within_queue_budget is False
    edge = q(CRON_H, base + timedelta(seconds=900), 900, occ, success=ok(at(2026, 6, 1, 9, 0, 5), 60))
    assert edge.state == "delayed"


def test_before_the_base_deadline_the_allowance_is_not_yet_being_spent():
    occ = at(2026, 6, 1, 10, 0)
    f = q(CRON_H, at(2026, 6, 1, 10, 5), 900, occ, success=ok(at(2026, 6, 1, 9, 0, 5), 60))
    assert f.state == "delayed" and f.within_queue_budget is False


@pytest.mark.parametrize("status", [due.RETRY, due.EXHAUSTED, due.BLOCKED, None, "bogus", ""])
def test_the_allowance_applies_only_to_a_queued_or_started_obligation(status):
    occ = at(2026, 6, 1, 10, 0)
    f = q(CRON_H, at(2026, 6, 1, 10, 30), 900, occ, status=status,
          success=ok(at(2026, 6, 1, 9, 0, 5), 60))
    assert f.state == "stale" and f.queue_allowance_seconds == 0 and f.within_queue_budget is False


@pytest.mark.parametrize("status", [due.DUE, due.DISPATCHED])
def test_a_started_run_keeps_the_same_frozen_deadline(status):
    occ = at(2026, 6, 1, 10, 0)
    f = q(CRON_H, at(2026, 6, 1, 10, 20), 900, occ, status=status,
          success=ok(at(2026, 6, 1, 9, 0, 5), 60))
    assert f.state == "delayed"
    assert f.deadline_at == occ + timedelta(seconds=freshness.grace_seconds(H, (60,)) + 900)


@pytest.mark.parametrize(
    "for_at",
    [None, at(2026, 6, 1, 9, 0), at(2026, 6, 1, 11, 0), at(2026, 6, 1, 10, 0, 30)],
)
def test_an_allowance_frozen_for_another_occurrence_is_ignored(for_at):
    f = q(CRON_H, at(2026, 6, 1, 10, 30), 900, for_at, success=ok(at(2026, 6, 1, 9, 0, 5), 60))
    assert f.state == "stale" and f.queue_allowance_seconds == 0


def test_the_hairs_breadth_early_tick_tolerance_still_matches_the_occurrence():
    occ = at(2026, 6, 1, 10, 0)
    f = q(CRON_H, at(2026, 6, 1, 10, 20), 900, occ - timedelta(seconds=1),
          success=ok(at(2026, 6, 1, 9, 0, 5), 60))
    assert f.state == "delayed"


@pytest.mark.parametrize("allowance", [0, -5, None])
def test_a_missing_zero_or_negative_allowance_changes_nothing(allowance):
    occ = at(2026, 6, 1, 10, 0)
    f = q(CRON_H, at(2026, 6, 1, 10, 30), allowance, occ, success=ok(at(2026, 6, 1, 9, 0, 5), 60))
    assert f.state == "stale" and f.queue_allowance_seconds == 0


def test_the_projection_never_changes_success_identity_or_earns_up_from_waiting():
    occ = at(2026, 6, 1, 10, 0)
    succ = ok(at(2026, 6, 1, 9, 0, 5), 60, run_id=77)
    for now in (at(2026, 6, 1, 10, 5), at(2026, 6, 1, 10, 20), at(2026, 6, 1, 11, 59)):
        f = q(CRON_H, now, 900, occ, success=succ)
        assert f.state != "fresh" and f.kuma_status != "up"
        assert f.last_success_run_id == 77
        assert f.last_success_started_at == at(2026, 6, 1, 9, 0, 5)


def test_a_qualifying_success_is_the_only_recovery():
    occ = at(2026, 6, 1, 10, 0)
    done = ok(at(2026, 6, 1, 10, 12), 60, run_id=78)
    f = q(CRON_H, at(2026, 6, 1, 10, 20), 900, occ, success=done)
    assert f.state == "fresh" and f.kuma_status == "up" and f.last_success_run_id == 78


def test_disabled_and_invalid_cron_win_over_any_allowance():
    occ = at(2026, 6, 1, 10, 0)
    assert q(CRON_H, at(2026, 6, 1, 10, 30), 900, occ, enabled=False).state == "disabled"
    f = q("garbage", at(2026, 6, 1, 10, 30), 900, occ)
    assert (f.state, f.reason) == ("stale", "invalid_schedule")
    nohist = project(CRON_H, at(2026, 6, 1, 10, 30), epoch=at(2026, 6, 1, 10, 25),
                     queue_allowance_seconds=900, queue_allowance_for=occ)
    assert nohist.state == "not_yet_due"


def test_never_succeeded_queued_gets_the_allowance_too_but_stays_finite():
    occ = at(2026, 6, 1, 10, 0)
    base = occ + timedelta(seconds=freshness.grace_seconds(H, ()))
    inside = project(CRON_H, base + timedelta(seconds=600), epoch=at(2026, 6, 1, 9, 0),
                     due_status=due.DUE, queue_allowance_seconds=900, queue_allowance_for=occ)
    assert inside.state == "delayed" and inside.reason == "queued"
    outside = project(CRON_H, base + timedelta(seconds=901), epoch=at(2026, 6, 1, 9, 0),
                      due_status=due.DUE, queue_allowance_seconds=900, queue_allowance_for=occ)
    assert outside.state == "stale"


# ------------------------------------------------------- allowance derivation

CYCLES = (60, 900, H, 6 * H, D, 7 * D, 30 * D)


@pytest.mark.parametrize("gap", CYCLES)
def test_cap_and_floor_are_per_cadence_and_the_total_grace_stays_below_a_cycle(gap):
    cap = freshness.queue_allowance_cap(gap)
    assert cap == min(gap * freshness.QUEUE_CAP_FRACTION, freshness.QUEUE_CAP_CEILING_SECONDS)
    # a blocker with absurd history is clamped to the cap; none/garbage grants nothing
    assert freshness.queue_allowance_seconds(gap, [[10 ** 9]]) == int(cap)
    assert freshness.queue_allowance_seconds(gap, []) == 0
    assert freshness.queue_allowance_seconds(gap, [[]]) == 0
    assert freshness.queue_allowance_seconds(gap, [[0, -3, None]]) == 0
    tiny = freshness.queue_allowance_seconds(gap, [[1]])
    assert tiny == int(min(freshness.QUEUE_FLOOR_SECONDS, cap))
    if gap >= H:
        worst = freshness.grace_seconds(gap, [10 ** 9]) + cap
        assert worst < gap


def test_blocker_waits_add_up_but_the_total_is_capped():
    assert freshness.queue_allowance_seconds(D, [[1200], [1200]]) == 3600  # 1.5 x 1200 each
    assert freshness.queue_allowance_seconds(D, [[10 * H], [10 * H]]) == freshness.QUEUE_CAP_CEILING_SECONDS


def test_kuma_backstop_covers_the_largest_possible_projection_deadline():
    for cron, gap in (("0 3 * * *", D), (CRON_H, H), ("0 3 * * 1", 7 * D)):
        worst = gap + freshness._slack(gap) + gap / 2 + freshness.queue_allowance_cap(gap)
        assert freshness.kuma_expiry_seconds(cron) >= worst + freshness.KUMA_DST_MARGIN_SECONDS


# ---------------------------------------------- DST: occurrence + allowance


def test_fall_back_daily_obligation_with_allowance_stays_bounded(denver):
    """01:30 Denver daily on the Nov 1 2026 fold: the allowance rides the real occurrence."""
    first = freshness.due.next_occurrence("30 1 * * *", at(2026, 11, 1, 6, 0))  # 00:00 MDT ...
    assert first is not None
    last = ok(first - timedelta(days=1) + timedelta(seconds=5), 60)
    base = first + timedelta(seconds=freshness.grace_seconds(D, (60,)))
    inside = project("30 1 * * *", base + timedelta(seconds=600), success=last, durations=(60,),
                     due_status=due.DUE, queue_allowance_seconds=3600, queue_allowance_for=first)
    beyond = project("30 1 * * *", base + timedelta(seconds=3601), success=last, durations=(60,),
                     due_status=due.DUE, queue_allowance_seconds=3600, queue_allowance_for=first)
    assert inside.state == "delayed" and beyond.state == "stale"


def test_spring_forward_hourly_obligation_with_allowance(denver):
    first = freshness.due.next_occurrence("30 2 * * *", at(2026, 3, 8, 8, 0))
    assert first is not None
    last = ok(first - timedelta(days=1) + timedelta(seconds=5), 60)
    base = first + timedelta(seconds=freshness.grace_seconds(D, (60,)))
    f = project("30 2 * * *", base + timedelta(seconds=10), success=last, durations=(60,),
                due_status=due.DUE, queue_allowance_seconds=3600, queue_allowance_for=first)
    assert f.state == "delayed" and f.occurrence_at == first


def test_a_missed_daily_and_weekly_debt_is_stale_within_the_documented_bound():
    """Worst case per cadence: slack + 1.5x/half-cycle allowance + queue cap < cycle."""
    for cron, gap, anchor in (("0 3 * * *", D, at(2026, 6, 2, 0, 0)), ("0 3 * * 1", 7 * D, at(2026, 6, 1, 0, 0))):
        occ = freshness.due.next_occurrence(cron, anchor)  # zone-aware, as the live trigger computes it
        allowance = freshness.queue_allowance_seconds(gap, [[10 ** 9]])
        worst = occ + timedelta(seconds=freshness.grace_seconds(gap, (10 ** 9,)) + allowance)
        last = ok(occ - timedelta(seconds=gap) + timedelta(seconds=5), 60)
        kw = dict(success=last, durations=(10 ** 9,), due_status=due.DUE,
                  queue_allowance_seconds=allowance, queue_allowance_for=occ)
        assert project(cron, worst, **kw).state == "delayed"
        assert project(cron, worst + timedelta(seconds=1), **kw).state == "stale"
        assert worst - occ < timedelta(seconds=gap)


# ------------------------------------------------ dispatcher freezing (DB)


def _setup(engine, tmp_path, clock, *, blocker_history=(1200,), cron=CRON_H):
    """Healthy longer peer RUNNING on the same source; a short hourly sibling owed."""
    clock.now = at(2026, 6, 1, 10, 0, 30)
    src = make_source(engine)
    peer = make_task(engine, tmp_path, src, 1, clock.now, cron="*/30 * * * *")
    sib = make_task(engine, tmp_path, src, 2, clock.now, cron=cron)
    for i, seconds in enumerate(blocker_history):
        _add_run(engine, peer, RunState.success, at(2026, 5, 31, 1 + i), seconds)
    _add_run(engine, sib, RunState.success, at(2026, 6, 1, 9, 0, 5), 60)
    _add_run(engine, peer, RunState.running, at(2026, 6, 1, 9, 55))
    for tid in (sib,):
        with Session(engine) as s:
            t = s.get(Task, tid)
            t.created_at = at(2026, 5, 1)
            t.schedule_baseline_at = at(2026, 6, 1, 9, 59)
            s.add(t)
            s.add(TaskDue(task_id=tid, due_at=at(2026, 6, 1, 10, 0), status=due.DUE))
            s.commit()
    return peer, sib


def _row(engine, tid):
    with Session(engine) as s:
        return s.get(TaskDue, tid)


def _dispatch():
    return asyncio.run(dispatcher.dispatch_due())


def test_a_source_busy_hold_freezes_one_finite_allowance_from_the_blockers_history(sqlite_engine, tmp_path, clock):
    peer, sib = _setup(sqlite_engine, tmp_path, clock)
    assert _dispatch() == []
    row = _row(sqlite_engine, sib)
    assert row.wait_reason == "source_busy"
    assert row.queue_grace_seconds == 900  # min(1.5 x 1200 = 1800, hourly cap 900)
    assert due.aware(row.queue_grace_for) == at(2026, 6, 1, 10, 0)


def test_incident_shape_short_hourly_sibling_is_delayed_inside_the_bound_then_stale_after(sqlite_engine, tmp_path, clock):
    peer, sib = _setup(sqlite_engine, tmp_path, clock)
    _dispatch()
    base = at(2026, 6, 1, 10, 0) + timedelta(seconds=freshness.grace_seconds(H, (60,)))
    clock.now = base + timedelta(seconds=300)  # past the OLD deadline, inside the budget
    f = _project(sqlite_engine, sib, clock.now)
    assert (f.state, f.reason, f.within_queue_budget) == ("delayed", "queued", True)
    assert f.last_success_started_at == at(2026, 6, 1, 9, 0, 5)
    clock.now = base + timedelta(seconds=901)
    f = _project(sqlite_engine, sib, clock.now)
    assert (f.state, f.reason, f.kuma_status) == ("stale", "queued", "down")


def test_repeated_dispatch_passes_ticks_and_restarts_cannot_extend_the_frozen_budget(sqlite_engine, tmp_path, clock):
    peer, sib = _setup(sqlite_engine, tmp_path, clock, blocker_history=(400,))
    _dispatch()
    first = _row(sqlite_engine, sib)
    assert first.queue_grace_seconds == 600
    deadline = _project(sqlite_engine, sib, clock.now).deadline_at
    for minutes in (5, 20, 40, 45):
        clock.now = clock.now + timedelta(minutes=minutes)
        # the blocker's history grows ever longer; a new tick coalesces into the same row
        _add_run(sqlite_engine, peer, RunState.success, at(2026, 5, 31, 20), 7200)
        with Session(sqlite_engine) as s:
            r = s.get(TaskDue, sib)
            r.newer_due_at = clock.now
            s.add(r)
            s.commit()
        _dispatch()
        row = _row(sqlite_engine, sib)
        assert row.queue_grace_seconds == first.queue_grace_seconds == 600
        assert due.aware(row.queue_grace_for) == due.aware(first.queue_grace_for)
        assert _project(sqlite_engine, sib, clock.now).deadline_at == deadline


def test_blocker_without_success_history_grants_nothing_so_congestion_is_not_indefinite(sqlite_engine, tmp_path, clock):
    peer, sib = _setup(sqlite_engine, tmp_path, clock, blocker_history=())
    _dispatch()
    row = _row(sqlite_engine, sib)
    assert row.queue_grace_seconds == 0
    f = _project(sqlite_engine, sib, at(2026, 6, 1, 10, 20))
    assert f.state == "stale" and f.queue_allowance_seconds == 0


def test_a_retry_attempt_never_earns_or_keeps_an_allowance(sqlite_engine, tmp_path, clock):
    peer, sib = _setup(sqlite_engine, tmp_path, clock)
    with Session(sqlite_engine) as s:
        r = s.get(TaskDue, sib)
        r.attempts = 1
        s.add(r)
        s.commit()
    _dispatch()
    assert _row(sqlite_engine, sib).queue_grace_for is None
    # and a frozen allowance is withdrawn once the row is a retry
    with Session(sqlite_engine) as s:
        r = s.get(TaskDue, sib)
        r.queue_grace_for, r.queue_grace_seconds = at(2026, 6, 1, 10, 0), 900
        r.status, r.retry_at = due.RETRY, at(2026, 6, 1, 12)
        s.add(r)
        s.commit()
    f = _project(sqlite_engine, sib, at(2026, 6, 1, 10, 20))
    assert f.state == "stale" and f.queue_allowance_seconds == 0


def test_an_allowance_frozen_for_an_older_occurrence_is_replaced_once_for_the_new_one(sqlite_engine, tmp_path, clock):
    peer, sib = _setup(sqlite_engine, tmp_path, clock)
    with Session(sqlite_engine) as s:
        r = s.get(TaskDue, sib)
        r.queue_grace_for, r.queue_grace_seconds = at(2026, 6, 1, 9, 0), 5
        s.add(r)
        s.commit()
    _dispatch()
    row = _row(sqlite_engine, sib)
    assert due.aware(row.queue_grace_for) == at(2026, 6, 1, 10, 0) and row.queue_grace_seconds == 900


def test_task_active_is_not_a_legitimate_queue_wait(sqlite_engine, tmp_path, clock):
    """The sibling's OWN previous run still active is a long run, not queueing."""
    peer, sib = _setup(sqlite_engine, tmp_path, clock)
    _add_run(sqlite_engine, sib, RunState.running, at(2026, 6, 1, 8, 30))
    _dispatch()
    assert _row(sqlite_engine, sib).queue_grace_for is None


def test_capacity_wait_is_predicted_from_the_shortest_active_run(sqlite_engine, tmp_path, clock, monkeypatch):
    from pullbackup.config import settings
    monkeypatch.setattr(settings, "max_concurrent_runs", 1)
    clock.now = at(2026, 6, 1, 10, 0, 30)
    s1, s2 = make_source(sqlite_engine, "one"), make_source(sqlite_engine, "two")
    a = make_task(sqlite_engine, tmp_path, s1, 1, clock.now, cron="*/30 * * * *")
    b = make_task(sqlite_engine, tmp_path, s2, 2, clock.now, cron=CRON_H)
    _add_run(sqlite_engine, a, RunState.success, at(2026, 5, 31, 1), 400)
    _add_run(sqlite_engine, a, RunState.running, at(2026, 6, 1, 9, 55))
    with Session(sqlite_engine) as s:
        t = s.get(Task, b)
        t.created_at, t.schedule_baseline_at = at(2026, 5, 1), at(2026, 6, 1, 9, 59)
        s.add(t)
        s.add(TaskDue(task_id=b, due_at=at(2026, 6, 1, 10, 0), status=due.DUE))
        s.commit()
    _dispatch()
    row = _row(sqlite_engine, b)
    assert row.wait_reason == "capacity" and row.queue_grace_seconds == 600  # 1.5 x 400


# ------------------------------------------- parity + schema


def test_api_and_kuma_see_the_identical_projection_including_the_queue_fields(sqlite_engine, tmp_path, clock):
    peer, sib = _setup(sqlite_engine, tmp_path, clock)
    _dispatch()
    clock.now = at(2026, 6, 1, 10, 20)
    with Session(sqlite_engine) as s:
        task = s.get(Task, sib)
        direct = freshness.project_task(s, task, now=clock.now)
        api = tasks_api._due_fields(s, task)["freshness"]
    assert api.model_dump() == direct.as_dict()
    assert api.queue_allowance_seconds == 900 and api.within_queue_budget is True
    assert api.base_deadline_at is not None
    assert direct.state == "delayed" and direct.kuma_status is None
    assert "delayed: queued" in kuma_sync.message_for(direct)


def test_init_db_adds_the_queue_grace_columns_to_an_existing_taskdue_table(tmp_path, monkeypatch):
    from sqlalchemy import create_engine

    engine = create_engine(f"sqlite:///{tmp_path / 'old.db'}")
    with engine.connect() as conn:
        conn.exec_driver_sql("CREATE TABLE task (id INTEGER PRIMARY KEY)")
        conn.exec_driver_sql(
            "CREATE TABLE taskdue (task_id INTEGER PRIMARY KEY, due_at DATETIME, status VARCHAR,"
            " wait_reason VARCHAR, attempts INTEGER, retry_at DATETIME, last_error VARCHAR,"
            " run_id INTEGER, newer_due_at DATETIME, updated_at DATETIME)"
        )
        conn.exec_driver_sql("INSERT INTO taskdue (task_id, due_at, status, attempts) VALUES (1, '2026-11-07', 'due', 0)")
        conn.commit()
    monkeypatch.setattr(db, "engine", engine)
    db._ensure_columns()
    with engine.connect() as conn:
        cols = {r[1] for r in conn.exec_driver_sql("PRAGMA table_info(taskdue)").fetchall()}
        assert {"queue_grace_seconds", "queue_grace_for"} <= cols
        assert conn.exec_driver_sql("SELECT queue_grace_seconds, queue_grace_for FROM taskdue").one() == (0, None)


def test_the_projection_re_caps_a_corrupt_oversized_persisted_allowance():
    occ = at(2026, 6, 1, 10, 0)
    f = q(CRON_H, at(2026, 6, 1, 20), 10 ** 7, occ, success=ok(at(2026, 6, 1, 9, 0, 5), 60))
    assert f.queue_allowance_seconds == int(freshness.queue_allowance_cap(H)) == 900
    assert f.state == "stale"


# ------------------------------------- review round: retry / same-pass / churn


def _no_start(monkeypatch):
    from pullbackup.services import runner
    monkeypatch.setattr(runner, "start_admitted_run", lambda run_id: None)


def _finish_peer_run(engine, peer):
    from sqlmodel import select
    with Session(engine) as s:
        for r in s.exec(select(Run).where(Run.task_id == peer, Run.state == RunState.running)).all():
            r.state, r.finished_at = RunState.success, r.started_at + timedelta(seconds=1200)
            s.add(r)
        s.commit()


def test_a_failed_attempt_never_gets_its_allowance_back_when_the_retry_is_dispatched(sqlite_engine, tmp_path, clock, monkeypatch):
    _no_start(monkeypatch)
    peer, sib = _setup(sqlite_engine, tmp_path, clock)
    _dispatch()
    assert _row(sqlite_engine, sib).queue_grace_seconds == 900
    _finish_peer_run(sqlite_engine, peer)
    clock.now = at(2026, 6, 1, 10, 1)
    assert len(_dispatch()) == 1  # sibling admitted
    with Session(sqlite_engine) as s:
        row = s.get(TaskDue, sib)
        run = s.get(Run, row.run_id)
        run.state, run.error_message, run.finished_at = RunState.failed, "boom", clock.now
        s.add(run)
        due.apply_run_outcome(s, row, run, clock.now)
        s.commit()
    row = _row(sqlite_engine, sib)
    assert row.status == due.RETRY and row.attempts == 1
    clock.now = due.aware(row.retry_at) + timedelta(seconds=1)
    _dispatch()
    row = _row(sqlite_engine, sib)
    assert row.status == due.DISPATCHED and row.attempts == 1
    base = at(2026, 6, 1, 10, 0) + timedelta(seconds=freshness.grace_seconds(H, (60,)))
    f = _project(sqlite_engine, sib, base + timedelta(seconds=1))
    assert (f.state, f.queue_allowance_seconds, f.within_queue_budget) == ("stale", 0, False)
    assert f.last_success_started_at == at(2026, 6, 1, 9, 0, 5)


def test_peers_admitted_earlier_in_the_same_pass_are_blockers_for_the_freezer(sqlite_engine, tmp_path, clock, monkeypatch):
    _no_start(monkeypatch)
    clock.now = at(2026, 6, 1, 10, 0, 30)
    src = make_source(sqlite_engine)
    peer = make_task(sqlite_engine, tmp_path, src, 1, clock.now, cron="*/30 * * * *")
    sib = make_task(sqlite_engine, tmp_path, src, 2, clock.now, cron=CRON_H)
    _add_run(sqlite_engine, peer, RunState.success, at(2026, 5, 31, 1), 1200)
    _add_run(sqlite_engine, sib, RunState.success, at(2026, 6, 1, 9, 0, 5), 60)
    with Session(sqlite_engine) as s:
        for tid, seq in ((peer, 0), (sib, 1)):
            t = s.get(Task, tid)
            t.created_at, t.schedule_baseline_at = at(2026, 5, 1), at(2026, 6, 1, 9, 59)
            s.add(t)
            s.add(TaskDue(task_id=tid, due_at=at(2026, 6, 1, 10, 0), status=due.DUE, queue_seq=seq))
        s.commit()
    started = _dispatch()
    assert len(started) == 1 and _row(sqlite_engine, peer).status == due.DISPATCHED
    row = _row(sqlite_engine, sib)
    assert row.wait_reason == "source_busy" and row.queue_grace_seconds == 900


@pytest.mark.parametrize("limit,same_source,expected", [(1, False, "capacity"), (2, False, "destination_busy")])
def test_same_pass_admissions_also_block_by_capacity_and_destination(sqlite_engine, tmp_path, clock, monkeypatch, limit, same_source, expected):
    from pullbackup.config import settings
    monkeypatch.setattr(settings, "max_concurrent_runs", limit)
    _no_start(monkeypatch)
    clock.now = at(2026, 6, 1, 10, 0, 30)
    s1, s2 = make_source(sqlite_engine, "one"), make_source(sqlite_engine, "two")
    dest = tmp_path / "shared"
    a = make_task(sqlite_engine, tmp_path, s1, 1, clock.now, cron="*/30 * * * *")
    b = make_task(sqlite_engine, tmp_path, s2, 2, clock.now, cron=CRON_H)
    _add_run(sqlite_engine, a, RunState.success, at(2026, 5, 31, 1), 400)
    _add_run(sqlite_engine, b, RunState.success, at(2026, 6, 1, 9, 0, 5), 60)
    with Session(sqlite_engine) as s:
        for tid, seq in ((a, 0), (b, 1)):
            t = s.get(Task, tid)
            t.created_at, t.schedule_baseline_at = at(2026, 5, 1), at(2026, 6, 1, 9, 59)
            if expected == "destination_busy":
                t.local_path = str(dest)
            s.add(t)
            s.add(TaskDue(task_id=tid, due_at=at(2026, 6, 1, 10, 0), status=due.DUE, queue_seq=seq))
        s.commit()
    _dispatch()
    row = _row(sqlite_engine, b)
    assert row.wait_reason == expected and row.queue_grace_seconds == 600  # 1.5 x 400


def test_a_blocker_that_is_itself_a_failed_retry_grants_no_allowance(sqlite_engine, tmp_path, clock):
    peer, sib = _setup(sqlite_engine, tmp_path, clock)
    with Session(sqlite_engine) as s:
        s.add(TaskDue(task_id=peer, due_at=at(2026, 6, 1, 9, 30), status=due.DISPATCHED, attempts=2))
        s.commit()
    _dispatch()
    row = _row(sqlite_engine, sib)
    assert row.wait_reason == "source_busy" and row.queue_grace_seconds == 0
