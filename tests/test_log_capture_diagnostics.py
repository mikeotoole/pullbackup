# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Mike O'Toole
"""Reliable run-log capture and tool-correct failure causes (card A).

Root cause (runner._execute_run, before this change): stderr was merged into
stdout on ONE inherited fd. rsync progress carries no trailing newline, so a
diagnostic written by the other stream landed on the same physical line, and
every nonzero exit was labelled `rsync exited N`, including syncoid.

Contract under test:

* each channel is read through its own pipe and framed (CR, LF, CRLF) before it
  reaches the log, so a diagnostic always starts a line whatever the chunking;
* raw bytes are preserved; the only byte ever added is the "\\n" that closes a
  frame the stream never terminated (EOF) or one longer than MAX_FRAME;
* memory is bounded by MAX_FRAME, not by stream or log size;
* failures carry the REAL tool name and a cause from a closed vocabulary, never
  log text, paths or secrets; unknown stays unknown;
* a failed run never renews last_success.
"""
import asyncio
import json
import random
import tracemalloc
from datetime import timedelta
from pathlib import Path

import pytest
from pullbackup.models import Run, RunState, Task
from pullbackup.services import due, freshness, run_diagnostics as diag, runner, scheduler
from pullbackup.services import log_capture as lc
from sqlmodel import Session

from test_due_work import (  # noqa: F401  (fixtures + helpers)
    clock,
    debt,
    drain,
    make_source,
    make_task,
    runs_for,
    sqlite_engine,
)

PROGRESS = b"      1,234,567  45%   12.34MB/s    0:00:03 (xfr#3, to-chk=7/10)"
ENOSPC = b'rsync: [receiver] write failed on "/data/secret-dir/x": No space left on device (28)'


def frames(chunks, max_frame=lc.MAX_FRAME):
    out = []
    f = lc.Framer(out.append, max_frame=max_frame)
    for c in chunks:
        f.feed(c)
    f.finish()
    return out


# ---- framing ---------------------------------------------------------------


def test_framer_every_two_way_split_preserves_bytes_and_line_starts():
    stream = PROGRESS + b"\r" + PROGRESS + b"\r\nrsync: boom\r\nlast"
    whole = b"".join(frames([stream]))
    assert whole == stream + b"\n"  # only the EOF-closing newline is added
    for i in range(len(stream) + 1):
        assert b"".join(frames([stream[:i], stream[i:]])) == whole, i


def test_framer_random_multi_way_splits_are_equivalent():
    rnd = random.Random(7)
    stream = (PROGRESS + b"\r") * 5 + b"a\nb\r\nc\rd" + "naïve ✓ 日本語\n".encode()
    whole = b"".join(frames([stream]))
    for _ in range(300):
        cuts = sorted(rnd.sample(range(len(stream) + 1), rnd.randint(1, 12)))
        parts = [stream[a:b] for a, b in zip([0] + cuts, cuts + [len(stream)])]
        assert b"".join(frames(parts)) == whole


def test_framer_emits_only_whole_frames_ending_in_a_terminator():
    for frame in frames([PROGRESS[:10], PROGRESS[10:] + b"\rx\r", b"\n", b"tail"]):
        assert frame[-1:] in (b"\r", b"\n")
    # a CR/LF/CRLF terminated frame is emitted as soon as it is complete
    out = []
    f = lc.Framer(out.append)
    f.feed(b"abc\r")
    assert out == [b"abc\r"]
    f.feed(b"def")
    assert out == [b"abc\r"] and f.pending_size == 3


def test_framer_unicode_split_inside_a_multibyte_character_is_lossless():
    text = "Zażółć gęślą jaźń — 日本語 ✓\n".encode()
    for i in range(len(text) + 1):
        assert b"".join(frames([text[:i], text[i:]])) == text


def test_framer_bounds_memory_for_an_unterminated_stream():
    out_sizes = []
    f = lc.Framer(lambda b: out_sizes.append(len(b)))
    chunk = b"x" * 65536
    tracemalloc.start()
    try:
        for _ in range(400):  # 25 MiB with no terminator at all
            f.feed(chunk)
            assert f.pending_size <= lc.MAX_FRAME
        f.finish()
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 4 * 1024 * 1024
    assert max(out_sizes) <= lc.MAX_FRAME + 1
    assert sum(out_sizes) == 400 * 65536 + len(out_sizes)  # + one closing \n per forced frame


