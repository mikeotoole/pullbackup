/**
 * @vitest-environment jsdom
 *
 * A task held by the quiet window (server: services/quiet_window.py) must say
 * so, with the end time, and must NOT look like a fault: it is not painted as
 * an error, and the ordinary queued/retry wording is not used for it.
 */
import { afterEach, describe, expect, it } from "vitest";
import { createElement, act } from "react";
import { createRoot } from "react-dom/client";

import { DueMarker, dueView } from "../components/DueMarker";
import { WAIT_REASON_LABELS } from "../components/TaskInsights";

const UNTIL = "2026-12-08T08:00:00Z";
const task = (o = {}) => ({
  id: 7, name: "eel", task_type: "rsync", source_id: 1, remote_path: "/r", local_path: "/l",
  cron: "0 * * * *", enabled: true, queued: true, due_status: "due", wait_reason: "quiet_window",
  quiet_window_until: UNTIL, due_attempts: 0, retry_at: null, ...o,
});

let roots = [];
let hosts = [];
afterEach(() => {
  for (const r of roots) act(() => r.unmount());
  for (const h of hosts) h.remove();
  roots = []; hosts = [];
});

function render(t) {
  const host = document.createElement("div");
  document.body.appendChild(host);
  const root = createRoot(host);
  roots.push(root); hosts.push(host);
  act(() => { root.render(createElement(DueMarker, { task: t })); });
  return host.querySelector("[data-due-state]");
}

describe("quiet window marker", () => {
  it.each(["due", "retry"])("a %s row held by the window says so and when it ends", (status) => {
    const view = dueView(task({ due_status: status, due_attempts: status === "retry" ? 1 : 0 }));
    expect(view.kind).toBe("quiet");
    expect(view.text).toMatch(/^waiting · quiet window until \d/);
    expect(view.title).toContain(UNTIL);
    expect(view.title).toMatch(/spends no retry/);
  });

  it("without an end time it still names the window", () => {
    expect(dueView(task({ quiet_window_until: null })).text).toBe("waiting · quiet window");
    expect(dueView(task({ quiet_window_until: undefined })).text).toBe("waiting · quiet window");
  });

  it("renders as a calm marker, not an error", () => {
    const el = render(task());
    expect(el.getAttribute("data-due-state")).toBe("quiet");
    expect(el.className).not.toMatch(/danger/);
    expect(el.textContent).toMatch(/quiet window until/);
  });

  it("is only for rows that are actually held: other reasons and states are unchanged", () => {
    expect(dueView(task({ wait_reason: "source_busy" })).kind).toBe("queued");
    expect(dueView(task({ wait_reason: null })).text).toBe("queued · starting");
    expect(dueView(task({ due_status: "exhausted" })).kind).toBe("exhausted");
    expect(dueView(task({ due_status: "blocked" })).kind).toBe("blocked");
    expect(dueView(task({ due_status: "dispatched" }))).toBeNull();
    expect(dueView(task({ due_status: null }))).toBeNull();
  });

  it("the queue-blocker label table knows the reason", () => {
    expect(WAIT_REASON_LABELS.quiet_window).toBe("quiet window");
  });
});
