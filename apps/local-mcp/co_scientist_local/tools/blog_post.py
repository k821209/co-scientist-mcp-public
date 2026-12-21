"""A paper as a DRAFT on the account's own Blogger blog.

The person connects their Google account once, on the dashboard's Account
page; the grant is held by the `blogger` Cloud Function, never here. This
module renders a paper into the one HTML string a post takes and hands it to
that function, which writes a draft and nothing else — publishing is a button
the person presses on Blogger.

What a post is, compared with an export:

* One string. Blogger's API has no upload beside a post, so each figure's
  image is carried inside the HTML as a `data:` address, made smaller first
  when it is large. Whether a given blog theme shows such an image at full
  width is the theme's affair.
* The post's title is the paper's; the body starts at the first section — no
  title line and no author block, both of which a blog draws itself.
* Citations are numbered in order of appearance with the list of the cited
  works at the end (no citation style file — the same house form as a
  report's .docx).
* A formula is left as typed (`$x_i$`): nothing here can typeset one, and a
  blog shows it as mathematics only if its theme loads a formula renderer.
  The count is in the reply.

The text steps are the export's own (tools/exports.py), in the order that
lets a citation inside a caption be numbered with the body's.
"""
from __future__ import annotations

import base64
import html as _html
import io
import json
import os
import pathlib
import re
import urllib.error
import urllib.request

from .. import bearer
from ..constants import DEFAULT_FIREBASE_PROJECT_ID
from ..state import DASHBOARD_BASE_URL, State
from ..util import now_iso
from . import dollar_math as _math
from . import exports as _exports
from . import figures as _figures
from . import label_words as _label_words
from . import numbered_citations as _numcite
from . import papers as _papers
from . import references as _references
from . import tables as _tables

FUNCTION_URL_TEMPLATE = "https://us-central1-{project_id}.cloudfunctions.net/blogger"
CONNECT_AT = f"{DASHBOARD_BASE_URL}/account#blogger"

# The function refuses a body over this many characters; said here first, with
# what made it large. Blogger's own limit is not documented and not measured.
HTML_MAX = 8_000_000
# A figure wider or taller than this is made smaller before it is carried:
# a post column is a few hundred pixels wide, and base64 adds a third.
IMAGE_MAX_SIDE = 1600
# Past this size a picture without transparency is tried as JPEG as well, and
# the smaller of the two is carried.
_TRY_JPEG_OVER = 400_000

_MARK = "<!--scivo-figure:{n}-->"
_MARK_RE = re.compile(r"<!--scivo-figure:(\d+)-->\s*<p>(.*?)</p>", re.S)
_MATH_TOKEN = "SCIVOFORMULA{i:05d}X"
_MATH_TOKEN_RE = re.compile(r"SCIVOFORMULA(\d{5})X")


# ── the HTML ──────────────────────────────────────────────────────────────

def _carried(data: bytes, name: str) -> tuple[str, bytes] | None:
    """(mime type, bytes) for an image as it goes into the post, or None for
    something that is not a picture a browser shows."""
    if pathlib.Path(name).suffix.lower() == ".svg":
        return "image/svg+xml", data
    try:
        from PIL import Image
        img = Image.open(io.BytesIO(data))
        img.load()
    except Exception:
        return None
    fmt = (img.format or "").upper()
    small = max(img.size) <= IMAGE_MAX_SIDE
    if small and fmt in ("PNG", "JPEG", "GIF", "WEBP") and len(data) <= _TRY_JPEG_OVER:
        return f"image/{fmt.lower()}", data
    if not small:
        img.thumbnail((IMAGE_MAX_SIDE, IMAGE_MAX_SIDE))
    has_alpha = img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info)
    out = io.BytesIO()
    (img if img.mode in ("RGB", "RGBA", "L", "LA", "P") else img.convert("RGBA")).save(
        out, "PNG", optimize=True)
    best = ("image/png", out.getvalue())
    if not has_alpha and len(best[1]) > _TRY_JPEG_OVER:
        jpg = io.BytesIO()
        img.convert("RGB").save(jpg, "JPEG", quality=88, optimize=True)
        if len(jpg.getvalue()) < len(best[1]):
            best = ("image/jpeg", jpg.getvalue())
    return best


