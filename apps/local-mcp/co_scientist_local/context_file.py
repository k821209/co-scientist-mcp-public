"""The project context file a host reads at session start: CLAUDE.md, AGENTS.md.

Tiny on purpose: the project's identity and the four session-start calls. The
rest — skills, the tool surface, conventions — is `project_guide()`, so it
changes with the package instead of with a file in every project directory.

It carries the project id, which is what a later session compares against the
key's binding: without the file that guard is simply skipped. The one-line
install said it wrote this file and did not, for any host (found 2026-11-16);
only the Setup tab's by-hand steps and `scivo setup` did.
"""
from __future__ import annotations

import pathlib

from . import hosts as _hosts

DASHBOARD = "https://co-scientist-5af1a.web.app"

# The server was `co_scientist` until 2026-09-09. A context file written before
# then tells the model to call `mcp__co_scientist__whoami()` — a tool that no
# longer exists — and the guards for the rename read the CONFIG and not this
# file, so a project with a current .mcp.json and an old CLAUDE.md worked in
# every way except its instructions (feedback e76efd026a3b).
LEGACY_PREFIX = "mcp__co_scientist__"
CURRENT_PREFIX = "mcp__scivo__"
CONTEXT_NAMES = ("CLAUDE.md", "AGENTS.md")
_WALK_UP = 8


def stale_context_files(start: pathlib.Path) -> list[tuple[pathlib.Path, int]]:
    """Context files at `start` and above that still call the old server name,
    with how many calls each makes. A host reads the file from every parent
    directory, so every one is looked at — a current one in the parent does
    not excuse a stale one in the project."""
    found: list[tuple[pathlib.Path, int]] = []
    try:
        start = pathlib.Path(start).resolve()
    except OSError:
        return found
    for directory in [start, *start.parents][:_WALK_UP]:
        for name in CONTEXT_NAMES:
            path = directory / name
            try:
                calls = path.read_text(encoding="utf-8").count(LEGACY_PREFIX)
            except OSError:
                continue
            if calls:
                found.append((path, calls))
    return found


def context_warning(start: pathlib.Path) -> str | None:
    """The line whoami carries when a context file still calls the old name.

    For the hosts that run no session-start hook: the first thing any session
    does is whoami, and this is where it learns that the file telling it what
    to call is out of date — and what to call meanwhile.
    """
    stale = stale_context_files(start)
    if not stale:
        return None
    named = "; ".join(f"{path} ({calls} call{'s' if calls != 1 else ''})" for path, calls in stale)
    return (f"{named} still name{'s' if len(stale) == 1 else ''} the server's old tools, "
            f"`{LEGACY_PREFIX}*`. They do not exist: wherever such a file names one, call the "
            f"`{CURRENT_PREFIX}` tool of the same name. Tell the user to run the Setup tab's "
            "install line again in that directory — it renames the calls and keeps the rest "
            "of the file.")


# What a host needs said in the file itself, because the file is where the
# model reads which tools to call. Under agy the names below are not in its
# tool list at all: a live session (agy 1.6.1, feedback a91b70ce5e8b,
# 2026-12-21) read "Call `mcp__scivo__whoami()`", found no such tool, took the
# server for unconnected and started `python -m co_scientist_local` by hand.
# The caveat printed at install time is read by a person once; this is read by
# the model every session.
HOST_NOTES: dict[str, tuple[str, str]] = {
    # host id: (the word whose presence means the note is already there, the note)
    "agy": ("call_mcp_tool", """**Under Antigravity CLI (`agy`), every tool here is called through `call_mcp_tool`.**
agy does not list this server's tools by name. `mcp__scivo__<tool>(…)` — in
this file, in the guide and in the skills — means
`call_mcp_tool(ServerName="scivo", ToolName="<tool>", Arguments={…})`. agy
starts the server itself from `.agents/mcp_config.json`: do not start
`python -m co_scientist_local` yourself, and do not take `agy mcp list` as
the answer — it shows the global config only, not this folder's.
On the first turn after agy starts, the server may still be starting (a few
seconds) and `call_mcp_tool` may not be in your tool list yet. That is not a
broken connection: do not read logs, the package or `.agents/` to find out
why. Say that Scivo's tools are still loading, and make these calls on the
next turn.
"""),
}
# What the note said before, word for word. A file that carries one of these
# carries OUR paragraph, so it is brought up to date; a paragraph a person
# wrote about the same thing is not one of these and is left alone.
#
# The first agy note said "the server is already connected". On the first turn
# after agy starts that is not yet true — agy sends the turn while the server
# is still starting (2.8 s in the session that timed it, agy 1.6.1,
# 2026-12-22) and freezes that turn's tools — so the model, finding no
# `call_mcp_tool`, went through the package and the logs to find the fault
# (feedback a91b70ce5e8b, the follow-up).
EARLIER_HOST_NOTES: dict[str, tuple[str, ...]] = {
    "agy": ("""**Under Antigravity CLI (`agy`), every tool here is called through `call_mcp_tool`.**
agy does not list this server's tools by name. `mcp__scivo__<tool>(…)` — in
this file, in the guide and in the skills — means
`call_mcp_tool(ServerName="scivo", ToolName="<tool>", Arguments={…})`. The
server is already connected from `.agents/mcp_config.json`: do not start
`python -m co_scientist_local` yourself, and do not take `agy mcp list` as
the answer — it shows the global config only, not this folder's.
""",),
}
_START_HEADING = "## On session start (every session)"


