"""Publish a page at an unlisted URL, optionally behind passcodes.

    doc: projects/{pid}/publications/{pub_id}
    doc: projects/{pid}/publications/{pub_id}/passcodes/{code_id}
    doc: projects/{pid}/publications/{pub_id}/{collection}/{doc_id}   ← the page's data

The audience is people with no dashboard account: an external reviewer, a
collaborator at another institute. They get a link; the link is the secret.

Three things this module is careful about.

**A passcode is verified against a hash and readable by the owner.** The hash is
what the Cloud Function checks, so the verification path never handles the
plaintext. The plaintext is kept alongside it because the people who can read it
are the project owner and their own MCP — the visitors it protects against are
refused by the security rules, not by the storage format — and an owner who
cannot re-read a code they issued has to revoke and re-send it to a reviewer
mid-task, which costs more than it protects.

**Attribution is server-side.** The code's label rides in the minted token as a
claim, and the security rules require a response's `reviewer` field to equal it.
A page cannot write a response as somebody else, however it is edited.

**Unpublishing is instant and total.** `active: false` is checked when the token
is minted, so revoking a link stops the next visitor even though links already
handed out cannot be recalled.
"""
from __future__ import annotations

import hashlib
import secrets


# A page this small is also kept IN the publication document. The owner's
# dashboard session can read the document straight away (the rules grant
# the owner the project), while the Storage copy needs a per-project token
# exchange through a Cloud Function first — a cold start on every open of
# the control page. Visitors with a passcode still read Storage.
INLINE_MAX_BYTES = 700_000


