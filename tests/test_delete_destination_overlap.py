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
    else:
        assert problem is None


def test_zfs_destinations_are_compared_by_dataset_components(world):
    engine, source_id, tmp_path = world
    _store(engine, source_id, "z", "cache/docker_remote/app", task_type="syncoid", delete=False)
    with Session(engine) as s:
        # a syncoid row never makes an rsync path overlap (separate namespace)
        rsync_delete = Task(**_payload(source_id, "r", tmp_path / "backups", delete=True))
        assert runner.delete_overlap_problem(s, rsync_delete) is None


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
    -i|-p|-o) shift 2 ;;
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
