"""Project-level video deliverables + timestamp-anchored comments.

Some projects ship VIDEO (edited recordings, captioned long-form + 9:16 Shorts)
rather than papers. A video lives at ``projects/{pid}/videos/{video_id}`` with
an mp4 blob (optional .srt/.ass sidecars). From the dashboard's Video tab a user
leaves comments pinned to a timecode (``source='user'``); the agent reads the
open ones with :func:`list_video_comments`, re-cuts / re-captions, then resolves
them — the same review loop decks and papers use, but keyed on ``t_seconds``.

Videos are project-scoped (not under a paper), since a video project may have no
papers at all.
"""
from __future__ import annotations

import pathlib

from ..backends.base import NotFound
from ..state import State
from ..util import new_id, now_iso, slugify
from . import pipelines as _pipelines

_VALID_ASPECT = {"16:9", "9:16", "1:1", "4:3"}
_VALID_COMMENT_STATUS = {"open", "resolved", "rejected"}


def _videos_path(state: State) -> str:
    return state.project_path("videos")


def _video_path(state: State, video_id: str) -> str:
    return state.project_path("videos", video_id)


def _comments_path(state: State, video_id: str) -> str:
    return state.project_path("videos", video_id, "comments")


def _comment_path(state: State, video_id: str, comment_id: str) -> str:
    return state.project_path("videos", video_id, "comments", comment_id)


def _blob_path(state: State, video_id: str, ext: str) -> str:
    return state.project_path("videos", f"{video_id}.{ext}")


_FFPROBE_INSTALL = ("ffprobe is not on PATH on this machine — install it, it comes with ffmpeg "
                    "(Debian/Ubuntu: sudo apt install -y ffmpeg · macOS: brew install ffmpeg)")
_OF_THE_FILE = ("duration_s", "fps")


def measure_video(path: str | pathlib.Path, _runner=None) -> tuple[dict, dict]:
    """The length and frame rate of a video file, read with ffprobe.

    Returns `(values, missing)`: `values` holds `duration_s` and `fps` where
    they could be read, `missing` holds a reason for each that could not. A
    value that could not be read is absent — never zero, never a guess: these
    two fields are what tells one build of a video from another (feedback
    5bfcf9c22e63)."""
    import json
    import shutil
    import subprocess

    def nothing(why: str) -> tuple[dict, dict]:
        return {}, {name: why for name in _OF_THE_FILE}

    ffprobe = shutil.which("ffprobe")
    if ffprobe is None and _runner is None:
        return nothing(_FFPROBE_INSTALL)
    cmd = [ffprobe or "ffprobe", "-v", "error", "-select_streams", "v:0",
           "-show_entries", "stream=avg_frame_rate:format=duration", "-of", "json", str(path)]
    try:
        if _runner is not None:
            code, out = _runner(cmd)
        else:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
            code, out = proc.returncode, proc.stdout
    except (OSError, subprocess.SubprocessError) as exc:
        return nothing(f"ffprobe could not be run on the file ({type(exc).__name__})")
    if code != 0:
        return nothing(f"ffprobe could not read the file (exit {code})")
    try:
        told = json.loads(out or "")
    except ValueError:
        return nothing("ffprobe's answer about the file could not be read")
    if not isinstance(told, dict):
        return nothing("ffprobe's answer about the file could not be read")

    values: dict = {}
    missing: dict = {}
    try:
        seconds = float((told.get("format") or {}).get("duration"))
    except (TypeError, ValueError):
        seconds = 0.0
    if seconds > 0:
        values["duration_s"] = round(seconds, 3)
    else:
        missing["duration_s"] = "ffprobe gave no length for the file"
    streams = told.get("streams") or []
    rate = str((streams[0] or {}).get("avg_frame_rate") or "") if streams else ""
    try:
        num, _, den = rate.partition("/")
        per_second = float(num) / float(den or 1)
    except (ValueError, ZeroDivisionError):
        per_second = 0.0
    if per_second > 0:
        values["fps"] = round(per_second, 3)
    else:
        missing["fps"] = ("the file has no picture stream" if not streams
                          else "ffprobe gave no frame rate for the file")
    return values, missing


def _of_a_new_file(path: pathlib.Path | None, given: dict, *, why_unread: str = "") -> tuple[dict, dict]:
    """`duration_s` and `fps` for a file that has just replaced a video's —
    what the caller gave, else what the file measures, else None. Never what
    the earlier file had. Returns the two fields and, for each left empty, why.
    `path` None: the file could not be read here, for the reason given."""
    fields = {name: given.get(name) for name in _OF_THE_FILE}
    if all(v is not None for v in fields.values()):
        return fields, {}
    measured, missing = measure_video(path) if path is not None else (
        {}, {name: why_unread for name in _OF_THE_FILE})
    for name in _OF_THE_FILE:
        if fields[name] is None:
            fields[name] = measured.get(name)
    return fields, {name: missing.get(name) or "it was not measured"
                    for name in _OF_THE_FILE if fields[name] is None}