def _digest(data: bytes) -> dict:
    """What was stored, so a caller can tell a truncated page from a whole
    one: a 110K-token data-URI page handed back through a tool argument can
    lose its tail at a read-page boundary and publish broken, silently
    (feedback b4d8322ce1f5)."""
    return {"size_bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}

from ..backends.base import NotFound
from ..state import State
from ..util import new_id, now_iso

# PBKDF2-HMAC-SHA256. The verifier in the Cloud Function uses these same
# numbers; changing one without the other silently locks every existing code
# out, so they are named here and referenced there.
PBKDF2_ROUNDS = 200_000
SALT_BYTES = 16
# Human-typed, so no look-alikes: no O/0, I/l/1.
_CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
CODE_LEN = 10


def hash_passcode(code: str, salt_hex: str) -> str:
    return hashlib.pbkdf2_hmac(
        "sha256", code.encode("utf-8"), bytes.fromhex(salt_hex), PBKDF2_ROUNDS,
    ).hex()


def generate_passcode() -> str:
    return "".join(secrets.choice(_CODE_ALPHABET) for _ in range(CODE_LEN))


def _pub_path(state: State, pub_id: str) -> str:
    return state.project_path("publications", pub_id)


def _code_path(state: State, pub_id: str, code_id: str) -> str:
    return state.project_path("publications", pub_id, "passcodes", code_id)


def _answer(doc: dict, **more) -> dict:
    """A publication as a tool answers with it: everything but the page.

    The document holds the page's source when it is small enough (`html`),
    because that is where a visitor's browser reads it from. An answer that
    echoed it gave back up to 700 KB to a caller that had just handed it over —
    or, on the material path, had deliberately never read it (feedback
    afb524785456). `size_bytes` and `sha256` say what was stored."""
    return {**{k: v for k, v in doc.items() if k != "html"}, **more}


def _require(state: State, pub_id: str) -> dict:
    doc = state.backend.get_doc(_pub_path(state, pub_id))
    if doc is None:
        raise NotFound(f"publication {pub_id!r} not found")
    return doc


def publish_page(
    state: State,
    *,
    title: str,
    html: str | None = None,
    material_id: str | None = None,
    require_passcode: bool = True,
    description: str | None = None,
    kind: str | None = None,
) -> dict:
    """Publish a page and return its unlisted URL.

    `kind` says what the page IS to the dashboard. None is an ordinary
    reviewer page, listed in the Published tab. "control" is a page that
    drives the owner's local session; the dashboard shows it in a dock in the
    project's corner, reachable from every tab, and keeps it out of the
    Published list — a link that sits among reviewer links is not one.

    Give either `html` (the page source) or `material_id` (an HTML material
    already uploaded). `require_passcode=True` is the default on purpose: a
    link with no gate is one forwarded email away from being public, and the
    default should be the safe one, not the convenient one.
    """
    if not (title or "").strip():
        raise ValueError("title is required")
    if bool(html) == bool(material_id):
        raise ValueError("give exactly one of html= or material_id=")

    body = html
    if material_id:
        from . import materials as _materials
        doc = state.backend.get_doc(
            state.project_path("materials", material_id))
        if doc is None:
            raise NotFound(f"material {material_id!r} not found")
        blob = state.backend.get_blob(doc.get("blob_path") or "")
        if blob is None:
            raise NotFound(f"material {material_id!r} has no stored file")
        body = blob.decode("utf-8", errors="replace")
        del _materials

    pub_id = new_id()
    now = now_iso()
    data = (body or "").encode("utf-8")
    state.backend.put_blob(state.project_path("publications", pub_id, "page.html"), data)
    doc = {
        **_digest(data),
        "html": body if len(data) <= INLINE_MAX_BYTES else None,
        "pub_id": pub_id,
        "title": title.strip(),
        "description": (description or "").strip() or None,
        "active": True,
        "require_passcode": bool(require_passcode),
        "kind": (kind or "").strip() or None,
        "source_material_id": material_id,
        "blob_path": state.project_path("publications", pub_id, "page.html"),
        "created_at": now,
        "updated_at": now,
    }
    state.backend.set_doc(_pub_path(state, pub_id), doc)
    out = _answer(doc, url=_public_url(state, pub_id))
    note = page_data_note(body or "")
    if note:
        out["page_data_note"] = note
    return out


_READS_PAGE_DATA = ("scivo.list(", "scivo.get(", "scivo.subscribe(", "scivo.subscribeDoc(")


def page_data_note(html: str) -> str | None:
    """A page that READS page data starts empty when published anew: page data
    lives under the publication, and a new pub_id has none. Said in the
    result so the author fills it before sending the link (feedback
    1c1417e51614 — a review app showed "no items" for an afternoon)."""
    if any(k in html for k in _READS_PAGE_DATA):
        return ("this page reads page data (window.scivo.list/get/subscribe); a NEW "
                "publication has none — put_page_data(pub_id, ...) before sharing the link")
    return None


def _public_url(state: State, pub_id: str) -> str:
    from ..state import DASHBOARD_BASE_URL
    return f"{DASHBOARD_BASE_URL}/p/{state.project_id}/{pub_id}"


def update_publication(
    state: State,
    pub_id: str,
    *,
    html: str | None = None,
    material_id: str | None = None,
    title: str | None = None,
    active: bool | None = None,
    require_passcode: bool | None = None,
    kind: str | None = None,
) -> dict:
    """Amend a publication. `active=False` unpublishes it. `html` or
    `material_id` replaces the page under the SAME url — the link already
    sent keeps working and shows the new page. `material_id` copies the
    material's current file, the way publish_page did, so a page too big to
    hand back through a tool argument (a self-contained viewer with data
    URIs) is updated from the material it came from (feedback b4d8322ce1f5).
    The result carries `size_bytes` and `sha256` of what was stored."""
    doc = _require(state, pub_id)
    if html is not None and material_id is not None:
        raise ValueError("give html= or material_id=, not both")
    if material_id is not None:
        mdoc = state.backend.get_doc(state.project_path("materials", material_id))
        if mdoc is None:
            raise NotFound(f"material {material_id!r} not found")
        blob = state.backend.get_blob(mdoc.get("blob_path") or "")
        if blob is None:
            raise NotFound(f"material {material_id!r} has no stored file")
        html = blob.decode("utf-8", errors="replace")
    fields: dict = {"updated_at": now_iso()}
    if material_id is not None:
        fields["source_material_id"] = material_id
    if title is not None:
        fields["title"] = title.strip()
    if kind is not None:
        fields["kind"] = kind.strip() or None
    if active is not None:
        fields["active"] = bool(active)
    if require_passcode is not None:
        fields["require_passcode"] = bool(require_passcode)
    if html is not None:
        data = html.encode("utf-8")
        state.backend.put_blob(doc["blob_path"], data)
        fields.update(_digest(data))
        fields["html"] = html if len(data) <= INLINE_MAX_BYTES else None
    state.backend.update_doc(_pub_path(state, pub_id), fields)
    return _answer({**doc, **fields}, url=_public_url(state, pub_id))


def list_publications(state: State, *, include_html: bool = False) -> list[dict]:
    """Every published page in this project, newest first.

    `include_html=True` adds each page's source as `html` — the one way to
    read back a page that was typed rather than published from a material. It
    is read from the stored file, because the document holds no copy of a page
    over INLINE_MAX_BYTES; a page whose file is gone answers `html: None`."""
    rows = [d for _, d in state.backend.list_collection(
        state.project_path("publications"))]
    rows.sort(key=lambda r: r.get("created_at") or "", reverse=True)
    out = []
    for r in rows:
        row = _answer(r, url=_public_url(state, r.get("pub_id", "")))
        if include_html:
            blob = state.backend.get_blob(r.get("blob_path") or "")
            row["html"] = blob.decode("utf-8", errors="replace") if blob is not None else None
        out.append(row)
    return out


# ─────────────────────────── passcodes ───────────────────────────


def add_passcode(state: State, pub_id: str, *, label: str) -> dict:
    """Issue a passcode for one person.

    `label` is how their responses are attributed — a name, an initial, a role.
    It is written into the token when they sign in and the rules require it to
    match what a response claims, so two reviewers can never be confused for
    each other and neither can write as the other.

    The code is readable afterwards with `list_passcodes`, so it can be re-sent
    to someone who lost it. Only the owner and this MCP can read it: a page
    visitor is refused the `passcodes` collection outright by the rules."""
    _require(state, pub_id)
    text = (label or "").strip()
    if not text:
        raise ValueError("label is required — it is how responses are attributed")
    existing = list_passcodes(state, pub_id)
    if any(c["label"] == text and c.get("active") for c in existing):
        raise ValueError(
            f"an active passcode is already labelled {text!r} — two codes with "
            "one label would make responses ambiguous"
        )
    code = generate_passcode()
    salt = secrets.token_hex(SALT_BYTES)
    code_id = new_id()
    state.backend.set_doc(_code_path(state, pub_id, code_id), {
        "code_id": code_id,
        "label": text,
        "salt": salt,
        "hash": hash_passcode(code, salt),
        # Kept so the owner can re-send it. Verification still goes through the
        # hash, so the checking path never touches this field.
        "code_plain": code,
        "rounds": PBKDF2_ROUNDS,
        "active": True,
        "use_count": 0,
        "last_used_at": None,
        "created_at": now_iso(),
    })
    return {
        "code_id": code_id,
        "label": text,
        "passcode": code,
        "url": _public_url(state, pub_id),
    }


def list_passcodes(state: State, pub_id: str) -> list[dict]:
    """Issued passcodes — label, the code itself, and usage.

    Owner-side only. The `hash`/`salt` are stripped because they are the
    verifier's business and nobody reading this list has any use for them."""
    _require(state, pub_id)
    rows = [d for _, d in state.backend.list_collection(
        state.project_path("publications", pub_id, "passcodes"))]
    rows.sort(key=lambda r: r.get("created_at") or "")
    return [
        {("passcode" if k == "code_plain" else k): v
         for k, v in r.items() if k not in ("hash", "salt")}
        for r in rows
    ]


def revoke_passcode(state: State, pub_id: str, code_id: str) -> dict:
    """Deactivate one passcode. The responses it produced are kept — the person
    stops getting in; what they already judged is evidence."""
    if state.backend.get_doc(_code_path(state, pub_id, code_id)) is None:
        raise NotFound(f"passcode {code_id!r} not found")
    state.backend.update_doc(_code_path(state, pub_id, code_id), {
        "active": False, "revoked_at": now_iso(),
    })
    return {"code_id": code_id, "active": False}


# ─────────────────────────── responses ───────────────────────────


# The documents a control page keeps in ONE place and rewrites, as opposed to
# the per-message inbox docs that accumulate. A poller has to re-read these
# every time (they change in place) and must not re-read the rest.
FIXED_RESPONSE_DOCS = ("inbox", "approvals", "questions", "control")


def list_responses(
    state: State, pub_id: str, *, collection: str = "responses",
    since_seq: int | None = None,
) -> list[dict]:
    """What the published page has written back, oldest first.

    Each carries the `reviewer` label of the passcode used, enforced at write
    time by the rules — so two independent reviewers' judgements can be split
    apart and compared without trusting anything the page said about itself.

    `since_seq` is for a caller that polls: it returns the fixed documents
    (which change in place) plus only the per-message documents stamped with a
    higher `seq`. Without it the control-page poller re-read every message of
    the session twice a second — 99 documents to discover nothing, 43 million
    reads a day, 98% of this project's Firestore bill (measured 2026-10-10).
    The conversation itself is not in these documents; they are a delivery
    queue, and the session already holds the history it has taken in."""
    _require(state, pub_id)
    base = state.project_path("publications", pub_id, collection)
    # The document id rides along, as it does on the page side
    # (`window.scivo.list` returns `id`), so the two sides are symmetric and the
    # owner can deduplicate or reply to a specific response without the page
    # having to stamp its own id into the data (feedback 3bf2aace3ba0).
    if since_seq is None:
        rows = [{"id": doc_id, **d} for doc_id, d in state.backend.list_collection(base)]
    else:
        rows = []
        seen: set[str] = set()
        for doc_id in FIXED_RESPONSE_DOCS:
            doc = state.backend.get_doc(f"{base}/{doc_id}")
            if doc is not None:
                rows.append({"id": doc_id, **doc})
                seen.add(doc_id)
        for doc_id, d in state.backend.query_collection(base, "seq", since_seq, op=">"):
            if doc_id not in seen:
                rows.append({"id": doc_id, **d})
    rows.sort(key=lambda r: r.get("created_at") or r.get("updated_at") or "")
    return rows


# ─────────────────────── being told, instead of asking ───────────────────────

# How long the first snapshot may take before the listener is called not ready.
WATCH_READY_SECONDS = 15.0
# The longest one `wait_for_responses` call may be held open. Short enough that
# a caller which went away frees its thread soon; long enough that an idle
# session makes two calls a minute and reads nothing.
WATCH_MAX_WAIT = 50.0


class ResponseWatch:
    """One live listener on a publication's responses, and what it has seen.

    Every change gets the next number of a counter, and a caller asks for
    "everything after the number I hold" — a cursor that is OURS, not a clock
    and not a field the page writes. (`since_seq` leans on `seq`, which the
    page stamps from the browser's clock; two devices a minute apart can lose
    a message to it.) The cursor carries this watch's own id, so a cursor
    from a listener that has since been replaced — the server restarted, the
    stream gave up — is recognised and answered with everything, rather than
    compared against a counter it was never counted on.
    """

    def __init__(self, backend, path: str) -> None:
        import secrets
        import threading

        self.epoch = secrets.token_hex(4)
        self._cond = threading.Condition()
        self._docs: dict[str, tuple[int, dict]] = {}
        self._version = 0
        self._ready = False
        self._handle = backend.watch_collection(path, self._on_change)

    def _on_change(self, changes: list) -> None:
        with self._cond:
            for kind, doc_id, data in changes:
                self._version += 1
                if kind == "REMOVED":
                    self._docs.pop(doc_id, None)
                else:
                    self._docs[doc_id] = (self._version, dict(data or {}))
            self._ready = True          # an empty collection is ready too
            self._cond.notify_all()

    @property
    def alive(self) -> bool:
        return bool(self._handle.alive)

    def close(self) -> None:
        self._handle.close()
        with self._cond:
            self._cond.notify_all()

    def _after(self, cursor: str) -> int:
        epoch, _, number = str(cursor or "").partition(":")
        if epoch != self.epoch:
            return 0
        try:
            return int(number)
        except ValueError:
            return 0

    def _rows_after(self, version: int) -> list[dict]:
        rows = [(seen, {"id": doc_id, **data})
                for doc_id, (seen, data) in self._docs.items() if seen > version]
        return [row for _seen, row in sorted(rows, key=lambda item: item[0])]

    def wait(self, cursor: str = "", timeout_s: float = 25.0) -> dict:
        """What changed after `cursor`; if nothing has, wait for something.

        Three answers, and the caller can tell them apart:
          rows, listening=True      — something changed
          no rows, listening=True   — waited, and nothing did
          listening=False           — the listener is not delivering, so
                                      silence here means NOTHING. Ask again
                                      (a new one is made) or fall back to
                                      reading.
        """
        import time

        started = time.monotonic()
        timeout_s = max(0.0, min(float(timeout_s), WATCH_MAX_WAIT))
        with self._cond:
            if not self._ready:
                self._cond.wait_for(lambda: self._ready, timeout=WATCH_READY_SECONDS)
            if not self._ready:
                return {"rows": [], "cursor": cursor, "listening": False,
                        "why": f"no first snapshot in {WATCH_READY_SECONDS:.0f}s"}
            after = self._after(cursor)
            if not self._rows_after(after):
                # In slices, so a listener that dies mid-wait is noticed at
                # the next slice instead of being waited out in full and
                # reported as a quiet half minute.
                deadline = started + timeout_s
                while self.alive:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or self._cond.wait_for(
                            lambda: bool(self._rows_after(after)),
                            timeout=min(remaining, 2.0)):
                        break
            rows = self._rows_after(after)
            reply = {"rows": rows, "cursor": f"{self.epoch}:{self._version}",
                     "listening": self.alive,
                     "waited_s": round(time.monotonic() - started, 2)}
            if not reply["listening"]:
                reply["why"] = "the listener stopped delivering"
            return reply


# One listener per publication for the life of this server process: the point
# is a stream that stays open, so it cannot be made per call.
_WATCHES: dict[tuple[str, str, str], ResponseWatch] = {}


def response_watch(state: State, pub_id: str, collection: str = "responses") -> ResponseWatch:
    """This process's listener on a publication's responses, made on first use
    and remade when the one we had has stopped delivering."""
    key = (state.project_id, pub_id, collection)
    watch = _WATCHES.get(key)
    if watch is not None and watch.alive:
        return watch
    if watch is not None:
        watch.close()
    _require(state, pub_id)             # once per listener, not once per ask
    watch = ResponseWatch(
        state.backend, state.project_path("publications", pub_id, collection))
    _WATCHES[key] = watch
    return watch


def wait_for_responses(state: State, pub_id: str, *, cursor: str = "",
                       timeout_s: float = 25.0, collection: str = "responses") -> dict:
    """See `ResponseWatch.wait`. Blocks: call it from a worker thread."""
    return response_watch(state, pub_id, collection).wait(cursor, timeout_s)


# What a page may play, by extension: the kinds a browser's own player takes.
MEDIA_VIDEO_TYPES = {".mp4": "video/mp4", ".m4v": "video/mp4",
                     ".webm": "video/webm", ".mov": "video/quicktime"}
# And what it may show at full size. A picture in a page's document is a copy
# shrunk to fit the document; the file itself is stored here for the moment
# someone opens it large and zooms in (user, 2026-12-10). Not SVG: at an
# address of its own an SVG is a page that runs what is in it, and it is not
# shrunk for a document in the first place.
MEDIA_IMAGE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                     ".webp": "image/webp", ".gif": "image/gif"}
MEDIA_TYPES = {**MEDIA_VIDEO_TYPES, **MEDIA_IMAGE_TYPES}
# One file. A clip for a conversation is tens of megabytes; this is where a
# mistake (a raw capture, a whole episode) is stopped before it is uploaded.
MEDIA_MAX_BYTES = 300 * 1024 * 1024
# A camera's photograph is 3-12 MB and a rendered figure seldom over 20.
MEDIA_IMAGE_MAX_BYTES = 40 * 1024 * 1024
MEDIA_COLLECTION = "media"


