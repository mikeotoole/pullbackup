// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (C) 2026 Mike O'Toole
export type Source = {
  id: number;
  name: string;
  user: string;
  host: string;
  port: number;
  ssh_key_path: string;
  description: string;
  task_count: number;
};

export type RunState = "pending" | "running" | "success" | "failed" | "cancelled";

export type Task = {
  id: number;
  name: string;
  source_id: number;
  remote_path: string;
  local_path: string;
  cron: string;
  enabled: boolean;
  description: string;
  task_type: string;
  syncoid_recursive: boolean;
  syncoid_no_sync_snap: boolean;
  syncoid_compress: string;
  syncoid_extra_args: string;
  syncoid_force_full: boolean;
  prune_keep_hourly: number | null;
  keep_daily?: number | null;
  keep_weekly?: number | null;
  keep_monthly?: number | null;
  archive: boolean;
  recursive: boolean;
  times: boolean;
  compress: boolean;
  delete: boolean;
  quiet: boolean;
  preserve_permissions: boolean;
  preserve_xattrs: boolean;
  delay_updates: boolean;
  use_sudo: boolean;
  bwlimit_kbps: number | null;
  exclude_patterns: string;
  aux_args: string;
  /** "" = off (copy the live folder); else the source ZFS snapshot name prefix. */
  source_snapshot_prefix: string;
  source_snapshot_max_age_hours: number | null;
  /** IANA zone the snapshot names are written in. */
  source_snapshot_tz: string;
  notify_matrix: boolean;
  notify_matrix_on_success: boolean;
  kuma_enabled: boolean;
  kuma_monitor_id: number | null;
  kuma_push_token: string | null;
  next_run: string | null;
  last_run_id: number | null;
  last_run_at: string | null;
  last_run_state: RunState | null;
  /**
   * Derived server-side: this task's next run is overdue and nothing is in
   * flight for it, so its schedule has silently stopped firing.
   *
   * Optional rather than required because a response from a server older than
   * this field must still typecheck and must render as unflagged — the failure
   * mode to avoid is a version skew that paints every row with a fault.
   */
  missed_schedule?: boolean;
  // Retained due work (server: services/due.py). All optional so a response
  // from an older server still typechecks and renders as "owes nothing".
  queued?: boolean;
  due_at?: string | null;
  due_status?: "due" | "dispatched" | "retry" | "exhausted" | "blocked" | null;
  wait_reason?: string | null;
  /** While wait_reason is "quiet_window": when the quiet window ends (UTC ISO). */
  quiet_window_until?: string | null;
  retry_at?: string | null;
  due_attempts?: number;
  due_error?: string | null;
  /** Set while the debt is HELD for an evidenced incomplete rsync (vanished files). */
  due_coverage?: string | null;
  /** Finish time of the newest SUCCESSFUL run; a later failure never advances it. */
  last_success_at?: string | null;
  /** True when last_success_at is a source snapshot's time ("data as of"), not a finish time. */
  last_success_is_snapshot?: boolean;
  /** The ONE successful-backup freshness projection (server: services/freshness.py). */
  freshness?: Freshness | null;
  /** Open receive-capacity circuit blocking this task, if any. */
  capacity?: CapacityBlock | null;
  /** Read-only settings lint (server: services/advisories.py). Settings are never changed by it. */
  advisories?: Advisory[];
  /** Who holds this task's queued backup (server: services/queue_blocker.py). */
  queue_blocker?: QueueBlocker | null;
  /** Kuma monitoring state: intentional pause vs delivery fault (server: services/monitoring.py). */
  monitoring?: Monitoring | null;
};

export type Advisory = {
  code: string;
  severity: string;
  message: string;
  evidence: Record<string, string | number | boolean | null>;
  /** Always true from this server: the setting is explained, never overridden. */
  preserved: boolean;
};

export type BlockerOwner = {
  task_id: number;
  task_name: string;
  run_id: number | null;
  run_state: string | null;
  started_at: string | null;
  /** null = unknown (e.g. a queued owner that is not running, or an untrustworthy clock). */
  elapsed_seconds: number | null;
  typical_max_seconds: number | null;
  over_typical: boolean | null;
  failure_state: { due_status: string; attempts: number; last_failure_cause: string | null } | null;
  capacity_state: { reason: string; limiting_dataset: string } | null;
};