def add_video(
    state: State,
    *,
    title: str,
    video_id: str | None = None,
    local_path: str | None = None,
    blob_path: str | None = None,
    aspect_ratio: str | None = None,
    fps: float | None = None,
    duration_s: float | None = None,
    description: str | None = None,
    srt_local_path: str | None = None,
    ass_local_path: str | None = None,
    overwrite: bool = False,
    pipeline: str | None = None,
) -> dict:
    """Register a video deliverable.

    Provide `local_path` to upload the mp4 (and optional `srt_local_path` /
    `ass_local_path` caption sidecars) to Storage, or `blob_path` to reference an
    already-uploaded blob. `aspect_ratio` drives the dashboard player shape
    (16:9 long-form, 9:16 Shorts). Returns the video doc.

    `overwrite=True` on an existing `video_id` replaces the FILE and only
    the metadata you pass: `description` and `aspect_ratio` left out stay as
    they were, and chunk rows, comments and the video's other fields are kept
    (feedback 0612ed724352 — they used to be reset). On a video with chunk
    rows the new file is recorded as the JOINED result (`joined_from` = the
    rows' versions), the same as `join_video_chunks(local_path=)`.

    `duration_s` and `fps` are the FILE's, so with a new file they are never
    the earlier file's: what you pass, else what ffprobe measures from
    `local_path`, else None — and then the reply carries `not_measured` with
    the reason for each (feedback 5bfcf9c22e63: the old length stayed on a
    rebuilt file, and it is the field a project compares to tell the builds
    apart). With no new file they stay as they were.
    """
    if not title or not title.strip():
        raise ValueError("title is required")
    if aspect_ratio is not None and aspect_ratio not in _VALID_ASPECT:
        raise ValueError(f"aspect_ratio must be one of {sorted(_VALID_ASPECT)}")

    vid = video_id or slugify(title) or f"video-{new_id()[:8]}"
    path = _video_path(state, vid)
    existing = state.backend.get_doc(path)
    if existing is not None and not overwrite:
        raise ValueError(f"video already exists: {vid!r} (pass overwrite=True to replace)")
    keep = existing or {}

    mp4_blob = blob_path
    local_file: pathlib.Path | None = None
    if local_path:
        p = pathlib.Path(local_path).expanduser()
        if not p.is_file():
            raise FileNotFoundError(f"video file not found: {local_path}")
        local_file = p
        mp4_blob = _blob_path(state, vid, p.suffix.lstrip(".") or "mp4")
        state.backend.put_blob(mp4_blob, p.read_bytes())
    # A file this call brought: uploaded now, or a stored one other than the
    # video already had. Only then are the length and frame rate in question.
    new_file = local_file is not None or (blob_path is not None and blob_path != keep.get("blob_path"))
    if new_file:
        of_the_file, not_measured = _of_a_new_file(
            local_file, {"fps": fps, "duration_s": duration_s},
            why_unread="the file was named by its stored path, so it was not read here — pass the value")
    else:
        of_the_file = {"fps": fps if fps is not None else keep.get("fps"),
                       "duration_s": duration_s if duration_s is not None else keep.get("duration_s")}
        not_measured = {}

    def _sidecar(local: str | None, ext: str, keep: str | None) -> str | None:
        if not local:
            return keep
        sp = pathlib.Path(local).expanduser()
        if not sp.is_file():
            return keep
        bp = _blob_path(state, vid, ext)
        state.backend.put_blob(bp, sp.read_bytes())
        return bp

    now = now_iso()
    doc = {
        **keep,   # joined_from, render/join requests, anything else the row carries
        "video_id": vid,
        "title": title.strip(),
        "description": description if description is not None else keep.get("description"),
        "blob_path": mp4_blob if mp4_blob is not None else keep.get("blob_path"),
        "srt_blob_path": _sidecar(srt_local_path, "srt", keep.get("srt_blob_path")),
        "ass_blob_path": _sidecar(ass_local_path, "ass", keep.get("ass_blob_path")),
        "aspect_ratio": aspect_ratio or keep.get("aspect_ratio") or "16:9",
        "fps": of_the_file["fps"],
        "duration_s": of_the_file["duration_s"],
        "created_at": keep.get("created_at", now),
        "updated_at": now,
    }
    if pipeline is not None:
        # Which registered pipeline generates this video's rows: a row that
        # is waiting then says where its generator is, by name.
        doc["pipeline"] = _pipelines.registered(state, pipeline)
    if existing and local_path:
        chunks = [c for _, c in state.backend.list_collection(_chunks_path(state, vid)) if c.get("blob_path")]
        if chunks:
            chunks.sort(key=lambda c: int(c.get("n", 0)))
            doc["joined_from"] = [{"n": int(c["n"]), "version": int(c.get("version", 1))} for c in chunks]
            doc["joined_at"] = now
            doc["join_requested_at"] = None
    state.backend.set_doc(path, doc)
    if not_measured:
        # Said in the reply, not stored: the empty field is the record.
        return {**doc, "not_measured": not_measured}
    return doc


def list_videos(state: State) -> list[dict]:
    """All videos in the project, newest first."""
    pairs = state.backend.list_collection(_videos_path(state))
    vids = []
    for vid, data in pairs:
        row = {**data, "video_id": data.get("video_id", vid)}
        chunks = [d for _, d in state.backend.list_collection(_chunks_path(state, vid))]
        if chunks:
            row["chunks"] = len(chunks)
            row["join"] = join_state(row, chunks)
            row["join_requested"] = bool(row.get("join_requested_at"))
            row["render_requested"] = bool(row.get("render_requested_at"))
            row["render_go"] = sorted(int(c["n"]) for c in chunks if c.get("render"))
            # GO on and nothing made: the rows waiting on whoever reads this.
            # `render_go` alone lists finished rows too — GO is not turned
            # off by generating — and says nothing about who acts.
            waiting = sorted(int(c["n"]) for c in chunks if what_next(c)[1].startswith("NOT GENERATED YET"))
            row["render_waiting"] = waiting
            row["render_note"] = (
                f"Rows {waiting}: GO is on and there is no file. " + _NOBODY_ELSE +
                "YOU generate them — list_video_chunks(video_id) says how in each row's `next`."
            ) if waiting else None
        vids.append(row)
    vids.sort(key=lambda v: v.get("created_at") or "", reverse=True)
    return vids


def get_video(state: State, video_id: str) -> dict:
    doc = state.backend.get_doc(_video_path(state, video_id))
    if doc is None:
        raise NotFound(f"video not found: {video_id!r}")
    return doc


def update_video(state: State, video_id: str, **fields) -> dict:
    """Metadata only — title, description, aspect_ratio, fps, duration_s.
    Only the fields given (non-None) change; the file, the rows and the
    comments are untouched. The metadata edit that does not belong in
    `add_video(overwrite=True)`, whose job is the file (feedback c5ed2254e846)."""
    path = _video_path(state, video_id)
    if state.backend.get_doc(path) is None:
        raise NotFound(f"video not found: {video_id!r}")
    allowed = {k: v for k, v in fields.items()
               if k in {"title", "description", "aspect_ratio", "fps", "duration_s", "pipeline",
                        "line_max_chars"} and v is not None}
    if not allowed:
        raise ValueError("give at least one of title, description, aspect_ratio, fps, duration_s, pipeline, "
                         "line_max_chars")
    if "line_max_chars" in allowed:
        limit = allowed["line_max_chars"]
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError("line_max_chars is how many characters (spaces left out) a row's `line` may have "
                             f"— a whole number, 1 or more; got {limit!r}")
    if "pipeline" in allowed:
        allowed["pipeline"] = _pipelines.registered(state, allowed["pipeline"])
    if "aspect_ratio" in allowed and allowed["aspect_ratio"] not in _VALID_ASPECT:
        raise ValueError(f"aspect_ratio must be one of {sorted(_VALID_ASPECT)}")
    allowed["updated_at"] = now_iso()
    state.backend.update_doc(path, allowed)
    return state.backend.get_doc(path)


