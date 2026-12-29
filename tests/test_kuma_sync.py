# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Mike O'Toole
"""What Kuma is told, how delivery failure is surfaced, reconciliation, and
API/Kuma projection parity. HTTP is stubbed; nothing here touches a network
or a real token (tokens are obvious fixtures).
"""
from datetime import datetime, timedelta, timezone

import asyncio
import time
import httpx
import pytest
from pullbackup.api import system as system_api
from pullbackup.api import tasks as tasks_api
from pullbackup.models import Run, RunState, Task, TaskDue, utcnow
from pullbackup.services import due, freshness, kuma_sync
from pullbackup.tools import kuma_reconcile
from sqlmodel import Session, select

from test_due_work import clock, make_source, make_task, sqlite_engine  # noqa: F401

UTC = timezone.utc
H = 3600
TOKEN = "fixture-token-not-a-secret"


def at(*a):
    return datetime(*a, tzinfo=UTC)


@pytest.fixture(autouse=True)
def env(clock, monkeypatch):
    # Depends on `clock` so this runs AFTER it: the clock fixture pins TZ=UTC.
    monkeypatch.setenv("TZ", "America/Denver")
    monkeypatch.setattr(kuma_sync, "_outcomes", {})
    s = kuma_sync.settings
    monkeypatch.setattr(s, "uptime_kuma_url", "http://kuma.invalid")
    monkeypatch.setattr(s, "uptime_kuma_username", "u")
    monkeypatch.setattr(s, "uptime_kuma_password", "p")


class Recorder:
    def __init__(self, ok=True):
        self.calls = []
        self.ok = ok

    async def __call__(self, token, status, msg=""):
        self.calls.append((token, status, msg))
        return kuma_sync.PushResult(self.ok, 1, None if self.ok else "ConnectError")


def add_task(engine, tmp_path, now, *, enabled=True, kuma=True, cron="0 3 * * *", source="source", **kw):
    src = make_source(engine, source)
    tid = make_task(engine, tmp_path, src, 0, now, cron=cron, enabled=enabled,
                    kuma_enabled=kuma, kuma_monitor_id=9 if kuma else None,
                    kuma_push_token=TOKEN if kuma else None, **kw)
    with Session(engine) as s:
        t = s.get(Task, tid)
        t.created_at = at(2026, 5, 1)
        s.add(t)
        s.commit()
    return tid


def add_run(engine, tid, state, started, seconds=H):
    with Session(engine) as s:
        done = state not in (RunState.pending, RunState.running)
        r = Run(task_id=tid, state=state, started_at=started,
                finished_at=started + timedelta(seconds=seconds) if done else None)
        s.add(r)
        s.commit()
        return r.id


LAST = at(2026, 6, 1, 9, 0, 30)
STALE_NOW = at(2026, 6, 3, 9) + timedelta(seconds=freshness.grace_seconds(86400, (H,)) + 60)


# ------------------------------------------------------------ what is pushed


@pytest.mark.asyncio
async def test_stale_pushes_down_and_repeated_sweeps_never_turn_it_up(sqlite_engine, tmp_path, clock):
    tid = add_task(sqlite_engine, tmp_path, STALE_NOW)
    add_run(sqlite_engine, tid, RunState.success, LAST)
    rec = Recorder()
    for _ in range(3):
        await kuma_sync.sweep(push=rec, now=STALE_NOW)
    assert [c[1] for c in rec.calls] == ["down", "down", "down"]
    assert all(TOKEN == c[0] for c in rec.calls)


@pytest.mark.asyncio
@pytest.mark.parametrize("latest", [RunState.failed, RunState.cancelled])
async def test_failed_or_cancelled_attempts_never_push_up_for_a_stale_backup(sqlite_engine, tmp_path, clock, latest):
    tid = add_task(sqlite_engine, tmp_path, STALE_NOW)
    add_run(sqlite_engine, tid, RunState.success, LAST)
    for i in range(4):
        add_run(sqlite_engine, tid, latest, at(2026, 6, 3, 9, 5 + i), seconds=60)
    with Session(sqlite_engine) as s:
        s.add(TaskDue(task_id=tid, due_at=at(2026, 6, 2, 9), status=due.RETRY, attempts=4))
        s.commit()
    rec = Recorder()
    out = await kuma_sync.sweep(push=rec, now=STALE_NOW)
    assert [c[1] for c in rec.calls] == ["down"]
    assert out[0].state == "stale"


@pytest.mark.asyncio
async def test_fresh_pushes_up_only_because_a_success_covers_the_occurrence(sqlite_engine, tmp_path, clock):
    tid = add_task(sqlite_engine, tmp_path, STALE_NOW)
    add_run(sqlite_engine, tid, RunState.success, at(2026, 6, 3, 9, 0, 30))
    rec = Recorder()
    await kuma_sync.sweep(push=rec, now=at(2026, 6, 3, 20))
    assert [c[1] for c in rec.calls] == ["up"]
    assert "run" in rec.calls[0][2] and TOKEN not in rec.calls[0][2]


@pytest.mark.asyncio
async def test_a_healthy_scheduler_alone_pushes_nothing(sqlite_engine, tmp_path, clock):
    """No history and not yet due: the sweep stays silent, it does not invent an up."""
    now = at(2026, 6, 1, 13)
    tid = add_task(sqlite_engine, tmp_path, now)
    with Session(sqlite_engine) as s:
        t = s.get(Task, tid)
        t.created_at = at(2026, 6, 1, 12)
        s.add(t)
        s.commit()
    rec = Recorder()
    out = await kuma_sync.sweep(push=rec, now=now)
    assert rec.calls == []
    assert (out[0].state, out[0].reason, out[0].pushed, out[0].ok) == ("not_yet_due", "no_history", False, True)


