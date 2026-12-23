/**
 * @vitest-environment jsdom
 *
 * Source-snapshot setting (rsync tasks): the form exposes it, only rsync tasks
 * get it, a saved value round-trips into the form, clearing the prefix saves a
 * fully-off payload, and a run from a snapshot names the snapshot in Run Detail
 * and in Run History. (The run LOG's provenance line is written by the runner and
 * asserted in tests/test_source_snapshot.py; the log text is not rendered here.)
 */
import { afterEach, describe, expect, it, vi } from "vitest";
import { createElement } from "react";
import { createRoot } from "react-dom/client";
import { act } from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";

import { TaskForm } from "../pages/TaskForm";
import { RunDetail } from "../pages/RunDetail";
import { RunHistory } from "../pages/RunHistory";
import { api } from "../lib/api";
import fixture from "./fixtures/task-insights.json";

const SOURCE = { id: 1, name: "tang", user: "root", host: "tang.lan", port: 22, ssh_key_path: "/k", task_count: 1, description: "" };
const rsyncTask = () => JSON.parse(JSON.stringify(fixture.tasks.find((t) => t.task_type === "rsync")));

let roots = [];
let hosts = [];
Element.prototype.scrollIntoView = () => {};
function mount(path) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const host = document.createElement("div");
  document.body.appendChild(host);
  const root = createRoot(host);
  roots.push(root); hosts.push(host);
  act(() => {
    root.render(createElement(QueryClientProvider, { client: qc },
      createElement(MemoryRouter, { initialEntries: [path] },
        createElement(Routes, null,
          createElement(Route, { path: "/tasks/new", element: createElement(TaskForm) }),
          createElement(Route, { path: "/tasks/:id/edit", element: createElement(TaskForm) }),
          createElement(Route, { path: "/runs/:id", element: createElement(RunDetail) }),
          createElement(Route, { path: "/tasks/:id/runs", element: createElement(RunHistory) })))));
  });
  return host;
}
afterEach(() => {
  act(() => { for (const r of roots) r.unmount(); });
  for (const h of hosts) h.remove();
  roots = []; hosts = [];
  vi.restoreAllMocks();
  delete globalThis.EventSource;
});

const flush = () => act(async () => { await new Promise((r) => setTimeout(r, 20)); });
const field = (host, label) => host.querySelector(`input[aria-label="${label}"]`);
function type(el, value) {
  const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set;
  act(() => { setter.call(el, value); el.dispatchEvent(new Event("input", { bubbles: true })); });
}
function stubApi(task) {
  vi.spyOn(api, "listSources").mockResolvedValue([SOURCE]);
  vi.spyOn(api, "systemInfo").mockResolvedValue({ dest_roots: ["/data"], kuma_url: "" });
  vi.spyOn(api, "listTasks").mockResolvedValue([]);
  vi.spyOn(api, "getTask").mockResolvedValue(task);
}

