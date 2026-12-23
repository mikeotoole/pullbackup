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
from pullbackup.api.tasks import TaskIn
from pullbackup.models import Run, RunState, Source, Task
from pullbackup.services import due, freshness, kuma_sync, runner, source_snapshot as ss
from pydantic import ValidationError
from sqlmodel import Session

from test_due_work import clock  # noqa: F401  (fixture)
from test_run_admission import create_source_tasks, sqlite_engine  # noqa: F401

UTC = timezone.utc
DENVER = ZoneInfo("America/Denver")
NOW = datetime.now(UTC)
DATASET = "/mnt/pool0/gitea/"
# The Gitea task's shape: the model's other booleans (compress, delay_updates) are off.
OFF = dict(compress=False, delay_updates=False)
SNAP = dict(source_snapshot_prefix="auto-", source_snapshot_max_age_hours=30, **OFF)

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


WHITESPACE_EXCLUDES = {
    "space": " ",
    "newline": "\n",
    "tab": "\t",
    "blank_lines": "\n  \n",
    "crlf": "\r\n",
}
# Remote paths outside ^/(?:[A-Za-z0-9_.-]+/)+$ (or with a '.'/'..' segment). `store[1]/` is an
# rsync wildcard: it would expand to a different directory than the one named.
BAD_PATHS = {
    "wildcard_bracket": "/mnt/pool0/store[1]/",
    "wildcard_star": "/mnt/pool0/*/",
    "wildcard_question": "/mnt/pool0/gite?/",
    "relative": "mnt/pool0/gitea/",
    "relative_wildcard": "store[1]/",
    "dotdot": "/mnt/../etc/",
    "dotdot_only": "/../",
    "dot_segment": "/mnt/./gitea/",
    "double_slash": "/mnt//gitea/",
    "root_only": "/",
    "space": "/mnt/pool 0/gitea/",
    "colon": "/mnt/a:b/",
    "backslash": "/mnt/a\\b/",
    "brace": "/mnt/{a,b}/",
    "dollar": "/mnt/$HOME/",
    "newline": "/mnt/pool0/gitea/\n",
    "newline_inside": "/mnt/a\nb/",
    "unicode": "/mnt/pool0/gité/",
    "empty": "",
}
BAD_PREFIXES = {
    "wildcard": "auto-*",
    "bracket": "auto-[",
    "space": "auto ",
    "slash": "a/b",
    "newline": "auto-\n",
    "too_long": "x" * 65,
}

# name -> (what to put in the fake remote, extra task fields, monkeypatch hook, listings expected)
INFO_REFUSED = {
    "help": "--info=help",
    "help_upper": "--info=HELP",
    "help_in_list": "--info=progress2,help",
    "help_second_token": "--info=stats2 --info=help",
    "none": "--info=NONE",
    "none_lower": "--info=none",
    "all": "--info=all",
    "nonreg0": "--info=NONREG0",
    "nonreg": "--info=nonreg",
    "skip": "--info=skip0",
    "no_prefix": "--info=nostats",
    "stats_too_high": "--info=stats9",
    "empty": "--info=",
    "empty_word": "--info=stats2,",
    "unknown_word": "--info=bogus",
    "space_in_word": "--info=stats2 ,help",
}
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
    "stored_bad_zone": (put_fine, {"source_snapshot_tz": "Mars/Olympus"}, None, 0),
    # the allowlist: representative options outside it
    **{
        f"stored_{label}": (put_fine, fields, None, 0)
        for label, fields in {
            "version": {"aux_args": "--version"},
            "existing": {"aux_args": "--existing"},
            "files_from": {"aux_args": "--files-from=/tmp/list"},
            "exclude_aux": {"aux_args": "--exclude=x"},
            "exclude_patterns": {"exclude_patterns": "/skip.txt\n"},
            "compress_on": {"compress": True},
            "info_then_other": {"aux_args": "--info=progress2 --partial"},
            # an --info= token is not safe merely for its prefix: HELP exits 0 before any
            # copy; NONREG0/NONE hide the skipped-file warning a success relies on
            **{f"info_{k}": {"aux_args": v} for k, v in INFO_REFUSED.items()},
            "no_recursion_at_all": {"archive": False, "recursive": False},
            "leading_colon_path": {"remote_path": ":module/"},
            "age_missing": {"source_snapshot_max_age_hours": None},
            "age_zero": {"source_snapshot_max_age_hours": 0},
            "age_above_a_year": {"source_snapshot_max_age_hours": 24 * 365 + 1},
            "age_far_above": {"source_snapshot_max_age_hours": 10**16},
            "age_negative": {"source_snapshot_max_age_hours": -5},
            # exclude_patterns is exactly "" (or null): whitespace is a pattern rsync would read
            **{f"exclude_{k}": {"exclude_patterns": v} for k, v in WHITESPACE_EXCLUDES.items()},
            **{f"path_{k}": {"remote_path": v} for k, v in BAD_PATHS.items()},
            **{f"prefix_{k}": {"source_snapshot_prefix": v} for k, v in BAD_PREFIXES.items()},
        }.items()
    },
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
                        source_snapshot_prefix="auto-", source_snapshot_max_age_hours=5, **OFF)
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


