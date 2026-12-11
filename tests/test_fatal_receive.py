# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Mike O'Toole
"""Fail fast on a PROVEN fatal receive error, and release ownership safely (card B).

Root cause: `_execute_run` waited for the child until it exited or the wall
ceiling passed, even after the log had proven the destination cannot be written
(ENOSPC). A lingering pipeline then held the source lock, the destination
exclusion and a global slot for the whole ceiling.

Contract under test (every process here is a test-owned fake; nothing real):

* only a POSITIVELY classified fatal receive line on STDERR, in the shape of the
  run's own tool, ends the run early. Silence, slowness, progress, stdout text
  and look-alike lines never do;
* the whole process group is reaped by the existing TERM -> KILL machinery, plus
  a KILL sweep for TERM-immune descendants, and the owners (destination, global
  slot, source) are released only after that, each exactly once;
* the run is an honest `failed` with cause `enospc`; the wall ceiling is
  unchanged.
"""
import asyncio

import pytest
from pullbackup.models import Run, RunState
from pullbackup.services import log_capture as lc
from pullbackup.services import run_diagnostics as diag
from pullbackup.services import runner
from sqlmodel import Session

from test_run_admission import create_source_tasks, sqlite_engine  # noqa: F401
from test_run_cancellation import (  # noqa: F401
    beat_file,
    drain,
    drain_leftover_executions,
    make_syncoid_task,
    process_state,
    start_blocking_run,
    wait_for_child_pid,
    wait_for_first_beat,
    wait_until_dead,
    wait_until_stopped_beating,
)
from test_run_timeout import use_timeout, wait_for_state  # noqa: F401

RSYNC_FATAL = 'rsync: [receiver] write failed on "/data/x": No space left on device (28)'
SYNCOID_FATAL = "cannot receive new filesystem stream: out of space"


@pytest.fixture
def stub(tmp_path, monkeypatch):
    """Install a fake tool. The grandchild IGNORES TERM, as a stuck ssh/zfs may."""
    released = []

    def install(program, name, *, stderr="", stdout="", lead=0.3, leader_exits=False):
        release_file = tmp_path / f"{name}.release"
        child_pid_file = tmp_path / f"{name}.child"
        bin_dir = tmp_path / name
        bin_dir.mkdir()
        script = (
            "#!/bin/sh\n"
            "sh -c 'trap \"\" TERM; i=0; while [ $i -lt 6000 ]; do\n"
            '  echo $i > "$PULLBACK_TEST_CHILD_BEAT_FILE"\n'
            "  sleep 0.05\n  i=$((i+1))\ndone' &\n"
            'echo $! > "$PULLBACK_TEST_CHILD_PID_FILE"\n'
            f"sleep {lead}\n"
        )
        if stdout:
            script += f"printf '%s\\n' '{stdout}'\n"
        if stderr:
            script += f"printf '%s\\n' '{stderr}' >&2\n"
        if leader_exits:
            script += "exit 11\n"
        script += (
            "i=0\n"
            'while [ ! -f "$PULLBACK_TEST_RELEASE_FILE" ] && [ $i -lt 6000 ]; do\n'
            "  sleep 0.01\n  i=$((i+1))\ndone\nexit 0\n"
        )
        path = bin_dir / program
        path.write_text(script)
        path.chmod(0o755)
        monkeypatch.setenv("PATH", f"{bin_dir}:/bin:/usr/bin")
        monkeypatch.setenv("PULLBACK_TEST_RELEASE_FILE", str(release_file))
        monkeypatch.setenv("PULLBACK_TEST_CHILD_PID_FILE", str(child_pid_file))
        monkeypatch.setenv("PULLBACK_TEST_CHILD_BEAT_FILE", str(beat_file(child_pid_file)))
        released.append(release_file)
        return release_file, child_pid_file

    yield install
    for release_file in released:
        release_file.touch()


def make_task(engine, tmp_path, tool):
    if tool == "syncoid":
        return make_syncoid_task(engine, tmp_path)
    (task,) = create_source_tasks(engine, count=1)
    return task


