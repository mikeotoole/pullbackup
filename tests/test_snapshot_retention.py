# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Mike O'Toole
"""Name-agnostic destination retention (services/snapshot_retention.py).

Everything runs against a FAKE zfs/ssh layer: `snapshot_retention.run_command`
is the single seam every subprocess goes through, so the fake sees (and these
tests assert on) every argv. Nothing here touches real ZFS.

The headline (acceptance 1): a SOURCE that has lost every snapshot, or whose
listing fails, never causes a destination deletion.
"""
import asyncio
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from pullbackup.config import settings
from pullbackup.models import Run, RunState, Source, Task
from pullbackup.services import advisories, capacity, runner, snapshot_retention as sr
from sqlmodel import Session

from test_run_admission import create_source_tasks, sqlite_engine  # noqa: F401
from test_run_cancellation import drain_leftover_executions, make_syncoid_task  # noqa: F401
from test_run_timeout import wait_for_state

ROOT = "cache/docker_remote/eel"
REMOTE = "pool0/docker/eel"
DENVER = ZoneInfo("America/Denver")


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("TZ", "America/Denver")
    monkeypatch.setattr(settings, "zfs_dest_roots", "cache/docker_remote")


def epoch(y, m, d, h=12, mi=0, s=0, tz=timezone.utc):
    return int(datetime(y, m, d, h, mi, s, tzinfo=tz).timestamp())


def snap(name, creation, guid=None, userrefs=0, clones=False, order=0):
    return sr.Snap(name, creation, guid or f"g-{name}", userrefs, clones, order)


class FakeZfs:
    """A fake zfs + ssh. Records every argv; refuses anything it does not model."""

    def __init__(self):
        self.dest: dict = {}     # dataset -> [dict(name, creation, guid, userrefs, clones)]
        self.tokens: dict = {}   # dataset -> receive_resume_token
        self.src: dict = {}      # dataset -> [(name, guid)]
        self.src_fail = False
        self.src_hang = False
        self.ssh_deadlines: list = []
        self.calls: list = []
        self.hook = None         # optional callable(argv) invoked on every call

    def add(self, dataset, name, creation, guid=None, userrefs=0, clones="-"):
        self.dest.setdefault(dataset, []).append(
            dict(name=name, creation=creation, guid=guid or f"g-{name}", userrefs=userrefs, clones=clones))

    @property
    def destroys(self):
        return [c for c in self.calls if c[:2] == ["zfs", "destroy"]]

    def remaining(self, dataset):
        return {s["name"] for s in self.dest.get(dataset, [])}

    async def __call__(self, argv, deadline):
        self.calls.append(list(argv))
        if self.hook:
            self.hook(argv)
        if argv[0] == "ssh":
            if self.src_hang:  # never answers; honours the deadline like run_command does
                loop = asyncio.get_running_loop()
                self.ssh_deadlines.append(deadline)
                while deadline is None or loop.time() < deadline:
                    await asyncio.sleep(0.01)
                raise runner.RunTimeout("fake ssh hung")
            if self.src_fail:
                return 255, "ssh: connect to host failed"
            target = argv[-1].split()[-1]  # the remote command's last word is the dataset
            lines = []
            for ds, items in self.src.items():
                if ds == target or ds.startswith(target + "/"):
                    lines += [f"{ds}@{n}\t{g}" for n, g in items]
            return 0, "\n".join(lines) + ("\n" if lines else "")
        assert argv[0] == "zfs", argv
        if argv[1] == "list":
            root = argv[-1]
            recursive = "-r" in argv
            rows = []
            for ds, items in self.dest.items():
                if ds == root or (recursive and ds.startswith(root + "/")):
                    rows += [(s["creation"], ds, s) for s in items]
            rows.sort(key=lambda r: r[0])
            return 0, "".join(
                f"{ds}@{s['name']}\t{s['creation']}\t{s['guid']}\t{s['userrefs']}\t{s['clones']}\n"
                for _, ds, s in rows)
        if argv[1] == "get":
            root = argv[-1]
            recursive = "-r" in argv
            return 0, "".join(
                f"{ds}\t{self.tokens.get(ds, '-')}\n" for ds in self.dest
                if ds == root or (recursive and ds.startswith(root + "/")))
        if argv[1] == "destroy":
            ds, _, names = argv[2].partition("@")
            gone = names.split(",")
            have = self.remaining(ds)
            if not set(gone) <= have:
                return 1, "cannot destroy: no such snapshot"
            self.dest[ds] = [s for s in self.dest[ds] if s["name"] not in gone]
            return 0, ""
        raise AssertionError(f"unmodelled command {argv}")


@pytest.fixture
def fake(monkeypatch):
    f = FakeZfs()
    monkeypatch.setattr(sr, "run_command", f)
    return f


def mk_task(recursive=False, **keep):
    keep = {"keep_daily": 2, "keep_weekly": 2, "keep_monthly": 2, **keep}
    return Task(name="t", source_id=1, remote_path=REMOTE, local_path=ROOT, cron="0 0 * * *",
                task_type="syncoid", syncoid_recursive=recursive, **keep)


SOURCE = Source(name="s", user="backup", host="source.example", ssh_key_path="/tmp/k")


def emitter():
    out = []
    return out, out.append


def mixed_names(fake, dataset=ROOT, days=90, newest=epoch(2026, 12, 18, 19)):
    """`days` daily snapshots, newest 2026-12-18 12:00 Denver, names of three families."""
    names = []
    for i in range(days):
        c = newest - i * 86400
        d = datetime.fromtimestamp(c, timezone.utc).strftime("%Y-%m-%d")
        name = (f"auto-{d}", f"zfs-auto-snap_hourly-{d}-19h00", f"autosnap_{d}_daily")[i % 3]
        fake.add(dataset, name, c)
        names.append(name)
    return names  # index i = i days before the newest


# ---------------------------------------------------------------------------
# 1. Source-deletion safety (headline)
# ---------------------------------------------------------------------------

EXPECTED_KEPT = {  # index (days before 2026-12-18) -> reasons; hand-derived from the calendar
    0: {"day", "week", "month", "newest"},  # Fri 12-18: newest of day, ISO week 51, December
    1: {"day"},                              # Thu 12-17: second day
    5: {"week"},                             # Sun 12-13: newest of ISO week 50
    18: {"month"},                           # Mon 11-30: newest of November
}


@pytest.mark.asyncio
@pytest.mark.parametrize("source_state", ["no_snapshots", "listing_fails"])
async def test_a_source_without_snapshots_never_causes_destruction(fake, source_state):
    names = mixed_names(fake)
    if source_state == "no_snapshots":
        fake.src[REMOTE] = []      # the source listing works and is EMPTY
    else:
        fake.src_fail = True
    out, emit = emitter()

    result = await sr.apply_task(mk_task(), SOURCE, emit, None, "after_transfer")

    keep = {names[i] for i in EXPECTED_KEPT}
    assert fake.remaining(ROOT) == keep, "exactly the day/week/month set plus the newest survives"
    plan = result["datasets"][0]
    assert {n: set(r) for n, r in plan.kept} == {names[i]: r for i, r in EXPECTED_KEPT.items()}
    destroyed = {n for argv in fake.destroys for n in argv[2].partition("@")[2].split(",")}
    assert destroyed == set(names) - keep and len(destroyed) == 86
    assert result["source_listing"] is (source_state == "no_snapshots")


