"""Reference materials: user-uploaded source files shared across a project.

These are the files a user drops into the dashboard for the agent to consult
while working — PDFs to read, datasets to analyze, prior drafts, notes, images.
They are PROJECT-level (shared by every paper in the project), distinct from
`references` (the bibliography of cited works): a material is a *file*, a
reference is a *citation*.

Paths:
    doc:  projects/{pid}/materials/{material_id}
    blob: projects/{pid}/materials/{material_id}__{filename}

The doc carries metadata (filename, content_type, size_bytes, description) and
a `blob_path`; the bytes live in Storage. `get_material` streams the bytes back
to the local disk so Claude Code can open the file directly.
"""
from __future__ import annotations

import pathlib
import re
import unicodedata

from ..backends.base import NotFound
from ..state import State
from ..util import new_id, now_iso
from .activity import log_timeline

# Filenames are user-supplied; keep only a safe basename for the blob key.
# Preserve Unicode letters/digits (Hangul etc.) — GCS/Storage object names
# are UTF-8, so only truly path-unsafe chars (spaces, slashes, punctuation)
# need replacing. Stripping all non-ASCII collapsed Korean names to "__md"
# (dev-todo P0-2).
_UNSAFE = re.compile(r"[^\w.\-]+", re.UNICODE)


def _nfc(name: str) -> str:
    """Compose a filename to NFC.

    A Korean name uploaded from macOS arrives NFD (decomposed jamo). Writing it
    to disk as-is produces a file whose bytes no shell command, heredoc or
    retyped Python literal will match, because everything downstream composes to
    NFC — so the path we HAND BACK does not open the file we just wrote. glob
    finds it (it returns the on-disk bytes), open() does not, and the errors
    point somewhere else entirely: python-pptx says "Package not found", which
    reads as a corrupt upload rather than an encoding mismatch. Four tool calls
    went into that (feedback f3e578291be4), and with Korean-named materials it
    would have recurred on every download.

    NFC is what Linux tooling assumes, so composing at the boundary makes the
    returned path and the on-disk name the same bytes."""
    return unicodedata.normalize("NFC", name or "")


def _safe_filename(name: str) -> str:
    base = pathlib.PurePosixPath(_nfc(name)).name or "file"
    cleaned = _UNSAFE.sub("_", base).strip("._") or "file"
    return cleaned[:120]


def _materials_collection(state: State) -> str:
    return state.project_path("materials")


def _material_path(state: State, material_id: str) -> str:
    return state.project_path("materials", material_id)


# ── the timeline ─────────────────────────────────────────────────────────────
# A file added, changed or removed is a change someone else working in the
# project has to be able to find out about without being told (feedback
# f235c4b90a1c). Each is one entry, written after the change has happened.

def log_added(state: State, doc: dict) -> None:
    log_timeline(state, event_type="material_added", title=doc.get("filename"),
                 detail={"material_id": doc.get("material_id"),
                         "size_bytes": doc.get("size_bytes")})


def log_updated(state: State, doc: dict, changed: list[str]) -> None:
    """`changed` names what is different: "file", "note", "papers"."""
    log_timeline(state, event_type="material_updated", title=doc.get("filename"),
                 detail={"material_id": doc.get("material_id"), "changed": changed})


# ── which papers a material is used in ───────────────────────────────────────
# A material belongs to the project, so a project with several papers had one
# flat list of files and no record of which were whose (user, 2026-12-17).
# `papers` on the record is a list of the project's paper slugs: sorted, each
# once. A tag says the file is USED in that paper — set by whoever puts it to
# use, never by opening it.

def _slugs(given) -> list[str]:
    if given is None:
        return []
    if isinstance(given, str):      # one slug, not its letters
        given = [given]
    return sorted({str(s).strip() for s in given if str(s).strip()})


def tags_of(doc: dict) -> list[str]:
    """The papers a stored material is tagged with; none for a record from
    before the field existed."""
    return _slugs(doc.get("papers"))


# Which of those tags the connector put on: a sorted list of slugs, kept on
# the record as `papers_via_connector`. The connector may take such a tag off
# again and no other (feedback 87c2cb9452d3). A tag a session or the dashboard
# sets or takes off leaves the list — it stands on their word from then on.
VIA_CONNECTOR = "papers_via_connector"


