# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Mike O'Toole
"""Read-only settings lint, queued-owner visibility and monitoring state.

Written RED first (the three services did not exist). Root cause of the Dec 7
recovery: a misleading option (`syncoid_force_full` emits `--force-delete`),
retention that quietly covers less than it reads, and a queue wait nobody could
attribute to an owner. Everything here is DERIVED from the live producer: the
lint reads the argv `runner.build_*_args` would really exec, and the retention
scope `runner.prune_scope` the runner really uses.

Held by this file (and what each test would NOT catch is stated in its name):
  * warnings come from effective argv/policy, never from a restated copy;
  * GET projections write nothing (every table is dumped before and after);
  * no secret, key path, host or raw argument ever reaches an output;
  * unknown history / unknown owner are explicit values, not blanks;
  * intentional monitor pause is distinct from a delivery fault, and an
    enabled-monitor fault is never dropped;
  * freshness is the SAME projection with or without the new fields.
"""
import json
from datetime import timedelta

import pytest
from pullbackup.api import tasks as tasks_api
from pullbackup.models import (
    CapacityCircuit, Run, RunState, Source, Task, TaskDue,
)
from pullbackup.services import (
    advisories, due, freshness, kuma_sync, monitoring, queue_blocker, runner,
)
from sqlmodel import Session, SQLModel, select

from test_due_work import (  # noqa: F401  (fixtures + helpers)
    clock, debt, make_source, make_task, runs_for, set_state, sqlite_engine,
)

SECRET = "hunter2-SECRET-token"


def codes(items):
    return sorted(a.code for a in items)


def lint(engine, task_id, now=None):
    with Session(engine) as s:
        return advisories.lint_task(s, s.get(Task, task_id), now)


def syncoid(engine, tmp_path, src, index, clock, **kw):
    tid = make_task(engine, tmp_path, src, index, clock.now, task_type="syncoid", **kw)
    set_state(engine, tid, remote_path=f"pool/t{index}", local_path=f"cache/docker_remote/t{index}")
    return tid


def success(engine, tid, started, minutes):
    with Session(engine) as s:
        s.add(Run(task_id=tid, state=RunState.success, started_at=started,
                  finished_at=started + timedelta(minutes=minutes), log_filename=f"s{tid}-{started.timestamp()}"))
        s.commit()


def active(engine, tid, started, state=RunState.running):
    with Session(engine) as s:
        s.add(Run(task_id=tid, state=state, started_at=started, log_filename=f"a{tid}"))
        s.commit()


def failed(engine, tid, started, diagnostic=""):
    with Session(engine) as s:
        s.add(Run(task_id=tid, state=RunState.failed, started_at=started,
                  finished_at=started + timedelta(minutes=1), error_message=f"boom {SECRET}",
                  diagnostic=diagnostic, log_filename=f"f{tid}-{started.timestamp()}"))
        s.commit()


def owe(engine, tid, clock, **kw):
    with Session(engine) as s:
        row = TaskDue(task_id=tid, due_at=clock.now - timedelta(minutes=10), **kw)
        s.add(row)
        s.commit()


def dump(engine):
    """Every table, every column: a read must leave all of it byte-identical."""
    out = {}
    with Session(engine) as s:
        for table in SQLModel.metadata.sorted_tables:
            rows = s.exec(table.select()).all()
            out[table.name] = sorted(repr(tuple(r)) for r in rows)
    return out


# ============================================================ settings lint

class TestForceDelete:
    @pytest.mark.parametrize("fields,via", [
        ({"syncoid_force_full": True}, "syncoid_force_full"),
        ({"syncoid_extra_args": "--force-delete"}, "syncoid_extra_args"),
        ({"syncoid_force_full": True, "syncoid_extra_args": "--force-delete"}, "syncoid_force_full+syncoid_extra_args"),
    ])
    def test_flagged_exactly_when_the_real_argv_carries_it(self, sqlite_engine, tmp_path, clock, fields, via):
        src = make_source(sqlite_engine)
        tid = syncoid(sqlite_engine, tmp_path, src, 1, clock, **fields)
        with Session(sqlite_engine) as s:
            argv = runner.build_syncoid_args(s.get(Task, tid), s.get(Source, src))
        assert "--force-delete" in argv  # the premise: this IS what would exec
        found = [a for a in lint(sqlite_engine, tid) if a.code == "syncoid_force_delete"]
        assert len(found) == 1
        assert found[0].evidence["via"] == via
        assert found[0].severity == "warning"

    def test_absent_when_argv_has_no_force_delete(self, sqlite_engine, tmp_path, clock):
        src = make_source(sqlite_engine)
        tid = syncoid(sqlite_engine, tmp_path, src, 1, clock)
        assert "syncoid_force_delete" not in codes(lint(sqlite_engine, tid))

    def test_derived_from_argv_not_from_the_field(self, sqlite_engine, tmp_path, clock, monkeypatch):
        """If the producer stops emitting the flag the warning must stop too."""
        src = make_source(sqlite_engine)
        tid = syncoid(sqlite_engine, tmp_path, src, 1, clock, syncoid_force_full=True)
        real = runner.build_syncoid_args
        monkeypatch.setattr(runner, "build_syncoid_args",
                            lambda t, s: [a for a in real(t, s) if a != "--force-delete"])
        assert "syncoid_force_delete" not in codes(lint(sqlite_engine, tid))

    def test_message_names_the_misleading_label_and_preserves_the_setting(self, sqlite_engine, tmp_path, clock):
        src = make_source(sqlite_engine)
        tid = syncoid(sqlite_engine, tmp_path, src, 1, clock, syncoid_force_full=True)
        a = next(a for a in lint(sqlite_engine, tid) if a.code == "syncoid_force_delete")
        assert "--force-delete" in a.message and "force full" in a.message
        assert a.preserved is True  # explained, never overridden; held for every code below