@pytest.mark.asyncio
async def test_a_hung_source_listing_is_unavailable_not_a_failure(fake, monkeypatch):
    """The listing is bounded on its own; its timeout means 'no source protection'."""
    monkeypatch.setattr(sr, "SOURCE_LISTING_TIMEOUT", 0.2)
    names = mixed_names(fake)
    fake.src_hang = True
    loop = asyncio.get_running_loop()
    run_deadline = loop.time() + 3600  # the shared run deadline is far away
    started = loop.time()

    result = await sr.apply_task(mk_task(), SOURCE, emitter()[1], run_deadline, "after_transfer")

    assert loop.time() - started < 5, "bounded by the listing timeout, not the run deadline"
    assert fake.ssh_deadlines and fake.ssh_deadlines[0] < run_deadline
    assert result["source_listing"] is False
    assert fake.remaining(ROOT) == {names[i] for i in EXPECTED_KEPT}


@pytest.mark.asyncio
async def test_the_run_deadline_expiring_during_the_listing_is_still_a_timeout(fake):
    mixed_names(fake)
    fake.src_hang = True
    deadline = asyncio.get_running_loop().time() + 0.1
    with pytest.raises(runner.RunTimeout):
        await sr.plan_task(mk_task(), SOURCE, deadline)


@pytest.mark.asyncio
async def test_source_listing_ssh_has_keepalive_options(fake):
    mixed_names(fake)
    fake.src[REMOTE] = []
    await sr.plan_task(mk_task(), SOURCE)
    (ssh,) = [c for c in fake.calls if c[0] == "ssh"]
    assert "ServerAliveInterval=15" in ssh and "ServerAliveCountMax=2" in ssh


@pytest.mark.asyncio
async def test_a_source_that_still_has_everything_changes_nothing_extra(fake):
    """Same destination, source intact and sharing every GUID: same result. The
    source's contents never widen or narrow what is destroyed beyond the one
    common-base protection (which here is the newest, already kept)."""
    names = mixed_names(fake)
    fake.src[REMOTE] = [(n, f"g-{n}") for n in names]
    await sr.apply_task(mk_task(), SOURCE, emitter()[1], None, "after_transfer")
    assert fake.remaining(ROOT) == {names[i] for i in EXPECTED_KEPT}


def test_syncoid_is_never_given_delete_target_snapshots_or_unrequested_force_delete():
    flags = []
    for recursive in (True, False):
        for no_sync in (True, False):
            for force in (True, False):
                for compress in ("", "lz4"):
                    task = mk_task(recursive=recursive)
                    task.syncoid_no_sync_snap, task.syncoid_force_full = no_sync, force
                    task.syncoid_compress = compress
                    argv = runner.build_syncoid_args(task, SOURCE)
                    assert "--delete-target-snapshots" not in argv
                    assert ("--force-delete" in argv) is force, "force-delete only when force_full is on"
                    flags.append(argv)
    assert len(flags) == 16


@pytest.mark.parametrize("extra", ["--delete-target-snapshots", "--mbuffer-size=1M --delete-target-snapshots",
                                   "--delete-target-snapshots=1"])
def test_the_forbidden_flag_cannot_be_smuggled_in_through_extra_args(extra):
    task = mk_task()
    task.syncoid_extra_args = extra
    with pytest.raises(ValueError):
        runner.build_syncoid_args(task, SOURCE)


# ---------------------------------------------------------------------------
# 2. Selection
# ---------------------------------------------------------------------------

def sel(snaps, d=None, w=None, m=None, guids=None):
    ordered = [snap(n, c, order=i) for i, (n, c) in enumerate(snaps)]
    kept, cands = sr.select(ordered, daily=d, weekly=w, monthly=m, tz=DENVER, source_guids=guids)
    return {n: set(r) for n, r in kept}, cands


def test_selection_is_name_agnostic():
    base = epoch(2026, 12, 10)
    names = ["auto-x", "zfs-auto-snap_weekly-y", "autosnap_z", "manual", "!weird"]
    a = [(n, base + i * 86400) for i, n in enumerate(names)]
    b = [(f"same{i}", c) for i, (_, c) in enumerate(a)]
    ka, _ = sel(a, d=2)
    kb, _ = sel(b, d=2)
    assert [set(v) for v in ka.values()] == [set(v) for v in kb.values()]


def test_day_boundary_follows_the_local_time_zone_around_midnight():
    # 2026-12-02 06:59:59 UTC = 23:59:59 Dec 1 Denver; 07:00:00 UTC = 00:00:00 Dec 2 Denver.
    before = ("before", epoch(2026, 12, 2, 6, 59, 59))
    after = ("after", epoch(2026, 12, 2, 7, 0, 0))
    kept, cands = sel([before, after], d=2)
    assert set(kept) == {"before", "after"} and cands == [], "two local days -> both kept"
    kept, cands = sel([before, after], d=1)
    assert set(kept) == {"after"} and cands == ["before"]
    # Same UTC date, same local day -> only the newest of the day is kept.
    kept, cands = sel([("a", epoch(2026, 12, 2, 8)), ("b", epoch(2026, 12, 2, 20))], d=1)
    assert set(kept) == {"b"} and cands == ["a"]


def test_a_day_without_snapshots_does_not_consume_a_slot():
    snaps = [("d1", epoch(2026, 12, 1)), ("d9", epoch(2026, 12, 9)), ("d18", epoch(2026, 12, 18))]
    kept, _ = sel(snaps, d=2)
    assert set(kept) == {"d9", "d18"}


def test_iso_week_boundary_sunday_to_monday_local():
    # Sun 2026-12-13 23:59:59 Denver (week 50) vs Mon 2026-12-14 00:00:00 Denver (week 51).
    sun = ("sun", epoch(2026, 12, 13, 23, 59, 59, DENVER))
    mon = ("mon", epoch(2026, 12, 14, 0, 0, 0, DENVER))
    kept, cands = sel([sun, mon], w=2)
    assert set(kept) == {"sun", "mon"}
    kept, cands = sel([sun, mon], w=1)
    assert set(kept) == {"mon"} and cands == ["sun"]


def test_iso_week_year_turn_is_not_the_calendar_year():
    # Sun 2025-12-28 is ISO 2025-W52; Mon 2025-12-29 is ISO 2026-W01.
    a = ("w52", epoch(2025, 12, 28, 12, tz=DENVER))
    b = ("w01", epoch(2025, 12, 29, 12, tz=DENVER))
    c = ("w02", epoch(2026, 1, 6, 12, tz=DENVER))
    kept, _ = sel([a, b, c], w=2)
    assert set(kept) == {"w01", "w02"}