def tags_via_connector(doc: dict) -> list[str]:
    """The tags on a stored material that the connector put on. A slug in the
    mark that is not a tag any more is not one: a dashboard tab from before
    the mark existed takes a tag off without touching it."""
    tags = set(tags_of(doc))
    return [s for s in _slugs(doc.get(VIA_CONNECTOR)) if s in tags]


def _papers_of_project(state: State) -> list[str]:
    return sorted(slug for slug, _ in state.backend.list_collection(
        state.project_path("papers")))


def _checked(state: State, given) -> list[str]:
    """`given` as slugs, every one a paper of this project — or a refusal
    that names the ones that are not and the ones there are."""
    wanted = _slugs(given)
    if not wanted:
        return []
    known = _papers_of_project(state)
    unknown = [s for s in wanted if s not in known]
    if unknown:
        raise ValueError(
            f"{', '.join(repr(s) for s in unknown)} "
            f"{'is not a paper' if len(unknown) == 1 else 'are not papers'} of this "
            "project, so nothing was changed. A material is tagged with a paper's "
            "slug; this project's are: "
            + (", ".join(known) if known else "none — it has no paper yet") + ".")
    return wanted


def tag_papers(state: State, material_id: str, *, add=None, remove=None,
               _connector: bool = False) -> list[str]:
    """Add and take off paper tags on one material; returns the tags it has
    afterwards. Only the tags are written, and only when they change — the
    file's own date stays the date of the file."""
    return update_material(state, material_id, add_papers=add, remove_papers=remove,
                           _connector=_connector)["papers"]


def add_material(
    state: State,
    *,
    local_path: str,
    ai_note: str | None = None,
    description: str | None = None,
    overwrite: bool = False,
    papers=None,
) -> dict:
    """Upload a local file as a project reference material.

    Each material carries TWO separate notes, kept apart on purpose:
      - `user_note` — the user's own note, written ONLY from the dashboard.
        Agents must NEVER write or overwrite it.
      - `ai_note` — the agent's metadata about the file (what it is, columns,
        how it's relevant). Set it here or later with `update_material`.
    `description` is a legacy alias for `ai_note`.

    `papers`: the slugs of the papers this file is used in. Each has to be a
    paper of this project; a slug that is not refuses the call before anything
    is stored.

    `overwrite=True`: if a material with this filename already exists, replace
    its FILE in place — same `material_id`, so a published page's
    `source_material_id` and any other reference keep pointing at it, and the
    tab shows one row with a new date instead of a new row (feedback
    1c1417e51614). Two same-named materials → refused; name the id with
    `update_material(local_path=)` instead."""
    p = pathlib.Path(local_path)
    if not p.is_file():
        raise FileNotFoundError(f"material file not found: {local_path}")
    tags = _checked(state, papers)   # before anything is stored

    if overwrite:
        same = [m for m in list_materials(state) if m.get("filename") == _nfc(p.name)]
        if len(same) > 1:
            raise ValueError(
                f"{len(same)} materials are named {p.name!r}; say which with "
                "update_material(material_id, local_path=...)")
        if same:
            return update_material(state, same[0]["material_id"], local_path=local_path,
                                   ai_note=ai_note if ai_note is not None else description,
                                   add_papers=tags)

    data = p.read_bytes()
    material_id = new_id()
    # Keep the original UTF-8 name for display; only sanitize the blob key
    # (material_id already makes the key unique, so the safe name is cosmetic).
    filename = _nfc(p.name)
    blob_path = _material_path(state, f"{material_id}__{_safe_filename(p.name)}")
    state.backend.put_blob(blob_path, data)

    note = ai_note if ai_note is not None else description
    now = now_iso()
    doc = {
        "material_id": material_id,
        "filename": filename,
        "content_type": _guess_content_type(filename),
        "size_bytes": len(data),
        "blob_path": blob_path,
        "description": note,   # legacy field (mirrors ai_note for old readers)
        "ai_note": note,       # agent-authored metadata
        "user_note": None,     # user-authored; never set by the agent
        "papers": tags,        # the papers it is used in, by slug
        "uploaded_by": "agent",
        "created_at": now,
        "updated_at": now,
    }
    state.backend.set_doc(_material_path(state, material_id), doc)
    log_added(state, doc)
    return {**doc, "dashboard_url": state.dashboard_url("materials")}