class TestRetention:
    def test_table_over_every_task_type_and_recursion(self, sqlite_engine, tmp_path, clock):
        src = make_source(sqlite_engine)
        cases = [
            # (task_type, recursive, keep) -> expected retention codes
            ("rsync", True, 3, ["retention_ignored"]),
            ("rsync", False, 3, ["retention_ignored"]),
            ("rsync", True, None, []),
            ("syncoid", True, 3, ["retention_descendants_not_pruned", "retention_other_families_not_pruned"]),
            ("syncoid", False, 3, ["retention_other_families_not_pruned"]),
            ("syncoid", True, None, []),
            ("syncoid", False, None, []),
        ]
        for i, (kind, rec, keep, want) in enumerate(cases):
            if kind == "syncoid":
                tid = syncoid(sqlite_engine, tmp_path, src, i, clock, syncoid_recursive=rec, prune_keep_hourly=keep)
            else:
                tid = make_task(sqlite_engine, tmp_path, src, i, clock.now, syncoid_recursive=rec, prune_keep_hourly=keep)
            got = [c for c in codes(lint(sqlite_engine, tid)) if c.startswith("retention_")]
            assert got == sorted(want), (kind, rec, keep)

    def test_derived_from_the_runners_own_prune_scope(self, sqlite_engine, tmp_path, clock, monkeypatch):
        src = make_source(sqlite_engine)
        tid = syncoid(sqlite_engine, tmp_path, src, 1, clock, prune_keep_hourly=3)
        assert any(c.startswith("retention_") for c in codes(lint(sqlite_engine, tid)))
        monkeypatch.setattr(runner, "prune_scope", lambda task: None)
        # The runner would not prune at all, so the only truthful retention
        # finding is "ignored": the scope warnings must disappear with it.
        assert [c for c in codes(lint(sqlite_engine, tid)) if c.startswith("retention_")] == ["retention_ignored"]

    def test_runner_prunes_exactly_when_the_scope_says(self, sqlite_engine, tmp_path, clock):
        """prune_scope IS the runner's decision, not a parallel copy of it."""
        src = make_source(sqlite_engine)
        yes = syncoid(sqlite_engine, tmp_path, src, 1, clock, prune_keep_hourly=3)
        no = syncoid(sqlite_engine, tmp_path, src, 2, clock)
        rs = make_task(sqlite_engine, tmp_path, src, 3, clock.now, prune_keep_hourly=3)
        with Session(sqlite_engine) as s:
            scope = runner.prune_scope(s.get(Task, yes))
            assert scope is not None and scope.keep == 3
            assert scope.family_prefix == runner.PRUNE_FAMILY_PREFIX
            assert scope.covers_descendants is False
            assert runner.prune_scope(s.get(Task, no)) is None
            assert runner.prune_scope(s.get(Task, rs)) is None
        import inspect
        assert "prune_scope(task)" in inspect.getsource(runner._execute_run)
        assert "PRUNE_FAMILY_PREFIX" in inspect.getsource(runner._prune_zfs_hourly)


class TestRsyncCoverage:
    def _t(self, engine, tmp_path, src, i, clock, **kw):
        return make_task(engine, tmp_path, src, i, clock.now, **kw)

    def test_table_over_effective_flag_sets(self, sqlite_engine, tmp_path, clock):
        src = make_source(sqlite_engine)
        base = dict(archive=False, recursive=True, times=True)
        cases = [
            ({}, ["rsync_links_not_copied"]),
            ({"archive": True}, []),
            ({"archive": True, "recursive": False, "times": False}, []),   # -a covers all
            ({"times": False}, ["rsync_links_not_copied", "rsync_times_not_preserved"]),
            ({"recursive": False}, ["rsync_directories_not_copied", "rsync_links_not_copied"]),
            ({"times": False, "aux_args": "--size-only"}, ["rsync_links_not_copied"]),
            ({"times": False, "aux_args": "--checksum"}, ["rsync_links_not_copied"]),
            ({"aux_args": "-l"}, []),
            ({"aux_args": "--links"}, []),
            ({"aux_args": "-L"}, []),
            ({"aux_args": "--copy-links"}, []),
            ({"aux_args": "--no-links"}, ["rsync_links_not_copied"]),
            ({"archive": True, "aux_args": "--no-links"}, ["rsync_links_not_copied"]),
            ({"archive": True, "aux_args": "--no-times"}, ["rsync_times_not_preserved"]),
            ({"archive": True, "aux_args": "--no-recursive"}, ["rsync_directories_not_copied"]),
            ({"recursive": False, "aux_args": "-d"}, ["rsync_links_not_copied"]),
            ({"recursive": False, "times": False, "aux_args": "-rtl"}, []),
        ]
        for i, (over, want) in enumerate(cases):
            tid = self._t(sqlite_engine, tmp_path, src, i, clock, **{**base, **over})
            got = [c for c in codes(lint(sqlite_engine, tid)) if c.startswith("rsync_")]
            assert got == sorted(want), (over, got)

    def test_derived_from_the_real_argv(self, sqlite_engine, tmp_path, clock, monkeypatch):
        src = make_source(sqlite_engine)
        tid = self._t(sqlite_engine, tmp_path, src, 1, clock, archive=True)
        assert not [c for c in codes(lint(sqlite_engine, tid)) if c.startswith("rsync_")]
        real = runner.build_rsync_args
        monkeypatch.setattr(runner, "build_rsync_args",
                            lambda t, s, *, destination: [a for a in real(t, s, destination=destination) if a != "-a"])
        assert {"rsync_links_not_copied", "rsync_times_not_preserved"} <= set(codes(lint(sqlite_engine, tid)))

    def test_never_opens_or_requires_a_destination(self, sqlite_engine, tmp_path, clock):
        """Lint of a task whose destination does not exist must not create or open it."""
        src = make_source(sqlite_engine)
        tid = self._t(sqlite_engine, tmp_path, src, 1, clock, archive=False, times=False)
        set_state(sqlite_engine, tid, local_path=str(tmp_path / "does" / "not" / "exist"))
        assert "rsync_times_not_preserved" in codes(lint(sqlite_engine, tid))
        assert not (tmp_path / "does").exists()