def test_month_boundary_local():
    nov = ("nov", epoch(2026, 11, 30, 23, 59, 59, DENVER))
    dec = ("dec", epoch(2026, 12, 1, 0, 0, 0, DENVER))
    kept, _ = sel([nov, dec], m=2)
    assert set(kept) == {"nov", "dec"}
    kept, cands = sel([nov, dec], m=1)
    assert set(kept) == {"dec"} and cands == ["nov"]
    # 2026-12-01 05:00 UTC is still Nov 30 in Denver: one November snapshot, not December.
    kept, _ = sel([("x", epoch(2026, 12, 1, 5)), ("y", epoch(2026, 12, 1, 8))], m=2)
    assert set(kept) == {"x", "y"}


def test_buckets_union_and_counts_of_zero_or_none_keep_nothing_extra():
    snaps = [(f"s{i}", epoch(2026, 12, 1 + i)) for i in range(18)]
    kept, cands = sel(snaps, d=None, w=None, m=None)
    assert set(kept) == {"s17"} and len(cands) == 17, "only the newest is protected"
    kept, _ = sel(snaps, d=0, w=0, m=0)
    assert set(kept) == {"s17"}
    kept, _ = sel(snaps, d=1, w=1, m=1)
    assert kept == {"s17": {"day", "week", "month", "newest"}}


@pytest.mark.asyncio
async def test_each_child_of_a_recursive_task_is_selected_separately(fake):
    for ds, offset in ((ROOT, 0), (ROOT + "/a", 10), (ROOT + "/b", 20)):
        for i in range(5):
            fake.add(ds, f"s{i}", epoch(2026, 12, 18, 12) - (i + offset) * 86400)
    result = await sr.plan_task(mk_task(recursive=True, keep_weekly=0, keep_monthly=0, keep_daily=2), SOURCE)
    plans = {p.dataset: p for p in result["datasets"]}
    assert set(plans) == {ROOT, ROOT + "/a", ROOT + "/b"}
    for p in plans.values():
        assert [n for n, _ in p.kept] == ["s1", "s0"] and p.candidates == ["s4", "s3", "s2"]
    await sr.apply_task(mk_task(recursive=True, keep_weekly=0, keep_monthly=0, keep_daily=2),
                        SOURCE, emitter()[1], None, "after_transfer")
    assert [c[2].partition("@")[0] for c in fake.destroys] == [ROOT, ROOT + "/a", ROOT + "/b"], \
        "one destroy call per dataset"


@pytest.mark.asyncio
async def test_a_non_recursive_task_lists_only_its_root(fake):
    for ds in (ROOT, ROOT + "/child"):
        for i in range(3):
            fake.add(ds, f"s{i}", epoch(2026, 12, 18) - i * 86400)
    result = await sr.plan_task(mk_task(recursive=False), SOURCE)
    assert [p.dataset for p in result["datasets"]] == [ROOT]
    assert all("-r" not in c for c in fake.calls if c[0] == "zfs")


# ---------------------------------------------------------------------------
# 3. Protections: one test each
# ---------------------------------------------------------------------------

def protect_fixture(fake):
    """Ten dailies; keep 0/0/0 so ONLY protections can keep anything."""
    for i in range(10):
        fake.add(ROOT, f"s{i}", epoch(2026, 12, 18) - i * 86400)


NONE_KEPT = dict(keep_daily=0, keep_weekly=0, keep_monthly=0)


@pytest.mark.asyncio
async def test_the_newest_destination_snapshot_is_always_kept(fake):
    protect_fixture(fake)
    fake.src_fail = True
    result = await sr.plan_task(mk_task(**NONE_KEPT), SOURCE)
    (plan,) = result["datasets"]
    assert plan.kept == [("s0", ["newest"])] and len(plan.candidates) == 9


@pytest.mark.asyncio
async def test_the_newest_source_shared_snapshot_is_protected_by_guid_and_others_are_not(fake):
    protect_fixture(fake)
    # Source shares s3, s5 and s7 (by GUID; the source names them differently).
    fake.src[REMOTE] = [("renamed-3", "g-s3"), ("renamed-5", "g-s5"), ("renamed-7", "g-s7"),
                        ("only-on-source", "g-nowhere")]
    result = await sr.plan_task(mk_task(**NONE_KEPT), SOURCE)
    (plan,) = result["datasets"]
    kept = {n: set(r) for n, r in plan.kept}
    assert kept == {"s0": {"newest"}, "s3": {"common-base"}}, \
        "newest source-shared (s3) protected; the older shared s5/s7 are NOT"
    assert {"s5", "s7"} <= set(plan.candidates)


@pytest.mark.asyncio
async def test_a_held_snapshot_is_kept(fake):
    protect_fixture(fake)
    fake.dest[ROOT][4]["userrefs"] = 1
    (plan,) = (await sr.plan_task(mk_task(**NONE_KEPT), SOURCE))["datasets"]
    assert dict((n, set(r)) for n, r in plan.kept)["s4"] == {"hold"} and "s4" not in plan.candidates


@pytest.mark.asyncio
async def test_a_cloned_snapshot_is_kept(fake):
    protect_fixture(fake)
    fake.dest[ROOT][6]["clones"] = "cache/other/clone1"
    (plan,) = (await sr.plan_task(mk_task(**NONE_KEPT), SOURCE))["datasets"]
    assert dict((n, set(r)) for n, r in plan.kept)["s6"] == {"clone"} and "s6" not in plan.candidates


@pytest.mark.asyncio
async def test_a_dataset_with_a_resume_token_is_skipped_and_nothing_is_destroyed(fake):
    protect_fixture(fake)
    fake.tokens[ROOT] = "1-abc"
    out, emit = emitter()
    result = await sr.apply_task(mk_task(**NONE_KEPT), SOURCE, emit, None, "after_transfer")
    assert result["datasets"][0].skipped == "resume-token-set"
    assert fake.destroys == [] and len(fake.remaining(ROOT)) == 10
    assert any("skipped" in line for line in out)


@pytest.mark.asyncio
async def test_a_child_with_a_resume_token_does_not_skip_its_siblings(fake):
    for ds in (ROOT, ROOT + "/kid"):
        for i in range(4):
            fake.add(ds, f"s{i}", epoch(2026, 12, 18) - i * 86400)
    fake.tokens[ROOT + "/kid"] = "1-abc"
    await sr.apply_task(mk_task(recursive=True, **NONE_KEPT), SOURCE, emitter()[1], None, "x")
    assert fake.remaining(ROOT) == {"s0"} and len(fake.remaining(ROOT + "/kid")) == 4


