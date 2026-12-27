// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (C) 2026 Mike O'Toole

/**
 * "This task owes a backup that has not started" and "when it last succeeded".
 *
 * INCIDENT 2026-11-02: three scheduled backups were refused because a sibling
 * held their source, and the occurrence was dropped. The row looked healthy
 * because nothing said "owed". The server now retains that debt; this is the
 * row saying so, with the reason, so a wait is never mistaken for a skip.
 *
 * A word, not just colour, and deliberately a separate marker from the run
 * pill and from the missed-schedule flag: a row can be queued while its last
 * run failed, and each fact has to survive being read next to the others.
 */
import { relTime } from "../lib/relativeTime";
import type { Task } from "../lib/api";

const WAIT_REASONS: Record<string, string> = {
  source_busy: "source busy",
  destination_busy: "destination busy",
  capacity: "waiting for a free slot",
  task_active: "already running",
  destination_capacity: "destination full",
};

const CAPACITY_REASONS: Record<string, string> = {
  insufficient_capacity: "not enough free space to receive",
  probe_missing: "capacity could not be read (no data)",
  probe_unknown: "capacity could not be read (unknown value)",
  probe_stale: "capacity reading too old to trust",
  probe_timeout: "capacity check timed out",
  probe_unavailable: "capacity check unavailable",
};

function capacityTitle(t: Task): string {
  const c = t.capacity;
  if (!c) return "the destination cannot receive; the backup stays owed and starts when capacity is proven";
  const why = CAPACITY_REASONS[c.reason] ?? c.reason;
  return `Blocked: ${why}. Limit set by ${c.limiting_dataset}. Not an attempt: the owed backup is kept and nothing was deleted. Next check ${c.next_check_at}.`;
}

export type DueView = { kind: "queued" | "retry" | "exhausted" | "blocked" | "incomplete" | "capacity" | "quiet"; text: string; title: string };

/** Quiet window (server: services/quiet_window.py): held on purpose, not unhealthy. */
function quietView(t: Task): DueView {
  const until = t.quiet_window_until ?? null;
  const clock = until ? new Date(/(?:Z|[+-]\d{2}:?\d{2})$/i.test(until) ? until : `${until}Z`) : null;
  const at = clock && Number.isFinite(clock.getTime()) ? clock.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }) : null;
  return {
    kind: "quiet",
    text: at ? `waiting · quiet window until ${at}` : "waiting · quiet window",
    title: `No backup starts during the quiet window, and one that would not finish before the next window opens waits for it${until ? ` (ends ${until})` : ""}. The owed backup is kept, spends no retry, and starts once the window ends. A manual run still starts.`,
  };
}

/** What the row should say about retained work, or null when it owes nothing visible. */
export function dueView(t: Task): DueView | null {
  if ((t.due_status === "due" || t.due_status === "retry") && t.wait_reason === "quiet_window") return quietView(t);
  switch (t.due_status) {
    case "due": {
      const why = t.wait_reason ? WAIT_REASONS[t.wait_reason] ?? t.wait_reason : "starting";
      if (t.wait_reason === "destination_capacity") {
        return { kind: "capacity", text: `blocked · ${why}`, title: capacityTitle(t) };
      }
      return { kind: "queued", text: `queued · ${why}`, title: "a scheduled backup is owed and will start as soon as it can" };
    }
    case "retry":
      if (t.wait_reason === "destination_capacity") {
        return { kind: "capacity", text: `blocked · ${WAIT_REASONS.destination_capacity}`, title: capacityTitle(t) };
      }
      return {
        kind: "retry",
        text: `retry ${relTime(t.retry_at ?? null)}${t.due_attempts ? ` · attempt ${t.due_attempts}` : ""}`,
        title: t.due_error ? `last failure: ${t.due_error}` : "the last run failed; it will be retried automatically",
      };
    case "exhausted":
      if (t.due_coverage === "incomplete_vanished") {
        return { kind: "incomplete", text: "incomplete · files vanished", title: `${t.due_error ?? "source files vanished during the transfer"}. Not retried automatically; the last complete backup is unchanged. The next schedule or a manual run will try again.` };
      }
      return { kind: "exhausted", text: "retries exhausted", title: t.due_error ? `last failure: ${t.due_error}` : "automatic retries are used up; the next schedule or a manual run will try again" };
    case "blocked":
      return { kind: "blocked", text: "blocked · edit task", title: t.due_error ? `cannot run: ${t.due_error}` : "this task's configuration is invalid; edit it to continue" };
    default:
      return null;
  }
}

export function DueMarker({ task }: { task: Task }) {
  const view = dueView(task);
  if (!view) return null;
  const bad = view.kind === "exhausted" || view.kind === "blocked" || view.kind === "incomplete" || view.kind === "capacity";
  return (
    <span
      data-due-state={view.kind}
      aria-label={view.text}
      title={view.title}
      className={`inline-flex items-center gap-1 border rounded-full px-2 py-0.5 text-xs whitespace-nowrap ${bad ? "border-danger text-danger" : "border-border text-muted"}`}
    >
      {view.text}
    </span>
  );
}

/** Last SUCCESSFUL backup. Separate from `last run`, which may be a failure. */
export function LastSuccess({ task }: { task: Task }) {
  const at = task.last_success_at ?? null;
  const snap = !!task.last_success_is_snapshot;
  return (
    <span data-last-success={at ?? ""} data-last-success-as-of={snap ? "snapshot" : ""} title={snap ? "data as of the source snapshot of the last successful backup" : "finish time of the last successful backup"}>
      {at ? relTime(at, "past") : "never"}
    </span>
  );
}
