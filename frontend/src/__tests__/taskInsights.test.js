/**
 * @vitest-environment jsdom
 *
 * Settings warnings, the queued-backup owner and monitoring state, rendered
 * from the REAL producer's output.
 *
 * `fixtures/task-insights.json` is written by the backend suite
 * (tests/test_task_insights.py::test_frontend_fixture_is_the_real_producer_output)
 * from `GET /api/tasks` objects built by the real services over a seeded
 * database, and that backend test goes RED whenever the file stops matching
 * the producer. These tests therefore never hand the UI a shape the server
 * cannot emit (worker rule 10b), and every code/kind/state the server can
 * produce is taken from the fixture's `vocabulary`, not from this file.
 *
 * What this suite does NOT prove: that a human finds the wording clear. The
 * real-browser desktop/mobile pass is recorded separately in the card handback.
 */
import { afterEach, describe, expect, it } from "vitest";
import { createElement } from "react";
import { createRoot } from "react-dom/client";
import { act } from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";

import { TasksList } from "../pages/TasksList";
import {
  ADVISORY_LABELS, BLOCKER_KIND_LABELS, MONITOR_STATE_LABELS, WAIT_REASON_LABELS,
  advisoryViews, blockerView, monitoringView, fmtDuration,
} from "../components/TaskInsights";
import fixture from "./fixtures/task-insights.json";

const SOURCE = { id: 1, name: "tang", user: "root", host: "tang.lan", port: 22, ssh_key_path: "/k", task_count: 1, description: "" };
const clone = (o) => JSON.parse(JSON.stringify(o));
const byName = (name) => clone(fixture.tasks.find((t) => t.name === name));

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

const text = (el) => el.textContent.replace(/\s+/g, " ");

describe("vocabulary parity with the producer", () => {
  it("has a label for EVERY advisory code, blocker kind, monitoring state and wait reason the server can emit, and no stale extras", () => {
    const v = fixture.vocabulary;
    expect(Object.keys(ADVISORY_LABELS).sort()).toEqual([...v.advisory_codes].sort());
    expect(Object.keys(BLOCKER_KIND_LABELS).sort()).toEqual([...v.blocker_kinds].sort());
    expect(Object.keys(MONITOR_STATE_LABELS).sort()).toEqual([...v.monitoring_states].sort());
    expect(Object.keys(WAIT_REASON_LABELS).sort()).toEqual([...v.wait_reasons].sort());
    for (const map of [ADVISORY_LABELS, BLOCKER_KIND_LABELS, MONITOR_STATE_LABELS, WAIT_REASON_LABELS]) {
      for (const label of Object.values(map)) expect(label).toMatch(/^[a-z]/); // ui chrome is lower case
    }
  });

  it("the fixture really exercises the producer (non-empty, every section present)", () => {
    const all = fixture.tasks;
    expect(all.some((t) => t.advisories.length > 0)).toBe(true);
    expect(all.some((t) => t.queue_blocker)).toBe(true);
    expect(all.some((t) => t.monitoring.state === "fault")).toBe(true);
    expect(all.some((t) => t.monitoring.state === "paused")).toBe(true);
  });
});