export type QueueBlocker = {
  kind: string;
  wait_reason: string;
  queued_for_seconds: number;
  owners: BlockerOwner[];
  owner_count: number;
  circuit: { reason: string; limiting_dataset: string; available_bytes: number | null; required_bytes: number; next_check_at: string } | null;
  recovery_point: { state: string; run_id: number | null; finished_at: string | null; age_seconds: number | null };
};

export type Monitoring = {
  state: string;
  intentional_pause: boolean;
  faults: { kind: string; error: string | null; attempts: number; at: string | null }[];
};

/** Open receive-capacity circuit (server: services/capacity.py). */
export type CapacityBlock = {
  dataset: string;
  reason: string;
  /** The dataset whose limit binds: the common cause for every receiver it blocks. */
  limiting_dataset: string;
  available_bytes: number | null;
  required_bytes: number;
  opened_at: string;
  checked_at: string;
  next_check_at: string;
  failures: number;
};

export type FreshnessState = "fresh" | "not_yet_due" | "delayed" | "stale" | "disabled";
export type Freshness = {
  state: FreshnessState;
  reason: string;
  kuma_status: "up" | "down" | null;
  occurrence_at: string | null;
  deadline_at: string | null;
  last_success_run_id: number | null;
  last_success_started_at: string | null;
  last_success_at: string | null;
  last_success_is_snapshot?: boolean;
  /** occurrence + grace, before any frozen queue allowance. */
  base_deadline_at?: string | null;
  queue_allowance_seconds?: number;
  /** Past the base deadline but still inside the frozen queue allowance. */
  within_queue_budget?: boolean;
  /** Dataset whose limit binds; set only while reason is destination_capacity. */
  cause?: string | null;
};

export type Run = {
  id: number;
  task_id: number;
  state: RunState;
  started_at: string;
  finished_at: string | null;
  exit_code: number | null;
  bytes_transferred: number | null;
  files_transferred: number | null;
  error_message: string;
  /** "incomplete_vanished" = failed, but only because source files vanished; "" = no claim. */
  coverage?: string;
  omitted_count?: number | null;
  prior_success_run_id?: number | null;
  /** Source ZFS snapshot this run selected ("" = live folder) and its UTC time. */
  source_snapshot?: string;
  source_snapshot_at?: string | null;
  log_filename: string;
};

export type SystemInfo = {
  version: string;
  dest_roots: string[];
  tz: string;
  matrix_enabled: boolean;
  kuma_enabled: boolean;
  kuma_url: string;
};

export const LOGIN_PATH = "/login";

/** Thrown when the API refuses the caller for lack of a session. */
export class UnauthenticatedError extends Error {
  constructor() {
    super("not signed in");
  }
}

/**
 * Marks every request as coming from this SPA.
 *
 * The API answers an unauthenticated call with 401. If that 401 carries
 * `WWW-Authenticate: Basic` the browser shows its own native credential
 * dialog — yes, even for a same-origin `fetch()` — and the operator sees that
 * instead of our login page. This header tells the middleware to omit the
 * challenge (`_is_browser_subresource` in backend/pullbackup/http_auth.py)
 * while curl and the compose healthcheck keep it.
 *
 * The backend also infers it from `Sec-Fetch-Mode`, but Fetch Metadata is only
 * sent from a secure context, so a plain-http LAN deployment has nothing else
 * to go on. This header must ship with that backend change or the popup stays.
 */
const CLIENT_HEADERS = { "X-Pullbackup-Client": "web" } as const;

async function http<T>(path: string, init?: RequestInit): Promise<T> {
  const r = await fetch(path, {
    // The session cookie is useless unless it actually rides along. Without
    // this the browser omits it for some fetch configurations and every call
    // looks unauthenticated.
    credentials: "same-origin",
    ...init,
    // After the spread: a caller passing `headers` must not drop the client
    // marker, or that one call pops the native dialog.
    headers: { "Content-Type": "application/json", ...CLIENT_HEADERS, ...init?.headers },
  });
  if (r.status === 401) {
    // Send the operator to the login page rather than surfacing the raw 401
    // body, but never bounce away from the login page itself — that would be
    // a redirect loop on a wrong password.
    if (!window.location.pathname.startsWith(LOGIN_PATH)) {
      window.location.assign(LOGIN_PATH);
    }
    throw new UnauthenticatedError();
  }
  if (!r.ok) throw new Error(`${r.status} ${await r.text()}`);
  if (r.status === 204) return undefined as T;
  return r.json();
}

