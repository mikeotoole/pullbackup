// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (C) 2026 Mike O'Toole
import { useEffect, useMemo, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useLocation, useNavigate, useParams } from "react-router-dom";
import cronstrue from "cronstrue";
import { api, type Task } from "../lib/api";
import { WarningIcon } from "../components/icons";

function describeCron(cron: string | undefined): { text: string; ok: boolean } {
  if (!cron) return { text: "", ok: false };
  try {
    return { text: cronstrue.toString(cron, { verbose: false }), ok: true };
  } catch {
    return { text: "invalid cron expression", ok: false };
  }
}

const empty: Partial<Task> = {
  name: "",
  source_id: 0,
  remote_path: "",
  local_path: "",
  cron: "0 3 * * *",
  enabled: true,
  description: "",
  task_type: "rsync",
  syncoid_recursive: true,
  syncoid_no_sync_snap: true,
  syncoid_compress: "",
  syncoid_extra_args: "",
  syncoid_force_full: false,
  prune_keep_hourly: null,
  keep_daily: null,
  keep_weekly: null,
  keep_monthly: null,
  archive: true,
  recursive: true,
  times: true,
  compress: true,
  delete: false,
  quiet: false,
  preserve_permissions: false,
  preserve_xattrs: false,
  delay_updates: false,
  use_sudo: false,
  bwlimit_kbps: null,
  exclude_patterns: "",
  aux_args: "",
  source_snapshot_prefix: "",
  source_snapshot_max_age_hours: null,
  source_snapshot_tz: "UTC",
  notify_matrix: false,
  notify_matrix_on_success: false,
  kuma_enabled: false,
};

function splitLocalPath(p: string | undefined, roots: string[]): [string, string] {
  if (!p) return [roots[0] ?? "", ""];
  const root = roots.find(r => p === r || p.startsWith(r.endsWith("/") ? r : r + "/"));
  if (!root) return [roots[0] ?? "", p];
  const rest = p.slice(root.length).replace(/^\/+/, "");
  return [root, rest];
}

function nextHourlyCron(tasks: Task[]): string {
  const used = new Set<number>();
  for (const t of tasks) {
    if (!t.enabled) continue;
    const m = /^(\d+) \* \* \* \*$/.exec(t.cron);
    if (m) used.add(Number(m[1]));
  }
  for (let i = 0; i < 60; i++) if (!used.has(i)) return `${i} * * * *`;
  return "0 * * * *";
}

function nextDailyCron(tasks: Task[]): string {
  const used = new Set<number>();
  for (const t of tasks) {
    if (!t.enabled) continue;
    const m = /^\d+ (\d+) \* \* \*$/.exec(t.cron);
    if (m) used.add(Number(m[1]));
  }
  for (let h = 3; h < 27; h++) {
    const hh = h % 24;
    if (!used.has(hh)) return `0 ${hh} * * *`;
  }
  return "0 3 * * *";
}

