"""Analyses (records only).

Each analysis is a named group within a paper (e.g. `pca_analysis`). It
collects scripts + outputs that will be promoted to figures/tables.

Paths:
    doc: projects/{pid}/papers/{slug}/analyses/{name}

This module owns CRUD on the analysis record itself. Execution and output
mapping live alongside it: run records in `runs.py` (`launch_local_job`)
and `ssh_ops.py` (`submit_remote_job`); figure/table promotion in the
figures/tables tools.

Auto-slugifies the supplied name (matches the original `create_analysis`
behavior described in the architecture doc).
"""
from __future__ import annotations

from ..backends.base import NotFound
from ..state import State
from ..util import now_iso, slugify
from .papers import _paper_path


# A project with no paper — a video project, a tooling project — still runs
# jobs, and a job with no run record is the provenance gap every other rule
# here exists to close. Analyses were keyed under a paper, so such a project
# could not register one and raw ssh+nohup was blocked by the harness: video
# jobs could not be launched with a record at all (feedback fb5f2b270d84).
# This sentinel slug scopes an analysis to the PROJECT instead.
PROJECT_SCOPE = "_project"


def is_project_scope(slug: str | None) -> bool:
    return not slug or slug == PROJECT_SCOPE


def analyses_base(state: State, slug: str | None) -> str:
    """The collection an analysis lives in: under its paper, or under the
    project when `slug` is the project-scope sentinel."""
    if is_project_scope(slug):
        return state.project_path("analyses")
    return state.project_path("papers", slug, "analyses")


def iter_analyses(state: State):
    """Every (slug, analysis_name) in the project — each paper's, then the
    project-scoped ones — for the sweeps that walk all runs."""
    for slug, _ in state.backend.list_collection(state.project_path("papers")):
        for name, _ in state.backend.list_collection(
                state.project_path("papers", slug, "analyses")):
            yield slug, name
    for name, _ in state.backend.list_collection(state.project_path("analyses")):
        yield PROJECT_SCOPE, name


def _analysis_path(state: State, slug: str, name: str) -> str:
    return f"{analyses_base(state, slug)}/{name}"


def _ensure_paper(state: State, slug: str) -> None:
    if is_project_scope(slug):
        return
    if state.backend.get_doc(_paper_path(state, slug)) is None:
        raise NotFound(f"paper not found: {slug!r} in project {state.project_id!r}")


def create_analysis(
    state: State,
    slug: str,
    *,
    name: str,
    description: str | None = None,
    status: str = "active",
) -> dict:
    _ensure_paper(state, slug)
    if not name or not name.strip():
        raise ValueError("name is required")
    norm_name = slugify(name) or name.strip()
    path = _analysis_path(state, slug, norm_name)
    if state.backend.get_doc(path) is not None:
        raise ValueError(f"analysis {norm_name!r} already exists for {slug!r}")
    now = now_iso()
    doc = {
        "name": norm_name,
        "description": description,
        "status": status,
        "created_at": now,
        "updated_at": now,
    }
    state.backend.set_doc(path, doc)
    given = name.strip()
    if given != norm_name:
        # Said, not stored. The name came back changed with nothing saying so,
        # and the folder a job is given on a server is named after the STORED
        # one: the author kept `stageA-pretrain` on the laptop, the server had
        # `stagea-pretrain`, and every path typed by hand after that pointed
        # at a folder that was not there (feedback 0f8a11a98a38).
        return {**doc, "given_name": given, "note": renamed_note(given, norm_name)}
    return doc


def renamed_note(given: str, stored: str) -> str:
    return (f"stored as {stored!r}, not {given!r}: an analysis is kept under its name in "
            "lower case, with hyphens for spaces and punctuation. Every tool takes either "
            f"spelling. A folder made for it on a server is analysis/{stored} — name the "
            "local folder the same, or the two paths differ and one written by hand in the "
            "other spelling finds nothing.")


def other_spellings(stored: str, *used: str | None) -> list[str]:
    """Which of the names the caller used are this analysis's name in another
    spelling — the ones that become `stored` and are not it. A name that is
    something else altogether (a `local_dir` called `src`) is not one."""
    out: list[str] = []
    for name in used:
        name = (name or "").strip()
        if name and name != stored and slugify(name) == stored and name not in out:
            out.append(name)
    return out


