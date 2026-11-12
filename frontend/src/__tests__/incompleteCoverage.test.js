/**
 * @vitest-environment jsdom
 *
 * An evidenced incomplete rsync (exit 24, vanished files only) is held debt:
 * it must read as INCOMPLETE on the row, never as a healthy/fresh backup, and
 * an ordinary exhausted row must keep its old wording.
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

const SOURCE = {
  id: 1, name: "tang", user: "root", host: "tang.lan", port: 22,
  ssh_key_path: "/k", task_count: 1, description: "",
};

const task = (o = {}) => ({
  id: 7, name: "photos", task_type: "rsync", source_id: 1,
  remote_path: "/srv/photos", local_path: "/data/photos", cron: "0 3 * * *",
  enabled: true, next_run: null, last_run_at: "2026-11-01T03:00:00Z",
  last_run_id: 42, last_run_state: "failed", missed_schedule: false,
  kuma_monitor_id: null, queued: false, due_status: "exhausted", wait_reason: null,
  retry_at: null, due_at: null, due_attempts: 0,
  due_error: "rsync exited 24: 62 source entries vanished during the transfer; coverage incomplete",
  due_coverage: "incomplete_vanished",
  last_success_at: "2026-10-30T03:30:00Z", ...o,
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
  roots.push(root);
  hosts.push(host);
  act(() => {
    root.render(createElement(QueryClientProvider, { client: qc },
      createElement(MemoryRouter, null, createElement(TasksList))));
  });
  return host;
}

afterEach(() => {
  act(() => { for (const r of roots) r.unmount(); });
  for (const h of hosts) h.remove();
  roots = []; hosts = [];
});

describe("incomplete (vanished files) coverage on the task list", () => {
  it("renders a distinct danger marker, not 'retries exhausted'", () => {
    const host = mount([task()]);
    const marks = [...host.querySelectorAll("[data-due-state]")];
    expect(marks.length).toBeGreaterThan(0);
    for (const m of marks) {
      expect(m.getAttribute("data-due-state")).toBe("incomplete");
      expect(m.textContent).toContain("incomplete");
      expect(m.textContent).not.toContain("retries exhausted");
      expect(m.className).toContain("text-danger");
      expect(m.getAttribute("title")).toContain("62 source entries vanished");
      expect(m.getAttribute("title")).toContain("last complete backup is unchanged");
    }
  });

  it("an ordinary exhausted row keeps its old wording", () => {
    for (const cov of [undefined, null, "", "something_unknown"]) {
      const v = dueView(task({ due_coverage: cov, due_error: "rsync exited 23" }));
      if (cov === "something_unknown") {
        expect(v.kind).toBe("exhausted");
      } else {
        expect(v.kind).toBe("exhausted");
        expect(v.text).toBe("retries exhausted");
      }
    }
  });

  it("coverage never changes non-exhausted states", () => {
    for (const s of ["due", "retry", "blocked"]) {
      expect(dueView(task({ due_status: s })).kind).not.toBe("incomplete");
    }
  });

  it("freshness explains a stale incomplete backup with its own reason", () => {
    const v = freshnessView(task({ freshness: { state: "stale", reason: "coverage_incomplete" } }));
    expect(v.kind).toBe("stale");
    expect(v.title).toContain("source files vanished");
  });
});