def test_framer_small_max_frame_forces_split_and_closes_the_frame():
    assert frames([b"abcdefghij"], max_frame=4) == [b"abcd\n", b"efgh\n", b"ij\n"]


# ---- separate channels, real pipes -----------------------------------------


@pytest.mark.asyncio
async def test_two_channels_never_glue_progress_onto_a_diagnostic(tmp_path):
    log = tmp_path / "run.log"
    with open(log, "wb") as logf:
        cap = lc.LogCapture(logf)
        out_fd, err_fd = await cap.open()
        proc = await asyncio.create_subprocess_exec(
            "sh", "-c",
            f"printf '%s' '{PROGRESS.decode()}'; printf '%s\\n' 'rsync: boom' >&2; "
            f"printf '\\r%s' '{PROGRESS.decode()}'",
            stdout=out_fd, stderr=err_fd,
        )
        cap.release_child_ends()
        await proc.wait()
        await cap.settle()
    lines = log.read_bytes().replace(b"\r", b"\n").split(b"\n")
    assert b"rsync: boom" in lines  # a line of its own, not glued to progress
    assert not any(b"rsync: boom" in l and l != b"rsync: boom" for l in lines)


@pytest.mark.asyncio
async def test_settle_is_bounded_when_a_grandchild_keeps_the_pipe_open(tmp_path):
    log = tmp_path / "run.log"
    with open(log, "wb") as logf:
        cap = lc.LogCapture(logf)
        out_fd, err_fd = await cap.open()
        proc = await asyncio.create_subprocess_exec(
            "sh", "-c", "echo hi; sleep 30 & exit 3", stdout=out_fd, stderr=err_fd,
        )
        cap.release_child_ends()
        loop = asyncio.get_running_loop()
        t0 = loop.time()
        # the survivor holds the pipes open, yet the run's own wait is NOT held by them
        assert await proc.wait() == 3
        assert loop.time() - t0 < 5
        await cap.settle(timeout=0.5)
        assert loop.time() - t0 < 5
    assert log.read_bytes() == b"hi\n"


# ---- diagnostics -----------------------------------------------------------


def classify(tmp_path, task_type, code, body: bytes):
    p = tmp_path / "x.log"
    p.write_bytes(body)
    return diag.classify(task_type, code, p)


WARN24 = b"rsync warning: some files vanished before they could be transferred (code 24) at main.c(1338) [generator=3.2.7]\n"
VAN = b'file has vanished: "/srv/private/a"\n'

CASES = [
    # (task_type, exit, log, cause)
    ("rsync", 11, ENOSPC + b"\n", "enospc"),
    ("rsync", 11, b"      1,234  45%   1MB/s    0:00:03" + ENOSPC + b"\n", "enospc"),  # glued (legacy log)
    ("syncoid", 2, b"cannot receive new filesystem stream: out of space\n", "enospc"),
    ("rsync", 255, b"ssh: connect to host h port 22: Connection refused\n", "transport"),
    ("rsync", 12, b"rsync: connection unexpectedly closed (0 bytes received so far) [Receiver]\n", "transport"),
    ("syncoid", 1, b"user@h: Permission denied (publickey).\n", "transport"),
    ("syncoid", 1, b"Host key verification failed.\n", "transport"),
    ("syncoid", 2, b"CRITICAL ERROR: Target tank/x exists but has no snapshots matching with tank/y!\n", "lineage"),
    ("syncoid", 2, b"cannot receive incremental stream: destination tank/x has been modified\nsince most recent snapshot\n", "lineage"),
    ("syncoid", 2, b"cannot receive incremental stream: most recent snapshot of tank/x does not\nmatch incremental source\n", "lineage"),
    ("rsync", 24, VAN + WARN24, "incomplete"),
    ("rsync", 24, VAN + b'skipping non-regular file "dev/x"\n' + WARN24, "incomplete"),
    ("rsync", 23, b'rsync error: some files/attrs were not transferred (see previous errors) (code 23) at main.c(1338) [sender=3.2.7]\n', "incomplete"),
    ("rsync", 24, VAN, "incomplete"),  # truncated: no warning
    ("rsync", 23, b'rsync: [sender] send_files failed to open "/x": Permission denied (13)\n', "unknown"),
    ("rsync", 1, b"", "unknown"),  # empty log
    ("syncoid", 2, b"\xff\xfe\x00 garbage \x80\n", "unknown"),  # undecodable
    ("syncoid", 7, "something novel ✓ 日本語\n".encode(), "unknown"),  # Unicode, unknown
    ("rsync", 5, b"x" * 100000, "unknown"),  # one giant malformed line
]