/** Login bypasses `http` so a wrong password reports itself instead of redirecting. */
async function postLogin(username: string, password: string): Promise<void> {
  const r = await fetch("/api/auth/login", {
    method: "POST",
    headers: { "Content-Type": "application/json", ...CLIENT_HEADERS },
    credentials: "same-origin",
    body: JSON.stringify({ username, password }),
  });
  if (r.ok) return;
  if (r.status === 401) throw new Error("invalid username or password");
  if (r.status === 429) throw new Error("too many attempts — wait a minute and try again");
  if (r.status === 503) throw new Error("this instance has no credentials configured");
  throw new Error(`${r.status} ${await r.text()}`);
}

export interface RetentionPreview {
  source_listing: boolean;
  source_listing_error?: string | null;
  datasets: {
    dataset: string;
    skipped: string | null;
    kept: { name: string; reasons: string[] }[];
    candidates: string[];
  }[];
}

export const api = {
  login: postLogin,
  logout: () => http<{ authenticated: boolean }>("/api/auth/logout", { method: "POST" }),
  session: () => http<{ authenticated: boolean }>("/api/auth/session"),

  systemInfo: () => http<SystemInfo>("/api/system/info"),
  sshPubkey: () => http<{ private_path: string; public_key: string }>("/api/system/ssh-pubkey"),
  browse: (path?: string) =>
    http<{ path: string | null; is_root: boolean; entries: { name: string; path: string; is_dir: boolean }[] }>(
      "/api/system/browse" + (path ? `?path=${encodeURIComponent(path)}` : ""),
    ),

  listSources: () => http<Source[]>("/api/sources"),
  createSource: (body: Partial<Source>) =>
    http<Source>("/api/sources", { method: "POST", body: JSON.stringify(body) }),
  updateSource: (id: number, body: Partial<Source>) =>
    http<Source>(`/api/sources/${id}`, { method: "PATCH", body: JSON.stringify(body) }),
  deleteSource: (id: number) => http<void>(`/api/sources/${id}`, { method: "DELETE" }),

  listTasks: () => http<Task[]>("/api/tasks"),
  getTask: (id: number) => http<Task>(`/api/tasks/${id}`),
  createTask: (body: Partial<Task>) =>
    http<Task>("/api/tasks", { method: "POST", body: JSON.stringify(body) }),
  updateTask: (id: number, body: Partial<Task>) =>
    http<Task>(`/api/tasks/${id}`, { method: "PATCH", body: JSON.stringify(body) }),
  deleteTask: (id: number) => http<void>(`/api/tasks/${id}`, { method: "DELETE" }),
  runTask: (id: number) => http<{ queued: boolean }>(`/api/tasks/${id}/run`, { method: "POST" }),
  /** Read-only: what retention would keep and destroy for the given counts. */
  previewRetention: (id: number, body: { keep_daily?: number | null; keep_weekly?: number | null; keep_monthly?: number | null }) =>
    http<RetentionPreview>(`/api/tasks/${id}/retention/preview`, { method: "POST", body: JSON.stringify(body) }),

  listRuns: (task_id?: number) =>
    http<Run[]>("/api/runs" + (task_id ? `?task_id=${task_id}` : "")),
  getRun: (id: number) => http<Run>(`/api/runs/${id}`),
  getRunLog: (id: number) => http<{ content: string }>(`/api/runs/${id}/log`),
  /**
   * Stop a run the server is currently executing.
   *
   * Rejects with the server's own text when the run cannot be stopped —
   * "already finished (success)", "not owned by this process" and the 504
   * "has not stopped (still running)" are materially different answers for an
   * operator, and collapsing them into a generic failure would hide whether
   * the transfer actually ended. The last one especially: it means the stop
   * was requested and the transfer is STILL copying bytes.
   */
  cancelRun: (id: number) =>
    http<{ cancelled: boolean; state: RunState }>(`/api/runs/${id}/cancel`, {
      method: "POST",
    }),
};
