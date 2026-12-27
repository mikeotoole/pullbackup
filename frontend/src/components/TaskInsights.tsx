// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (C) 2026 Mike O'Toole

/**
 * Read-only explanations next to a task: what its settings really do, who is
 * holding its queued backup, and whether its monitor is paused on purpose or
 * failing to deliver.
 *
 * Every string that explains a finding comes from the server
 * (`task.advisories[].message`, `task.queue_blocker`, `task.monitoring`); this
 * file adds only a short lower-case label per code and arranges the facts. It
 * derives no state of its own, so the row and the API cannot disagree
 * (tests/test_task_insights.py writes the fixture that
 * src/__tests__/taskInsights.test.js renders). An unknown code, kind or
 * severity is shown as returned, never dropped.
 *
 * Nothing here is a control: no button changes a setting. Warnings are
 * explanations; the operator's configuration is left as they wrote it.
 */
import type { Advisory, QueueBlocker, Task } from "../lib/api";

export const ADVISORY_LABELS: Record<string, string> = {
  syncoid_force_delete: "force full means force-delete",
  retention_ignored: "retention has no effect",
  retention_descendants_not_pruned: "child datasets not pruned",
  retention_other_families_not_pruned: "only hourly snapshots pruned",
  rsync_times_not_preserved: "times not preserved",
  rsync_links_not_copied: "symlinks skipped",
  rsync_directories_not_copied: "subdirectories skipped",
  argv_unverifiable: "command could not be checked",
  schedule_invalid: "schedule invalid",
  schedule_dom_and_dow: "day-of-month and weekday both required",
  schedule_same_slot_same_source: "same start time as a sibling",
  cadence_shorter_than_service: "runs take longer than the interval",
  source_demand_exceeds_cycle: "source is over-subscribed",
  demand_history_unknown: "no run history yet",
  destination_space_low: "destination is low on space",
};

export const BLOCKER_KIND_LABELS: Record<string, string> = {
  active_run: "held by a running backup",
  queued_ahead: "waiting behind an earlier queued backup",
  slot_limit: "all run slots are in use",
  self: "its own run is still active",
  capacity_circuit: "the destination cannot receive",
  unknown: "owner could not be determined",
};

export const WAIT_REASON_LABELS: Record<string, string> = {
  source_busy: "source busy",
  destination_busy: "destination busy",
  capacity: "waiting for a free slot",
  task_active: "already running",
  destination_capacity: "destination full",
  quiet_window: "quiet window",
};

export const MONITOR_STATE_LABELS: Record<string, string> = {
  not_configured: "monitoring off",
  active: "monitoring active",
  paused: "monitoring paused",
  fault: "monitoring fault",
};

const CAUSE_LABELS: Record<string, string> = {
  enospc: "out of space",
  transport: "connection failure",
  lineage: "snapshot lineage mismatch",
  incomplete: "incomplete coverage",
  unknown: "unclassified failure",
  unrecognized: "unrecognized cause",
};

/** `null`/negative/non-finite is UNKNOWN, never "0s": an unknown duration must not read as zero. */
export function fmtDuration(seconds: number | null | undefined): string {
  if (seconds == null || !Number.isFinite(seconds) || seconds < 0) return "unknown";
  const s = Math.floor(seconds);
  if (s < 60) return `${s}s`;
  if (s < 3600) return `${Math.floor(s / 60)}m`;
  if (s < 86400) return `${Math.floor(s / 3600)}h ${Math.floor((s % 3600) / 60)}m`;
  return `${Math.floor(s / 86400)}d ${Math.floor((s % 86400) / 3600)}h`;
}

export type AdvisoryView = { code: string; severity: "warning" | "note"; label: string; message: string; preserved: boolean };

export function advisoryViews(t: Task): AdvisoryView[] {
  return (t.advisories ?? []).map((a: Advisory) => ({
    code: a.code,
    // Only the one known mild severity reads as a note; anything else is the stronger word.
    severity: a.severity === "info" ? "note" : "warning",
    label: ADVISORY_LABELS[a.code] ?? a.code,
    message: a.message,
    preserved: a.preserved === true,
  }));
}

export function advisorySummary(views: AdvisoryView[]): string {
  const w = views.filter((v) => v.severity === "warning").length;
  const n = views.length - w;
  const parts = [];
  if (w) parts.push(`${w} warning${w > 1 ? "s" : ""}`);
  if (n) parts.push(`${n} note${n > 1 ? "s" : ""}`);
  return `settings: ${parts.join(", ")}`;
}

export type BlockerView = { kind: string; headline: string; lines: string[] };