@pytest.mark.asyncio
@pytest.mark.parametrize("shape", ["disabled", "no_monitor", "kuma_off", "no_token"])
async def test_disabled_unmonitored_tasks_are_never_pushed(sqlite_engine, tmp_path, clock, shape):
    tid = add_task(
        sqlite_engine, tmp_path, STALE_NOW,
        enabled=shape != "disabled", kuma=shape != "kuma_off",
    )
    if shape == "no_token":
        with Session(sqlite_engine) as s:
            t = s.get(Task, tid)
            t.kuma_push_token = None
            s.add(t)
            s.commit()
    if shape == "no_monitor":
        with Session(sqlite_engine) as s:
            t = s.get(Task, tid)
            t.kuma_enabled = False
            s.add(t)
            s.commit()
    add_run(sqlite_engine, tid, RunState.success, LAST)
    rec = Recorder()
    await kuma_sync.sweep(push=rec, now=STALE_NOW)
    assert rec.calls == []


@pytest.mark.asyncio
async def test_notify_dispatch_pushes_the_projection_not_the_run_outcome(sqlite_engine, tmp_path, clock, monkeypatch):
    """A successful run whose success is somehow not covering still follows the projection."""
    from pullbackup.services import notify

    clock.now = STALE_NOW
    tid = add_task(sqlite_engine, tmp_path, STALE_NOW)
    add_run(sqlite_engine, tid, RunState.success, LAST)
    failed = add_run(sqlite_engine, tid, RunState.failed, at(2026, 6, 3, 9, 5), seconds=60)
    rec = Recorder()
    monkeypatch.setattr(kuma_sync, "push_heartbeat", rec)
    monkeypatch.setattr(notify, "engine", sqlite_engine)
    monkeypatch.setattr(due, "_now", lambda: STALE_NOW)
    await notify.dispatch(failed)
    assert [c[1] for c in rec.calls] == ["down"]


# --------------------------------------- notification outage and recovery


def make_client(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def _no_sleep(_):
    return None


@pytest.mark.asyncio
async def test_push_retries_a_bounded_number_of_times_then_reports_failure_without_the_token():
    seen = []

    def handler(request):
        seen.append(str(request.url))
        raise httpx.ConnectError(f"cannot reach {request.url}")  # message holds the token URL

    async with make_client(handler) as c:
        result = await kuma_sync.push_heartbeat(TOKEN, "down", "m", client=c, sleep=_no_sleep)
    assert (result.ok, result.attempts) == (False, kuma_sync.PUSH_ATTEMPTS)
    assert len(seen) == kuma_sync.PUSH_ATTEMPTS
    assert result.error == "ConnectError" and TOKEN not in result.error


@pytest.mark.asyncio
async def test_push_5xx_is_retried_and_recovers():
    codes = [503, 502, 200]

    def handler(request):
        return httpx.Response(codes.pop(0))

    async with make_client(handler) as c:
        result = await kuma_sync.push_heartbeat(TOKEN, "up", client=c, sleep=_no_sleep)
    assert (result.ok, result.attempts) == (True, 3)


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [400, 401, 403, 404])
async def test_push_refusal_4xx_is_not_retried_and_is_reported_with_the_status(code):
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(code)

    async with make_client(handler) as c:
        result = await kuma_sync.push_heartbeat(TOKEN, "down", client=c, sleep=_no_sleep)
    assert (result.ok, len(calls)) == (False, 1)
    assert result.error == f"HTTP {code}" and TOKEN not in result.error


@pytest.mark.asyncio
async def test_unconfigured_kuma_never_attempts_a_request():
    kuma_sync.settings.uptime_kuma_url = ""
    result = await kuma_sync.push_heartbeat(TOKEN, "up")
    assert (result.ok, result.attempts) == (False, 0)


@pytest.mark.asyncio
async def test_failed_delivery_stays_visible_then_recovers_on_a_later_sweep(sqlite_engine, tmp_path, clock):
    tid = add_task(sqlite_engine, tmp_path, STALE_NOW)
    add_run(sqlite_engine, tid, RunState.success, LAST)
    out = await kuma_sync.sweep(push=Recorder(ok=False), now=STALE_NOW)
    assert out[0].ok is False and out[0].pushed is True
    (failure,) = kuma_sync.failures()
    assert failure["task_id"] == tid and failure["kind"] == "push" and failure["error"] == "ConnectError"
    assert TOKEN not in repr(kuma_sync.failures())
    out = await kuma_sync.sweep(push=Recorder(ok=True), now=STALE_NOW)
    assert out[0].ok is True
    assert kuma_sync.failures() == []


@pytest.mark.asyncio
async def test_a_push_that_raises_is_a_failure_not_a_crash_or_a_success(sqlite_engine, tmp_path, clock):
    tid = add_task(sqlite_engine, tmp_path, STALE_NOW)
    add_run(sqlite_engine, tid, RunState.success, LAST)

    async def boom(token, status, msg=""):
        raise RuntimeError(f"secret url http://k/api/push/{token}")

    out = await kuma_sync.sweep(push=boom, now=STALE_NOW)
    assert out[0].ok is False and out[0].error == "RuntimeError"
    assert TOKEN not in repr(out) and TOKEN not in repr(kuma_sync.failures())


@pytest.mark.asyncio
async def test_one_task_failing_does_not_stop_the_others(sqlite_engine, tmp_path, clock):
    a = add_task(sqlite_engine, tmp_path, STALE_NOW)
    src = make_source(sqlite_engine, "other")
    b = make_task(sqlite_engine, tmp_path, src, 1, STALE_NOW, kuma_enabled=True, kuma_monitor_id=10, kuma_push_token="other-fixture")
    with Session(sqlite_engine) as s:
        t = s.get(Task, b)
        t.created_at = at(2026, 5, 1)
        s.add(t)
        s.commit()
    add_run(sqlite_engine, a, RunState.success, LAST)

    async def flaky(token, status, msg=""):
        if token == TOKEN:
            raise OSError("x")
        return kuma_sync.PushResult(True, 1)

    out = {o.task_id: o for o in await kuma_sync.sweep(push=flaky, now=STALE_NOW)}
    assert out[a].ok is False and out[b].ok is True


