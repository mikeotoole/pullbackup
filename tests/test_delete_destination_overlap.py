# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Mike O'Toole
"""An rsync task with delete on must never sit on another task's destination.

`rsync --delete` removes whatever the source lacks, so a delete task whose
destination contains other tasks' destinations wipes them on every run. These
tests cover the API write boundary and the launch check for stored rows. The
launch test runs the REAL local rsync (a stand-in `ssh` execs the remote
command locally) and checks the other destination on disk.
"""
import asyncio
import os
import shlex
import shutil
import stat
import subprocess
import pytest
from fastapi import HTTPException
from pullbackup.api import tasks as tasks_api
from pullbackup.models import Run, RunState, Task
from pullbackup.services import runner
from sqlmodel import Session

from test_run_admission import create_source_tasks, sqlite_engine  # noqa: F401


def _store(engine, source_id, name, path, **fields):
    with Session(engine) as s:
        t = Task(
            name=name,
            source_id=source_id,
            remote_path="/remote/x/",
            local_path=str(path),
            cron="0 0 * * *",
            **fields,
        )
        s.add(t)
        s.commit()
        s.refresh(t)
        return t.id


def _payload(source_id, name, path, **fields):
    return dict(
        name=name,
        source_id=source_id,
        remote_path="/remote/x/",
        local_path=str(path),
        cron="0 0 * * *",
        **fields,
    )


@pytest.fixture
def world(sqlite_engine, tmp_path):
    (base,) = create_source_tasks(sqlite_engine, count=1)
    with Session(sqlite_engine) as s:
        s.delete(s.get(Task, base.id))
        s.commit()
    root = tmp_path / "backups"
    root.mkdir()
    return sqlite_engine, base.source_id, tmp_path


# (delete_on_candidate, candidate path, existing path, existing delete) -> refused?
# Paths are relative to tmp_path; "backups" is the configured root's child.
CASES = [
    # equal, parent, trailing slash, dot segments
    (True, "backups", "backups", False, True),
    (True, "backups", "backups/a", False, True),
    (True, "backups/", "backups/a/b", False, True),
    (True, "backups/x/..", "backups/a", False, True),
    (True, "backups/a", "backups/a/", False, True),
    # child of a delete task, and a delete task equal to a delete task
    (False, "backups/a", "backups", True, True),
    (False, "backups/a/b/", "backups/a", True, True),
    (False, "backups", "backups", True, True),
    (True, "backups", "backups", True, True),
    # allowed: shared string prefix, siblings, delete off both ways
    (True, "backups", "backups-2", False, False),
    (True, "backups/a", "backups/a-old", False, False),
    (False, "backups-2", "backups", True, False),
    (True, "backups/a", "backups/b", False, False),
    (False, "backups", "backups/a", False, False),
    (False, "backups/a", "backups", False, False),
    (True, "backups/a", "backups/a/b/..", False, True),
    # one-way rule: a delete task INSIDE a plain parent, or a plain parent
    # ABOVE a delete child, is not at risk and must stay allowed
    (True, "backups/a", "backups", False, False),
    (False, "backups", "backups/a", True, False),
]


@pytest.mark.parametrize("cand_delete,cand,other,other_delete,refused", CASES)
def test_overlap_rule_table(world, cand_delete, cand, other, other_delete, refused):
    engine, source_id, tmp_path = world
    _store(engine, source_id, "other-task", tmp_path / other, delete=other_delete, enabled=False)
    candidate = Task(**_payload(source_id, "cand", tmp_path / cand, delete=cand_delete))
    with Session(engine) as s:
        problem = runner.delete_overlap_problem(s, candidate)
    if refused:
        assert problem and "other-task" in problem
        # the message must describe the real direction
        if cand_delete:
            assert "equals or contains the destination of task 'other-task'" in problem
        else:
            assert "is the same as or inside the destination of task 'other-task'" in problem
    else:
        assert problem is None


ZFS_ROOTS = "cache/docker_remote"


def _fake_mountpoints(monkeypatch, table):
    """Stand in for `zfs get mountpoint`: dataset -> property value."""
    monkeypatch.setattr(runner.settings, "zfs_dest_roots", ZFS_ROOTS)
    monkeypatch.setattr(runner, "_zfs_mountpoint", lambda ds: table[ds])


# (rsync delete path, syncoid mountpoint, refused?) relative to tmp_path
ZFS_CASES = [
    ("backups", "backups/app", True),
    ("backups", "backups", True),
    ("backups/", "backups/app/deep", True),
    ("backups", "backups-2/app", False),
    ("backups/app", "backups", False),  # dataset ABOVE the delete dir: not at risk
    ("backups", "none", False),
]