@pytest.mark.parametrize("task_type,code,body,cause", CASES)
def test_cause_vocabulary_and_tool_name(tmp_path, task_type, code, body, cause):
    d = classify(tmp_path, task_type, code, body)
    assert d.cause == cause
    assert d.tool == task_type
    assert d.message.startswith(f"{task_type} exited {code}")
    other = "syncoid" if task_type == "rsync" else "rsync"
    assert other not in d.message
    assert d.cause in diag.CAUSES
    # no private data: neither paths, hosts, users nor log text leak into the message
    for leaked in ("/srv", "/data", "secret", "tank/", "user@", "日本語", "dev/x"):
        assert leaked not in d.message


def test_success_has_no_diagnostic(tmp_path):
    assert classify(tmp_path, "rsync", 0, ENOSPC).cause == ""


def test_vanished_only_keeps_the_exact_coverage_claim_and_nonregular_is_not_complete(tmp_path):
    d = classify(tmp_path, "rsync", 24, VAN + WARN24)
    assert d.coverage.coverage == "incomplete_vanished" and d.coverage.omitted == 1
    d = classify(tmp_path, "rsync", 24, VAN + b'skipping non-regular file "dev/x"\n' + WARN24)
    assert d.coverage.coverage == ""  # skipped nonregular objects are NOT a complete/vanished-only run
    # arbitrary suffix after the vanished path is not the vanished classification
    d = classify(tmp_path, "rsync", 24, b'file has vanished: "/a" extra\n' + WARN24)
    assert d.coverage.coverage == ""


def test_enospc_wins_over_a_mixed_log_and_real_causes_are_retained(tmp_path):
    body = VAN + WARN24 + b"Connection reset by peer\n" + ENOSPC + b"\n"
    assert classify(tmp_path, "rsync", 24, body).cause == "enospc"
    assert classify(tmp_path, "rsync", 24, body).coverage.coverage == ""


def test_classifier_bounds_memory_on_a_huge_log(tmp_path):
    p = tmp_path / "big.log"
    with open(p, "wb") as f:
        for _ in range(24):
            f.write(b"y" * (1024 * 1024))  # 24 MiB, no newline
        f.write(b"\n" + ENOSPC + b"\n")
    tracemalloc.start()
    try:
        d = diag.classify("rsync", 11, p)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert d.cause == "enospc"
    assert peak < 8 * 1024 * 1024


def test_classifier_sees_a_diagnostic_split_across_read_chunks(tmp_path):
    pad = b"z\n" * 40000
    body = pad + ENOSPC + b"\n"
    for shift in range(0, 50):
        d = classify(tmp_path, "rsync", 11, b"a" * shift + b"\n" + body)
        assert d.cause == "enospc", shift


# ---- end to end through the runner ----------------------------------------


