# Snapshot retention on ZFS (syncoid) destinations

Pullbackup owns retention on the **destination**. It never mirrors deletions
from the source: if every snapshot is deleted on the source, the destination
keeps its copies and applies its own retention. Pullbackup never passes
syncoid's `--delete-target-snapshots` (the runner refuses it in
`syncoid_extra_args`, and the API rejects it with 422). `--force-delete` is
passed only while the task's "force full" option is on.

## Settings

Per syncoid task, three nullable integers `>= 0`:

| field          | keeps                                                     |
|----------------|-----------------------------------------------------------|
| `keep_daily`   | the newest snapshot of each of the last N calendar days   |
| `keep_weekly`  | the newest snapshot of each of the last N ISO weeks       |
| `keep_monthly` | the newest snapshot of each of the last N calendar months |

All three blank (NULL) = retention **off**. Then the legacy
`prune_keep_hourly` behaves exactly as before. If any of the three is set,
retention is on, a blank one keeps nothing of that kind, and the legacy hourly
prune is not run for the task. Intended production values: 2 / 2 / 2.

## Selection

Per destination dataset (the root and, for a recursive task, every child
separately), over **all** snapshots whatever their name (`auto-`,
`zfs-auto-snap_*`, `autosnap_`, anything), ordered by the `creation` property:

* "last N days / weeks / months" means the N most recent calendar buckets
  **that contain a snapshot**; a day without a snapshot does not use a slot.
* Buckets are calendar days, ISO weeks (Monday start, ISO week-year) and
  calendar months in the server's time zone (the `TZ` environment variable,
  UTC when unset).
* The kept set is the union of the three. Everything else is a deletion
  candidate.

## Protections (always, whatever the counts)

| reason        | what is kept                                                                 |
|---------------|------------------------------------------------------------------------------|
| `newest`      | the newest snapshot of the dataset (the incremental base after a sync)       |
| `common-base` | the newest snapshot that also exists on the source, matched by GUID, when the source listing is available. Other source-shared snapshots are **not** protected |
| `hold`        | snapshots with holds (`userrefs > 0`)                                        |
| `clone`       | snapshots that have clones                                                   |
| `unsafe-name` | a snapshot whose name cannot be put in a literal destroy list (`,` `%` ...)  |

A dataset whose `receive_resume_token` is set, or whose token cannot be read,
is skipped entirely.

If the source listing fails, times out (it has its own 120 s bound and ssh
keep-alives, independent of the run deadline), or the source has no snapshots, only the rules
and the newest-destination protection apply. A source deletion can never
cause a destination deletion; it can only remove the `common-base` protection.

## Destroying

`zfs destroy <dataset>@a,b,c`: literal names, one dataset per call, at most 50
names per call, no `%`, no `-r`, `-R`, `-f` or `-d`. The plan is recomputed
from a fresh listing immediately before the destroys, while the task's
destination lock is held. Every destroyed name is written to the run log
(`destroyed <dataset>@<name>`), and each call's exit status is logged. A
failed destroy is logged and does not fail the run.

## When it runs

* after every verified successful transfer;
* **before** a transfer when the destination's `available` is below the task's
  low-space floor (see below);
* on the out-of-space failure path (a fatal receive error or a failed transfer
  whose log shows no space left), so a full replica recovers without a
  successful transfer;
* when admission refuses the task because the destination is below
  `capacity_min_free_bytes`, a retention-only pass runs (at most once per
  recheck interval, under the destination lock), because such a task never
  reaches a run at all.

All of these share the run's single execution deadline.

## Preview

`POST /api/tasks/{id}/retention/preview` (optional body
`{"keep_daily": .., "keep_weekly": .., "keep_monthly": ..}` overriding the
stored counts) returns, per dataset, the kept snapshots with their reasons
(`day`, `week`, `month`, `newest`, `common-base`, `hold`, `clone`,
`unsafe-name`) and the deletion candidates, plus whether the source listing
was available. It lists snapshots (and the source's GUIDs over ssh) and issues
no destroy. The task form has the three fields and a **preview retention**
button for saved tasks.

## Low-space alert

Every 15 minutes (`low_space_sweep_seconds`) a read-only `zfs list` reads
each enabled syncoid destination's `available`. The floor is
`max(low_space_floor_bytes (default 200 GiB), 2 x the largest bytes_transferred
of the task's last 10 successful runs)`. Entering low sends one Matrix notice
and recovery sends one, through the existing notify path and only for tasks
with `notify_matrix` on. While low, the task carries the
`destination_space_low` advisory (shown only while the task is enabled, since
only enabled tasks are probed). A probe that fails changes nothing.

For syncoid runs `bytes_transferred` is the sum of the send sizes syncoid
announces in the run log (`(~ 34.4 MB):`, binary units): an estimate, not a
measured count; a run whose log announces none stores NULL and adds nothing to
the floor.