CASES = [("rsync", RSYNC_FATAL), ("syncoid", SYNCOID_FATAL)]


@pytest.mark.asyncio
@pytest.mark.parametrize("tool,line", CASES)
async def test_proven_enospc_ends_run_reaps_tree_and_releases_once_after_proof(
    sqlite_engine, tmp_path, monkeypatch, stub, tool, line
):
    use_timeout(monkeypatch, 600)  # the wall ceiling is nowhere near
    task = make_task(sqlite_engine, tmp_path, tool)
    release_file, child_pid_file = stub(tool, f"fatal-{tool}", stderr=line)
    sem_before = runner._global_sem._value
    snaps = []
    real_reap = runner._reap_fatal_group

    async def spy(proc):
        child = int(child_pid_file.read_text())
        snaps.append(
            {
                "source_locked": any(l.locked() for l in runner._source_locks.values()),
                "sem": runner._global_sem._value,
                "dest_held": len(runner._active_destinations),
            }
        )
        result = await real_reap(proc)
        snaps.append({"child_state_after": process_state(child)})
        return result

    monkeypatch.setattr(runner, "_reap_fatal_group", spy)
    run_id, execution, captured = await start_blocking_run(
        sqlite_engine, task.id, monkeypatch
    )
    child_pid = await wait_for_child_pid(child_pid_file)
    beat = await wait_for_first_beat(child_pid_file)
    try:
        run = await wait_for_state(sqlite_engine, run_id, (RunState.failed,), timeout=15)
        await asyncio.wait_for(execution, 15)
    finally:
        await drain(execution, release_file, captured.get("process"))

    assert run.state == RunState.failed
    assert run.exit_code == -1
    assert "fatal receive" in run.error_message
    assert "no space left on device" in run.error_message
    assert '"cause": "enospc"' in run.diagnostic
    assert await wait_until_stopped_beating(beat), "descendants kept working"
    assert await wait_until_dead(child_pid), "TERM-immune descendant survived"
    # Ownership was held while the cleanup ran, and the tree was gone before release.
    assert len(snaps) == 2, "the reap must run exactly once"
    assert snaps[0] == {"source_locked": True, "sem": sem_before - 1, "dest_held": 1}
    assert snaps[1]["child_state_after"] in (None, "Z")
    # ...and released exactly once afterwards (a double release would exceed it).
    assert runner._global_sem._value == sem_before
    assert not any(l.locked() for l in runner._source_locks.values())
    assert runner._active_destinations == {}


@pytest.mark.asyncio
async def test_unproven_reap_keeps_every_owner_held_until_the_group_is_gone(
    sqlite_engine, tmp_path, monkeypatch, stub
):
    """A group still signalable at the bound (a D-state zfs receive) is NOT
    proof: the run is failed 'NOT proven' but source, destination and the
    global slot stay held, then are released exactly once after proof."""
    use_timeout(monkeypatch, 600)
    monkeypatch.setattr(runner, "FATAL_REAP_SECONDS", 0.5)
    monkeypatch.setattr(runner, "FATAL_HOLD_POLL_SECONDS", 0.1)
    (task,) = create_source_tasks(sqlite_engine, count=1)
    release_file, child_pid_file = stub("rsync", "unproven", stderr=RSYNC_FATAL)
    stuck = {"on": True}
    real_killpg = runner.os.killpg

    def sticky_killpg(pgid, sig):
        # Really kills, but while `stuck` the group never reports gone.
        try:
            real_killpg(pgid, sig)
        except ProcessLookupError:
            if not stuck["on"]:
                raise

    monkeypatch.setattr(runner.os, "killpg", sticky_killpg)
    sem_before = runner._global_sem._value
    run_id, execution, captured = await start_blocking_run(
        sqlite_engine, task.id, monkeypatch
    )
    await wait_for_child_pid(child_pid_file)
    try:
        run = await wait_for_state(sqlite_engine, run_id, (RunState.failed,), timeout=15)
        assert "NOT proven" in run.error_message
        await asyncio.sleep(0.5)  # well past the reap bound
        assert not execution.done(), "owners were released without cleanup proof"
        assert any(l.locked() for l in runner._source_locks.values())
        assert runner._global_sem._value == sem_before - 1
        assert len(runner._active_destinations) == 1
        stuck["on"] = False  # now the group can be proven empty
        await asyncio.wait_for(execution, 15)
    finally:
        stuck["on"] = False
        await drain(execution, release_file, captured.get("process"))
    assert runner._global_sem._value == sem_before
    assert not any(l.locked() for l in runner._source_locks.values())
    assert runner._active_destinations == {}


