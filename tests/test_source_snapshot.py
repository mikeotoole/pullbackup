# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Mike O'Toole
"""rsync tasks that back up from the newest source ZFS snapshot (docs/source-snapshots.md).

Runs execute for real through `runner` against a stub `rsync` that emulates a
remote filesystem (a directory standing in for the source host): `--list-only`
lists a directory, a transfer copies the contents of a trailing-slash source
into the destination descriptor the runner passes (honouring `--delete`), and a
missing source exits 23. So where files land is decided by the argv and the
pinned directory the runner built, not by the test. The two behaviours that
only the real tool can show (a missing source deletes nothing; excludes match
the same way below a snapshot as below the live tree) are tested against the
real local `rsync`.
"""
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from pullbackup import db
from fastapi import HTTPException
from pullbackup.api.tasks import TaskIn, _verify_snapshot_source, create_task, update_task
from pullbackup.models import Run, RunState, Source, Task
from pullbackup.services import due, freshness, fs, kuma_sync, runner, source_snapshot as ss
from pydantic import ValidationError
from sqlmodel import Session, select

from test_due_work import clock  # noqa: F401  (fixture)
from test_run_admission import create_source_tasks, sqlite_engine  # noqa: F401

UTC = timezone.utc
DENVER = ZoneInfo("America/Denver")
NOW = datetime.now(UTC)
DATASET = "/mnt/pool0/gitea/"
SNAP = dict(source_snapshot_prefix="auto-", source_snapshot_max_age_hours=30)

STUB = r'''#!__PY__
import fcntl, json, os, shutil, stat, sys

args = sys.argv[1:]
with open(os.environ["STUB_LOG"], "a") as f:
    f.write(json.dumps(args) + "\n")
root = os.environ["STUB_REMOTE"]
specs = [x for x in args if "@" in x and ":" in x and not x.startswith("-")]
path = specs[-1].split(":", 1)[1]
real = root + path


def line(p, name):
    st = os.lstat(p)
    if stat.S_ISLNK(st.st_mode):
        return "lrwxrwxrwx %10d 2026/12/22 00:00:00 %s -> %s" % (1, name, os.readlink(p))
    if stat.S_ISDIR(st.st_mode):
        return "drwxr-xr-x          4,096 2026/12/22 00:00:00 " + name
    return "-rw-r--r-- %10d 2026/12/22 00:00:00 %s" % (st.st_size, name)


def fail_missing():
    sys.stderr.write('rsync: [sender] link_stat "%s" failed: No such file or directory (2)\n' % path)
    sys.stderr.write("rsync error: some files/attrs were not transferred (see previous errors) (code 23)\n")
    sys.exit(23)


if "--list-only" in args:
    over = json.loads(os.environ.get("STUB_LIST_OVERRIDES", "{}")).get("*")
    if over:
        sys.stdout.write(over.get("stdout", ""))
        sys.stderr.write(over.get("stderr", ""))
        sys.exit(over["code"])
    if not os.path.isdir(real):
        fail_missing()
    print("drwxr-xr-x          4,096 2026/12/22 00:00:00 .")
    for n in sorted(os.listdir(real)):
        if n != ".zfs":
            print(line(os.path.join(real, n), n))
    if os.environ.get("STUB_LIST_JUNK"):
        print("this is not a listing line")
    sys.exit(0)

# ---- a transfer: the source is a directory with a trailing slash
if not os.path.isdir(real):
    fail_missing()
fd = int(args[-1].split("/")[4])
if os.environ.get("STUB_TRANSFER_FAIL"):
    sys.stderr.write("rsync error: error in rsync protocol data stream (code 12)\n")
    sys.exit(12)
try:
    dest = os.readlink("/proc/self/fd/%d" % fd)
except OSError:
    dest = fcntl.fcntl(fd, fcntl.F_GETPATH, b"\0" * 1024).split(b"\0", 1)[0].decode()
names = [n for n in os.listdir(real) if n != ".zfs"]  # ZFS hides its control directory
for n in names:
    s, d = os.path.join(real, n), os.path.join(dest, n)
    if os.path.isdir(s):
        shutil.copytree(s, d, dirs_exist_ok=True)
    else:
        shutil.copy2(s, d)
if "--delete" in args:
    for n in os.listdir(dest):
        if n not in names:
            p = os.path.join(dest, n)
            shutil.rmtree(p) if os.path.isdir(p) else os.unlink(p)
'''


def stamp(prefix, when, tz=UTC):
    return f"{prefix}{when.astimezone(tz):%Y-%m-%d_%H-%M}"


@pytest.fixture
def remote(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stub = bin_dir / "rsync"
    stub.write_text(STUB.replace("__PY__", sys.executable))
    stub.chmod(0o755)
    root = tmp_path / "remote"
    (root / DATASET.strip("/")).mkdir(parents=True)
    monkeypatch.setenv("PATH", f"{bin_dir}:" + os.environ["PATH"])
    monkeypatch.setenv("STUB_REMOTE", str(root))
    monkeypatch.setenv("STUB_LOG", str(tmp_path / "calls.jsonl"))

    class Remote:
        pass

    r = Remote()
    r.root, r.dest, r.calls_file = root, tmp_path / "local-0", tmp_path / "calls.jsonl"

    def put(rel, text):
        p = root / rel.lstrip("/")
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)

    def snapshot(name, files, base=DATASET):
        for rel, text in files.items():
            put(f"{base}.zfs/snapshot/{name}/{rel}", text)

    def calls():
        if not r.calls_file.exists():
            return []
        return [json.loads(x) for x in r.calls_file.read_text().splitlines()]

    r.put, r.snapshot, r.calls = put, snapshot, calls
    return r


