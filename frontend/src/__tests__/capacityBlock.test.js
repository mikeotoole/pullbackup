/**
 * @vitest-environment jsdom
 *
 * A receiver blocked on destination capacity must read as BLOCKED with its
 * cause and owner (never as a plain queue wait, never as healthy), in both
 * layouts, while the server keeps the debt (services/capacity.py).
 */
import { afterEach, describe, expect, it } from "vitest";
import { createElement } from "react";
import { createRoot } from "react-dom/client";
import { act } from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";

import { TasksList } from "../pages/TasksList";
import { dueView } from "../components/DueMarker";
import { freshnessView } from "../components/FreshnessMarker";

const SOURCE = { id: 1, name: "tang", user: "root", host: "tang.lan", port: 22, ssh_key_path: "/k", task_count: 1, description: "" };

const block = (o = {}) => ({
  dataset: "cache/docker_remote/a", reason: "insufficient_capacity", limiting_dataset: "cache/docker_remote",
  available_bytes: 1000, required_bytes: 10737418240, opened_at: "2026-12-07T01:00:00Z",
  checked_at: "2026-12-07T01:00:00Z", next_check_at: "2026-12-07T01:05:00Z", failures: 1, ...o,
});
const fresh = (state, reason, o = {}) => ({
  state, reason, kuma_status: state === "stale" ? "down" : null, occurrence_at: null, deadline_at: null,
  last_success_run_id: 3, last_success_started_at: null, last_success_at: "2026-12-06T01:00:00Z", cause: null, ...o,
});
const task = (o = {}) => ({
  id: 7, name: "eel", task_type: "syncoid", source_id: 1, remote_path: "pool/eel", local_path: "cache/docker_remote/a",
  cron: "0 * * * *", enabled: true, next_run: null, last_run_at: null, last_run_id: null, last_run_state: null,
  missed_schedule: false, kuma_monitor_id: null, queued: true, due_status: "due", wait_reason: "destination_capacity",
  retry_at: null, due_at: "2026-12-07T01:00:00Z", due_attempts: 0, due_error: null,
  last_success_at: "2026-12-06T01:00:00Z", capacity: block(), freshness: fresh("stale", "destination_capacity", { cause: "cache/docker_remote" }), ...o,
});

let roots = [];
let hosts = [];
function mount(tasks) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false, enabled: false } } });
  qc.setQueryData(["tasks"], tasks);
  qc.setQueryData(["sources"], [SOURCE]);
  qc.setQueryData(["sysinfo"], { kuma_url: "" });
  const host = document.createElement("div");
  document.body.appendChild(host);
  const root = createRoot(host);
  roots.push(root); hosts.push(host);
  act(() => { root.render(createElement(QueryClientProvider, { client: qc }, createElement(MemoryRouter, null, createElement(TasksList)))); });
  return host;
}
afterEach(() => {
  act(() => { for (const r of roots) r.unmount(); });
  for (const h of hosts) h.remove();
  roots = []; hosts = [];
});

describe("capacity-blocked receiver", () => {
  it("shows a distinct blocked marker with the owning dataset, in both layouts", () => {
    const host = mount([task()]);
    const m = [...host.querySelectorAll('[data-due-state="capacity"]')];
    expect(m.length).toBe(2); // desktop row + phone card
    for (const el of m) {
      expect(el.textContent).toMatch(/blocked/i);
      expect(el.textContent).toMatch(/destination full/i);
      expect(el.textContent).not.toMatch(/queued/i);
      expect(el.getAttribute("title")).toContain("cache/docker_remote");
      expect(el.className).toContain("text-danger");
    }
  });

  it("names the probe failure rather than claiming the disk is full", () => {
    const view = dueView(task({ capacity: block({ reason: "probe_timeout" }) }));
    expect(view.kind).toBe("capacity");
    expect(view.title).toMatch(/timed out/i);
    expect(view.title).not.toMatch(/not enough free space/i);
  });

  it("shows the stale freshness with the common cause", () => {
    const v = freshnessView(task());
    expect(v.kind).toBe("stale");
    expect(v.title).toContain("insufficient capacity");
    expect(v.title).toContain("cache/docker_remote");
  });

  it("an ordinary busy wait still reads as queued, not blocked", () => {
    const v = dueView(task({ wait_reason: "destination_busy", capacity: null }));
    expect(v.kind).toBe("queued");
    expect(v.text).toMatch(/destination busy/);
  });

  it("a task with no due row renders nothing extra", () => {
    expect(dueView(task({ due_status: null, wait_reason: null, capacity: null }))).toBeNull();
  });
});