@pytest.mark.asyncio
async def test_monitor_configuration_failure_is_recorded_and_never_reported_as_sync(sqlite_engine, tmp_path, clock, monkeypatch):
    """_sync_kuma swallowed every failure into a log line; now it is on the operator API."""
    tid = add_task(sqlite_engine, tmp_path, STALE_NOW)

    class Refusing:
        async def update_interval(self, *_):
            raise RuntimeError("kuma editMonitor (interval) refused http://k/api/push/" + TOKEN)

        async def set_active(self, *_):
            raise AssertionError("must not run after a failed edit")

    monkeypatch.setattr(tasks_api.kuma, "client", lambda: Refusing())
    with Session(sqlite_engine) as s:
        t = s.get(Task, tid)
        await tasks_api._sync_kuma(t, s, prev_cron="0 4 * * *", prev_enabled=True)
    (f,) = kuma_sync.failures()
    assert (f["task_id"], f["kind"], f["error"]) == (tid, "configuration", "RuntimeError")
    assert TOKEN not in repr(f)
    # Recovery: a later successful sync clears it.

    class Working:
        async def update_interval(self, *_):
            return None

        async def set_active(self, *_):
            return None

    rec = Recorder()
    monkeypatch.setattr(tasks_api.kuma, "client", lambda: Working())
    monkeypatch.setattr(kuma_sync, "push_heartbeat", rec)
    with Session(sqlite_engine) as s:
        await tasks_api._sync_kuma(s.get(Task, tid), s, prev_cron="0 4 * * *", prev_enabled=True)
    assert kuma_sync.failures() == []


def test_the_scheduler_registers_the_freshness_sweep_as_its_own_job(sqlite_engine, monkeypatch):
    from pullbackup.services import scheduler

    monkeypatch.setattr(scheduler, "_scheduler", None)
    sched = scheduler.get_scheduler()
    monkeypatch.setattr(sched, "start", lambda *a, **k: None)
    scheduler.start()
    ids = {j.id for j in sched.get_jobs()}
    assert kuma_sync.SWEEP_JOB_ID in ids and scheduler.HEARTBEAT_JOB_ID in ids
    assert kuma_sync.SWEEP_JOB_ID != scheduler.HEARTBEAT_JOB_ID


# ------------------------------------------------- API / Kuma / system parity


@pytest.mark.asyncio
async def test_api_and_kuma_consume_exactly_the_same_projection(sqlite_engine, tmp_path, clock, monkeypatch):
    clock.now = STALE_NOW
    monkeypatch.setattr(due, "_now", lambda: STALE_NOW)
    tid = add_task(sqlite_engine, tmp_path, STALE_NOW)
    add_run(sqlite_engine, tid, RunState.success, LAST)
    add_run(sqlite_engine, tid, RunState.failed, at(2026, 6, 3, 9, 5), seconds=60)
    with Session(sqlite_engine) as s:
        s.add(TaskDue(task_id=tid, due_at=at(2026, 6, 2, 9), status=due.RETRY, attempts=1))
        s.commit()
        direct = freshness.project_task(s, s.get(Task, tid), now=STALE_NOW)
        out = tasks_api._to_out(s.get(Task, tid), s)
        listing = system_api.scheduler_health(s)
    rec = Recorder()
    (outcome,) = await kuma_sync.sweep(push=rec, now=STALE_NOW)
    assert out.freshness.model_dump() == direct.as_dict()
    assert out.last_success_at == direct.last_success_at
    assert (outcome.state, outcome.reason, outcome.status) == (direct.state, direct.reason, direct.kuma_status)
    assert rec.calls[0][1] == direct.kuma_status
    assert listing["stale_task_ids"] == [tid] and listing["stale_count"] == 1


@pytest.mark.asyncio
async def test_parity_holds_for_every_state_the_projection_can_emit(sqlite_engine, tmp_path, clock, monkeypatch):
    """One task per freshness state; API == direct projection == Kuma outcome."""
    scenarios = {
        freshness.FRESH: (at(2026, 6, 3, 20), True, [(RunState.success, at(2026, 6, 3, 9, 0, 30))], False),
        freshness.DELAYED: (at(2026, 6, 3, 9, 30), True, [(RunState.success, at(2026, 6, 2, 9, 0, 30))], False),
        freshness.STALE: (STALE_NOW, True, [(RunState.success, LAST)], False),
        freshness.NOT_YET_DUE: (at(2026, 6, 1, 13), True, [], True),
        freshness.DISABLED: (STALE_NOW, False, [(RunState.success, LAST)], False),
    }
    assert set(scenarios) == set(freshness.STATES)
    for state, (now, enabled, runs, fresh_epoch) in scenarios.items():
        monkeypatch.setattr(due, "_now", lambda now=now: now)
        tid = add_task(sqlite_engine, tmp_path, now, enabled=enabled, source=f"src-{state}")
        for st, started in runs:
            add_run(sqlite_engine, tid, st, started)
        if fresh_epoch:
            with Session(sqlite_engine) as s:
                t = s.get(Task, tid)
                t.created_at = at(2026, 6, 1, 12)
                s.add(t)
                s.commit()
        with Session(sqlite_engine) as s:
            direct = freshness.project_task(s, s.get(Task, tid), now=now)
            api = tasks_api._to_out(s.get(Task, tid), s).freshness
        assert direct.state == state, state
        assert api.model_dump() == direct.as_dict()
        outcome = await kuma_sync.sync_task(tid, push=Recorder(), now=now)
        assert (outcome.state, outcome.status) == (direct.state, direct.kuma_status)
        # (runs are left in place; each scenario owns its own task)


# ------------------------------------------------------- reconciliation tool


class FakeKuma:
    def __init__(self, monitors, fail_edit=0, fail_get=()):
        self.monitors = monitors
        self.calls = []
        self.fail_edit = fail_edit
        self.fail_get = set(fail_get)

    async def get_monitor(self, monitor_id):
        self.calls.append(("get", monitor_id))
        if monitor_id in self.fail_get:
            raise ConnectionError("down http://k/" + TOKEN)
        return dict(self.monitors[monitor_id])

    async def update_interval(self, monitor_id, interval):
        self.calls.append(("edit", monitor_id, interval))
        if self.fail_edit:
            self.fail_edit -= 1
            raise RuntimeError("refused http://k/" + TOKEN)
        self.monitors[monitor_id]["interval"] = interval


