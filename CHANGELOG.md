# Changelog

All notable changes to this project are documented here.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- **Quiet window** (`PULLBACKUP_QUIET_WINDOW`, e.g. `01:00-08:00`, schedule time
  zone, may wrap midnight, empty = off): no scheduled, retried, catch-up or
  queued rsync/syncoid copy starts inside it. Held work spends no retry, loses
  no occurrence and runs once after the window; manual run-now and runs already
  in progress are untouched. The task API shows `wait_reason: "quiet_window"`
  and `quiet_window_until`. See `docs/quiet-window.md`.

- Opt-in **source ZFS snapshot** for rsync tasks whose remote path is a dataset
  root (`source_snapshot_prefix`, `source_snapshot_max_age_hours`,
  `source_snapshot_tz`): each run copies from the newest matching snapshot
  instead of the live folder, fails closed (no fallback to the live folder) and
  records the snapshot on the run. The last-success time shown and reported to
  Uptime Kuma is the snapshot time. One freshness rule, applied last: with the
  setting on, a task with no successful snapshot run yet, or whose last one's
  snapshot is older than the maximum age, is stale (no UP) whatever the
  schedule says. Only the Gitea task's structured options are allowed with a
  snapshot (an allowlist, checked statically by the API and again before a
  stored run launches anything). See `docs/source-snapshots.md`.

- Name-agnostic, creation-time snapshot **retention** for syncoid destinations
  (`keep_daily` / `keep_weekly` / `keep_monthly`): runs after every transfer,
  before a transfer on a low destination and on the out-of-space path, never
  mirrors source deletions, previewable at
  `POST /api/tasks/{id}/retention/preview`, with a 15-minute low-space alert.
  See `docs/snapshot-retention.md`.

- Read-only **task insights** on every task (`advisories`, `queue_blocker`,
  `monitoring` in `GET /api/tasks`, shown on the task list): warnings derived
  from the real effective argv and prune policy (the "force full" option is
  `--force-delete`; retention prunes only the root dataset's hourly family;
  missing rsync time/link/directory flags; cadence versus observed run time),
  the run or queued task holding a queued backup with its elapsed time, failure
  state and last complete backup, and intentional monitor pause shown apart from
  a delivery fault. Nothing is changed or overridden and freshness semantics are
  untouched. See `docs/task-insights.md`.

- A read-only, deterministic snapshot-retention **planner**
  (`pullbackup.services.retention`): explicit named snapshot families, UTC
  hourly/daily/weekly windows, recursive descendants, and default-deny
  protection of common bases/GUIDs, holds, clones, resumable receives and the
  newest restorable versions. Missing, stale or unenumerated inventory blocks
  the whole plan. It performs no deletion and is not wired to the runner.
  See `docs/retention-planner.md`.

### Fixed

- Legacy Syncoid hourly pruning now waits until the runner verifies transfer
  output, rather than relying on exit code zero alone. If the runner cannot
  verify the output or classifies the transfer as incomplete, it records a
  failed run without pruning or renewing successful-backup freshness. This
  does not change retention scope or enable the lineage planner.

- Uptime Kuma now reflects whether the newest *successful* backup is fresh,
  not whether the last attempt worked or the scheduler is alive. One shared,
  timezone-aware projection (`freshness` on each task, the task list marker,
  and every Kuma push) replaces completion-only pushes whose expiry equalled
  the cadence and flapped on ordinary runtime variation and DST. Failed or
  cancelled attempts, retries and a healthy scheduler can no longer mask a
  stale backup; a missed daily or weekly backup still goes DOWN within a
  bounded grace. Push and monitor-edit failures are retried, recorded and shown
  in `GET /api/system/scheduler`. `python -m pullbackup.tools.kuma_reconcile`
  is a dry-run-first tool to align existing monitor intervals. See
  `docs/freshness.md`.

- A scheduled backup that found its source (or destination, or the global
  concurrency limit) busy was dropped and did not run until its *next* cron
  tick — on 2026-11-02 three daily tasks lost their day this way. The
  occurrence is now retained as one durable per-task obligation, started oldest
  first as capacity frees, rebuilt after a restart, retried with capped backoff
  on failure, and never retried after a deliberate cancel. The task list and
  `GET /api/system/scheduler` show what is queued and why, and each task reports
  the time of its last *successful* backup separately from its last run.

### Added

