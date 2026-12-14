"""Activity log + project timeline.

Two feeds, both surfaced on the dashboard so the human collaborator can see
what's happening without diving into subcollections:

  - Per-paper activity log:  /projects/{pid}/papers/{slug}/activity_log/{id}
        { action, detail, actor, created_at }
  - Project-level timeline:  /projects/{pid}/timeline/{id}
        { type, title, detail, actor, paper_slug, ts }

`log_event` writes the per-paper entry AND mirrors it into the project
timeline, so the project's Activity tab shows a unified, reverse-chronological
feed across all papers. The timeline also carries explicit todo events and any
ad-hoc notes the agent logs.
"""
from __future__ import annotations

from datetime import datetime, timezone

from ..state import State
from ..util import new_id, now_iso

# The most a title written here from someone's text may hold: one line, enough
# to decide whether to go and read the thing it is about.
TITLE_CHARS = 120


def one_line(text: str, limit: int = TITLE_CHARS) -> str:
    """The first line of `text` that says anything, cut to `limit` with a mark
    where it was cut."""
    line = next((ln.strip() for ln in (text or "").splitlines() if ln.strip()), "")
    line = " ".join(line.split())
    return line if len(line) <= limit else line[: limit - 1].rstrip() + "…"


def _a_moment(value, name: str = "since") -> datetime:
    """`value` as a moment in time. One with no zone is read as UTC, which is
    what every `ts` here is written in."""
    text = value.strip() if isinstance(value, str) else ""
    try:
        if not text:
            raise ValueError
        when = datetime.fromisoformat(text[:-1] + "+00:00" if text[-1] in "zZ" else text)
    except ValueError:
        raise ValueError(
            f"{name}={value!r} is not a time this can read. Give an ISO-8601 time "
            "such as 2026-12-14T10:00:00Z — the `ts` of the last entry you read can "
            "be passed back as it is.") from None
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


def log_timeline(
    state: State,
    *,
    event_type: str,
    title: str | None = None,
    detail: dict | None = None,
    actor: str = "claude",
    paper_slug: str | None = None,
) -> None:
    """Append one entry to the project-level timeline. Best-effort: a failed
    timeline write never blocks the primary operation."""
    try:
        state.backend.set_doc(
            state.project_path("timeline", new_id()),
            {
                "type": event_type,
                "title": title,
                "detail": detail or {},
                "actor": actor,
                "paper_slug": paper_slug,
                "ts": now_iso(),
            },
        )
    except Exception:  # pragma: no cover — non-critical path
        pass


def list_timeline(state: State, limit: int = 50, since: str | None = None) -> list[dict]:
    """Return the most recent timeline entries, newest first. With `since`,
    only those written after that moment — after, not at, so the `ts` of the
    last entry read can be handed back unchanged. An entry whose own time
    cannot be read is kept: showing one that may be old is the smaller error
    than hiding one that may be new."""
    after = _a_moment(since) if since is not None else None
    try:
        items = state.backend.list_collection(state.project_path("timeline"))
    except Exception:  # pragma: no cover — empty collection is fine
        return []
    out = [{"id": i, **d} for i, d in items]
    if after is not None:
        def came_after(entry: dict) -> bool:
            try:
                return _a_moment(entry.get("ts")) > after
            except ValueError:
                return True
        out = [e for e in out if came_after(e)]
    out.sort(key=lambda e: e.get("ts") or "", reverse=True)
    return out[:limit]


def log_event(
    state: State,
    paper_slug: str,
    *,
    action: str,
    detail: dict | None = None,
    actor: str = "claude",
) -> None:
    """Append an activity entry. Best-effort — failures are swallowed so a
    bad activity write never blocks the primary tool operation."""
    now = now_iso()
    try:
        state.backend.set_doc(
            state.project_path(
                "papers", paper_slug, "activity_log", new_id(),
            ),
            {
                "action": action,
                "detail": detail or {},
                "actor": actor,
                "created_at": now,
            },
        )
    except Exception:  # pragma: no cover — non-critical path
        pass

    # Mirror into the project-level timeline so the Activity tab shows a unified
    # feed across all papers.
    log_timeline(
        state, event_type=action, detail=detail, actor=actor, paper_slug=paper_slug,
    )

    # Bump the project's own updated_at so the dashboard can sort projects by
    # recent activity. Guard on existence (the doc is created by the web app)
    # to avoid phantom project docs and NotFound; best-effort, never blocks.
    try:
        project_path = state.project_path()
        if state.backend.get_doc(project_path) is not None:
            state.backend.update_doc(project_path, {"updated_at": now})
    except Exception:  # pragma: no cover — non-critical path
        pass