def delete_video(state: State, video_id: str, *, delete_chunks: bool = False) -> bool:
    """Delete a video with its comments. A video that has CHUNK ROWS is
    refused unless `delete_chunks=True`: the rows hold the judgement history
    (prompts, gate metrics, retries, the approved keyframes), and a joined
    file registered as a second video followed by deleting the first lost
    all of it (feedback f32c94ab1bbc). The joined result belongs on the
    same video — `join_video_chunks`, or `add_video(video_id=…, local_path=…,
    overwrite=True)`, both keep the rows."""
    path = _video_path(state, video_id)
    if state.backend.get_doc(path) is None:
        return False
    chunk_ids = [n for n, _ in state.backend.list_collection(_chunks_path(state, video_id))]
    if chunk_ids and not delete_chunks:
        raise ValueError(
            f"video {video_id!r} has {len(chunk_ids)} chunk rows (prompts, metrics, "
            "keyframes, notes) that would go with it. If this is the chunked "
            "source of a joined file, put the joined file on THIS video instead: "
            "join_video_chunks(video_id) or add_video(video_id=..., local_path=..., "
            "overwrite=True) — both keep the rows. To delete everything anyway, "
            "pass delete_chunks=True.")
    for cid, _ in state.backend.list_collection(_comments_path(state, video_id)):
        state.backend.delete_doc(_comment_path(state, video_id, cid))
    for n, _ in state.backend.list_collection(_chunks_path(state, video_id)):
        state.backend.delete_doc(f"{_chunks_path(state, video_id)}/{n}")
    state.backend.delete_doc(path)
    return True


# ─── timecode comments ───────────────────────────────────────────────────────


def add_video_comment(
    state: State, video_id: str, *, text: str, t_seconds: float,
    frame: int | None = None, author: str | None = None, source: str = "user",
    image_blob_path: str | None = None, chunk: int | None = None,
) -> dict:
    """Pin a comment to a timecode (seconds; optional frame number). A reviewer
    can attach a reference image (Storage blob path) — read it with get_blob."""
    if state.backend.get_doc(_video_path(state, video_id)) is None:
        raise NotFound(f"video not found: {video_id!r}")
    if not text or not text.strip():
        raise ValueError("text is required")
    cid = new_id()
    now = now_iso()
    doc = {
        "text": text.strip(),
        "t_seconds": float(t_seconds),
        "frame": frame,
        "author": author,
        "source": source,
        "status": "open",
        "image_blob_path": image_blob_path,
        # A comment on one CHUNK — "redo this shot" — rather than a timecode
        # in the joined file. The row it belongs to shows it.
        "chunk": int(chunk) if chunk is not None else None,
        "created_at": now,
    }
    state.backend.set_doc(_comment_path(state, video_id, cid), doc)
    return {"comment_id": cid, "video_id": video_id, **doc}


def list_video_comments(
    state: State, video_id: str | None = None, *, status: str | None = "open",
    chunk: int | None = None,
) -> list[dict]:
    """Timecode comments, sorted by (video, t_seconds).

    `video_id=None` spans every video in the project. `status='open'` (default)
    is the agent's to-do list; pass status=None for all.
    """
    vids = [video_id] if video_id else [v["video_id"] for v in list_videos(state)]
    out: list[dict] = []
    for vid in vids:
        for cid, c in state.backend.list_collection(_comments_path(state, vid)):
            if status is not None and c.get("status") != status:
                continue
            if chunk is not None and c.get("chunk") != int(chunk):
                continue
            out.append({"comment_id": cid, "video_id": vid, **c})
    out.sort(key=lambda c: (c.get("video_id") or "", c.get("t_seconds") or 0.0))
    return out


def resolve_video_comment(
    state: State, video_id: str, comment_id: str, *,
    status: str = "resolved", response: str | None = None,
) -> dict:
    """Mark a comment `resolved` / `rejected` (or `open` to reopen)."""
    if status not in _VALID_COMMENT_STATUS:
        raise ValueError(f"status must be one of {sorted(_VALID_COMMENT_STATUS)}")
    path = _comment_path(state, video_id, comment_id)
    if state.backend.get_doc(path) is None:
        raise NotFound(f"comment not found: {comment_id!r}")
    fields: dict = {
        "status": status,
        "resolved_at": now_iso() if status != "open" else None,
    }
    if response is not None:
        fields["response"] = response
    state.backend.update_doc(path, fields)
    return state.backend.get_doc(path)


def count_open_video_comments(state: State) -> int:
    """Open, human-authored timecode comments across the project (excludes
    source='ai'). Parallel to count_open_user_comments for papers."""
    return sum(
        1 for c in list_video_comments(state, status="open")
        if c.get("source") != "ai"
    )


# ─── chunks: a video as a list of shots (feedback aa48c224fb82) ───────────────
#
# Generated video is made, judged and remade one chunk at a time: forty-plus
# chunks for one scene, each regenerated one to three times, the verdicts
# taken in conversation and lost with the session. The Video tab held one
# finished file, so chunks were uploaded as separate videos with "which
# video, which chunk" written into titles, the prompt buried in a description,
# and the whole scene re-joined and re-uploaded for every single replacement.
# A video now owns chunks: prompt + file + continuity + metrics + comments
# per row, and joining only when asked, with the joined result knowing which
# chunk versions it was made from — stale the moment one changes.

_VALID_CHUNK_STATUS = {"ok", "regenerate", "draft"}


def _chunks_path(state: State, video_id: str) -> str:
    return state.project_path("videos", video_id, "chunks")


def _chunk_path(state: State, video_id: str, n: int) -> str:
    return state.project_path("videos", video_id, "chunks", f"{int(n):03d}")


def _chunk_blob_path(state: State, video_id: str, n: int, version: int, ext: str) -> str:
    return state.project_path("videos", video_id, "chunks", f"{int(n):03d}.v{version}.{ext}")