def _media_prefix(state: State, pub_id: str) -> str:
    return state.project_path("publications", pub_id, MEDIA_COLLECTION) + "/"


def put_page_media(state: State, pub_id: str, *, local_path: str) -> dict:
    """Store a video — or a picture at its full size — under a publication so
    its page can play or show it.

    A picture reaches a page inside one of its documents, shrunk to fit; a
    video is too big for that by two orders of magnitude, and so is the
    picture as it was taken. They go to Storage under the publication — the
    prefix the page's own token may read and nothing else may — and the page
    asks its host for a URL to read one from (`scivo.mediaUrl(path)`).

    Named by its content: the same bytes sent again are not uploaded again,
    whatever the file is called. Returns `path` relative to the publication —
    what the page passes to `mediaUrl` — and `uploaded`, False when it was
    already there."""
    from pathlib import Path
    _require(state, pub_id)
    source = Path(local_path).expanduser()
    if not source.is_file():
        raise ValueError(f"no file at {local_path}")
    suffix = source.suffix.lower()
    content_type = MEDIA_TYPES.get(suffix)
    if content_type is None:
        raise ValueError(
            f"{source.name}: a page plays {', '.join(sorted(MEDIA_VIDEO_TYPES))} and shows "
            f"{', '.join(sorted(MEDIA_IMAGE_TYPES))} — not {suffix or 'a file with no extension'}")
    size = source.stat().st_size
    if size == 0:
        raise ValueError(f"{source.name} is empty")
    if suffix in MEDIA_IMAGE_TYPES and size > MEDIA_IMAGE_MAX_BYTES:
        raise ValueError(
            f"{source.name} is {_size(size)}; the limit for one picture on a page is "
            f"{_size(MEDIA_IMAGE_MAX_BYTES)}")
    if size > MEDIA_MAX_BYTES:
        raise ValueError(
            f"{source.name} is {_size(size)}; the limit for one file on a page is "
            f"{_size(MEDIA_MAX_BYTES)}")
    digest = hashlib.sha256()
    with source.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    sha = digest.hexdigest()
    media_id = sha[:32]
    relative = f"{MEDIA_COLLECTION}/{media_id}{suffix}"
    blob_path = state.project_path("publications", pub_id, *relative.split("/"))
    doc_path = state.project_path("publications", pub_id, MEDIA_COLLECTION, media_id)
    known = state.backend.get_doc(doc_path)
    uploaded = False
    # The record says the file is there; Storage is what the page reads.
    if not (known and known.get("blob_path") == blob_path and _blob_exists(state, blob_path)):
        state.backend.put_blob_file(blob_path, str(source), content_type)
        uploaded = True
    doc = {
        "media_id": media_id, "path": relative, "blob_path": blob_path,
        "name": source.name, "content_type": content_type, "size_bytes": size,
        "sha256": sha, "created_at": (known or {}).get("created_at") or now_iso(),
    }
    state.backend.set_doc(doc_path, {**doc, "updated_at": now_iso()})
    return {**doc, "uploaded": uploaded}