@pytest.mark.parametrize("rsync_path,mount,refused", ZFS_CASES)
def test_syncoid_mountpoint_vs_rsync_delete_both_directions(
    world, monkeypatch, rsync_path, mount, refused
):
    engine, source_id, tmp_path = world
    ds = "cache/docker_remote/app"
    value = mount if mount == "none" else str(tmp_path / mount)
    _fake_mountpoints(monkeypatch, {ds: value})
    # stored syncoid, candidate rsync delete (API create / update of the delete task)
    _store(engine, source_id, "z", ds, task_type="syncoid", enabled=False)
    with Session(engine) as s:
        rsync_delete = Task(**_payload(source_id, "r", tmp_path / rsync_path, delete=True))
        problem = runner.delete_overlap_problem(s, rsync_delete)
    assert (problem is not None) == refused
    if refused:
        assert "'z'" in problem and "equals or contains" in problem
    # stored rsync delete, candidate syncoid (a dataset created into the tree)
    other_engine_id = _store(engine, source_id, "r", tmp_path / rsync_path, delete=True)
    with Session(engine) as s:
        sy = Task(**_payload(source_id, "z2", ds, task_type="syncoid"))
        problem = runner.delete_overlap_problem(s, sy)
    assert (problem is not None) == refused
    if refused:
        assert "'r'" in problem and "inside" in problem
    assert other_engine_id


def test_unresolvable_zfs_mountpoint_fails_closed_only_when_delete_is_involved(
    world, monkeypatch
):
    engine, source_id, tmp_path = world
    monkeypatch.setattr(runner.settings, "zfs_dest_roots", ZFS_ROOTS)

    def boom(ds):
        raise runner.ZfsMountpointUnresolved("zfs missing")

    monkeypatch.setattr(runner, "_zfs_mountpoint", boom)
    _store(engine, source_id, "z", "cache/docker_remote/app", task_type="syncoid")
    with Session(engine) as s:
        problem = runner.delete_overlap_problem(
            s, Task(**_payload(source_id, "r", tmp_path / "backups", delete=True))
        )
        assert problem and "'z'" in problem and "unresolved" in problem
        # no delete anywhere: mountpoints are never consulted
        assert (
            runner.delete_overlap_problem(
                s, Task(**_payload(source_id, "r2", tmp_path / "backups"))
            )
            is None
        )
    for legacy in ("legacy", "-", ""):
        monkeypatch.setattr(runner, "_zfs_mountpoint", lambda ds, v=legacy: v)
        with Session(engine) as s:
            problem = runner.delete_overlap_problem(
                s, Task(**_payload(source_id, "r", tmp_path / "backups", delete=True))
            )
        assert problem and "unresolved" in problem, legacy


FAKE_ZFS = """#!/bin/sh
# zfs get -H -o value mountpoint <name>
case "$6" in
  cache/docker_remote) echo /mnt/cache/docker_remote ;;
  cache/docker_remote/legacyds) echo legacy ;;
  cache/docker_remote/off) echo none ;;
  *) echo "cannot open '$6': dataset does not exist" >&2; exit 1 ;;
esac
"""