def configure(engine, **fields):
    (task,) = create_source_tasks(engine, count=1)
    with Session(engine) as s:
        t = s.get(Task, task.id)
        t.remote_path = fields.pop("remote_path", DATASET)
        for k, v in fields.items():
            setattr(t, k, v)
        s.add(t)
        s.commit()
        return t.id


async def execute(engine, task_id):
    admission = await runner.admit_run(task_id)
    run_id = admission.accepted_run_id()
    await runner.start_admitted_run(run_id)
    with Session(engine) as s:
        return s.get(Run, run_id)


def transfers(remote):
    return [c for c in remote.calls() if "--list-only" not in c]


def listings(remote):
    return [c for c in remote.calls() if "--list-only" in c]


def files(remote):
    if not remote.dest.exists():
        return None
    return {
        str(p.relative_to(remote.dest)): p.read_text() for p in sorted(remote.dest.rglob("*")) if p.is_file()
    }


def sentinel(remote):
    remote.dest.mkdir(parents=True, exist_ok=True)
    (remote.dest / "previous.txt").write_text("keep me")


# ------------------------------------------------------------ setting off


@pytest.mark.asyncio
async def test_setting_off_copies_the_live_folder_with_no_listing(sqlite_engine, remote):
    remote.put(f"{DATASET}live.txt", "live")
    remote.snapshot(stamp("auto-", NOW), {"snap.txt": "snap"})
    run = await execute(sqlite_engine, configure(sqlite_engine))
    assert run.state == RunState.success
    assert listings(remote) == []
    assert files(remote) == {"live.txt": "live"}
    assert run.source_snapshot == "" and run.source_snapshot_at is None
    (transfer,) = transfers(remote)
    assert transfer[-2] == f"backup@source.example:{DATASET}"  # the task's own remote_path


class _Pin:
    def fileno(self):
        return 5


@pytest.mark.parametrize("sudo", [False, True])
def test_setting_off_argv_is_the_legacy_argv(sudo):
    task = Task(
        name="t", source_id=1, remote_path="/r/", local_path="/l", cron="* * * * *",
        use_sudo=sudo, exclude_patterns="/x\n", aux_args="--partial",
    )
    assert task.source_snapshot_prefix == "" and task.source_snapshot_max_age_hours is None
    assert task.source_snapshot_tz == "UTC" and not ss.enabled(task)
    src = Source(id=1, name="s", user="u", host="h.example", ssh_key_path="/k")
    ssh = "ssh -i /k -p 22 -o StrictHostKeyChecking=accept-new -o BatchMode=yes -o ServerAliveInterval=30"
    expected = ["rsync", "-a", "-z", "--info=stats2,progress2", "--delay-updates", "--exclude=/x"]
    expected += ["--rsync-path=sudo /usr/bin/rsync"] if sudo else []
    expected += ["--partial", "-e", ssh, "u@h.example:/r/", "/proc/self/fd/5/"]
    assert runner.build_rsync_args(task, src, destination=_Pin()) == expected


def test_migration_is_additive(tmp_path, monkeypatch):
    from sqlalchemy import create_engine

    path = tmp_path / "old.db"
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE task (id INTEGER PRIMARY KEY, name VARCHAR)")
    con.execute("INSERT INTO task (name) VALUES ('keep')")
    con.execute("CREATE TABLE run (id INTEGER PRIMARY KEY, task_id INTEGER)")
    con.execute("INSERT INTO run (task_id) VALUES (1)")
    con.commit()
    con.close()
    engine = create_engine(f"sqlite:///{path}")
    monkeypatch.setattr(db, "engine", engine)
    db._ensure_columns()
    db._ensure_columns()  # idempotent
    with engine.connect() as c:
        t = c.exec_driver_sql(
            "SELECT name, source_snapshot_prefix, source_snapshot_max_age_hours, source_snapshot_tz FROM task"
        ).fetchall()
        r = c.exec_driver_sql("SELECT task_id, source_snapshot, source_snapshot_at FROM run").fetchall()
    assert t == [("keep", "", None, "UTC")]
    assert r == [(1, "", None)]


# ------------------------------------------------------------ setting on


@pytest.mark.asyncio
async def test_dataset_root_syncs_only_the_newest_snapshot(sqlite_engine, remote):
    newest = stamp("auto-", NOW - timedelta(hours=3))
    remote.put(f"{DATASET}live.txt", "live-only")
    remote.snapshot(stamp("auto-", NOW - timedelta(hours=27)), {"old.txt": "old"})
    remote.snapshot(newest, {"snap.txt": "snap", "sub/deep.txt": "deep"})
    remote.snapshot(stamp("other-", NOW - timedelta(hours=1)), {"other.txt": "other"})
    run = await execute(sqlite_engine, configure(sqlite_engine, **SNAP))
    assert run.state == RunState.success, run.error_message
    assert files(remote) == {"snap.txt": "snap", "sub/deep.txt": "deep"}  # not live, not an older snapshot
    assert run.source_snapshot == newest
    want = datetime.strptime(newest, "auto-%Y-%m-%d_%H-%M").replace(tzinfo=UTC)
    assert run.source_snapshot_at.replace(tzinfo=UTC) == want
    (transfer,) = transfers(remote)
    assert transfer[-2] == f"backup@source.example:{DATASET}.zfs/snapshot/{newest}/"
    log = (runner.settings.log_dir / run.log_filename).read_text()
    assert f"# source snapshot selected: {newest} (taken " in log


@pytest.mark.asyncio
async def test_delete_removes_what_the_snapshot_lacks(sqlite_engine, remote):
    remote.snapshot(stamp("auto-", NOW - timedelta(hours=1)), {"snap.txt": "snap"})
    sentinel(remote)
    run = await execute(sqlite_engine, configure(sqlite_engine, delete=True, **SNAP))
    assert run.state == RunState.success, run.error_message
    assert files(remote) == {"snap.txt": "snap"}