def _boundary_blob_path(state: State, video_id: str, n: int, which: str, ext: str,
                        digest: str = "") -> str:
    # The path carries a content hash: a remade keyframe is a NEW object, so
    # every URL anyone holds (the tab, a CDN, a browser cache) changes with
    # the picture. Writing over the same path replaced the bytes but the tab
    # kept showing the old image and the caller saw "the same path back" and
    # concluded nothing was stored (feedback 141d1bcfde42). The chunk's
    # video file is what carries a version number; a keyframe just replaces
    # the last one, and the old object is deleted.
    tag = f".{digest}" if digest else ""
    return state.project_path("videos", video_id, "chunks", f"{int(n):03d}.{which}{tag}.{ext}")


def _upload_image(state: State, video_id: str, n: int, which: str, local: str | None,
                  previous: str | None = None) -> str | None:
    if not local:
        return None
    import hashlib
    p = pathlib.Path(local).expanduser()
    if not p.is_file():
        raise FileNotFoundError(f"{which} image not found: {local}")
    data = p.read_bytes()
    blob = _boundary_blob_path(state, video_id, n, which, p.suffix.lstrip(".") or "png",
                               hashlib.md5(data).hexdigest()[:8])
    state.backend.put_blob(blob, data)
    if previous and previous != blob:
        state.backend.delete_blob(previous)
    return blob


def extract_last_frame(video_file: pathlib.Path, out_png: pathlib.Path, _runner=None) -> bool:
    """The frame a chunk actually ends on, as a PNG. Needs ffmpeg; returns
    False (and writes nothing) when it is not here or fails — the keyframe
    then stays the only boundary, as before."""
    import shutil
    import subprocess
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None and _runner is None:
        return False
    # Decode the last second and keep overwriting one image: what is left is
    # the final frame, without knowing the frame count up front.
    cmd = [ffmpeg or "ffmpeg", "-y", "-sseof", "-1", "-i", str(video_file),
           "-update", "1", "-frames:v", "1000", "-q:v", "2", str(out_png)]
    try:
        if _runner is not None:
            code = _runner(cmd)
        else:
            code = subprocess.run(cmd, capture_output=True, timeout=120).returncode
    except Exception:
        return False
    return code == 0 and out_png.is_file()


# Said once per row that needs it. A model with no guide in front of it took
# "render: true" for a job in progress and waited fifteen minutes for a queue
# that does not exist (feedback 3fbf93a83278).
_NOBODY_ELSE = ("Nothing in this system generates a row — no queue, no worker, no background job. ")


def _where(pipeline: str | None) -> str:
    """Where "the generator" is. A session that had understood everything
    else in `next` went looking on the disk for a config file, because the
    sentence named a thing and not where it is (feedback cfd10da11d73)."""
    if pipeline:
        return (f"The generator is this video's pipeline: get_pipeline({pipeline!r}) gives the command, "
                "the machine and the order of the steps. Do not search the disk for a config. ")
    return ("If you do not know what the generator is: it is a registered pipeline — list_pipelines() "
            "says what each one runs (`runs`), and get_pipeline(name) gives the command, the machine "
            "and the order of the steps. Do not search the disk for a config. ")


def what_next(row: dict, pipeline: str | None = None) -> tuple[str, str]:
    """(`file_state`, `next`) for a chunk row: whether it has a video file, and
    in one plain paragraph what it needs and FROM WHOM.

    The three fields a reader has — `render`, `status`, `blob_path` — each read
    as "fine, in progress" of a row nobody has started: `render` is a verb,
    "ok" is the stored default, and a null path is "not yet" as easily as
    "never". None of them says who is to act. This does, worst case first, and
    it is written for a reader who has only the row.

    GO (`render`) stays on after a row is generated — nothing turns it off —
    so "GO on" is only an instruction for a row with no file, or one the user
    marked `regenerate`. Read as an instruction everywhere, it would have a
    model remake a finished row every time it looked.
    """
    n = int(row.get("n") or 0)
    has, go = bool(row.get("blob_path")), bool(row.get("render"))
    redo = row.get("status") == "regenerate"
    version = int(row.get("version") or 0)
    if not has and go:
        return "no_file", (
            f"NOT GENERATED YET. `render: true` is GO — the user's PERMISSION to generate row {n}, "
            "not a job that is running. " + _NOBODY_ELSE +
            "YOU run the generator for this row now, then register the result with "
            "add_video_chunk(video_id, n, prompt, local_path=<the file>). " + _where(pipeline) +
            "Do not tell the user it has started until your generator command is actually running.")
    if not has:
        return "no_file", (
            f"No video file, and GO is off. Do not generate row {n}. Wait for the user to turn GO on "
            "in the Video tab, or to say so in chat.")
    if redo and go:
        return "has_file", (
            f"HAS A FILE (version {version}) that the user marked `regenerate`, and GO is on: remake it. "
            + _NOBODY_ELSE + "YOU run the generator and register the new file with add_video_chunk "
            f"(it becomes version {version + 1}). " + _where(pipeline).rstrip())
    if redo:
        return "has_file", (
            f"HAS A FILE (version {version}) that the user marked `regenerate`, but GO is off. "
            "Wait for GO before remaking it.")
    if go:
        return "has_file", (
            f"HAS A FILE (version {version}). GO is still on because generating does not turn it off "
            "— it does not mean this row is waiting. Remake it only if the user asks.")
    return "has_file", f"HAS A FILE (version {version}). Nothing to do unless the user asks."


def _told(row: dict, pipeline: str | None = None, line_max: int | None = None) -> dict:
    """A chunk row as an agent is shown it: what it needs first, then the row.

    `status` is the user's verdict on the FILE. Of a row with no file, the
    stored default "ok" is nobody's verdict and reads as "all is well", so it
    is shown as None there; a status somebody set is shown as set.
    """
    file_state, said = what_next(row, pipeline)
    rest = {k: v for k, v in row.items() if k not in ("n", "blob_note")}
    # Present on every row, empty or not: a field that is merely unset must
    # not look like a field that does not exist (rows stored before these
    # were added have none of them).
    for key in _LATER_FIELDS:
        rest.setdefault(key, None)
    chars = line_chars(rest.get("line"))
    rest["line_chars"] = chars
    over = None
    if chars is not None and line_max and chars > line_max:
        over = f"{chars} characters, over this video's limit of {line_max}"
        said = f"THE LINE IS TOO LONG: {over} (`line_max_chars`). Shorten `line` before generating. " + said
    rest["line_over"] = over
    out = {"n": row.get("n"), "file_state": file_state, "next": said,
           **({"blob_note": BLOB_NOTE} if _names_stored_file(rest) else {}), **rest}
    if file_state == "no_file" and out.get("status") == "ok":
        out["status"] = None
    return out


