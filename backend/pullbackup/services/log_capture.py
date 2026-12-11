# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Mike O'Toole
"""Bounded, framed capture of a run's stdout and stderr into one log file.

The runner used to hand both streams to the child as one inherited fd. rsync
progress has no trailing newline, so a diagnostic from the other stream could
land on the same physical line and be unreadable to any line-based reader.

Each channel now has its own pipe and its own ``Framer``. A frame is a run of
bytes through a CR, LF or CRLF terminator and is written to the log whole, so
frames from the two channels interleave only at frame boundaries. Raw bytes
are preserved. The only byte ever added is a ``\\n`` that closes a frame the
stream never terminated (at EOF) or one that reached ``MAX_FRAME`` bytes, which
is also what bounds memory: at most ``MAX_FRAME`` bytes per channel are held.
"""
import asyncio
import os
import re
from typing import BinaryIO, Callable, Optional

MAX_FRAME = 65536
READ_SIZE = 65536
SETTLE_TIMEOUT = 5.0

_TERMINATOR = re.compile(rb"[\r\n]")


class Framer:
    def __init__(self, emit: Callable[[bytes], None], max_frame: int = MAX_FRAME):
        self._emit = emit
        self._max = max_frame
        self._pending = b""
        # True while the frame being emitted does NOT begin a physical line: it
        # is the tail of a line longer than max_frame that was split.
        self._cont = False

    @property
    def continuation(self) -> bool:
        """Readable from inside `emit`: this frame continues a split line."""
        return self._cont

    @property
    def pending_size(self) -> int:
        return len(self._pending)

    def feed(self, data: bytes) -> None:
        buf = self._pending + data
        last = max(buf.rfind(b"\r"), buf.rfind(b"\n"))
        if last >= 0:
            start = 0
            for m in _TERMINATOR.finditer(buf, 0, last + 1):
                self._emit_bounded(buf[start : m.end()])
                start = m.end()
            buf = buf[start:]
        while len(buf) > self._max:
            self._emit(buf[: self._max] + b"\n")
            self._cont = True
            buf = buf[self._max :]
        self._pending = buf

    def _emit_bounded(self, frame: bytes) -> None:
        while len(frame) > self._max + 1:
            self._emit(frame[: self._max] + b"\n")
            self._cont = True
            frame = frame[self._max :]
        self._emit(frame)
        self._cont = False

    def finish(self) -> None:
        if self._pending:
            self._emit(self._pending + b"\n")
            self._pending = b""
            self._cont = False


async def _pump(reader: asyncio.StreamReader, framer: Framer) -> None:
    while True:
        chunk = await reader.read(READ_SIZE)
        if not chunk:
            return
        framer.feed(chunk)


class LogCapture:
    """Pump a process's stdout and stderr into ``sink`` as whole frames."""

    def __init__(self, sink: BinaryIO, fatal: Optional[re.Pattern] = None):
        self._sink = sink
        # A STDERR frame matching `fatal` sets `fatal_event`. Never set from
        # stdout, from a partial frame, or when no pattern was supplied.
        self._fatal = fatal
        self.fatal_event = asyncio.Event()
        self._framers: list[Framer] = []
        self._tasks: list[asyncio.Task] = []
        self._transports: list[asyncio.BaseTransport] = []
        self._child_fds: list[int] = []
        self.write_error: Optional[OSError] = None
        self.pump_failed = False

    @property
    def failed(self) -> bool:
        """True when the log may be truncated: a sink write failed or a pump died."""
        return self.write_error is not None or self.pump_failed

    def _write(self, frame: bytes) -> None:
        if self.write_error is not None:
            return  # keep draining the pipe so the child is never blocked on it
        try:
            self._sink.write(frame)
            self._sink.flush()
        except OSError as error:
            self.write_error = error

    def _write_stderr(self, frame: bytes, continuation: bool = False) -> None:
        # Only a frame that BEGINS a physical line can be a tool's fatal line:
        # the tail of an oversized line is arbitrary bytes, not a message.
        if self._fatal is not None and not continuation and self._fatal.search(frame):
            self.fatal_event.set()
        self._write(frame)

    def make_framers(self) -> tuple[Framer, Framer]:
        """(stdout, stderr) framers; only the stderr one can signal fatal."""
        stderr: list[Framer] = []
        framer = Framer(lambda frame: self._write_stderr(frame, stderr[0].continuation))
        stderr.append(framer)
        return Framer(self._write), framer

    async def open(self) -> tuple[int, int]:
        """Create the two pipes; return the child's (stdout, stderr) write fds.

        Plain OS pipes are handed to the child instead of asyncio subprocess
        pipes on purpose: ``Process.wait()`` then returns when the child EXITS,
        not when every holder of the pipe has closed it. A surviving
        grandchild (an ssh ControlMaster) must not be able to wedge a run.
        The caller must call ``release_child_ends`` once the child is spawned
        (or spawning failed).
        """
        loop = asyncio.get_running_loop()
        stdout_framer, stderr_framer = self.make_framers()
        for framer in (stdout_framer, stderr_framer):
            read_fd, write_fd = os.pipe()
            self._child_fds.append(write_fd)
            reader = asyncio.StreamReader()
            transport, _ = await loop.connect_read_pipe(
                lambda reader=reader: asyncio.StreamReaderProtocol(reader),
                os.fdopen(read_fd, "rb", 0),
            )
            self._transports.append(transport)
            self._framers.append(framer)
            self._tasks.append(asyncio.ensure_future(_pump(reader, framer)))
        return self._child_fds[0], self._child_fds[1]

    def release_child_ends(self) -> None:
        """Close the parent's copies of the write ends so EOF can arrive."""
        for fd in self._child_fds:
            try:
                os.close(fd)
            except OSError:
                pass
        self._child_fds = []

    async def settle(self, timeout: float = SETTLE_TIMEOUT) -> None:
        """Drain what the exited child wrote, bounded, then flush partial frames.

        A grandchild that inherited a pipe can hold it open forever; after
        ``timeout`` the pumps are cancelled instead of waited on.
        """
        self.release_child_ends()
        if self._tasks:
            _, pending = await asyncio.wait(self._tasks, timeout=timeout)
            for task in pending:
                task.cancel()
            results = await asyncio.gather(*self._tasks, return_exceptions=True)
            # A pump that died on its own (not our timeout cancellation, which
            # surfaces as CancelledError) stopped writing: the log is truncated.
            if any(isinstance(r, Exception) for r in results):
                self.pump_failed = True
        for transport in self._transports:
            transport.close()
        for framer in self._framers:
            framer.finish()
        self._tasks, self._transports, self._framers = [], [], []