function ownerLine(o: QueueBlocker["owners"][number]): string {
  const bits: string[] = [];
  if (o.run_id == null) {
    bits.push(`${o.task_name} is queued ahead (not running)`);
  } else {
    const run = o.run_state ?? "run";
    bits.push(
      o.elapsed_seconds == null
        ? `${o.task_name} (${run}), elapsed time unknown`
        : `${o.task_name} (${run} for ${fmtDuration(o.elapsed_seconds)})`,
    );
    if (o.typical_max_seconds == null) bits.push("no run history to compare");
    else if (o.over_typical === true) bits.push(`longer than its usual ${fmtDuration(o.typical_max_seconds)}`);
  }
  const f = o.failure_state;
  if (f == null) bits.push("no failure recorded");
  else {
    bits.push(`attempt ${f.attempts}`);
    if (f.last_failure_cause) bits.push(`last failure: ${CAUSE_LABELS[f.last_failure_cause] ?? f.last_failure_cause}`);
  }
  if (o.capacity_state) bits.push(`destination: ${o.capacity_state.reason} (limit set by ${o.capacity_state.limiting_dataset})`);
  return bits.join(" · ");
}

export function blockerView(t: Task): BlockerView | null {
  const b = t.queue_blocker;
  if (!b) return null;
  const lines: string[] = [];
  lines.push(`waiting: ${WAIT_REASON_LABELS[b.wait_reason] ?? b.wait_reason} · queued for ${fmtDuration(b.queued_for_seconds)}`);
  for (const o of b.owners) lines.push(ownerLine(o));
  if (b.owner_count > b.owners.length) lines.push(`+${b.owner_count - b.owners.length} more`);
  if (b.circuit) lines.push(`${b.circuit.reason} · limit set by ${b.circuit.limiting_dataset} · next check ${b.circuit.next_check_at}`);
  const rp = b.recovery_point;
  if (rp.state === "known") {
    lines.push(rp.age_seconds == null ? "last complete backup: time unknown" : `last complete backup ${fmtDuration(rp.age_seconds)} ago`);
  } else if (rp.state === "none_recorded") {
    lines.push("no complete backup recorded");
  } else {
    lines.push(`last complete backup: ${rp.state}`);
  }
  return { kind: b.kind, headline: BLOCKER_KIND_LABELS[b.kind] ?? b.kind, lines };
}

export type MonitoringView = { state: string; text: string; title: string; bad: boolean };

export function monitoringView(t: Task): MonitoringView | null {
  const m = t.monitoring;
  if (!m || m.state === "active" || m.state === "not_configured") return null;
  const label = MONITOR_STATE_LABELS[m.state] ?? m.state;
  if (m.state === "paused") {
    return { state: m.state, text: `${label} · task disabled`, bad: false, title: "monitoring is paused on purpose because this task is disabled; nothing is failing" };
  }
  const faults = m.faults.map((f) => `${f.kind}${f.error ? `: ${f.error}` : ""}${f.attempts ? ` (${f.attempts} attempts)` : ""}`);
  // The cause is visible text, not only a tooltip: touch screens have no hover.
  const first = faults[0] ?? "unrecognized fault";
  const more = faults.length > 1 ? ` (+${faults.length - 1} more)` : "";
  return {
    state: m.state,
    text: `${label}${m.intentional_pause ? " · also paused" : ""} · ${first}${more}`,
    bad: true,
    title: `${faults.join("; ") || "unrecognized fault"}. A fault is reported even while the task is paused.`,
  };
}

export function QueueBlockerNote({ task }: { task: Task }) {
  const v = blockerView(task);
  if (!v) return null;
  return (
    <div
      role="note"
      data-queue-blocker={v.kind}
      className="border border-border rounded px-2 py-1 text-xs text-muted space-y-0.5 max-w-prose"
    >
      <div className="font-medium">{v.headline}</div>
      {v.lines.map((l, i) => (
        <div key={i}>{l}</div>
      ))}
    </div>
  );
}

export function MonitoringMarker({ task }: { task: Task }) {
  const v = monitoringView(task);
  if (!v) return null;
  return (
    <span
      data-monitoring-state={v.state}
      title={v.title}
      className={`inline-flex items-center gap-1 border rounded-full px-2 py-0.5 text-xs whitespace-nowrap ${v.bad ? "border-danger text-danger" : "border-border text-muted"}`}
    >
      {v.text}
    </span>
  );
}

export function AdvisoryList({ task }: { task: Task }) {
  const views = advisoryViews(task);
  if (views.length === 0) return null;
  return (
    <details data-advisories={views.length} className="text-xs text-muted max-w-prose">
      <summary className="cursor-pointer list-item py-3.5 sm:py-0 rounded focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent">
        {advisorySummary(views)}
      </summary>
      <ul className="mt-1 space-y-1.5 list-none pl-0">
        {views.map((v, i) => (
          <li key={`${v.code}-${i}`} data-advisory-code={v.code} data-preserved={String(v.preserved)} className="border-l-2 border-border pl-2">
            <strong className="font-semibold">{v.severity}</strong> <span className="font-mono">{v.label}</span>
            <div>{v.message}</div>
            <div>{v.preserved ? "setting kept as configured" : "setting may be changed"}</div>
          </li>
        ))}
      </ul>
    </details>
  );
}