class TestUnverifiable:
    def test_an_argv_that_cannot_be_built_is_an_explicit_unknown(self, sqlite_engine, tmp_path, clock):
        src = make_source(sqlite_engine)
        tid = syncoid(sqlite_engine, tmp_path, src, 1, clock, syncoid_force_full=True)
        set_state(sqlite_engine, tid, remote_path="not a dataset;rm -rf /")
        got = lint(sqlite_engine, tid)
        assert "argv_unverifiable" in codes(got)
        assert "syncoid_force_delete" not in codes(got)  # no claim about argv we could not build
        assert next(a for a in got if a.code == "argv_unverifiable").severity == "info"


class TestSchedule:
    def test_invalid_cron_and_dom_dow_and(self, sqlite_engine, tmp_path, clock):
        src = make_source(sqlite_engine)
        bad = make_task(sqlite_engine, tmp_path, src, 1, clock.now, cron="nonsense")
        both = make_task(sqlite_engine, tmp_path, src, 2, clock.now, cron="0 3 13 * 5")
        plain = make_task(sqlite_engine, tmp_path, src, 3, clock.now, cron="0 3 * * 5")
        assert "schedule_invalid" in codes(lint(sqlite_engine, bad))
        a = next(a for a in lint(sqlite_engine, both) if a.code == "schedule_dom_and_dow")
        assert a.evidence["next_effective_at"]  # derived from the live trigger
        assert "schedule_dom_and_dow" not in codes(lint(sqlite_engine, plain))

    def test_dom_dow_claim_matches_the_live_trigger(self, sqlite_engine, tmp_path, clock):
        """The warning says 'both must match'; prove the trigger really does that."""
        cron = "0 3 13 * 5"
        t = due.next_occurrence(cron, clock.now)
        reference = due.next_occurrence("0 3 * * 5", clock.now)  # same day-of-week field alone
        assert t.day == 13 and t.weekday() == reference.weekday()

    def test_same_minute_on_one_source_never_claims_throughput(self, sqlite_engine, tmp_path, clock):
        src, other = make_source(sqlite_engine), make_source(sqlite_engine, "other")
        a = make_task(sqlite_engine, tmp_path, src, 1, clock.now, cron="0 2 * * *")
        make_task(sqlite_engine, tmp_path, src, 2, clock.now, cron="0 2 * * *")
        lone = make_task(sqlite_engine, tmp_path, other, 3, clock.now, cron="0 2 * * *")
        got = next(x for x in lint(sqlite_engine, a) if x.code == "schedule_same_slot_same_source")
        assert got.evidence["peer_count"] == 1
        assert "does not" in got.message and "guarantee" in got.message
        assert "schedule_same_slot_same_source" not in codes(lint(sqlite_engine, lone))

    def test_disabled_tasks_skip_schedule_and_demand_but_keep_settings(self, sqlite_engine, tmp_path, clock):
        src = make_source(sqlite_engine)
        tid = syncoid(sqlite_engine, tmp_path, src, 1, clock, enabled=False, cron="nonsense", syncoid_force_full=True)
        got = codes(lint(sqlite_engine, tid))
        assert "syncoid_force_delete" in got
        assert not [c for c in got if c.startswith(("schedule_", "demand_", "cadence_", "source_demand"))]