def _place_figures(text: str, entries: dict, usable: set[int]) -> tuple[str, set[int]]:
    """`![alt](figure:N)` in prose → a marker line and the caption under it.

    The caption stays in the text, so the citations and cross-references in
    it are resolved with everything else; the marker and the paragraph after
    it become one <figure> once the HTML exists. An embed shown as code is
    the syntax being shown and is left alone.
    """
    placed: set[int] = set()

    def repl(m: re.Match) -> str:
        alt, num = m.group(1), int(m.group(2))
        entry = entries.get(num)
        if entry is None:
            return alt
        fig, supp = entry
        if num not in usable:
            return alt or f"**{_exports._display_label('Figure', num, supplementary=supp)}**"
        placed.add(num)
        caption = alt or _exports._figure_alt(fig, supplementary=supp)
        return f"\n\n{_MARK.format(n=num)}\n\n{caption}\n\n"

    out = [seg if is_code else _exports._INLINE_FIGURE_RE.sub(repl, seg)
           for is_code, seg in _numcite.split_code(text)]
    return "".join(out), placed


def render_post(state: State, slug: str) -> dict:
    """The paper as a post: {title, html, figures, figures_without_image,
    tables, references, unmatched_citations, math_spans, image_bytes}."""
    bundle = _papers.get_paper_state(state, slug)
    paper = bundle["paper"]
    parts = []
    for s in sorted(bundle["sections"], key=lambda x: x.get("sort_order", 999)):
        body = (s.get("body") or "").strip()
        if body:
            parts.append(f"## {(s.get('title') or s.get('key') or 'Section').strip()}\n\n{body}")
    if not parts:
        raise ValueError(f"{slug!r} has nothing written in any section — there is no post to make")

    split_supp = _exports.numbers_supplementary(paper)
    figs = _figures.list_figures(state, slug, supplementary=False if split_supp else None)
    supp_figs = _figures.list_figures(state, slug, supplementary=True) if split_supp else []
    tbls = _tables.list_tables(state, slug, supplementary=False if split_supp else None)
    supp_tbls = _tables.list_tables(state, slug, supplementary=True) if split_supp else []
    refs = _references.list_references(state, slug)

    # Each main figure's image, as it will be carried. A slot with no image,
    # or with a file no browser shows, is left out of the post and named.
    images: dict[int, tuple[str, bytes]] = {}
    missing: list[int] = []
    for fig in figs:
        num = fig.get("figure_number")
        data = state.backend.get_blob(fig["blob_path"]) if fig.get("blob_path") else None
        carried = _carried(data, fig["blob_path"]) if data else None
        if carried is None:
            missing.append(num)
        else:
            images[num] = carried

    with _label_words.scope():
        text = "\n\n".join(parts)
        words = _label_words.choose(text)
        _label_words.use(words)
        text = _exports._escape_thematic_breaks(text)
        text, placed_figs = _place_figures(
            text, _exports._by_number(figs, supp_figs, "figure_number"), set(images))
        text, placed_tbls = _exports._rewrite_inline_table_refs(
            text, tbls, supp_tbls, placeable={t["table_number"] for t in tbls})
        tbl_appendix = _exports._tables_appendix(tbls, [], heading=words.heading("Tables"),
                                                 skip=placed_tbls)
        if tbl_appendix:
            text = text.rstrip() + "\n\n" + tbl_appendix
        rest = [f for f in figs if f.get("figure_number") in images
                and f.get("figure_number") not in placed_figs]
        if rest:
            text = text.rstrip() + f"\n\n## {words.heading('Figures')}\n\n" + "\n\n".join(
                f"{_MARK.format(n=f['figure_number'])}\n\n"
                f"{_exports._figure_alt(f, supplementary=False)}" for f in rest) + "\n"
        # After the captions are in the text, so a citation in one is numbered.
        text, cited, unmatched = _numcite.render_numbered(text, refs)
        if cited:
            listed = "\n".join(
                f"{i}. " + re.sub(r"(https?://\S+)$", r"<\1>", _numcite.format_reference(r))
                for i, r in enumerate(cited, start=1))
            text = _numcite.place_reference_list(
                text, listed, heading="## " + words.heading("References"))
        text = _exports._rewrite_inline_ref_tokens(text, number_supplementary=split_supp)

    # A formula is taken out before the markdown is read — `_` and `*` inside
    # one are not emphasis — and put back as it was typed.
    formulas = _math.spans(text)
    kept, last, out = [], 0, []
    for i, span in enumerate(formulas):
        out += [text[last:span.start], _MATH_TOKEN.format(i=i)]
        kept.append(text[span.start:span.end])
        last = span.end
    text = "".join(out) + text[last:]

    from markdown_it import MarkdownIt
    html = MarkdownIt("commonmark").enable(["table", "strikethrough"]).render(text)
    html = _MATH_TOKEN_RE.sub(lambda m: _html.escape(kept[int(m.group(1))]), html)

    image_bytes = 0
    shown: set[int] = set()

    def figure(m: re.Match) -> str:
        nonlocal image_bytes
        num = int(m.group(1))
        mime, data = images[num]
        image_bytes += len(data)
        shown.add(num)
        label = _html.escape(words.label("Figure", num, supplementary=False,
                                         offset=_figures.SUPPLEMENTARY_NUMBER_OFFSET))
        return (f'<figure>\n<img src="data:{mime};base64,{base64.b64encode(data).decode()}" '
                f'alt="{label}" style="max-width:100%;height:auto">\n'
                f"<figcaption>{m.group(2)}</figcaption>\n</figure>")

    html = _MARK_RE.sub(lambda m: figure(m) if int(m.group(1)) in images else m.group(0), html)
    return {
        "title": (paper.get("title") or slug).strip(),
        "html": html,
        "figures": len(shown),
        "figures_without_image": sorted(n for n in missing if isinstance(n, int)),
        "tables": len(tbls),
        "references": len(cited),
        "unmatched_citations": list(unmatched),
        "math_spans": len(formulas),
        "image_bytes": image_bytes,
    }