# Added to the row after rows existed (feedback bfa1f28899ef): how the file on
# it was let through the GO gate, the line spoken in it, and where the shot is
# in the finished video.
_LATER_FIELDS = ("approved_by", "approved_at", "approved_version", "line", "t_seconds")


def line_chars(line: str | None) -> int | None:
    """How long a spoken line is: its characters, spaces left out. None for no
    line. What a generator can say in one chunk is a count of this kind; the
    limit itself is the video's (`line_max_chars`), because it is the
    pipeline's and not the same for every generator."""
    if not line or not line.strip():
        return None
    return sum(1 for ch in line if not ch.isspace())


# A storage key has no scheme and no leading slash — "projects/<pid>/videos/…"
# — so it reads as a path under the working directory, and a session went
# looking for it with `ls` and `find` three times, one call after it had
# fetched the same image (feedback 3cac7167adcc). Said beside the value, on
# any row that carries one; which values those are is read off the values
# themselves, so a field added later is covered without being listed here.
BLOB_NOTE = ("Values starting `projects/…` are keys in cloud storage, NOT paths on this machine — "
             "`ls` finds nothing. An image is fetched with get_video_chunk_image(video_id, n, "
             "which=…), which writes a local file and returns its `path`.")


def _narrowed(row: dict, fields: set) -> dict:
    """The row cut down to `fields` — with what it needs still first, and the
    storage note only if a stored file is among what is left."""
    first = ("n", "file_state", "next", "blob_note")
    kept = {k: v for k, v in row.items() if k in fields and k not in first}
    note = {"blob_note": BLOB_NOTE} if _names_stored_file(kept) else {}
    return {"n": row.get("n"), "file_state": row.get("file_state"), "next": row.get("next"), **note, **kept}


def _names_stored_file(row: dict) -> bool:
    return any(isinstance(v, str) and v.startswith("projects/") for v in row.values())


