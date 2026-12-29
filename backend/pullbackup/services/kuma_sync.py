# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Mike O'Toole
"""Tell Uptime Kuma what the freshness projection says, and nothing else.

A push monitor is a dead-man switch. The old code pushed `up` on every
successful run and `down` on every failed one, with an expiry equal to the
cadence. Two defects follow: a normal run that takes a little longer than the
cadence lets the monitor lapse (flapping), and a single failed attempt pushed
`down` even though the previous success was still well inside its promised
window, while a healthy-looking retry could never express "stale".

Now every push is derived from `freshness.project_task` -- the same function
the API and the UI use -- and from nothing else:

    fresh  -> push `up`    (the newest SUCCESS covers every occurrence due)
    stale  -> push `down`  (a promised backup is overdue past its bounded grace)
    other  -> push nothing (not yet due / delayed within grace / disabled)

There is no periodic unconditional `up`: a sweep only ever repeats what the
projection currently says. Failed or cancelled attempts and a healthy
scheduler change the REASON text, never the status. The monitor's own expiry
(`freshness.kuma_expiry_seconds`) stays as the backstop for a process that is
down altogether.

Delivery failures are bounded, retried, recorded and visible
(`failures()`); a failed push is never reported as a successful sync.
Error text carries the exception class or HTTP status only: the push URL holds
the monitor token and must never reach a log or an API response.
"""
import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Awaitable, Callable, Optional

import httpx
from sqlmodel import Session, select

from ..config import settings
from ..models import KumaOwed, KumaOwedDelete, Task, utcnow
from . import freshness

log = logging.getLogger(__name__)

PUSH_ATTEMPTS = 3
PUSH_RETRY_DELAYS = (1.0, 3.0)  # seconds slept before attempt 2 and 3
SWEEP_INTERVAL_SECONDS = 300
SWEEP_JOB_ID = "kuma-freshness-sweep"

Push = Callable[..., Awaitable["PushResult"]]


@dataclass(frozen=True)
class PushResult:
    ok: bool
    attempts: int
    error: Optional[str] = None


@dataclass(frozen=True)
class SyncOutcome:
    task_id: int
    state: str
    reason: str
    status: Optional[str]      # what the projection asked Kuma to be told
    pushed: bool               # a push was attempted
    ok: bool                   # nothing to push, or the push was accepted
    attempts: int = 0
    error: Optional[str] = None
    at: Optional[datetime] = None


# task_id -> newest outcome. In memory: it exists to make delivery failure
# visible while it is happening; the next sweep rebuilds it after a restart.
_outcomes: dict[int, SyncOutcome] = {}
# Owed monitor CONFIGURATION operations (create/interval/active/delete) are
# persisted in the KumaOwed table so a restart does not forget them.

RETRY_INTERVAL_SECONDS = 30
RETRY_JOB_ID = "kuma-owed-retry"
RETRY_BASE_SECONDS = 30
RETRY_MAX_SECONDS = 900


def _engine():
    from .. import db

    return db.engine


def safe_error(error: BaseException) -> str:
    """Class name or HTTP status only. Never the message: it can hold the URL."""
    if isinstance(error, httpx.HTTPStatusError):
        return f"HTTP {error.response.status_code}"
    return type(error).__name__


def _retryable(error: BaseException) -> bool:
    if isinstance(error, httpx.HTTPStatusError):
        return error.response.status_code >= 500
    return True