def resolve_analysis(state: State, slug: str, name: str) -> str:
    """The id an analysis is STORED under, from whatever the caller calls it.

    `create_analysis` slugifies the name it is given — "civitai 분석" is stored
    as "civitai-분석" — and every other entry point looked the name up
    verbatim, so the author's own string failed with "analysis not found" on
    the very next call. The session that hit it worked out that it had to
    slugify by hand and retried; nothing in the error said so
    (feedback bdd2d6dc8798).

    Verbatim first, then slugified: a name stored before the slugifying
    existed still resolves. Raises NotFound naming both forms tried.
    """
    for candidate in (name, slugify(name or "")):
        if candidate and state.backend.get_doc(
                _analysis_path(state, slug, candidate)) is not None:
            return candidate
    slugged = slugify(name or "")
    extra = f" (also tried {slugged!r})" if slugged and slugged != name else ""
    raise NotFound(f"analysis {name!r} not found for {slug!r}{extra}")


def update_analysis(
    state: State,
    slug: str,
    name: str,
    *,
    description: str | None = None,
    status: str | None = None,
) -> dict:
    _ensure_paper(state, slug)
    path = _analysis_path(state, slug, resolve_analysis(state, slug, name))
    fields: dict = {"updated_at": now_iso()}
    if description is not None: fields["description"] = description
    if status is not None: fields["status"] = status
    state.backend.update_doc(path, fields)
    return state.backend.get_doc(path)


def get_analysis(state: State, slug: str, name: str) -> dict:
    _ensure_paper(state, slug)
    return state.backend.get_doc(
        _analysis_path(state, slug, resolve_analysis(state, slug, name)))


def list_analyses(state: State, slug: str, *, status: str | None = None) -> list[dict]:
    """List analyses sorted by created_at desc. Optional status filter."""
    _ensure_paper(state, slug)
    pairs = state.backend.list_collection(analyses_base(state, slug))
    items = [data for _, data in pairs]
    if status is not None:
        items = [a for a in items if a.get("status") == status]
    items.sort(key=lambda a: a.get("created_at", ""), reverse=True)
    return items


def remove_analysis(state: State, slug: str, name: str) -> dict:
    """Delete an analysis record, and leave a line saying so.

    It used to be one `delete_doc` and nothing else. When a user asked where
    an analysis had gone (feedback 7255ed48cfd9 — it turned out to be a
    pipeline, never an analysis), "was it deleted, and when" had no answer
    anywhere: no tombstone, no timeline entry, and the reply was a bare
    `{"deleted": true}`.

    The runs are NOT deleted. They are documents under the analysis and a
    document delete does not reach them, which is the right outcome for a
    record of what was computed: they stay in the Runs tab, which reads runs
    across the whole project. The reply counts them so that is known rather
    than discovered.
    """
    _ensure_paper(state, slug)
    try:
        stored = resolve_analysis(state, slug, name)
    except NotFound:
        # Deleting what is not there stays a quiet False, and writes nothing.
        return {"deleted": False, "runs_left": 0}
    path = _analysis_path(state, slug, stored)
    record = state.backend.get_doc(path) or {}
    try:
        runs_left: int | None = len(state.backend.list_collection(f"{path}/runs"))
    except Exception:  # noqa: BLE001 — the count is a courtesy, the delete is the job
        runs_left = None
    state.backend.delete_doc(path)
    detail = {"name": stored, "runs_left": runs_left,
              "created_at": record.get("created_at"),
              "description": (record.get("description") or "")[:200]}
    from .activity import log_event, log_timeline
    if is_project_scope(slug):
        log_timeline(state, event_type="analysis_deleted",
                     title=f"analysis {stored} deleted", detail=detail)
    else:
        log_event(state, slug, action="analysis_deleted", detail=detail)
    return {"deleted": True, "name": stored, "runs_left": runs_left}


def delete_analysis(state: State, slug: str, name: str) -> bool:
    return remove_analysis(state, slug, name)["deleted"]
