# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Mike O'Toole
"""Honest outcome + bounded retry for an rsync that finished with vanished files.

Written RED against ae673a3. Production evidence (read-only, never touched by
these tests): rsync task 30 on `reef` exited 24 after multi-hour full scans
seven times; `runner._execute_run` labelled every nonzero exit `rsync exited N`
and `due.apply_run_outcome` retried each as a plain failure. In the one
completed log, all 62 diagnostics were `file has vanished` lines.

Contract under test (docs/rsync-vanished-coverage.md):

* exit 24 is NEVER success. It is classified `incomplete_vanished` only when the
  log proves vanished-only: >=1 exact vanished line, the code-24 summary
  warning, and every other line a known rsync progress/stats/header line.
  Anything else (missing log, truncated, malformed, unknown line, mixed with a
  real error) stays an ordinary failure.
* run state stays `failed`; raw exit code, omitted count and the previous
  complete success id are preserved; strict last_success never moves.
* the due row is held (`exhausted` + coverage) instead of an automatic full
  rescan; the next real occurrence or an operator run re-arms it.
"""
import asyncio
import tracemalloc
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from pullbackup.models import Run, RunState, TaskDue
from pullbackup.services import due, dispatcher, freshness, runner, scheduler
from sqlmodel import Session, select

from test_due_work import (  # noqa: F401  (fixtures + helpers)
    add_run,
    clock,
    debt,
    drain,
    make_source,
    make_task,
    runs_for,
    sqlite_engine,
)

try:
    from pullbackup.services import rsync_coverage as cov
except ImportError:  # RED: module does not exist yet
    cov = None

WARN24 = "rsync warning: some files vanished before they could be transferred (code 24) at main.c(1338) [generator=3.2.7]"
STATS = (
    "Number of files: 10 (reg: 8, dir: 2)\n"
    "Number of regular files transferred: 3\n"
    "Total transferred file size: 1,234 bytes\n"
    "sent 100 bytes  received 200 bytes  50.00 bytes/sec\n"
    "total size is 5,000  speedup is 16.67\n"
)
PROGRESS = "      1,234,567  45%   12.34MB/s    0:00:03 (xfr#3, to-chk=7/10)\n"
HEADER = "# pullbackup run 7 (rsync)\n# args: rsync -a -e ssh -i /home/x/.ssh/id_key u@h:/r /proc/self/fd/9/\n\n"


def vanished(path):
    return f'file has vanished: "{path}"\n'


def vlog(paths, extra="", warn=True):
    body = HEADER + PROGRESS + "".join(vanished(p) for p in paths) + extra + STATS
    return body + (WARN24 + "\n" if warn else "")


def write(tmp_path, text, raw=False):
    p = tmp_path / "run.log"
    if raw:
        p.write_bytes(text)
    else:
        p.write_text(text)
    return p


def classify(tmp_path, text, exit_code=24, raw=False):
    assert cov is not None, "services/rsync_coverage.py does not exist"
    return cov.classify_rsync(exit_code, write(tmp_path, text, raw))


# ------------------------------------------------------------ classification

VANISHED_ONLY_PATHS = [
    "/srv/a/b.txt",
    "x",
    "/srv/data/42/7 8/file 9.bin",
    "/srv/ünï/日本語/файл.txt",
    '/srv/with "quotes" inside/f"',
    "/srv/trailing\\backslash",
    "/srv/has: colon (in module) and code 24",
    "/" + "d" * 4000,
]


@pytest.mark.parametrize("path", VANISHED_ONLY_PATHS)
def test_vanished_only_log_is_incomplete_whatever_the_path(tmp_path, path):
    r = classify(tmp_path, vlog([path]))
    assert (r.coverage, r.omitted) == ("incomplete_vanished", 1)


def test_the_count_is_exact_and_independent_of_the_paths(tmp_path):
    r = classify(tmp_path, vlog([f"/p/{i}" for i in range(62)]))
    assert (r.coverage, r.omitted) == ("incomplete_vanished", 62)


@pytest.mark.parametrize("code", [0, 1, 2, 3, 12, 23, 25, 30, 35, 255, -1, 124, 137])
def test_only_exit_24_is_ever_classified_incomplete(tmp_path, code):
    r = classify(tmp_path, vlog(["/a"]), exit_code=code)
    assert r.coverage == ""
    assert r.omitted is None