async def push_heartbeat(
    token: str,
    status: str,
    msg: str = "",
    *,
    client: Optional[httpx.AsyncClient] = None,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> PushResult:
    """GET the push URL, at most PUSH_ATTEMPTS times. 4xx is not retried."""
    if not settings.kuma_enabled or not token:
        return PushResult(False, 0, "kuma_not_configured")
    url = f"{settings.uptime_kuma_url.rstrip('/')}/api/push/{token}"
    owned = client is None
    http = client or httpx.AsyncClient(timeout=10)
    last = "unknown"
    attempts = 0
    try:
        for attempt in range(PUSH_ATTEMPTS):
            if attempt:
                await sleep(PUSH_RETRY_DELAYS[min(attempt - 1, len(PUSH_RETRY_DELAYS) - 1)])
            attempts += 1
            try:
                r = await http.get(url, params={"status": status, "msg": msg, "ping": ""})
                r.raise_for_status()
                return PushResult(True, attempts)
            except Exception as e:  # noqa: BLE001 - classified by safe_error
                last = safe_error(e)
                if not _retryable(e):
                    break
    finally:
        if owned:
            await http.aclose()
    log.warning("kuma push failed after %d attempt(s): %s", attempts, last)
    return PushResult(False, attempts, last)


def message_for(f: freshness.Freshness) -> str:
    """Operator-facing push text. Identity of the last success, no secrets."""
    when = "never" if f.last_success_at is None else f.last_success_at.isoformat()
    run = "-" if f.last_success_run_id is None else f.last_success_run_id
    # A source-snapshot success holds data AS OF the snapshot; never say it finished then.
    verb = "data as of" if f.last_success_is_snapshot else "finished"
    text = f"{f.state}: {f.reason}; last success run {run} {verb} {when}"
    return text if not f.cause else f"{text}; cause {f.cause}"


async def sync_task(
    task_id: int,
    *,
    push: Optional[Push] = None,
    now: Optional[datetime] = None,
) -> Optional[SyncOutcome]:
    """Project one task and push what the projection says. None: nothing to sync."""
    push = push or push_heartbeat
    with Session(_engine()) as session:
        task = session.get(Task, task_id)
        if task is None or not task.kuma_enabled or not task.kuma_push_token:
            return None
        f = freshness.project_task(session, task, now=now)
        token = task.kuma_push_token
    at = utcnow()
    if f.kuma_status is None:
        outcome = SyncOutcome(task_id, f.state, f.reason, None, False, True, at=at)
    else:
        result = await push(token, f.kuma_status, message_for(f))
        # Tests and callers may hand back a bare truthy value; only a PushResult
        # with ok=True is a delivered push.
        ok = bool(getattr(result, "ok", False))
        outcome = SyncOutcome(
            task_id, f.state, f.reason, f.kuma_status, True, ok,
            getattr(result, "attempts", 0), getattr(result, "error", None), at,
        )
    _outcomes[task_id] = outcome
    return outcome


async def sweep(*, push: Optional[Push] = None, now: Optional[datetime] = None) -> list[SyncOutcome]:
    """Re-assert the projection for every monitored task (bounded, no unconditional up)."""
    with Session(_engine()) as session:
        ids = [
            t.id
            for t in session.exec(select(Task).where(Task.kuma_enabled == True)).all()  # noqa: E712
            if t.kuma_push_token
        ]
    out = []
    for task_id in ids:
        try:
            outcome = await sync_task(task_id, push=push, now=now)
        except Exception as e:  # noqa: BLE001 - one task never stops the sweep
            log.warning("kuma sweep failed for task %s: %s", task_id, safe_error(e))
            outcome = SyncOutcome(task_id, "unknown", "sweep_error", None, False, False, error=safe_error(e), at=utcnow())
            _outcomes[task_id] = outcome
        if outcome is not None:
            out.append(outcome)
    return out


async def sweep_job() -> None:
    """Scheduler entry. Separate job from the liveness heartbeat on purpose."""
    try:
        await sweep()
    except Exception:
        log.exception("kuma freshness sweep failed")


def retry_delay_seconds(attempts: int) -> int:
    """Backoff after `attempts` failures: 30s, 60s, 120s ... capped at 15 minutes."""
    return min(RETRY_MAX_SECONDS, RETRY_BASE_SECONDS * 2 ** max(0, attempts - 1))


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def record_sync_failure(task_id: int, error: BaseException, pending: tuple[str, ...] = (),
                        *, now: Optional[datetime] = None) -> None:
    """Persist a failed configuration sync together with the operations that
    did NOT complete (the failed one and any later one it blocked), so a later
    sync retries exactly those and clears the failure only when they succeed.
    Each repeat failure lengthens the backoff."""
    now = now or utcnow()
    with Session(_engine()) as s:
        row = s.get(KumaOwed, task_id)
        if row is None:
            row = KumaOwed(task_id=task_id, attempts=0, first_failed_at=now, next_attempt_at=now)
        row.attempts += 1
        row.ops = ",".join(pending)
        row.error = safe_error(error)
        row.next_attempt_at = now + timedelta(seconds=retry_delay_seconds(row.attempts))
        s.add(row)
        s.commit()


def pending_ops(task_id: int) -> tuple[str, ...]:
    with Session(_engine()) as s:
        row = s.get(KumaOwed, task_id)
    return tuple(o for o in row.ops.split(",") if o) if row else ()


def clear_sync_failure(task_id: int) -> None:
    with Session(_engine()) as s:
        row = s.get(KumaOwed, task_id)
        if row is not None:
            s.delete(row)
            s.commit()


def failures() -> list[dict]:
    """Everything currently failing to reach Kuma, for the operator API."""
    rows = [
        {"task_id": o.task_id, "kind": "push", "error": o.error, "attempts": o.attempts,
         "at": None if o.at is None else o.at.isoformat()}
        for o in _outcomes.values()
        if not o.ok
    ]
    with Session(_engine()) as s:
        owed = s.exec(select(KumaOwed)).all()
        owed_deletes = s.exec(select(KumaOwedDelete)).all()
    rows += [{"task_id": r.task_id, "kind": "configuration", "error": r.error, "attempts": r.attempts,
              "at": None} for r in list(owed) + list(owed_deletes)]
    return sorted(rows, key=lambda r: (r["task_id"], r["kind"]))


def record_delete_failure(task_id: int, monitor_id: int, error: BaseException,
                          *, now: Optional[datetime] = None) -> None:
    """Persist a monitor delete Kuma refused (the task row is being deleted)."""
    now = now or utcnow()
    with Session(_engine()) as s:
        row = s.get(KumaOwedDelete, monitor_id)
        if row is None:
            row = KumaOwedDelete(monitor_id=monitor_id, task_id=task_id, attempts=0,
                                 first_failed_at=now, next_attempt_at=now)
        row.attempts += 1
        row.error = safe_error(error)
        row.next_attempt_at = now + timedelta(seconds=retry_delay_seconds(row.attempts))
        s.add(row)
        s.commit()


async def _retry_task(task_id: int, now: datetime) -> None:
    """One task's retry. The caller holds the lifecycle lock, and the Task and
    the owed snapshot are loaded here, inside it, so a concurrent task save
    cannot also create or change the same monitor."""
    from .. import models
    from ..api import tasks as tasks_api

    with Session(_engine()) as s:
        row = s.get(KumaOwed, task_id)
        if row is None or _aware(row.next_attempt_at) > now:
            return  # cleared or rescheduled while waiting for the lock
        before = (row.attempts, row.next_attempt_at)
        t = s.get(models.Task, task_id)
        if t is None:
            clear_sync_failure(task_id)
            return
        try:
            await tasks_api._sync_kuma(t, s)
        except Exception as e:  # noqa: BLE001 - one task never stops the retry
            log.warning("kuma retry for task %s failed: %s", task_id, safe_error(e))
            record_sync_failure(task_id, e, pending_ops(task_id), now=now)
            return
    with Session(_engine()) as fresh:
        row = fresh.get(KumaOwed, task_id)
        after = None if row is None else (row.attempts, row.next_attempt_at)
    # Still owed and no failure was recorded this time: nothing was
    # actually owed any more (no operation ran), so stop carrying it.
    if after is not None and before == after:
        clear_sync_failure(task_id)


async def _retry_delete(monitor_id: int, now: datetime) -> None:
    from . import kuma as kuma_mod

    with Session(_engine()) as s:
        row = s.get(KumaOwedDelete, monitor_id)
        if row is None or _aware(row.next_attempt_at) > now:
            return
        task_id = row.task_id
    k = kuma_mod.client()
    try:
        await k.delete(monitor_id)
    except Exception as e:  # noqa: BLE001
        log.warning("kuma delete retry for monitor %s failed: %s", monitor_id, safe_error(e))
        record_delete_failure(task_id, monitor_id, e, now=now)
        return
    with Session(_engine()) as s:
        row = s.get(KumaOwedDelete, monitor_id)
        if row is not None:
            s.delete(row)
            s.commit()


async def retry_owed(*, now: Optional[datetime] = None) -> list[int]:
    """Retry owed monitor operations whose backoff has elapsed, ONE AT A TIME,
    without any task edit. Returns the task ids attempted. A row whose task no
    longer owes anything (deleted, monitoring off with no monitor) is dropped.
    Each attempt runs under the lifecycle lock, like a task save does."""
    from . import kuma as kuma_mod
    from .runner import lifecycle_mutation_lock

    now = now or utcnow()
    if kuma_mod.client() is None:
        return []
    with Session(_engine()) as s:
        due_tasks = [r.task_id for r in s.exec(select(KumaOwed).order_by(KumaOwed.next_attempt_at)).all()
                     if _aware(r.next_attempt_at) <= now]
        due_deletes = [(r.monitor_id, r.task_id)
                       for r in s.exec(select(KumaOwedDelete).order_by(KumaOwedDelete.next_attempt_at)).all()
                       if _aware(r.next_attempt_at) <= now]
    attempted = []
    for task_id in due_tasks:
        attempted.append(task_id)
        async with lifecycle_mutation_lock():
            await _retry_task(task_id, now)
    for monitor_id, task_id in due_deletes:
        attempted.append(task_id)
        async with lifecycle_mutation_lock():
            await _retry_delete(monitor_id, now)
    return attempted


async def retry_job() -> None:
    """Scheduler entry for the automatic retry of owed monitor operations."""
    try:
        await retry_owed()
    except Exception:
        log.exception("kuma owed-operation retry failed")