_UNSET = object()


def project(now, success, max_age=26, cron="10 2 * * *", snapshot_at=_UNSET, **extra):
    """Project with the setting ON (max_age hours) or OFF (max_age=None).

    `snapshot_at` is the latest successful SNAPSHOT run's time; by default the
    time carried by `success`, if any.
    """
    if snapshot_at is _UNSET:
        snapshot_at = None if success is None else success.data_at
    return freshness.project(
        cron=cron, enabled=True, now=now, epoch_at=datetime(2026, 1, 1, tzinfo=UTC), last_success=success,
        data_max_age=None if max_age is None else timedelta(hours=max_age), snapshot_at=snapshot_at, **extra,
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


def test_a_live_success_with_the_setting_off_is_unchanged(clock):
    live = freshness.SuccessInfo(run_id=1, started_at=day(2, 10), finished_at=day(2, 40))
    f = project(day(3, 0), live, max_age=None)
    assert f.state == freshness.FRESH and f.last_success_at == day(2, 40) and not f.last_success_is_snapshot
    # off: no age limit and no snapshot requirement, however old the data
    assert project(day(2, 10, d=24) + timedelta(minutes=5), live, max_age=None).state == freshness.DELAYED


def test_no_snapshot_success_yet_is_stale_with_no_up_and_live_history_is_still_shown(clock):
    # just after opting in: the only success is a live run
    live = freshness.SuccessInfo(run_id=1, started_at=day(2, 10), finished_at=day(2, 40))
    f = project(day(3, 0), live)
    assert (f.state, f.reason, f.kuma_status) == (freshness.STALE, "no_snapshot_success", "down")
    assert f.last_success_at == day(2, 40) and not f.last_success_is_snapshot  # history, as history
    never = project(day(3, 0), None)
    assert (never.state, never.kuma_status) == (freshness.STALE, "down")


def test_first_snapshot_success_makes_it_fresh(clock):
    ok = snapshot_success(day(2, 10), day(0, 0))
    f = project(day(3, 0), ok)
    assert (f.state, f.kuma_status) == (freshness.FRESH, "up")


def test_expired_after_a_schedule_change_is_still_stale(clock):
    ok = snapshot_success(day(2, 10), day(0, 0))
    now = EXPIRY + timedelta(minutes=1)
    # a schedule change moves the epoch to now: the schedule alone says "not yet due"
    changed = freshness.project(
        cron="30 4 * * *", enabled=True, now=now, epoch_at=now, last_success=ok,
        data_max_age=timedelta(hours=26), snapshot_at=ok.data_at,
    )
    assert (changed.state, changed.reason, changed.kuma_status) == (freshness.STALE, "snapshot_too_old", "down")
    same_but_fresh = freshness.project(
        cron="30 4 * * *", enabled=True, now=now, epoch_at=now, last_success=ok,
        data_max_age=timedelta(hours=48), snapshot_at=ok.data_at,
    )
    assert same_but_fresh.state != freshness.STALE  # the expiry is the cause


def test_a_disabled_task_stays_disabled_whatever_the_snapshot(clock):
    for snapshot_at in (None, day(0, 0)):
        f = freshness.project(
            cron="10 2 * * *", enabled=False, now=EXPIRY + timedelta(days=3),
            epoch_at=datetime(2026, 1, 1, tzinfo=UTC), last_success=None,
            data_max_age=timedelta(hours=26), snapshot_at=snapshot_at,
        )
        assert (f.state, f.kuma_status) == (freshness.DISABLED, None)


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


def test_project_task_opting_in_with_live_history_is_stale_until_the_first_snapshot_success(sqlite_engine, clock):
    (task,) = create_source_tasks(sqlite_engine, count=1)
    with Session(sqlite_engine) as s:
        t = s.get(Task, task.id)
        t.cron, t.schedule_epoch_at = "10 2 * * *", datetime(2026, 1, 1)
        s.add(t)
        s.add(Run(task_id=t.id, state=RunState.success, started_at=datetime(2026, 12, 23, 2, 10),
                  finished_at=datetime(2026, 12, 23, 2, 40)))  # a live run
        s.commit()
        t = s.get(Task, task.id)
        off = freshness.project_task(s, t, now=day(3, 0))
        t.source_snapshot_prefix, t.source_snapshot_max_age_hours = "auto-", 26
        s.add(t)
        s.commit()
        on = freshness.project_task(s, t, now=day(3, 0))
        s.add(Run(task_id=t.id, state=RunState.success, started_at=datetime(2026, 12, 23, 2, 50),
                  finished_at=datetime(2026, 12, 23, 2, 55), source_snapshot="auto-2026-12-23_00-00",
                  source_snapshot_at=datetime(2026, 12, 23, 0, 0)))
        s.commit()
        first = freshness.project_task(s, t, now=day(3, 0))
    assert off.state == "fresh" and off.kuma_status == "up"  # setting off: unchanged
    assert (on.state, on.reason, on.kuma_status) == ("stale", "no_snapshot_success", "down")
    assert on.last_success_at == day(2, 40) and not on.last_success_is_snapshot  # live history still shown
    assert (first.state, first.kuma_status, first.last_success_at) == ("fresh", "up", day(0, 0))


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


def _run(task_id, state, started, finished, snapshot_at=None):
    return Run(
        task_id=task_id, state=state, started_at=started, finished_at=finished,
        source_snapshot="" if snapshot_at is None else f"auto-{snapshot_at:%Y-%m-%d_%H-%M}",
        source_snapshot_at=snapshot_at,
    )


def test_only_a_successful_snapshot_run_is_data_coverage(sqlite_engine, clock):
    """Expired successful snapshot + newer live success + newer FAILED snapshot selection.

    At 03:00 the schedule alone says UP (the 02:10 live success pays the occurrence), so
    only the data rule can make the task stale: a failed run's selected snapshot must not
    count as data, a live run has no snapshot, and a new genuine snapshot success restores UP.
    """
    (task,) = create_source_tasks(sqlite_engine, count=1)
    with Session(sqlite_engine) as s:
        t = s.get(Task, task.id)
        t.cron, t.schedule_epoch_at = "10 2 * * *", datetime(2026, 1, 1)
        t.source_snapshot_prefix, t.source_snapshot_max_age_hours = "auto-", 26
        s.add(t)
        # expired: its snapshot (22nd 00:00) is 27h old at 03:00 on the 23rd
        s.add(_run(t.id, RunState.success, datetime(2026, 12, 22, 2, 10), datetime(2026, 12, 22, 2, 40),
                   datetime(2026, 12, 22, 0, 0)))
        # a newer live-only success (no snapshot) pays the schedule
        s.add(_run(t.id, RunState.success, datetime(2026, 12, 23, 2, 10), datetime(2026, 12, 23, 2, 40)))
        # a newer FAILED run that selected a recent snapshot
        for state in (RunState.failed, RunState.cancelled):
            s.add(_run(t.id, state, datetime(2026, 12, 23, 2, 45), datetime(2026, 12, 23, 2, 50),
                       datetime(2026, 12, 23, 0, 0)))
        s.commit()
        t = s.get(Task, task.id)
        stale = freshness.project_task(s, t, now=day(3, 0))
        assert (stale.state, stale.reason, stale.kuma_status) == ("stale", "snapshot_too_old", "down")
        assert stale.last_success_at == day(2, 40)  # live history is still shown
        # setting off: the same rows are an ordinary fresh task
        t.source_snapshot_prefix, t.source_snapshot_max_age_hours = "", None
        s.add(t)
        s.commit()
        assert freshness.project_task(s, t, now=day(3, 0)).kuma_status == "up"
        t.source_snapshot_prefix, t.source_snapshot_max_age_hours = "auto-", 26
        s.add(t)
        # a genuine new snapshot success restores UP
        s.add(_run(t.id, RunState.success, datetime(2026, 12, 23, 2, 55), datetime(2026, 12, 23, 2, 58),
                   datetime(2026, 12, 23, 0, 0)))
        s.commit()
        fresh = freshness.project_task(s, t, now=day(3, 0))
    assert (fresh.state, fresh.kuma_status, fresh.last_success_at) == ("fresh", "up", day(0, 0))


# ------------------------------------------------------------ saving is static


@pytest.fixture
def save_env(sqlite_engine, api_roots, monkeypatch):
    """Create/update called directly; anything that would touch the network fails the test."""
    from pullbackup.api import tasks as tasks_api
    from pullbackup.services import scheduler

    network = []

    async def no_subprocess(*args, **kwargs):
        network.append(args)
        raise AssertionError(f"saving a task launched {args}")

    async def no_listing(*args, **kwargs):
        network.append(args)
        raise AssertionError("saving a task listed source snapshots")

    monkeypatch.setattr(runner.asyncio, "create_subprocess_exec", no_subprocess)
    monkeypatch.setattr(runner, "_select_source_snapshot", no_listing)
    monkeypatch.setattr(tasks_api.kuma, "client", lambda: None)  # unrelated: no Kuma configured
    monkeypatch.setattr(scheduler, "upsert_job", lambda task: None)
    monkeypatch.setattr(scheduler, "next_run_at", lambda task: None)
    return tasks_api, network


@pytest.mark.asyncio
async def test_post_and_patch_persist_the_setting_without_any_source_listing(save_env, sqlite_engine):
    tasks_api, network = save_env
    (existing,) = create_source_tasks(sqlite_engine, count=1)
    body = dict(
        name="snap", source_id=existing.source_id, remote_path=DATASET, local_path=existing.local_path,
        cron="0 3 * * *", source_snapshot_prefix="auto-", source_snapshot_max_age_hours=26,
        source_snapshot_tz="America/Denver", **OFF,
    )
    # the path names no catalogue anywhere: the old save-time listing would have refused it
    with Session(sqlite_engine) as s:
        out = await tasks_api.create_task(TaskIn(**body), s)
        created = s.get(Task, out.id)
        assert (created.source_snapshot_prefix, created.source_snapshot_max_age_hours,
                created.source_snapshot_tz) == ("auto-", 26, "America/Denver")
    with Session(sqlite_engine) as s:
        patched = await tasks_api.update_task(
            existing.id, TaskIn(**{**body, "name": "patched", "source_snapshot_max_age_hours": 48}), s
        )
        stored = s.get(Task, existing.id)
        assert (stored.source_snapshot_prefix, stored.source_snapshot_max_age_hours) == ("auto-", 48)
        assert patched.source_snapshot_max_age_hours == 48
    assert network == []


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


ON = dict(source_snapshot_prefix="auto-", source_snapshot_max_age_hours=26, **OFF)
API_REJECTS = {
    "prefix_without_age": dict(source_snapshot_prefix="auto-", **OFF),
    "age_without_prefix": dict(source_snapshot_max_age_hours=26, **OFF),
    "age_zero": dict(source_snapshot_prefix="auto-", source_snapshot_max_age_hours=0, **OFF),
    "age_too_large": dict(source_snapshot_prefix="auto-", source_snapshot_max_age_hours=24 * 365 + 1, **OFF),
    "prefix_slash": {**ON, "source_snapshot_prefix": "a/b"},
    "prefix_space": {**ON, "source_snapshot_prefix": "a b"},
    "prefix_too_long": {**ON, "source_snapshot_prefix": "x" * 65},
    "unknown_zone": {**ON, "source_snapshot_tz": "Mars/Olympus"},
    "zone_path_escape": {**ON, "source_snapshot_tz": "../etc/passwd"},
    "unknown_zone_even_when_off": dict(source_snapshot_tz="Not/AZone"),
    "no_trailing_slash": {**ON, "remote_path": "/mnt/pool0/gitea"},
    "subdirectory_without_slash": {**ON, "remote_path": "/mnt/pool0/gitea/sub"},
    "dot_slash_marker": {**ON, "remote_path": "/mnt/pool0/./gitea/"},
    "syncoid": {**ON, "task_type": "syncoid", "remote_path": "pool/x", "local_path": "cache/docker_remote/x"},
    # the allowlist: options outside it, as aux args, patterns, and booleans left on
    **{
        f"aux_{label}": {**ON, "aux_args": aux}
        for label, aux in {
            "version": "--version",
            "existing": "--existing",
            "files_from": "--files-from=/tmp/list",
            "files_from_separate": "--files-from /tmp/list",
            "exclude": "--exclude=x",
            "include": "--include=x",
            "relative": "-R",
            "rsync_path": "--rsync-path=/bin/rsync",
            "copy_links": "-L",
            "dry_run": "--dry-run",
            "list_only": "--list-only",
            "partial": "--partial",
            "info_then_other": "--info=progress2 --partial",
            "other_then_info": "--partial --info=progress2",
            "info_lookalike": "--information=x",
            "info_without_equals": "--info",
            "info_inside_other_option": "--log-file=--info=x",
        }.items()
    },
    "exclude_patterns": {**ON, "exclude_patterns": "/skip.txt"},
    **{f"info_{k}": {**ON, "aux_args": v} for k, v in INFO_REFUSED.items()},
    "no_recursion_at_all": {**ON, "archive": False, "recursive": False},
    "leading_colon_path": {**ON, "remote_path": ":module/"},
    "exclude_patterns_second_line": {**ON, "exclude_patterns": "\n  \n/skip.txt\n"},
    **{f"{name}_on": {**ON, name: True} for name in ("compress", "quiet", "preserve_permissions", "delay_updates")},
    **{f"exclude_{k}": {**ON, "exclude_patterns": v} for k, v in WHITESPACE_EXCLUDES.items()},
    **{f"path_{k}": {**ON, "remote_path": v} for k, v in BAD_PATHS.items()},
    **{f"prefix_{k}": {**ON, "source_snapshot_prefix": v} for k, v in BAD_PREFIXES.items()},
    "age_far_above": {**ON, "source_snapshot_max_age_hours": 10**16},
}


@pytest.mark.parametrize("name", sorted(API_REJECTS))
def test_api_rejects(api_roots, name):
    with pytest.raises(ValidationError):
        TaskIn(**payload(**API_REJECTS[name]))


def test_api_bad_prefix_refusal_comes_from_the_shared_checker(api_roots, monkeypatch):
    seen = []

    def stub(task):
        seen.append(task.source_snapshot_prefix)
        return "shared-checker-problem"

    monkeypatch.setattr(ss, "config_problem", stub)
    with pytest.raises(ValidationError) as caught:
        TaskIn(**payload(**{**ON, "source_snapshot_prefix": "auto-["}))
    assert seen == ["auto-["]
    assert "shared-checker-problem" in str(caught.value)


def test_the_off_set_is_every_rsync_boolean_outside_the_allowlist():
    """Derived from the model: a boolean added to Task is not silently allowed.

    Reach: the rsync booleans of Task. The names that are not rsync options
    (notifications, syncoid, enabled) are excluded by prefix.
    """
    booleans = {n for n, f in Task.model_fields.items() if f.annotation is bool}
    structured = {"archive", "recursive", "times", "delete", "preserve_xattrs", "use_sudo"}
    not_rsync = {n for n in booleans if n.startswith(("notify_", "kuma_", "syncoid_", "enabled"))}
    assert set(ss.MUST_BE_OFF) == booleans - structured - not_rsync


API_ACCEPTS = {
    "dataset_root": {},
    "denver": {"source_snapshot_tz": "America/Denver"},
    "sudo": {"use_sudo": True},
    "the_gitea_shape": {"archive": True, "recursive": True, "times": True, "delete": True,
                        "preserve_xattrs": True, "use_sudo": True, "bwlimit_kbps": 5000},
    "not_archive": {"archive": False, "recursive": True, "times": False},
    "info_tokens": {"aux_args": "--info=progress2 --info=stats2"},
    "info_grammar": {"aux_args": "--info=stats0,stats1,stats2,stats3 --info=progress0,progress1,progress2,name0,name1,name2"},
    "archive_alone": {"archive": True, "recursive": False},
    "recursive_alone": {"archive": False, "recursive": True},
    "age_one_hour": {"source_snapshot_max_age_hours": 1},
    "age_one_year": {"source_snapshot_max_age_hours": 24 * 365},
}


@pytest.mark.parametrize("name", sorted(API_ACCEPTS))
def test_api_accepts_a_dataset_root(api_roots, name):
    on = TaskIn(**payload(**{**ON, **API_ACCEPTS[name]}))
    assert on.source_snapshot_prefix == "auto-"
    assert on.source_snapshot_max_age_hours == API_ACCEPTS[name].get("source_snapshot_max_age_hours", 26)


# ---- stored-row and API checks share one function (below)


def test_api_defaults_off_and_leaves_existing_options_alone(api_roots):
    off = TaskIn(**payload(remote_path="/mnt/pool0/gitea/sub", aux_args="-R --rsync-path=x -L --version",
                           exclude_patterns="/x"))
    assert (off.source_snapshot_prefix, off.source_snapshot_max_age_hours, off.source_snapshot_tz) == ("", None, "UTC")
    assert off.compress and off.delay_updates  # the legacy defaults stand


def test_the_api_check_and_the_run_check_are_one_function():
    # The run re-checks a STORED task with the very function the API uses.
    def task(**over):
        return Task(**{"name": "t", "source_id": 1, "remote_path": "/a/", "local_path": "/l",
                       "cron": "* * * * *", "source_snapshot_max_age_hours": 26,
                       "source_snapshot_prefix": "auto-", **OFF, **over})

    assert ss.config_problem(task()) is None
    assert ss.config_problem(task(aux_args="--info=stats2")) is None
    for over in [dict(aux_args="--version"), dict(remote_path="/a"), dict(remote_path="/a/./b/"),
                 dict(exclude_patterns="x"), dict(compress=True)]:
        assert ss.config_problem(task(**over)), over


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


# ------------------------------------------------------------ closing the review findings


def test_exclude_patterns_null_and_empty_are_accepted_and_the_check_is_exact(api_roots):
    assert TaskIn(**payload(**{**ON, "exclude_patterns": ""})).exclude_patterns == ""
    task = Task(name="t", source_id=1, remote_path="/a/", local_path="/l", cron="* * * * *",
                source_snapshot_prefix="auto-", source_snapshot_max_age_hours=26, **OFF)
    task.exclude_patterns = None
    assert ss.config_problem(task) is None
    for text in WHITESPACE_EXCLUDES.values():
        task.exclude_patterns = text
        assert ss.config_problem(task), repr(text)


API_PATH_ACCEPTS = ["/mnt/pool0/gitea/", "/a/", "/a.b/c_d-e/", "/A1/b2/c3/", "/.hidden/x/", "/a..b/"]


@pytest.mark.parametrize("path", API_PATH_ACCEPTS)
def test_the_path_allowlist_accepts_plain_directories(api_roots, path):
    assert TaskIn(**payload(**{**ON, "remote_path": path})).remote_path == path


@pytest.mark.parametrize("path", ["/.", "/./", "/../", "/a/../", "/a/./b/", "/.../" + "../"])
def test_dot_and_dotdot_segments_are_refused(api_roots, path):
    with pytest.raises(ValidationError):
        TaskIn(**payload(**{**ON, "remote_path": path}))


def test_a_wildcard_path_is_refused_at_the_api_with_nothing_launched(save_env):
    _, network = save_env
    body = dict(name="w", source_id=1, remote_path="/mnt/pool0/store[1]/",
                local_path=str(runner.settings.data_dir / "x"), cron="0 3 * * *", **ON)
    with pytest.raises(ValidationError):
        TaskIn(**body)
    assert network == []  # nothing was listed or launched while saving


@pytest.mark.asyncio
async def test_a_stored_wildcard_path_is_refused_before_launch_with_the_destination_unchanged(
    sqlite_engine, remote
):
    remote.snapshot(stamp("auto-", NOW - timedelta(hours=1)), {"a": "a"}, base="/mnt/pool0/store1/")
    sentinel(remote)
    run = await execute(sqlite_engine, configure(sqlite_engine, remote_path="/mnt/pool0/store[1]/", **SNAP))
    assert run.state == RunState.failed and run.error_message.startswith("source snapshot: ")
    assert remote.calls() == []  # no listing, no transfer: rsync never saw the wildcard
    assert files(remote) == {"previous.txt": "keep me"}


def test_a_snapshot_name_outside_the_allowlist_is_never_chosen():
    entries = [ss.Entry("au to-2026-12-22_00-00", "d")]
    now = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)
    with pytest.raises(ss.SnapshotError):
        ss.choose(entries, "au to-", ZoneInfo("UTC"), now, 24)
    wild = [ss.Entry("a*-2026-12-22_00-00", "d")]
    with pytest.raises(ss.SnapshotError):
        ss.choose(wild, "a*-", ZoneInfo("UTC"), now, 24)


