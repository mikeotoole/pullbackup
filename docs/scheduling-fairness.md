# Same-source scheduling fairness

Mechanism (before the change, base 5ee9256): `services/dispatcher.py` walked
`TaskDue.due_at` oldest first (`select(TaskDue).order_by(TaskDue.due_at)`),
skipped dispatched/exhausted/blocked/not-yet-due retries, then claimed the
source and destination of every row it could not start (`source_busy`,
`destination_busy`). `due.py` keeps the OLD occurrence as the row's identity
while it retries, so a failing multi-hour backup stayed the oldest debt and
was re-admitted the moment its backoff expired, holding the source each time
while its ready siblings waited.

## Contract

Admission order is `(queue_seq, due_at, task_id)`. `queue_seq` is a persisted
integer on `TaskDue`, separate from `due_at` (occurrence identity, never moved).

| Event | `queue_seq` |
| --- | --- |
| New obligation, hair-early tick, invalid-cron block | highest `queue_seq` among OTHER rows (current tier) |
| Failed attempt that spends a retry (`attempts` += 1, status `retry`) | highest among OTHER rows **+ 1**: behind everything queued now |
| Coalescing tick / periodic reconcile / follow-up note behind an active run | unchanged |
| Infrastructure failure (restart, watchdog, shutdown): nothing was tried | unchanged |
| Follow-up after a success, exhausted debt re-armed by a cron occurrence or a task edit, blocked row released by an edit | current tier (a new obligation) |
| Schedule edit / disable / delete | row deleted: the old generation's position dies with it |
| Cancel | row deleted (unchanged) |
| Manual run | does not touch the row; source/destination exclusion is unchanged; a manual success settles the debt as before |

Both directions are bounded:

* A ready sibling queued before the failure runs before the next expensive
  retry of that failing task (its tier is lower).
* The retry waits only for rows queued before it failed. Work that arrives
  later joins the retry's tier and loses the tie on the older `due_at`, so a
  stream of new ticks cannot hold the retry back; new ticks never reset a
  position.

`MAX_AUTOMATIC_RETRIES`, backoff, exhaustion, global concurrency 2,
destination containment and source serialization are untouched. A running job
is never interrupted. Rows migrated from before the column default to 0, which
reduces to the previous `due_at` order.

Diagnosis: `GET /api/tasks` exposes `due_queue_seq` next to `due_at`,
`due_status`, `wait_reason`, `retry_at`, `due_attempts`.

Tests: `tests/test_dispatch_fairness.py`.
