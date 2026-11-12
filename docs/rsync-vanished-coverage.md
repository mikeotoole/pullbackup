# rsync exit 24: honest outcome, bounded retry, recovery strategy

## Cause (file:line at ae673a3, before this change)

* `runner.py:852` `run.state = success if exit_code == 0 else failed`, and `runner.py:876`
  `run.error_message = f"rsync exited {exit_code}"` for every nonzero code. Exit 24
  ("some files vanished before they could be transferred") was indistinguishable
  from a fatal transfer error.
* `due.py:349-378` `apply_run_outcome` (at ae673a3): every `failed` run that was not infrastructure or
  permanent-config became `retry` (up to `MAX_AUTOMATIC_RETRIES`), i.e. a repeat of the
  whole multi-hour tree scan against a live source that keeps changing.

Observed (VP, read-only): task 30 on reef, seven failed multi-hour attempts exit 24;
in one completed log all 62 vanished-file diagnostics were under `.sync/Archive`.
That is an observed path class. It is NOT proof of cause, and it does not prove
unreported data was copied. Resilio retention/mount mapping is unverified; nothing
here depends on it and no path is special-cased.

## What the code does now

`services/rsync_coverage.py` classifies a run from its own log, conservatively.
`incomplete_vanished` requires exit code exactly 24, at least one exact
`file has vanished: "<path>"` line, the rsync code-24 summary warning, and EVERY
line of the log being one of those, a blank line, a runner header or a known
rsync progress/statistics line. Anything else (permission, I/O, disk, transport,
protocol, unknown or malformed lines, over-long lines, missing/truncated log)
leaves the run an ordinary failure. The scan streams in 64 KiB chunks and keeps at
most 16 KiB of a pending line; paths are counted, never stored in messages.

* Run: stays `failed` (never `success`). Raw `exit_code` kept. New columns
  `coverage`, `omitted_count`, `prior_success_run_id` (additive, nullable/defaulted
  via `db._ensure_columns`; legacy rows read as no claim).
* Due row: new `coverage` column. An `incomplete_vanished` run HOLDS the debt as
  `exhausted` without spending a retry and with no `retry_at`. The debt is not
  dropped: the task API shows `due_status=exhausted`, `due_coverage`, the
  freshness projection reports reason `coverage_incomplete` (stale after grace, Kuma
  DOWN, never UP), and the UI shows "incomplete · files vanished". The next real
  cron occurrence, an edit, or an operator run re-arms it (one more attempt) and
  clears the coverage flag. A clean exit-0 run pays it.
* Strict `last_success` is only ever a `success` run; no incomplete/failed/cancelled
  path touches it. Matrix notification says INCOMPLETE with the omitted count.
* Fairness: the held row leaves the dispatch queue (`exhausted` is not admitted), so
  same-source siblings are unaffected; ordinary failures keep the existing
  `queue_seq` yield.

Consumers inventoried from code: `Run` writers (runner `_execute_run`,
`_terminalize_owned_run`), `due.apply_run_outcome` / `_settle_row` / `_finish` /
`reconcile_task` / `on_task_edited`, `freshness.project_task`, `api/tasks.py`,
`api/runs.py` (returns the model), `notify.dispatch`, `kuma_sync` (via freshness),
frontend `DueMarker`, `FreshnessMarker`, `RunHistory`, `RunDetail`, `api.ts`.
`RunState` was NOT extended (additive classification, no state migration).

## Operational recovery proposal (NOT executed by this card)

The retry hold only stops waste; it does not make the backup complete. Complete
coverage of a live, churning tree needs one of the following, each a separate
operator-approved decision:

1. A stable read-only source view (a filesystem snapshot or clone mounted
   read-only on the source host, backed up from there). This keeps every file and
   makes vanish impossible. Needs: snapshot capability on the source, a mount
   point, snapshot lifecycle/cleanup, and a Pullbackup source path pointing at it.
2. An explicit exclusion policy for a volatile history path. This is a data
   decision (the excluded data is not backed up) and must be made per path by the
   owner, with the retention behaviour of the producing application verified first.
3. Source-side retention change so the churn stops. Also the owner's call.

Until one of those is chosen, such a task will stay visibly `incomplete` and its
freshness `stale`; that is intended. Product question left open: whether an
operator should be able to acknowledge incomplete coverage for a path class. This
card does not implement acknowledgement or omission.