- The task list now flags a task whose schedule has stopped firing, separately
  from the state of its last run. During the 2026-09-06..10 wedge every row
  read `success` for four days while nothing executed. That was true — those
  were the last *completed* runs — and it answered a different question from
  the one an operator opens the page to ask. A `missed schedule` flag now
  answers the other one, on both the desktop table and the phone card, beside
  the run-state pill rather than inside it, so a row can report a successful
  last run and a dead schedule at the same time.

  A task is flagged when it has been silent for longer than its own cadence
  plus a grace window, or when its next scheduled firing is materially in the
  past, and in neither case while it is disabled or has a run in flight. The
  window is proportional to the task's cron — five minutes late means nothing
  to a daily backup and is most of a cycle to one that runs every two minutes —
  and is clamped to between five minutes and an hour, so a wedged task surfaces
  within one cadence cycle rather than after half a day of silence.

  The elapsed-silence check is the one that matters, and it is there because
  measuring the real failure showed the obvious signal does not catch it.
  APScheduler advances a job's next firing on every tick regardless of whether
  the job body did any work: during the incident `_execute` returned
  immediately each time because admission denied it, and `max_instances=1`
  skips a fire without holding the trigger back. Reproduced against the real
  scheduler, every wedged task kept a perfectly healthy-looking *future*
  `next_run` for the whole four days. A stale-`next_run` check alone would have
  shown a clean task list throughout the outage — the same blindness in a new
  place. The stale check is still applied, because it catches what elapsed
  silence cannot see quickly: a job never registered, a scheduler that never
  started, or a trigger that genuinely stopped advancing.

- `/api/system/health` now reports whether the scheduler is still executing, so
  external monitoring can tell "the app is up" from "the app is executing
  backups". The container healthcheck probed this endpoint every thirty seconds
  throughout the incident and stayed green, because it only ever proved the
  HTTP server was answering. The signal is a heartbeat job registered *in* the
  scheduler and stamped every sixty seconds, reported stale after three missed
  beats. APScheduler's own `running` flag is not the measurement: it is set by
  `start()` and stayed true for the full four days. Only work the scheduler
  actually performs is evidence that it performs work.

  The public response carries one boolean, `scheduler_alive`, and nothing else.
  This is the only endpoint reachable without credentials; the heartbeat
  timestamp, its age, the beat interval and the staleness threshold would
  together publish exactly when the service last did anything and exactly how
  wide a gap has to open before it admits to a problem. That detail belongs to
  the operator and lives on the authenticated endpoint below.

  `ok` stays `true` when the scheduler is dead. This response is what the
  compose healthcheck reads, and a container that restarted itself on a wedged
  scheduler would destroy the evidence and disguise the wedge as a crash loop.
  The distinction lives in the field; point a monitor at `scheduler_alive`.

- `GET /api/system/scheduler` reports the full liveness detail — `running`
  alongside `alive`, the last heartbeat, its age and the staleness threshold —
  plus the ids of every task whose schedule is currently missed. Authenticated,
  unlike `/health`, because it names which of the operator's tasks are failing
  and how the scheduler is behaving internally; the anonymous surface stays
  exactly one coarse boolean wide. It reads the per-task flag off the task
  list's own projection rather than deriving it again, so the endpoint and the
  UI cannot drift into disagreeing about the same row.

### Fixed

- `next_run` no longer raises when the scheduler has not started. APScheduler
  only populates a job's `next_run_time` once the scheduler is running; on an
  unstarted one the attribute is an unset slot, and reading it directly raised
  `AttributeError`. The application start-up ordering meant a request never hit
  this in production, and the test suite carried a fixture stubbing the call
  out — survivable while the value was only displayed. It is not survivable now
  that the same call decides whether a row is flagged: a scheduler that never
  started is the most total form of the fault the flag exists to report, and it
  would have turned the task list into a 500 in exactly that case. The value is
  now read defensively and answers "no scheduled run", which the missed-schedule
  check treats as the strongest signal available.

