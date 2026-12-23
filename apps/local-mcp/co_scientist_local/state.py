"""Per-session state: the active project + the backend it writes to.

The local MCP is scoped to **one project** at a time. The project_id is set
at process start from the downloaded MCP bundle (which carries the project's
API key) and never changes during the session. Every tool call uses the
same project_id.

`owner_uid` is kept on State as the project's owning user — useful for owner-
check operations and for the Cloud Function key-exchange flow that mints a
custom token carrying `{ uid, project_id }`. Tools should NOT use uid for
path construction — that's what project_path() is for.
"""
from __future__ import annotations

import os
import sys
import threading
import time
import dataclasses
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Callable

from .backends import Backend

if TYPE_CHECKING:
    from .exporters import PandocExecutor
    from .image_gen import ImageGenerator
    from .ssh import RsyncExecutor, SSHExecutor

# Public dashboard host (Firebase Hosting). Overridable for emulator/testing.
DASHBOARD_BASE_URL = os.environ.get(
    "CO_SCIENTIST_DASHBOARD_URL", "https://co-scientist-5af1a.web.app",
).rstrip("/")


@dataclass
class State:
    project_id: str
    owner_uid: str
    backend: Backend
    ssh: "SSHExecutor | None" = None
    rsync: "RsyncExecutor | None" = None
    pandoc: "PandocExecutor | None" = None
    image_gen: "ImageGenerator | None" = None
    # This account's Firebase ID token, refreshed on demand. Needed to prove
    # who we are to a Cloud Function — the image generator uses it, and so
    # does reading a paper someone else shared with this account: a co-author
    # share is addressed to a uid and /exchange_share_token refuses a bearer
    # that cannot show it is that person.
    get_id_token: "Callable[[], str] | None" = None
    # The text of each whole-document note (project memory, playbook) as THIS
    # process last read it, by doc path. A replacement is refused when what is
    # stored is no longer that text — see tools/memory.py.
    read_copies: dict = field(default_factory=dict)

    def project_path(self, *parts: str) -> str:
        """Build a path rooted at the active project.

        Example:
            state.project_path("papers", "rice-evo")
            -> "projects/abc123/papers/rice-evo"
        """
        return "/".join(("projects", self.project_id, *parts))

    def dashboard_url(self, *parts: str) -> str:
        """Clickable dashboard URL rooted at the active project.

        Example:
            state.dashboard_url("papers", "rice-evo")
            -> "https://…web.app/projects/abc123/papers/rice-evo"
        """
        suffix = "/".join(("projects", self.project_id, *parts))
        return f"{DASHBOARD_BASE_URL}/{suffix}"

    def require_ssh(self) -> "SSHExecutor":
        if self.ssh is None:
            from .ssh import RealSSHExecutor
            self.ssh = RealSSHExecutor()
        return self.ssh

    def require_rsync(self) -> "RsyncExecutor":
        if self.rsync is None:
            from .ssh import RealRsyncExecutor
            self.rsync = RealRsyncExecutor()
        return self.rsync

    def require_pandoc(self) -> "PandocExecutor":
        if self.pandoc is None:
            from .exporters import RealPandocExecutor
            self.pandoc = RealPandocExecutor()
        return self.pandoc

    def require_image_gen(self) -> "ImageGenerator":
        if self.image_gen is None:
            raise RuntimeError(
                "no image generator configured. Set up your "
                "GEMINI_API_KEY (free) or subscribe (cloud-routed) "
                "and configure ~/.co-scientist/projects/<pid>.toml."
            )
        return self.image_gen


# ── a State that is still being made ─────────────────────────────────────────

class NotSignedIn(RuntimeError):
    """A tool needed the project and the sign-in has not succeeded."""


def _to_stderr(line: str) -> None:
    print(f"co-scientist-local: {line}", file=sys.stderr)


