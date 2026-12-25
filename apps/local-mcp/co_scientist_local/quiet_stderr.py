"""The stdio program's stderr, made unable to stop the program.

Only stdout is the protocol; stderr is this program's log, and what a host
does with it is the host's business. Two things a host may do, both measured
on 2026-12-25 with the published program on an in-memory store (feedback
2b4da6db450e — an Antigravity CLI session that ended in "server name scivo
failed to load: exit status 1"):

- It closes its end of the pipe. The MCP library logs a line for every
  request through `rich`; the write raises BrokenPipeError, and `rich`
  answers a broken pipe with `SystemExit(1)`. The program was gone on the
  next request, with exit status 1.
- It keeps the pipe and does not read it. A pipe holds 64 KB; at one line a
  request the program blocked for good on about the 400th call.

What that session's host did was not observed — only that either ends a long
session, and that the first gives exactly the status it reported.

So `sys.stderr` is replaced by `NeverStops`: a write goes out only when the
descriptor has room for it, and is otherwise dropped and counted; an error
from the descriptor is dropped too. Nothing here raises and nothing waits.
`quiet_the_library` also stops the line-per-request, which nobody reads.

No thread and no non-blocking mode: O_NONBLOCK belongs to the open file, not
to this process, and would be set for whoever shares the pipe or terminal.
"""
from __future__ import annotations

import io
import logging
import os
import select
import sys
import threading

# select() says a pipe is writable when it has room for this much, and a write
# of at most this much to a pipe is done whole or not at all (POSIX). 4096 on
# Linux, 512 on macOS.
_PIECE = getattr(select, "PIPE_BUF", 512)


class NeverStops(io.TextIOBase):
    """A text stream over a descriptor that neither blocks nor raises."""

    encoding = "utf-8"
    errors = "backslashreplace"

    def __init__(self, fd: int = 2) -> None:
        self._fd = fd
        self._lock = threading.Lock()
        # Pieces (calls to `write`) not written in full since the last one
        # that was. Said to the reader when there is one again.
        self.dropped = 0

    def writable(self) -> bool:
        return True

    def fileno(self) -> int:
        return self._fd

    def isatty(self) -> bool:
        return os.isatty(self._fd)      # False, not an error, for a descriptor that is gone

    def flush(self) -> None:
        return None

    def _room(self) -> bool:
        try:
            return bool(select.select([], [self._fd], [], 0)[1])
        except (OSError, ValueError):
            return False

    def _put(self, data: bytes) -> bool:
        """All of `data` written, or False — never a wait, never an error."""
        for at in range(0, len(data), _PIECE):
            if not self._room():
                return False
            try:
                os.write(self._fd, data[at:at + _PIECE])
            except OSError:
                return False
        return True

    def write(self, s) -> int:  # noqa: ANN001 — whatever a caller hands a log
        if isinstance(s, (bytes, bytearray)):
            data = bytes(s)
        else:
            data = str(s).encode(self.encoding, self.errors)
        with self._lock:
            if self.dropped and self._room():
                lost = (f"[co-scientist-local: {self.dropped} piece(s) of this log were not "
                        "written — nothing was reading it]\n").encode(self.encoding)
                if self._put(lost):
                    self.dropped = 0
            if not self._put(data):
                self.dropped += 1
        return len(s)


def install() -> NeverStops | None:
    """Put a `NeverStops` in place of `sys.stderr`, once. None where a
    descriptor cannot be asked whether it has room (Windows: `select` takes
    sockets only) — stderr is left as it is there."""
    if isinstance(sys.stderr, NeverStops):
        return sys.stderr
    if os.name == "nt":
        return None
    try:
        fd = sys.stderr.fileno()
    except (AttributeError, OSError, ValueError):
        fd = 2
    guard = NeverStops(fd)
    sys.stderr = guard
    return guard


def quiet_the_library() -> None:
    """The MCP library logs "Processing request of type …" for every request,
    at INFO. Nobody reads it, and it is what fills an unread pipe. Warnings
    and errors still come. `FASTMCP_LOG_LEVEL` set by a person is left alone."""
    if not os.environ.get("FASTMCP_LOG_LEVEL"):
        logging.getLogger("mcp").setLevel(logging.WARNING)
