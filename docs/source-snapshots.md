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
a task already stored fails before it lists or transfers anything, unless:

- `remote_path` is the dataset root itself, is absolute, and ends in `/`
  (for example `/mnt/pool0/gitea/`). It has no `..` and no `/./`.
- The extra options contain no `-R` / `--relative`.
- The extra options contain no `--rsync-path`. The remote rsync command is
  `sudo /usr/bin/rsync` when `use_sudo` is on and plain `rsync` when it is off,
  and nothing else decides it.
- The extra options contain no option that follows symlinks (`-L`,
  `--copy-links`, `--copy-unsafe-links`, `-k`, `--copy-dirlinks`): a symlink
  inside a snapshot can point at the live tree.

- The extra options contain no option that makes rsync exit without copying
  (`-n`, `--dry-run`, `--list-only`, `--only-write-batch`): such a run would
  look like a finished backup while the destination never changed.

The stored fields cannot show whether a path really is a dataset root, so when
you save a task (create, or edit of the prefix, path, source or sudo setting)
the API lists `<remote_path>.zfs/snapshot/` on the source, the same way a run
does, and refuses to save if that listing fails. A subdirectory has no `.zfs`
directory, so it is refused. A task already stored that stops listing fails at
run time instead. Nothing ever looks in a parent directory.

Because the path ends in `/`, rsync's transfer root is the same as for the
live folder, so excludes, `--delete` and the rest of the options behave exactly
as they do on the live source. An exclude such as `/cache` is anchored at the
dataset root either way.

## What a run does

1. Lists `<remote_path>.zfs/snapshot/` with `rsync --list-only`, over the
   task's own SSH identity and with the same remote rsync command as the
   transfer. It adds no remote privilege and needs no new sudo rule.
2. Takes the newest snapshot whose name starts with the prefix, read in the
   task's time zone.
3. Fails the run, before the destination is opened and before any transfer, if
   the listing fails for any reason, no snapshot has the prefix, a name with the
   prefix does not parse, the newest is not a directory, is dated in the
   future (more than 5 minutes), or is older than the maximum age. There is no
   fallback to the live folder.
4. Copies `<remote_path>.zfs/snapshot/<name>/` with the task's options and
   records the snapshot name and time on the run.

The failures in step 3 happen before the destination is opened, so those runs
leave the destination as it was. A failure after the copy has started (the
network drops, rsync errors, the run is cancelled) gives no such assurance:
files may already have been written or, with `--delete`, removed. The one case
proven to delete nothing is a snapshot directory that is already gone when rsync
starts (see "Accepted limit"). The run log records which snapshot was selected,
but a failed or cancelled run never claims data as of it.

## Freshness

Two separate things.

**Is the backup on time?** A successful run pays the schedule occurrence it
belongs to, as any success does. It does so even when its snapshot is older than
that occurrence: a run at 02:10 that copied the 00:00 snapshot pays the 02:10
occurrence. That is intended.

**How new is the data?** The data is as old as the snapshot. The task's last
success time in the API, the task list and the Uptime Kuma message is the
snapshot time (00:00 in the example, not the 02:40 the run finished), and the
Kuma message says "data as of" instead of "finished". The task counts as fresh
only while the snapshot is no more than the maximum age old. After that it is
stale (reason `snapshot_too_old`) and Uptime Kuma gets no UP, even though the
run itself was on time. This holds whatever else is outstanding: a later
occurrence that is queued, running or still inside its grace does not make
expired data less stale. Nothing displays or claims data newer than the snapshot.

The run page shows the selected snapshot for any run that got as far as
choosing one. It says "data as of" only for a run that succeeded.

## Accepted limit

The run picks the newest snapshot. The source keeps seven dailies, so the
newest is the last one to be destroyed, and deleting it while a run is copying
it is not handled specially. If the snapshot directory is gone when rsync
starts, rsync fails and, because it never reads a source, deletes nothing at the
destination. That is proved with the real `rsync` in
`tests/test_source_snapshot.py`. A snapshot destroyed part-way through a copy
ends the copy with an rsync error and the run fails.

## Turning it on

Edit the task: set a prefix, a maximum age (hours) and the time zone, and make
sure `remote_path` is the dataset root with a trailing `/`. Setting the prefix
back to empty turns it off; the age is then cleared. Nothing changes for tasks
that never set a prefix.
