# Quiet window

Pullback copies to the backup host slow Proxmox VM backups. The quiet window is
a daily stretch of the day in which Pullback **starts no copy**.

## Setting

`PULLBACKUP_QUIET_WINDOW`, one global setting, `HH:MM-HH:MM` (24-hour).

* Evaluated in the app's schedule time zone (`TZ`, the zone cron schedules use).
* The start is inside, the end is outside: `01:00-08:00` holds from 01:00:00 to
  07:59:59.
* A window may wrap midnight: `22:00-06:00`.
* Empty (the default) is off. There are no built-in hours; the real hours are a
  deploy setting.
* An invalid value (`25:00-08:00`, `01:00-08`, `01:00-01:00`, two windows, ...)
  stops the process at startup with an error that names the variable.

## What is held

Every **automatic** start of every task type (rsync and syncoid): a scheduled
occurrence, a retry, catch-up after a restart, and work already queued behind a
busy source or the concurrency limit. They all pass through the dispatcher, which
checks the window when a pass begins and again immediately before it creates each
run (admission can take seconds, so a pass that began just before the window
opens still holds the rows it had not yet started).

A held task keeps its debt untouched:

* no run is created and **no retry is spent**;
* the owed occurrence (`due_at`) does not move and none is lost; several
  occurrences that arrive while held are already one coalesced obligation per
  task, so the task runs **once** after the window;
* after the window ends it starts under the usual limits (global concurrency,
  one run per source, destination exclusion, destination capacity). The
  dispatcher re-examines the queue within one pump interval (15 seconds) of the
  end, and starts the task then if those limits allow.

Not affected:

* a run **already in progress** when the window opens is left to finish
  (stopping running copies is out of scope);
* a manual **run now** (`POST /api/tasks/{id}/run`) still starts, as explicit
  operator intent.

## Daylight saving

The window is turned into UTC instants from the local wall times, so a DST day
is as long as the clock says: `01:00-08:00` is 6 hours on a spring-forward day
and 8 hours on a fall-back day. An end that does not exist (the skipped hour)
lands on the instant after the gap. A window inside a repeated hour
(`01:00-01:30` on fall-back day) opens in each repetition. When the END falls
inside the repeated hour (`00:00-01:30` on fall-back day) the window runs from
the start to the second `01:30`, so it stays closed-to-copies continuously,
including the first repetition's `01:30-02:00` wall times.

## Seeing it

`GET /api/tasks` shows, for a held task, `wait_reason: "quiet_window"` and
`quiet_window_until` (UTC, the end of the current window; computed when the
list is read, so it is empty as soon as the window is over or switched off). The
tasks list shows `waiting · quiet window until HH:MM`; this is a calm marker,
not an error.

## Health

Waiting for the window is not a fault by itself, so only HELD work is excused. An
owed occurrence is **window-held** when all of these hold:

- a due row exists for it (`due_status` `due`, or `dispatched` once it has been
  started), as the dispatcher writes it: waiting is `due` with
  `wait_reason: quiet_window`; running is `dispatched` with an active run;
- the task has a prior success;
- no attempt for it has failed (no recorded attempt, no failed or cancelled
  latest attempt for this occurrence), and it is not capacity-blocked;
- it was not already stale when the window opened: its ordinary deadline is
  later than the window start and it fell due before the window end. The window
  is the one open at the owed time, else the next to open.

For such an occurrence the deadline is `max(ordinary deadline, window end + the
task's ordinary grace)`, both while it waits and while it runs, including after
the window has ended. It reports `delayed` until then and is `stale` (Kuma DOWN)
if still unsuccessful after it. A later window never excuses an older occurrence.
The Kuma push monitor's expiry interval is lengthened by the longest the window
can hold (nominal length plus one DST hour), so silenced pushes never expire it.

**Existing Kuma monitors keep their old interval until it is rewritten.** The
interval is applied only on monitor creation, a cron or enabled edit, owed ops,
or `kuma_reconcile --apply`; deploying this code or changing
`PULLBACKUP_QUIET_WINDOW` triggers none of them. After deploying, and whenever
the window setting changes, bring existing monitors to the new expiry with
`python -m pullbackup.tools.kuma_reconcile --apply` (dry run without `--apply`).
That is a separately approved operational step; until it runs, a monitor with the
old expiry can go DOWN during the silence. The longer expiry is added to every
monitor, so a dead process is noticed later (see `docs/freshness.md`).

Nothing else is excused; these behave exactly as without a window: a reason
`missed` with no due row (stale at its ordinary deadline, even inside the
window), a failed, retrying, exhausted or blocked occurrence, a task that never
succeeded, a capacity-blocked task (while the destination capacity circuit is
open the task is not excused, because inside the window the dispatcher labels
every undispatched row `quiet_window`, capacity-blocked ones included, so the
open circuit is the only signal; it is stale at its ordinary deadline as without
a window, and the bounded queue allowance applies as usual),
and the destination and source-snapshot reasons. `last_success_at` is never
refreshed by a hold. Empty setting: the deadline and the expiry are unchanged.

Tests: `tests/test_quiet_window.py`, `tests/test_quiet_window_health.py`,
`frontend/src/__tests__/quietWindow.test.js`.