class StateLater:
    """Stands where a State goes while the sign-in is still running.

    The stdio program used to exchange its key and sign in before it built the
    tool list, so a host waited 1 to 5 s for the answer to `initialize`
    (feedback d0a26560b703, from a live agy session). Nothing in `initialize`
    or `tools/list` needs the project.

    What it did and did not do, seen under agy 1.6.1 the day it shipped: the
    program answered 1.4 s after the first message, where it had taken 2.9 s.
    The first turn still had no tools — it was sent 4.4 s AFTER the tool list
    was in agy's hands. agy takes its list of ready servers when the message
    is sent, before it starts this program, so nothing done here reaches that
    turn; the note in AGENTS.md is what covers it. The shorter start, on
    every host, is what this is for.

    So the tool list is built round this object, the sign-in runs on a thread
    beside it (`start`), and the first read of anything on it waits for that.

    A sign-in that fails does not stop the program any more. Every read then
    raises `NotSignedIn` with the reason, which the host shows as the tool's
    error — where it used to be a program that never came up and a line on a
    stderr most hosts do not show. A failure that can pass (the network, the
    service) is tried again by a later read, not more often than
    `retry_after`; one that cannot (`final`: a refused key, a missing setting)
    is not, because nothing changes it short of a restart.

    Only attribute reads and writes are passed on. It is not a dataclass, so
    `dataclasses.replace` does not take it — a copy with something changed is
    made with `with_changes`, below, and by nothing else: the cross-project
    readers copied it by hand and answered "replace() should be called on
    dataclass instances" in every stdio session for a day (2026-12-22 to 23,
    feedback bc013a3df81e), while their tests, which hold a real State, passed.
    """

    _OWN = ("_make", "_why", "_then", "_final", "_say", "_clock", "_retry_after",
            "_lock", "_state", "_failed", "_failed_at", "_is_final")

    def __init__(self, make: "Callable[[], State]", *, why: "Callable[[BaseException], str]" = str,
                 then: "Callable[[State], None] | None" = None,
                 final: "Callable[[BaseException], bool]" = lambda exc: False,
                 say: "Callable[[str], None]" = _to_stderr,
                 retry_after: float = 30.0, clock: "Callable[[], float]" = time.monotonic) -> None:
        own = object.__setattr__
        own(self, "_make", make)
        own(self, "_why", why)
        own(self, "_then", then)
        own(self, "_final", final)
        own(self, "_say", say)
        own(self, "_clock", clock)
        own(self, "_retry_after", retry_after)
        own(self, "_lock", threading.Lock())
        own(self, "_state", None)
        own(self, "_failed", None)
        own(self, "_failed_at", 0.0)
        own(self, "_is_final", False)

    # -- making it --------------------------------------------------------

    def start(self) -> threading.Thread:
        """Begin the sign-in on a thread of its own; a failure is said, not raised."""
        def run() -> None:
            try:
                self.resolve()
            except NotSignedIn:
                pass                      # said already, and each tool call says it again

        thread = threading.Thread(target=run, name="sign-in", daemon=True)
        thread.start()
        return thread

    def peek(self) -> "State | None":
        """The State if it has been made. Never waits and never makes it."""
        return self._state

    def resolve(self) -> State:
        """The State: made now if nobody has, waited for if somebody is."""
        state = self._state
        if state is not None:
            return state
        with self._lock:
            if self._state is not None:
                return self._state
            if self._failed is not None and (
                    self._is_final or self._clock() - self._failed_at < self._retry_after):
                raise NotSignedIn(self._failed)
            try:
                state = self._make()
            except Exception as exc:  # noqa: BLE001 — whatever it was, it is the answer to every tool call
                is_final = bool(self._final(exc))
                reason = self._why(exc)
                what_now = ("Nothing a tool call does changes that: correct it and restart "
                            "the session." if is_final else
                            f"It is tried again by a later call, at most every "
                            f"{self._retry_after:.0f} s.")
                message = (f"Scivo is not signed in, so no tool can reach the project: "
                           f"{reason} {what_now}")
                own = object.__setattr__
                own(self, "_failed", message)
                own(self, "_failed_at", self._clock())
                own(self, "_is_final", is_final)
                self._say(f"{reason} The program stays up; every tool call answers with this "
                          + ("until the session is restarted." if is_final
                             else "until a later call signs in."))
                raise NotSignedIn(message) from None
            object.__setattr__(self, "_state", state)
            object.__setattr__(self, "_failed", None)
        if self._then is not None:
            try:
                self._then(state)
            except Exception as exc:  # noqa: BLE001 — what follows a sign-in must not undo it
                self._say(f"a step after sign-in failed ({type(exc).__name__}: {exc}); "
                          "the session is signed in and goes on")
        return state

    # -- standing for it --------------------------------------------------

    def __getattr__(self, name: str):
        # Reached only for names this class does not define.
        if name.startswith("__") and name.endswith("__"):
            raise AttributeError(name)    # copy, pickle and friends probe these: not a reason to sign in
        return getattr(self.resolve(), name)

    def __setattr__(self, name: str, value) -> None:
        if name in StateLater._OWN:
            object.__setattr__(self, name, value)
        else:
            setattr(self.resolve(), name, value)

    def __repr__(self) -> str:
        state = self._state
        if state is None:
            return "<StateLater: not signed in yet>"
        return f"<StateLater: project {state.project_id}>"


def with_changes(state: "State | StateLater", **changes) -> State:
    """A copy of the session's state with these fields changed — another
    project, a backend that refuses writes. The one way to make such a copy.

    It takes the stand-in as well as a State: for a `StateLater` it waits for
    the sign-in like any other read, and raises `NotSignedIn` with the reason
    when there is none. The state given is not changed."""
    real = state
    while isinstance(real, StateLater):       # one inside another, in a test
        real = real.resolve()
    return dataclasses.replace(real, **changes)