describe("settings warnings", () => {
  it("renders every advisory the API returned, verbatim and in order, in both layouts", () => {
    const t = byName("task-1");
    expect(t.advisories.length).toBeGreaterThan(1);
    const host = mount([t]);
    const blocks = [...host.querySelectorAll("[data-advisories]")];
    expect(blocks.length).toBe(2); // desktop row + phone card
    for (const b of blocks) {
      expect(b.getAttribute("data-advisories")).toBe(String(t.advisories.length));
      const items = [...b.querySelectorAll("li[data-advisory-code]")];
      expect(items.map((i) => i.getAttribute("data-advisory-code"))).toEqual(t.advisories.map((a) => a.code));
      items.forEach((li, i) => {
        expect(text(li)).toContain(t.advisories[i].message);
        expect(text(li)).toContain(ADVISORY_LABELS[t.advisories[i].code]);
      });
    }
  });

  it("is a native disclosure: keyboard reachable, named by a visible word and a count", () => {
    const host = mount([byName("task-1")]);
    const d = host.querySelector("details[data-advisories]");
    const s = d.querySelector("summary");
    expect(s).not.toBeNull();
    expect(text(s)).toMatch(/\d+ (warning|note)/);
    expect(s.getAttribute("tabindex")).not.toBe("-1");
    // severity is a word, never colour alone
    for (const li of d.querySelectorAll("li[data-advisory-code]")) expect(text(li)).toMatch(/^(warning|note)\b/);
  });

  it("each advisory states that the setting is unchanged (preserved), from the API field", () => {
    const host = mount([byName("task-1")]);
    for (const li of host.querySelectorAll("li[data-advisory-code]")) {
      expect(li.getAttribute("data-preserved")).toBe("true");
    }
    const t = byName("task-1");
    t.advisories[0].preserved = false; // a server that ever said otherwise must be visible
    const host2 = mount([t]);
    expect(host2.querySelector("li[data-advisory-code]").getAttribute("data-preserved")).toBe("false");
  });

  it("an unknown advisory code or severity is shown as returned, never dropped", () => {
    const t = byName("task-1");
    t.advisories = [{ code: "invented_code_9", severity: "catastrophe", message: "Something new.", evidence: {}, preserved: true }];
    const host = mount([t]);
    const li = host.querySelector("li[data-advisory-code=\"invented_code_9\"]");
    expect(li).not.toBeNull();
    expect(text(li)).toContain("invented_code_9");
    expect(text(li)).toContain("Something new.");
    expect(text(li)).toMatch(/^warning\b/); // unknown severity is treated as the stronger word
  });

  it("renders nothing for a task with no advisories, or from an older server without the field", () => {
    const t = byName("task-2");
    t.advisories = [];
    expect(mount([t]).querySelector("[data-advisories]")).toBeNull();
    const old = byName("task-2");
    delete old.advisories; delete old.queue_blocker; delete old.monitoring;
    const host = mount([old]);
    expect(host.querySelector("[data-advisories],[data-queue-blocker],[data-monitoring-state]")).toBeNull();
    expect(advisoryViews(old)).toEqual([]);
    expect(blockerView(old)).toBeNull();
    expect(monitoringView(old)).toBeNull();
  });
});

describe("queued backup owner", () => {
  const waiter = () => byName("task-2");

  it("names the owner, how long it has run, its failure state and the last complete backup, in both layouts", () => {
    const t = waiter();
    const b = t.queue_blocker;
    const o = b.owners[0];
    const host = mount([t]);
    const els = [...host.querySelectorAll("[data-queue-blocker]")];
    expect(els.length).toBe(2);
    for (const el of els) {
      const s = text(el);
      expect(el.getAttribute("data-queue-blocker")).toBe(b.kind);
      expect(s).toContain(o.task_name);
      expect(s).toContain(fmtDuration(o.elapsed_seconds));
      expect(s).toContain(`attempt ${o.failure_state.attempts}`);
      expect(s).toContain(o.run_state);
      expect(s).toContain("last complete backup");
      expect(s).toContain(fmtDuration(b.recovery_point.age_seconds));
      expect(s).toContain(WAIT_REASON_LABELS[b.wait_reason]);
    }
  });

  it("shows the owner's usual duration and says when it is over it", () => {
    const t = waiter();
    const o = t.queue_blocker.owners[0];
    o.typical_max_seconds = 600; o.elapsed_seconds = 4000; o.over_typical = true;
    expect(text(mount([t]).querySelector("[data-queue-blocker]"))).toMatch(/longer than its usual 10m/);
    o.over_typical = false; o.elapsed_seconds = 300;
    expect(text(mount([t]).querySelector("[data-queue-blocker]"))).not.toMatch(/longer than its usual/);
  });

  it("states unknowns explicitly: no history, unknown elapsed, unknown owner, no recovery point", () => {
    const t = waiter();
    const b = t.queue_blocker;
    b.owners[0].elapsed_seconds = null; b.owners[0].typical_max_seconds = null; b.owners[0].over_typical = null;
    b.owners[0].failure_state = null;
    b.recovery_point = { state: "none_recorded", run_id: null, finished_at: null, age_seconds: null };
    let s = text(mount([t]).querySelector("[data-queue-blocker]"));
    expect(s).toContain("elapsed time unknown");
    expect(s).toContain("no failure recorded");
    expect(s).toContain("no complete backup recorded");
    expect(s).not.toMatch(/never/i); // 'none recorded' is not a claim that none ever existed

    const u = waiter();
    u.queue_blocker.kind = "unknown"; u.queue_blocker.owners = []; u.queue_blocker.owner_count = 0;
    s = text(mount([u]).querySelector("[data-queue-blocker]"));
    expect(s).toContain("owner could not be determined");
  });

  it("every blocker kind renders with its label and no raw code", () => {
    for (const kind of fixture.vocabulary.blocker_kinds) {
      const t = waiter();
      t.queue_blocker.kind = kind;
      if (kind === "capacity_circuit") {
        t.queue_blocker.owners = []; t.queue_blocker.owner_count = 0;
        t.queue_blocker.circuit = { reason: "insufficient_capacity", limiting_dataset: "cache/x", available_bytes: 1, required_bytes: 2, next_check_at: "2026-12-07T01:05:00Z" };
      }
      const el = mount([t]).querySelector("[data-queue-blocker]");
      expect(el.getAttribute("data-queue-blocker")).toBe(kind);
      expect(text(el)).toContain(BLOCKER_KIND_LABELS[kind]);
      expect(text(el)).not.toContain(kind.includes("_") ? kind : "\u0000");
    }
  });

  it("with more owners than shown, says how many more", () => {
    const t = waiter();
    t.queue_blocker.kind = "slot_limit";
    t.queue_blocker.owner_count = 7;
    expect(text(mount([t]).querySelector("[data-queue-blocker]"))).toContain("+6 more");
  });

  it("no blocker, no element", () => {
    const t = waiter();
    t.queue_blocker = null;
    expect(mount([t]).querySelector("[data-queue-blocker]")).toBeNull();
  });
});