def seed_monitored(engine, tmp_path, n=2):
    ids = []
    for i in range(n):
        src = make_source(engine, f"s{i}")
        ids.append(make_task(engine, tmp_path, src, i, STALE_NOW, cron="0 3 * * *",
                             kuma_enabled=True, kuma_monitor_id=100 + i, kuma_push_token=f"fixture-{i}"))
    return ids


@pytest.mark.asyncio
async def test_dry_run_reports_and_never_mutates(sqlite_engine, tmp_path, clock):
    seed_monitored(sqlite_engine, tmp_path)
    fake = FakeKuma({100: {"interval": 86400, "active": True}, 101: {"interval": 86400, "active": False}})
    with Session(sqlite_engine) as s:
        report = await kuma_reconcile.plan(s, fake)
    assert not report.applied and report.ok
    assert [i.action for i in report.items] == ["update", "update"]
    assert all(c[0] == "get" for c in fake.calls)
    assert report.items[1].monitor_active is False
    assert TOKEN not in report.to_json() and "fixture-" not in report.to_json()


@pytest.mark.asyncio
async def test_apply_changes_only_the_interval_and_never_resumes_a_paused_monitor(sqlite_engine, tmp_path, clock):
    seed_monitored(sqlite_engine, tmp_path)
    want = freshness.kuma_expiry_seconds("0 3 * * *")
    fake = FakeKuma({100: {"interval": 86400, "active": True}, 101: {"interval": 86400, "active": False}})
    with Session(sqlite_engine) as s:
        report = await kuma_reconcile.apply(s, fake, sleep=_no_sleep)
    assert report.applied and report.ok
    assert fake.monitors[100]["interval"] == want and fake.monitors[101]["interval"] == want
    assert {c[0] for c in fake.calls} == {"get", "edit"}  # no pause/resume/delete/add exists on the API at all
    assert fake.monitors[101]["active"] is False
    # idempotent: a second run finds nothing to do
    with Session(sqlite_engine) as s:
        again = await kuma_reconcile.plan(s, fake)
    assert [i.action for i in again.items] == ["ok", "ok"]


@pytest.mark.asyncio
async def test_reconcile_failure_is_bounded_reported_and_not_success(sqlite_engine, tmp_path, clock):
    seed_monitored(sqlite_engine, tmp_path, n=1)
    fake = FakeKuma({100: {"interval": 86400}}, fail_edit=99)
    with Session(sqlite_engine) as s:
        report = await kuma_reconcile.apply(s, fake, sleep=_no_sleep)
    assert not report.ok
    (item,) = report.items
    assert (item.action, item.attempts, item.error) == ("failed", kuma_reconcile.RETRY_ATTEMPTS, "RuntimeError")
    assert sum(1 for c in fake.calls if c[0] == "edit") == kuma_reconcile.RETRY_ATTEMPTS
    assert "fixture-" not in report.to_json() and TOKEN not in report.to_json()


@pytest.mark.asyncio
async def test_reconcile_recovers_after_a_transient_refusal_and_get_failure_is_reported(sqlite_engine, tmp_path, clock):
    seed_monitored(sqlite_engine, tmp_path)
    fake = FakeKuma({100: {"interval": 86400}, 101: {"interval": 86400}}, fail_edit=1, fail_get={101})
    with Session(sqlite_engine) as s:
        report = await kuma_reconcile.apply(s, fake, sleep=_no_sleep)
    by = {i.monitor_id: i for i in report.items}
    assert by[100].action == "updated" and by[100].attempts == 2
    assert by[101].action == "failed" and by[101].error == "ConnectionError"
    assert not report.ok


@pytest.mark.asyncio
async def test_reconcile_ignores_unlinked_and_disabled_kuma_tasks(sqlite_engine, tmp_path, clock):
    src = make_source(sqlite_engine)
    make_task(sqlite_engine, tmp_path, src, 0, STALE_NOW, kuma_enabled=True, kuma_monitor_id=None)
    make_task(sqlite_engine, tmp_path, src, 1, STALE_NOW, kuma_enabled=False, kuma_monitor_id=5)
    fake = FakeKuma({})
    with Session(sqlite_engine) as s:
        report = await kuma_reconcile.plan(s, fake)
    assert report.items == [] and fake.calls == []


def test_reconcile_main_refuses_without_kuma_configuration(monkeypatch, capsys):
    monkeypatch.setattr(kuma_sync.settings, "uptime_kuma_url", "")
    assert kuma_reconcile.main([]) == 2


# ------------------------------------------- monitor lifecycle on the edit path


class Boom:
    """A client whose every method fails the test if it is called."""

    def __getattr__(self, name):
        async def _never(*_a, **_k):
            raise AssertionError(f"unexpected kuma call: {name}")
        return _never


@pytest.mark.asyncio
async def test_a_noop_edit_does_not_clear_an_unrepaired_configuration_failure(sqlite_engine, tmp_path, clock, monkeypatch):
    tid = add_task(sqlite_engine, tmp_path, STALE_NOW)

    class Refusing:
        async def update_interval(self, *_):
            raise RuntimeError("refused")

    monkeypatch.setattr(tasks_api.kuma, "client", lambda: Refusing())
    with Session(sqlite_engine) as s:
        await tasks_api._sync_kuma(s.get(Task, tid), s, prev_cron="0 4 * * *", prev_enabled=True)
    assert [(f["task_id"], f["kind"]) for f in kuma_sync.failures()] == [(tid, "configuration")]

    monkeypatch.setattr(tasks_api.kuma, "client", lambda: Boom())
    monkeypatch.setattr(kuma_sync, "push_heartbeat", Recorder())
    with Session(sqlite_engine) as s:  # a rename: cron and enabled unchanged
        t = s.get(Task, tid)
        await tasks_api._sync_kuma(t, s, prev_cron=t.cron, prev_enabled=t.enabled)
    assert [(f["task_id"], f["kind"]) for f in kuma_sync.failures()] == [(tid, "configuration")]