@pytest.mark.asyncio
async def test_a_dataset_missing_from_the_token_listing_is_skipped(fake):
    protect_fixture(fake)
    orig = fake.__call__

    async def no_tokens(argv, deadline):
        if argv[:2] == ["zfs", "get"]:
            fake.calls.append(list(argv))
            return 0, ""
        return await orig(argv, deadline)

    sr_run = sr.run_command
    try:
        sr.run_command = no_tokens
        (plan,) = (await sr.plan_task(mk_task(**NONE_KEPT), SOURCE))["datasets"]
    finally:
        sr.run_command = sr_run
    assert plan.skipped == "resume-token-unknown" and plan.candidates == []


@pytest.mark.asyncio
async def test_an_unsafe_snapshot_name_is_never_a_candidate(fake):
    fake.add(ROOT, "old,evil", epoch(2026, 12, 1))
    fake.add(ROOT, "old%x", epoch(2026, 12, 2))
    fake.add(ROOT, "fine", epoch(2026, 12, 3))
    fake.add(ROOT, "newest", epoch(2026, 12, 18))
    (plan,) = (await sr.plan_task(mk_task(**NONE_KEPT), SOURCE))["datasets"]
    assert plan.candidates == ["fine"]
    assert {n for n, r in plan.kept if r == ["unsafe-name"]} == {"old,evil", "old%x"}


@pytest.mark.asyncio
async def test_a_listing_failure_destroys_nothing(fake, monkeypatch):
    protect_fixture(fake)

    async def broken(argv, deadline):
        fake.calls.append(list(argv))
        return 1, "boom"

    monkeypatch.setattr(sr, "run_command", broken)
    with pytest.raises(RuntimeError):
        await sr.apply_task(mk_task(**NONE_KEPT), SOURCE, emitter()[1], None, "x")
    assert fake.destroys == []


# ---------------------------------------------------------------------------
# 4. Destroy argv and logging
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_destroy_argv_is_a_literal_comma_list_one_dataset_per_call_at_most_50(fake):
    for ds in (ROOT, ROOT + "/kid"):
        for i in range(120):
            fake.add(ds, f"s{i:03d}", epoch(2026, 6, 1) + i * 3600)
    out, emit = emitter()
    await sr.apply_task(mk_task(recursive=True, **NONE_KEPT), SOURCE, emit, None, "after_transfer")
    assert len(fake.destroys) == 6, "119 candidates per dataset -> 50 + 50 + 19, twice"
    seen = {ROOT: [], ROOT + "/kid": []}
    for argv in fake.destroys:
        assert len(argv) == 3 and argv[:2] == ["zfs", "destroy"], "no flags at all"
        ds, at, names = argv[2].partition("@")
        assert at == "@" and ds in seen
        listed = names.split(",")
        assert 1 <= len(listed) <= sr.MAX_NAMES_PER_DESTROY
        assert "%" not in argv[2] and not any(a.startswith("-") for a in argv)
        seen[ds] += listed
    for ds, listed in seen.items():
        assert sorted(listed) == [f"s{i:03d}" for i in range(119)], "every candidate exactly once"
    # every destroyed name is in the run log
    for ds in seen:
        for i in range(119):
            assert f"destroyed {ds}@s{i:03d}\n" in out


def test_destroy_argvs_rejects_unsafe_names_and_chunks():
    argvs = sr.destroy_argvs(ROOT, [f"n{i}" for i in range(101)])
    assert [len(a[2].partition("@")[2].split(",")) for a in argvs] == [50, 50, 1]
    for bad in ("a%b", "a,b", "a b", "-r", "a@b", "", "a/b"):
        with pytest.raises(ValueError):
            sr.destroy_argvs(ROOT, ["ok", bad])


@pytest.mark.asyncio
async def test_a_failed_destroy_is_logged_and_does_not_hide_the_others(fake):
    protect_fixture(fake)
    out, emit = emitter()
    real = fake.__call__

    async def flaky(argv, deadline):
        if argv[:2] == ["zfs", "destroy"]:
            fake.calls.append(list(argv))
            return 1, "dataset is busy"
        return await real(argv, deadline)

    sr.run_command = flaky
    try:
        await sr.apply_task(mk_task(**NONE_KEPT), SOURCE, emit, None, "x")
    finally:
        sr.run_command = fake
    assert any("rc=1 dataset is busy" in line for line in out)
    assert not any(line.startswith("destroyed ") for line in out), "a failed destroy logs no destroyed names"


# ---------------------------------------------------------------------------
# 5. When it runs (the runner)
# ---------------------------------------------------------------------------

def setup_run(engine, tmp_path, monkeypatch, syncoid_body, **task_fields):
    task = make_syncoid_task(engine, tmp_path)
    with Session(engine) as session:
        stored = session.get(Task, task.id)
        for k, v in task_fields.items():
            setattr(stored, k, v)
        session.add(stored)
        session.commit()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "syncoid").write_text(f"#!/bin/sh\n{syncoid_body}\n")
    (bin_dir / "syncoid").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:/bin:/usr/bin")
    monkeypatch.setattr(runner.settings, "run_timeout_seconds", 30)
    return task


async def run_to_end(engine, task):
    admission = await runner.admit_run(task.id)
    run_id = admission.accepted_run_id()
    execution = runner.start_admitted_run(run_id)
    try:
        run = await wait_for_state(engine, run_id, (RunState.failed, RunState.success, RunState.cancelled))
    finally:
        await asyncio.gather(execution, return_exceptions=True)
    return run


def retention_world(fake, tmp_path):
    for i in range(10):
        fake.add(ROOT, f"s{i}", epoch(2026, 12, 18) - i * 86400)
    timeline = tmp_path / "timeline"
    timeline.write_text("")

    def note(argv):
        if argv[:2] == ["zfs", "destroy"]:
            with open(timeline, "a") as fh:
                fh.write("destroy\n")

    fake.hook = note
    return timeline


def low_probe(monkeypatch, available):
    async def probe(chain, timeout):
        return capacity.ProbeResult(
            {name: capacity.DatasetStat(available=available) for name in chain}, capacity.due._now())
    monkeypatch.setattr(capacity, "probe_datasets", probe)


@pytest.mark.asyncio
async def test_retention_runs_after_every_successful_transfer(sqlite_engine, tmp_path, monkeypatch, fake):
    task = setup_run(sqlite_engine, tmp_path, monkeypatch, "echo sent",
                     keep_daily=1, keep_weekly=0, keep_monthly=0)
    retention_world(fake, tmp_path)
    run = await run_to_end(sqlite_engine, task)
    assert run.state == RunState.success
    assert fake.remaining(ROOT) == {"s0"}
    log = (runner.settings.log_dir / run.log_filename).read_text()
    assert "# retention (after_transfer)" in log and "destroyed cache/docker_remote/eel@s9" in log


@pytest.mark.asyncio
async def test_a_hung_source_listing_does_not_fail_a_verified_transfer(sqlite_engine, tmp_path, monkeypatch, fake):
    monkeypatch.setattr(sr, "SOURCE_LISTING_TIMEOUT", 0.2)
    task = setup_run(sqlite_engine, tmp_path, monkeypatch, "echo sent",
                     keep_daily=1, keep_weekly=0, keep_monthly=0)
    retention_world(fake, tmp_path)
    fake.src_hang = True
    run = await run_to_end(sqlite_engine, task)
    assert run.state == RunState.success, "the verified backup stays a success"
    assert fake.remaining(ROOT) == {"s0"}, "retention still ran by its own rules"