MIXED_EXTRAS = [
    'rsync: [sender] send_files failed to open "/srv/x": Permission denied (13)\n',
    'rsync: [sender] opendir "/srv/y" failed: Permission denied (13)\n',
    "rsync: [receiver] write failed on \"/d/x\": No space left on device (28)\n",
    "rsync: read error: Connection reset by peer (104)\n",
    "ssh: connect to host h port 22: Connection refused\n",
    "rsync error: some files/attrs were not transferred (see previous errors) (code 23) at main.c(1338) [sender=3.2.7]\n",
    "IO error encountered -- skipping file deletion\n",
    "rsync: [sender] readlink_stat(\"/srv/z\") failed: Input/output error (5)\n",
    "client_loop: send disconnect: Broken pipe\n",
    "something nobody has ever seen\n",
    "/srv/listed/by/verbose/flag\n",
    "# runner timeout after 10s; subprocess group terminated\n",
    "# runner error: boom\n",
    "file has vanished: /unquoted/path\n",
    'file has vanished: "/unterminated\n',
    'directory has vanished: "/srv/d"\n',
    "rsync warning: some files vanished before they could be transferred (code 24) at main.c(1)\nrsync error: error in rsync protocol data stream (code 12) at io.c(1) [receiver=3.2.7]\n",
]


@pytest.mark.parametrize("extra", MIXED_EXTRAS)
def test_any_other_diagnostic_next_to_vanished_lines_stays_a_failure(tmp_path, extra):
    r = classify(tmp_path, vlog(["/a", "/b"], extra=extra))
    assert r.coverage == ""


@pytest.mark.parametrize(
    "text",
    [
        "",  # empty log
        HEADER,  # header only
        HEADER + STATS + WARN24 + "\n",  # summary but no vanished line (no evidence)
        vlog(["/a"], warn=False),  # no summary warning: unprovable / truncated
        vlog(["/a"])[:-30],  # truncated inside the summary warning
        vlog(["/a"]).replace('"\n', "\n", 1),  # malformed vanished line (no closing quote)
        vlog(["/a"]) + "\x00\x01\x02garbage\n",
        'file has vanished: "/a"' + WARN24,  # glued on one line
    ],
)
def test_missing_truncated_or_malformed_evidence_stays_a_failure(tmp_path, text):
    assert classify(tmp_path, text).coverage == ""


DIAGNOSTICS = [
    'rsync: [sender] send_files failed to open "/srv/x": Permission denied (13)',
    "rsync: read errors mapping \"/srv/y\": Input/output error (5)",
    "rsync: connection unexpectedly closed (0 bytes received so far) [sender]",
    "ssh: connect to host h port 22: Connection refused",
]

# Every benign line shape the classifier accepts (one per grammar), as data.
BENIGN_SHAPES = [PROGRESS.rstrip("\n")] + [l for l in STATS.splitlines()] + [
    "Number of created files: 2 (reg: 1, dir: 1)",
    "Number of deleted files: 0",
    "Total file size: 5,000 bytes",
    "Literal data: 12 bytes",
    "Matched data: 0 bytes",
    "File list size: 0",
    "File list generation time: 0.001 seconds",
    "File list transfer time: 0.000 seconds",
    "Total bytes sent: 100",
    "Total bytes received: 200",
    "sending incremental file list",
    "receiving incremental file list",
    "      1.2K  45%   12.34MB/s    0:00:03 (xfr#7, ir-chk=7/10)",
    "      1,234  45%   12.34MB/s    0:00:03",
    WARN24,
]


@pytest.mark.parametrize("shape", BENIGN_SHAPES)
def test_every_benign_shape_alone_is_accepted(tmp_path, shape):
    # Guards the table below against being vacuous: these shapes are accepted.
    r = classify(tmp_path, vlog(["/a"], extra=shape + "\n"))
    assert r.coverage == "incomplete_vanished"


@pytest.mark.parametrize("diag", DIAGNOSTICS)
@pytest.mark.parametrize("shape", BENIGN_SHAPES)
def test_a_benign_shape_with_an_appended_or_glued_diagnostic_is_a_failure(tmp_path, shape, diag):
    for glued in (f"{shape} {diag}", f"{shape}{diag}", f"{shape} ({diag})", f"{diag} {shape}"):
        assert classify(tmp_path, vlog(["/a"], extra=glued + "\n")).coverage == "", glued