@pytest.mark.asyncio
async def test_a_cron_only_edit_never_resumes_or_pauses_the_monitor(sqlite_engine, tmp_path, clock, monkeypatch):
    tid = add_task(sqlite_engine, tmp_path, STALE_NOW)  # task enabled; operator paused monitor in Kuma
    calls = []

    class Paused:
        async def update_interval(self, mid, interval):
            calls.append(("interval", mid))

        async def set_active(self, mid, active):
            calls.append(("active", mid, active))

    monkeypatch.setattr(tasks_api.kuma, "client", lambda: Paused())
    monkeypatch.setattr(kuma_sync, "push_heartbeat", Recorder())
    with Session(sqlite_engine) as s:
        await tasks_api._sync_kuma(s.get(Task, tid), s, prev_cron="0 4 * * *", prev_enabled=True)
    assert calls == [("interval", 9)]
    # An actual enabled-flag transition is the documented intent change.
    with Session(sqlite_engine) as s:
        await tasks_api._sync_kuma(s.get(Task, tid), s, prev_cron="0 3 * * *", prev_enabled=False)
    assert ("active", 9, True) in calls


@pytest.mark.asyncio
@pytest.mark.parametrize("op,event", [("resume", "resumeMonitor"), ("pause", "pauseMonitor"), ("delete", "deleteMonitor")])
async def test_refused_monitor_acks_raise_and_are_never_sync_success(sqlite_engine, tmp_path, clock, monkeypatch, op, event):
    from pullbackup.services import kuma as kuma_mod

    seen = []

    async def refuse(self, ev, *a, **k):
        seen.append(ev)
        return {"ok": False, "msg": "no"}

    monkeypatch.setattr(kuma_mod.KumaClient, "_call", refuse)
    c = kuma_mod.KumaClient()
    with pytest.raises(RuntimeError):
        if op == "delete":
            await c.delete(9)
        else:
            await c.set_active(9, op == "resume")
    assert seen == [event]

    # And through the sync path: refusal is recorded, identity is kept.
    monkeypatch.setattr(tasks_api.kuma, "client", lambda: c)
    tid = add_task(sqlite_engine, tmp_path, STALE_NOW, kuma=True)
    with Session(sqlite_engine) as s:
        t = s.get(Task, tid)
        if op == "delete":
            t.kuma_enabled = False
            await tasks_api._sync_kuma(t, s)
        else:
            t.enabled = op == "resume"
            await tasks_api._sync_kuma(t, s, prev_cron=t.cron, prev_enabled=not t.enabled)
    assert [(f["task_id"], f["kind"]) for f in kuma_sync.failures()] == [(tid, "configuration")]
    with Session(sqlite_engine) as s:
        t = s.get(Task, tid)
        assert t.kuma_monitor_id == 9 and t.kuma_push_token == TOKEN


class Scripted:
    """Stub monitor client: methods named in `refuse` raise; every call is logged."""

    def __init__(self, refuse=()):
        self.refuse = set(refuse)
        self.calls = []

    async def update_interval(self, mid, interval):
        self.calls.append(("interval", mid))
        if "interval" in self.refuse:
            raise RuntimeError("refused")

    async def set_active(self, mid, active):
        self.calls.append(("active", mid, active))
        if "active" in self.refuse:
            raise RuntimeError("refused")


def _fail_kinds():
    return [(f["task_id"], f["kind"]) for f in kuma_sync.failures()]