class TestDemand:
    def test_cadence_vs_observed_service(self, sqlite_engine, tmp_path, clock):
        src = make_source(sqlite_engine)
        slow = make_task(sqlite_engine, tmp_path, src, 1, clock.now, cron="*/30 * * * *")
        ok = make_task(sqlite_engine, tmp_path, src, 2, clock.now, cron="0 4 * * *")
        success(sqlite_engine, slow, clock.now - timedelta(days=1), 45)   # 45 min > 30 min cadence
        success(sqlite_engine, ok, clock.now - timedelta(days=1), 45)
        a = next(x for x in lint(sqlite_engine, slow) if x.code == "cadence_shorter_than_service")
        assert a.evidence == {"longest_success_seconds": 2700, "cadence_seconds": 1800, "samples": 1}
        assert "cadence_shorter_than_service" not in codes(lint(sqlite_engine, ok))

    def test_unknown_history_is_explicit_not_silent_and_not_a_pass(self, sqlite_engine, tmp_path, clock):
        src = make_source(sqlite_engine)
        tid = make_task(sqlite_engine, tmp_path, src, 1, clock.now, cron="0 4 * * *")
        got = lint(sqlite_engine, tid)
        a = next(x for x in got if x.code == "demand_history_unknown")
        assert a.severity == "info" and a.evidence["samples"] == 0
        assert "cadence_shorter_than_service" not in codes(got)

    def test_failed_runs_are_not_service_history(self, sqlite_engine, tmp_path, clock):
        src = make_source(sqlite_engine)
        tid = make_task(sqlite_engine, tmp_path, src, 1, clock.now, cron="*/30 * * * *")
        with Session(sqlite_engine) as s:
            s.add(Run(task_id=tid, state=RunState.failed, started_at=clock.now - timedelta(days=1),
                      finished_at=clock.now - timedelta(days=1) + timedelta(hours=5), log_filename="x"))
            s.commit()
        got = codes(lint(sqlite_engine, tid))
        assert "demand_history_unknown" in got and "cadence_shorter_than_service" not in got

    def test_source_demand_sums_serialized_peers_and_counts_unknown(self, sqlite_engine, tmp_path, clock):
        src = make_source(sqlite_engine)
        a = make_task(sqlite_engine, tmp_path, src, 1, clock.now, cron="0 * * * *")
        b = make_task(sqlite_engine, tmp_path, src, 2, clock.now, cron="0 * * * *")
        make_task(sqlite_engine, tmp_path, src, 3, clock.now, cron="0 * * * *")  # no history
        success(sqlite_engine, a, clock.now - timedelta(days=1), 35)
        success(sqlite_engine, b, clock.now - timedelta(days=1), 35)
        x = next(x for x in lint(sqlite_engine, a) if x.code == "source_demand_exceeds_cycle")
        assert x.evidence["demand_percent"] == 116
        assert x.evidence["tasks_with_history"] == 2 and x.evidence["tasks_without_history"] == 1
        assert "guarantee" in x.message and "stagger" in x.message.lower()

    def test_below_one_cycle_no_source_warning(self, sqlite_engine, tmp_path, clock):
        src = make_source(sqlite_engine)
        a = make_task(sqlite_engine, tmp_path, src, 1, clock.now, cron="0 * * * *")
        b = make_task(sqlite_engine, tmp_path, src, 2, clock.now, cron="0 * * * *")
        success(sqlite_engine, a, clock.now - timedelta(days=1), 20)
        success(sqlite_engine, b, clock.now - timedelta(days=1), 20)
        assert "source_demand_exceeds_cycle" not in codes(lint(sqlite_engine, a))


# ================================================= read-only / no leakage

SAFE_STR = __import__("re").compile(r"[A-Za-z0-9_+:.\-]{0,64}")


def _walk(value):
    if isinstance(value, dict):
        for v in value.values():
            yield from _walk(v)
    elif isinstance(value, list):
        for v in value:
            yield from _walk(v)
    else:
        yield value


def seeded_everything(engine, tmp_path, clock):
    """A fleet that trips every projection, carrying secret-looking inputs."""
    src = make_source(engine)
    with Session(engine) as s:
        row = s.get(Source, src)
        row.ssh_key_path = f"/private/keys/{SECRET}"
        row.host = "secret-host.internal"
        s.add(row)
        s.commit()
    a = syncoid(engine, tmp_path, src, 1, clock, syncoid_force_full=True, prune_keep_hourly=2,
                syncoid_extra_args=f"--sshoption=Password={SECRET}", kuma_enabled=True,
                kuma_push_token=SECRET, cron="*/30 * * * *")
    b = make_task(engine, tmp_path, src, 2, clock.now, archive=False, times=False, aux_args=f"--password-file=/etc/{SECRET}",
                  cron="*/30 * * * *")
    active(engine, a, clock.now - timedelta(hours=3))
    owe(engine, a, clock, status=due.DISPATCHED, attempts=2)
    failed(engine, a, clock.now - timedelta(days=2), diagnostic=json.dumps({"tool": "syncoid", "cause": "lineage", "exit_code": 2}))
    failed(engine, b, clock.now - timedelta(hours=1), diagnostic=json.dumps({"tool": "rsync", "cause": "transport", "exit_code": 12}))
    success(engine, b, clock.now - timedelta(days=2), 40)
    owe(engine, b, clock, status=due.DUE, wait_reason="source_busy")
    set_state(engine, b, schedule_epoch_at=clock.now - timedelta(days=30))
    return src, a, b


class TestReadOnlyAndNoLeak:
    def test_list_tasks_writes_nothing_anywhere(self, sqlite_engine, tmp_path, clock):
        seeded_everything(sqlite_engine, tmp_path, clock)
        before = dump(sqlite_engine)
        with Session(sqlite_engine) as s:
            out = tasks_api.list_tasks(s)
            assert any(t.advisories for t in out) and any(t.queue_blocker for t in out)
            assert not s.dirty and not s.new and not s.deleted
        assert dump(sqlite_engine) == before

    def test_no_secret_key_path_host_or_argument_in_any_new_output(self, sqlite_engine, tmp_path, clock):
        seeded_everything(sqlite_engine, tmp_path, clock)
        with Session(sqlite_engine) as s:
            out = tasks_api.list_tasks(s)
        new = [t.model_dump(mode="json", include={"advisories", "queue_blocker", "monitoring"}) for t in out]
        blob = json.dumps(new)
        for forbidden in (SECRET, "hunter2", "/private/keys", "secret-host", "/etc/", "--password", "--sshoption", "boom"):
            assert forbidden not in blob, forbidden
        # structural: every leaf is a number/bool/None or a short closed-vocabulary token
        # (messages are fixed English; evidence/ids/states must be tokens).
        for item in new:
            for adv in item["advisories"]:
                for leaf in _walk(adv["evidence"]):
                    assert leaf is None or isinstance(leaf, (bool, int)) or SAFE_STR.fullmatch(leaf), leaf

    def test_lint_does_not_alter_freshness_or_deadline(self, sqlite_engine, tmp_path, clock):
        _, a, b = seeded_everything(sqlite_engine, tmp_path, clock)
        with Session(sqlite_engine) as s:
            out = {t.id: t for t in tasks_api.list_tasks(s)}
            for tid in (a, b):
                want = freshness.project_task(s, s.get(Task, tid), now=clock.now).as_dict()
                assert out[tid].freshness.model_dump() == want
        # the queued task stays what the existing projection says (no new grace)
        assert out[b].freshness.state in ("delayed", "stale")
        assert out[b].freshness.queue_allowance_seconds == 0

    def test_preserved_flag_is_true_on_every_emitted_advisory(self, sqlite_engine, tmp_path, clock):
        seeded_everything(sqlite_engine, tmp_path, clock)
        with Session(sqlite_engine) as s:
            allw = [adv for t in tasks_api.list_tasks(s) for adv in t.advisories]
        assert allw and all(adv.preserved is True for adv in allw)
        assert {adv.code for adv in allw} <= set(advisories.CODES)