# ------------------------------------------------------------ fail closed


def put_old(remote):
    remote.snapshot(stamp("auto-", NOW - timedelta(hours=31)), {"a": "a"})


def put_future(remote):
    remote.snapshot(stamp("auto-", NOW + timedelta(hours=2)), {"a": "a"})


def put_none(remote):
    remote.snapshot(stamp("other-", NOW), {"a": "a"})


def put_nothing(remote):
    pass


def put_unparseable(remote):
    remote.snapshot(stamp("auto-", NOW - timedelta(hours=1)), {"a": "a"})
    remote.snapshot("auto-yesterday", {"a": "a"})


def put_invalid_date(remote):
    remote.snapshot("auto-2026-13-45_99-99", {"a": "a"})


def put_dst_gap(remote):
    remote.snapshot("auto-2026-03-08_02-30", {"a": "a"})  # does not exist in America/Denver


def put_file_not_dir(remote):
    remote.put(f"{DATASET}.zfs/snapshot/{stamp('auto-', NOW - timedelta(hours=1))}", "a file")


def put_fine(remote):
    remote.snapshot(stamp("auto-", NOW - timedelta(hours=1)), {"a": "a"})


def junk(monkeypatch):
    monkeypatch.setenv("STUB_LIST_JUNK", "1")


def partial_listing():
    """A valid newest snapshot line: a failed listing must not be believed even then."""
    return f"drwxr-xr-x          4,096 2026/12/22 00:00:00 {stamp('auto-', NOW - timedelta(hours=1))}\n"


def ssh_refused(monkeypatch):
    monkeypatch.setenv(
        "STUB_LIST_OVERRIDES",
        json.dumps({"*": {"code": 255, "stdout": partial_listing(),
                          "stderr": "ssh: connect to host source.example: Connection refused\n"}}),
    )


def permission_denied(monkeypatch):
    monkeypatch.setenv(
        "STUB_LIST_OVERRIDES",
        json.dumps({"*": {"code": 23, "stdout": partial_listing(),
                          "stderr": 'rsync: [sender] opendir "x" failed: Permission denied (13)\n'}}),
    )


def missing_catalogue(monkeypatch):
    monkeypatch.setenv(
        "STUB_LIST_OVERRIDES",
        json.dumps({"*": {"code": 23, "stdout": partial_listing(),
                          "stderr": 'rsync: link_stat "x" failed: No such file or directory (2)\n'}}),
    )