@pytest.mark.parametrize(
    "garbage",
    ["sent ", "sent", "total size is ", "Number of files:", "Number of files: x", "Total file size: 5",
     "Literal data:", "File list size: ", "sending incremental file list now",
     "      1,234  45%   12.34MB/s    0:00:03 (xfr#3, to-chk=7/10) trailing",
     "      1,234  45%   12.34MB/s    0:00:03 (anything at all)"],
)
def test_prefix_only_or_loosely_shaped_lines_are_a_failure(tmp_path, garbage):
    assert classify(tmp_path, vlog(["/a"], extra=garbage + "\n")).coverage == ""


def test_an_empty_vanished_path_is_malformed_not_evidence(tmp_path):
    assert classify(tmp_path, vlog([""])).coverage == ""
    # an empty-path line is neither evidence nor benign: it poisons the whole log
    assert classify(tmp_path, vlog(["", "/a"])).coverage == ""


def test_a_missing_log_file_stays_a_failure(tmp_path):
    assert cov is not None
    assert cov.classify_rsync(24, tmp_path / "nope.log").coverage == ""


def test_an_undecodable_byte_cannot_hide_inside_a_vanished_path_or_a_line(tmp_path):
    ok = vlog(["/a"]).encode().replace(b'"/a"', b'"/a\xff\xfe"')
    assert classify(tmp_path, ok, raw=True).coverage == "incomplete_vanished"
    bad = vlog(["/a"]).encode() + b"\xff\xfe broken\n"
    assert classify(tmp_path, bad, raw=True).coverage == ""


def test_progress_updates_separated_by_carriage_returns_are_benign(tmp_path):
    text = vlog(["/a"]).replace(PROGRESS, PROGRESS.rstrip("\n") + "\r" + PROGRESS.rstrip("\n") + "\r")
    assert classify(tmp_path, text).coverage == "incomplete_vanished"


def test_credentials_and_paths_never_reach_the_outcome_message(tmp_path):
    secret = "SECRET-TOKEN-xyz"
    r = classify(tmp_path, vlog([f"/srv/{secret}/f"]))
    assert r.coverage == "incomplete_vanished"
    for text in (r.message, repr(r)):
        assert secret not in text and "/srv" not in text and "id_key" not in text
        assert "24" in r.message and "1" in r.message


def test_memory_is_bounded_for_a_huge_log_and_an_endless_line(tmp_path):
    p = tmp_path / "big.log"
    line = vanished("/srv/" + "x" * 200).encode()
    with open(p, "wb") as f:
        f.write(HEADER.encode())
        for _ in range(100_000):  # ~22 MB
            f.write(line)
        f.write(STATS.encode() + WARN24.encode() + b"\n")
    tracemalloc.start()
    r = cov.classify_rsync(24, p)
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert (r.coverage, r.omitted) == ("incomplete_vanished", 100_000)
    assert peak < 2_000_000

    q = tmp_path / "endless.log"
    with open(q, "wb") as f:
        f.write(HEADER.encode() + vanished("/a").encode())
        f.write(b"A" * 30_000_000)  # one unterminated 30 MB line
    tracemalloc.start()
    r = cov.classify_rsync(24, q)
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert r.coverage == ""
    assert peak < 2_000_000


# ---------------------------------------------------------------- lifecycle