describe("monitoring: intentional pause is not a fault", () => {
  it("renders paused and fault as distinct, worded markers; active/off stay quiet", () => {
    const paused = fixture.tasks.find((t) => t.monitoring.state === "paused");
    const faulty = fixture.tasks.find((t) => t.monitoring.state === "fault");
    const hp = mount([clone(paused)]);
    const p = [...hp.querySelectorAll("[data-monitoring-state]")];
    expect(p.length).toBe(2);
    for (const el of p) {
      expect(el.getAttribute("data-monitoring-state")).toBe("paused");
      expect(text(el)).toContain(MONITOR_STATE_LABELS.paused);
      expect(text(el)).toContain("task disabled"); // visible, not a tooltip
      expect(el.className).not.toContain("text-danger");
    }
    const hf = mount([clone(faulty)]);
    const f = [...hf.querySelectorAll("[data-monitoring-state]")];
    expect(f.length).toBe(2);
    for (const el of f) {
      expect(el.getAttribute("data-monitoring-state")).toBe("fault");
      expect(text(el)).toContain(MONITOR_STATE_LABELS.fault);
      expect(el.className).toContain("text-danger");
      // the first cause is VISIBLE text (touch screens have no hover); the title lists all
      expect(text(el)).toContain(faulty.monitoring.faults[0].error ?? faulty.monitoring.faults[0].kind);
      for (const fault of faulty.monitoring.faults) expect(el.getAttribute("title")).toContain(fault.error ?? fault.kind);
    }
    for (const state of ["active", "not_configured"]) {
      const t = clone(paused);
      t.monitoring = { state, intentional_pause: false, faults: [] };
      expect(mount([t]).querySelector("[data-monitoring-state]")).toBeNull();
    }
  });

  it("a fault on a paused task is still a fault, and says it is also paused", () => {
    const t = clone(fixture.tasks.find((x) => x.monitoring.state === "paused"));
    t.monitoring = { state: "fault", intentional_pause: true, faults: [{ kind: "push", error: "HTTP 502", attempts: 3, at: null }] };
    const el = mount([t]).querySelector("[data-monitoring-state]");
    expect(el.getAttribute("data-monitoring-state")).toBe("fault");
    expect(text(el)).toContain("paused");
    expect(el.getAttribute("title")).toContain("HTTP 502");
  });
});

describe("accessibility structure", () => {
  it("no duplicate ids, every control named, markers carry words not just colour", () => {
    const host = mount(fixture.tasks.map(clone));
    const ids = [...host.querySelectorAll("[id]")].map((e) => e.id);
    expect(new Set(ids).size).toBe(ids.length);
    for (const el of host.querySelectorAll("summary,[data-queue-blocker],[data-monitoring-state]")) {
      expect(text(el).trim().length).toBeGreaterThan(0);
    }
    for (const el of host.querySelectorAll("[data-queue-blocker]")) {
      expect(el.getAttribute("role")).toBe("note");
    }
  });
});

describe("fmtDuration", () => {
  it("table", () => {
    const rows = [[null, "unknown"], [undefined, "unknown"], [0, "0s"], [59, "59s"], [60, "1m"], [3599, "59m"],
      [3600, "1h 0m"], [3 * 3600 + 60, "3h 1m"], [90000, "1d 1h"], [-5, "unknown"]];
    for (const [input, want] of rows) expect(fmtDuration(input)).toBe(want);
  });
});