# name -> (what to put in the fake remote, extra task fields, monkeypatch hook, listings expected)
FAILURES = {
    "no_snapshots_at_all": (put_nothing, {}, None, 1),
    "no_matching_prefix": (put_none, {}, None, 1),
    "too_old": (put_old, {}, None, 1),
    "dated_in_the_future": (put_future, {}, None, 1),
    "unparseable_name": (put_unparseable, {}, None, 1),
    "invalid_date": (put_invalid_date, {}, None, 1),
    "time_that_does_not_exist": (put_dst_gap, {"source_snapshot_tz": "America/Denver"}, None, 1),
    "newest_is_a_file": (put_file_not_dir, {}, None, 1),
    "listing_line_not_understood": (put_fine, {}, junk, 1),
    "ssh_listing_failure": (put_fine, {}, ssh_refused, 1),
    "permission_denied_listing": (put_fine, {}, permission_denied, 1),
    "catalogue_missing_not_diagnosed": (put_fine, {}, missing_catalogue, 1),
    # a subdirectory has no `.zfs`: the one listing fails, nothing climbs to the dataset above
    "subdirectory_has_no_catalogue": (put_fine, {"remote_path": DATASET + "sub/"}, None, 1),
    # stored configurations the API would refuse: fail before any listing or transfer
    "stored_no_trailing_slash": (put_fine, {"remote_path": DATASET.rstrip("/")}, None, 0),
    "stored_dot_slash_marker": (put_fine, {"remote_path": "/mnt/pool0/./gitea/"}, None, 0),
    "stored_dotdot": (put_fine, {"remote_path": "/mnt/pool0/../pool0/gitea/"}, None, 0),
    "stored_relative_path": (put_fine, {"remote_path": "mnt/pool0/gitea/"}, None, 0),
    "stored_R": (put_fine, {"aux_args": "-R"}, None, 0),
    "stored_relative": (put_fine, {"aux_args": "--relative"}, None, 0),
    "stored_rsync_path": (put_fine, {"aux_args": "--rsync-path=/bin/rsync"}, None, 0),
    "stored_rsync_path_separate": (put_fine, {"aux_args": "--rsync-path /bin/rsync"}, None, 0),
    "stored_link_following": (put_fine, {"aux_args": "-L"}, None, 0),
    # no-copy modes exit 0 without copying: refused, never a "successful" snapshot backup
    "stored_dry_run": (put_fine, {"aux_args": "--dry-run"}, None, 0),
    "stored_dry_run_short": (put_fine, {"aux_args": "-n"}, None, 0),
    "stored_dry_run_in_cluster": (put_fine, {"aux_args": "-avn"}, None, 0),
    "stored_dry_run_abbreviated": (put_fine, {"aux_args": "--dry"}, None, 0),
    "stored_list_only": (put_fine, {"aux_args": "--list-only"}, None, 0),
    "stored_only_write_batch": (put_fine, {"aux_args": "--only-write-batch=/tmp/b"}, None, 0),
    "stored_bad_zone": (put_fine, {"source_snapshot_tz": "Mars/Olympus"}, None, 0),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("case", sorted(FAILURES))
async def test_every_failure_fails_closed_with_no_transfer_and_the_destination_unchanged(
    sqlite_engine, remote, monkeypatch, case
):
    put, extra, hook, expected_listings = FAILURES[case]
    put(remote)
    if hook:
        hook(monkeypatch)
    sentinel(remote)
    run = await execute(sqlite_engine, configure(sqlite_engine, delete=True, **{**SNAP, **extra}))
    assert run.state == RunState.failed
    assert run.error_message.startswith("source snapshot: ")
    assert transfers(remote) == []  # nothing was launched, so no --delete ran
    assert len(listings(remote)) == expected_listings
    assert files(remote) == {"previous.txt": "keep me"}
    assert run.source_snapshot == "" and run.source_snapshot_at is None  # no claim of data


@pytest.mark.asyncio
async def test_a_failed_run_reports_no_snapshot_and_no_data_time(sqlite_engine, remote):
    remote.snapshot(stamp("auto-", NOW - timedelta(hours=1)), {"a": "a"})
    task_id = configure(sqlite_engine, **SNAP)
    shutil.rmtree(remote.root / DATASET.strip("/") / ".zfs" / "snapshot" / stamp("auto-", NOW - timedelta(hours=1)))
    # the catalogue now lists nothing, so the run fails; freshness has no success to report
    run = await execute(sqlite_engine, task_id)
    assert run.state == RunState.failed
    with Session(sqlite_engine) as s:
        f = freshness.project_task(s, s.get(Task, task_id), now=NOW)
    assert f.last_success_at is None and not f.last_success_is_snapshot and f.kuma_status != "up"


@pytest.mark.asyncio
async def test_a_transfer_that_fails_after_selection_keeps_the_selection_but_claims_no_coverage(
    sqlite_engine, remote, monkeypatch
):
    name = stamp("auto-", NOW - timedelta(hours=2))
    remote.snapshot(name, {"a": "snapshot"})
    sentinel(remote)
    monkeypatch.setenv("STUB_TRANSFER_FAIL", "1")
    task_id = configure(sqlite_engine, **SNAP)
    run = await execute(sqlite_engine, task_id)
    assert run.state == RunState.failed
    assert run.source_snapshot == name and run.source_snapshot_at is not None  # selection is recorded
    log = (runner.settings.log_dir / run.log_filename).read_text()
    assert name in log and "selected" in log  # the log says which snapshot was chosen
    assert "data as of" not in log and "holds data" not in log  # and claims no coverage
    assert len(transfers(remote)) == 1
    with Session(sqlite_engine) as s:
        f = freshness.project_task(s, s.get(Task, task_id), now=NOW)
    assert f.last_success_at is None and not f.last_success_is_snapshot and f.kuma_status != "up"


# ------------------------------------------------------------ same SSH identity and remote command


def option_values(argv, option):
    return [argv[i + 1] for i, a in enumerate(argv[:-1]) if a == option]


@pytest.mark.asyncio
@pytest.mark.parametrize("sudo", [False, True])
async def test_listing_and_transfer_use_the_same_ssh_identity_and_remote_command(sqlite_engine, remote, sudo):
    remote.snapshot(stamp("auto-", NOW - timedelta(hours=1)), {"a": "a"})
    run = await execute(sqlite_engine, configure(sqlite_engine, use_sudo=sudo, **SNAP))
    assert run.state == RunState.success, run.error_message
    (listing,), (transfer,) = listings(remote), transfers(remote)
    assert option_values(listing, "-e") == option_values(transfer, "-e") and len(option_values(listing, "-e")) == 1
    want = ["--rsync-path=sudo /usr/bin/rsync"] if sudo else []
    assert [a for a in listing if a.startswith("--rsync-path")] == want
    assert [a for a in transfer if a.startswith("--rsync-path")] == want
    assert listing[0] == "--list-only"


def test_the_remote_command_comes_from_use_sudo_alone():
    for sudo, expected in [(True, ["--rsync-path=sudo /usr/bin/rsync"]), (False, [])]:
        for aux in ["", "--partial", "-z"]:
            task = Task(name="t", source_id=1, remote_path=DATASET, local_path="/l", cron="* * * * *",
                        use_sudo=sudo, aux_args=aux)
            assert runner._remote_rsync_args(task) == expected


# ------------------------------------------------------------ time zone


def test_names_are_read_in_the_configured_zone_winter_and_summer():
    # 2026-12-22 00:00 in Denver (MST, UTC-7) and 2026-07-01 00:00 (MDT, UTC-6)
    assert ss.parse_stamp("auto-2026-12-22_00-00", "auto-", DENVER) == datetime(2026, 12, 22, 7, 0, tzinfo=UTC)
    assert ss.parse_stamp("auto-2026-07-01_00-00", "auto-", DENVER) == datetime(2026, 7, 1, 6, 0, tzinfo=UTC)
    assert ss.parse_stamp("auto-2026-12-22_00-00", "auto-", ZoneInfo("UTC")) == datetime(2026, 12, 22, 0, 0, tzinfo=UTC)


def test_dst_gap_is_refused_and_the_repeated_hour_reads_as_the_earlier_instant():
    with pytest.raises(ss.SnapshotError):
        ss.parse_stamp("auto-2026-03-08_02-30", "auto-", DENVER)  # skipped hour
    # 2026-11-01 01:30 happens twice in Denver; the earlier is 07:30 UTC (MDT)
    assert ss.parse_stamp("auto-2026-11-01_01-30", "auto-", DENVER) == datetime(2026, 11, 1, 7, 30, tzinfo=UTC)


MAX_AGE_NOW = datetime(2026, 12, 23, 7, 0, tzinfo=UTC)  # 00:00 in Denver that day


@pytest.mark.parametrize(
    "offset_seconds,accepted",
    [(-1, True), (0, True), (1, False)],  # the snapshot is 26h + offset old, maximum 26h
)
def test_max_age_boundary_is_measured_from_the_denver_instant(offset_seconds, accepted):
    at = datetime(2026, 12, 22, 5, 0, tzinfo=UTC)  # 2026-12-21 22:00 in Denver
    now = at + timedelta(hours=26, seconds=offset_seconds)
    entries = [ss.Entry("auto-2026-12-21_22-00", "d")]
    if accepted:
        assert ss.choose(entries, "auto-", DENVER, now, 26) == ("auto-2026-12-21_22-00", at)
    else:
        with pytest.raises(ss.SnapshotError, match="older than the 26h maximum"):
            ss.choose(entries, "auto-", DENVER, now, 26)


def test_the_same_name_is_a_different_instant_in_different_zones():
    entries = [ss.Entry("auto-2026-12-22_00-00", "d")]
    now = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)
    assert ss.choose(entries, "auto-", ZoneInfo("UTC"), now, 13)[1] == datetime(2026, 12, 22, 0, 0, tzinfo=UTC)
    assert ss.choose(entries, "auto-", DENVER, now, 13)[1] == datetime(2026, 12, 22, 7, 0, tzinfo=UTC)
    with pytest.raises(ss.SnapshotError):  # in Denver it is only 5h old; with max 4h it is too old
        ss.choose(entries, "auto-", DENVER, now, 4)