def test_the_whole_chosen_name_is_allowlisted_not_only_the_prefix():
    # A valid prefix and a timestamp that parses (the stamp regex's \d takes the
    # full-width zero) but whose name has a non-ASCII character.
    now = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)
    name = "auto-2026-12-22_0\uff10-00"
    assert ss.PREFIX_PATTERN.fullmatch("auto-") and not ss.NAME_PATTERN.fullmatch(name)
    ss.parse_stamp(name, "auto-", ZoneInfo("UTC"))  # the timestamp alone is accepted
    with pytest.raises(ss.SnapshotError, match="not allowed"):
        ss.choose([ss.Entry(name, "d")], "auto-", ZoneInfo("UTC"), now, 24)


@pytest.mark.asyncio
async def test_a_non_ascii_chosen_name_fails_with_one_listing_and_no_transfer(sqlite_engine, remote):
    remote.snapshot("auto-2026-12-22_0\uff10-00", {"a": "a"})
    sentinel(remote)
    run = await execute(sqlite_engine, configure(sqlite_engine, **SNAP))
    assert run.state == RunState.failed and run.error_message.startswith("source snapshot: ")
    assert len(remote.calls()) == 1 and files(remote) == {"previous.txt": "keep me"}


def test_explicit_json_null_exclude_patterns_is_accepted_with_the_setting_on_only(api_roots):
    on = TaskIn(**payload(**{**ON, "exclude_patterns": None}))
    assert on.exclude_patterns == ""
    with pytest.raises(ValidationError):  # setting off: the contract is unchanged
        TaskIn(**payload(exclude_patterns=None))


