"""`scivo update` for an install that has no harness.

The harness has had `scivo update` since it shipped. Every other install —
Claude Code, Codex, Pi, Antigravity CLI — had `~/.scivo/bin/python -m
co_scientist_local update`, a line nobody types from memory ("저 명령을
사람들이 못쓸거 같음", 2026-12-21). The decision that day: the same two words
for everyone.

So this package carries a small command of its own, `scivo-update`, and where
no harness is installed it is linked onto the PATH as `scivo`. Called that
way it does one thing, `scivo update`, and says so for anything else. The
harness's installer links its own `scivo` over it; nothing here ever writes
over a `scivo` that is not this one.
"""
from __future__ import annotations

import os
import pathlib
import shutil
import sys

SHIM = "scivo-update"          # the console script of this package (pyproject)
NAME = "scivo"                 # what it is called on the PATH

HELP = """\
scivo update     update the Scivo MCP and its skills. Run it in your project
                 folder, then restart your session.
scivo update --check
                 say what is installed and what would run; change nothing.

This `scivo` only updates. The Scivo terminal — the chat you start by typing
`scivo` — is a separate program: the dashboard's Setup tab installs it (the
scivo harness choice), and it then takes this command over.
"""


def main(argv: list[str] | None = None) -> int:
    """`scivo update …` and `scivo-update …` are the same thing."""
    from . import update

    argv = list(sys.argv if argv is None else argv)
    called = os.path.basename(argv[0]) if argv else NAME
    args = argv[1:]
    if called == SHIM:
        return update.cli(args, prog=SHIM)
    if args[:1] == ["update"]:
        return update.cli(args[1:], prog=f"{NAME} update")
    if not args or args[0] in ("-h", "--help", "help"):
        print(HELP, end="")
        return 0
    print(f"{NAME}: `{args[0]}` is not something this command does.\n", file=sys.stderr)
    print(HELP, end="", file=sys.stderr)
    return 2


def run() -> None:              # the console-script entry point
    sys.exit(main())


def _installed_not_editable() -> bool:
    """True only for a package pip installed as files. An editable install is
    a developer's checkout, and a test run is one too: neither should put a
    command on the user's PATH."""
    # The same test `version_check.runtime_info` makes, without its other work:
    # a checkout has its pyproject beside the package, a pip install does not.
    pkg_dir = pathlib.Path(__file__).resolve().parent
    return not (pkg_dir.parent / "pyproject.toml").exists()


def ensure_link(prefix: pathlib.Path | str | None = None,
                home: pathlib.Path | str | None = None,
                *, installed: bool | None = None) -> dict:
    """Make `~/.local/bin/scivo` point at this environment's `scivo-update`,
    where that is ours to do. Returns `{state, link, why?, on_path}` with
    `state` one of made / there / not made.

    Not made when: the harness is installed in this environment (its `scivo`
    is the real one and its installer links it), a `scivo` that is not ours is
    already at that path, this is an editable install, or the system has no
    symlinks to give. Never replaces anything but a link that points nowhere.
    """
    prefix = pathlib.Path(prefix or sys.prefix)
    home = pathlib.Path(home) if home else pathlib.Path.home()
    link = home / ".local" / "bin" / NAME
    shim = prefix / "bin" / SHIM
    out: dict = {"link": str(link), "on_path": False}

    def reached() -> bool:
        # Whether typing `scivo` gets to this link — asked of the shell's own
        # lookup, after the link is there. (Under a host that hands the server
        # no PATH this is False, and nothing at server start reads it.)
        found = shutil.which(NAME)
        try:
            return bool(found) and pathlib.Path(found).parent.resolve() == link.parent.resolve()
        except OSError:
            return False

    def no(why: str) -> dict:
        return {**out, "state": "not made", "why": why}

    if os.name != "posix":
        return no("not a system this is linked on")
    if not (_installed_not_editable() if installed is None else installed):
        return no("an editable install: a developer's checkout puts nothing on the PATH")
    if not shim.exists():
        return no(f"{shim} is not there")
    if (prefix / "bin" / NAME).exists():
        return no("the scivo harness is installed in this environment; `scivo` is its command")
    try:
        if link.is_symlink():
            if link.exists():
                same = link.resolve() == shim.resolve()
                return ({**out, "state": "there", "on_path": reached()} if same
                        else no("another `scivo` is already at that path"))
            link.unlink()               # points nowhere: an environment that is gone
        elif link.exists():
            return no("another `scivo` is already at that path")
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(shim)
    except OSError as e:
        return no(f"{type(e).__name__}: {e}")
    return {**out, "state": "made", "on_path": reached()}


def ensure_link_quietly() -> None:
    """For server startup: an install from before this command existed gets it
    at the first start after its update, with nobody doing anything. Never
    raises; says one line on stderr when it made the link."""
    try:
        res = ensure_link()
    except Exception:           # never break server startup
        return
    if res.get("state") == "made":
        print(f"co-scientist-local: `scivo update` is now a command ({res['link']})",
              file=sys.stderr)