def _size(n: int) -> str:
    return f"{n / (1024 * 1024):.0f} MB" if n >= 1024 * 1024 else f"{max(1, round(n / 1024))} KB"


def _blob_exists(state: State, blob_path: str) -> bool:
    """Whether the blob is in Storage — asked without downloading it where the
    backend can say (the in-memory one of the tests just looks)."""
    bucket = getattr(state.backend, "_bucket", None)
    if bucket is not None:
        return bool(bucket.blob(blob_path).exists())
    return state.backend.get_blob(blob_path) is not None


def clear_page_data(
    state: State, pub_id: str, *, collection: str, doc_id: str | None = None,
) -> dict:
    """Delete one document, or every document, in a publication's data
    collection — items, content, or responses. The owner's reset: a page that
    writes a doc per event accumulates, and the only way to start clean used
    to be a new publication (feedback 3bf2aace3ba0). Passcodes are never
    touched this way; revoke them.

    A record of the `media` collection takes its file with it: records gone
    and files left is storage nobody can find again. Only a file under this
    publication's own `media/` — a record is a document anyone with the
    project can write, and what it names is not trusted further than that."""
    _require(state, pub_id)
    if collection in ("passcodes",):
        raise ValueError("passcodes are not page data; use revoke_passcode")
    base = state.project_path("publications", pub_id, collection)
    prefix = _media_prefix(state, pub_id)

    def drop(doc_id: str) -> tuple[bool, bool]:
        blob = ""
        if collection == MEDIA_COLLECTION:
            blob = str((state.backend.get_doc(f"{base}/{doc_id}") or {}).get("blob_path") or "")
        ok = state.backend.delete_doc(f"{base}/{doc_id}")
        gone = bool(ok and blob.startswith(prefix) and state.backend.delete_blob(blob))
        return bool(ok), gone

    ids = [doc_id] if doc_id is not None else [d for d, _ in state.backend.list_collection(base)]
    done = [(d, *drop(d)) for d in ids]
    deleted = [d for d, ok, _ in done if ok]
    return {"collection": collection, "deleted": len(deleted), "doc_ids": deleted,
            "blobs_deleted": sum(1 for _, _, gone in done if gone)}


def put_page_data(
    state: State, pub_id: str, *, collection: str, doc_id: str, data: dict,
) -> dict:
    """Write a document the published page will READ (the items to review).

    Anything under a publication is published — that is the whole rule, and it
    is why the page's data lives here rather than being granted piecemeal out of
    the project."""
    _require(state, pub_id)
    if collection in ("passcodes",):
        raise ValueError("passcodes are not writable this way")
    payload = {**data, "updated_at": now_iso()}
    state.backend.set_doc(
        state.project_path("publications", pub_id, collection, doc_id), payload)
    return {"collection": collection, "doc_id": doc_id, **payload}