@pytest.mark.asyncio
async def test_a_run_reads_the_name_in_the_task_zone(sqlite_engine, remote):
    name = stamp("auto-", NOW - timedelta(hours=3), DENVER)  # written in Denver local time
    remote.snapshot(name, {"a": "a"})
    task_id = configure(sqlite_engine, source_snapshot_tz="America/Denver",
                        source_snapshot_prefix="auto-", source_snapshot_max_age_hours=5)
    ok = await execute(sqlite_engine, task_id)
    assert ok.state == RunState.success, ok.error_message
    shutil.rmtree(remote.dest)
    with Session(sqlite_engine) as s:
        t = s.get(Task, task_id)
        t.source_snapshot_tz = "UTC"
        s.add(t)
        s.commit()
    # read as UTC the same name is 6-7 hours older than that: too old for a 5h maximum
    bad = await execute(sqlite_engine, task_id)
    assert bad.state == RunState.failed and "older than" in bad.error_message


# ------------------------------------------------------------ freshness


def day(h, m=0, d=23):
    return datetime(2026, 12, d, h, m, tzinfo=UTC)


def snapshot_success(started, snapshot_at, run_id=1):
    return freshness.SuccessInfo(
        run_id=run_id, started_at=started, finished_at=started + timedelta(minutes=30), data_at=snapshot_at
    )


def project(now, success, max_age=26, cron="10 2 * * *", **extra):
    return freshness.project(
        cron=cron, enabled=True, now=now, epoch_at=datetime(2026, 1, 1, tzinfo=UTC), last_success=success,
        data_max_age=timedelta(hours=max_age), **extra,
    )


def test_a_later_run_of_a_midnight_snapshot_shows_midnight_and_pays_its_occurrence(clock):
    ok = snapshot_success(day(2, 10), day(0, 0))  # the 02:10 run copied the 00:00 snapshot
    f = project(day(3, 0), ok)
    assert f.state == freshness.FRESH and f.kuma_status == "up" and f.reason == "covered"
    assert f.last_success_at == day(0, 0)  # the data time, not 02:40
    assert f.last_success_started_at == day(2, 10)
    assert f.last_success_is_snapshot is True
    # the 02:10 occurrence is PAID by this run: nothing is owed until the next one
    assert f.occurrence_at == day(2, 10, d=24)


def test_fresh_while_the_snapshot_is_within_the_maximum_age_and_stale_without_up_past_it(clock):
    ok = snapshot_success(day(2, 10), day(0, 0))
    edge = day(0, 0) + timedelta(hours=26)  # 24th 02:00, before the next occurrence at 02:10
    assert project(edge, ok).state == freshness.FRESH
    past = project(edge + timedelta(seconds=1), ok)
    assert past.state == freshness.STALE and past.reason == "snapshot_too_old"
    assert past.kuma_status == "down"  # never "up"
    assert past.last_success_at == day(0, 0)


def test_the_age_limit_is_the_tasks_own_maximum(clock):
    ok = snapshot_success(day(2, 10), day(0, 0))
    now = day(0, 0) + timedelta(hours=10)
    assert project(now, ok, max_age=10).state == freshness.FRESH
    assert project(now + timedelta(seconds=1), ok, max_age=10).state == freshness.STALE
    assert project(now + timedelta(seconds=1), ok, max_age=11).state == freshness.FRESH


EXPIRY = day(0, 0) + timedelta(hours=26)  # 24th 02:00