def update_material(
    state: State, material_id: str, *,
    ai_note: str | None = None, local_path: str | None = None,
    add_papers=None, remove_papers=None, _connector: bool = False,
) -> dict:
    """Amend a material in place. `ai_note` sets/replaces the agent's metadata
    note; `local_path` replaces the FILE (new bytes, size, content type and
    filename — the `material_id` and every reference to it stay);
    `add_papers` / `remove_papers` add and take off paper tags, leaving the
    other tags as they are. The user's `user_note` is never read or modified
    here, so the agent can't clobber what the user wrote. Returns the updated
    doc.

    `_connector` is set by the hosted connector and by nothing else: a tag it
    adds is then marked as its own (`papers_via_connector`). Without it, a
    tag named here — added or taken off — stops being the connector's."""
    adding, removing = _slugs(add_papers), _slugs(remove_papers)
    if ai_note is None and local_path is None and not adding and not removing:
        raise ValueError(
            "give ai_note=, local_path=, add_papers= and/or remove_papers=")
    path = _material_path(state, material_id)
    existing = state.backend.get_doc(path)
    if existing is None:
        raise NotFound(f"material {material_id!r} not found")
    # A tag that is added has to be a paper; one that is taken off need not be
    # — the paper may be gone, which is a reason to take it off.
    _checked(state, adding)
    had = tags_of(existing)
    tags = sorted((set(had) | set(adding)) - set(removing))

    fields: dict = {}
    if ai_note is not None:
        fields["ai_note"] = ai_note
        fields["description"] = ai_note
    if local_path is not None:
        p = pathlib.Path(local_path)
        if not p.is_file():
            raise FileNotFoundError(f"material file not found: {local_path}")
        data = p.read_bytes()
        filename = _nfc(p.name)
        # Same blob key when the name is unchanged, so a URL someone holds
        # keeps working; a renamed file gets a new key and the old one goes.
        blob_path = _material_path(state, f"{material_id}__{_safe_filename(p.name)}")
        state.backend.put_blob(blob_path, data)
        if existing.get("blob_path") and existing["blob_path"] != blob_path:
            state.backend.delete_blob(existing["blob_path"])
        fields.update({
            "filename": filename,
            "content_type": _guess_content_type(filename),
            "size_bytes": len(data),
            "blob_path": blob_path,
        })
    if fields:
        # The date is the file's and the note's. A tag is a label on the row:
        # it does not make yesterday's file read "updated today".
        fields["updated_at"] = now_iso()
    if tags != had:
        fields["papers"] = tags
    was_via = tags_via_connector(existing)
    if _connector:      # what it newly put on is its own; what was there is not
        via = set(was_via) | (set(adding) - set(had))
    else:               # put on by a session: the session's from then on
        via = set(was_via) - set(adding)
    via = sorted(via & set(tags))     # and a mark never outlives its tag
    if via != _slugs(existing.get(VIA_CONNECTOR)):
        fields[VIA_CONNECTOR] = via
    if not fields:      # every tag asked for was already there, or already off
        return {**existing, "papers": had}
    state.backend.update_doc(path, fields)
    after = {**existing, **fields, "papers": tags}
    changed = [what for what, given in (("file", local_path), ("note", ai_note),
                                        ("papers", True if tags != had else None))
               if given is not None]
    if changed:         # whose a tag is, changing alone, is not an event
        log_updated(state, {**after, "material_id": material_id}, changed)
    return after


