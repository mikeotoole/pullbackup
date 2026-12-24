// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (C) 2026 Mike O'Toole

/**
 * Successful-backup freshness, exactly as the server projected it.
 *
 * The server (services/freshness.py) is the only place this is computed; the
 * same projection decides what Uptime Kuma is told. This component only
 * renders `task.freshness` and never derives a state of its own, so the row
 * and the monitor cannot disagree. Shown only for the states that need
 * attention (`delayed`, `stale`) -- a healthy row stays quiet.
 */
import type { Freshness, Task } from "../lib/api";

const REASONS: Record<string, string> = {
  awaiting_start: "waiting for the scheduled run to start",
  queued: "queued behind other work",
  running: "a run is in progress",
  retrying: "last attempt failed; retry scheduled",
  retries_exhausted: "automatic retries used up",
  coverage_incomplete: "the last attempt finished incomplete (source files vanished); not retried automatically",
  blocked: "configuration invalid; edit the task",
  destination_capacity: "the destination cannot receive (insufficient capacity); the backup is kept owed",
  last_attempt_failed: "the latest attempt failed",
  last_attempt_cancelled: "the latest attempt was cancelled",
  missed: "the scheduled backup did not run",
  never_succeeded: "no successful backup yet",
  invalid_schedule: "the cron expression is invalid",
  destination_missing: "the destination folder is missing or empty although the last backup copied files",
  destination_unreadable: "the destination folder could not be checked (permission or I/O error)",
};

export type FreshnessView = { kind: "delayed" | "stale"; text: string; title: string };

export function freshnessView(t: Task): FreshnessView | null {
  const f: Freshness | null | undefined = t.freshness;
  if (!f || (f.state !== "delayed" && f.state !== "stale")) return null;
  const base = REASONS[f.reason] ?? f.reason;
  const why = f.reason === "destination_capacity" && f.cause ? `${base}; limit set by ${f.cause}` : base;
  const budget = f.queue_allowance_seconds ?? 0;
  const until = f.deadline_at ? ` (deadline ${f.deadline_at}${budget ? `, includes ${Math.round(budget / 60)} min queue allowance` : ""})` : "";
  if (f.state === "stale") {
    const text = budget && f.reason === "queued" ? "stale backup (queued past budget)" : "stale backup";
    return { kind: "stale", text, title: `No successful backup within its grace period: ${why}${until}. Kuma monitor is DOWN.` };
  }
  if (f.within_queue_budget && f.reason === "queued") {
    return { kind: "delayed", text: "queued within budget", title: `Overdue, queued behind other work (busy source, destination or capacity) inside its frozen queue allowance: ${why}${until}.` };
  }
  if (f.within_queue_budget && f.reason === "running") {
    return { kind: "delayed", text: "running within budget", title: `Overdue, its run is in progress inside its frozen queue allowance: ${why}${until}.` };
  }
  return { kind: "delayed", text: "backup delayed", title: `A scheduled backup is overdue but inside its grace period: ${why}${until}.` };
}

export function FreshnessMarker({ task }: { task: Task }) {
  const view = freshnessView(task);
  if (!view) return null;
  return (
    <span
      data-freshness-state={view.kind}
      aria-label={view.text}
      title={view.title}
      className={`inline-flex items-center gap-1 border rounded-full px-2 py-0.5 text-xs whitespace-nowrap ${view.kind === "stale" ? "border-danger text-danger" : "border-border text-muted"}`}
    >
      {view.text}
    </span>
  );
}