- A hung backup no longer wedges every other backup indefinitely. A Syncoid
  run hit a ZFS divergence and its subprocess never returned; nothing anywhere
  bounded the wait, so the run held its executor slot for **four days**. The
  run's row stayed `running` the whole time, and because admission refuses a
  new run while a non-terminal row exists for the task's source, every
  scheduled fire for that scope was denied. No backup ran from 2026-09-06 07:15
  UTC until a human restarted the container on 2026-09-10 19:49 UTC. The
  container healthcheck probes HTTP and stayed green throughout; Uptime Kuma
  push monitors were the only thing that noticed.

  Two independent gaps are closed.

  **A per-run execution timeout.** `PULLBACKUP_RUN_TIMEOUT_SECONDS` (default
  `86400`, one day) bounds how long a single run may execute. The ceiling
  covers the whole run rather than each subprocess, so a Syncoid task that also
  prunes snapshots shares one deadline across its transfer and its pruning and
  can never spend its full ceiling twice. On expiry the run's whole process
  group is terminated through the same graceful
  TERM → bounded wait → KILL path cancellation uses — so the ssh, or the
  `zfs send | zfs receive` pipeline, goes with it rather than being left
  running against the destination — and the run is recorded as **failed**, not
  cancelled: nobody asked for it and the backup did not happen. The error names
  the bound that was exceeded, because the operator's next question is always
  whether this was a wedge or a transfer that is legitimately longer than the
  ceiling they configured. A day is deliberately generous: the same instance
  has legitimate multi-hour pulls and an initial replication can run most of a
  day, and a ceiling that kills real work would be a worse bug than the one it
  fixes. Set it to `0` to wait forever, restoring the previous behaviour; a
  negative value is refused at startup, since it is an already-expired deadline
  that would kill every run the instant it spawned.

  **A dead-execution watchdog.** Startup reconciliation already terminalized
  orphaned rows correctly — it is what finally cleared the incident — but it
  only runs at startup, so a wedged row blocks its source until somebody
  restarts the application. The same reconciliation now runs continuously every
  `PULLBACKUP_WATCHDOG_INTERVAL_SECONDS` (default `60`), failing any active row
  that this process holds no execution for. Liveness is decided by the run-id
  ownership map and nothing else: a pid would be unsound in both directions
  (pids are recycled, and a run has no pid until after its exec), and elapsed
  time cannot tell a wedge from a long transfer. Rows younger than five minutes
  are never reclaimed, so the window between admitting a run and its execution
  taking ownership is not a race. A sweep that raises is logged and the loop
  continues, because a watchdog that switches itself off silently is the
  failure it exists to prevent.

- One long backup no longer stops every other backup. A single global
  concurrency slot was held for the whole duration of a transfer, so while a
  large archive pull was running, every other task was admitted, written
  `pending`, and then waited — observed on a production instance as six hours
  with zero runs across nineteen enabled tasks, with nothing reported anywhere.
  The scheduler was firing correctly the entire time; the block was downstream,
  in execution. A backup system that quietly stops backing up is the worst
  failure shape it has, so the default is no longer the value that produces it:
  `PULLBACKUP_MAX_CONCURRENT_RUNS` now defaults to `3`.

  Raising the limit is only safe because destination exclusion is now enforced
  separately and always. Two tasks writing the same directory still serialize,
  as does a task writing a subdirectory of another's destination, and two
  Syncoid replications into the same ZFS dataset or one of its descendants.
  Exclusion is by containment rather than by string equality, so `/dest/photos`
  blocks `/dest/photos/raw` while leaving `/dest/photos-old` free, and rsync
  destinations are canonicalized first so two rows spelling one directory
  differently cannot slip past each other. A run whose destination is busy
  waits and starts when it frees — it is never skipped. Runs from the same
  source remain serialized exactly as before.

  A value below `1` is now refused at startup with a `ConfigurationError` that
  names the variable and the minimum, rather than being accepted: with no slots
  every run is admitted and then waits forever, which is the same silent stop
  arrived at through configuration. Setting `1` deliberately is still supported
  for a deployment that wants strictly one transfer at a time.

## [0.15.0] - 2026-09-11

### Added

- Stop a run that is already in flight. Previously the only way to end a
  transfer was to restart the whole application, which terminates every run and
  throws away the scheduler's state. `POST /api/runs/{id}/cancel` terminates the
  run's isolated process group through the existing graceful TERM → bounded wait
  → KILL path (so the ssh or `zfs send` the transfer spawned goes with it), keeps
  the run's log, and records the previously-unused `cancelled` state. The task
  list shows a Stop control on desktop and phone while a run is RUNNING, behind a
  confirmation, and Run now stays a separate control.

  Cancellation is keyed on a run-id ownership map rather than on a pid: pids are
  recycled, and a run's pid is not knowable until after the exec. A request can
  therefore only ever signal the execution this process started for that exact
  run. A pending run that has not started, a run left behind by a previous
  process, and an unknown id each get an honest refusal with the row untouched,
  and a run that completes while the stop request is in flight reports
  `already finished (success)` rather than claiming it was cancelled. A stop
  that was sent but has not taken effect answers 504 "has not stopped (still
  running)" — not a terminal outcome, because the transfer is still copying
  bytes and an operator told otherwise would walk away from it.

  A cancelled run is announced as `cancelled`, not `FAILED`, and pushes nothing
  to Uptime Kuma: a deliberate stop is not a broken backup, and `up` would claim
  a transfer that never happened. Genuine failures and successes are unchanged.