@pytest.mark.parametrize("age", [0, -1, 8761, 10**16])
def test_the_api_rejects_an_age_through_the_shared_check(api_roots, monkeypatch, age):
    seen = []
    real = ss.age_in_bounds
    monkeypatch.setattr(ss, "age_in_bounds", lambda h: (seen.append(h), real(h))[1])
    with pytest.raises(ValidationError, match="source_snapshot_max_age_hours must be 1-"):
        TaskIn(**payload(**{**ON, "source_snapshot_max_age_hours": age}))
    assert age in seen  # the rejecting decision was the shared predicate's


BAD_AGES = [0, -1, 8761, 10**16, None, True, 26.0, "26"]


@pytest.mark.parametrize("age", BAD_AGES)
def test_one_age_check_refuses_every_out_of_bounds_value(age):
    assert not ss.age_in_bounds(age)
    now = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)
    if isinstance(age, int):
        with pytest.raises(ss.SnapshotError):
            ss.choose([ss.Entry("auto-2026-12-22_00-00", "d")], "auto-", ZoneInfo("UTC"), now, age)


@pytest.mark.parametrize("age", [1, 26, 8760])
def test_one_age_check_accepts_the_bounds(age):
    assert ss.age_in_bounds(age)


@pytest.mark.parametrize("age", [8761, 10**16, 0, -3])
@pytest.mark.parametrize("snapshot_run", [False, True])
def test_a_stored_age_out_of_bounds_projects_stale_without_up_or_exception(sqlite_engine, clock, age, snapshot_run):
    (task,) = create_source_tasks(sqlite_engine, count=1)
    with Session(sqlite_engine) as s:
        t = s.get(Task, task.id)
        t.cron, t.schedule_epoch_at = "10 2 * * *", datetime(2026, 1, 1)
        t.source_snapshot_prefix, t.source_snapshot_max_age_hours = "auto-", age
        s.add(t)
        if snapshot_run:
            s.add(Run(task_id=t.id, state=RunState.success, started_at=datetime(2026, 12, 23, 2, 10),
                      finished_at=datetime(2026, 12, 23, 2, 40), source_snapshot="auto-2026-12-23_00-00",
                      source_snapshot_at=datetime(2026, 12, 23, 0, 0)))
        s.commit()
        t = s.get(Task, task.id)
        on = freshness.project_task(s, t, now=day(3, 0))
        t.enabled = False
        s.add(t)
        s.commit()
        off = freshness.project_task(s, t, now=day(3, 0))
    assert on.state == freshness.STALE and on.kuma_status != "up"
    assert (off.state, off.kuma_status) == (freshness.DISABLED, None)


