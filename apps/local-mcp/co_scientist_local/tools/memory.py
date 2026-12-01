"""Per-project memory — durable project knowledge in Firestore.

A co-scientist project accumulates 'soft' knowledge that the structured
data (papers, sections, reviews, figures) doesn't capture: the user's
writing preferences, decisions taken and why, approaches tried and
rejected, domain gotchas, target-journal history.

This module stores that as a single markdown document at
  /projects/{pid}/memory/main
so it survives a machine change / reinstall, is shared across the
project, and is visible + editable in the dashboard's Memory tab.

It is the cloud-backed *source of truth* for project knowledge — the
agent guide directs the agent to read it at session start and append to
it. (Claude Code's own local auto-memory is a separate harness feature;
project knowledge belongs here.)
"""
from __future__ import annotations

from ..state import State
from ..util import now_iso

_MEMORY_DOC = ("memory", "main")
# Project-specific skills/playbooks the user defines in the Memory tab. Read at
# session start alongside memory; a lightweight, project-scoped complement to
# the built-in Claude Code skills (no on-disk install / relaunch needed).
_SKILLS_DOC = ("memory", "skills")


class StaleCopy(ValueError):
    """A whole-document replacement was refused: what is stored is not what
    this session last read. Nothing was written."""


# The two documents, and the words a refusal uses for each.
_KINDS = {
    _MEMORY_DOC: ("project memory", "get_project_memory",
                  " To add one fact, append_project_memory needs no read."),
    _SKILLS_DOC: ("project playbook", "get_project_skills", ""),
}
_SHOWN_LINES = 3       # of what would be lost, in a refusal
_SHOWN_CHARS = 160     # of each


def _read(state: State, doc: tuple) -> dict:
    stored = state.backend.get_doc(state.project_path(*doc))
    return _shown(state, doc, stored)


def _shown(state: State, doc: tuple, stored: dict | None) -> dict:
    """What a tool returns of the document — and, because the session has now
    seen it, the copy a later replacement is checked against."""
    stored = stored or {}
    state.read_copies[state.project_path(*doc)] = stored.get("content", "")
    return {
        "content": stored.get("content", ""),
        "updated_at": stored.get("updated_at"),
        "updated_by": stored.get("updated_by"),
    }


def _lines(text: str) -> list[str]:
    return [line.strip() for line in (text or "").splitlines() if line.strip()]


def _refusal(doc: tuple, stored: dict, known: str | None, proposed: str) -> str:
    what, reader, also = _KINDS[doc]
    text = stored.get("content", "")
    when = stored.get("updated_at") or "at a time it does not record"
    who = stored.get("updated_by") or "someone it does not name"
    if known is None:
        n = len(_lines(text))
        return (
            f"NOT WRITTEN: this session has not read the {what}, and replacing "
            f"a document it has not read discards what is in it — {n} "
            f"line{'s' if n != 1 else ''}, last written {when} by {who}. Call "
            f"{reader} first and make your change to the text it returns.{also}")
    have = set(_lines(known)) | set(_lines(proposed))
    lost = [line for line in _lines(text) if line not in have]
    if lost:
        shown = "; ".join(
            repr(line[:_SHOWN_CHARS] + ("…" if len(line) > _SHOWN_CHARS else ""))
            for line in lost[:_SHOWN_LINES])
        more = f" and {len(lost) - _SHOWN_LINES} more" if len(lost) > _SHOWN_LINES else ""
        would = (f"Your text does not have {len(lost)} "
                 f"line{'s' if len(lost) != 1 else ''} added since: {shown}{more}.")
    else:
        would = ("Lines were removed or reworded since, and your text would put "
                 "the earlier wording back.")
    return (
        f"NOT WRITTEN: the {what} changed after this session last read it "
        f"(written {when} by {who}). {would} Call {reader}, make your change "
        f"to the text it returns, and send that.{also}")


def _replace(state: State, doc: tuple, content: str) -> dict:
    """Replace the document — if what is stored is still what this session
    last read. Checked inside the write, not before it: another session's
    write can land between a check and a write made as two steps."""
    path = state.project_path(*doc)
    known = state.read_copies.get(path)
    now = now_iso()

    def change(stored: dict | None) -> dict:
        stored = stored or {}
        text = stored.get("content", "")
        if known is None:
            # Never read here. An empty document has nothing to lose.
            if text.strip():
                raise StaleCopy(_refusal(doc, stored, None, content))
        elif text != known:
            raise StaleCopy(_refusal(doc, stored, known, content))
        return {
            "content": content,
            "created_at": stored.get("created_at", now),
            "updated_at": now,
            "updated_by": "claude",
        }

    return _shown(state, doc, state.backend.swap_doc(path, change))


def get_project_memory(state: State) -> dict:
    """Return the project memory: {content, updated_at, updated_by}.
    `content` is "" when nothing has been recorded yet."""
    return _read(state, _MEMORY_DOC)


def update_project_memory(state: State, content: str) -> dict:
    """Replace the whole project memory document with `content`. Raises
    StaleCopy, writing nothing, when the stored text is not the text this
    session last read."""
    return _replace(state, _MEMORY_DOC, content)


def get_project_skills(state: State) -> dict:
    """Return the project's user-defined skills/playbooks:
    {content, updated_at, updated_by}. `content` is "" when none set.

    These are freeform, project-scoped instructions the user wrote in the
    dashboard's Memory tab — read them at session start and follow them for
    this project (they complement, not replace, the built-in skills)."""
    return _read(state, _SKILLS_DOC)


def update_project_skills(state: State, content: str) -> dict:
    """Replace the whole project-skills document with `content`. Raises
    StaleCopy under the same rule as the memory."""
    return _replace(state, _SKILLS_DOC, content)


def append_project_memory(state: State, note: str) -> dict:
    """Append `note` to the project memory as a new line. Read and write are
    one step, so two sessions appending at once both keep their lines; it
    needs no read first, because it removes nothing."""
    if not note or not note.strip():
        raise ValueError("note is empty")
    note = note.strip()
    now = now_iso()

    def change(stored: dict | None) -> dict:
        stored = stored or {}
        current = stored.get("content", "")
        return {
            "content": f"{current.rstrip()}\n{note}" if current.strip() else note,
            "created_at": stored.get("created_at", now),
            "updated_at": now,
            "updated_by": "claude",
        }

    path = state.project_path(*_MEMORY_DOC)
    return _shown(state, _MEMORY_DOC, state.backend.swap_doc(path, change))