@pytest.fixture
def scripted(tmp_path, monkeypatch):
    """A fake rsync that prints $PULLBACK_TEST_OUT and exits $PULLBACK_TEST_EXIT."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    out = tmp_path / "rsync.out"
    code = tmp_path / "rsync.code"
    script = bin_dir / "rsync"
    script.write_text(
        "#!/bin/sh\n"
        'echo "$$" >> "$PULLBACK_TEST_RUNS"\n'
        'cat "$PULLBACK_TEST_OUT"\n'
        'exit "$(cat "$PULLBACK_TEST_CODE")"\n'
    )
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:/bin:/usr/bin")
    monkeypatch.setenv("PULLBACK_TEST_OUT", str(out))
    monkeypatch.setenv("PULLBACK_TEST_CODE", str(code))
    runs = tmp_path / "rsync.runs"
    monkeypatch.setenv("PULLBACK_TEST_RUNS", str(runs))

    class S:
        def emit(self, text, exit_code):
            out.write_text(text)
            code.write_text(str(exit_code))

        def count(self):
            return len(runs.read_text().split()) if runs.exists() else 0

    s = S()
    s.emit("", 0)
    return s


OK_AT = datetime(2026, 11, 1, 3, 0, tzinfo=timezone.utc)


async def one_attempt(engine, task):
    await scheduler._execute(task)
    await drain()


def last_run(engine, task):
    return runs_for(engine, task)[-1]


def success_ids(engine, task):
    return [r.id for r in runs_for(engine, task) if r.state == RunState.success]


@pytest.mark.asyncio
async def test_vanished_only_exit_24_is_recorded_honestly_and_held(sqlite_engine, tmp_path, clock, scripted):
    src = make_source(sqlite_engine)
    task = make_task(sqlite_engine, tmp_path, src, 0, clock.now)
    add_run(sqlite_engine, task, RunState.success, OK_AT)
    (prior,) = success_ids(sqlite_engine, task)
    scripted.emit(vlog(["/a", "/b", "/c"]), 24)
    await one_attempt(sqlite_engine, task)

    run = last_run(sqlite_engine, task)
    assert run.state == RunState.failed  # never success
    assert run.exit_code == 24  # raw exit preserved
    assert run.coverage == "incomplete_vanished"
    assert run.omitted_count == 3
    assert run.prior_success_run_id == prior
    assert "24" in run.error_message and "vanished" in run.error_message
    assert "/a" not in run.error_message

    row = debt(sqlite_engine, task)
    assert row.status == due.EXHAUSTED  # held, visible, not retried
    assert row.coverage == "incomplete_vanished"
    assert row.retry_at is None
    assert "vanished" in row.last_error

    assert success_ids(sqlite_engine, task) == [prior]
    with Session(sqlite_engine) as s:
        assert due.aware(due.last_success_at(s, task)) == OK_AT


@pytest.mark.asyncio
async def test_no_retry_storm_for_the_same_incomplete_condition(sqlite_engine, tmp_path, clock, scripted):
    src = make_source(sqlite_engine)
    task = make_task(sqlite_engine, tmp_path, src, 0, clock.now)
    scripted.emit(vlog(["/a"]), 24)
    await one_attempt(sqlite_engine, task)
    assert scripted.count() == 1
    for _ in range(30):  # a day and a bit of dispatcher passes, no new occurrence
        clock.advance(seconds=3601)
        await dispatcher.dispatch_due()
        await drain()
    assert scripted.count() == 1
    assert debt(sqlite_engine, task).status == due.EXHAUSTED


@pytest.mark.asyncio
async def test_a_plain_failure_still_retries_as_before(sqlite_engine, tmp_path, clock, scripted):
    src = make_source(sqlite_engine)
    task = make_task(sqlite_engine, tmp_path, src, 0, clock.now)
    scripted.emit(vlog(["/a"], extra='rsync: [sender] send_files failed to open "/x": Permission denied (13)\n'), 24)
    await one_attempt(sqlite_engine, task)
    run = last_run(sqlite_engine, task)
    assert run.coverage == "" and run.omitted_count is None and run.exit_code == 24
    row = debt(sqlite_engine, task)
    assert (row.status, row.coverage) == (due.RETRY, "")
    assert "rsync exited 24" in row.last_error


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [1, 23, 255])
async def test_other_nonzero_exits_keep_retrying_and_carry_no_coverage(sqlite_engine, tmp_path, clock, scripted, code):
    src = make_source(sqlite_engine)
    task = make_task(sqlite_engine, tmp_path, src, 0, clock.now)
    scripted.emit(vlog(["/a"]), code)  # vanished lines present, but the code is not 24
    await one_attempt(sqlite_engine, task)
    row = debt(sqlite_engine, task)
    assert (row.status, row.coverage) == (due.RETRY, "")
    assert last_run(sqlite_engine, task).coverage == ""


@pytest.mark.asyncio
async def test_exit_0_is_still_the_only_success_and_clears_the_debt(sqlite_engine, tmp_path, clock, scripted):
    src = make_source(sqlite_engine)
    task = make_task(sqlite_engine, tmp_path, src, 0, clock.now)
    scripted.emit("", 0)
    await one_attempt(sqlite_engine, task)
    run = last_run(sqlite_engine, task)
    assert run.state == RunState.success and run.coverage == "" and run.omitted_count is None
    assert debt(sqlite_engine, task) is None


@pytest.mark.asyncio
async def test_a_new_occurrence_rearms_one_attempt_and_clears_stale_coverage(sqlite_engine, tmp_path, clock, scripted):
    src = make_source(sqlite_engine)
    task = make_task(sqlite_engine, tmp_path, src, 0, clock.now)
    scripted.emit(vlog(["/a"]), 24)
    await one_attempt(sqlite_engine, task)
    clock.advance(minutes=2)
    due.record_tick(task)  # the next real cron occurrence
    row = debt(sqlite_engine, task)
    assert (row.status, row.coverage) == (due.DUE, "")  # re-armed: coverage reset
    await dispatcher.dispatch_due()
    await drain()
    assert scripted.count() == 2  # exactly one more full attempt
    assert debt(sqlite_engine, task).status == due.EXHAUSTED  # held again
    clock.advance(seconds=3601)
    await dispatcher.dispatch_due()
    await drain()
    assert scripted.count() == 2


@pytest.mark.asyncio
async def test_a_later_clean_run_pays_the_incomplete_debt(sqlite_engine, tmp_path, clock, scripted):
    src = make_source(sqlite_engine)
    task = make_task(sqlite_engine, tmp_path, src, 0, clock.now)
    scripted.emit(vlog(["/a"]), 24)
    await one_attempt(sqlite_engine, task)
    clock.advance(minutes=1)
    scripted.emit("", 0)
    await one_attempt(sqlite_engine, task)  # operator "run now"
    assert debt(sqlite_engine, task) is None
    assert len(success_ids(sqlite_engine, task)) == 1


@pytest.mark.asyncio
async def test_the_hold_survives_a_restart_and_a_settle_pass(sqlite_engine, tmp_path, clock, scripted):
    src = make_source(sqlite_engine)
    task = make_task(sqlite_engine, tmp_path, src, 0, clock.now, cron="0 0 1 1 *")
    scripted.emit(vlog(["/a"]), 24)
    await one_attempt(sqlite_engine, task)
    before = debt(sqlite_engine, task)
    assert before is not None
    clock.advance(hours=5)
    with Session(sqlite_engine) as s:  # what startup + the periodic reconcile do
        due.settle_all(s, clock.now)
        s.commit()
    due.reconcile_all(clock.now)
    await dispatcher.dispatch_due()
    await drain()
    after = debt(sqlite_engine, task)
    assert scripted.count() == 1
    assert (after.status, after.coverage, after.last_error) == (before.status, before.coverage, before.last_error)


@pytest.mark.asyncio
async def test_a_run_terminalized_elsewhere_with_coverage_is_held_by_settle(sqlite_engine, tmp_path, clock, scripted):
    """Restart reconcile / watchdog path: the row is DISPATCHED, the run already terminal."""
    src = make_source(sqlite_engine)
    task = make_task(sqlite_engine, tmp_path, src, 0, clock.now)
    with Session(sqlite_engine) as s:
        run = Run(
            task_id=task, state=RunState.failed, started_at=clock.now - timedelta(hours=3),
            finished_at=clock.now, exit_code=24, error_message="rsync exited 24: 2 source file(s) vanished",
            coverage="incomplete_vanished", omitted_count=2,
        )
        s.add(run)
        s.commit()
        s.refresh(run)
        s.add(TaskDue(task_id=task, due_at=clock.now - timedelta(hours=3), status=due.DISPATCHED, run_id=run.id))
        s.commit()
        due.settle_all(s, clock.now)
        s.commit()
    row = debt(sqlite_engine, task)
    assert (row.status, row.coverage, row.attempts) == (due.EXHAUSTED, "incomplete_vanished", 0)


@pytest.mark.asyncio
async def test_a_legacy_run_without_coverage_columns_reads_and_retries_as_before(sqlite_engine, tmp_path, clock, scripted):
    src = make_source(sqlite_engine)
    task = make_task(sqlite_engine, tmp_path, src, 0, clock.now)
    with Session(sqlite_engine) as s:
        run = Run(task_id=task, state=RunState.failed, started_at=clock.now - timedelta(hours=1),
                  finished_at=clock.now, exit_code=24, error_message="rsync exited 24")
        s.add(run)
        s.commit()
        s.refresh(run)
        assert (run.coverage, run.omitted_count, run.prior_success_run_id) == ("", None, None)
        s.add(TaskDue(task_id=task, due_at=clock.now - timedelta(hours=1), status=due.DISPATCHED, run_id=run.id))
        s.commit()
        due.settle_all(s, clock.now)
        s.commit()
    row = debt(sqlite_engine, task)
    assert (row.status, row.attempts, row.coverage) == (due.RETRY, 1, "")


@pytest.mark.asyncio
async def test_siblings_on_the_same_source_still_finish_while_one_task_is_held(sqlite_engine, tmp_path, clock, scripted):
    src = make_source(sqlite_engine)
    held = make_task(sqlite_engine, tmp_path, src, 0, clock.now)
    sibling = make_task(sqlite_engine, tmp_path, src, 1, clock.now)
    scripted.emit(vlog(["/a"]), 24)
    await one_attempt(sqlite_engine, held)
    scripted.emit("", 0)
    await scheduler._execute(sibling)
    await drain()
    assert debt(sqlite_engine, sibling) is None
    assert last_run(sqlite_engine, sibling).state == RunState.success
    assert debt(sqlite_engine, held).status == due.EXHAUSTED
    assert len(runs_for(sqlite_engine, held)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "emit_text,emit_code",
    [
        (vlog(["/a"]), 24),
        (vlog(["/a"], extra="rsync: read error: Connection reset by peer (104)\n"), 24),
        ("", 23),
        ("", 255),
        ("", 1),
    ],
)
async def test_strict_last_success_never_moves_for_any_incomplete_or_failed_attempt(
    sqlite_engine, tmp_path, clock, scripted, emit_text, emit_code
):
    src = make_source(sqlite_engine)
    task = make_task(sqlite_engine, tmp_path, src, 0, clock.now)
    add_run(sqlite_engine, task, RunState.success, OK_AT)
    (prior,) = success_ids(sqlite_engine, task)
    scripted.emit(emit_text, emit_code)
    await one_attempt(sqlite_engine, task)
    with Session(sqlite_engine) as s:
        f = freshness.project_task(s, _task(s, task), clock.now + timedelta(days=3))
    assert f.last_success_run_id == prior
    assert due.aware(f.last_success_at) == OK_AT
    assert f.kuma_status != "up"
    assert success_ids(sqlite_engine, task) == [prior]


def _task(session, task_id):
    from pullbackup.models import Task

    return session.get(Task, task_id)


@pytest.mark.asyncio
async def test_a_cancelled_attempt_is_never_coverage_and_never_success(sqlite_engine, tmp_path, clock, scripted):
    src = make_source(sqlite_engine)
    task = make_task(sqlite_engine, tmp_path, src, 0, clock.now)
    add_run(sqlite_engine, task, RunState.success, OK_AT)
    with Session(sqlite_engine) as s:
        run = Run(task_id=task, state=RunState.cancelled, started_at=clock.now, finished_at=clock.now,
                  exit_code=-1, error_message="run cancelled")
        s.add(run)
        s.commit()
        s.refresh(run)
        s.add(TaskDue(task_id=task, due_at=clock.now, status=due.DISPATCHED, run_id=run.id))
        s.commit()
        due.settle_all(s, clock.now)
        s.commit()
        assert s.get(TaskDue, task) is None
        assert (run.coverage, run.omitted_count) == ("", None)
        assert due.aware(due.last_success_at(s, task)) == OK_AT


# ------------------------------------------------- visibility: freshness, API, notify


@pytest.mark.asyncio
async def test_unpaid_coverage_is_visible_and_the_backup_goes_stale_not_up(sqlite_engine, tmp_path, clock, scripted):
    src = make_source(sqlite_engine)
    task = make_task(sqlite_engine, tmp_path, src, 0, clock.now, cron="0 3 * * *")
    add_run(sqlite_engine, task, RunState.success, OK_AT)
    with Session(sqlite_engine) as s:
        t = _task(s, task)
        t.schedule_baseline_at = datetime(2026, 11, 2, 3, 0, tzinfo=timezone.utc)
        s.add(t)
        s.commit()
    clock.now = datetime(2026, 11, 2, 3, 5, tzinfo=timezone.utc)
    scripted.emit(vlog(["/a"]), 24)
    await one_attempt(sqlite_engine, task)
    late = datetime(2026, 11, 4, 3, 0, tzinfo=timezone.utc)
    with Session(sqlite_engine) as s:
        f = freshness.project_task(s, _task(s, task), late)
    assert f.state == "stale" and f.kuma_status == "down"
    assert f.reason == "coverage_incomplete"


@pytest.mark.asyncio
async def test_task_api_exposes_the_incomplete_coverage_and_run_api_the_evidence(sqlite_engine, tmp_path, clock, scripted):
    from pullbackup.api import runs as runs_api
    from pullbackup.api import tasks as tasks_api

    src = make_source(sqlite_engine)
    task = make_task(sqlite_engine, tmp_path, src, 0, clock.now)
    scripted.emit(vlog(["/a", "/b"]), 24)
    await one_attempt(sqlite_engine, task)
    with Session(sqlite_engine) as s:
        out = tasks_api.get_task(task, s)
        run = runs_api.get_run(last_run(sqlite_engine, task).id, s)
    assert out.due_status == "exhausted" and out.due_coverage == "incomplete_vanished"
    assert out.last_run_state == RunState.failed
    assert (run.exit_code, run.coverage, run.omitted_count) == (24, "incomplete_vanished", 2)


def test_a_plain_task_reports_no_coverage(sqlite_engine, tmp_path, clock):
    from pullbackup.api import tasks as tasks_api

    src = make_source(sqlite_engine)
    task = make_task(sqlite_engine, tmp_path, src, 0, clock.now)
    with Session(sqlite_engine) as s:
        assert tasks_api.get_task(task, s).due_coverage is None


@pytest.mark.asyncio
async def test_notification_says_incomplete_not_succeeded_and_not_a_bare_failure(sqlite_engine, tmp_path, clock, scripted, monkeypatch):
    from pullbackup.services import notify

    sent = []

    async def fake_send(body):
        sent.append(body)

    monkeypatch.setattr(notify, "_matrix_send", fake_send)
    monkeypatch.setattr(notify, "engine", sqlite_engine)
    src = make_source(sqlite_engine)
    task = make_task(sqlite_engine, tmp_path, src, 0, clock.now, notify_matrix=True)
    scripted.emit(vlog(["/secretpath"]), 24)
    await one_attempt(sqlite_engine, task)
    await asyncio.sleep(0.1)
    await notify.dispatch(last_run(sqlite_engine, task).id)
    assert sent, "no notification"
    body = sent[-1]
    assert "succeeded" not in body and "INCOMPLETE" in body
    assert "vanished" in body and "/secretpath" not in body


def test_init_db_adds_the_coverage_columns_to_an_existing_database(tmp_path, monkeypatch):
    from sqlalchemy import create_engine
    from pullbackup import db

    engine = create_engine(f"sqlite:///{tmp_path / 'old.db'}")
    with engine.connect() as conn:
        conn.exec_driver_sql("CREATE TABLE run (id INTEGER PRIMARY KEY, task_id INTEGER, state VARCHAR, error_message VARCHAR)")
        conn.exec_driver_sql("CREATE TABLE taskdue (task_id INTEGER PRIMARY KEY, status VARCHAR)")
        conn.exec_driver_sql("CREATE TABLE task (id INTEGER PRIMARY KEY)")
        conn.exec_driver_sql("INSERT INTO run VALUES (1, 1, 'failed', 'rsync exited 24')")
        conn.commit()
    monkeypatch.setattr(db, "engine", engine)
    db._ensure_columns()
    with engine.connect() as conn:
        cols = {r[1] for r in conn.exec_driver_sql("PRAGMA table_info(run)").fetchall()}
        due_cols = {r[1] for r in conn.exec_driver_sql("PRAGMA table_info(taskdue)").fetchall()}
        row = conn.exec_driver_sql("SELECT coverage, omitted_count, prior_success_run_id FROM run").fetchone()
    assert {"coverage", "omitted_count", "prior_success_run_id"} <= cols
    assert "coverage" in due_cols
    assert tuple(row) == ("", None, None)