def _host_note(host_id: str | None) -> str:
    note = HOST_NOTES.get(host_id or "")
    return f"{note[1]}\n" if note else ""


def add_host_note(root: pathlib.Path | str, host_id: str | None) -> bool:
    """Put a host's note into a context file that is already there. True when
    the file was changed.

    Only into a file that tells the model to call this server's tools
    (`mcp__scivo__`) and does not carry the note yet: that file is giving an
    instruction the host cannot follow as written. A file carrying the note as
    an earlier build worded it (`EARLIER_HOST_NOTES`) has that paragraph
    replaced. Nothing else in it is touched, and no file is created — a
    project with no context file has no instruction to correct.
    """
    note = HOST_NOTES.get(host_id or "")
    if not note:
        return False
    marker, body = note
    # The file THAT host reads, from the table: agy does not read CLAUDE.md,
    # and Claude Code has no use for agy's note.
    for name in (_hosts.host(host_id).context_file,):
        path = pathlib.Path(root) / name
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        if CURRENT_PREFIX not in text:
            continue
        earlier = next((old for old in EARLIER_HOST_NOTES.get(host_id or "", ()) if old in text), None)
        if earlier is not None:
            # Our own paragraph, as an earlier build wrote it: replaced where it stands.
            try:
                path.write_text(text.replace(earlier, body), encoding="utf-8")
            except OSError:
                continue
            return True
        if marker in text:
            continue
        if _START_HEADING in text:
            head, _, tail = text.partition(_START_HEADING)
            # As a new file has it: heading, the note, then what followed.
            rest = tail.lstrip("\n")
            text = f"{head}{_START_HEADING}\n\n{body}\n{rest}"
        else:
            text = text.rstrip("\n") + "\n\n" + body
        try:
            path.write_text(text, encoding="utf-8")
        except OSError:
            continue
        return True
    return False


def render(project_id: str, *, config: str, context: str, host_id: str | None = None) -> str:
    return f"""# Scivo project

Project id: `{project_id}`
Dashboard: {DASHBOARD}/projects/{project_id}/papers

## On session start (every session)

{_host_note(host_id)}1. Call `mcp__scivo__whoami()` once.
   - Verify the returned `project_id` equals `{project_id}`. If they differ,
     STOP and tell the user — `{config}` and `{context}` were made for
     two different dashboard projects. Have them run the install line from
     the right project's Setup tab again, in this directory.
2. Call `mcp__scivo__project_guide()` for the current skill list,
   tool surface, citation/math/remote conventions. The guide lives in the
   installed package, so this file rarely needs to change — unless a
   session-start notice says the tool names or these calls have changed:
   then run the Setup tab's install line again here, which brings it up to
   date. To update the
   package, run `<python> -m co_scientist_local update` with the
   interpreter `{config}` names — it reads `install_mode` itself and
   does the matching thing (replace a `site-packages` install from git; `git
   pull` an `editable` one, where `pip install --upgrade` is a NO-OP that
   reports success), then re-links the skills. Restart the session either way,
   then confirm with `git_sha`.

**This key is account-wide.** `whoami().key_scope` says the same. It reads
every project this account owns (`list_my_projects`), the account's stored
secrets and its servers registry — not only this project. Never commit it,
never share it as "just this project's key".
3. Call `mcp__scivo__list_papers()` then, for each paper,
   `mcp__scivo__count_open_user_comments(slug)`. If non-zero,
   surface the comments and offer `/paper-revision`.
4. Call `mcp__scivo__count_open_study_questions()`. `from_reader` is
   questions someone left on a study document and is waiting on you —
   read them with `list_study_questions()` and answer with
   `answer_study_question(...)`. `from_agent` is questions a past
   session left for the READER; mention them, don't answer them yourself.
"""


def ensure(root: pathlib.Path, project_id: str | None, *, config: str, context: str,
           host_id: str | None = None) -> dict:
    """Write the file when it is absent; never over one that is there.

    An existing file is the user's — it may hold their own instructions — so
    it is kept, and the reply says whether it names this project: one that
    names another means the mismatch guard will fire, or will not run.

    One thing in it IS changed: a call to the server's old name. That prefix
    can only be a call to a tool that no longer exists, the file is what tells
    the model which tools to call, and re-running this is how an install is
    brought up to date. Everything else in the file is left as it was.

    And one thing is added, for a host that needs it said (`HOST_NOTES`): how
    that host calls the tools the file names. See `add_host_note`.
    """
    path = root / context
    if path.exists():
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            text = ""
        renamed = text.count(LEGACY_PREFIX)
        out: dict = {"file": context}
        if renamed:
            text = text.replace(LEGACY_PREFIX, CURRENT_PREFIX)
            path.write_text(text, encoding="utf-8")
            out["renamed"] = renamed
        out["state"] = ("names another project" if project_id and project_id not in text
                        else "kept")
        noted = add_host_note(root, host_id)
        return {"file": out["file"], "state": out["state"],
                **({"renamed": renamed} if renamed else {}),
                **({"added": f"how {host_id} calls the tools"} if noted else {})}
    if not project_id:
        return {"file": context, "state": "not written: no --project"}
    path.write_text(render(project_id, config=config, context=context, host_id=host_id),
                    encoding="utf-8")
    return {"file": context, "state": "written"}
