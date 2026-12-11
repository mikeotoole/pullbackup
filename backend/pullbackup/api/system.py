# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Mike O'Toole
from fastapi import APIRouter, Depends
from sqlmodel import Session, select

from ..config import settings
from ..db import get_session
from ..models import TaskDue
from ..services import due, fs, kuma_sync, scheduler, ssh
from .. import __version__
from . import tasks as tasks_api

router = APIRouter(prefix="/api/system", tags=["system"])


@router.get("/health")
def health():
    """Liveness for anything outside the process.

    INCIDENT 2026-09-06..10: the compose healthcheck probed this endpoint every
    thirty seconds for four days and stayed green while the scheduler executed
    nothing, because it only ever proved the HTTP server was answering.
    `scheduler_alive` is the missing fact — an external monitor can now tell
    "the app is up" from "the app is backing things up".

    One boolean, and nothing else. This is the only endpoint in the app an
    unauthenticated caller can reach, so everything it returns is public: the
    heartbeat timestamp, its age, the beat interval and the staleness
    threshold would together tell anyone who asked exactly when this service
    last did anything and exactly how wide a gap has to open before it admits
    to a problem. None of that is needed to answer "should I still trust that
    backups are running"; all of it belongs to the operator. The timings, and
    the ids of the tasks actually affected, live behind the credential on
    `/api/system/scheduler`.

    `ok` deliberately stays true when the scheduler is dead. This response is
    what the container healthcheck reads, and a container that restarts itself
    on a wedged scheduler would destroy the evidence and mask the wedge as a
    crash loop. Report the distinction; let a human or a monitor decide.
    """
    return {
        "ok": True,
        "version": __version__,
        "scheduler_alive": scheduler.liveness()["alive"],
    }


@router.get("/scheduler")
def scheduler_health(session: Session = Depends(get_session)):
    """Scheduler liveness in full, plus every task whose schedule stopped firing.

    Authenticated, unlike `/health`: this names which of the operator's tasks
    are failing and how the scheduler's own timing is behaving, and the
    unauthenticated surface stays exactly one coarse boolean wide. `/health`
    carries the process-wide yes/no an anonymous monitor needs; this carries
    everything needed to work out *why* that answer changed.

    The two answer different questions and both are needed. A single wedged
    task is invisible in the heartbeat — the scheduler is fine, that one job is
    not — and a genuinely dead scheduler flags every task at once. Told apart,
    they point at different repairs.

    Reads the flag off the task list's own projection rather than deriving it
    again here. Two derivations of "is this task's schedule missed" would drift
    silently, and the drift would show up as this endpoint and the UI
    disagreeing about the same row — which is a rebuild of the exact confusion
    this card exists to remove.
    """
    missed = [
        row.id for row in tasks_api.list_tasks(session) if row.missed_schedule
    ]
    # Monitoring state per task, from the same projection the task list shows:
    # an intentionally paused monitor (task disabled) is listed apart from a
    # delivery or configuration fault, and `kuma_failures` below is unchanged.
    monitors = {row.id: row.monitoring for row in tasks_api.list_tasks(session)}
    queued = [
        row.task_id
        for row in session.exec(select(TaskDue)).all()
        if row.status in (due.DUE, due.RETRY)
    ]
    # Read off the same per-task projection the list and the Kuma pushes use.
    stale = [row.id for row in tasks_api.list_tasks(session) if row.freshness and row.freshness.state == "stale"]
    return {
        "scheduler": scheduler.liveness(),
        "missed_schedule_count": len(missed),
        "missed_schedule_task_ids": sorted(missed),
        # Occurrences owed and not yet started: the debt a busy source,
        # destination or capacity limit is holding back.
        "queued_count": len(queued),
        "queued_task_ids": sorted(queued),
        # Successful-backup freshness is a different fact from scheduler
        # liveness and from the queue: see docs/freshness.md.
        "stale_count": len(stale),
        "stale_task_ids": sorted(stale),
        # Kuma deliveries/configuration that are failing right now.
        "kuma_failures": kuma_sync.failures(),
        "monitoring": {
            "paused_task_ids": sorted(i for i, m in monitors.items() if m and m.state == "paused"),
            "fault_task_ids": sorted(i for i, m in monitors.items() if m and m.state == "fault"),
        },
    }


@router.get("/info")
def info():
    return {
        "version": __version__,
        "dest_roots": [str(p) for p in settings.dest_roots_list],
        "tz": settings.tz_name,
        "matrix_enabled": settings.matrix_enabled,
        "kuma_enabled": settings.kuma_enabled,
        "kuma_url": settings.uptime_kuma_url,
    }


@router.get("/browse")
def browse(path: str | None = None):
    try:
        return fs.browse(path)
    except fs.PathNotAllowed as e:
        return {"error": str(e), "entries": []}


@router.get("/ssh-pubkey")
def ssh_pubkey():
    priv = ssh.ensure_default_key()
    return {"private_path": str(priv), "public_key": ssh.read_pubkey(priv)}