export function TaskForm() {
  const { id } = useParams();
  const editing = !!id;
  const nav = useNavigate();
  const qc = useQueryClient();
  // Clone: the list passes a task via router state to /tasks/new → start as an unsaved copy.
  const cloneFrom = (useLocation().state as { clone?: Task } | null)?.clone;
  const [form, setForm] = useState<Partial<Task>>(() =>
    cloneFrom ? { ...cloneFrom, id: undefined, name: `${cloneFrom.name} copy` } : empty
  );

  const { data: sources = [] } = useQuery({ queryKey: ["sources"], queryFn: api.listSources });
  const { data: sys } = useQuery({ queryKey: ["sysinfo"], queryFn: api.systemInfo });
  const { data: allTasks = [] } = useQuery({ queryKey: ["tasks"], queryFn: api.listTasks });
  const { data: existing } = useQuery({
    queryKey: ["task", id],
    queryFn: () => api.getTask(Number(id)),
    enabled: editing,
  });

  const roots = sys?.dest_roots ?? [];
  const [rootChoice, subdir] = useMemo(() => splitLocalPath(form.local_path, roots), [form.local_path, roots]);
  const isSyncoid = form.task_type === "syncoid";

  useEffect(() => {
    if (existing) setForm(existing);
    else if (sources.length && !form.source_id) setForm(f => ({ ...f, source_id: sources[0].id }));
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [existing, sources]);

  const save = useMutation({
    mutationFn: () => {
      // rsync: local_path must be a configured dest root or beneath one.
      // syncoid: it's a ZFS dataset name.
      if (!isSyncoid) {
        const lp = (form.local_path ?? "").trim();
        const rootMatch = roots.some(r => lp === r || lp.startsWith(r.endsWith("/") ? r : r + "/"));
        if (!rootMatch) {
          throw new Error("Local path must be one of the configured destination roots, or beneath one.");
        }
      }
      const prefix = isSyncoid ? "" : (form.source_snapshot_prefix ?? "").trim();
      // The age only means something with a prefix; a cleared prefix must send
      // the setting fully OFF (the API refuses an age without a prefix, and a
      // hidden input would otherwise still hold its old value).
      const body: Partial<Task> = {
        ...form,
        source_snapshot_prefix: prefix,
        source_snapshot_max_age_hours: prefix ? (form.source_snapshot_max_age_hours ?? null) : null,
        source_snapshot_tz: (form.source_snapshot_tz ?? "").trim() || "UTC",
      };
      return editing ? api.updateTask(Number(id), body) : api.createTask(body);
    },
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["tasks"] });
      nav("/tasks");
    },
  });

  const set = <K extends keyof Task>(k: K, v: Task[K]) => setForm(f => ({ ...f, [k]: v }));

  const setLocalParts = (root: string, sub: string) => {
    const clean = sub.replace(/^\/+/, "");
    set("local_path", clean ? `${root.replace(/\/+$/, "")}/${clean}` : root);
  };

  return (
    <form
      className="space-y-6"
      onSubmit={e => { e.preventDefault(); save.mutate(); }}
    >
      <div className="flex flex-wrap items-center justify-between gap-3">
        <h1 className="text-xl font-semibold">{editing ? "edit" : "add"} task</h1>
        <div className="flex gap-2">
          <button type="button" className="btn-ghost" onClick={() => nav("/tasks")}>cancel</button>
          <button type="submit" className="btn-primary" disabled={save.isPending}>{save.isPending ? "saving…" : "save"}</button>
        </div>
      </div>
      {save.error && <div className="bg-danger/20 border border-danger text-danger px-3 py-2 rounded text-sm">{String((save.error as Error).message)}</div>}

      <div className="grid grid-cols-1 md:grid-cols-2 gap-6">
        <Section title="source">
          <Field label="type">
            <select value={form.task_type ?? "rsync"} onChange={e => set("task_type", e.target.value)}>
              <option value="rsync">rsync (files)</option>
              <option value="syncoid">syncoid (ZFS replication)</option>
            </select>
          </Field>
          <Field label="name">
            <input value={form.name ?? ""} onChange={e => set("name", e.target.value)} required />
          </Field>
          <Field label="source host">
            <select value={form.source_id ?? 0} onChange={e => set("source_id", Number(e.target.value))} required>
              <option value={0} disabled>choose…</option>
              {sources.map(s => <option key={s.id} value={s.id}>{s.name} ({s.user}@{s.host})</option>)}
            </select>
          </Field>
          <Field label={isSyncoid ? "remote dataset" : "remote path"}>
            <input value={form.remote_path ?? ""} onChange={e => set("remote_path", e.target.value)} required placeholder={isSyncoid ? "pool0/docker/eel" : "/mnt/pool0/dataset"} />
          </Field>
          {isSyncoid ? (
            <Field label="local dataset">
              <input value={form.local_path ?? ""} onChange={e => set("local_path", e.target.value)} required placeholder="cache/docker_remote/eel" />
              <div className="text-xs text-muted mt-1">local ZFS dataset name (no <span className="font-mono">/mnt</span>, no leading slash). <span className="font-mono">zfs receive</span> creates it.</div>
            </Field>
          ) : (
            <Field label="local path">
              {/* Stacks on a phone: at 375px a 3-across select / "/" / input
                  squeezes the dest-root select to a few unreadable characters. */}
              <div className="grid grid-cols-1 sm:grid-cols-[minmax(0,1fr)_auto_minmax(0,2fr)] gap-2 items-center">
                <select value={rootChoice} onChange={e => setLocalParts(e.target.value, subdir)}>
                  {roots.map(r => <option key={r} value={r}>{r}</option>)}
                </select>
                <span className="text-muted hidden sm:inline">/</span>
                <input
                  value={subdir}
                  onChange={e => setLocalParts(rootChoice, e.target.value)}
                  placeholder="subdir/path (optional)"
                />
              </div>
              <div className="text-xs text-muted mt-1">resolves to: <span className="font-mono">{form.local_path || "—"}</span></div>
            </Field>
          )}
          <Field label="description">
            <textarea rows={2} value={form.description ?? ""} onChange={e => set("description", e.target.value)} />
          </Field>
        </Section>

        <Section title="schedule">
          <Field label={`cron (${sys?.tz ?? "UTC"})`}>
            <input value={form.cron ?? ""} onChange={e => set("cron", e.target.value)} required placeholder="m h dom mon dow" />
            {(() => {
              const d = describeCron(form.cron);
              return (
                <div className={`text-sm mt-1.5 ${d.ok ? "text-accent-hover" : "text-danger"}`}>
                  {d.text ? `${d.text} (${sys?.tz ?? "UTC"})` : ""}
                </div>
              );
            })()}
            <div className="text-xs text-muted mt-1 flex gap-2 flex-wrap items-center">
              <button type="button" className="btn-ghost !px-2 !py-1 !text-xs" onClick={() => set("cron", nextHourlyCron(allTasks))}>next free hourly</button>
              <button type="button" className="btn-ghost !px-2 !py-1 !text-xs" onClick={() => set("cron", nextDailyCron(allTasks))}>next free daily</button>
              <span className="text-muted">5-field cron. Suggestions pick a minute/hour no other enabled task uses.</span>
            </div>
          </Field>
          <Checkbox label="enabled" checked={!!form.enabled} onChange={v => set("enabled", v)} />
        </Section>

        <Section title={isSyncoid ? "syncoid options" : "rsync options"}>
          {isSyncoid && <>
            <Checkbox label="recursive (--recursive)" checked={!!form.syncoid_recursive} onChange={v => set("syncoid_recursive", v)} />
            <Checkbox label="no sync snapshot (--no-sync-snap)" checked={!!form.syncoid_no_sync_snap} onChange={v => set("syncoid_no_sync_snap", v)} />
            <Checkbox
              label="replicate from scratch (--force-delete) — destroys & recreates the target"
              checked={!!form.syncoid_force_full}
              onChange={v => set("syncoid_force_full", v)}
            />
            {form.syncoid_force_full && (
              <p style={{ color: "#f59e0b", fontSize: "0.8rem", margin: "0.25rem 0 0.5rem 1.6rem", display: "flex", alignItems: "flex-start", gap: "0.4em" }}>
                {/* Inline with the sentence, not a control: no 44px target. The
                    icon is sized in em so it tracks the 0.8rem text, and nudged
                    down a hair so its optical centre sits on the first line's
                    x-height rather than riding above the cap line. */}
                <WarningIcon style={{ width: "1.15em", height: "1.15em", flexShrink: 0, marginTop: "0.08em" }} />
                <span>
                  Destroys the existing target dataset and does a full initial send. Use when the
                  replica is out of sync (“no snapshots matching”). Turn back off once it’s tracking.
                </span>
              </p>
            )}
            <Field label="compression (--compress)">
              <select value={form.syncoid_compress ?? ""} onChange={e => set("syncoid_compress", e.target.value)}>
                <option value="">default</option>
                <option value="none">none</option>
                <option value="lz4">lz4</option>
                <option value="zstd-fast">zstd-fast</option>
                <option value="gzip">gzip</option>
              </select>
            </Field>
            <Field label="prune: keep N newest hourly snaps on dest (blank = no prune)">
              <input type="number" value={form.prune_keep_hourly ?? ""} onChange={e => set("prune_keep_hourly", e.target.value ? Number(e.target.value) : null)} placeholder="e.g. 24" />
            </Field>
            <RetentionFields form={form} set={set} taskId={editing ? Number(id) : null} />
            <Field label="extra syncoid args (raw)">
              <input value={form.syncoid_extra_args ?? ""} onChange={e => set("syncoid_extra_args", e.target.value)} placeholder="--no-privilege-elevation --mbuffer-size=128M" />
            </Field>
          </>}
          {!isSyncoid && <>
          <Checkbox label="archive (-a)" checked={!!form.archive} onChange={v => set("archive", v)} />
          {!form.archive && <>
            <Checkbox label="recursive (-r)" checked={!!form.recursive} onChange={v => set("recursive", v)} />
            <Checkbox label="times (-t)" checked={!!form.times} onChange={v => set("times", v)} />
            <Checkbox label="preserve permissions (-p)" checked={!!form.preserve_permissions} onChange={v => set("preserve_permissions", v)} />
          </>}
          <Checkbox label="compress (-z)" checked={!!form.compress} onChange={v => set("compress", v)} />
          <Checkbox label="preserve xattrs (-X)" checked={!!form.preserve_xattrs} onChange={v => set("preserve_xattrs", v)} />
          <Checkbox label="delete extraneous on destination (--delete)" checked={!!form.delete} onChange={v => set("delete", v)} />
          <Checkbox label="quiet (-q)" checked={!!form.quiet} onChange={v => set("quiet", v)} />
          <Checkbox label="delay updates (--delay-updates)" checked={!!form.delay_updates} onChange={v => set("delay_updates", v)} />
          <Checkbox label="use sudo on remote (read root-owned files)" checked={!!form.use_sudo} onChange={v => set("use_sudo", v)} />
          <Field label="bandwidth limit (KB/s)">
            <input type="number" value={form.bwlimit_kbps ?? ""} onChange={e => set("bwlimit_kbps", e.target.value ? Number(e.target.value) : null)} />
          </Field>
          <Field label="exclude patterns (one per line)">
            <textarea rows={3} value={form.exclude_patterns ?? ""} onChange={e => set("exclude_patterns", e.target.value)} />
          </Field>
          <Field label="auxiliary args (raw)">
            <input value={form.aux_args ?? ""} onChange={e => set("aux_args", e.target.value)} placeholder="--rsync-path='sudo /usr/bin/rsync'" />
          </Field>
          <Field label="source snapshot prefix (blank = copy the live folder)">
            <input aria-label="source snapshot prefix" value={form.source_snapshot_prefix ?? ""} onChange={e => set("source_snapshot_prefix", e.target.value)} placeholder="auto-" />
          </Field>
          {!!form.source_snapshot_prefix && <>
            <Field label="maximum snapshot age (hours)">
              <input aria-label="source snapshot max age hours" type="number" min={1} value={form.source_snapshot_max_age_hours ?? ""} onChange={e => set("source_snapshot_max_age_hours", e.target.value ? Number(e.target.value) : null)} placeholder="e.g. 26" />
            </Field>
            <Field label="time zone of the snapshot names">
              <input aria-label="source snapshot time zone" value={form.source_snapshot_tz ?? ""} onChange={e => set("source_snapshot_tz", e.target.value)} placeholder="UTC" />
            </Field>
            <div className="text-xs text-muted" data-testid="source-snapshot-hint">
              The remote path is the dataset root: it must end in "/" (for example /mnt/pool0/gitea/), must not contain "/./" and must not start with ":". Each run copies from the newest source ZFS snapshot named {form.source_snapshot_prefix}YYYY-MM-DD_HH-MM, reading that name in the time zone above (an IANA name such as America/Denver). It fails, and never falls back to the live folder, if there is none, the listing fails, or the newest is older than the maximum. Only the options of the Gitea task are allowed: archive, recursive, times, delete, preserve xattrs, sudo and the bandwidth limit (archive or recursive must be on; compress, quiet, preserve permissions and delay updates must be off), no exclude patterns, and auxiliary args that are only --info= tokens of stats, progress or name words (such as --info=progress2). Until a run has copied a snapshot the task is stale, and it is stale again when the snapshot of its last successful run is older than the maximum.
            </div>
          </>}
          </>}
        </Section>

        <Section title="notifications">
          {sys?.matrix_enabled ? (
            <>
              <Checkbox label="send Matrix message on failure" checked={!!form.notify_matrix} onChange={v => set("notify_matrix", v)} />
              <Checkbox label="…also on success" checked={!!form.notify_matrix_on_success} onChange={v => set("notify_matrix_on_success", v)} disabled={!form.notify_matrix} />
            </>
          ) : <div className="text-xs text-muted">Matrix not configured in env.</div>}

          {sys?.kuma_enabled ? (
            <>
              <Checkbox label="create Uptime Kuma push monitor for this task" checked={!!form.kuma_enabled} onChange={v => set("kuma_enabled", v)} />
              <div className="text-xs text-muted">When enabled, pullbackup creates/updates a Kuma push monitor named <code>pullback: {form.name || "<task>"}</code>. Heartbeat interval tracks the cron schedule. The <code>pullback</code> prefix is the current backend value and changes when the backend rename ships.</div>
            </>
          ) : <div className="text-xs text-muted">Uptime Kuma not configured in env.</div>}
        </Section>
      </div>
    </form>
  );
}