- Tasks can now be edited while a run is active, for the fields that cannot
  reach a transfer already executing: name, description, cron, enabled, and the
  Matrix/Uptime Kuma notification flags. Everything that shapes the command or
  decides whose data is copied — source, paths, task type, rsync/syncoid flags
  and arguments, bandwidth, pruning — stays locked with a 409 that names each
  unsafe field. The lock is on a CHANGED value rather than on a field's presence,
  so the form's full-task PATCH is accepted. Disabling a task mid-run now
  succeeds too: it removes the future scheduler job and sends no signal, and the
  running transfer finishes normally.

- Every column of the task list is now sortable, on desktop and phone.
  Clicking a header selects it, clicking it again reverses the direction,
  and the choice is remembered in the browser's local storage — a display
  preference, not an account setting, so it follows the browser rather than
  the login. Tasks with no last or next run sort last rather than randomly,
  and equal keys fall back to the task id so the order is stable between
  renders.

- `CODE_OF_CONDUCT.md` (Contributor Covenant 2.1), GitHub issue templates and a
  pull-request template. The bug template asks for a version and redacted logs
  up front, because a backup tool's logs are full of real hostnames and paths
  and the first reply to a report should not have to be "please remove your
  network layout from this".

- The README now shows the UI. Six screenshots — the task list, a finished run
  with its full `rsync` output, per-task run history, the task form, sources,
  and the task list on a phone — all taken from the throwaway instance
  `scripts/seed-demo.py` produces, so every host, path, schedule and byte count
  in them is invented. `tests/test_readme_screenshots.py` fails if a referenced
  image is missing, if a committed screenshot is never shown, or if the README
  stops saying where the data came from; the last of those is the only thing
  keeping a hurried maintainer from publishing a picture of their own instance.

- Build instructions. No image is published yet, so the README's Deployment
  section now says to build one from a checkout, and
  `docker/compose.example.yaml` builds from the repository root instead of
  pulling a placeholder `ghcr.io/OWNER` image that never existed.

### Changed

- Run logs open with `# pullbackup run N (type)` rather than the pre-rename
  `# pullback run`; the seeded demo instance writes the same header.
- The frontend package is `pullbackup-frontend` in `package.json` and the lock
  file, matching the product name everywhere else.

### Fixed

- Clicking "run now" while another run is active used to do nothing at all:
  the API refused the request with a 409 whose message explains the conflict,
  but the frontend discarded it. The refusal is now shown, with its message,
  on desktop and phone. Each request reports its own outcome, so two
  overlapping requests can no longer drop the first refusal on the floor
  when the second succeeds.

### Removed

- `docs/research/product-name.md` and its guard test. The note weighed a rename
  away from "Pullback" because of a namespace collision with an existing
  rsync-based project of nearly the same name; that decision was made and the
  deliberation belongs in private notes rather than shipped alongside the
  product it argues about.

- `frontend/tsconfig.tsbuildinfo` is no longer tracked. It is TypeScript's
  incremental-build cache and changed on every build; `*.tsbuildinfo` is now
  ignored.

## [0.14.0] - 2026-09-03

### Added

- `scripts/seed-demo.py` stands up a throwaway local instance seeded with
  entirely fabricated data, for README and marketing screenshots. It builds the
  image from the checkout, runs it on `127.0.0.1:18080` against a scratch
  directory, creates two invented sources and eleven tasks through the API,
  writes ~40 runs and their logs directly to SQLite, and prints the URL and
  credentials. Safe to
  re-run: it tears the previous instance down first and seeds from a fixed RNG
  seed, so two runs produce the same data. `docs/demo.md` explains it.

  Because the credentials are printed on stdout, the publish spec names the
  loopback address explicitly rather than using Docker's `-p 18080:8000`
  shorthand, which binds `0.0.0.0` *and* the IPv6 wildcard and would expose
  those credentials to the LAN. `--verify` re-proves the binding against the
  live container with `docker port` and `docker inspect`, and
  `tests/test_demo_publish_binding.py` fails if the host IP is ever dropped.

  The seeded tasks carry real cron schedules, so the scheduler does try to fire
  them; four independent layers stop that becoming an outbound connection —
  blackholed DNS, hosts that resolve nowhere, a non-terminal run per source that
  makes every admission fail closed, and an `ssh_key_path` that does not exist.
  `--verify` checks all four against the running container, plus that a
  browser-shaped `401` still carries no `WWW-Authenticate`.