@pytest.mark.parametrize(
    "dataset,expected",
    [
        ("cache/docker_remote", "/mnt/cache/docker_remote"),
        ("cache/docker_remote/new/deep", "/mnt/cache/docker_remote/new/deep"),
        ("cache/docker_remote/off", "none"),
        ("cache/docker_remote/legacyds", "legacy"),
    ],
)
def test_zfs_mountpoint_reads_property_and_inherits_for_missing_dataset(
    tmp_path, monkeypatch, dataset, expected
):
    bin_dir = tmp_path / "zbin"
    bin_dir.mkdir()
    z = bin_dir / "zfs"
    z.write_text(FAKE_ZFS)
    z.chmod(z.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{bin_dir}:" + os.environ["PATH"])
    assert runner._zfs_mountpoint(dataset) == expected


@pytest.mark.parametrize(
    "stderr",
    [
        "cannot open 'cache/docker_remote/app': permission denied",
        "internal error: out of memory",
        "",
    ],
)
def test_zfs_mountpoint_inherits_only_when_the_dataset_does_not_exist(
    tmp_path, monkeypatch, stderr
):
    """Any failure other than 'dataset does not exist' is unresolved, never inherited."""
    bin_dir = tmp_path / "zbin"
    bin_dir.mkdir()
    z = bin_dir / "zfs"
    z.write_text(
        "#!/bin/sh\n"
        'if [ "$6" = "cache/docker_remote/app" ]; then\n'
        f"  echo {shlex.quote(stderr)} >&2; exit 1\n"
        "fi\n"
        'echo /mnt/cache/docker_remote\n'
    )
    z.chmod(z.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{bin_dir}:" + os.environ["PATH"])
    with pytest.raises(runner.ZfsMountpointUnresolved):
        runner._zfs_mountpoint("cache/docker_remote/app")


def test_zfs_mountpoint_without_zfs_binary_or_dataset_is_unresolved(tmp_path, monkeypatch):
    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    with pytest.raises(runner.ZfsMountpointUnresolved):
        runner._zfs_mountpoint("cache/docker_remote/app")
    bin_dir = tmp_path / "zbin"
    bin_dir.mkdir()
    z = bin_dir / "zfs"
    z.write_text(FAKE_ZFS)
    z.chmod(z.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", str(bin_dir))
    with pytest.raises(runner.ZfsMountpointUnresolved):
        runner._zfs_mountpoint("other/pool/app")


def test_syncoid_delete_flag_is_not_a_filesystem_delete(world):
    engine, source_id, tmp_path = world
    _store(engine, source_id, "o", tmp_path / "backups" / "a")
    sy = Task(
        **_payload(source_id, "sy", "cache/docker_remote", task_type="syncoid", delete=True)
    )
    with Session(engine) as s:
        assert runner.delete_overlap_problem(s, sy) is None


@pytest.mark.asyncio
async def test_api_create_refuses_delete_parent_and_child_of_delete(world):
    engine, source_id, tmp_path = world
    _store(engine, source_id, "inner", tmp_path / "backups" / "inner", enabled=False)
    with Session(engine) as s:
        with pytest.raises(HTTPException) as exc:
            await tasks_api.create_task(
                tasks_api.TaskIn(**_payload(source_id, "wide", tmp_path / "backups", delete=True)), s
            )
        assert exc.value.status_code == 422 and "inner" in exc.value.detail
        assert [t.name for t in s.exec(__import__("sqlmodel").select(Task)).all()] == ["inner"]

    _store(engine, source_id, "deleter", tmp_path / "backups-2", delete=True)
    with Session(engine) as s:
        with pytest.raises(HTTPException) as exc:
            await tasks_api.create_task(
                tasks_api.TaskIn(**_payload(source_id, "child", tmp_path / "backups-2" / "c")), s
            )
        assert exc.value.status_code == 422 and "deleter" in exc.value.detail


@pytest.mark.asyncio
async def test_api_create_allows_prefix_sibling(world):
    engine, source_id, tmp_path = world
    _store(engine, source_id, "deleter", tmp_path / "backups", delete=True)
    with Session(engine) as s:
        out = await tasks_api.create_task(
            tasks_api.TaskIn(**_payload(source_id, "sib", tmp_path / "backups-2")), s
        )
        assert out.name == "sib"


@pytest.mark.asyncio
async def test_api_update_refuses_turning_delete_on_and_moving_inside(world):
    engine, source_id, tmp_path = world
    _store(engine, source_id, "inner", tmp_path / "backups" / "inner")
    a = _store(engine, source_id, "a", tmp_path / "backups")
    b = _store(engine, source_id, "b", tmp_path / "elsewhere")
    with Session(engine) as s:
        with pytest.raises(HTTPException) as exc:
            await tasks_api.update_task(
                a, tasks_api.TaskIn(**_payload(source_id, "a", tmp_path / "backups", delete=True)), s
            )
        assert exc.value.status_code == 422 and "inner" in exc.value.detail
    _store(engine, source_id, "deleter", tmp_path / "backups-3", delete=True)
    with Session(engine) as s:
        with pytest.raises(HTTPException) as exc:
            await tasks_api.update_task(
                b, tasks_api.TaskIn(**_payload(source_id, "b", tmp_path / "backups-3" / "b")), s
            )
        assert exc.value.status_code == 422 and "deleter" in exc.value.detail
        # an unrelated edit of a row never conflicts with itself
        out = await tasks_api.update_task(
            b, tasks_api.TaskIn(**_payload(source_id, "b2", tmp_path / "elsewhere")), s
        )
        assert out.name == "b2"


FAKE_SSH = """#!/bin/sh
# stand-in for ssh: drop the options and the host, run the remote command here
while [ $# -gt 0 ]; do
  case "$1" in
    -i|-p|-o|-l|-F|-c|-m|-b|-e|-E|-J|-L|-R|-D|-W|-S|-w|-O|-Q|-B|-I) shift 2 ;;
    -*) shift ;;
    *) break ;;
  esac
done
shift
exec "$@"
"""


@pytest.fixture
def local_rsync(tmp_path, monkeypatch):
    if not shutil.which("rsync"):
        pytest.skip("rsync is not installed")
    probe = subprocess.run(["rsync", "--info=help"], capture_output=True)
    if probe.returncode != 0:
        pytest.skip("the runner's rsync argv needs GNU rsync (--info); this host has openrsync")
    bin_dir = tmp_path / "fakebin"
    bin_dir.mkdir()
    ssh = bin_dir / "ssh"
    ssh.write_text(FAKE_SSH)
    ssh.chmod(ssh.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{bin_dir}:" + __import__("os").environ["PATH"])
    src = tmp_path / "src"
    src.mkdir()
    (src / "new.txt").write_text("new")
    return src


async def _run(engine, task_id):
    admission = await runner.admit_run(task_id)
    run_id = admission.accepted_run_id()
    await runner.start_admitted_run(run_id)
    with Session(engine) as s:
        return s.get(Run, run_id)


def _stored(engine, source_id, tmp_path, src, name, path, **fields):
    tid = _store(engine, source_id, name, path, **fields)
    with Session(engine) as s:
        t = s.get(Task, tid)
        t.remote_path = f"{src}/"
        s.add(t)
        s.commit()
    return tid


@pytest.mark.asyncio
async def test_stored_offending_row_fails_before_transfer_and_other_destination_is_unchanged(
    world, local_rsync
):
    engine, source_id, tmp_path = world
    other_dest = tmp_path / "backups" / "other"
    other_dest.mkdir(parents=True)
    (other_dest / "precious.txt").write_text("keep")
    # Both rows are stored directly: this is the row the API would now refuse.
    _stored(engine, source_id, tmp_path, local_rsync, "other-task", other_dest, enabled=False)
    wide = _stored(engine, source_id, tmp_path, local_rsync, "wide", tmp_path / "backups", delete=True)

    run = await _run(engine, wide)

    assert run.state == RunState.failed
    assert "other-task" in run.error_message
    assert (other_dest / "precious.txt").read_text() == "keep"
    assert not (tmp_path / "backups" / "new.txt").exists()
    log = (runner.settings.log_dir / run.log_filename).read_text()
    assert "no transfer was started" in log


@pytest.mark.asyncio
async def test_real_rsync_delete_still_deletes_without_overlap(world, local_rsync):
    probe = subprocess.run(["rsync", "--info=help"], capture_output=True)
    if probe.returncode != 0:
        pytest.skip("the runner's rsync argv needs GNU rsync (--info); this host has openrsync")
    engine, source_id, tmp_path = world
    dest = tmp_path / "backups" / "solo"
    dest.mkdir(parents=True)
    (dest / "stale.txt").write_text("stale")
    sibling = tmp_path / "backups" / "solo-2"
    sibling.mkdir()
    (sibling / "keep.txt").write_text("keep")
    _stored(engine, source_id, tmp_path, local_rsync, "sib", sibling)
    solo = _stored(engine, source_id, tmp_path, local_rsync, "solo", dest, delete=True)

    run = await _run(engine, solo)

    assert run.state == RunState.success, run.error_message
    assert (dest / "new.txt").read_text() == "new"
    assert not (dest / "stale.txt").exists()
    assert (sibling / "keep.txt").read_text() == "keep"


@pytest.mark.asyncio
async def test_real_rsync_control_the_same_rows_really_delete_without_the_guard(
    world, local_rsync, monkeypatch
):
    """Control: with the launch guard bypassed, real GNU rsync --delete removes the
    other task's file, so the preservation asserted above is the guard's doing."""
    engine, source_id, tmp_path = world
    other_dest = tmp_path / "backups" / "other"
    other_dest.mkdir(parents=True)
    (other_dest / "precious.txt").write_text("keep")
    _stored(engine, source_id, tmp_path, local_rsync, "other-task", other_dest, enabled=False)
    wide = _stored(engine, source_id, tmp_path, local_rsync, "wide", tmp_path / "backups", delete=True)
    monkeypatch.setattr(runner, "delete_overlap_problem", lambda *a, **k: None)

    run = await _run(engine, wide)

    assert run.state == RunState.success, run.error_message
    assert not (other_dest / "precious.txt").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["rsync", "zfs"])
async def test_stored_offending_row_never_starts_a_transfer_process(world, monkeypatch, kind):
    """Needs no rsync binary: no subprocess may be spawned at all."""
    engine, source_id, tmp_path = world
    spawned = []

    async def spy(*args, **kwargs):
        spawned.append(args)
        raise AssertionError("a transfer process was started")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spy)
    if kind == "rsync":
        _store(engine, source_id, "other-task", tmp_path / "backups" / "other", enabled=False)
    else:
        _fake_mountpoints(monkeypatch, {"cache/docker_remote/app": str(tmp_path / "backups" / "app")})
        _store(engine, source_id, "other-task", "cache/docker_remote/app", task_type="syncoid", enabled=False)
    wide = _store(engine, source_id, "wide", tmp_path / "backups", delete=True)

    run = await _run(engine, wide)

    assert run.state == RunState.failed
    assert "other-task" in run.error_message
    assert spawned == []