describe("source snapshot setting", () => {
  it("is off by default and reveals the max age only once a prefix is typed", async () => {
    stubApi(rsyncTask());
    const host = mount("/tasks/new");
    await flush();
    expect(field(host, "source snapshot prefix").value).toBe("");
    expect(field(host, "source snapshot max age hours")).toBeNull();
    type(field(host, "source snapshot prefix"), "auto-");
    expect(field(host, "source snapshot prefix").value).toBe("auto-");
    type(field(host, "source snapshot max age hours"), "26");
    expect(field(host, "source snapshot max age hours").value).toBe("26");
    expect(host.querySelector('[data-testid="source-snapshot-hint"]').textContent).toContain("never falls back to the live folder");
    expect(host.querySelector('[data-testid="source-snapshot-hint"]').textContent).toContain("dataset root");
    expect(host.querySelector('[data-testid="source-snapshot-hint"]').textContent).toContain("--info=");
    expect(field(host, "source snapshot time zone").value).toBe("UTC");
  });

  it("saves the time zone, defaulting a blank one to UTC", async () => {
    const t = rsyncTask();
    t.local_path = "/data/backup";
    stubApi(t);
    const update = vi.spyOn(api, "updateTask").mockResolvedValue(t);
    const host = mount("/tasks/1/edit");
    await flush();
    type(field(host, "source snapshot prefix"), "auto-");
    type(field(host, "source snapshot max age hours"), "26");
    type(field(host, "source snapshot time zone"), "America/Denver");
    act(() => { host.querySelector("form").requestSubmit(); });
    await flush();
    expect(update.mock.calls[0][1]).toMatchObject({ source_snapshot_tz: "America/Denver" });
  });

  it("a blank time zone is saved as UTC", async () => {
    const t = rsyncTask();
    t.local_path = "/data/backup";
    t.source_snapshot_prefix = "auto-";
    t.source_snapshot_max_age_hours = 30;
    t.source_snapshot_tz = "America/Denver";
    stubApi(t);
    const update = vi.spyOn(api, "updateTask").mockResolvedValue(t);
    const host = mount("/tasks/1/edit");
    await flush();
    expect(field(host, "source snapshot time zone").value).toBe("America/Denver");
    type(field(host, "source snapshot time zone"), "  ");
    act(() => { host.querySelector("form").requestSubmit(); });
    await flush();
    expect(update.mock.calls[0][1]).toMatchObject({ source_snapshot_tz: "UTC" });
  });

  it("loads a saved setting into the edit form", async () => {
    const t = rsyncTask();
    t.source_snapshot_prefix = "auto-";
    t.source_snapshot_max_age_hours = 30;
    stubApi(t);
    const host = mount("/tasks/1/edit");
    await flush();
    expect(field(host, "source snapshot prefix").value).toBe("auto-");
    expect(field(host, "source snapshot max age hours").value).toBe("30");
  });

  it("is not offered for a syncoid task", async () => {
    stubApi(JSON.parse(JSON.stringify(fixture.tasks.find((t) => t.task_type === "syncoid"))));
    const host = mount("/tasks/1/edit");
    await flush();
    expect(field(host, "source snapshot prefix")).toBeNull();
  });

  it("clearing the prefix saves a fully-off payload (no orphaned max age)", async () => {
    const t = rsyncTask();
    t.local_path = "/data/backup";
    t.source_snapshot_prefix = "auto-";
    t.source_snapshot_max_age_hours = 30;
    stubApi(t);
    const update = vi.spyOn(api, "updateTask").mockResolvedValue(t);
    const host = mount("/tasks/1/edit");
    await flush();
    type(field(host, "source snapshot prefix"), "");
    expect(field(host, "source snapshot max age hours")).toBeNull(); // hidden...
    act(() => { host.querySelector("form").requestSubmit(); });
    await flush();
    expect(update).toHaveBeenCalledTimes(1);
    const body = update.mock.calls[0][1];
    expect(body.source_snapshot_prefix).toBe("");
    expect(body.source_snapshot_max_age_hours).toBeNull(); // ...but not still sent
  });

  it("a blank-looking prefix (spaces) is also saved as off", async () => {
    const t = rsyncTask();
    t.local_path = "/data/backup";
    t.source_snapshot_prefix = "auto-";
    t.source_snapshot_max_age_hours = 30;
    stubApi(t);
    const update = vi.spyOn(api, "updateTask").mockResolvedValue(t);
    const host = mount("/tasks/1/edit");
    await flush();
    type(field(host, "source snapshot prefix"), "   ");
    act(() => { host.querySelector("form").requestSubmit(); });
    await flush();
    expect(update.mock.calls[0][1]).toMatchObject({ source_snapshot_prefix: "", source_snapshot_max_age_hours: null });
  });

  it("a set prefix and age are saved as typed", async () => {
    const t = rsyncTask();
    t.local_path = "/data/backup";
    stubApi(t);
    const update = vi.spyOn(api, "updateTask").mockResolvedValue(t);
    const host = mount("/tasks/1/edit");
    await flush();
    type(field(host, "source snapshot prefix"), "auto-");
    type(field(host, "source snapshot max age hours"), "26");
    act(() => { host.querySelector("form").requestSubmit(); });
    await flush();
    expect(update.mock.calls[0][1]).toMatchObject({ source_snapshot_prefix: "auto-", source_snapshot_max_age_hours: 26 });
  });

  it("switching a task with a saved snapshot setting to syncoid saves it off", async () => {
    const t = rsyncTask();
    t.local_path = "/data/backup";
    t.source_snapshot_prefix = "auto-";
    t.source_snapshot_max_age_hours = 30;
    stubApi(t);
    const update = vi.spyOn(api, "updateTask").mockResolvedValue(t);
    const host = mount("/tasks/1/edit");
    await flush();
    const select = host.querySelector("select");
    act(() => {
      Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, "value").set.call(select, "syncoid");
      select.dispatchEvent(new Event("change", { bubbles: true }));
    });
    expect(field(host, "source snapshot prefix")).toBeNull();
    act(() => { host.querySelector("form").requestSubmit(); });
    await flush();
    expect(update.mock.calls[0][1]).toMatchObject({ task_type: "syncoid", source_snapshot_prefix: "", source_snapshot_max_age_hours: null });
  });

  it("run detail names the snapshot a run copied from", async () => {
    globalThis.EventSource = class { addEventListener() {} close() {} };
    const run = { id: 9, task_id: 1, state: "success", started_at: "2026-12-22T02:00:00", finished_at: "2026-12-22T02:30:00", exit_code: 0, bytes_transferred: 1, files_transferred: 1, error_message: "", log_filename: "x.log", source_snapshot: "auto-2026-12-22_00-00", source_snapshot_at: "2026-12-22T00:00:00" };
    vi.spyOn(api, "getRun").mockResolvedValue(run);
    const host = mount("/runs/9");
    await flush();
    const el = host.querySelector('[data-run-snapshot="auto-2026-12-22_00-00"]');
    expect(el.textContent).toContain("auto-2026-12-22_00-00");
    expect(el.textContent).toContain("data as of 2026-12-22T00:00:00 UTC, not the finish time");
    expect(host.querySelector("[data-data-as-of]")).not.toBeNull();
  });

  it.each(["failed", "cancelled", "running", "pending"])("a %s run shows the selected snapshot but makes no 'data as of' claim", async (state) => {
    globalThis.EventSource = class { addEventListener() {} close() {} };
    const run = { id: 9, task_id: 1, state, started_at: "2026-12-22T02:00:00", finished_at: null, exit_code: 1, bytes_transferred: 0, files_transferred: 0, error_message: "x", log_filename: "x.log", source_snapshot: "auto-2026-12-22_00-00", source_snapshot_at: "2026-12-22T00:00:00" };
    vi.spyOn(api, "getRun").mockResolvedValue(run);
    const host = mount("/runs/9");
    await flush();
    const el = host.querySelector('[data-run-snapshot="auto-2026-12-22_00-00"]');
    expect(el.textContent).toContain("auto-2026-12-22_00-00");
    expect(host.textContent).not.toContain("data as of");
    expect(host.querySelector("[data-data-as-of]")).toBeNull();
  });

  it("the last-success marker says when it is a snapshot time", async () => {
    const { LastSuccess } = await import("../components/DueMarker");
    const host = document.createElement("div");
    document.body.appendChild(host);
    const root = createRoot(host);
    roots.push(root); hosts.push(host);
    const t = { ...rsyncTask(), last_success_at: "2026-12-22T00:00:00Z", last_success_is_snapshot: true };
    act(() => { root.render(createElement(LastSuccess, { task: t })); });
    expect(host.querySelector("[data-last-success-as-of]").getAttribute("data-last-success-as-of")).toBe("snapshot");
    expect(host.querySelector("[data-last-success]").getAttribute("title")).toContain("data as of");
    act(() => { root.render(createElement(LastSuccess, { task: { ...t, last_success_is_snapshot: false } })); });
    expect(host.querySelector("[data-last-success]").getAttribute("title")).toContain("finish time");
  });

  it("run history names the snapshot per run and only for runs that used one", async () => {
    const base = { task_id: 1, state: "success", started_at: "2026-12-22T02:00:00", finished_at: "2026-12-22T02:30:00", exit_code: 0, bytes_transferred: 1, files_transferred: 1, error_message: "", log_filename: "x.log" };
    vi.spyOn(api, "listRuns").mockResolvedValue([
      { ...base, id: 9, source_snapshot: "auto-2026-12-22_00-00", source_snapshot_at: "2026-12-22T00:00:00" },
      { ...base, id: 8, source_snapshot: "", source_snapshot_at: null },
    ]);
    vi.spyOn(api, "listTasks").mockResolvedValue([rsyncTask()]);
    const host = mount("/tasks/1/runs");
    await flush();
    const shown = [...host.querySelectorAll("[data-run-snapshot]")].map((e) => e.getAttribute("data-run-snapshot"));
    expect(shown.length).toBeGreaterThan(0);
    expect(new Set(shown)).toEqual(new Set(["auto-2026-12-22_00-00"]));
    expect(host.textContent).toContain("auto-2026-12-22_00-00");
  });

  it("run detail shows no snapshot line for a live-folder run", async () => {
    globalThis.EventSource = class { addEventListener() {} close() {} };
    vi.spyOn(api, "getRun").mockResolvedValue({ id: 9, task_id: 1, state: "success", started_at: "2026-12-22T02:00:00", finished_at: "2026-12-22T02:30:00", exit_code: 0, bytes_transferred: 1, files_transferred: 1, error_message: "", log_filename: "x.log", source_snapshot: "", source_snapshot_at: null });
    const host = mount("/runs/9");
    await flush();
    expect(host.querySelector("[data-run-snapshot]")).toBeNull();
  });
});