@pytest.mark.parametrize(
    "label, now_offset, kwargs",
    [
        ("inside_next_occurrence_grace", timedelta(minutes=11), {}),  # 02:11, next occurrence 02:10
        ("next_occurrence_queued", timedelta(minutes=11), dict(due_status=due.DUE)),
        ("next_occurrence_running", timedelta(minutes=11), dict(due_status=due.DISPATCHED, active_run=True)),
        ("next_occurrence_retrying", timedelta(minutes=11), dict(due_status=due.RETRY, attempts=1)),
        ("later_in_grace", timedelta(minutes=30), {}),
    ],
)
def test_expired_data_is_stale_whatever_is_outstanding_or_in_grace(clock, label, now_offset, kwargs):
    ok = snapshot_success(day(2, 10), day(0, 0))
    now = EXPIRY + now_offset
    expired = project(now, ok, **kwargs)
    assert expired.state == freshness.STALE and expired.reason == "snapshot_too_old", label
    assert expired.kuma_status == "down"  # never UP, never None
    # the debt and the audit fields are kept; the original success stays paid
    assert expired.occurrence_at == day(2, 10, d=24) and expired.deadline_at is not None
    assert expired.last_success_at == day(0, 0) and expired.last_success_started_at == day(2, 10)
    # the same moment with data still inside the limit is the ordinary grace state: expiry is the cause
    assert project(now, ok, max_age=48, **kwargs).state == freshness.DELAYED, label


def test_expired_data_that_is_already_stale_for_a_missed_run_keeps_that_reason(clock):
    ok = snapshot_success(day(2, 10), day(0, 0))
    late = project(day(2, 10, d=24) + timedelta(hours=20), ok)  # far past the next occurrence's grace
    assert late.state == freshness.STALE and late.reason == "missed"


def test_a_live_success_is_unchanged_by_the_snapshot_rules(clock):
    live = freshness.SuccessInfo(run_id=1, started_at=day(2, 10), finished_at=day(2, 40))
    f = project(day(3, 0), live)
    assert f.state == freshness.FRESH and f.last_success_at == day(2, 40) and not f.last_success_is_snapshot
    # a (huge) max age has nothing to measure without snapshot data
    assert project(day(23, 0), live, max_age=1).state == freshness.FRESH


def test_kuma_reason_uses_the_snapshot_time_and_never_says_finished(clock):
    ok = snapshot_success(day(2, 10), day(0, 0))
    text = kuma_sync.message_for(project(day(3, 0), ok))
    assert "data as of 2026-12-23T00:00:00+00:00" in text and "finished" not in text
    live = freshness.SuccessInfo(run_id=1, started_at=day(2, 10), finished_at=day(2, 40))
    assert "finished 2026-12-23T02:40:00+00:00" in kuma_sync.message_for(project(day(3, 0), live))


def test_project_task_reads_the_snapshot_from_the_run_and_the_limit_from_the_task(sqlite_engine, clock):
    (task,) = create_source_tasks(sqlite_engine, count=1)
    with Session(sqlite_engine) as s:
        t = s.get(Task, task.id)
        t.cron, t.schedule_epoch_at = "10 2 * * *", datetime(2026, 1, 1)
        t.source_snapshot_prefix, t.source_snapshot_max_age_hours = "auto-", 26
        s.add(t)
        s.add(Run(task_id=t.id, state=RunState.success, started_at=datetime(2026, 12, 23, 2, 10),
                  finished_at=datetime(2026, 12, 23, 2, 40), source_snapshot="auto-2026-12-23_00-00",
                  source_snapshot_at=datetime(2026, 12, 23, 0, 0)))
        s.commit()
        t = s.get(Task, task.id)
        fresh = freshness.project_task(s, t, now=day(3, 0))
        stale = freshness.project_task(s, t, now=day(0, 0) + timedelta(hours=26, seconds=1))
    assert (fresh.state, fresh.last_success_at, fresh.last_success_is_snapshot) == ("fresh", day(0, 0), True)
    assert (stale.state, stale.reason) == ("stale", "snapshot_too_old")


def test_the_recovery_point_shown_with_a_blocker_is_the_snapshot_time(sqlite_engine):
    from pullbackup.services import queue_blocker

    (task,) = create_source_tasks(sqlite_engine, count=1)
    with Session(sqlite_engine) as s:
        s.add(Run(task_id=task.id, state=RunState.success, started_at=datetime(2026, 12, 23, 2, 10),
                  finished_at=datetime(2026, 12, 23, 2, 40), source_snapshot="auto-2026-12-23_00-00",
                  source_snapshot_at=datetime(2026, 12, 23, 0, 0)))
        s.commit()
        point = queue_blocker._recovery_point(s, s.get(Task, task.id), day(3, 0))
    assert point["finished_at"] == "2026-12-23T00:00:00+00:00" and point["age_seconds"] == 3 * 3600


@pytest.mark.asyncio
async def test_a_successful_run_stores_the_snapshot_and_reports_it(sqlite_engine, remote):
    name = stamp("auto-", NOW - timedelta(hours=3))
    remote.snapshot(name, {"a": "a"})
    task_id = configure(sqlite_engine, **SNAP)
    run = await execute(sqlite_engine, task_id)
    assert run.state == RunState.success
    with Session(sqlite_engine) as s:
        f = freshness.project_task(s, s.get(Task, task_id), now=datetime.now(UTC))
    assert f.last_success_is_snapshot and f.last_success_at < run.finished_at.replace(tzinfo=UTC) - timedelta(hours=2)


# ------------------------------------------------------------ API validation


def payload(**over):
    base = dict(
        name="t", source_id=1, remote_path=DATASET, local_path=str(runner.settings.data_dir / "x"),
        cron="0 3 * * *",
    )
    base.update(over)
    return base


@pytest.fixture
def api_roots(monkeypatch):
    monkeypatch.setattr(runner.settings, "dest_roots", str(runner.settings.data_dir))
    monkeypatch.setattr(runner.settings, "zfs_dest_roots", "cache/docker_remote")