@pytest.mark.asyncio
async def test_the_recovery_pass_completes_and_releases_the_destination_when_the_source_hangs(
        sqlite_engine, tmp_path, monkeypatch, fake):
    monkeypatch.setattr(sr, "SOURCE_LISTING_TIMEOUT", 0.2)
    task = setup_run(sqlite_engine, tmp_path, monkeypatch, "echo sent",
                     keep_daily=1, keep_weekly=0, keep_monthly=0)
    retention_world(fake, tmp_path)
    fake.src_hang = True
    low_probe(monkeypatch, 1000)
    admission = await runner.admit_run(task.id)
    assert not admission.accepted
    for _ in range(300):
        if fake.remaining(ROOT) == {"s0"}:
            break
        await asyncio.sleep(0.05)
    assert fake.remaining(ROOT) == {"s0"}
    for _ in range(100):
        if task.id not in runner._recovery_tasks:
            break
        await asyncio.sleep(0.05)
    assert task.id not in runner._recovery_tasks, "the pass finished instead of hanging"
    assert not runner._active_destinations, "the destination exclusion was released"


@pytest.mark.asyncio
async def test_retention_off_when_all_three_are_null_and_legacy_prune_still_runs(
        sqlite_engine, tmp_path, monkeypatch, fake):
    task = setup_run(sqlite_engine, tmp_path, monkeypatch, "echo sent", prune_keep_hourly=1)
    retention_world(fake, tmp_path)
    legacy = []

    async def spy(dataset, keep, log_path, deadline=None):
        legacy.append((dataset, keep))

    monkeypatch.setattr(runner, "_prune_zfs_hourly", spy)
    run = await run_to_end(sqlite_engine, task)
    assert run.state == RunState.success
    assert legacy == [(ROOT, 1)]
    assert fake.calls == [], "no retention command of any kind when retention is off"


@pytest.mark.asyncio
async def test_the_new_retention_replaces_the_legacy_prune_for_tasks_that_set_it(
        sqlite_engine, tmp_path, monkeypatch, fake):
    task = setup_run(sqlite_engine, tmp_path, monkeypatch, "echo sent",
                     prune_keep_hourly=1, keep_daily=1, keep_weekly=0, keep_monthly=0)
    retention_world(fake, tmp_path)

    async def boom(*a, **k):
        raise AssertionError("legacy prune must not run when retention is set")

    monkeypatch.setattr(runner, "_prune_zfs_hourly", boom)
    run = await run_to_end(sqlite_engine, task)
    assert run.state == RunState.success and fake.remaining(ROOT) == {"s0"}
    assert runner.prune_scope(mk_task(prune_keep_hourly=3)) is None


@pytest.mark.asyncio
async def test_low_destination_space_runs_retention_before_the_transfer(
        sqlite_engine, tmp_path, monkeypatch, fake):
    marker = tmp_path / "timeline"
    task = setup_run(sqlite_engine, tmp_path, monkeypatch, f"echo syncoid >> {marker}",
                     keep_daily=1, keep_weekly=0, keep_monthly=0)
    retention_world(fake, tmp_path)
    low_probe(monkeypatch, 50 << 30)  # 50 GiB: above the 1 GiB admission floor, below the 200 GiB alert floor
    run = await run_to_end(sqlite_engine, task)
    assert run.state == RunState.success
    lines = marker.read_text().split()
    assert lines[0] == "destroy" and "syncoid" in lines and lines.index("syncoid") > lines.index("destroy"), \
        f"retention must precede the transfer: {lines}"
    log = (runner.settings.log_dir / run.log_filename).read_text()
    assert "# retention (low_space)" in log


@pytest.mark.asyncio
async def test_ample_destination_space_does_not_run_retention_before_the_transfer(
        sqlite_engine, tmp_path, monkeypatch, fake):
    marker = tmp_path / "timeline"
    task = setup_run(sqlite_engine, tmp_path, monkeypatch, f"echo syncoid >> {marker}",
                     keep_daily=1, keep_weekly=0, keep_monthly=0)
    retention_world(fake, tmp_path)
    low_probe(monkeypatch, 5000 << 30)
    await run_to_end(sqlite_engine, task)
    assert marker.read_text().split()[0] == "syncoid", "no pre-transfer retention while space is ample"


@pytest.mark.asyncio
@pytest.mark.parametrize("stderr,exit_code", [
    ("echo 'cannot receive new filesystem stream: out of space' >&2; sleep 30", 1),   # proven fatal receive
    ("echo 'No space left on device (28)' >&2; exit 1", 1),                           # plain failed transfer
])
async def test_the_out_of_space_failure_path_runs_retention(
        sqlite_engine, tmp_path, monkeypatch, fake, stderr, exit_code):
    task = setup_run(sqlite_engine, tmp_path, monkeypatch, stderr,
                     keep_daily=1, keep_weekly=0, keep_monthly=0)
    retention_world(fake, tmp_path)
    run = await run_to_end(sqlite_engine, task)
    assert run.state == RunState.failed, "the transfer still fails: retention never turns it into success"
    assert fake.remaining(ROOT) == {"s0"}, "a full replica recovers without a successful transfer"
    log = (runner.settings.log_dir / run.log_filename).read_text()
    assert "# retention (out_of_space)" in log
    assert "enospc" in run.diagnostic


@pytest.mark.asyncio
async def test_an_ordinary_failure_does_not_run_retention(sqlite_engine, tmp_path, monkeypatch, fake):
    task = setup_run(sqlite_engine, tmp_path, monkeypatch, "echo 'connection refused' >&2; exit 1",
                     keep_daily=1, keep_weekly=0, keep_monthly=0)
    retention_world(fake, tmp_path)
    run = await run_to_end(sqlite_engine, task)
    assert run.state == RunState.failed
    assert fake.calls == [] and len(fake.remaining(ROOT)) == 10


@pytest.mark.asyncio
async def test_a_destination_too_full_to_admit_still_recovers_by_itself(
        sqlite_engine, tmp_path, monkeypatch, fake):
    task = setup_run(sqlite_engine, tmp_path, monkeypatch, "echo sent",
                     keep_daily=1, keep_weekly=0, keep_monthly=0)
    retention_world(fake, tmp_path)
    low_probe(monkeypatch, 1000)  # below capacity_min_free_bytes: admission refuses
    admission = await runner.admit_run(task.id)
    assert not admission.accepted and admission.reason == capacity.WAIT_REASON
    for _ in range(200):
        if fake.remaining(ROOT) == {"s0"}:
            break
        await asyncio.sleep(0.05)
    assert fake.remaining(ROOT) == {"s0"}
    assert [c for c in fake.destroys], "the destroy came from the retention-only recovery pass"


