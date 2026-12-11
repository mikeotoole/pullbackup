# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Mike O'Toole
"""Is this task's Kuma monitor intentionally paused, or is delivery failing?

Both used to look like silence. A disabled task's monitor is paused ON PURPOSE
(`set_active(False)`; the freshness projection pushes nothing for `disabled`),
which is a different fact from a push that is failing or a monitor that was
never provisioned. This is the one projection of that, read from the same
`kuma_sync` records the operator endpoint already lists.

Rules (held by tests/test_task_insights.py):

* `faults` is NEVER filtered. Every push or configuration failure recorded for
  the task is listed, whether or not the task is paused or monitoring is off,
  so a pause can never hide a real delivery error. A fault makes the state
  `fault`; `intentional_pause` stays true alongside it so both facts show.
* `paused` means: monitoring is on, the task is disabled, and nothing is wrong.
* Error text is what `kuma_sync` already stores (exception class or HTTP
  status): never a URL or token.
* Read-only. It writes nothing and pushes nothing.
"""
from ..config import settings
from ..models import Task
from . import kuma_sync

STATES = ("not_configured", "active", "paused", "fault")


def _faults(task: Task) -> list:
    rows = [
        {"kind": f["kind"], "error": f["error"], "attempts": f["attempts"], "at": f["at"]}
        for f in kuma_sync.failures()
        if f["task_id"] == task.id
    ]
    if task.kuma_enabled:
        if not settings.kuma_enabled:
            rows.append({"kind": "kuma_not_configured", "error": None, "attempts": 0, "at": None})
        elif not task.kuma_push_token:
            rows.append({"kind": "monitor_not_provisioned", "error": None, "attempts": 0, "at": None})
    return rows


def project(task: Task) -> dict:
    faults = _faults(task)
    paused = bool(task.kuma_enabled and not task.enabled)
    if faults:
        state = "fault"
    elif not task.kuma_enabled:
        state = "not_configured"
    elif paused:
        state = "paused"
    else:
        state = "active"
    return {"state": state, "intentional_pause": paused, "faults": faults}