### Changed

- Every emoji used as a UI affordance is now a custom SVG icon drawn for this
  project (`frontend/src/components/icons/`): edit, delete, run history, clone,
  run now, Uptime Kuma monitor, back, external link and warning. No icon-library
  dependency was added.

  This is more than cosmetic. Emoji render as full-colour platform glyphs — a
  different picture on macOS, Windows, Android and Linux, usually misaligned
  with the text beside them — and they ignore `currentColor`. The delete button
  has carried `hover:text-danger` for some time and it did nothing, because
  there is no stroke on a 🗑 for the cascade to recolour. The replacements are
  stroke-only and inherit their colour, so hover and danger states work.

  The controls' accessible names are unchanged and now applied consistently
  across both layouts; each icon is `aria-hidden`/`focusable="false"` so screen
  readers announce the control once, and the 44px phone tap targets are intact.

- The app icon is now a three-bar "layers" mark instead of an arrow dropping
  into a storage tray. The old glyph read as *download*, which is the wrong
  verb for a backup tool; the three bars — brightest to dimmest — read as
  accumulated backup generations. The palette is the one shared across the
  wider project family (background `#26262b` → `#161619` → `#0c0c0f`, signal
  `#d3b6ff` → `#8b5cf6`) rather than the previous standalone flat violet. A
  test pins the shipped `frontend/public/favicon.svg` by digest and asserts the
  three distinct tones, so the mark cannot silently drift or be flattened.
- The logo drawn inside the app — in the header and on the sign-in page — is
  now the same three-bar mark as the icon. Both places previously inlined their
  own copy of the retired glyph, so replacing the served asset alone would have
  left the brand split in two. There is now a single `BrandMark` component and
  a test that fails if either placement inlines an SVG again, or if the retired
  artwork reappears anywhere under `frontend/src`. The `theme-color` used by
  mobile browser chrome moves from the old flat violet to the app's own page
  background, which is what actually sits behind it.

### Fixed

- The browser no longer shows its own native Basic-auth credential dialog in
  front of the sign-in page. Loading the UI signed out fired the first `/api/*`
  call with no session cookie; the `401` answering it carried
  `WWW-Authenticate: Basic`, and a browser pops its dialog for that header even
  on a same-origin `fetch()`. Only after cancelling did the app route to
  `/login`. The challenge is now omitted when the caller is recognisably a
  browser — `Sec-Fetch-Mode` other than `navigate`, `X-Pullbackup-Client: web`
  (which the UI now sends), or `Accept: text/event-stream` for the run-log
  stream, which `EventSource` cannot mark any other way. Scripted callers, the
  container healthcheck and a browser navigating directly at `/openapi.json`
  still receive `WWW-Authenticate: Basic`, and an unauthenticated `/api/*`
  request is still refused with `401` — never a 200, never a redirect.

## [0.13.1] - 2026-09-03

### Fixed

- The task-list type filter chips now read `all`, `rsync` and `zfs` instead of
  `All`, `Rsync` and `Zfs`. The underlying values were always lower case; a
  Tailwind `capitalize` utility on the chip was re-casing them at paint time,
  which is why the labels disagreed with every other piece of UI chrome.

## [0.13.0] - 2026-09-02

### Changed