function Section({ title, children }: { title: string; children: React.ReactNode }) {
  return (
    <div className="bg-panel border border-border rounded p-4 space-y-3">
      <h2 className="text-sm font-semibold text-muted uppercase tracking-wider">{title}</h2>
      {children}
    </div>
  );
}

const RETENTION_KEYS = ["keep_daily", "keep_weekly", "keep_monthly"] as const;

/**
 * Name-agnostic destination retention. The counts keep the newest snapshot of
 * each of the last N days/weeks/months that have one, whatever the snapshot is
 * called; blank on all three = off. Preview is read-only: the server lists
 * snapshots and returns what it WOULD keep and destroy; nothing is destroyed.
 */
function RetentionFields({ form, set, taskId }: {
  form: Partial<Task>;
  set: <K extends keyof Task>(k: K, v: Task[K]) => void;
  taskId: number | null;
}) {
  const preview = useMutation({
    mutationFn: () => api.previewRetention(taskId as number, {
      keep_daily: form.keep_daily ?? null,
      keep_weekly: form.keep_weekly ?? null,
      keep_monthly: form.keep_monthly ?? null,
    }),
  });
  const labels = { keep_daily: "keep daily", keep_weekly: "keep weekly", keep_monthly: "keep monthly" };
  return (
    <div className="space-y-2" data-testid="retention">
      <div className="grid grid-cols-3 gap-2">
        {RETENTION_KEYS.map(k => (
          <Field key={k} label={labels[k]}>
            <input type="number" min={0} aria-label={labels[k]} value={form[k] ?? ""}
              onChange={e => set(k, e.target.value === "" ? null : Number(e.target.value))} placeholder="blank" />
          </Field>
        ))}
      </div>
      <div className="text-xs text-muted">
        Keeps the newest snapshot of each of the last N days, ISO weeks and months that have one, whatever the
        snapshot is called. Never mirrors source deletions. Blank on all three = off.
      </div>
      {taskId === null
        ? <div className="text-xs text-muted">Save the task to preview what retention would remove.</div>
        : <button type="button" className="btn-ghost" disabled={preview.isPending} onClick={() => preview.mutate()}>
            {preview.isPending ? "previewing…" : "preview retention"}
          </button>}
      {preview.error && <div className="text-danger text-sm">{String((preview.error as Error).message)}</div>}
      {preview.data && (
        <div className="text-xs space-y-2" data-testid="retention-preview">
          {!preview.data.source_listing && <div className="text-muted">source listing unavailable: only the rules and the newest snapshot protect</div>}
          {preview.data.datasets.map(d => (
            <div key={d.dataset}>
              <div className="font-mono">{d.dataset}</div>
              {d.skipped
                ? <div>skipped: {d.skipped}</div>
                : <>
                    <div>kept {d.kept.length}, would destroy {d.candidates.length}</div>
                    <ul>{d.kept.map(k => <li key={k.name} className="font-mono">keep {k.name} ({k.reasons.join(", ")})</li>)}</ul>
                    <ul>{d.candidates.map(c => <li key={c} className="font-mono">destroy {c}</li>)}</ul>
                  </>}
            </div>
          ))}
        </div>
      )}
    </div>
  );
}

function Field({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <label className="block">
      <div className="text-sm mb-1">{label}</div>
      {children}
    </label>
  );
}

function Checkbox({ label, checked, onChange, disabled }: { label: string; checked: boolean; onChange: (v: boolean) => void; disabled?: boolean }) {
  return (
    <label className={`flex items-center gap-2 text-sm ${disabled ? "opacity-50" : ""}`}>
      <input type="checkbox" checked={checked} disabled={disabled} onChange={e => onChange(e.target.checked)} className="accent-accent w-4 h-4" />
      {label}
    </label>
  );
}
