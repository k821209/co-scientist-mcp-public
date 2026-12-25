"""How the stdio program ended, when nobody asked it to.

A host shows at most a status ("server name scivo failed to load: exit status
1", feedback 2b4da6db450e): the reason goes to a stderr no host keeps, and a
report of it cannot say what happened. So an end by an exception leaves one
file, `~/.co-scientist/mcp-last-exit.txt` — when, which version, where, and
the traceback — for whoever looks next. One record, overwritten; readable by
its owner only; a key-shaped string in it is cut.

A program that goes mute without ending leaves nothing here: this records an
exit, and is no watchdog.
"""
from __future__ import annotations

import os
import pathlib
import re
import sys
import traceback
from datetime import datetime, timezone

_KEY = re.compile(r"csk_[A-Za-z0-9_-]{8,}")
_KEPT = 12_000        # characters of traceback: the end of it is the reason


def path() -> pathlib.Path:
    return pathlib.Path(os.path.expanduser("~")) / ".co-scientist" / "mcp-last-exit.txt"


def _asked_for(exc: BaseException) -> bool:
    """An end somebody chose: an interrupt, or an exit that reports success."""
    if isinstance(exc, KeyboardInterrupt):
        return True
    return isinstance(exc, SystemExit) and exc.code in (0, None)


def record(exc: BaseException) -> None:
    """Write the record. Never raises: the error being recorded is the one
    that matters, and must not be replaced by a failure to write about it."""
    try:
        try:
            from .version_check import installed_version
            version = installed_version()
        except Exception:  # noqa: BLE001 — the version is a detail of the record
            version = "unknown"
        told = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
        text = (
            f"The Scivo MCP program (co_scientist_local) ended at "
            f"{datetime.now(timezone.utc).isoformat(timespec='seconds')} with "
            f"{type(exc).__name__}: {exc}\n"
            f"version {version} · python {sys.version.split()[0]} · pid {os.getpid()} · "
            f"folder {os.getcwd()}\n\n{told[-_KEPT:]}")
        text = _KEY.sub("csk_…", text)
        where = path()
        where.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(where, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8", errors="backslashreplace") as f:
            f.write(text)
        os.chmod(where, 0o600)
    except Exception:  # noqa: BLE001 — see the docstring
        pass


def watched(run):
    """`run()`, with a record left if it ends by an exception nobody asked for.
    The exception goes on as it was."""
    try:
        return run()
    except BaseException as exc:
        if not _asked_for(exc):
            record(exc)
        raise
