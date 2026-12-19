/**
 * @vitest-environment jsdom
 *
 * Retention fields and the read-only preview on the task form.
 *
 * The task is a real producer shape (fixtures/task-insights.json, written by
 * the backend suite from `GET /api/tasks`); the preview response mirrors
 * `DatasetPlan.as_dict()` which tests/test_snapshot_retention.py asserts
 * field by field. Nothing here can destroy anything: the only call is
 * `api.previewRetention`, and the test asserts that no other api method fires.
 */
import { afterEach, describe, expect, it, vi } from "vitest";
import { createElement } from "react";
import { createRoot } from "react-dom/client";
import { act } from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";

import { TaskForm } from "../pages/TaskForm";
import { api } from "../lib/api";
import fixture from "./fixtures/task-insights.json";

const SOURCE = { id: 1, name: "tang", user: "root", host: "tang.lan", port: 22, ssh_key_path: "/k", task_count: 1, description: "" };
const syncoidTask = () => JSON.parse(JSON.stringify(fixture.tasks.find((t) => t.task_type === "syncoid")));

const PREVIEW = {
  source_listing: true,
  datasets: [
    {
      dataset: "cache/docker_remote/eel",
      skipped: null,
      kept: [
        { name: "auto-2026-12-18", reasons: ["day", "week", "month", "newest"] },
        { name: "autosnap_2026-12-13_daily", reasons: ["week"] },
      ],
      candidates: ["zfs-auto-snap_hourly-2026-12-10-19h00", "auto-2026-12-09"],
    },
    { dataset: "cache/docker_remote/eel/kid", skipped: "resume-token-set", kept: [], candidates: [] },
  ],
};

let roots = [];
let hosts = [];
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
          createElement(Route, { path: "/tasks/:id/edit", element: createElement(TaskForm) })))));
  });
  return host;
}
afterEach(() => {
  act(() => { for (const r of roots) r.unmount(); });
  for (const h of hosts) h.remove();
  roots = []; hosts = [];
  vi.restoreAllMocks();
});

const flush = () => act(async () => { await new Promise((r) => setTimeout(r, 20)); });
const field = (host, label) => host.querySelector(`input[aria-label="${label}"]`);
function type(el, value) {
  const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set;
  act(() => { setter.call(el, value); el.dispatchEvent(new Event("input", { bubbles: true })); });
}
const button = (host, text) => [...host.querySelectorAll("button")].find((b) => b.textContent.includes(text));

function stubApi() {
  vi.spyOn(api, "listSources").mockResolvedValue([SOURCE]);
  vi.spyOn(api, "systemInfo").mockResolvedValue({ dest_roots: ["/data"], kuma_url: "" });
  vi.spyOn(api, "listTasks").mockResolvedValue([]);
  vi.spyOn(api, "getTask").mockResolvedValue(syncoidTask());
}

describe("retention fields and preview", () => {
  it("renders the three number fields for a syncoid task, loaded from the task", async () => {
    stubApi();
    const t = syncoidTask();
    t.keep_daily = 2; t.keep_weekly = 3; t.keep_monthly = 0;
    api.getTask.mockResolvedValue(t);
    const host = mount("/tasks/1/edit");
    await flush();
    expect(field(host, "keep daily").value).toBe("2");
    expect(field(host, "keep weekly").value).toBe("3");
    expect(field(host, "keep monthly").value).toBe("0");
    expect(host.textContent).toContain("Never mirrors source deletions");
  });

  it("sends the typed counts to the preview and renders kept-with-reason and candidates", async () => {
    stubApi();
    const preview = vi.spyOn(api, "previewRetention").mockResolvedValue(PREVIEW);
    const update = vi.spyOn(api, "updateTask");
    const run = vi.spyOn(api, "runTask");
    const host = mount("/tasks/1/edit");
    await flush();
    type(field(host, "keep daily"), "2");
    type(field(host, "keep weekly"), "2");
    type(field(host, "keep monthly"), "");
    act(() => { button(host, "preview retention").click(); });
    await flush();
    expect(preview).toHaveBeenCalledTimes(1);
    expect(preview).toHaveBeenCalledWith(1, { keep_daily: 2, keep_weekly: 2, keep_monthly: null });
    const text = host.querySelector('[data-testid="retention-preview"]').textContent;
    expect(text).toContain("cache/docker_remote/eel");
    expect(text).toContain("kept 2, would destroy 2");
    expect(text).toContain("keep auto-2026-12-18 (day, week, month, newest)");
    expect(text).toContain("keep autosnap_2026-12-13_daily (week)");
    expect(text).toContain("destroy zfs-auto-snap_hourly-2026-12-10-19h00");
    expect(text).toContain("destroy auto-2026-12-09");
    expect(text).toContain("skipped: resume-token-set");
    expect(update).not.toHaveBeenCalled();
    expect(run).not.toHaveBeenCalled();
  });

  it("shows the server's error instead of a preview when listing fails", async () => {
    stubApi();
    vi.spyOn(api, "previewRetention").mockRejectedValue(new Error("502 could not list destination snapshots"));
    const host = mount("/tasks/1/edit");
    await flush();
    act(() => { button(host, "preview retention").click(); });
    await flush();
    expect(host.textContent).toContain("could not list destination snapshots");
    expect(host.querySelector('[data-testid="retention-preview"]')).toBeNull();
  });

  it("offers no preview button before the task is saved", async () => {
    stubApi();
    const host = mount("/tasks/new");
    await flush();
    const sel = host.querySelector("select");
    act(() => {
      const setter = Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, "value").set;
      setter.call(sel, "syncoid");
      sel.dispatchEvent(new Event("change", { bubbles: true }));
    });
    await flush();
    expect(field(host, "keep daily")).not.toBeNull();
    expect(button(host, "preview retention")).toBeUndefined();
    expect(host.textContent).toContain("Save the task to preview");
  });
});