ON = dict(source_snapshot_prefix="auto-", source_snapshot_max_age_hours=26)
API_REJECTS = {
    "prefix_without_age": dict(source_snapshot_prefix="auto-"),
    "age_without_prefix": dict(source_snapshot_max_age_hours=26),
    "age_zero": dict(source_snapshot_prefix="auto-", source_snapshot_max_age_hours=0),
    "age_too_large": dict(source_snapshot_prefix="auto-", source_snapshot_max_age_hours=24 * 365 + 1),
    "prefix_slash": {**ON, "source_snapshot_prefix": "a/b"},
    "prefix_space": {**ON, "source_snapshot_prefix": "a b"},
    "prefix_too_long": {**ON, "source_snapshot_prefix": "x" * 65},
    "unknown_zone": {**ON, "source_snapshot_tz": "Mars/Olympus"},
    "zone_path_escape": {**ON, "source_snapshot_tz": "../etc/passwd"},
    "unknown_zone_even_when_off": dict(source_snapshot_tz="Not/AZone"),
    "no_trailing_slash": {**ON, "remote_path": "/mnt/pool0/gitea"},
    "subdirectory_without_slash": {**ON, "remote_path": "/mnt/pool0/gitea/sub"},
    "dot_slash_marker": {**ON, "remote_path": "/mnt/pool0/./gitea/"},
    "dotdot": {**ON, "remote_path": "/mnt/pool0/../gitea/"},
    "relative_path": {**ON, "remote_path": "mnt/pool0/gitea/"},
    "dash_R": {**ON, "aux_args": "-R"},
    "cluster_with_R": {**ON, "aux_args": "-avR"},
    "long_relative": {**ON, "aux_args": "--relative"},
    "relative_abbreviated": {**ON, "aux_args": "--rel"},
    "rsync_path_equals": {**ON, "aux_args": "--rsync-path=/bin/rsync"},
    "rsync_path_separate": {**ON, "aux_args": "--rsync-path /bin/rsync"},
    "rsync_path_abbreviated": {**ON, "aux_args": "--rsync-pa=x"},
    "rsync_path_after_other_options": {**ON, "aux_args": "--partial --rsync-path=x"},
    "rsync_path_with_sudo_set": {**ON, "use_sudo": True, "aux_args": "--rsync-path=x"},
    "copy_links": {**ON, "aux_args": "--copy-links"},
    "dash_L": {**ON, "aux_args": "-L"},
    "dry_run": {**ON, "aux_args": "--dry-run"},
    "dash_n": {**ON, "aux_args": "-n"},
    "cluster_with_n": {**ON, "aux_args": "-avn"},
    "dry_run_abbreviated": {**ON, "aux_args": "--dry"},
    "list_only": {**ON, "aux_args": "--list-only"},
    "only_write_batch": {**ON, "aux_args": "--only-write-batch=x"},
    "syncoid": {**ON, "task_type": "syncoid", "remote_path": "pool/x", "local_path": "cache/docker_remote/x"},
}


@pytest.mark.parametrize("name", sorted(API_REJECTS))
def test_api_rejects(api_roots, name):
    with pytest.raises(ValidationError):
        TaskIn(**payload(**API_REJECTS[name]))


API_ACCEPTS = {
    "dataset_root": {},
    "denver": {"source_snapshot_tz": "America/Denver"},
    "sudo": {"use_sudo": True},
    "other_options": {"aux_args": "--partial -z --exclude=R --no-relative"},
}


@pytest.mark.parametrize("name", sorted(API_ACCEPTS))
def test_api_accepts_a_dataset_root(api_roots, name):
    on = TaskIn(**payload(**{**ON, **API_ACCEPTS[name]}))
    assert (on.source_snapshot_prefix, on.source_snapshot_max_age_hours) == ("auto-", 26)


# ---- save-time catalogue check (POST and PATCH): the source is asked, nothing is guessed


def _task_count(engine):
    with Session(engine) as s:
        return len(s.exec(select(Task)).all())


@pytest.mark.asyncio
@pytest.mark.parametrize("path", [DATASET + "sub/", DATASET + "sub/deeper/", "/mnt/pool0/nothing/"])
async def test_post_refuses_a_trailing_slash_path_with_no_snapshot_catalogue(sqlite_engine, remote, api_roots, path):
    (create_source_tasks(sqlite_engine, count=1))
    remote.put(f"{path}file.txt", "x")  # a real directory on the source, but no `.zfs/snapshot/` below it
    before = _task_count(sqlite_engine)
    with Session(sqlite_engine) as s:
        with pytest.raises(HTTPException) as refused:
            await create_task(TaskIn(**payload(remote_path=path, **ON)), s)
    assert refused.value.status_code == 422 and refused.value.detail.startswith("source snapshot: ")
    assert _task_count(sqlite_engine) == before  # nothing persisted
    assert len(listings(remote)) == 1 and transfers(remote) == []


@pytest.mark.asyncio
async def test_patch_refuses_the_same_and_changes_nothing(sqlite_engine, remote, api_roots):
    task_id = configure(sqlite_engine, remote_path=DATASET + "sub/")  # setting off
    remote.put(f"{DATASET}sub/file.txt", "x")
    with Session(sqlite_engine) as s:
        t = s.get(Task, task_id)
        before = (t.source_snapshot_prefix, t.source_snapshot_max_age_hours, t.remote_path)
        body = TaskIn(**payload(source_id=t.source_id, local_path=t.local_path, remote_path=DATASET + "sub/", **ON))
        with pytest.raises(HTTPException) as refused:
            await update_task(task_id, body, s)
    assert refused.value.status_code == 422
    with Session(sqlite_engine) as s:
        t = s.get(Task, task_id)
        assert (t.source_snapshot_prefix, t.source_snapshot_max_age_hours, t.remote_path) == before


