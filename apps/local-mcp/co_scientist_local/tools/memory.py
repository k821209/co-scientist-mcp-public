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

import hashlib

from ..state import State
from ..util import now_iso
from .activity import log_timeline, one_line

_MEMORY_DOC = ("memory", "main")
# Project-specific skills/playbooks the user defines in the Memory tab. Read at
# session start alongside memory; a lightweight, project-scoped complement to
# the built-in Claude Code skills (no on-disk install / relaunch needed).
_SKILLS_DOC = ("memory", "skills")


# What is no longer current is MOVED out of the memory into entries of this
# collection, one document a passage: /projects/{pid}/memory_archive/{id}.
# The id is the day and the first of the text's hash, so a listing sorts by
# date and the same passage archived twice in a day is one entry.
ARCHIVE = "memory_archive"
# How much of the memory a session-start briefing carries (the harness cuts
# there, and reads this number from `get_project_memory`). Notes are appended
# at the END, so on a longer memory the newest were the part nobody was handed.
BRIEFING_CHARS = 6000
# The index — id, date, title, summary — is carried into every session, so a
# line of it has a length. The entry's text has none.
TITLE_MAX = 80
SUMMARY_MAX = 200


class NotMoved(ValueError):
    """A passage was not moved to the archive. The memory is as it was and
    the archive has no entry for it."""


class StaleCopy(ValueError):
    """A whole-document replacement was refused: what is stored is not what
    this session last read. Nothing was written."""


# The two documents, and the words a refusal uses for each.
_KINDS = {
    _MEMORY_DOC: ("project memory", "get_project_memory",
                  " To add one fact, append_project_memory needs no read."),
    _SKILLS_DOC: ("project playbook", "get_project_skills", ""),
}
# What a change to each is called on the timeline, so that someone else working
# in the project can find out the memory moved without being told (feedback
# f235c4b90a1c). The entry says that it changed and by how much; of the text it
# carries one line at most, and only of what was added.
_EVENTS = {_MEMORY_DOC: "memory_updated", _SKILLS_DOC: "playbook_updated"}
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
    was: dict = {}

    def change(stored: dict | None) -> dict:
        stored = stored or {}
        text = stored.get("content", "")
        was["text"] = text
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

    written = state.backend.swap_doc(path, change)
    if content != was.get("text"):
        log_timeline(state, event_type=_EVENTS[doc],
                     detail={"how": "replaced", "chars": len(content),
                             "was": len(was.get("text") or "")})
    return _shown(state, doc, written)


def get_project_memory(state: State) -> dict:
    """Return the project memory: {content, updated_at, updated_by, chars,
    briefing_chars, archive}. `content` is "" when nothing has been recorded
    yet; `archive` is the index of what was moved out of it, newest first.
    A `note` is there only when the memory is longer than a briefing carries."""
    out = _read(state, _MEMORY_DOC)
    out["chars"] = len(out["content"])
    out["briefing_chars"] = BRIEFING_CHARS
    out["archive"] = _index(state)
    if out["chars"] > BRIEFING_CHARS:
        out["note"] = (
            f"The memory is {out['chars']:,} characters and a session-start "
            f"briefing carries the first {BRIEFING_CHARS:,}: notes are appended "
            "at the end, so the newest are the part a session is not handed. "
            "Move what is no longer current into the archive with "
            "archive_project_memory (where that tool is offered) — one passage "
            "at a time, and show the user what you would move before moving it. "
            "Nothing is deleted: an entry is read back with read_memory_archive.")
    return out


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
    written = state.backend.swap_doc(path, change)
    log_timeline(state, event_type=_EVENTS[_MEMORY_DOC], title=one_line(note),
                 detail={"how": "appended", "chars": len(note)})
    return _shown(state, _MEMORY_DOC, written)


# ── the archive ─────────────────────────────────────────────────────────────

def _given(name: str, value: str) -> str:
    value = (value or "").strip()
    if not value:
        raise ValueError(f"{name} is empty")
    return value


def _one_line(name: str, value: str, limit: int) -> str:
    value = _given(name, value)
    if "\n" in value:
        raise ValueError(f"{name} is one line — it is what the index shows for "
                         "the entry; the text itself goes in `passage`")
    if len(value) > limit:
        raise ValueError(f"{name} is {len(value)} characters; the index carries "
                         f"at most {limit} for it")
    return value


