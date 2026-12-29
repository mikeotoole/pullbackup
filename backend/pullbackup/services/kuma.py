# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Mike O'Toole
"""Uptime Kuma push-monitor management via Socket.IO.

Kuma has no REST mutation API — Socket.IO is the only path for create/edit/delete.
We open a short-lived connection per operation; this is not high-throughput.
"""
import asyncio
import logging
import secrets
import string
import time
from typing import Optional
import socketio
from ..config import settings
from . import cadence, freshness

def _gen_push_token(n: int = 32) -> str:
    """Kuma push tokens are 32-char alphanumeric. The server does NOT generate one
    when a push monitor is created over Socket.IO `add` — we mint it ourselves and
    set it via editMonitor (which Kuma accepts and stores)."""
    return "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(n))

log = logging.getLogger(__name__)


def cron_interval_seconds(cron: str, default: int = 3600) -> int:
    """Push-monitor expiry for a cron expression.

    NOT the bare cadence any more. An expiry equal to the cadence flapped on
    every normal run that took longer than the last one and on 25-hour DST
    days. It is now `freshness.kuma_expiry_seconds`: cadence plus the largest
    grace the shared projection can grant plus a DST margin, so the monitor is
    only a dead-man backstop and the projection (pushed via `kuma_sync`) is
    what says DOWN. `default` is kept for signature compatibility; an
    unparseable cron takes the hourly fallback inside the cadence helper.
    """
    return freshness.kuma_expiry_seconds(cron)


LOGIN_MIN_GAP_SECONDS = 3.5  # <= 17 logins/min; Kuma's login limiter is believed to be 20/min
_gate: dict = {}  # event loop -> (Lock, monotonic time of the last call's start)


def _lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    entry = _gate.get(loop)
    if entry is None:
        entry = _gate[loop] = [asyncio.Lock(), None]
    return entry[0]


async def _pace() -> None:
    """Hold until LOGIN_MIN_GAP_SECONDS after the previous call started."""
    entry = _gate[asyncio.get_running_loop()]
    now = time.monotonic()
    if entry[1] is not None:
        wait = entry[1] + LOGIN_MIN_GAP_SECONDS - now
        if wait > 0:
            await asyncio.sleep(wait)
            now = time.monotonic()
    entry[1] = now


class OrphanedMonitor(RuntimeError):
    """A create failed after `add` and the half-made monitor could not be deleted."""

    def __init__(self, monitor_id: int, cause: BaseException) -> None:
        super().__init__(f"kuma create failed after add ({type(cause).__name__})")
        self.monitor_id = monitor_id


class KumaClient:
    def __init__(self) -> None:
        self.url = settings.uptime_kuma_url
        self.user = settings.uptime_kuma_username
        self.password = settings.uptime_kuma_password

    # Every call opens its own socket AND logs in; Kuma rate-limits logins.
    # Calls are therefore serialised and paced (see _pace).
    async def _call(self, event: str, *args, timeout: float = 10.0):
        async with _lock():
            await _pace()
            return await self._call_unpaced(event, *args, timeout=timeout)

    async def _call_unpaced(self, event: str, *args, timeout: float = 10.0):
        sio = socketio.AsyncClient(reconnection=False)
        await sio.connect(self.url, transports=["websocket"])
        try:
            login = await sio.call("login", {"username": self.user, "password": self.password, "token": ""}, timeout=timeout)
            if not login or not login.get("ok"):
                raise RuntimeError(f"kuma login failed: {login}")
            return await sio.call(event, *args, timeout=timeout)
        finally:
            await sio.disconnect()

    async def create_push_monitor(self, name: str, interval_s: int, tag: str = "pullback") -> tuple[int, str]:
        """Create a push monitor and return (monitor_id, push_token)."""
        payload = {
            "type": "push",
            "name": name,
            "interval": max(interval_s, 60),
            "maxretries": 0,
            "retryInterval": 60,
            "notificationIDList": {},
            "active": True,
            # Kuma v2 server validates BOTH of these on add — without them it throws
            # "Cannot read properties of undefined (reading 'every')" (it does .every() on
            # each). conditions must be a JSON string; accepted_statuscodes a list.
            "conditions": "[]",
            "accepted_statuscodes": ["200-299"],
        }
        if settings.kuma_group_id:
            payload["parent"] = settings.kuma_group_id  # nest under the "pullback" group
        res = await self._call("add", payload)
        if not res or not res.get("ok"):
            raise RuntimeError(f"kuma add failed: {res}")
        monitor_id = res["monitorID"]
        # The monitor id is lost if a later step fails, and the caller retries
        # the whole create: remove the half-made monitor first so a retry never
        # leaves an orphan push monitor (which would alarm DOWN forever). If the
        # removal is refused too, say which monitor is owed a delete.
        try:
            return await self._finish_push_monitor(monitor_id)
        except Exception as e:
            try:
                await self.delete(monitor_id)
            except Exception:
                raise OrphanedMonitor(monitor_id, e) from e
            raise

    async def _finish_push_monitor(self, monitor_id: int) -> tuple[int, str]:
        # Kuma does NOT auto-generate a pushToken on add — mint one and write it back via
        # editMonitor (re-asserting conditions/statuscodes so the edit validates too).
        token = _gen_push_token()
        info = await self._call("getMonitor", monitor_id)
        mon = info.get("monitor") or {}
        mon["pushToken"] = token
        mon["conditions"] = mon.get("conditions") or "[]"
        mon["accepted_statuscodes"] = mon.get("accepted_statuscodes") or ["200-299"]
        edit = await self._call("editMonitor", mon)
        if not edit or not edit.get("ok"):
            raise RuntimeError(f"kuma editMonitor (set pushToken) failed: {edit}")
        return monitor_id, token

    async def get_monitor(self, monitor_id: int) -> dict:
        info = await self._call("getMonitor", monitor_id)
        if not info or not info.get("ok", True) or not info.get("monitor"):
            raise RuntimeError("kuma getMonitor returned no monitor")
        return info["monitor"]

    async def update_interval(self, monitor_id: int, interval_s: int) -> None:
        info = await self._call("getMonitor", monitor_id)
        mon = info.get("monitor") or {}
        mon["interval"] = max(interval_s, 60)
        # editMonitor validates these the same way add does — re-assert if missing.
        mon["conditions"] = mon.get("conditions") or "[]"
        mon["accepted_statuscodes"] = mon.get("accepted_statuscodes") or ["200-299"]
        edit = await self._call("editMonitor", mon)
        if not edit or not edit.get("ok"):
            raise RuntimeError("kuma editMonitor (interval) refused")

    async def set_active(self, monitor_id: int, active: bool) -> None:
        op = "resumeMonitor" if active else "pauseMonitor"
        ack = await self._call(op, monitor_id)
        if not ack or not ack.get("ok"):
            raise RuntimeError(f"kuma {op} refused")

    async def delete(self, monitor_id: int) -> None:
        ack = await self._call("deleteMonitor", monitor_id)
        if not ack or not ack.get("ok"):
            raise RuntimeError("kuma deleteMonitor refused")


def client() -> Optional[KumaClient]:
    return KumaClient() if settings.kuma_enabled else None