def add_video_chunk(
    state: State, video_id: str, n: int, *, prompt: str,
    local_path: str | None = None, continuous: bool = True,
    metrics: dict | None = None, seed: int | None = None, notes: str | None = None,
    status: str = "ok", first_image: str | None = None, last_image: str | None = None,
    render: bool | None = None, user_approved: bool = False,
    line: str | None = None, t_seconds: float | None = None, _frame_runner=None,
) -> dict:
    """Register (or regenerate) chunk `n` of a video. A row is ONE SHOT; the
    joined file of the whole scene is never a row — it goes on the video
    through `join_video_chunks` (feedback a5aefa9ac1f4). A new VIDEO FILE
    (`local_path`) gets `version + 1` and a new blob — the old file stays
    until the chunk is deleted, so a joined result can still say which
    version it holds. `continuous`: this chunk continues from the previous
    one's last frame (off = a cut). `metrics` is free-form (what the
    automatic checks measured).

    Boundary images come first: a keyframe takes 30 s, a chunk 4–5 minutes
    and one to three tries, and twice a wrong keyframe was only seen after
    the chunk had been generated (feedback 94ebb383267d). Register
    `first_image` / `last_image` with no `local_path`, let the user judge
    them in the tab, and generate only the rows whose `render` (GO) is on.
    A continuous chunk needs only `last_image`: its first frame IS the
    previous chunk's last.

    `line`: what is SPOKEN in the shot, apart from the prompt that describes
    it — so it can be counted (`line_chars`, against the video's
    `line_max_chars`) and edited by itself. `t_seconds`: where the shot is in
    the finished video, for a video whose rows are only some of its shots.
    Both are kept when not given. How the row's file got through the GO gate
    is recorded with it (`approved_by`, `approved_at`, `approved_version`)."""
    t_seconds = _seconds(t_seconds)
    if state.backend.get_doc(_video_path(state, video_id)) is None:
        raise NotFound(f"video not found: {video_id!r}")
    if not prompt or not prompt.strip():
        raise ValueError("prompt is required — it is what the chunk row is for")
    if status not in _VALID_CHUNK_STATUS:
        raise ValueError(f"status must be one of {sorted(_VALID_CHUNK_STATUS)}")
    n = int(n)
    if n < 1:
        raise ValueError("chunk numbers start at 1")
    path = _chunk_path(state, video_id, n)
    existing = state.backend.get_doc(path)
    # The version counts VIDEO files: registering keyframes for a row, or
    # remaking them, does not make the joined result stale.
    version = (existing.get("version", 0) if existing else 0) + (1 if local_path else 0)
    if version == 0:
        version = 1 if local_path else 0
    blob = existing.get("blob_path") if existing else None
    last_frame = existing.get("last_frame_blob") if existing else None
    # The GO gate, enforced where it can be. A video in the keyframe flow
    # (any row with a boundary image) takes a generated file for a row only
    # when the user turned GO on in the tab, or says so in chat — then the
    # caller passes `user_approved=True`, a claim that stands in the
    # transcript. A local model generated every row without waiting; the
    # guide sentence alone did not hold. The gate is per VIDEO, not per row:
    # gating only rows that already had keyframes let a brand-new row with a
    # file straight through, which read as random (feedback 8d13ce57cd2a).
    # `render` is not the approval — it is the "generate this next" mark.
    #
    # And what let the file through is KEPT on the row. The gate used to take
    # the claim and store nothing: GO is turned off once a row is rendered,
    # so a file was left with no word of whether it was made on an approval,
    # and the next session had nothing to go by (feedback bfa1f28899ef).
    #   "go"      GO was on in the tab when the file was registered
    #   "chat"    the caller passed user_approved=True
    #   "ungated" the video had no keyframes: the gate did not apply
    approved_by = None
    if local_path:
        in_keyframe_flow = bool(
            (existing or {}).get("first_image_blob") or (existing or {}).get("last_image_blob")
            or first_image or last_image or any(
                c.get("first_image_blob") or c.get("last_image_blob")
                for _, c in state.backend.list_collection(_chunks_path(state, video_id))))
        go_on = bool((existing or {}).get("render"))
        approved_by = "go" if go_on else "chat" if user_approved else None if in_keyframe_flow else "ungated"
        if approved_by is None:
            raise ValueError(
                f"chunk {n}: GO is off. This video is in the keyframe flow, so a generated "
                "file is registered only for a row the user approved — GO on in the Video tab "
                "(list_video_chunks → render true), or approval in chat, in which case pass "
                "user_approved=True with the file. Do not pass it otherwise.")
    if local_path:
        p = pathlib.Path(local_path).expanduser()
        if not p.is_file():
            raise FileNotFoundError(f"chunk file not found: {local_path}")
        blob = _chunk_blob_path(state, video_id, n, version, p.suffix.lstrip(".") or "mp4")
        state.backend.put_blob(blob, p.read_bytes())
        # The frame the shot ACTUALLY ends on. The keyframe (`last_image`) is
        # what the generator was aimed at; the generated shot ends where it
        # ends, and the next continuous shot has to start from that or the
        # join jumps (feedback 537a8b9bbdda: a sit-down transition was lost
        # because the next shot started from the "sitting" keyframe while the
        # previous one still ended standing).
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            png = pathlib.Path(tmp) / "last.png"
            if extract_last_frame(p, png, _runner=_frame_runner):
                # Tied to the file's version: one tail per generated file.
                last_frame = _boundary_blob_path(state, video_id, n, "tail", "png", f"v{version}")
                state.backend.put_blob(last_frame, png.read_bytes())
            else:
                last_frame = None
    prev_first = existing.get("first_image_blob") if existing else None
    prev_last = existing.get("last_image_blob") if existing else None
    first_blob = _upload_image(state, video_id, n, "first", first_image, prev_first) or prev_first
    last_blob = _upload_image(state, video_id, n, "last", last_image, prev_last) or prev_last
    now = now_iso()
    # When each PIECE last changed — the tab shows it under the image / file.
    # One updated_at for the row said nothing about which of the four things
    # in it was new (user, 2026-09-27).
    prev = existing or {}
    doc = {
        "first_image_at": now if first_image else prev.get("first_image_at"),
        "last_image_at": now if last_image else prev.get("last_image_at"),
        "file_at": now if local_path else prev.get("file_at"),
        "n": n,
        "prompt": prompt.strip(),
        "blob_path": blob,
        "continuous": bool(continuous),
        "status": status,
        "metrics": metrics or None,
        "seed": seed,
        "notes": notes,
        "version": version,
        "first_image_blob": first_blob,
        "last_image_blob": last_blob,
        # The frame the registered file ends on (None: no file, or no ffmpeg).
        "last_frame_blob": last_frame,
        # GO: generate this row on the next render. Off until the user turns
        # it on in the tab (or the caller says so); a row registered with its
        # video already made keeps whatever it had.
        "render": (bool(render) if render is not None
                   else (existing.get("render", False) if existing else False)),
        # Of the FILE on the row, and of that version of it: an edit to the
        # prompt or a new keyframe leaves it as it was.
        "approved_by": approved_by if local_path else prev.get("approved_by"),
        "approved_at": now if local_path else prev.get("approved_at"),
        "approved_version": version if local_path else prev.get("approved_version"),
        "line": (line.strip() or None) if line is not None else prev.get("line"),
        "t_seconds": t_seconds if t_seconds is not None else prev.get("t_seconds"),
        "created_at": existing.get("created_at", now) if existing else now,
        "updated_at": now,
    }
    state.backend.set_doc(path, doc)
    video = state.backend.get_doc(_video_path(state, video_id)) or {}
    return {**_told(doc, video.get("pipeline"), video.get("line_max_chars")), "video_id": video_id,
            "join": join_state(video, list_video_chunks(state, video_id))}


def update_video_chunk(
    state: State, video_id: str, n: int, *,
    first_image: str | None = None, last_image: str | None = None, **fields,
) -> dict:
    """Patch a chunk's prompt, continuity, status, metrics, seed, notes or GO
    without touching its file. `first_image` / `last_image` replace the
    row's boundary images the same way `add_video_chunk` sets them (no
    version bump): attaching a keyframe to a registered row used to need
    the whole row re-sent through `add_video_chunk` (feedback 2bea78ec5bb0)."""
    n = int(n)
    path = _chunk_path(state, video_id, n)
    if state.backend.get_doc(path) is None:
        raise NotFound(f"chunk {n} not found for video {video_id!r}")
    unknown = set(fields) - {"prompt", "continuous", "status", "metrics", "seed", "notes", "render",
                             "line", "t_seconds"}
    if unknown:
        raise ValueError(f"update_video_chunk does not take {sorted(unknown)}")
    allowed = {k: v for k, v in fields.items() if v is not None}
    if "line" in allowed:
        allowed["line"] = allowed["line"].strip() or None      # an empty line takes it away
    if "t_seconds" in allowed:
        allowed["t_seconds"] = _seconds(allowed["t_seconds"])
    existing = state.backend.get_doc(path) or {}
    if first_image is not None:
        allowed["first_image_blob"] = _upload_image(
            state, video_id, n, "first", first_image, existing.get("first_image_blob"))
        allowed["first_image_at"] = now_iso()
    if last_image is not None:
        allowed["last_image_blob"] = _upload_image(
            state, video_id, n, "last", last_image, existing.get("last_image_blob"))
        allowed["last_image_at"] = now_iso()
    if "render" in allowed:
        allowed["render"] = bool(allowed["render"])
    if "status" in allowed and allowed["status"] not in _VALID_CHUNK_STATUS:
        raise ValueError(f"status must be one of {sorted(_VALID_CHUNK_STATUS)}")
    if "continuous" in allowed:
        allowed["continuous"] = bool(allowed["continuous"])
    allowed["updated_at"] = now_iso()
    state.backend.update_doc(path, allowed)
    video = state.backend.get_doc(_video_path(state, video_id)) or {}
    return _told(state.backend.get_doc(path), video.get("pipeline"), video.get("line_max_chars"))