# ============================================================ queue blocker

def blocker(engine, tid, clock):
    with Session(engine) as s:
        return queue_blocker.describe(s, s.get(Task, tid), clock.now)


class TestQueueBlocker:
    def test_source_busy_names_owner_elapsed_failure_and_recovery_point(self, sqlite_engine, tmp_path, clock):
        src = make_source(sqlite_engine)
        owner = make_task(sqlite_engine, tmp_path, src, 1, clock.now, cron="0 * * * *")
        waiter = make_task(sqlite_engine, tmp_path, src, 2, clock.now, cron="0 * * * *")
        active(sqlite_engine, owner, clock.now - timedelta(hours=3))
        success(sqlite_engine, owner, clock.now - timedelta(days=1), 30)
        failed(sqlite_engine, owner, clock.now - timedelta(days=2), json.dumps({"tool": "rsync", "cause": "transport", "exit_code": 12}))
        owe(sqlite_engine, owner, clock, status=due.DISPATCHED, attempts=2)
        success(sqlite_engine, waiter, clock.now - timedelta(hours=26), 5)
        owe(sqlite_engine, waiter, clock, status=due.DUE, wait_reason="source_busy")
        b = blocker(sqlite_engine, waiter, clock)
        assert b["kind"] == "active_run" and b["wait_reason"] == "source_busy"
        o = b["owners"][0]
        assert (o["task_id"], o["run_state"], o["elapsed_seconds"]) == (owner, "running", 3 * 3600)
        assert o["typical_max_seconds"] == 1800 and o["over_typical"] is True
        assert o["failure_state"] == {"due_status": "dispatched", "attempts": 2, "last_failure_cause": "transport"}
        rp = b["recovery_point"]
        assert rp["state"] == "known" and rp["run_id"] and rp["age_seconds"] == 26 * 3600 - 5 * 60
        assert b["queued_for_seconds"] == 600

    def test_no_recovery_point_is_none_recorded_not_blank(self, sqlite_engine, tmp_path, clock):
        src = make_source(sqlite_engine)
        owner = make_task(sqlite_engine, tmp_path, src, 1, clock.now)
        waiter = make_task(sqlite_engine, tmp_path, src, 2, clock.now)
        active(sqlite_engine, owner, clock.now - timedelta(minutes=2))
        owe(sqlite_engine, waiter, clock, status=due.DUE, wait_reason="source_busy")
        b = blocker(sqlite_engine, waiter, clock)
        assert b["recovery_point"] == {"state": "none_recorded", "run_id": None, "finished_at": None, "age_seconds": None}
        o = b["owners"][0]
        assert o["typical_max_seconds"] is None and o["over_typical"] is None  # unknown history
        assert o["failure_state"] is None

    def test_a_failed_only_history_is_not_a_recovery_point(self, sqlite_engine, tmp_path, clock):
        src = make_source(sqlite_engine)
        owner = make_task(sqlite_engine, tmp_path, src, 1, clock.now)
        waiter = make_task(sqlite_engine, tmp_path, src, 2, clock.now)
        active(sqlite_engine, owner, clock.now - timedelta(minutes=2))
        failed(sqlite_engine, waiter, clock.now - timedelta(hours=1))
        owe(sqlite_engine, waiter, clock, status=due.DUE, wait_reason="source_busy")
        assert blocker(sqlite_engine, waiter, clock)["recovery_point"]["state"] == "none_recorded"

    def test_destination_busy_owner_is_the_conflicting_run(self, sqlite_engine, tmp_path, clock):
        s1, s2 = make_source(sqlite_engine), make_source(sqlite_engine, "two")
        owner = make_task(sqlite_engine, tmp_path, s1, 1, clock.now)
        waiter = make_task(sqlite_engine, tmp_path, s2, 2, clock.now)
        bystander = make_task(sqlite_engine, tmp_path, s2, 3, clock.now)
        set_state(sqlite_engine, waiter, local_path=str(tmp_path / "local-1"))
        active(sqlite_engine, owner, clock.now - timedelta(minutes=5))
        active(sqlite_engine, bystander, clock.now - timedelta(minutes=9))  # other dest, other source? same source as waiter
        owe(sqlite_engine, waiter, clock, status=due.DUE, wait_reason="destination_busy")
        b = blocker(sqlite_engine, waiter, clock)
        assert b["kind"] == "active_run" and [o["task_id"] for o in b["owners"]] == [owner]

    def test_source_busy_owner_excludes_runs_on_other_sources(self, sqlite_engine, tmp_path, clock):
        s1, s2 = make_source(sqlite_engine), make_source(sqlite_engine, "two")
        owner = make_task(sqlite_engine, tmp_path, s1, 1, clock.now)
        waiter = make_task(sqlite_engine, tmp_path, s1, 2, clock.now)
        elsewhere = make_task(sqlite_engine, tmp_path, s2, 3, clock.now)
        active(sqlite_engine, owner, clock.now - timedelta(minutes=5))
        active(sqlite_engine, elsewhere, clock.now - timedelta(minutes=50))  # longer running, wrong source
        owe(sqlite_engine, waiter, clock, status=due.DUE, wait_reason="source_busy")
        b = blocker(sqlite_engine, waiter, clock)
        assert [o["task_id"] for o in b["owners"]] == [owner] and b["owner_count"] == 1

    def test_global_slot_limit_lists_active_runs_bounded(self, sqlite_engine, tmp_path, clock):
        src = [make_source(sqlite_engine, f"s{i}") for i in range(8)]
        waiter = make_task(sqlite_engine, tmp_path, src[0], 0, clock.now)
        for i in range(1, 8):
            tid = make_task(sqlite_engine, tmp_path, src[i], i, clock.now)
            active(sqlite_engine, tid, clock.now - timedelta(minutes=i))
        owe(sqlite_engine, waiter, clock, status=due.DUE, wait_reason="capacity")
        b = blocker(sqlite_engine, waiter, clock)
        assert b["kind"] == "slot_limit" and b["owner_count"] == 7
        assert len(b["owners"]) == queue_blocker.MAX_OWNERS
        elapsed = [o["elapsed_seconds"] for o in b["owners"]]
        assert elapsed == sorted(elapsed, reverse=True)  # longest-running first

    def test_queued_ahead_when_no_active_run_holds_the_scope(self, sqlite_engine, tmp_path, clock):
        src = make_source(sqlite_engine)
        ahead = make_task(sqlite_engine, tmp_path, src, 1, clock.now)
        waiter = make_task(sqlite_engine, tmp_path, src, 2, clock.now)
        owe(sqlite_engine, ahead, clock, status=due.DUE, wait_reason="source_busy")
        with Session(sqlite_engine) as s:
            r = s.get(TaskDue, ahead)
            r.queue_seq = 0
            s.add(r)
            w = TaskDue(task_id=waiter, due_at=clock.now - timedelta(minutes=5), status=due.DUE, wait_reason="source_busy", queue_seq=0)
            s.add(w)
            s.commit()
        b = blocker(sqlite_engine, waiter, clock)
        assert b["kind"] == "queued_ahead" and b["owners"][0]["task_id"] == ahead
        assert b["owners"][0]["run_id"] is None and b["owners"][0]["elapsed_seconds"] is None

    @pytest.mark.parametrize("reason", ["capacity", "task_active"])
    def test_a_slot_or_self_wait_with_no_active_run_is_unknown_not_blank(self, sqlite_engine, tmp_path, clock, reason):
        src = make_source(sqlite_engine)
        waiter = make_task(sqlite_engine, tmp_path, src, 1, clock.now)
        owe(sqlite_engine, waiter, clock, status=due.DUE, wait_reason=reason)
        b = blocker(sqlite_engine, waiter, clock)
        assert b is not None and b["kind"] == "unknown" and b["owners"] == [] and b["wait_reason"] == reason

    def test_unknown_owner_is_explicit(self, sqlite_engine, tmp_path, clock):
        src = make_source(sqlite_engine)
        waiter = make_task(sqlite_engine, tmp_path, src, 1, clock.now)
        owe(sqlite_engine, waiter, clock, status=due.DUE, wait_reason="source_busy")
        b = blocker(sqlite_engine, waiter, clock)
        assert b["kind"] == "unknown" and b["owners"] == [] and b["owner_count"] == 0

    def test_capacity_circuit_carries_state_not_an_owner(self, sqlite_engine, tmp_path, clock):
        src = make_source(sqlite_engine)
        waiter = syncoid(sqlite_engine, tmp_path, src, 1, clock)
        with Session(sqlite_engine) as s:
            s.add(CapacityCircuit(dataset="cache/docker_remote/t1", reason="insufficient_capacity",
                                  limiting_dataset="cache/docker_remote", available_bytes=5, required_bytes=10,
                                  opened_at=clock.now, checked_at=clock.now, next_check_at=clock.now + timedelta(minutes=5), failures=1))
            s.commit()
        owe(sqlite_engine, waiter, clock, status=due.DUE, wait_reason="destination_capacity")
        b = blocker(sqlite_engine, waiter, clock)
        assert b["kind"] == "capacity_circuit" and b["owners"] == []
        assert b["circuit"]["reason"] == "insufficient_capacity" and b["circuit"]["limiting_dataset"] == "cache/docker_remote"

    def test_owner_capacity_state_is_reported(self, sqlite_engine, tmp_path, clock):
        src = make_source(sqlite_engine)
        owner = syncoid(sqlite_engine, tmp_path, src, 1, clock)
        waiter = make_task(sqlite_engine, tmp_path, src, 2, clock.now)
        with Session(sqlite_engine) as s:
            s.add(CapacityCircuit(dataset="cache/docker_remote/t1", reason="probe_timeout",
                                  limiting_dataset="cache/docker_remote", available_bytes=None, required_bytes=10,
                                  opened_at=clock.now, checked_at=clock.now, next_check_at=clock.now + timedelta(minutes=5), failures=1))
            s.commit()
        active(sqlite_engine, owner, clock.now - timedelta(minutes=1))
        owe(sqlite_engine, waiter, clock, status=due.DUE, wait_reason="source_busy")
        o = blocker(sqlite_engine, waiter, clock)["owners"][0]
        assert o["capacity_state"] == {"reason": "probe_timeout", "limiting_dataset": "cache/docker_remote"}

    @pytest.mark.parametrize("status,wait", [
        (due.DISPATCHED, "source_busy"), (due.EXHAUSTED, "source_busy"), (due.BLOCKED, "source_busy"),
        (due.DUE, None), (due.DUE, ""), (due.RETRY, None),
    ])
    def test_only_a_waiting_obligation_has_a_blocker(self, sqlite_engine, tmp_path, clock, status, wait):
        src = make_source(sqlite_engine)
        owner = make_task(sqlite_engine, tmp_path, src, 1, clock.now)
        waiter = make_task(sqlite_engine, tmp_path, src, 2, clock.now)
        active(sqlite_engine, owner, clock.now - timedelta(minutes=2))
        owe(sqlite_engine, waiter, clock, status=status, wait_reason=wait)
        assert blocker(sqlite_engine, waiter, clock) is None

    def test_no_debt_row_no_blocker(self, sqlite_engine, tmp_path, clock):
        src = make_source(sqlite_engine)
        assert blocker(sqlite_engine, make_task(sqlite_engine, tmp_path, src, 1, clock.now), clock) is None

    def test_unrecognised_failure_cause_is_reported_as_such_never_echoed(self, sqlite_engine, tmp_path, clock):
        src = make_source(sqlite_engine)
        owner = make_task(sqlite_engine, tmp_path, src, 1, clock.now)
        waiter = make_task(sqlite_engine, tmp_path, src, 2, clock.now)
        active(sqlite_engine, owner, clock.now - timedelta(minutes=2))
        for diag in (json.dumps({"cause": f"/root/{SECRET}"}), "not json", json.dumps({"cause": 7}), json.dumps([1])):
            with Session(sqlite_engine) as s:
                for r in s.exec(select(Run).where(Run.state == RunState.failed)).all():
                    s.delete(r)
                s.commit()
            failed(sqlite_engine, owner, clock.now - timedelta(hours=1), diag)
            with Session(sqlite_engine) as s:
                if s.get(TaskDue, owner) is None:
                    s.add(TaskDue(task_id=owner, due_at=clock.now, status=due.DISPATCHED, attempts=1))
                if s.get(TaskDue, waiter) is None:
                    s.add(TaskDue(task_id=waiter, due_at=clock.now, status=due.DUE, wait_reason="source_busy"))
                s.commit()
            o = blocker(sqlite_engine, waiter, clock)["owners"][0]
            assert o["failure_state"]["last_failure_cause"] == "unrecognized", diag
            assert SECRET not in json.dumps(o)

    def test_future_started_at_is_unknown_elapsed_not_negative(self, sqlite_engine, tmp_path, clock):
        src = make_source(sqlite_engine)
        owner = make_task(sqlite_engine, tmp_path, src, 1, clock.now)
        waiter = make_task(sqlite_engine, tmp_path, src, 2, clock.now)
        active(sqlite_engine, owner, clock.now + timedelta(hours=1))
        owe(sqlite_engine, waiter, clock, status=due.DUE, wait_reason="source_busy")
        assert blocker(sqlite_engine, waiter, clock)["owners"][0]["elapsed_seconds"] is None

    def test_kinds_vocabulary_is_closed_and_every_wait_reason_maps(self):
        for reason in ("source_busy", "destination_busy", "capacity", "task_active", "destination_capacity"):
            assert queue_blocker.KIND_FOR_REASON[reason] in queue_blocker.KINDS
        assert set(queue_blocker.KIND_FOR_REASON) == set(queue_blocker.WAIT_REASONS)