def _where(text: str, passage: str, changed: bool) -> int:
    """Where the passage starts in the memory — or NotMoved, when it is not
    there exactly once. `changed` says the memory was written by someone else
    after this move began, which is a different thing to be told."""
    found = text.count(passage)
    if found == 1:
        return text.index(passage)
    since = ("the memory changed while the passage was being moved, and the "
             "passage is now " if changed else "the passage is ")
    if found == 0:
        return _not_moved(
            f"{since}not in the stored memory. It has to be verbatim — "
            "get_project_memory returns the text as it stands.")
    return _not_moved(
        f"{since}in the stored memory in {found} places, and a move takes "
        "one. Send a longer passage that is there once.")


def _not_moved(why: str) -> int:
    raise NotMoved(f"NOT MOVED: {why} Nothing was written.")


def _without(text: str, start: int, end: int, leave: str) -> str:
    """The memory with text[start:end] taken out. `leave` goes exactly where
    it was. With nothing left behind, the blank lines on the two sides of the
    gap become the larger of the two — and no line of the rest is touched."""
    before, after = text[:start], text[end:]
    if leave:
        return before + leave + after
    head, tail = before.rstrip("\n"), after.lstrip("\n")
    if not head:
        return tail
    if not tail:
        return head
    gap = max(len(before) - len(head), len(after) - len(tail))
    return head + "\n" * gap + tail


def _row(entry_id: str, doc: dict) -> dict:
    return {
        "id": entry_id,
        "archived_at": doc.get("archived_at"),
        "title": doc.get("title", ""),
        "summary": doc.get("summary", ""),
        "chars": doc.get("chars", len(doc.get("content", ""))),
    }


def _index(state: State) -> list[dict]:
    rows = [_row(entry_id, doc)
            for entry_id, doc in state.backend.list_collection(state.project_path(ARCHIVE))]
    return sorted(rows, key=lambda r: (r["archived_at"] or "", r["id"]), reverse=True)


def archive_project_memory(state: State, passage: str, title: str, summary: str,
                           leave: str = "") -> dict:
    """Move `passage` out of the memory into an archive entry of its own.

    The entry is written first and the memory second, so a failure between
    the two leaves the passage in both places and never in neither; when the
    second step is refused the entry is taken back. The memory step is one
    read-and-write, so lines another session added meanwhile are kept.

    Not a read: the session's copy of the memory is not refreshed, so a whole
    replacement built on the text from before the move is still refused."""
    passage = _given("passage", passage)
    title = _one_line("title", title, TITLE_MAX)
    summary = _one_line("summary", summary, SUMMARY_MAX)
    leave = (leave or "").strip()

    main = state.project_path(*_MEMORY_DOC)
    _where((state.backend.get_doc(main) or {}).get("content", ""), passage, changed=False)

    now = now_iso()
    digest = hashlib.sha256(passage.encode("utf-8")).hexdigest()
    entry_id = f"{now[:10]}-{digest[:8]}"
    path = state.project_path(ARCHIVE, entry_id)
    was_there = state.backend.get_doc(path) is not None
    entry = {
        "title": title, "summary": summary, "content": passage,
        "chars": len(passage), "sha256": digest,
        "archived_at": now, "archived_by": "claude", "from": "/".join(_MEMORY_DOC),
    }
    state.backend.set_doc(path, entry)

    sizes: dict = {}

    def change(stored: dict | None) -> dict:
        stored = stored or {}
        text = stored.get("content", "")
        start = _where(text, passage, changed=True)
        new = _without(text, start, start + len(passage), leave)
        sizes.update(chars=len(new), was=len(text))
        return {
            "content": new,
            "created_at": stored.get("created_at", now),
            "updated_at": now,
            "updated_by": "claude",
        }

    try:
        state.backend.swap_doc(main, change)
    except Exception:
        if not was_there:
            state.backend.delete_doc(path)
        raise
    log_timeline(state, event_type="memory_archived", title=title,
                 detail={"entry_id": entry_id, "chars": len(passage)})
    return {"entry": _row(entry_id, entry), "memory": dict(sizes)}


def list_memory_archive(state: State) -> dict:
    """The archive's index, newest first: {count, entries: [{id, archived_at,
    title, summary, chars}]}. No entry's text — that is `read_memory_archive`."""
    rows = _index(state)
    return {"count": len(rows), "entries": rows}


def read_memory_archive(state: State, entry_id: str) -> dict:
    """One archive entry, whole: its index line plus `content`."""
    entry_id = _given("entry_id", entry_id)
    doc = state.backend.get_doc(state.project_path(ARCHIVE, entry_id))
    if doc is None:
        n = len(_index(state))
        raise ValueError(
            f"no archive entry {entry_id!r} in this project — list_memory_archive "
            f"shows the {n} entr{'y' if n == 1 else 'ies'} there {'is' if n == 1 else 'are'}")
    return {**_row(entry_id, doc), "archived_by": doc.get("archived_by"),
            "content": doc.get("content", "")}