@pytest.mark.asyncio
async def test_save_accepts_a_dataset_root_whose_catalogue_lists(sqlite_engine, remote, api_roots):
    (create_source_tasks(sqlite_engine, count=1))
    remote.snapshot(stamp("auto-", NOW), {"a": "a"})
    with Session(sqlite_engine) as s:
        await _verify_snapshot_source(s, TaskIn(**payload(**ON)))
    assert len(listings(remote)) == 1


@pytest.mark.asyncio
async def test_save_with_the_setting_off_never_contacts_the_source(sqlite_engine, remote, api_roots):
    (create_source_tasks(sqlite_engine, count=1))
    with Session(sqlite_engine) as s:
        await _verify_snapshot_source(s, TaskIn(**payload(remote_path=DATASET + "sub/")))
    assert remote.calls() == []


@pytest.mark.asyncio
async def test_an_edit_that_leaves_the_source_fields_alone_does_not_list_again(sqlite_engine, remote, api_roots):
    task_id = configure(sqlite_engine, **SNAP)
    with Session(sqlite_engine) as s:
        t = s.get(Task, task_id)
        same = TaskIn(**payload(source_id=t.source_id, remote_path=DATASET, source_snapshot_prefix="auto-",
                                source_snapshot_max_age_hours=30, name="renamed"))
        await _verify_snapshot_source(s, same, current=t)
    assert remote.calls() == []


def test_api_defaults_off_and_leaves_existing_options_alone(api_roots):
    off = TaskIn(**payload(remote_path="/mnt/pool0/gitea/sub", aux_args="-R --rsync-path=x -L"))
    assert (off.source_snapshot_prefix, off.source_snapshot_max_age_hours, off.source_snapshot_tz) == ("", None, "UTC")


def test_the_api_check_and_the_run_check_are_one_function():
    # The run re-checks a STORED task with the very function the API uses.
    for remote_path, aux in [("/a/", "-R"), ("/a", ""), ("/a/./b/", ""), ("/a/", "--rsync-path=x"), ("/a/", "-L")]:
        assert ss.config_problem(remote_path, aux)
    assert ss.config_problem("/a/", "--partial") is None


# ------------------------------------------------------------ real rsync (local)

REAL_RSYNC = shutil.which("rsync")


def run_rsync(args):
    return subprocess.run([REAL_RSYNC, *args], capture_output=True, text=True, timeout=60)


@pytest.mark.skipif(REAL_RSYNC is None, reason="needs a local rsync")
def test_a_missing_source_directory_deletes_nothing_at_the_destination(tmp_path):
    """The accepted residual: the snapshot may vanish before rsync starts.

    The real tool, a real `--delete`, a source directory that does not exist:
    rsync must fail and leave every destination file where it was.
    """
    dest = tmp_path / "dest"
    (dest / "sub").mkdir(parents=True)
    (dest / "previous.txt").write_text("keep me")
    (dest / "sub" / "deeper.txt").write_text("keep me too")
    missing = tmp_path / "dataset" / ".zfs" / "snapshot" / "auto-2026-12-22_00-00"
    done = run_rsync(["-a", "--delete", f"{missing}/", f"{dest}/"])
    assert done.returncode != 0
    assert {p.relative_to(dest).as_posix(): p.read_text() for p in dest.rglob("*") if p.is_file()} == {
        "previous.txt": "keep me",
        "sub/deeper.txt": "keep me too",
    }


@pytest.mark.skipif(REAL_RSYNC is None, reason="needs a local rsync")
def test_excludes_anchor_the_same_below_a_snapshot_as_below_the_live_tree(sqlite_engine, tmp_path):
    """Same argv, only the source differs: the transfer root is the dataset root either way."""
    live = tmp_path / "dataset"
    snap = live / ".zfs" / "snapshot" / "auto-2026-12-22_00-00"
    for base, tag in [(live, "live"), (snap, "snap")]:
        for rel in ["skip.txt", "keep.txt", "sub/skip.txt", "sub/keep.txt"]:
            (base / rel).parent.mkdir(parents=True, exist_ok=True)
            (base / rel).write_text(tag)
    task = Task(
        name="t", source_id=1, remote_path=f"{live}/", local_path=str(tmp_path / "d"), cron="* * * * *",
        archive=True, compress=False, delay_updates=False, quiet=True,
        # `/.zfs` is hidden by ZFS itself; on this plain directory the test must hide it.
        exclude_patterns="/.zfs\n/skip.txt\n",
        source_snapshot_prefix="auto-", source_snapshot_max_age_hours=26,
    )
    src = Source(id=1, name="s", user="u", host="h.example", ssh_key_path="/k")
    results = {}
    for tag, source_path in [("live", f"{live}/"), ("snap", ss.snapshot_source(f"{live}/", snap.name))]:
        dest = tmp_path / f"out-{tag}"
        dest.mkdir()
        with fs.open_destination(str(dest), create=False) as pinned:
            argv = runner.build_rsync_args(task, src, destination=pinned, remote_path=None if tag == "live" else
                                           ss.snapshot_source(task.remote_path, snap.name))
        # run it locally: drop `-e <ssh>`, point the remote spec and the fd path at local directories
        i = argv.index("-e")
        local = argv[:i] + argv[i + 2:-2] + [source_path, f"{dest}/"]
        assert argv[-2] == f"u@h.example:{source_path}"  # the real builder chose this source
        done = run_rsync(local[1:])
        assert done.returncode == 0, done.stderr
        results[tag] = {p.relative_to(dest).as_posix(): p.read_text() for p in dest.rglob("*") if p.is_file()}
    # root-anchored /skip.txt is excluded, sub/skip.txt is not: identical shape in both
    assert set(results["live"]) == set(results["snap"]) == {"keep.txt", "sub/skip.txt", "sub/keep.txt"}
    assert set(results["live"].values()) == {"live"} and set(results["snap"].values()) == {"snap"}