def list_materials(state: State, *, paper: str | None = None) -> list[dict]:
    """List the project's reference materials, newest first — all of them, or
    with `paper=<slug>` the ones tagged as used in that paper. Each carries
    `papers`, the slugs it is tagged with (none for an untagged file).

    A `*.graph.json` entry is a node-edge-node graph, not a file to download:
    read it with `read_graph` to get nodes and edges as data. Those appear in
    the dashboard's Discussion tab rather than in Materials, though they are
    stored here."""
    if paper is not None:
        paper = str(paper).strip()
        if paper not in _papers_of_project(state):
            # Not an empty list: "nothing is tagged with it" and "there is no
            # such paper" call for different next steps.
            known = _papers_of_project(state)
            raise NotFound(
                f"paper {paper!r} not found in this project; its papers are: "
                + (", ".join(known) if known else "none") + ".")
    pairs = state.backend.list_collection(_materials_collection(state))
    mats = []
    for _, data in pairs:
        row = {**data, "papers": tags_of(data)}
        # Which tags the connector put on — only where there are any.
        via = tags_via_connector(data)
        row.pop(VIA_CONNECTOR, None)
        if via:
            row[VIA_CONNECTOR] = via
        mats.append(row)
    if paper is not None:
        mats = [m for m in mats if paper in m["papers"]]
    mats.sort(key=lambda m: m.get("created_at", ""), reverse=True)
    return mats


def get_material(
    state: State,
    material_id: str,
    *,
    dest_dir: str = ".",
    dest_path: str | None = None,
) -> dict:
    """Download a material's bytes to local disk.

    Writes to `dest_path` if given, else `dest_dir`/<original-filename>.
    Returns {path, filename, size_bytes, content_type}.
    """
    doc = state.backend.get_doc(_material_path(state, material_id))
    if doc is None:
        raise NotFound(f"material {material_id!r} not found")
    blob_path = doc.get("blob_path")
    if not blob_path:
        raise NotFound(f"material {material_id!r} has no stored file")
    data = state.backend.get_blob(blob_path)
    if data is None:
        raise NotFound(f"material {material_id!r} blob missing at {blob_path}")

    if dest_path:
        out = pathlib.Path(dest_path).expanduser()
    else:
        # NFC on the way out — see _nfc. A stored name may predate this and be
        # decomposed, so normalising at write time (not only at upload) is what
        # makes the returned path openable for materials already in the project.
        out = pathlib.Path(dest_dir).expanduser() / _nfc(
            doc.get("filename") or material_id)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(data)
    if not out.exists():
        # Cannot happen for a name we composed ourselves, and that is the point:
        # this function used to report success for a path that could not be
        # opened, so the claim is checked rather than assumed.
        raise OSError(f"wrote {out} but it is not openable by that path")
    reply = {
        "path": str(out.resolve()),
        "filename": _nfc(doc.get("filename") or ""),
        "size_bytes": len(data),
        "content_type": doc.get("content_type"),
    }
    # Said here because this is the last moment before the file is read: once
    # its text is in the conversation, a warning is too late (feedback
    # 62d5579b61a7). The kinds come from the page the text was pasted into.
    kinds = [str(k) for k in (doc.get("looks_like_secret") or []) if k]
    if kinds:
        reply["looks_like_secret"] = kinds
        reply["caution"] = (
            f"When this was pasted into Materials it looked like it holds {_listed(kinds)}. "
            "Do not print or quote its content. Look at its shape first (line count, the "
            "first few characters of a line) — and if it is a secret, tell the user: it "
            "belongs in the account's secret store (set_user_secret), and this material "
            "should be deleted once they agree.")
    return reply


def _listed(kinds: list[str]) -> str:
    return kinds[0] if len(kinds) == 1 else f"{', '.join(kinds[:-1])} and {kinds[-1]}"


def delete_material(state: State, material_id: str) -> bool:
    """Delete a material's doc + blob. Returns True if it existed."""
    path = _material_path(state, material_id)
    doc = state.backend.get_doc(path)
    if doc is None:
        return False
    if doc.get("blob_path"):
        state.backend.delete_blob(doc["blob_path"])
    state.backend.delete_doc(path)
    log_timeline(state, event_type="material_removed", title=doc.get("filename"),
                 detail={"material_id": material_id})
    return True


_CONTENT_TYPES = {
    "pdf": "application/pdf",
    "txt": "text/plain",
    "md": "text/markdown",
    "csv": "text/csv",
    "tsv": "text/tab-separated-values",
    "json": "application/json",
    "xml": "application/xml",
    "html": "text/html",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "png": "image/png",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "gif": "image/gif",
    "svg": "image/svg+xml",
    "zip": "application/zip",
}


def _guess_content_type(filename: str) -> str:
    ext = pathlib.PurePosixPath(filename).suffix.lstrip(".").lower()
    return _CONTENT_TYPES.get(ext, "application/octet-stream")