@pytest.mark.asyncio
async def test_the_gitea_shaped_task_is_accepted_and_runs_from_the_snapshot(api_roots, sqlite_engine, remote):
    gitea = dict(
        remote_path="/mnt/pool0/gitea/", source_snapshot_prefix="auto-", source_snapshot_tz="America/Denver",
        source_snapshot_max_age_hours=26, use_sudo=True, aux_args="--info=progress0",
        archive=True, recursive=True, times=True, delete=True, preserve_xattrs=True, **OFF,
    )
    TaskIn(**payload(**gitea))  # the API accepts it
    name = stamp("auto-", NOW - timedelta(hours=3), DENVER)
    remote.put(f"{DATASET}live.txt", "live")
    remote.snapshot(name, {"snap.txt": "snap"})
    del gitea["remote_path"]
    run = await execute(sqlite_engine, configure(sqlite_engine, **gitea))
    assert run.state == RunState.success, run.error_message
    assert run.source_snapshot == name
    assert files(remote) == {"snap.txt": "snap"}
    (transfer,) = transfers(remote)
    assert transfer[-2] == f"backup@source.example:{DATASET}.zfs/snapshot/{name}/"
    assert "--info=progress0" in transfer and "--rsync-path=sudo /usr/bin/rsync" in transfer