def _warnings(post: dict) -> list[str]:
    said = []
    if post["figures_without_image"]:
        which = ", ".join(f"Figure {n}" for n in post["figures_without_image"])
        said.append(f"{which}: no image that can be shown is registered, so it is not in the post")
    if post["unmatched_citations"]:
        said.append("cited but not among the paper's references, left in the text as typed: "
                    + ", ".join(post["unmatched_citations"]))
    if post["math_spans"]:
        said.append(f"{post['math_spans']} formula(s) are in the post as typed ($…$): a blog shows "
                    "them as mathematics only if its theme loads a formula renderer")
    return said


# ── the function ──────────────────────────────────────────────────────────

def _ask(state: State, payload: dict) -> tuple[int, dict]:
    """One request to the `blogger` function, as this account."""
    if state.get_id_token is None:
        raise RuntimeError("the Blogger connection needs a signed in account: this session "
                           "has no account token (it was not started with a project API key)")
    project = os.environ.get("FIREBASE_PROJECT_ID", DEFAULT_FIREBASE_PROJECT_ID)
    req = bearer.request(
        FUNCTION_URL_TEMPLATE.format(project_id=project), token=state.get_id_token(),
        data=json.dumps(payload).encode(), method="POST",
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=90) as resp:
            status, raw = resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        status, raw = exc.code, exc.read()
    try:
        body = json.loads(raw.decode(errors="replace") or "{}")
    except ValueError:
        body = {}
    return status, body if isinstance(body, dict) else {}


def _about_the_connection(body: dict) -> bool:
    return body.get("connected") is False or bool(body.get("needs_reconnect"))