@pytest.mark.asyncio
async def test_a_blocked_destination_without_retention_does_not_touch_snapshots(
        sqlite_engine, tmp_path, monkeypatch, fake):
    task = setup_run(sqlite_engine, tmp_path, monkeypatch, "echo sent")
    retention_world(fake, tmp_path)
    low_probe(monkeypatch, 1000)
    admission = await runner.admit_run(task.id)
    await asyncio.sleep(0.2)
    assert not admission.accepted and fake.calls == []


# ---------------------------------------------------------------------------
# 6/7. API
# ---------------------------------------------------------------------------

def client_and_auth():
    from fastapi.testclient import TestClient

    from pullbackup.main import app
    from test_run_admission import TEST_HTTP_PASSWORD, TEST_HTTP_USERNAME

    return TestClient(app), (TEST_HTTP_USERNAME, TEST_HTTP_PASSWORD)


def task_body(**over):
    return {"name": "n", "source_id": 1, "remote_path": REMOTE, "local_path": ROOT, "cron": "0 3 * * *",
            "task_type": "syncoid", **over}


@pytest.mark.parametrize("field", ["keep_daily", "keep_weekly", "keep_monthly"])
def test_negative_counts_are_rejected_with_422_and_zero_and_null_are_accepted(sqlite_engine, field):
    client, auth = client_and_auth()
    (task,) = create_source_tasks(sqlite_engine, count=1)
    body = task_body(source_id=task.source_id)
    bad = client.post("/api/tasks", json={**body, field: -1}, auth=auth)
    assert bad.status_code == 422
    assert client.post("/api/tasks", json={**body, field: 0}, auth=auth).status_code == 201
    assert client.post("/api/tasks", json={**body, field: None, "name": "m"}, auth=auth).status_code == 201


def test_the_forbidden_flag_is_a_422_at_the_api(sqlite_engine):
    client, auth = client_and_auth()
    (task,) = create_source_tasks(sqlite_engine, count=1)
    r = client.post("/api/tasks", json=task_body(source_id=task.source_id,
                                                 syncoid_extra_args="--delete-target-snapshots"), auth=auth)
    assert r.status_code == 422


def test_retention_preview_returns_kept_with_reasons_and_candidates_and_destroys_nothing(
        sqlite_engine, tmp_path, fake):
    client, auth = client_and_auth()
    task = make_syncoid_task(sqlite_engine, tmp_path)
    for i in range(10):
        fake.add(ROOT, f"s{i}", epoch(2026, 12, 18) - i * 86400)
    fake.src[REMOTE] = [("renamed", "g-s4")]
    r = client.post(f"/api/tasks/{task.id}/retention/preview",
                    json={"keep_daily": 1, "keep_weekly": 0, "keep_monthly": 0}, auth=auth)
    assert r.status_code == 200, r.text
    body = r.json()
    (ds,) = body["datasets"]
    assert ds["dataset"] == ROOT and ds["skipped"] is None and body["source_listing"] is True
    assert {k["name"]: k["reasons"] for k in ds["kept"]} == {"s0": ["day", "newest"], "s4": ["common-base"]}
    assert ds["candidates"] == ["s9", "s8", "s7", "s6", "s5", "s3", "s2", "s1"]
    assert fake.destroys == [], "preview issues no destroy"
    assert "zfs destroy" not in r.text and "argv" not in r.text
    assert len(fake.remaining(ROOT)) == 10


def test_retention_preview_without_a_body_uses_the_stored_counts_and_requires_some(
        sqlite_engine, tmp_path, fake):
    client, auth = client_and_auth()
    task = make_syncoid_task(sqlite_engine, tmp_path)
    fake.add(ROOT, "s0", epoch(2026, 12, 18))
    assert client.post(f"/api/tasks/{task.id}/retention/preview", auth=auth).status_code == 400
    with Session(sqlite_engine) as s:
        t = s.get(Task, task.id)
        t.keep_daily = 1
        s.add(t)
        s.commit()
    assert client.post(f"/api/tasks/{task.id}/retention/preview", auth=auth).status_code == 200
    assert client.post("/api/tasks/9999/retention/preview", auth=auth).status_code == 404
    bad = client.post(f"/api/tasks/{task.id}/retention/preview", json={"keep_daily": -3}, auth=auth)
    assert bad.status_code == 422


def test_retention_preview_requires_authentication(sqlite_engine):
    from fastapi.testclient import TestClient

    from pullbackup.main import app

    assert TestClient(app).post("/api/tasks/1/retention/preview").status_code == 401


# ---------------------------------------------------------------------------
# 9. Low-space alert
# ---------------------------------------------------------------------------

GIB = 1 << 30


class Probe:
    def __init__(self, available=None, error=None):
        self.available, self.error = available, error

    async def __call__(self, chain, timeout):
        if self.error:
            raise self.error
        return capacity.ProbeResult(
            {name: capacity.DatasetStat(available=self.available) for name in chain}, capacity.due._now())


def seed_runs(engine, task_id, sizes, start_hours=0):
    base = datetime(2026, 12, 1, tzinfo=timezone.utc) + timedelta(hours=start_hours)
    with Session(engine) as s:
        for i, size in enumerate(sizes):  # earlier index = older
            s.add(Run(task_id=task_id, state=RunState.success, started_at=base + timedelta(hours=i),
                      finished_at=base + timedelta(hours=i, minutes=5), bytes_transferred=size,
                      log_filename=f"x{start_hours + i}.log"))
        s.commit()


@pytest.mark.asyncio
async def test_low_space_notifies_once_entering_low_and_once_on_recovery(sqlite_engine, tmp_path):
    task = make_syncoid_task(sqlite_engine, tmp_path)
    with Session(sqlite_engine) as s:
        t = s.get(Task, task.id)
        t.notify_matrix = True
        s.add(t)
        s.commit()
    sent = []

    async def send(body):
        sent.append(body)

    probe = Probe()
    clock = datetime(2026, 12, 18, 12, tzinfo=timezone.utc)
    seq = [500, 100, 100, 150, 100, 300, 300]  # GiB; 200 GiB floor
    expected = [[], [(task.id, "low")], [], [], [], [(task.id, "recovered")], []]
    for avail, want in zip(seq, expected):
        probe.available = avail * GIB
        clock += timedelta(minutes=15)
        assert await capacity.low_space_sweep(probe=probe, now=clock, send=send) == want
    assert len(sent) == 2
    assert "LOW" in sent[0] and "recovered" in sent[1]


@pytest.mark.asyncio
async def test_low_space_respects_notify_matrix_but_still_tracks_state(sqlite_engine, tmp_path):
    task = make_syncoid_task(sqlite_engine, tmp_path)  # notify_matrix defaults to False
    sent = []

    async def send(body):
        sent.append(body)

    out = await capacity.low_space_sweep(probe=Probe(10 * GIB), now=datetime(2026, 12, 18, tzinfo=timezone.utc), send=send)
    assert out == [(task.id, "low")] and sent == []
    with Session(sqlite_engine) as s:
        assert capacity.low_space_state(s, s.get(Task, task.id)) is not None