@pytest.fixture
def scripted(tmp_path, monkeypatch):
    """A fake rsync/syncoid: stdout from $OUT, stderr from $ERR, exit $CODE."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("rsync", "syncoid"):
        script = bin_dir / name
        script.write_text(
            "#!/bin/sh\n"
            'cat "$PULLBACK_TEST_OUT"\n'
            'cat "$PULLBACK_TEST_ERR" >&2\n'
            'exit "$(cat "$PULLBACK_TEST_CODE")"\n'
        )
        script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:/bin:/usr/bin")
    paths = {k: tmp_path / f"fake.{k}" for k in ("out", "err", "code")}
    monkeypatch.setenv("PULLBACK_TEST_OUT", str(paths["out"]))
    monkeypatch.setenv("PULLBACK_TEST_ERR", str(paths["err"]))
    monkeypatch.setenv("PULLBACK_TEST_CODE", str(paths["code"]))

    def emit(out=b"", err=b"", code=0):
        paths["out"].write_bytes(out)
        paths["err"].write_bytes(err)
        paths["code"].write_text(str(code))

    emit()
    return emit


def last_run(engine, task):
    return runs_for(engine, task)[-1]


@pytest.mark.asyncio
async def test_run_with_progress_then_stderr_diagnostic_is_framed_and_classified(
    sqlite_engine, tmp_path, clock, scripted
):
    src = make_source(sqlite_engine)
    task = make_task(sqlite_engine, tmp_path, src, 0, clock.now)
    scripted(out=PROGRESS, err=ENOSPC + b"\n", code=11)
    await scheduler._execute(task)
    await drain()
    run = last_run(sqlite_engine, task)
    assert run.state == RunState.failed and run.exit_code == 11
    assert run.error_message.startswith("rsync exited 11")
    assert "no space" in run.error_message.lower()
    assert "/data" not in run.error_message
    assert '"cause": "enospc"' in run.diagnostic and '"tool": "rsync"' in run.diagnostic
    from pullbackup.config import settings
    raw = (settings.log_dir / run.log_filename).read_bytes()
    assert ENOSPC in raw.replace(b"\r", b"\n").split(b"\n")  # on a line of its own
    assert PROGRESS in raw
    assert debt(sqlite_engine, task).status == due.RETRY  # retried like any failure
    with Session(sqlite_engine) as s:
        assert due.last_success_at(s, task) is None  # failure never renews freshness


@pytest.mark.asyncio
async def test_syncoid_failure_is_labelled_syncoid_not_rsync(sqlite_engine, tmp_path, clock, scripted):
    src = make_source(sqlite_engine)
    task = make_task(sqlite_engine, tmp_path, src, 0, clock.now, task_type="syncoid")
    with Session(sqlite_engine) as s:
        row = s.get(Task, task)
        row.remote_path, row.local_path = "tank/src", "cache/docker_remote/dst"
        s.add(row)
        s.commit()
    scripted(err=b"CRITICAL ERROR: Target cache/docker_remote/dst exists but has no snapshots matching with tank/src!\n", code=2)
    await scheduler._execute(task)
    await drain()
    run = last_run(sqlite_engine, task)
    assert run.state == RunState.failed
    assert run.error_message.startswith("syncoid exited 2")
    assert "rsync" not in run.error_message
    assert '"cause": "lineage"' in run.diagnostic
    assert "tank/" not in run.error_message and "docker_remote" not in run.error_message
    assert run.coverage == ""


@pytest.mark.asyncio
async def test_unknown_failure_keeps_the_plain_message_and_never_succeeds(sqlite_engine, tmp_path, clock, scripted):
    src = make_source(sqlite_engine)
    task = make_task(sqlite_engine, tmp_path, src, 0, clock.now)
    scripted(err=b"something nobody has seen\n", code=23)
    await scheduler._execute(task)
    await drain()
    run = last_run(sqlite_engine, task)
    assert run.error_message == "rsync exited 23"
    assert '"cause": "unknown"' in run.diagnostic


@pytest.mark.asyncio
async def test_exit_zero_run_has_no_diagnostic(sqlite_engine, tmp_path, clock, scripted):
    src = make_source(sqlite_engine)
    task = make_task(sqlite_engine, tmp_path, src, 0, clock.now)
    scripted(out=b"Number of files: 1\n", code=0)
    await scheduler._execute(task)
    await drain()
    run = last_run(sqlite_engine, task)
    assert run.state == RunState.success and run.diagnostic == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("channel", ["out", "err"])
async def test_exit_zero_with_skipped_nonregular_is_incomplete_not_success(
    sqlite_engine, tmp_path, clock, scripted, channel
):
    src = make_source(sqlite_engine)
    task = make_task(sqlite_engine, tmp_path, src, 0, clock.now)
    line = b"skipping non-regular file \"dev/x\"\n"
    scripted(**{channel: b"Number of files: 2\n" + line if channel == "out" else line}, code=0)
    await scheduler._execute(task)
    await drain()
    run = last_run(sqlite_engine, task)
    assert run.state == RunState.failed and run.exit_code == 0
    assert run.state != RunState.success
    import json
    assert json.loads(run.diagnostic) == {"tool": "rsync", "cause": "incomplete", "exit_code": 0}
    assert "dev/x" not in run.error_message and "dev/x" not in run.diagnostic
    assert run.error_message
    with Session(sqlite_engine) as s:
        assert due.last_success_at(s, task) is None  # never renews freshness


@pytest.mark.asyncio
async def test_exit_zero_clean_rsync_with_progress_and_stats_still_succeeds(
    sqlite_engine, tmp_path, clock, scripted
):
    src = make_source(sqlite_engine)
    task = make_task(sqlite_engine, tmp_path, src, 0, clock.now)
    scripted(out=PROGRESS + b"\nNumber of files: 3\nTotal file size: 10 bytes\n", code=0)
    await scheduler._execute(task)
    await drain()
    run = last_run(sqlite_engine, task)
    assert run.state == RunState.success and run.diagnostic == ""
    with Session(sqlite_engine) as s:
        assert due.last_success_at(s, task) is not None


@pytest.mark.asyncio
async def test_real_run_of_an_unchanged_archive_records_listed_files_not_zero(
    sqlite_engine, tmp_path, clock, scripted
):
    """The real writer: transferred 0 (nothing changed) but 1,200 files listed."""
    src = make_source(sqlite_engine)
    task = make_task(sqlite_engine, tmp_path, src, 0, clock.now)
    scripted(
        out=b"Number of files: 1,234 (reg: 1,200, dir: 34)\nNumber of regular files transferred: 0\n"
        b"Total transferred file size: 0 bytes\n",
        code=0,
    )
    await scheduler._execute(task)
    await drain()
    run = last_run(sqlite_engine, task)
    assert run.state == RunState.success
    assert (run.files_transferred, run.files_listed) == (0, 1200)
    with Session(sqlite_engine) as s:  # and the destination (never created) now contradicts it
        f = freshness.project_task(s, s.get(Task, task), now=clock.now)
    assert (f.state, f.reason, f.kuma_status) == ("stale", "destination_missing", "down")


@pytest.mark.asyncio
async def test_syncoid_run_records_no_listed_count(sqlite_engine, tmp_path, clock, scripted):
    src = make_source(sqlite_engine)
    task = make_task(sqlite_engine, tmp_path, src, 0, clock.now, task_type="syncoid")
    scripted(out=b"Number of files: 9 (reg: 9)\n", code=0)
    await scheduler._execute(task)
    await drain()
    assert last_run(sqlite_engine, task).files_listed is None


# ---- capture/log failures fail closed --------------------------------------


class _FullSink:
    """A log sink that is full: every write after the header raises ENOSPC."""

    def __init__(self, real):
        self._real = real

    def write(self, data):
        import errno
        raise OSError(errno.ENOSPC, "No space left on device")

    def flush(self):
        pass


@pytest.fixture
def full_log_sink(monkeypatch):
    original = lc.LogCapture.__init__

    def init(self, sink, *args, **kwargs):
        original(self, _FullSink(sink), *args, **kwargs)

    monkeypatch.setattr(lc.LogCapture, "__init__", init)


CAPTURE_ROWS = [
    pytest.param("rsync", {"err": b'skipping non-regular file "dev/x"\n'}, id="rsync-skip-stderr"),
    pytest.param("rsync", {"out": b"Number of files: 3\nTotal file size: 10 bytes\n"}, id="rsync-clean"),
    pytest.param("syncoid", {"out": b"INFO: Sending incremental\n"}, id="syncoid-clean"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("task_type,streams", CAPTURE_ROWS)
async def test_exit_zero_with_failed_log_capture_is_never_success(
    sqlite_engine, tmp_path, clock, scripted, full_log_sink, task_type, streams
):
    import json
    src = make_source(sqlite_engine)
    task = make_task(sqlite_engine, tmp_path, src, 0, clock.now, task_type=task_type)
    if task_type == "syncoid":
        with Session(sqlite_engine) as s:
            row = s.get(Task, task)
            row.remote_path, row.local_path = "tank/src", "cache/docker_remote/dst"
            s.add(row)
            s.commit()
    scripted(code=0, **streams)
    await scheduler._execute(task)
    await drain()
    run = last_run(sqlite_engine, task)
    assert run.state == RunState.failed
    assert run.exit_code == 0  # the real exit code is preserved, not faked nonzero
    d = json.loads(run.diagnostic)
    assert d == {"tool": task_type, "cause": "unknown", "exit_code": 0}
    assert run.error_message and "dev/x" not in run.error_message
    with Session(sqlite_engine) as s:
        assert due.last_success_at(s, task) is None


@pytest.fixture
def dying_pump(monkeypatch):
    """A pump that reads one chunk, then dies like a fatal pipe read error."""
    import errno

    async def pump(reader, framer):
        chunk = await reader.read(lc.READ_SIZE)
        if chunk:
            framer.feed(chunk)
        raise OSError(errno.EIO, "Input/output error")

    monkeypatch.setattr(lc, "_pump", pump)


@pytest.mark.asyncio
async def test_capture_reports_failure_when_a_pump_dies(tmp_path, dying_pump):
    with open(tmp_path / "run.log", "wb") as logf:
        cap = lc.LogCapture(logf)
        out_fd, err_fd = await cap.open()
        proc = await asyncio.create_subprocess_exec(
            "sh", "-c", "echo hi; echo there >&2", stdout=out_fd, stderr=err_fd,
        )
        cap.release_child_ends()
        await proc.wait()
        await cap.settle()
    assert cap.failed is True


@pytest.mark.asyncio
async def test_capture_is_not_failed_when_pumps_finish_or_are_timeout_cancelled(tmp_path):
    with open(tmp_path / "run.log", "wb") as logf:
        cap = lc.LogCapture(logf)
        out_fd, err_fd = await cap.open()
        proc = await asyncio.create_subprocess_exec(
            "sh", "-c", "echo hi; sleep 30 & exit 3", stdout=out_fd, stderr=err_fd,
        )
        cap.release_child_ends()
        await proc.wait()
        await cap.settle(timeout=0.5)  # grandchild holds pipes: pumps are cancelled
    assert cap.failed is False


@pytest.mark.asyncio
@pytest.mark.parametrize("task_type,streams", CAPTURE_ROWS)
async def test_exit_zero_with_dead_capture_pump_is_never_success(
    sqlite_engine, tmp_path, clock, scripted, dying_pump, task_type, streams
):
    import json
    src = make_source(sqlite_engine)
    task = make_task(sqlite_engine, tmp_path, src, 0, clock.now, task_type=task_type)
    if task_type == "syncoid":
        with Session(sqlite_engine) as s:
            row = s.get(Task, task)
            row.remote_path, row.local_path = "tank/src", "cache/docker_remote/dst"
            s.add(row)
            s.commit()
    scripted(code=0, **streams)
    await scheduler._execute(task)
    await drain()
    run = last_run(sqlite_engine, task)
    assert run.state == RunState.failed and run.exit_code == 0
    assert json.loads(run.diagnostic) == {"tool": task_type, "cause": "unknown", "exit_code": 0}
    with Session(sqlite_engine) as s:
        assert due.last_success_at(s, task) is None


def test_exit_zero_with_unreadable_log_is_not_certified_complete(tmp_path):
    d = diag.classify("rsync", 0, tmp_path / "missing.log")
    assert d.cause == "unknown" and d.tool == "rsync" and d.message
    assert d.as_json()


def test_exit_zero_with_readable_clean_log_still_has_no_cause(tmp_path):
    p = tmp_path / "ok.log"
    p.write_bytes(b"Number of files: 1\n")
    assert diag.classify("rsync", 0, p).cause == ""


PRUNE_DATASET = "cache/docker_remote/dst"
CLEAN_TRANSFER = b"INFO: Sending incremental\n"


def configured_task(engine, tmp_path, clock, task_type="syncoid", keep=3):
    task = make_task(
        engine, tmp_path, make_source(engine), 0, clock.now, task_type=task_type,
        prune_keep_hourly=keep, schedule_baseline_at=clock.now - timedelta(seconds=45),
    )
    if task_type == "syncoid":
        with Session(engine) as s:
            row = s.get(Task, task)
            row.remote_path, row.local_path = "tank/src", PRUNE_DATASET
            s.commit()
    return task


@pytest.mark.asyncio
@pytest.mark.parametrize("fault,tool,cause", [
    ("full_log_sink", "syncoid", "unknown"),
    ("sink_close", "syncoid", "unknown"),
    ("first_read", "syncoid", "unknown"),
    ("dying_pump", "syncoid", "unknown"),
    ("unexpected_pump", "syncoid", "unknown"),
    ("missing_log", "syncoid", "unknown"),
    ("unreadable_log", "syncoid", "unknown"),
    ("invalid_stats", "syncoid", "unknown"),
    ("classifier_open", "rsync", "unknown"),
    ("classifier_exception", "syncoid", "unknown"),
    ("classifier_veto", "syncoid", "incomplete"),
    ("skipped_stdout", "rsync", "incomplete"),
    ("skipped_stderr", "rsync", "incomplete"),
])
async def test_exit_zero_evidence_vetoes_prune_before_it_is_invoked(
    sqlite_engine, tmp_path, clock, scripted, monkeypatch, request, fault, tool, cause,
):
    task = configured_task(sqlite_engine, tmp_path, clock, tool)
    last_success = clock.now - timedelta(days=1)
    with Session(sqlite_engine) as s:
        s.add(Run(task_id=task, state=RunState.success, started_at=last_success,
                  finished_at=last_success, exit_code=0, log_filename="prior.log"))
        s.commit()
    scripted(out=CLEAN_TRANSFER, code=0)
    if fault in {"full_log_sink", "dying_pump"}:
        request.getfixturevalue(fault)
    elif fault == "sink_close":
        real_open = open

        class FailingClose:
            def __init__(self, real):
                self._real = real

            def __enter__(self):
                return self._real

            def __exit__(self, *exc):
                self._real.close()
                raise OSError("private close detail")

        def open_log(path, mode):
            # Model storage that cannot be written to even by the error path.
            if mode == "ab":
                raise OSError("private append detail")
            return FailingClose(real_open(path, mode))

        monkeypatch.setattr(runner, "open", open_log, raising=False)
    elif fault == "first_read":
        real_pump = lc._pump

        async def pump(reader, framer):
            async def broken_read(size):
                raise OSError("private reader detail")

            reader.read = broken_read
            await real_pump(reader, framer)

        monkeypatch.setattr(lc, "_pump", pump)
    elif fault == "unexpected_pump":
        async def crash_after_chunk(reader, framer):
            chunk = await reader.read(lc.READ_SIZE)
            if chunk:
                framer.feed(chunk)
            raise RuntimeError("private pump detail")

        monkeypatch.setattr(lc, "_pump", crash_after_chunk)
    elif fault == "missing_log":
        settle = lc.LogCapture.settle

        async def drop_log(capture):
            await settle(capture)
            Path(capture._sink.name).unlink()

        monkeypatch.setattr(lc.LogCapture, "settle", drop_log)
    elif fault == "unreadable_log":
        read_text = Path.read_text

        def denied(path, *args, **kwargs):
            if path.parent == runner.settings.log_dir:
                raise PermissionError("private log detail")
            return read_text(path, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", denied)
    elif fault == "invalid_stats":
        scripted(out=b"Number of regular files transferred: ,\n")
    elif fault == "classifier_open":
        def denied_classifier_open(*args, **kwargs):
            raise PermissionError("private classifier input detail")

        monkeypatch.setattr(diag, "open", denied_classifier_open, raising=False)
    elif fault == "classifier_exception":
        def broken_classifier(*args):
            raise RuntimeError("private classifier detail")

        monkeypatch.setattr(diag, "classify", broken_classifier)
    elif fault == "classifier_veto":
        # Exercise the applicable Syncoid prune gate with a classified veto;
        # the real skipped-file grammar (below) is rsync-specific.
        def reject(tool, code, path):
            return diag.Diagnostic(tool, "incomplete", f"{tool} exited 0: incomplete", exit_code=code)

        monkeypatch.setattr(diag, "classify", reject)
    else:
        stream = {"skipped_stdout": "out", "skipped_stderr": "err"}[fault]
        scripted(**{stream: b'skipping non-regular file "dev/x"\n'}, code=0)
    prune_calls = []

    async def prune(*args):
        prune_calls.append(args)

    monkeypatch.setattr(runner, "_prune_zfs_hourly", prune)
    monkeypatch.setattr(runner.settings, "run_timeout_seconds", 5)
    await scheduler._execute(task)
    await asyncio.wait_for(drain(), timeout=12)
    assert prune_calls == [], "prune was invoked without verified transfer output"
    run = last_run(sqlite_engine, task)
    assert run.state == RunState.failed and run.exit_code == 0
    assert json.loads(run.diagnostic) == {"tool": tool, "cause": cause, "exit_code": 0}
    assert run.error_message.startswith(f"{tool} exited 0: ")
    assert len(run.error_message) < 150 and "private" not in run.error_message and "dev/x" not in run.error_message
    if cause == "unknown":
        assert run.error_message.endswith("completeness cannot be proven")
    with Session(sqlite_engine) as s:
        assert due.last_success_at(s, task).replace(tzinfo=None) == last_success.replace(tzinfo=None)
        projected = freshness.project_task(s, s.get(Task, task), now=clock.now + timedelta(minutes=12))
        assert projected.last_success_at == last_success
        assert projected.state == freshness.STALE and projected.kuma_status == "down"
    owed = debt(sqlite_engine, task)
    assert owed.status == due.RETRY and owed.attempts == 1 and owed.run_id is None
    assert owed.due_at.replace(tzinfo=None) == clock.now.replace(second=0, tzinfo=None)
    assert not runner._active_destinations and not runner._run_owners
    assert all(not lock.locked() for lock in runner._source_locks.values())


@pytest.mark.asyncio
@pytest.mark.parametrize("tool,keep", [("syncoid", 3), ("syncoid", 0), ("rsync", 3)])
async def test_verified_transfer_precedes_eligible_prune_and_is_not_reclassified(
    sqlite_engine, tmp_path, clock, scripted, monkeypatch, tool, keep,
):
    task = configured_task(sqlite_engine, tmp_path, clock, tool, keep)
    scripted(out=CLEAN_TRANSFER if tool == "syncoid" else b"Total transferred file size: 10 bytes\n")
    monkeypatch.setattr(runner.settings, "run_timeout_seconds", 5)
    order = []
    deadlines = []
    real_classify = diag.classify
    real_deadline = runner._run_deadline
    maintenance_text = "maintenance-only marker"

    def classify_transfer(task_type, exit_code, log_path):
        text = log_path.read_text()
        order.append(("qualify", task_type, exit_code, maintenance_text in text))
        return real_classify(task_type, exit_code, log_path)

    def run_deadline(timeout):
        deadline = real_deadline(timeout)
        deadlines.append((timeout, deadline))
        return deadline

    async def prune(dataset, count, log_path, deadline):
        order.append(("prune", dataset, count, log_path, deadline))
        with log_path.open("a") as log:
            log.write(f"# {maintenance_text}\n")

    monkeypatch.setattr(runner, "_run_deadline", run_deadline)
    monkeypatch.setattr(diag, "classify", classify_transfer)
    monkeypatch.setattr(runner, "_prune_zfs_hourly", prune)
    await scheduler._execute(task)
    await asyncio.wait_for(drain(), timeout=12)
    run = last_run(sqlite_engine, task)
    assert len(deadlines) == 1
    timeout, deadline = deadlines[0]
    assert timeout == 5 and deadline is not None
    expected: list[tuple] = [("qualify", tool, 0, False)]
    if tool == "syncoid" and keep:
        expected.append(("prune", PRUNE_DATASET, keep, runner.settings.log_dir / run.log_filename, deadline))
    assert order == expected
    assert run.state == RunState.success and run.exit_code == 0 and not run.diagnostic
    assert debt(sqlite_engine, task) is None
    if tool == "rsync":
        assert run.bytes_transferred == 10