# ================================================================ monitoring

def mon(engine, tid):
    with Session(engine) as s:
        return monitoring.project(s.get(Task, tid))


@pytest.fixture
def kuma_on(monkeypatch):
    monkeypatch.setattr(type(monitoring.settings), "kuma_enabled", property(lambda self: True))
    monkeypatch.setattr(kuma_sync, "_outcomes", {})
    monkeypatch.setattr(kuma_sync, "_sync_failures", {})
    monkeypatch.setattr(kuma_sync, "_pending_ops", {})


class TestMonitoring:
    def test_state_table(self, sqlite_engine, tmp_path, clock, kuma_on):
        src = make_source(sqlite_engine)
        mk = lambda i, **kw: make_task(sqlite_engine, tmp_path, src, i, clock.now, **kw)
        off = mk(1)
        active_ = mk(2, kuma_enabled=True, kuma_push_token="t", kuma_monitor_id=1)
        paused = mk(3, kuma_enabled=True, kuma_push_token="t", kuma_monitor_id=2, enabled=False)
        unprov = mk(4, kuma_enabled=True)
        assert mon(sqlite_engine, off)["state"] == "not_configured"
        assert mon(sqlite_engine, active_)["state"] == "active"
        p = mon(sqlite_engine, paused)
        assert (p["state"], p["intentional_pause"], p["faults"]) == ("paused", True, [])
        u = mon(sqlite_engine, unprov)
        assert u["state"] == "fault" and [f["kind"] for f in u["faults"]] == ["monitor_not_provisioned"]

    def test_pause_never_hides_a_delivery_fault(self, sqlite_engine, tmp_path, clock, kuma_on):
        src = make_source(sqlite_engine)
        paused = make_task(sqlite_engine, tmp_path, src, 1, clock.now, kuma_enabled=True, kuma_push_token="t",
                           kuma_monitor_id=2, enabled=False)
        kuma_sync._outcomes[paused] = kuma_sync.SyncOutcome(paused, "stale", "missed", "down", True, False, 3, "HTTP 502", clock.now)
        p = mon(sqlite_engine, paused)
        assert p["state"] == "fault" and p["intentional_pause"] is True
        assert p["faults"] == [{"kind": "push", "error": "HTTP 502", "attempts": 3, "at": clock.now.isoformat()}]

    def test_enabled_monitor_errors_all_surface(self, sqlite_engine, tmp_path, clock, kuma_on):
        src = make_source(sqlite_engine)
        tid = make_task(sqlite_engine, tmp_path, src, 1, clock.now, kuma_enabled=True, kuma_push_token="t", kuma_monitor_id=2)
        kuma_sync._outcomes[tid] = kuma_sync.SyncOutcome(tid, "stale", "missed", "down", True, False, 3, "ConnectError", clock.now)
        kuma_sync._sync_failures[tid] = "HTTPStatusError"
        f = mon(sqlite_engine, tid)["faults"]
        assert sorted(x["kind"] for x in f) == ["configuration", "push"]
        # and it equals what the operator endpoint already lists for this task
        assert sorted((x["kind"], x["error"]) for x in f) == sorted(
            (x["kind"], x["error"]) for x in kuma_sync.failures() if x["task_id"] == tid)

    def test_kuma_globally_off_is_a_fault_for_an_enabled_monitor(self, sqlite_engine, tmp_path, clock, kuma_on, monkeypatch):
        monkeypatch.setattr(type(monitoring.settings), "kuma_enabled", property(lambda self: False))
        src = make_source(sqlite_engine)
        tid = make_task(sqlite_engine, tmp_path, src, 1, clock.now, kuma_enabled=True, kuma_push_token="t", kuma_monitor_id=2)
        m = mon(sqlite_engine, tid)
        assert m["state"] == "fault" and [f["kind"] for f in m["faults"]] == ["kuma_not_configured"]

    def test_a_fault_on_a_task_with_monitoring_off_is_not_dropped(self, sqlite_engine, tmp_path, clock, kuma_on):
        src = make_source(sqlite_engine)
        tid = make_task(sqlite_engine, tmp_path, src, 1, clock.now)
        kuma_sync._sync_failures[tid] = "ConnectError"
        assert mon(sqlite_engine, tid)["state"] == "fault"

    def test_states_vocabulary_is_closed(self, sqlite_engine, tmp_path, clock, kuma_on):
        assert set(monitoring.STATES) == {"not_configured", "active", "paused", "fault"}

    def test_system_scheduler_summary_matches_the_per_task_projection(self, sqlite_engine, tmp_path, clock, kuma_on):
        from pullbackup.api import system
        src = make_source(sqlite_engine)
        make_task(sqlite_engine, tmp_path, src, 1, clock.now)
        paused = make_task(sqlite_engine, tmp_path, src, 2, clock.now, kuma_enabled=True, kuma_push_token="t",
                           kuma_monitor_id=1, enabled=False)
        bad = make_task(sqlite_engine, tmp_path, src, 3, clock.now, kuma_enabled=True)
        with Session(sqlite_engine) as s:
            body = system.scheduler_health(s)
            per = {t.id: t.monitoring for t in tasks_api.list_tasks(s)}
        assert body["monitoring"]["paused_task_ids"] == [paused]
        assert body["monitoring"]["fault_task_ids"] == [bad]
        assert {i for i, m in per.items() if m.state == "paused"} == set(body["monitoring"]["paused_task_ids"])
        assert "kuma_failures" in body  # the existing field is untouched