def _refusal(status: int, body: dict) -> str:
    said = body.get("error")
    if not (isinstance(said, str) and said):
        # No sentence of the function's: at 404 it is the platform answering
        # for a function that is not deployed.
        said = ("sending to Blogger is not set up on Scivo's side yet" if status == 404
                else f"the Blogger function answered {status} with no reason")
    if _about_the_connection(body):
        said += f" ({CONNECT_AT})"
    return said


def list_blogs(state: State, *, call=None) -> dict:
    """The blogs of the connected Blogger account."""
    call = call or (lambda payload: _ask(state, payload))
    status, body = call({"action": "blogs"})
    if status == 200:
        return {"connected": True, "blogs": list(body.get("blogs") or [])}
    if body.get("connected") is False:
        return {"connected": False, "blogs": [], "connect_at": CONNECT_AT,
                "note": "no Blogger is connected to this account — a person connects one on "
                        "the dashboard's Account page, Connections tab; a session cannot"}
    raise ValueError(_refusal(status, body))


def send_blog_draft(
    state: State,
    slug: str,
    *,
    blog_id: str | None = None,
    labels: list[str] | None = None,
    new_post: bool = False,
    dry_run: bool = False,
    call=None,
) -> dict:
    call = call or (lambda payload: _ask(state, payload))
    post = render_post(state, slug)          # NotFound for a paper that is not there
    paper_path = _papers._paper_path(state, slug)
    paper = state.backend.get_doc(paper_path) or {}
    facts = {k: post[k] for k in ("title", "figures", "figures_without_image", "tables",
                                  "references", "math_spans")}
    facts["html_chars"] = len(post["html"])
    facts["warnings"] = _warnings(post)
    if len(post["html"]) > HTML_MAX:
        raise ValueError(
            f"the post is {len(post['html']):,} characters and the limit is {HTML_MAX:,}. "
            f"{post['image_bytes']:,} bytes of it are the {post['figures']} figure image(s) "
            "carried inside the post — fewer or smaller figures make it fit")
    if dry_run:
        return {"dry_run": True, **facts,
                "note": "nothing was sent; without dry_run this becomes a draft on the blog"}

    kept = paper.get("blogger") if isinstance(paper.get("blogger"), dict) else {}
    blog = str(blog_id or kept.get("blog_id") or "").strip()
    if not blog:
        found = list_blogs(state, call=call)
        if not found["connected"]:
            raise ValueError(f"{found['note']} ({CONNECT_AT})")
        if not found["blogs"]:
            raise ValueError("the connected Google account has no blog yet — one is made at "
                             "https://www.blogger.com")
        if len(found["blogs"]) > 1:
            names = "; ".join(f"{b.get('name') or 'untitled'} ({b.get('id')})" for b in found["blogs"])
            raise ValueError(f"the account has {len(found['blogs'])} blogs — say which with "
                             f"blog_id: {names}")
        blog = str(found["blogs"][0]["id"])
    # A remembered post is replaced only on the blog it is on.
    replacing = (not new_post and kept.get("post_id") and str(kept.get("blog_id")) == blog)

    payload = {"action": "draft", "blog_id": blog, "title": post["title"], "html": post["html"]}
    if labels:
        payload["labels"] = list(labels)
    if replacing:
        payload["post_id"] = str(kept["post_id"])
    status, body = call(payload)
    if status != 200:
        said = _refusal(status, body)
        # Only when the refusal is about the post: with the connection gone a
        # new post would be refused the same way.
        if replacing and status in (404, 409) and not _about_the_connection(body):
            said += (". The draft this paper was sent as before can no longer be replaced; "
                     "new_post=True makes a new draft and leaves that post as it is")
        raise ValueError(said)

    record = {"blog_id": str(body.get("blog_id") or blog), "post_id": str(body.get("post_id")),
              "edit_url": body.get("edit_url"), "sent_at": now_iso()}
    state.backend.update_doc(paper_path, {"blogger": record})
    return {
        "state": "draft", "created": bool(body.get("created")), **record, **facts,
        "note": "a draft, not published: it is read and published by a person on Blogger, "
                "at edit_url. Sending again replaces this draft while it is still one.",
    }