def _seconds(value) -> float | None:
    """A place in the video: seconds from its start. None stays None."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        raise ValueError(f"t_seconds is seconds from the start of the video — a number, 0 or more; got {value!r}")
    return float(value)


_CHUNK_IMAGE_WHICH = ("start", "first", "last", "tail")


def get_video_chunk_image(
    state: State, video_id: str, n: int, *, which: str = "start",
    dest_path: str | None = None, dest_dir: str = ".",
) -> dict:
    """Write one of a chunk's images to disk and say which file it was.

    `which`: "start" = what this row must be generated FROM
    (`first_image_effective`: its own first image, else the previous row's
    actual last frame, else the previous row's keyframe); "first" / "last" =
    its own keyframes; "tail" = the frame its file actually ends on.

    This is the file the user confirmed in the tab. Local files named by
    hand ("shower_b3.png", "shower_b3_v2.png") drift from it — a session
    generated a chunk from an older local image while the confirmed one sat
    in the row (2026-09-27). Fetch, then generate from the fetched path."""
    if which not in _CHUNK_IMAGE_WHICH:
        raise ValueError(f"which must be one of {_CHUNK_IMAGE_WHICH}")
    n = int(n)
    rows = {int(r["n"]): r for r in list_video_chunks(state, video_id)}
    row = rows.get(n)
    if row is None:
        raise NotFound(f"chunk {n} not found for video {video_id!r}")
    key = {"start": "first_image_effective", "first": "first_image_blob",
           "last": "last_image_blob", "tail": "last_frame_blob"}[which]
    blob = row.get(key)
    if not blob:
        why = row.get("first_image_missing") if which == "start" else None
        raise NotFound(f"chunk {n} has no {which} image" + (f": {why}" if why else ""))
    data = state.backend.get_blob(blob)
    if data is None:
        raise NotFound(f"chunk {n} {which} image missing in storage: {blob}")
    ext = blob.rsplit(".", 1)[-1] if "." in blob.rsplit("/", 1)[-1] else "png"
    dest = (pathlib.Path(dest_path).expanduser() if dest_path
            else pathlib.Path(dest_dir).expanduser() / f"{video_id}-{n:03d}.{which}.{ext}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(data)
    # The local file first: it is what the caller asked for, and the key
    # beside it was read as a second place to look.
    return {"path": str(dest), "bytes": len(data),
            "video_id": video_id, "n": n, "which": which,
            "source": row.get("first_image_source") if which == "start" else which,
            "from_chunk": row.get("first_image_from") if which == "start" else n,
            "blob_path": blob,
            "blob_note": "`path` is the file on this machine. `blob_path` is where it is kept in cloud "
                         "storage — not a local path, nothing to look for.",
            "updated_at": row.get("updated_at")}


def delete_video_chunk(state: State, video_id: str, n: int) -> bool:
    path = _chunk_path(state, video_id, int(n))
    if state.backend.get_doc(path) is None:
        return False
    state.backend.delete_doc(path)
    return True


def list_video_chunks(
    state: State, video_id: str, *, fields: list[str] | None = None,
) -> list[dict]:
    """The video's chunks in order, each with its open-comment count.
    `fields` narrows each row to those keys (plus `n`): a video with long
    prompts makes the full list heavy when only GO or the boundary images
    are wanted."""
    video = state.backend.get_doc(_video_path(state, video_id))
    if video is None:
        raise NotFound(f"video not found: {video_id!r}")
    open_by_chunk: dict[int, int] = {}
    for _, c in state.backend.list_collection(_comments_path(state, video_id)):
        if c.get("chunk") is not None and (c.get("status") or "open") == "open":
            open_by_chunk[int(c["chunk"])] = open_by_chunk.get(int(c["chunk"]), 0) + 1
    rows = [{**d, "open_comments": open_by_chunk.get(int(d.get("n", 0)), 0)}
            for _, d in state.backend.list_collection(_chunks_path(state, video_id))]
    rows.sort(key=lambda r: int(r.get("n", 0)))
    # A continuous row's first frame is the previous row's last: say which
    # file that is, so the generator has both boundaries without guessing.
    # Once the previous row has a FILE, its actual last frame
    # (`last_frame_blob`) is the truth and the keyframe was only the aim —
    # a shot that was meant to end sitting but ends standing must be
    # continued from standing (feedback 537a8b9bbdda). Before the file
    # exists the keyframe is all there is. Only the IMMEDIATELY previous
    # row counts: when that row has neither, the answer is "missing", not an
    # older row's last — a plausible wrong keyframe got approved that way
    # (feedback 2bea78ec5bb0). `first_image_source` says which it was.
    prev_last, prev_source = None, None
    for r in rows:
        own_first = r.get("first_image_blob")
        inherits = r.get("continuous", True) and not own_first
        r["first_image_effective"] = prev_last if inherits else own_first
        r["first_image_from"] = (int(r.get("n", 0)) - 1) if (inherits and prev_last) else None
        r["first_image_source"] = (prev_source if inherits and prev_last
                                   else ("own" if own_first else None))
        r["first_image_missing"] = (
            f"chunk {int(r.get('n', 0)) - 1} has no last_image and no file, so this continuous row has no first frame"
            if inherits and not prev_last and int(r.get("n", 0)) > 1 else None)
        if r.get("last_frame_blob"):
            prev_last, prev_source = r["last_frame_blob"], "previous_actual_last_frame"
        else:
            prev_last, prev_source = r.get("last_image_blob"), "previous_keyframe"
    # What each row needs, and from whom — first in the row, and kept when the
    # row is narrowed: it is what a narrowed read ("which rows have GO?") is for.
    rows = [_told(r, video.get("pipeline"), video.get("line_max_chars")) for r in rows]
    if fields:
        # A name no row has is refused, by name. It used to be dropped: asked
        # for seven fields, the list answered with six and said nothing, and
        # "not stored" could not be told from "not listed" (feedback
        # bfa1f28899ef). Known = what the rows themselves carry, so the list
        # cannot fall behind a field added later.
        known = set(_ROW_FIELDS).union(*(r.keys() for r in rows))
        unknown = sorted(set(fields) - known)
        if unknown:
            hint = (" (`user_approved` is the argument a file is registered with; what was recorded of it "
                    "is `approved_by`, `approved_at`, `approved_version`.)" if "user_approved" in unknown else "")
            raise ValueError(f"list_video_chunks: a chunk row has no field {unknown}.{hint} "
                             f"A row has: {sorted(known)}")
        rows = [_narrowed(r, set(fields)) for r in rows]
    return rows


# What a row carries when the video has no rows to read it off.
_ROW_FIELDS = ("n", "file_state", "next", "prompt", "blob_path", "continuous", "status", "metrics", "seed", "notes",
               "version", "render", "first_image_blob", "last_image_blob", "last_frame_blob", "first_image_at",
               "last_image_at", "file_at", "created_at", "updated_at", "open_comments", "first_image_effective",
               "first_image_from", "first_image_source", "first_image_missing", "line_chars", "line_over",
               *_LATER_FIELDS)


def join_state(video: dict, chunks: list[dict]) -> dict:
    """Is the joined file current for these chunks? `joined_from` on the
    video records the (n, version) pairs the join was built from; any chunk
    added, removed or regenerated since makes it stale — the Video-tab
    analogue of a figure going stale under its analysis."""
    joined = video.get("joined_from")
    chunks = [c for c in chunks if c.get("blob_path")]   # keyframe-only rows are not joinable yet
    if not chunks:
        return {"joined": bool(joined), "stale": False, "reason": None}
    have = {(int(c["n"]), int(c.get("version", 1))) for c in chunks}
    if not joined:
        return {"joined": False, "stale": True, "reason": "never joined"}
    was = {(int(j["n"]), int(j["version"])) for j in joined}
    if was == have:
        return {"joined": True, "stale": False, "reason": None,
                "joined_at": video.get("joined_at")}
    changed = sorted({n for n, _ in have ^ was})
    return {"joined": True, "stale": True,
            "reason": f"chunks changed since the join: {changed}",
            "joined_at": video.get("joined_at")}


def join_video_chunks(
    state: State, video_id: str, *, output_path: str | None = None,
    reencode: bool = False, local_path: str | None = None, _runner=None,
) -> dict:
    """The joined file of a chunked video — made here, or handed in.

    Without `local_path`: concatenate the chunk files, in order, into the
    video's own file (needs ffmpeg; streams copied, `reencode=True` or the
    automatic fallback transcodes). With `local_path`: the caller already
    joined it (its own pipeline, a crossfade, a mix) and this is that file;
    it is stored the same way, with `joined_from` recorded from the rows as
    they stand. Either way the joined file lives on the VIDEO, above the
    rows — never as a chunk row of its own (feedback a5aefa9ac1f4)."""
    import shutil
    import subprocess
    import tempfile

    video = get_video(state, video_id)
    chunks = [c for c in list_video_chunks(state, video_id) if c.get("blob_path")]
    if not chunks:
        raise ValueError("no chunks with files to join")
    missing = [c["n"] for c in list_video_chunks(state, video_id) if not c.get("blob_path")]
    if local_path:
        p = pathlib.Path(local_path).expanduser()
        if not p.is_file():
            raise FileNotFoundError(f"joined file not found: {local_path}")
        return _store_joined(state, video_id, p.read_bytes(), chunks, how="provided",
                             missing=missing, local_path=str(p), of_the_file=_of_a_new_file(p, {}))
    del video
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None and _runner is None:
        return {"error": "ffmpeg is not on PATH on this machine — install it "
                         "(Debian/Ubuntu: sudo apt install -y ffmpeg · macOS: brew install ffmpeg)"}

    def run(cmd: list[str]) -> tuple[int, str]:
        if _runner is not None:
            return _runner(cmd)
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
        return proc.returncode, (proc.stderr or proc.stdout or "")[-600:]

    with tempfile.TemporaryDirectory() as tmp:
        tmpd = pathlib.Path(tmp)
        listing = []
        for c in chunks:
            data = state.backend.get_blob(c["blob_path"])
            if data is None:
                raise NotFound(f"chunk {c['n']} file missing in storage: {c['blob_path']}")
            f = tmpd / f"chunk-{int(c['n']):03d}.mp4"
            f.write_bytes(data)
            listing.append(f"file '{f}'")
        (tmpd / "list.txt").write_text("\n".join(listing) + "\n", encoding="utf-8")
        out = tmpd / "joined.mp4"
        base = [ffmpeg or "ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(tmpd / "list.txt")]
        attempts = []
        if not reencode:
            code, log = run(base + ["-c", "copy", str(out)])
            attempts.append(("copy", code))
        if reencode or attempts[-1][1] != 0 or not out.is_file():
            code, log = run(base + ["-c:v", "libx264", "-preset", "veryfast", "-crf", "18",
                                    "-c:a", "aac", "-movflags", "+faststart", str(out)])
            attempts.append(("reencode", code))
        if code != 0 or not out.is_file():
            return {"error": f"ffmpeg failed ({attempts}): {log}"}
        data = out.read_bytes()
        of_the_file = _of_a_new_file(out, {})      # while the joined file is still here
        if output_path:
            dest = pathlib.Path(output_path).expanduser()
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
    return _store_joined(state, video_id, data, chunks, how=attempts[-1][0],
                         missing=missing, local_path=output_path, of_the_file=of_the_file)


def _store_joined(state: State, video_id: str, data: bytes, chunks: list[dict], *,
                  how: str, missing: list, local_path: str | None,
                  of_the_file: tuple[dict, dict]) -> dict:
    """`of_the_file`: the joined file's length and frame rate and, for each
    that could not be measured, why — the video takes them, or None, never
    what its earlier file had."""
    measured, not_measured = of_the_file
    blob = _blob_path(state, video_id, "mp4")
    state.backend.put_blob(blob, data)
    joined_from = [{"n": int(c["n"]), "version": int(c.get("version", 1))} for c in chunks]
    fields = {
        "blob_path": blob,
        "joined_from": joined_from,
        "joined_at": now_iso(),
        "join_requested_at": None,
        "updated_at": now_iso(),
        **measured,
    }
    state.backend.update_doc(_video_path(state, video_id), fields)
    out = {
        "video_id": video_id, "blob_path": blob, "chunks": len(chunks),
        "joined_from": joined_from, "how": how, "bytes": len(data),
        "skipped_without_file": missing,
        "local_path": local_path,
        **measured,
    }
    if not_measured:
        out["not_measured"] = not_measured
    return out