@pytest.mark.asyncio
async def test_a_failed_probe_is_unknown_not_a_transition(sqlite_engine, tmp_path):
    make_syncoid_task(sqlite_engine, tmp_path)
    sent = []

    async def send(body):
        sent.append(body)

    now = datetime(2026, 12, 18, tzinfo=timezone.utc)
    await capacity.low_space_sweep(probe=Probe(10 * GIB), now=now, send=send)
    assert await capacity.low_space_sweep(probe=Probe(error=RuntimeError("x")), now=now, send=send) == []
    assert await capacity.low_space_sweep(probe=Probe(1000 * GIB), now=now, send=send) != []


def test_floor_is_the_larger_of_configured_and_twice_the_largest_of_the_last_ten(
        sqlite_engine, tmp_path, monkeypatch):
    task = make_syncoid_task(sqlite_engine, tmp_path)
    monkeypatch.setattr(settings, "low_space_floor_bytes", 200 * GIB)
    with Session(sqlite_engine) as s:
        t = s.get(Task, task.id)
        assert capacity.low_space_floor(s, t) == 200 * GIB, "no history: the configured floor"
    seed_runs(sqlite_engine, task.id, [900 * GIB] + [10 * GIB] * 10)  # the 900 GiB run is 11th newest
    with Session(sqlite_engine) as s:
        assert capacity.low_space_floor(s, s.get(Task, task.id)) == 200 * GIB, "older than the last ten: ignored"
    seed_runs(sqlite_engine, task.id, [150 * GIB], start_hours=100)  # newest: 2x150 = 300 GiB > 200
    with Session(sqlite_engine) as s:
        assert capacity.low_space_floor(s, s.get(Task, task.id)) == 300 * GIB
    monkeypatch.setattr(settings, "low_space_floor_bytes", 500 * GIB)
    with Session(sqlite_engine) as s:
        assert capacity.low_space_floor(s, s.get(Task, task.id)) == 500 * GIB, "configured wins when larger"


@pytest.mark.parametrize("text,expected", [
    ("Sending incremental p@a ... p@b (~ 34.4 MB):\n", int(34.4 * (1 << 20))),
    ("Sending oldest full snapshot p@a (~ 4.2 GB):\n", int(4.2 * (1 << 30))),
    ("Resuming interrupted zfs send/receive from p/a to q/a (~ 3 TB remaining):\n", 3 << 40),
    ("(~ 12 KB):\n(~ 1 GB):\n", 12 * 1024 + (1 << 30)),
    ("(~ 512 B):\n", 512),
    ("Sending incremental p@a ... p@b (~ UNKNOWN):\n", None),
    ("nothing announced\n", None),
    ("", None),
])
def test_syncoid_announced_send_sizes_are_summed(text, expected):
    assert runner._parse_syncoid_bytes(text) == expected


@pytest.mark.asyncio
async def test_a_real_syncoid_run_records_its_size_and_that_raises_the_floor(
        sqlite_engine, tmp_path, monkeypatch):
    """Bytes derived through the real run path (fake syncoid output -> Run -> floor)."""
    task = setup_run(sqlite_engine, tmp_path, monkeypatch,
                     "echo 'Sending incremental p@a ... p@b (~ 300 GB):'; echo sent")
    run = await run_to_end(sqlite_engine, task)
    assert run.state == RunState.success
    assert run.bytes_transferred == 300 * GIB
    monkeypatch.setattr(settings, "low_space_floor_bytes", 200 * GIB)
    with Session(sqlite_engine) as s:
        assert capacity.low_space_floor(s, s.get(Task, task.id)) == 600 * GIB


@pytest.mark.asyncio
async def test_a_big_recent_transfer_raises_the_floor_that_triggers_the_alert(sqlite_engine, tmp_path):
    task = make_syncoid_task(sqlite_engine, tmp_path)
    seed_runs(sqlite_engine, task.id, [300 * GIB])  # floor = 600 GiB
    out = await capacity.low_space_sweep(probe=Probe(400 * GIB), now=datetime(2026, 12, 18, tzinfo=timezone.utc),
                                         send=lambda b: asyncio.sleep(0))
    assert out == [(task.id, "low")], "400 GiB is above the 200 GiB default but below 2 x 300 GiB"


@pytest.mark.asyncio
async def test_the_low_space_advisory_is_visible_while_low_and_gone_after_recovery(sqlite_engine, tmp_path):
    task = make_syncoid_task(sqlite_engine, tmp_path)
    noop = lambda b: asyncio.sleep(0)  # noqa: E731
    now = datetime(2026, 12, 18, tzinfo=timezone.utc)

    def codes():
        with Session(sqlite_engine) as s:
            return {a.code for a in advisories.lint_task(s, s.get(Task, task.id))}

    assert capacity.LOW_SPACE_CODE not in codes()
    await capacity.low_space_sweep(probe=Probe(10 * GIB), now=now, send=noop)
    assert capacity.LOW_SPACE_CODE in codes()
    from pullbackup.api import tasks as tasks_api
    with Session(sqlite_engine) as s:
        out = tasks_api._to_out(s.get(Task, task.id), s)
    assert any(a.code == capacity.LOW_SPACE_CODE for a in out.advisories)
    await capacity.low_space_sweep(probe=Probe(1000 * GIB), now=now, send=noop)
    assert capacity.LOW_SPACE_CODE not in codes()


@pytest.mark.asyncio
async def test_a_disabled_task_shows_no_stale_low_space_advisory(sqlite_engine, tmp_path):
    task = make_syncoid_task(sqlite_engine, tmp_path)
    noop = lambda b: asyncio.sleep(0)  # noqa: E731
    await capacity.low_space_sweep(probe=Probe(10 * GIB), now=datetime(2026, 12, 18, tzinfo=timezone.utc), send=noop)

    def codes():
        with Session(sqlite_engine) as s:
            return {a.code for a in advisories.lint_task(s, s.get(Task, task.id))}

    assert capacity.LOW_SPACE_CODE in codes()
    with Session(sqlite_engine) as s:
        t = s.get(Task, task.id)
        t.enabled = False
        s.add(t)
        s.commit()
    assert capacity.LOW_SPACE_CODE not in codes()


# ---------------------------------------------------------------------------
# Why the source listing is unavailable (source_listing_error)
# ---------------------------------------------------------------------------

LONG = "HEAD-" + "x" * 900 + "-TAIL"


def _ssh_answers(fake, monkeypatch, answer):
    """Route only the ssh call to `answer(argv, deadline)`; zfs stays on the fake."""
    async def run(argv, deadline):
        if argv[0] == "ssh":
            return await answer(argv, deadline)
        return await fake(argv, deadline)
    monkeypatch.setattr(sr, "run_command", run)


async def _exit_255(argv, deadline):
    return 255, "ssh: " + LONG