@pytest.mark.asyncio
async def test_operator_cancel_during_the_fatal_reap_ends_cancelled_after_the_reap(
    sqlite_engine, tmp_path, monkeypatch, stub
):
    use_timeout(monkeypatch, 600)
    (task,) = create_source_tasks(sqlite_engine, count=1)
    release_file, child_pid_file = stub("rsync", "cancelreap", stderr=RSYNC_FATAL)
    entered = asyncio.Event()
    finished = []
    real_reap = runner._reap_fatal_group

    async def slow_reap(proc):
        entered.set()
        await asyncio.sleep(0.5)  # the cancel lands while this runs
        result = await real_reap(proc)
        finished.append(process_state(int(child_pid_file.read_text())))
        return result

    monkeypatch.setattr(runner, "_reap_fatal_group", slow_reap)
    sem_before = runner._global_sem._value
    run_id, execution, captured = await start_blocking_run(
        sqlite_engine, task.id, monkeypatch
    )
    await wait_for_child_pid(child_pid_file)
    try:
        await asyncio.wait_for(entered.wait(), 15)
        await runner.cancel_run(run_id)
        run = await wait_for_state(
            sqlite_engine, run_id, (RunState.cancelled, RunState.failed), timeout=15
        )
        await asyncio.gather(execution, return_exceptions=True)
    finally:
        await drain(execution, release_file, captured.get("process"))
    assert run.state == RunState.cancelled
    assert finished and finished[0] in (None, "Z"), "reap did not finish before the end"
    assert runner._global_sem._value == sem_before
    assert not any(l.locked() for l in runner._source_locks.values())
    assert runner._active_destinations == {}


def _collect_frames(feeds):
    frames = []
    framer = lc.Framer(lambda f: frames.append((f, framer.continuation)), max_frame=100)
    for data in feeds:
        framer.feed(data)
    framer.finish()
    return frames


OVERSIZED_FATAL_FEEDS = [
    [b"x" * 100 + RSYNC_FATAL.encode() + b"\n"],  # one feed, exact max prefix
    [b"x" * 100, RSYNC_FATAL.encode() + b"\n"],  # chunked: pending prefix, then fatal
    [b"x" * 250 + RSYNC_FATAL.encode() + b"\n"],  # long prefix
    [b"x" * 50, b"x" * 50, RSYNC_FATAL.encode(), b"\n"],  # many small feeds
]


@pytest.mark.parametrize("feeds", OVERSIZED_FATAL_FEEDS)
def test_a_continuation_chunk_of_an_oversized_line_is_never_proof(feeds):
    cap = lc.LogCapture(open("/dev/null", "wb"), fatal=diag.fatal_receive_pattern("rsync"))
    _, err = cap.make_framers()
    err._max = 100
    for data in feeds:
        err.feed(data)
    err.finish()
    assert not cap.fatal_event.is_set()


def test_framer_marks_only_the_first_frame_of_each_physical_line():
    frames = _collect_frames([b"y" * 250 + b"\nshort\n"])
    assert [c for _, c in frames] == [False, True, True, False]
    assert _collect_frames([b"ab\n", b"cd\n"]) == [(b"ab\n", False), (b"cd\n", False)]