# (operation that is refused first, enabled flag before/after the first edit)
PENDING_ROWS = [
    pytest.param("active", True, False, id="refused-pause-on-disable"),
    pytest.param("active", False, True, id="refused-resume-on-enable"),
    pytest.param("interval", True, True, id="refused-interval-edit"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("failing,prev_enabled,now_enabled", PENDING_ROWS)
async def test_a_failed_operation_is_retried_and_only_its_success_clears_the_failure(
        sqlite_engine, tmp_path, clock, monkeypatch, failing, prev_enabled, now_enabled):
    tid = add_task(sqlite_engine, tmp_path, STALE_NOW, enabled=now_enabled)
    first = Scripted(refuse={failing})
    monkeypatch.setattr(tasks_api.kuma, "client", lambda: first)
    monkeypatch.setattr(kuma_sync, "push_heartbeat", Recorder())
    with Session(sqlite_engine) as s:
        await tasks_api._sync_kuma(s.get(Task, tid), s, prev_cron="0 4 * * *", prev_enabled=prev_enabled)
    assert _fail_kinds() == [(tid, "configuration")]

    # A later cron-only edit (enabled unchanged) while the SAME op is still refused: failure persists.
    still = Scripted(refuse={failing})
    monkeypatch.setattr(tasks_api.kuma, "client", lambda: still)
    with Session(sqlite_engine) as s:
        t = s.get(Task, tid)
        await tasks_api._sync_kuma(t, s, prev_cron="0 5 * * *", prev_enabled=t.enabled)
    assert _fail_kinds() == [(tid, "configuration")]

    # Once the monitor accepts it, the owed operation is re-attempted with the
    # CURRENT desired state, and only then does the failure clear.
    ok = Scripted()
    monkeypatch.setattr(tasks_api.kuma, "client", lambda: ok)
    with Session(sqlite_engine) as s:
        t = s.get(Task, tid)
        await tasks_api._sync_kuma(t, s, prev_cron="0 6 * * *", prev_enabled=t.enabled)
    expected = ("active", 9, now_enabled) if failing == "active" else ("interval", 9)
    assert expected in ok.calls
    assert _fail_kinds() == []


@pytest.mark.asyncio
async def test_an_unrelated_successful_edit_does_not_clear_a_refused_interval(sqlite_engine, tmp_path, clock, monkeypatch):
    tid = add_task(sqlite_engine, tmp_path, STALE_NOW)
    monkeypatch.setattr(kuma_sync, "push_heartbeat", Recorder())
    monkeypatch.setattr(tasks_api.kuma, "client", lambda: Scripted(refuse={"interval"}))
    with Session(sqlite_engine) as s:
        await tasks_api._sync_kuma(s.get(Task, tid), s, prev_cron="0 4 * * *", prev_enabled=True)
    # Pause transition succeeds on set_active but interval is STILL refused.
    mixed = Scripted(refuse={"interval"})
    monkeypatch.setattr(tasks_api.kuma, "client", lambda: mixed)
    with Session(sqlite_engine) as s:
        t = s.get(Task, tid)
        t.enabled = False
        await tasks_api._sync_kuma(t, s, prev_cron=t.cron, prev_enabled=True)
    assert _fail_kinds() == [(tid, "configuration")]


# ---- owed operations are durable, retried by themselves, paced -------------

def _owed_rows(engine):
    from pullbackup.models import KumaOwed

    with Session(engine) as s:
        return {r.task_id: r for r in s.exec(select(KumaOwed)).all()}


async def _first_failure(engine, tmp_path, monkeypatch, *, enabled, failing, prev_enabled):
    tid = add_task(engine, tmp_path, STALE_NOW, enabled=enabled)
    monkeypatch.setattr(kuma_sync, "push_heartbeat", Recorder())
    monkeypatch.setattr(tasks_api.kuma, "client", lambda: Scripted(refuse={failing}))
    with Session(engine) as s:
        await tasks_api._sync_kuma(s.get(Task, tid), s, prev_cron="0 4 * * *", prev_enabled=prev_enabled)
    return tid


@pytest.mark.asyncio
async def test_owed_operations_are_persisted_so_a_restart_keeps_them(sqlite_engine, tmp_path, clock, monkeypatch):
    tid = await _first_failure(sqlite_engine, tmp_path, monkeypatch, enabled=True, failing="active", prev_enabled=False)
    # "Restart": no module state is consulted, only the database file.
    from sqlmodel import create_engine
    reopened = create_engine(f"sqlite:///{tmp_path / 'pullbackup.db'}")
    row = _owed_rows(reopened)[tid]
    assert row.ops == "active" and row.error == "RuntimeError"
    assert [(f["task_id"], f["kind"]) for f in kuma_sync.failures()] == [(tid, "configuration")]
    assert kuma_sync.pending_ops(tid) == ("active",)


RETRY_ROWS = [
    pytest.param(True, False, True, id="failed-re-enable-ends-active"),
    pytest.param(False, True, False, id="disabled-task-stays-paused"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled,prev_enabled,want_active", RETRY_ROWS)
async def test_retry_owed_finishes_the_operation_without_a_task_edit(
        sqlite_engine, tmp_path, clock, monkeypatch, enabled, prev_enabled, want_active):
    tid = await _first_failure(sqlite_engine, tmp_path, monkeypatch, enabled=enabled, failing="active", prev_enabled=prev_enabled)
    ok = Scripted()
    monkeypatch.setattr(tasks_api.kuma, "client", lambda: ok)
    t0 = utcnow()
    # Inside the backoff nothing is attempted and the failure stays visible.
    assert await kuma_sync.retry_owed(now=t0) == []
    assert _fail_kinds() == [(tid, "configuration")]
    later = t0 + timedelta(seconds=kuma_sync.retry_delay_seconds(1) + 1)
    assert await kuma_sync.retry_owed(now=later) == [tid]
    assert [c for c in ok.calls if c[0] == "active"] == [("active", 9, want_active)]
    assert _fail_kinds() == [] and _owed_rows(sqlite_engine) == {}


@pytest.mark.asyncio
async def test_retry_owed_backs_off_and_keeps_the_failure_while_it_is_refused(sqlite_engine, tmp_path, clock, monkeypatch):
    tid = await _first_failure(sqlite_engine, tmp_path, monkeypatch, enabled=True, failing="active", prev_enabled=False)
    monkeypatch.setattr(tasks_api.kuma, "client", lambda: Scripted(refuse={"active"}))
    now = utcnow() + timedelta(hours=1)
    delays = []
    for _ in range(4):
        assert await kuma_sync.retry_owed(now=now) == [tid]
        row = _owed_rows(sqlite_engine)[tid]
        delays.append((kuma_sync._aware(row.next_attempt_at) - now).total_seconds())
        assert _fail_kinds() == [(tid, "configuration")]
        now += timedelta(seconds=delays[-1] + 1)
    assert delays == sorted(delays) and len(set(delays)) == 4 and delays[-1] <= kuma_sync.RETRY_MAX_SECONDS
    assert kuma_sync.retry_delay_seconds(50) == kuma_sync.RETRY_MAX_SECONDS


@pytest.mark.asyncio
async def test_retry_owed_runs_one_task_at_a_time_and_survives_one_failing(sqlite_engine, tmp_path, clock, monkeypatch):
    a = await _first_failure(sqlite_engine, tmp_path, monkeypatch, enabled=True, failing="active", prev_enabled=False)
    b = add_task(sqlite_engine, tmp_path, STALE_NOW, source="other")
    kuma_sync.record_sync_failure(b, RuntimeError("x"), ("active",))
    in_flight, peak = [], []

    class Slow(Scripted):
        async def set_active(self, mid, active):
            in_flight.append(1)
            peak.append(len(in_flight))
            await asyncio.sleep(0.01)
            in_flight.pop()
            return await super().set_active(mid, active)

    monkeypatch.setattr(tasks_api.kuma, "client", lambda: Slow())
    done = await kuma_sync.retry_owed(now=utcnow() + timedelta(hours=1))
    assert sorted(done) == sorted([a, b]) and max(peak) == 1
    assert _fail_kinds() == []


@pytest.mark.asyncio
async def test_a_row_that_owes_nothing_is_dropped_not_carried_forever(sqlite_engine, tmp_path, clock, monkeypatch):
    tid = add_task(sqlite_engine, tmp_path, STALE_NOW, kuma=False)
    kuma_sync.record_sync_failure(tid, RuntimeError("x"), ())
    gone = 9999
    kuma_sync.record_sync_failure(gone, RuntimeError("x"), ("active",))
    monkeypatch.setattr(tasks_api.kuma, "client", lambda: Scripted())
    await kuma_sync.retry_owed(now=utcnow() + timedelta(hours=1))
    assert _owed_rows(sqlite_engine) == {}


@pytest.mark.asyncio
async def test_retry_owed_does_nothing_while_kuma_is_not_configured(sqlite_engine, tmp_path, clock, monkeypatch):
    tid = await _first_failure(sqlite_engine, tmp_path, monkeypatch, enabled=True, failing="active", prev_enabled=False)
    monkeypatch.setattr(tasks_api.kuma, "client", lambda: None)
    assert await kuma_sync.retry_owed(now=utcnow() + timedelta(hours=1)) == []
    assert tid in _owed_rows(sqlite_engine)


@pytest.mark.asyncio
async def test_kuma_calls_are_serialised_and_paced(monkeypatch):
    from pullbackup.services import kuma as kuma_mod

    monkeypatch.setattr(kuma_mod, "_gate", {})
    monkeypatch.setattr(kuma_mod, "LOGIN_MIN_GAP_SECONDS", 0.05)
    starts, active, peak = [], [], []

    async def fake(self, event, *args, timeout=10.0):
        starts.append(time.monotonic())
        active.append(1)
        peak.append(len(active))
        await asyncio.sleep(0.01)
        active.pop()
        return {"ok": True}

    monkeypatch.setattr(kuma_mod.KumaClient, "_call_unpaced", fake)
    c = kuma_mod.KumaClient()
    await asyncio.gather(*[c._call("x") for _ in range(5)])
    assert max(peak) == 1 and len(starts) == 5
    assert all(b - a >= 0.045 for a, b in zip(starts, starts[1:]))


def test_the_scheduler_registers_the_owed_retry_as_its_own_job(sqlite_engine, monkeypatch):
    from pullbackup.services import scheduler

    monkeypatch.setattr(scheduler, "_scheduler", None)
    sched = scheduler.get_scheduler()
    monkeypatch.setattr(sched, "start", lambda *a, **k: None)
    scheduler.start()
    job = sched.get_job(kuma_sync.RETRY_JOB_ID)
    assert job is not None and job.func == kuma_sync.retry_job


# ---- review round: retry vs save race, refused delete, disabled create ------

class Creating:
    """Monitor client that mints a new monitor id per create and logs every call."""

    def __init__(self, delay=0.0, refuse=()):
        self.calls, self.delay, self.refuse, self.next_id = [], delay, set(refuse), 100

    async def create_push_monitor(self, name, interval, on_added=None):
        self.calls.append(("create",))
        if "create" in self.refuse:
            raise RuntimeError("refused")
        await asyncio.sleep(self.delay)
        self.next_id += 1
        if on_added is not None:
            on_added(self.next_id)
        return self.next_id, f"tok-{self.next_id}"

    async def update_interval(self, mid, interval):
        self.calls.append(("interval", mid))

    async def set_active(self, mid, active):
        self.calls.append(("active", mid, active))
        if "active" in self.refuse:
            raise RuntimeError("refused")

    async def delete(self, mid):
        self.calls.append(("delete", mid))
        if "delete" in self.refuse:
            raise RuntimeError("refused")


@pytest.mark.asyncio
async def test_a_retried_create_racing_a_task_save_creates_exactly_one_monitor(sqlite_engine, tmp_path, clock, monkeypatch):
    tid = add_task(sqlite_engine, tmp_path, STALE_NOW)
    with Session(sqlite_engine) as s:
        t = s.get(Task, tid)
        t.kuma_monitor_id = None
        t.kuma_push_token = None
        s.add(t)
        s.commit()
    kuma_sync.record_sync_failure(tid, RuntimeError("x"), ())
    fake = Creating(delay=0.05)
    monkeypatch.setattr(tasks_api.kuma, "client", lambda: fake)
    monkeypatch.setattr(kuma_sync, "push_heartbeat", Recorder())
    monkeypatch.setattr(tasks_api.scheduler, "upsert_job", lambda t: None)
    with Session(sqlite_engine) as s:
        data = tasks_api.TaskIn.model_validate(s.get(Task, tid).model_dump(include=set(tasks_api.TaskIn.model_fields)))

    async def save():
        await asyncio.sleep(0.01)  # the retry is already inside its create
        with Session(sqlite_engine) as s2:
            await tasks_api.update_task(tid, data, s2)

    await asyncio.gather(kuma_sync.retry_owed(now=utcnow() + timedelta(hours=1)), save())
    assert [c for c in fake.calls if c[0] == "create"] == [("create",)]
    with Session(sqlite_engine) as s:
        assert s.get(Task, tid).kuma_monitor_id == 101


@pytest.mark.asyncio
async def test_a_refused_monitor_delete_on_task_deletion_is_persisted_and_retried(sqlite_engine, tmp_path, clock, monkeypatch):
    tid = add_task(sqlite_engine, tmp_path, STALE_NOW)
    fake = Creating(refuse={"delete"})
    monkeypatch.setattr(tasks_api.kuma, "client", lambda: fake)
    monkeypatch.setattr(tasks_api.scheduler, "remove_job", lambda i: None)
    with Session(sqlite_engine) as s:
        await tasks_api.delete_task(tid, s)
    with Session(sqlite_engine) as s:
        assert s.get(Task, tid) is None
    assert _fail_kinds() == [(tid, "configuration")]
    # Still owed after a restart, and refused again: backs off, stays visible.
    assert await kuma_sync.retry_owed(now=utcnow() + timedelta(hours=1)) == [tid]
    assert _fail_kinds() == [(tid, "configuration")]
    fake.refuse.clear()
    assert await kuma_sync.retry_owed(now=utcnow() + timedelta(hours=3)) == [tid]
    assert fake.calls[-1] == ("delete", 9)
    assert _fail_kinds() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled,refuse,want", [
    pytest.param(False, (), [("active", 101, False)], id="disabled-task-monitor-created-paused"),
    pytest.param(False, ("active",), [("active", 101, False)], id="refused-pause-is-owed-and-retried"),
    pytest.param(True, (), [], id="enabled-task-monitor-left-active"),
])
async def test_a_monitor_created_for_a_disabled_task_ends_paused(sqlite_engine, tmp_path, clock, monkeypatch, enabled, refuse, want):
    tid = add_task(sqlite_engine, tmp_path, STALE_NOW, enabled=enabled)
    with Session(sqlite_engine) as s:
        t = s.get(Task, tid)
        t.kuma_monitor_id = None
        t.kuma_push_token = None
        s.add(t)
        s.commit()
    fake = Creating(refuse=refuse)
    monkeypatch.setattr(tasks_api.kuma, "client", lambda: fake)
    monkeypatch.setattr(kuma_sync, "push_heartbeat", Recorder())
    with Session(sqlite_engine) as s:
        await tasks_api._sync_kuma(s.get(Task, tid), s)
    assert [c for c in fake.calls if c[0] == "active"] == want
    if refuse:
        assert _fail_kinds() == [(tid, "configuration")]
        fake.refuse.clear()
        await kuma_sync.retry_owed(now=utcnow() + timedelta(hours=1))
        assert [c for c in fake.calls if c[0] == "active"] == want * 2
        assert [c for c in fake.calls if c[0] == "create"] == [("create",)]
    assert _fail_kinds() == []


# ---- a partly completed create must not leak a monitor per retry ------------

class FakeKumaSocket:
    """Stands in for KumaClient._call: add ok, editMonitor refuses `edit_refusals`
    times (or forever with edit_refuses), deleteMonitor refuses while
    `delete_refuses`. Tracks live monitors, their active state and every event."""

    def __init__(self, edit_refusals=0, delete_refuses=False, edit_refuses=False):
        self.edit_refusals, self.delete_refuses = edit_refusals, delete_refuses
        self.edit_refuses = edit_refuses
        self.live, self.adds, self.next_id = set(), 0, 100
        self.active, self.events, self.tokens = {}, [], {}

    async def __call__(self, event, *args, timeout=10.0):
        self.events.append(event)
        if event == "add":
            self.adds += 1
            self.next_id += 1
            self.live.add(self.next_id)
            self.active[self.next_id] = True
            return {"ok": True, "monitorID": self.next_id}
        if event == "getMonitor":
            return {"ok": True, "monitor": {"id": args[0]}}
        if event == "editMonitor":
            if self.edit_refuses or self.edit_refusals > 0:
                self.edit_refusals = max(0, self.edit_refusals - 1)
                return {"ok": False}
            if args[0].get("pushToken"):
                self.tokens[args[0]["id"]] = args[0]["pushToken"]
            return {"ok": True}
        if event in ("pauseMonitor", "resumeMonitor"):
            self.active[args[0]] = event == "resumeMonitor"
            return {"ok": True}
        if event == "deleteMonitor":
            if self.delete_refuses:
                return {"ok": False}
            self.live.discard(args[0])
            return {"ok": True}
        raise AssertionError(event)


def _unmonitored(engine, tmp_path):
    tid = add_task(engine, tmp_path, STALE_NOW)
    with Session(engine) as s:
        t = s.get(Task, tid)
        t.kuma_monitor_id = None
        t.kuma_push_token = None
        s.add(t)
        s.commit()
    return tid


@pytest.mark.asyncio
@pytest.mark.parametrize("refusals", [1, 3, 5])
async def test_a_partial_create_never_leaves_more_than_one_live_monitor(sqlite_engine, tmp_path, clock, monkeypatch, refusals):
    from pullbackup.services import kuma as kuma_mod

    tid = _unmonitored(sqlite_engine, tmp_path)
    sock = FakeKumaSocket(edit_refusals=refusals)
    monkeypatch.setattr(kuma_mod.KumaClient, "_call", lambda self, *a, **k: sock(*a, **k))
    monkeypatch.setattr(tasks_api.kuma, "client", lambda: kuma_mod.KumaClient())
    monkeypatch.setattr(kuma_sync, "push_heartbeat", Recorder())
    with Session(sqlite_engine) as s:
        await tasks_api._sync_kuma(s.get(Task, tid), s)
    assert _fail_kinds() == [(tid, "configuration")] and len(sock.live) == 1
    for i in range(refusals):
        await kuma_sync.retry_owed(now=utcnow() + timedelta(days=1 + i))
        assert len(sock.live) == 1 and sock.adds == 1
    with Session(sqlite_engine) as s:
        t = s.get(Task, tid)
        assert t.kuma_monitor_id in sock.live and len(sock.live) == 1 and t.kuma_push_token
    assert _fail_kinds() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [True, False])
async def test_edit_and_delete_refused_forever_never_adds_a_second_monitor_then_it_is_finished(
        sqlite_engine, tmp_path, clock, monkeypatch, enabled):
    from pullbackup.models import KumaOwedDelete
    from pullbackup.services import kuma as kuma_mod

    tid = _unmonitored(sqlite_engine, tmp_path)
    with Session(sqlite_engine) as s:
        t = s.get(Task, tid)
        t.enabled = enabled
        s.add(t)
        s.commit()
    sock = FakeKumaSocket(edit_refuses=True, delete_refuses=True)
    monkeypatch.setattr(kuma_mod.KumaClient, "_call", lambda self, *a, **k: sock(*a, **k))
    monkeypatch.setattr(tasks_api.kuma, "client", lambda: kuma_mod.KumaClient())
    monkeypatch.setattr(kuma_sync, "push_heartbeat", Recorder())

    def ids():
        with Session(sqlite_engine) as s:
            t = s.get(Task, tid)
            return t.kuma_monitor_id, t.kuma_push_token

    with Session(sqlite_engine) as s:
        await tasks_api._sync_kuma(s.get(Task, tid), s)
    assert sock.adds == 1 and len(sock.live) == 1 and ids() == (101, None)
    for i in range(6):  # a fresh client each tick == a restart
        await kuma_sync.retry_owed(now=utcnow() + timedelta(days=1 + i))
        assert sock.adds == 1 and len(sock.live) == 1 and ids() == (101, None)
    assert "deleteMonitor" not in sock.events
    with Session(sqlite_engine) as s:
        assert s.exec(select(KumaOwedDelete)).all() == []
    assert _fail_kinds() == [(tid, "configuration")]

    sock.edit_refuses = False
    await kuma_sync.retry_owed(now=utcnow() + timedelta(days=30))
    mid, token = ids()
    assert mid == 101 and token and sock.tokens[101] == token
    assert sock.adds == 1 and sock.live == {101} and sock.active[101] is enabled
    assert _fail_kinds() == []