async def _unparseable(argv, deadline):
    return 0, "pool0/docker/eel@a\n" + LONG + "\n"


async def _timeout(argv, deadline):
    raise runner.RunTimeout(LONG)


UNAVAILABLE = {"exit": _exit_255, "unparseable": _unparseable, "timeout": _timeout}


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", sorted(UNAVAILABLE))
async def test_unavailable_listing_logs_task_id_and_a_bounded_reason(fake, monkeypatch, caplog, kind):
    mixed_names(fake)
    _ssh_answers(fake, monkeypatch, UNAVAILABLE[kind])
    task = mk_task()
    task.id = 4242
    with caplog.at_level("WARNING"):
        result = await sr.plan_task(task, SOURCE, None)
    assert result["source_listing"] is False
    reason = result["source_listing_error"]
    assert reason and len(reason) <= sr.REASON_TAIL
    assert "-TAIL" in reason and "HEAD-" not in reason, "the TAIL of the text is kept"
    (rec,) = [r for r in caplog.records if r.levelname == "WARNING" and "4242" in r.getMessage()]
    assert reason in rec.getMessage()
    if kind == "exit":
        assert "255" in rec.getMessage()


async def _exit_255_silent(argv, deadline):
    return 255, ""


@pytest.mark.asyncio
async def test_silent_failure_still_gives_a_non_empty_reason_everywhere(fake, monkeypatch, caplog):
    mixed_names(fake)
    _ssh_answers(fake, monkeypatch, _exit_255_silent)
    task = mk_task()
    task.id = 4242
    with caplog.at_level("WARNING"):
        result = await sr.plan_task(task, SOURCE, None)
    reason = result["source_listing_error"]
    assert reason and "255" in reason and len(reason) <= sr.REASON_TAIL
    (rec,) = [r for r in caplog.records if r.levelname == "WARNING" and "4242" in r.getMessage()]
    assert reason in rec.getMessage()
    out, emit = emitter()
    await sr.apply_task(task, SOURCE, emit, None, "after_transfer")
    assert any(reason in line for line in out)


def test_silent_failure_preview_body_has_a_reason(sqlite_engine, tmp_path, fake, monkeypatch):
    client, auth = client_and_auth()
    task = make_syncoid_task(sqlite_engine, tmp_path)
    fake.add(ROOT, "s0", epoch(2026, 12, 18))
    _ssh_answers(fake, monkeypatch, _exit_255_silent)
    body = client.post(f"/api/tasks/{task.id}/retention/preview",
                       json={"keep_daily": 1, "keep_weekly": 0, "keep_monthly": 0}, auth=auth).json()
    assert body["source_listing"] is False and "255" in body["source_listing_error"]


@pytest.mark.asyncio
async def test_available_listing_has_no_error_and_is_not_logged(fake, caplog):
    mixed_names(fake)
    fake.src[REMOTE] = []
    with caplog.at_level("WARNING"):
        result = await sr.plan_task(mk_task(), SOURCE, None)
    assert result["source_listing"] is True and result["source_listing_error"] is None
    assert not [r for r in caplog.records if "source snapshot listing" in r.getMessage()]


@pytest.mark.asyncio
async def test_run_log_retention_line_carries_the_reason(fake):
    mixed_names(fake)
    fake.src_fail = True
    out, emit = emitter()
    await sr.apply_task(mk_task(), SOURCE, emit, None, "after_transfer")
    assert any("unavailable" in line and "connect to host failed" in line for line in out)


def test_preview_endpoint_reports_the_reason(sqlite_engine, tmp_path, fake, monkeypatch):
    client, auth = client_and_auth()
    task = make_syncoid_task(sqlite_engine, tmp_path)
    for i in range(3):
        fake.add(ROOT, f"s{i}", epoch(2026, 12, 18) - i * 86400)
    _ssh_answers(fake, monkeypatch, _exit_255)
    r = client.post(f"/api/tasks/{task.id}/retention/preview",
                    json={"keep_daily": 1, "keep_weekly": 0, "keep_monthly": 0}, auth=auth)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["source_listing"] is False
    assert body["source_listing_error"].endswith("-TAIL") and len(body["source_listing_error"]) <= sr.REASON_TAIL
    fake.src[REMOTE] = []
    monkeypatch.setattr(sr, "run_command", fake)
    ok = client.post(f"/api/tasks/{task.id}/retention/preview",
                     json={"keep_daily": 1, "keep_weekly": 0, "keep_monthly": 0}, auth=auth).json()
    assert ok["source_listing"] is True and ok["source_listing_error"] is None


# --- the source's non-interactive SSH PATH lacks the sbin directories --------

def _sh_ssh(sbin, calls):
    """A fake ssh: runs the remote command through a real `sh` whose PATH has
    only /usr/bin:/bin (no sbin), the way a non-interactive login does. A fake
    `zfs` exists only in `sbin`."""
    async def run(argv, deadline):
        import subprocess
        calls.append(list(argv))
        if argv[0] != "ssh":
            raise AssertionError(argv)
        p = subprocess.run(["/bin/sh", "-c", argv[-1]], capture_output=True, text=True,
                           env={"PATH": "/usr/bin:/bin"})
        return p.returncode, p.stdout + p.stderr
    return run


@pytest.mark.asyncio
@pytest.mark.parametrize("remote_ok", [True])
async def test_source_listing_finds_zfs_when_the_ssh_path_lacks_sbin(tmp_path, monkeypatch, remote_ok):
    sbin = tmp_path / "sbin"
    sbin.mkdir()
    z = sbin / "zfs"
    z.write_text('#!/bin/sh\nfor a; do last="$a"; done\nprintf "%s@s1\\tg1\\n" "$last"\n')
    z.chmod(0o755)
    monkeypatch.setattr(sr, "REMOTE_SBIN_DIRS", str(sbin))
    calls: list = []
    monkeypatch.setattr(sr, "run_command", _sh_ssh(sbin, calls))
    guids, err = await sr.list_source_guids(mk_task(), SOURCE, None)
    assert err is None and guids == {REMOTE: {"g1"}}
    assert calls[0][-1].endswith(f"-o name,guid -d 1 {REMOTE}")


@pytest.mark.asyncio
async def test_source_listing_without_zfs_anywhere_is_unavailable_and_fail_closed(tmp_path, monkeypatch):
    monkeypatch.setattr(sr, "REMOTE_SBIN_DIRS", str(tmp_path / "empty"))
    monkeypatch.setattr(sr, "run_command", _sh_ssh(None, []))
    guids, err = await sr.list_source_guids(mk_task(), SOURCE, None)
    assert guids is None and "exit 127" in err


@pytest.mark.asyncio
async def test_source_listing_still_validates_the_dataset(monkeypatch):
    calls: list = []
    monkeypatch.setattr(sr, "run_command", _sh_ssh(None, calls))
    bad = mk_task()
    bad.remote_path = "pool; touch /tmp/x"
    guids, err = await sr.list_source_guids(bad, SOURCE, None)
    assert guids is None and calls == []
