# Backing up from a source ZFS snapshot (rsync tasks)

An rsync task normally copies the live folder. For a tree that is written while
it is copied (a Gitea data directory: mirror syncs rewrite commit-graph files,
locks and refs mid-copy) that gives exit 24 failures, and even a "successful"
run may hold an inconsistent repository. If the source host already takes ZFS
snapshots of the dataset, the task can copy from the newest one instead. A
snapshot is a frozen, consistent tree, readable read-only at
`<dataset mount>/.zfs/snapshot/<name>/`.

This is for the dataset root only. If you want a subdirectory of a dataset,
this setting is not for you.

## Settings (rsync tasks only; off by default)

| Field | Meaning |
| --- | --- |
| `source_snapshot_prefix` | Empty (default) = off: the task behaves exactly as before. Otherwise the snapshot name prefix, e.g. `auto-`. 1-64 of `A-Z a-z 0-9 _ . : -`. |
| `source_snapshot_max_age_hours` | Required with a prefix, 1 to 8760. The newest snapshot must be no older than this. |
| `source_snapshot_tz` | The IANA time zone the snapshot names are written in, e.g. `America/Denver`. Default `UTC`. |

Snapshot names must be `<prefix>YYYY-MM-DD_HH-MM` (for example
`auto-2026-12-22_00-00`). The name has no time zone in it, so the task says
which one it is written in. Reef's names are in `America/Denver`. The task reads
the name in that zone to find the real moment of the snapshot. Two edge cases
follow from that: a name that falls in the hour skipped when clocks go forward
does not exist and fails the run; a name in the hour repeated when clocks go
back is read as the earlier of the two moments, so the data is never claimed
to be newer than it is.

## What the task must look like

With a prefix set, the API refuses to save the task, and a run that finds such
a task already stored fails before it lists or transfers anything, unless the
task stays inside an ALLOWLIST. There is no list of forbidden options: anything
not named here is refused.

- `remote_path` is an absolute directory path that ends in `/` and matches
  `^/(?:[A-Za-z0-9_.-]+/)+$` in full (for example `/mnt/pool0/gitea/`), with no
  `.` or `..` segment. Anything else is refused, including rsync wildcards
  (`store[1]/`, `*`, `?`), spaces, `:` and a relative path.
- The snapshot prefix matches `[A-Za-z0-9_.:-]+` in full and is 1 to 64 long.
  (The chosen snapshot's own name is checked against the same pattern later, after
  the listing; see "What a run does".)
- The maximum age is present and 1 to 8760 hours, for a stored task as well as
  a new one. The API, the run and the freshness projection share one check of it.
- Only the structured options of the Gitea task may be on: `archive`,
  `recursive`, `times`, `delete`, `preserve_xattrs`, `use_sudo`, and a
  bandwidth limit, and `archive` or `recursive` is on (without either, rsync
  skips the snapshot's directories and copies nothing). The other rsync switches (`compress`, `quiet`,
  `preserve_permissions`, `delay_updates`) must be off. Note that a new task has
  `compress` and `delay_updates` on, so switch them off when you turn this on.
- `exclude_patterns` is exactly the empty string, or null (the API accepts an
  explicit null here and stores it as the empty string). A value of only spaces
  or newlines is refused too. With the setting off, null is refused as before.
- `aux_args` is empty or made only of `--info=` tokens whose comma-separated
  words are `stats`, `progress` or `name`, each with an optional level
  (`stats0`-`stats3`, `progress0`-`progress2`, `name0`-`name2`), in lower case.
  `--info=help` (exits without copying) and `--info=none`, `nonreg` or `skip`
  (can hide skipped-file warnings) are refused.

The checks above are static, over the saved fields, and run before anything is
listed. The API does not contact the
source. Whether `remote_path` really is a dataset root is learned when a run
lists `<remote_path>.zfs/snapshot/`: a wrong path makes that listing fail and
the run fails. Nothing ever looks in a parent directory.

The remote rsync command is `sudo /usr/bin/rsync` when `use_sudo` is on and
plain `rsync` when it is off, for the listing and the transfer alike.

## What a run does

