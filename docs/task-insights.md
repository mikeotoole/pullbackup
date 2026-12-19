# Task insights: settings warnings, queued-backup owner, monitoring state

Everything here is **read-only explanation**. It never changes a setting, a
schedule, a retention count, an exclusion, a deadline, an admission decision or
a Kuma status, and it never relaxes what "fresh" means (a qualifying complete
successful backup, see `freshness.md`). The operator's configuration is
preserved exactly as written; the warning says what it really does.

The three projections are added to every `GET /api/tasks` item (and so to
`GET /api/tasks/{id}`) and rendered on the task list in both the desktop table
and the phone cards.

## `advisories` (services/advisories.py)

A list of `{code, severity, message, evidence, preserved}`. `severity` is
`warning` or `info`; `preserved` is always `true`. `evidence` holds numbers,
booleans and short tokens only: never a path, host, key, token or argument.

Findings are read from what the runner would really do, not from a restated
copy of the rules:

| Code | Derived from |
| --- | --- |
| `syncoid_force_delete` | `--force-delete` present in the argv `build_syncoid_args` builds (so the "force full" checkbox **and** `syncoid_extra_args` count). The option labelled "force full" is passed as `--force-delete`. |
| `retention_ignored` | `prune_keep_hourly` is set but `runner.prune_scope(task)` is `None` (pruning does not run for the task, e.g. rsync). |
| `retention_descendants_not_pruned` | recursive syncoid task whose `prune_scope` covers the root dataset only. |
| `retention_other_families_not_pruned` | `prune_scope` prunes only `runner.PRUNE_FAMILY_PREFIX` snapshots. |
| `rsync_times_not_preserved`, `rsync_links_not_copied`, `rsync_directories_not_copied` | effective flags of the rsync argv from `build_rsync_args`, `-a` expanded and `--no-*` / `aux_args` applied in order. |
| `argv_unverifiable` | the argv could not be built; flag-level findings are then **unknown**, not clean. |
| `schedule_invalid`, `schedule_dom_and_dow` | the live APScheduler trigger (`due.next_occurrence`); both day fields restricted means *both* must match. |
| `schedule_same_slot_same_source` | enabled peers on the same source with an identical cron. |
| `cadence_shorter_than_service`, `source_demand_exceeds_cycle`, `demand_history_unknown` | last ten **successful** durations vs the cadence; failed and cancelled runs are not service history; no history is `demand_history_unknown`. |
| `destination_space_low` | the 15-minute low-space sweep found the destination's `available` below the task's floor; see `docs/snapshot-retention.md`. |

Disabled tasks keep the settings findings and skip schedule and demand.
Staggering start times is never claimed to guarantee throughput: runs on one
source are serialized and the global concurrency limit still applies.

`runner.prune_scope` is the runner's own decision (`_execute_run` calls it), so
the retention findings cannot drift from what pruning does.

## `queue_blocker` (services/queue_blocker.py)

Present only while a task's due row is `due`/`retry` with a `wait_reason`.
`kind` is one of `active_run`, `queued_ahead`, `slot_limit`, `self`,
`capacity_circuit`, `unknown`. `owners` (at most 5, longest running first;
`owner_count` is the true number) carry the task name, run state, elapsed
seconds, the usual longest successful duration (`null` when there is no
history), the owner's debt status/attempts, a closed-vocabulary last failure
cause (anything unrecognised is the token `unrecognized`; log text is never
read) and its capacity-circuit state. `recovery_point` is the newest
**successful** run of the waiting task, or `none_recorded`. Unknowns are
`null`/`unknown`/`none_recorded`, never blank.

It does not touch the queue allowance in `freshness.py`.

## `monitoring` (services/monitoring.py)

`state` is `not_configured`, `active`, `paused` or `fault`. A disabled task
with a Kuma monitor and no faults is `paused` (`intentional_pause: true`): its
monitor is paused on purpose. `faults` lists every push or configuration
failure recorded for the task, plus `kuma_not_configured` /
`monitor_not_provisioned`; it is never filtered, so a pause cannot hide a real
delivery error (`state: fault`, `intentional_pause: true`).
`GET /api/system/scheduler` gains `monitoring.paused_task_ids` /
`fault_task_ids` from the same projection; `kuma_failures` is unchanged.

## Verification

Backend: `tests/test_task_insights.py`. It also writes the fixture
`frontend/src/__tests__/fixtures/task-insights.json` from the real producers
(set `PULLBACKUP_REGEN_FIXTURE=1` to rewrite it after a deliberate change);
`frontend/src/__tests__/taskInsights.test.js` renders that file in both layouts.