# ==================================================== real-producer fixture

FIXTURE = __import__("pathlib").Path(__file__).resolve().parents[1] / "frontend/src/__tests__/fixtures/task-insights.json"


def test_frontend_fixture_is_the_real_producer_output(sqlite_engine, tmp_path, clock, kuma_on, monkeypatch):
    """The browser tests render THIS file; it is regenerated from the producer.

    Parity guard: if a serializer shape or a vocabulary drifts, this goes RED
    until `PULLBACKUP_REGEN_FIXTURE=1` rewrites the file, and the frontend suite
    (which loads it and checks every code/kind/state has a label) then judges it.
    """
    import os
    src, a, b = seeded_everything(sqlite_engine, tmp_path, clock)
    kuma_sync._outcomes[a] = kuma_sync.SyncOutcome(a, "stale", "missed", "down", True, False, 3, "HTTP 502", clock.now)
    paused = make_task(sqlite_engine, tmp_path, src, 9, clock.now, kuma_enabled=True, kuma_push_token="t", kuma_monitor_id=3, enabled=False)
    with Session(sqlite_engine) as s:
        tasks = tasks_api.list_tasks(s)
    shapes = [t.model_dump(mode="json") for t in tasks]
    for shape in shapes:
        # Raw operator-entered settings (and the monitor token) are not part of
        # what this card produces and may hold secrets: never ship them in a fixture.
        shape["kuma_push_token"] = None
        shape["aux_args"] = shape["syncoid_extra_args"] = ""
        # Paths are scrubbed too: a fixture must not carry a machine-specific
        # (pytest tmp) or private path, and it must be byte-stable across runs.
        shape["remote_path"] = shape["local_path"] = "scrubbed"
    doc = {
        "vocabulary": {
            "advisory_codes": list(advisories.CODES),
            "blocker_kinds": list(queue_blocker.KINDS),
            "monitoring_states": list(monitoring.STATES),
            "wait_reasons": list(queue_blocker.WAIT_REASONS),
        },
        "tasks": shapes,
        "paused_task_id": paused,
    }
    text = json.dumps(doc, indent=2, sort_keys=True) + "\n"
    if os.environ.get("PULLBACKUP_REGEN_FIXTURE") == "1":
        FIXTURE.parent.mkdir(parents=True, exist_ok=True)
        FIXTURE.write_text(text)
    assert FIXTURE.read_text() == text
    assert SECRET not in text and "/private/keys" not in text