def test_a_fatal_line_right_after_an_oversized_line_still_signals():
    cap = lc.LogCapture(open("/dev/null", "wb"), fatal=diag.fatal_receive_pattern("rsync"))
    _, err = cap.make_framers()
    err._max = 100
    err.feed(b"x" * 250 + b"\n")
    assert not cap.fatal_event.is_set()
    err.feed(RSYNC_FATAL.encode() + b"\n")
    assert cap.fatal_event.is_set()


@pytest.mark.asyncio
async def test_healthy_quiet_and_slow_transfer_is_not_killed(
    sqlite_engine, tmp_path, monkeypatch, stub
):
    """Silence and slowness are never proof. Stdout carrying the fatal text
    verbatim (a file NAMED like the error) is not proof either."""
    use_timeout(monkeypatch, 600)
    (task,) = create_source_tasks(sqlite_engine, count=1)
    release_file, child_pid_file = stub("rsync", "healthy", stdout=RSYNC_FATAL, lead=0.3)

    async def never(proc):  # pragma: no cover - failing is the point
        raise AssertionError("a healthy run must not reach the fatal reap")

    monkeypatch.setattr(runner, "_reap_fatal_group", never)
    run_id, execution, captured = await start_blocking_run(
        sqlite_engine, task.id, monkeypatch
    )
    await wait_for_child_pid(child_pid_file)
    try:
        await asyncio.sleep(runner.FATAL_EXIT_GRACE_SECONDS + 2.0)  # past line, grace, quiet
        with Session(sqlite_engine) as session:
            assert session.get(Run, run_id).state == RunState.running
        assert captured["process"].returncode is None
        release_file.touch()
        run = await wait_for_state(sqlite_engine, run_id, (RunState.success,), timeout=15)
    finally:
        await drain(execution, release_file, captured.get("process"))
    assert run.exit_code == 0


@pytest.mark.asyncio
async def test_a_tool_that_exits_by_itself_after_its_fatal_line_keeps_its_exit_code(
    sqlite_engine, tmp_path, monkeypatch, stub
):
    """The usual real shape: print the error, exit. No reap; exit 11 recorded and
    classified the ordinary way (cause enospc from the log)."""
    use_timeout(monkeypatch, 600)
    (task,) = create_source_tasks(sqlite_engine, count=1)
    release_file, _ = stub("rsync", "selfexit", stderr=RSYNC_FATAL, leader_exits=True, lead=0.0)

    async def never(proc):  # pragma: no cover
        raise AssertionError("no reap when the leader exits within the grace")

    monkeypatch.setattr(runner, "_reap_fatal_group", never)
    run_id, execution, captured = await start_blocking_run(
        sqlite_engine, task.id, monkeypatch
    )
    try:
        run = await wait_for_state(sqlite_engine, run_id, (RunState.failed,), timeout=15)
    finally:
        await drain(execution, release_file, captured.get("process"))
    assert run.exit_code == 11
    assert '"cause": "enospc"' in run.diagnostic


@pytest.mark.asyncio
async def test_a_leader_that_already_exited_keeps_its_real_exit_code(monkeypatch):
    """The natural exit wins when both are ready: no reap, the tool's own code."""

    async def never(proc):  # pragma: no cover
        raise AssertionError("no reap when the leader already exited")

    monkeypatch.setattr(runner, "_reap_fatal_group", never)
    proc = await asyncio.create_subprocess_exec("/bin/sh", "-c", "exit 11")
    await proc.wait()
    event = asyncio.Event()
    event.set()
    assert await runner._await_bounded(proc, None, 0, event) == 11


@pytest.mark.asyncio
async def test_wall_ceiling_still_applies_to_a_quiet_run(
    sqlite_engine, tmp_path, monkeypatch, stub
):
    use_timeout(monkeypatch, 1)
    (task,) = create_source_tasks(sqlite_engine, count=1)
    release_file, _ = stub("rsync", "ceiling", lead=0.0)
    run_id, execution, captured = await start_blocking_run(
        sqlite_engine, task.id, monkeypatch
    )
    try:
        run = await wait_for_state(sqlite_engine, run_id, (RunState.failed,), timeout=15)
    finally:
        await drain(execution, release_file, captured.get("process"))
    assert "execution timeout" in run.error_message