- Session cookies are now signed with `itsdangerous` (Pallets, and what
  Starlette's own `SessionMiddleware` uses) instead of ~100 lines of
  hand-rolled HMAC, base64url and issued-at handling. Expiry, the 60-second
  clock-skew tolerance, revocation and the login throttle are unchanged and
  stay in this codebase. **Upgrading signs every existing session out once**:
  the token format changed and a cookie from the old signer is deliberately
  rejected rather than reinterpreted.

## [0.12.1] - 2026-08-31

### Security

- Refuse to start when `PULLBACKUP_AUTH_STORE_MAX_ENTRIES` is below 100. The
  loader previously accepted any integer, including 0 and negatives. Because
  the store reserves `max(1, cap // 2)` for completed lockouts, a cap of 1 left
  one locked-out client occupying the whole store and every newcomer evicted at
  insert: a fresh client survived eight consecutive failed logins with
  `retry_after` 0 each time. The throttle was absent rather than broken, and
  nothing warned.

### Fixed

- An rsync task may again write to a destination that is exactly one of the
  configured destination roots. 0.12.0's destination hardening rejected it, so
  tasks using a dedicated, least-privilege per-task bind mount failed before
  rsync with `PathNotAllowed: <path> is a configured destination root`. The rule
  worked against its own intent: it forced operators to mount a broader parent
  purely to manufacture a descendant path. Containment is unchanged — a
  destination must still canonicalize to a configured root or a path beneath
  one, with every other control (control-character rejection, symlink and
  traversal handling, no-follow descriptor-pinned execution) intact.
- When configured roots overlap, a destination now binds to the most specific
  containing root instead of the first one declared. Previously
  `/backups,/backups/critical` and `/backups/critical,/backups` resolved the
  same destination against different roots, which is the root the pinned
  traversal opens.

## [0.12.0] - 2026-08-31

### Security

- Bound both in-memory auth stores (revoked sessions, failed-login history) with
  one shared expiring structure. Both previously grew without limit on a key
  space an unauthenticated caller can influence, and the sweep added for the
  second scanned the whole store on every login request. Per-request login
  latency no longer degrades with store size (was 7.4x worse at 50,000 live
  entries).
- Key the login throttle on the real client behind a trusted proxy, using every
  `X-Forwarded-For` header line rather than only the first. HAProxy emits a
  second line rather than appending, so the throttle could be bypassed entirely
  by a client setting its own header.
- Give the lockout-protected tier a bounded share of the store. Without it a
  saturated tier meant a new client's entry was always the one evicted, so that
  client could never accumulate failures and never locked out.
- Warn when a revocation is dropped while the session could still be accepted.
  The warning existed but was unreachable.
- The destination allowlist can no longer be widened by a path that is
  renamed or symlinked between validation and use.

### Added

- `PULLBACKUP_AUTH_STORE_MAX_ENTRIES` (default 100,000) caps both auth stores.
- **Copyright attribution.** `NOTICE` names the holder (Mike O'Toole) and every
  first-party source file carries a one-line
  `SPDX-License-Identifier: AGPL-3.0-or-later` header with a copyright line.
  `LICENSE` stays byte-for-byte the FSF text; a test pins its sha256.
- **Licensed under AGPL-3.0-or-later.** Pullbackup is server software you
  self-host; section 13 obliges anyone who modifies it and offers it to others
  over a network to publish their source. Running an unmodified copy carries no
  such obligation.
- A login page and signed `HttpOnly` cookie session over the existing HTTP
  Basic credential. Basic auth still works for scripted access and the compose
  healthcheck, and `PULLBACKUP_SESSION_SECRET` optionally pins the signing key.
- Card layouts for the task, run-history and source lists below the `sm`
  breakpoint, replacing horizontal scrolling on phones.
- `PULLBACKUP_DB_FILENAME` to override the SQLite filename inside the data
  directory, so the database can be renamed deliberately rather than as a
  side effect of an upgrade.
- `SECURITY.md`, `CONTRIBUTING.md` and this changelog.
- `docker/compose.example.yaml` as a neutral deployment example.

### Changed

- Renamed the product, Python package and environment prefix to Pullbackup /
  `pullbackup` / `PULLBACKUP_`. A retired `PULLBACK_` variable with no
  `PULLBACKUP_` counterpart is adopted with a warning rather than ignored, so
  an unmigrated deployment keeps its configured values instead of silently
  falling back to defaults.
- UI chrome is lower case; run states remain upper case.
- Generated SSH key comments use the running hostname instead of a hardcoded
  one.

### Fixed

- Ship the licence text in the distributed image and declare it in the frontend
  package metadata (AGPL sections 4 and 6).
- Derive the reported version from packaging metadata instead of a hardcoded
  literal, ending a three-way disagreement between `__init__.py`,
  `pyproject.toml` and the image tag.
- **The reported version is no longer wrong.** `backend/pyproject.toml` is the
  single source of truth and `pullbackup.__version__` is derived from installed
  distribution metadata, so `/api/system/health` and `/api/system/info` report
  what was actually packaged. Three sources previously disagreed (0.10.0 in the
  package, 0.5.1 in the packaging metadata, 0.11.0 deployed), which made a good
  rollout look like a failed one.
- rsync destinations are pinned to a directory descriptor, closing a TOCTOU
  window between validating a destination and writing to it.
- Destination validation no longer treats an unreadable path component as
  "does not exist", which previously let an unvalidated destination through.
- Task creation rejects a destination that cannot be resolved instead of
  returning a 500.