1. Lists `<remote_path>.zfs/snapshot/` with `rsync --list-only`, over the
   task's own SSH identity and with the same remote rsync command as the
   transfer. It adds no remote privilege and needs no new sudo rule.
2. Takes the newest snapshot whose name starts with the prefix, read in the
   task's time zone.
3. Fails the run, before the destination is opened and before any transfer, if
   the listing fails for any reason, no snapshot has the prefix, a name with the
   prefix does not parse, the newest one's full name has a character outside
   `[A-Za-z0-9_.:-]` (checked here, after listing, on the whole name), the newest
   is not a directory, is dated in the future (more than 5 minutes), or is older
   than the maximum age. There is no fallback to the live folder.
4. Copies `<remote_path>.zfs/snapshot/<name>/` with the task's options and
   records the snapshot name and time on the run.

The failures in step 3 happen before the destination is opened, so those runs
leave the destination as it was. A failure after the copy has started (the
network drops, rsync errors, the run is cancelled) gives no such assurance:
files may already have been written or, with `--delete`, removed. The run log
records which snapshot was selected, but a failed or cancelled run never claims
data as of it.

## Freshness

One rule, applied last, over every state except a disabled task. With the
setting on, the task's data time is the snapshot time of its latest successful
snapshot run, but only while the latest successful run of any kind is a snapshot
run; a later successful live-folder run supplies its own finish time instead. That live success does not supply
snapshot coverage and cannot rescue missing or expired snapshot coverage, but it
can pay the schedule occurrence it belongs to. If there is no such run (including just after turning the setting
on), or that snapshot is older than the maximum age, the task is `stale` and
Uptime Kuma gets no UP, whatever the schedule says: a run that is queued,
running, retrying or inside its grace, or a schedule that was just changed, does
not make old data fresh. Reasons: `no_snapshot_success`, `snapshot_too_old`, and
`snapshot_age_invalid` (a stored maximum age outside 1 to 8760: stale, never UP,
no error; a disabled task is still disabled). A
task that is already stale for another reason keeps that reason. Successful runs
of the live folder from before the setting was turned on are still shown as
history; they do not make the task fresh.

Run history, the reported last-success time and the freshness gate are three
separate reads:

- The run list (the history endpoint, which returns only the most recent runs, 50
  by default) can show a newer run than the one the task's data time comes from:
  a newer live-folder run that is still pending or running, or that failed or
  was cancelled.
- The reported last-success time (API, task list, Kuma message) comes from the
  newest successful run of any kind. If that run recorded a snapshot, the time is
  the snapshot's; if it is a live-folder run with no snapshot, it is that run's
  finish time.
- The freshness gate looks separately at the newest successful run that recorded a
  snapshot. A newer successful live-folder run does not replace it and does not
  supply or rescue snapshot coverage; it can still pay the schedule occurrence,
  so with a recent enough snapshot the task can be fresh.

Separately, a successful run pays the schedule occurrence it belongs to, as any
success does. It does so even when its snapshot is older than that occurrence:
a run at 02:10 that copied the 00:00 snapshot pays the 02:10 occurrence. That is
intended.

When the newest successful run recorded a snapshot, the task's last-success time
in the API, the task list and the Uptime Kuma message is the snapshot time
(00:00 in the example, not the 02:40 the run finished), and the Kuma message says
"data as of" instead of "finished".

The run page shows the selected snapshot for any run that got as far as
choosing one. It says "data as of" only for a run that succeeded.

## Accepted risk

The snapshot being destroyed during a run is accepted and has NO outcome
guarantee: the run may fail, and files may already have been written or deleted.
Only one case is shown to be safe: a source directory that is missing when rsync
starts deletes nothing at the destination, because rsync reads no source and
fails. `tests/test_source_snapshot.py` shows that with the real `rsync`.

## Turning it on

Edit the task: set a prefix, a maximum age (hours) and the time zone, make sure
`remote_path` ends in `/`, and switch off compress and delay updates. Until the
first successful snapshot run the task shows as stale. Setting the prefix back
to empty turns it off; the age is then cleared. Nothing changes for tasks that
never set a prefix.