@pytest.mark.asyncio
async def test_operator_cancel_during_a_healthy_run_still_cancels(
    sqlite_engine, tmp_path, monkeypatch, stub
):
    use_timeout(monkeypatch, 600)
    (task,) = create_source_tasks(sqlite_engine, count=1)
    release_file, child_pid_file = stub("rsync", "cancel", lead=0.0)
    run_id, execution, captured = await start_blocking_run(
        sqlite_engine, task.id, monkeypatch
    )
    await wait_for_child_pid(child_pid_file)
    try:
        await runner.cancel_run(run_id)
        run = await wait_for_state(
            sqlite_engine, run_id, (RunState.cancelled,), timeout=15
        )
    finally:
        await drain(execution, release_file, captured.get("process"))
    assert run.state == RunState.cancelled


# ---- the classifier: what is, and is not, proof -----------------------------

POSITIVE = [
    ("rsync", RSYNC_FATAL),
    ("rsync", 'rsync: write failed on "/d/é ü.bin": No space left on device (28)'),
    ("syncoid", SYNCOID_FATAL),
    ("syncoid", "cannot receive incremental stream: out of space"),
    ("syncoid", "CRITICAL ERROR: cannot receive new filesystem stream: out of space"),
]
NEGATIVE = [
    ("rsync", ""),
    ("rsync", "      1,234,567  45%   12.34MB/s    0:00:03"),
    ("rsync", "No space left on device"),  # bare, no tool shape
    ("rsync", "ENOSPC"),
    ("rsync", "/data/rsync: write failed on x: No space left on device (28)"),
    ("rsync", RSYNC_FATAL + " and then some"),
    ("rsync", SYNCOID_FATAL),  # another tool's line
    ("syncoid", RSYNC_FATAL),
    ("syncoid", "out of space"),
    ("syncoid", "cannot receive: out of space on the moon"),
    ("syncoid", "Connection reset by peer"),
    ("scp", RSYNC_FATAL),
    ("", RSYNC_FATAL),
]


@pytest.mark.parametrize("tool,line", POSITIVE)
def test_positive_fatal_receive_lines_are_classified(tool, line):
    assert diag.fatal_receive_pattern(tool).search(line.encode())


@pytest.mark.parametrize("tool,line", NEGATIVE)
def test_everything_else_is_not_proof(tool, line):
    pattern = diag.fatal_receive_pattern(tool)
    assert pattern is None or not pattern.search(line.encode())


def test_the_positive_table_covers_every_tool_with_a_pattern():
    assert {t for t, _ in POSITIVE} == set(diag.FATAL_RECEIVE)


def test_capture_only_trusts_stderr_and_signals_once_per_proven_line():
    sink = []

    class Sink:
        def write(self, b):
            sink.append(b)

        def flush(self):
            pass

    pattern = diag.fatal_receive_pattern("rsync")
    cap = lc.LogCapture(Sink(), fatal=pattern)
    out_framer, err_framer = _framers(cap)
    out_framer.feed(RSYNC_FATAL.encode() + b"\n")
    assert not cap.fatal_event.is_set(), "stdout is file names, never proof"
    err_framer.feed(b"rsync: noise\n")
    assert not cap.fatal_event.is_set()
    err_framer.feed(RSYNC_FATAL.encode()[:20])
    assert not cap.fatal_event.is_set(), "a partial frame is not proof"
    err_framer.feed(RSYNC_FATAL.encode()[20:] + b"\r\n")
    assert cap.fatal_event.is_set()
    assert RSYNC_FATAL.encode() + b"\r\n" in b"".join(sink), "the raw line is still logged"


def test_capture_without_a_pattern_never_signals():
    cap = lc.LogCapture(open("/dev/null", "wb"))
    _, err_framer = _framers(cap)
    err_framer.feed(RSYNC_FATAL.encode() + b"\n")
    assert not cap.fatal_event.is_set()


def _framers(cap):
    return cap.make_framers()
