"""Deck rendering + PPTX export (Phase 3).

`render_slide` materializes a slide's image based on its render_mode:
  - paper-figure : copies the existing figure blob from the paper
  - ai-image     : substitutes concept placeholders in prompt, calls
                   the configured ImageGenerator
  - code-shape   : agent supplies a local PNG path (the MCP can't safely
                   sandbox arbitrary Python execution); we just register
                   the path
  - hybrid       : treated as code-shape for now

The rendered PNG is uploaded to Storage at
  papers/{slug}/decks/{deck_id}/slides/{slide_id}.png
(keyed by the stable slide_id, not slide_number, so renumber/reorder never
strands a blob) and the slide doc's `image_blob_path` field is updated.

`export_deck_to_pptx` emits a .pptx via python-pptx:
  - image slides   : the rendered PNG, aspect-fitted and centered
  - `text` slides  : a NATIVE (editable) title + bullet layout, themed
                     from the deck concept's palette — not a picture
The slide size follows the deck's `aspect_ratio`. The exported PPTX
opens in Keynote as well as PowerPoint/LibreOffice: on save we strip
the stale `sldSz type` python-pptx leaves after a 16:9 resize and
register `notesMasterIdLst` (an unregistered notesMaster relationship
otherwise makes Keynote refuse the file). A sibling .pdf is produced
via LibreOffice (`soffice`) when available as a read-only convenience,
not a Keynote workaround. python-pptx ships in the base install.
"""
from __future__ import annotations

import functools
import os
import pathlib
import re
import shutil
import subprocess
import tempfile

from ..backends.base import NotFound
from ..state import State
from ..util import now_iso
from . import decks as _decks
from . import figures as _figures


# ─── placeholder resolution ─────────────────────────────────────────────────


_KV_RE = re.compile(r"^\s*([a-zA-Z_]\w*)\s*:\s*(.+?)\s*$")


def _parse_concept(concept: str | None) -> dict[str, str]:
    """Extract {key: value} pairs from a freeform concept string.

    The skill writes the concept like:
        Palette:
          bg: #fafaf7  surface: #ffffff  text: #1a1a1a  accent: #b58900
        Typography:
          display: Inter Bold     body: Inter Regular

    We tokenize on whitespace+colon to harvest any `name: value` pairs the
    skill drops in. Best-effort; placeholders that don't resolve stay as
    `{name}` in the output prompt for visibility.
    """
    if not concept:
        return {}
    pairs: dict[str, str] = {}
    section: str | None = None

    def _store(key: str, value: str) -> None:
        key = key.lower()
        value = _strip_inline_comment(value)
        pairs[key] = value
        if section:
            # Also expose the value under a section-qualified key
            # ("typography.body", "type scale.body") so a key that appears
            # in two blocks doesn't clobber across sections — theme readers
            # prefer their own section (deck bug 3b: the Type-scale `body:`
            # size was overwriting the Typography `body:` font).
            pairs[f"{section}.{key}"] = value

    # Split on whitespace tokens like "accent: #b58900" — also handle
    # multi-word values when the line is one-per-key.
    for raw in concept.splitlines():
        line = raw.strip()
        if not line:
            continue
        # A bare `Header:` line (no value after the colon) opens a section.
        if line.endswith(":") and ":" not in line[:-1]:
            section = line[:-1].strip().lower()
            continue
        # Multiple pairs on a single line ("bg: #fff surface: #f00 text: #000")
        chunks = re.findall(r"([a-zA-Z_]\w*)\s*:\s*([^\s][^,\n]*?)(?=\s+[a-zA-Z_]\w*\s*:|$)", line)
        if chunks:
            for k, v in chunks:
                _store(k, v.strip())
            continue
        m = _KV_RE.match(line)
        if m:
            _store(m.group(1), m.group(2).strip())
    return pairs


def _strip_inline_comment(value: str) -> str:
    """Drop a trailing ` # …` inline comment from a concept value while
    keeping a leading `#rrggbb` hex intact (deck bug 3a: `accent: #1F6FEB  # 파랑`
    used to parse the whole tail into the hex and fall back to the default
    theme). A comment marker is whitespace-then-`#`; a hex value has no
    interior whitespace, so its own leading `#` is never preceded by one."""
    return re.sub(r"\s+#.*$", "", value or "").strip()


# Concept blocks a key can live under — theme readers prefer their own
# section's value over the flat (last-write-wins) one.
_PALETTE_SECTIONS = ("palette", "colors", "colours")
_TYPOGRAPHY_SECTIONS = ("typography", "fonts")
_TYPE_SCALE_SECTIONS = ("type scale", "type_scale", "typescale", "type sizes")


def _scoped(kv: dict, key: str, sections: tuple[str, ...]) -> str | None:
    """Read `key` preferring a section-qualified entry (e.g. `typography.body`)
    over the flat one, so a key present in two concept blocks resolves to the
    value from the right block. Falls back to the flat key for loose concepts
    that don't use section headers (legacy behavior)."""
    for s in sections:
        v = kv.get(f"{s}.{key}")
        if v is not None:
            return v
    return kv.get(key)


def resolve_placeholders(text: str, concept: str | None) -> str:
    """Replace `{name}` tokens with values harvested from the concept.

    Unknown placeholders stay literal so the issue is visible (a slide
    with `{accent}` in its final prompt is a bug the user can see).
    """
    if not text:
        return text
    if "{" not in text:
        return text
    kv = _parse_concept(concept)

    def _sub(m: re.Match) -> str:
        key = m.group(1).lower()
        return kv.get(key, m.group(0))
    return re.sub(r"\{([a-zA-Z_][\w-]*)\}", _sub, text)


def _apply_image_style(prompt: str, deck: dict) -> str:
    """Prepend `deck.image_style` (if set) to an ai-image prompt so every
    region in the deck inherits a consistent visual treatment without
    the agent having to repeat the style hint per slide. No-op when
    image_style is empty / missing. Style goes FIRST so the rest of the
    prompt anchors the subject — gpt-image weights early tokens.
    """
    style = (deck.get("image_style") or "").strip()
    if not style:
        return prompt
    body = (prompt or "").strip()
    if not body:
        return style
    return f"{style}. {body}"


# ─── slide rendering ────────────────────────────────────────────────────────

# Deck aspect ratio → (width_in, height_in) for the PPTX page.
_ASPECT_TO_SIZE = {
    "16:9": (13.333, 7.5),
    "16:10": (12.0, 7.5),
    "4:3": (10.0, 7.5),
}

# Standard aspect ratios an image generator accepts — used to match a
# region's box shape (the original co-scientist's todo 052: pass the
# region aspect to the generator, not the deck aspect).
_STD_ASPECTS = {"1:1": 1.0, "4:3": 4 / 3, "3:4": 3 / 4, "16:9": 16 / 9, "9:16": 9 / 16}


def _nearest_aspect(width: float, height: float) -> str:
    """Pick the standard aspect-ratio string closest to width:height."""
    if height <= 0:
        return "1:1"
    ratio = width / height
    return min(_STD_ASPECTS, key=lambda k: abs(_STD_ASPECTS[k] - ratio))


def _deck_aspect_size(deck: dict) -> tuple[float, float]:
    """The deck's slide dimensions in inches."""
    return _ASPECT_TO_SIZE.get(
        deck.get("aspect_ratio") or "16:9", _ASPECT_TO_SIZE["16:9"],
    )


def _slide_blob_path(state: State, slug: str, deck_id: str, slide_id: str) -> str:
    # Keyed by the stable slide_id, NOT slide_number — so renumber_deck /
    # reorder_deck / insert never strand a blob or make two slides share one.
    return state.project_path(
        "papers", slug, "decks", deck_id, "slides", f"{slide_id}.png",
    )


def _region_blob_path(
    state: State, slug: str, deck_id: str, slide_id: str, region_id: str,
) -> str:
    return state.project_path(
        "papers", slug, "decks", deck_id, "slides",
        slide_id, "regions", f"{region_id}.png",
    )


def _figure_png(state: State, slug: str, figure_number) -> bytes:
    """Fetch a paper figure's image bytes, or raise NotFound."""
    fig = _figures.get_figure(state, slug, int(figure_number))
    if not fig or not fig.get("blob_path"):
        raise NotFound(
            f"figure {figure_number!r} has no blob_path on paper {slug!r}"
        )
    blob = state.backend.get_blob(fig["blob_path"])
    if blob is None:
        raise NotFound(f"figure {figure_number!r} blob is empty")
    return blob


def _png_size(data: bytes) -> tuple[int, int] | None:
    """(width, height) in pixels from a PNG header, or None if not a PNG."""
    if (len(data) >= 24 and data[:8] == b"\x89PNG\r\n\x1a\n"
            and data[12:16] == b"IHDR"):
        import struct
        return struct.unpack(">II", data[16:24])
    return None


def _image_dims(data: bytes) -> dict:
    """`{image_width, image_height}` for a PNG, else empty — stored on the
    placeholder so layout can reconcile the box against the real image."""
    sz = _png_size(data)
    return {"image_width": sz[0], "image_height": sz[1]} if sz else {}


# Sentinel for h.deck_chrome's auto page-number default: "page_number not
# given" (→ use the slide's slide_number) vs. "page_number=None" (→ skip
# the page label). A plain None can't distinguish the two.
_PAGE_AUTO = object()
# Likewise for the page-count denominator: omitted → fill from the deck's
# slide count; explicit None → no "/ N"; explicit int → that literal.
_TOTAL_AUTO = object()


# Tokens that signal a `code` field is an in-place python-pptx snippet
# (renders at export time via _add_code_slide) rather than a `code-shape`
# external script (produces a PNG path the agent supplies via local_path).
# Used by `_infer_render_mode` to disambiguate (todo 010).
_PYPPTX_SNIPPET_SIGNALS = (
    "slide.shapes", "slide.shapes.add", "h.text", "h.title_block",
    "h.accent_stripe", "h.bullet_list", "h.card", "h.image_",
    "h.icon", "h.grid", "h.table", "h.deck_chrome",
    "p.title_slide", "p.title_and_body", "p.chapter_divider",
    "p.hero_with_trailing_evidence", "p.evidence_stack",
    "p.flow_pipeline", "p.metric_tile_row", "p.before_after_split",
    "p.contrast_pair", "p.quadrant_map", "p.numbered_milestone_arc",
    "p.zoom_in_callout", "p.figure_full", "p.gantt_chart",
    "p.title_two_content", "p.title_and_image_grid",
    "MSO_SHAPE.", "Inches(", "Pt(",
)
# What an EXTERNAL image script looks like. The signal list above is an
# allowlist, so every helper added since it was written (h.callout, h.vstack,
# …) fell through it and a slide built only from those was inferred
# "code-shape" — which preview_slide refuses, pointing at render_slide, which
# cannot help either (feedback 67de38826ad2). An allowlist of helper names
# cannot stay complete; what distinguishes the two populations is what the
# script DOES, so code is python-pptx unless it plots.
_EXTERNAL_SCRIPT_SIGNALS = (
    "matplotlib", "pyplot", "plt.", "savefig", "seaborn", "sns.",
    "PIL.Image", "cv2.", "plotly", "graphviz",
)


def _infer_render_mode(slide: dict) -> str:
    """Pick a render mode from which fields the agent populated (todo
    010 — defer the design decision to authoring time). Priority:

      code has python-pptx signal  → "code" (wins over regions[])
      regions[]                    → "hybrid"
      figure_number                → "paper-figure"
      image_blob_path              → "ai-image" (already-rendered image)
      prompt (no blob yet)         → "ai-image" (will be generated)
      code that plots (matplotlib …) → "code-shape" (external PNG script)
      code, anything else          → "code" (python-pptx)
      otherwise                    → "text"

    A python-pptx `code` snippet beats `regions[]`: a code slide
    references its regions as placeholders via `h.image_region`, so
    "code + regions" must run the code — the hybrid path ignores `code`
    and would silently drop the slide's text/shape overlay.

    Explicit `render_mode` on the slide always wins — call this only
    when `slide.get("render_mode")` is None / missing.
    """
    code = (slide.get("code") or "").strip()
    if code and any(s in code for s in _PYPPTX_SNIPPET_SIGNALS):
        return "code"
    if slide.get("regions"):
        return "hybrid"
    if slide.get("figure_number") is not None:
        return "paper-figure"
    if slide.get("image_blob_path"):
        return "ai-image"
    if (slide.get("prompt") or "").strip():
        return "ai-image"
    if code:
        if any(sig in code for sig in _EXTERNAL_SCRIPT_SIGNALS):
            return "code-shape"
        return "code"
    return "text"


def _resolve_mode(slide: dict) -> str:
    """Explicit `render_mode` if set; otherwise infer from populated
    fields (todo 010).

    One exception to "explicit wins": a slide marked `hybrid` that also
    carries a python-pptx `code` snippet is auto-corrected to `code`.
    The hybrid export path ignores `code`, so leaving it hybrid would
    silently drop the slide's text/shape overlay — the exact regression
    that bit decks where `set_slide_regions` ran before `code` was added.
    Code mode runs the snippet, which places each region via
    `h.image_region`. This makes the mode order-independent: it no longer
    matters whether you add regions or code first."""
    explicit = slide.get("render_mode")
    if explicit:
        if explicit == "hybrid":
            code = (slide.get("code") or "").strip()
            if code and any(s in code for s in _PYPPTX_SNIPPET_SIGNALS):
                return "code"
        return explicit
    return _infer_render_mode(slide)


def render_slide(
    state: State,
    slug: str,
    deck_id: str,
    slide_id: str,
    *,
    local_path: str | None = None,
) -> dict:
    """Materialize a slide's image(s) and upload to Storage.

    paper-figure / ai-image : the MCP renders it.
    code-shape              : the agent supplies `local_path` (a PNG it
                              produced locally — the MCP won't exec code).
    hybrid                  : renders every region it can; returns a
                              per-region summary (see render_region).
    text                    : nothing to render — native text at export.
    """
    deck = _decks.get_deck(state, slug, deck_id)
    slide = state.backend.get_doc(_decks._slide_path(state, slug, deck_id, slide_id))
    if slide is None:
        raise NotFound(f"slide not found: {slide_id!r}")
    mode = _resolve_mode(slide)
    slide_number = slide.get("slide_number") or 0

    if mode == "text":
        raise ValueError(
            "text slides carry no image — they render as native PPTX "
            "text on export; nothing to render here"
        )
    if mode == "code":
        # Code slide with regions = image-placeholder layout. Render
        # the regions same as hybrid. Code without regions has nothing
        # to materialize ahead of export.
        if slide.get("regions"):
            return _render_hybrid_slide(state, slug, deck_id, slide, deck)
        raise ValueError(
            "code slide has no regions — its `code` runs at PPTX export "
            "time and populates the slide natively. To pre-render image "
            "placeholders, call set_slide_regions on this slide first."
        )
    if mode == "hybrid":
        return _render_hybrid_slide(state, slug, deck_id, slide, deck)

    png: bytes
    if mode == "paper-figure":
        fig_num = slide.get("figure_number")
        if fig_num is None:
            raise ValueError("paper-figure slide has no figure_number")
        png = _figure_png(state, slug, fig_num)
    elif mode == "ai-image":
        prompt = resolve_placeholders(slide.get("prompt") or "", deck.get("concept"))
        prompt = _apply_image_style(prompt, deck)
        if not prompt.strip():
            raise ValueError("ai-image slide has no prompt")
        png = state.require_image_gen().generate(prompt=prompt, aspect_ratio="16:9")
    elif mode == "code-shape":
        if not local_path:
            raise ValueError(
                "code-shape slide requires local_path — produce the PNG "
                "yourself (matplotlib, python-pptx shapes, etc.) and pass it in."
            )
        png = pathlib.Path(local_path).expanduser().read_bytes()
    else:
        raise ValueError(f"unknown render_mode: {mode!r}")

    blob_path = _slide_blob_path(state, slug, deck_id, slide_id)
    state.backend.put_blob(blob_path, png)
    now = now_iso()
    state.backend.update_doc(
        _decks._slide_path(state, slug, deck_id, slide_id),
        {
            "image_blob_path": blob_path,
            "rendered_at": now,
            "status": "rendered",
            "updated_at": now,
            **_image_dims(png),
        },
    )
    return {
        "slide_id": slide_id,
        "slide_number": slide_number,
        "blob_path": blob_path,
        "size_bytes": len(png),
        "mode": mode,
    }


# ─── hybrid (multi-region) slides ───────────────────────────────────────────


def _update_region(
    state: State, slug: str, deck_id: str, slide_id: str,
    region_id: str, fields: dict,
) -> None:
    """Patch one region (matched by id) inside a slide's `regions` array."""
    path = _decks._slide_path(state, slug, deck_id, slide_id)
    slide = state.backend.get_doc(path)
    regions = list(slide.get("regions") or [])
    for r in regions:
        if r.get("id") == region_id:
            r.update(fields)
            break
    state.backend.update_doc(path, {"regions": regions, "updated_at": now_iso()})


def _render_one_region(
    state: State, slug: str, deck_id: str, slide: dict, deck: dict,
    region: dict, *, local_path: str | None = None,
) -> dict:
    """Render a single region's image, store it, stamp the region doc."""
    rmode = region.get("render_mode")
    region_id = region.get("id")

    if rmode == "paper-figure":
        if region.get("figure_number") is None:
            raise ValueError(f"region {region_id}: paper-figure needs figure_number")
        png = _figure_png(state, slug, region["figure_number"])
    elif rmode == "ai-image":
        prompt = resolve_placeholders(region.get("prompt") or "", deck.get("concept"))
        prompt = _apply_image_style(prompt, deck)
        if not prompt.strip():
            raise ValueError(f"region {region_id}: ai-image needs a prompt")
        w_in, h_in = _deck_aspect_size(deck)
        aspect = _nearest_aspect(
            (region.get("w") or 1.0) * w_in, (region.get("h") or 1.0) * h_in,
        )
        png = state.require_image_gen().generate(prompt=prompt, aspect_ratio=aspect)
    elif rmode == "code-shape":
        if not local_path:
            raise ValueError(
                f"region {region_id}: code-shape needs local_path — render the "
                "PNG yourself and pass it to render_region."
            )
        png = pathlib.Path(local_path).expanduser().read_bytes()
    else:
        raise ValueError(f"region {region_id}: unknown render_mode {rmode!r}")

    blob_path = _region_blob_path(state, slug, deck_id, slide["id"], region_id)
    state.backend.put_blob(blob_path, png)
    _update_region(state, slug, deck_id, slide["id"], region_id, {
        "image_blob_path": blob_path,
        "rendered_at": now_iso(),
        **_image_dims(png),
    })
    return {
        "region_id": region_id,
        "mode": rmode,
        "blob_path": blob_path,
        "size_bytes": len(png),
    }


def _render_hybrid_slide(
    state: State, slug: str, deck_id: str, slide: dict, deck: dict,
) -> dict:
    """Render every auto-renderable region of a hybrid slide. code-shape
    regions land in `skipped[]` for the agent to do via render_region."""
    regions = slide.get("regions") or []
    if not regions:
        raise ValueError(
            "hybrid slide has no regions — call set_slide_regions first"
        )
    rendered: list[dict] = []
    skipped: list[dict] = []
    errors: list[dict] = []
    for r in regions:
        tag = {
            "slide_id": slide["id"], "slide_number": slide.get("slide_number"),
            "region_id": r.get("id"),
        }
        if r.get("render_mode") == "code-shape":
            skipped.append({
                **tag,
                "reason": "code-shape region — render_region with local_path",
            })
            continue
        try:
            rendered.append({**tag, **_render_one_region(
                state, slug, deck_id, slide, deck, r,
            )})
        except Exception as e:
            errors.append({**tag, "error": str(e)})
    return {
        "slide_id": slide["id"],
        "slide_number": slide.get("slide_number"),
        "mode": "hybrid",
        "rendered": rendered,
        "skipped": skipped,
        "errors": errors,
    }


def render_region(
    state: State,
    slug: str,
    deck_id: str,
    slide_id: str,
    region_id: str,
    *,
    local_path: str | None = None,
) -> dict:
    """Render one region of a hybrid slide. paper-figure / ai-image are
    done by the MCP; a code-shape region needs `local_path` — a PNG you
    produced locally."""
    slide = state.backend.get_doc(_decks._slide_path(state, slug, deck_id, slide_id))
    if slide is None:
        raise NotFound(f"slide not found: {slide_id!r}")
    deck = _decks.get_deck(state, slug, deck_id)
    region = next(
        (r for r in (slide.get("regions") or []) if r.get("id") == region_id),
        None,
    )
    if region is None:
        raise NotFound(f"region not found: {region_id!r} on slide {slide_id!r}")
    return _render_one_region(
        state, slug, deck_id, slide, deck, region, local_path=local_path,
    )


def _slide_is_rendered(s: dict) -> bool:
    """A slide is 'done' when its image(s) exist: text → always; code
    with regions → every region has an image; code without regions →
    always (materializes natively at export); hybrid → every region has
    an image; else → has image_blob_path."""
    mode = _resolve_mode(s)
    if mode == "text":
        return True
    if mode == "code":
        regions = s.get("regions") or []
        # No regions → nothing to pre-render. With regions → every
        # placeholder needs an image before export so h.image_region
        # resolves.
        return all(r.get("image_blob_path") for r in regions)
    if mode == "hybrid":
        regions = s.get("regions") or []
        return bool(regions) and all(r.get("image_blob_path") for r in regions)
    return bool(s.get("image_blob_path"))


def render_deck(state: State, slug: str, deck_id: str) -> dict:
    """Render every slide we can do automatically. code-shape slides and
    code-shape regions land in `skipped[]` for agent follow-up. When every
    non-text slide (and every region) is rendered, deck.status → 'rendered'."""
    slides = _decks.list_slides(state, slug, deck_id)
    results: dict[str, list] = {"rendered": [], "skipped": [], "errors": []}
    for s in slides:
        mode = _resolve_mode(s)
        tag = {"slide_id": s["id"], "slide_number": s.get("slide_number")}
        if mode == "text":
            results["skipped"].append({
                **tag, "reason": "text slide — native PPTX text on export",
            })
            continue
        if mode == "code":
            # Code slide may carry image placeholders (regions[]) the
            # snippet will pull in via h.image_region(). Render those
            # regions ahead of export. No regions → nothing to do.
            if s.get("regions"):
                try:
                    hr = _render_hybrid_slide(
                        state, slug, deck_id, s,
                        _decks.get_deck(state, slug, deck_id),
                    )
                    results["rendered"].extend(hr["rendered"])
                    results["skipped"].extend(hr["skipped"])
                    results["errors"].extend(hr["errors"])
                except Exception as e:
                    results["errors"].append({**tag, "error": str(e)})
            else:
                results["skipped"].append({
                    **tag, "reason": "code slide — runs at PPTX export time",
                })
            continue
        if mode == "code-shape":
            results["skipped"].append({
                **tag, "reason": "needs local PNG from agent",
            })
            continue
        if mode == "hybrid":
            try:
                hr = render_slide(state, slug, deck_id, s["id"])
                results["rendered"].extend(hr["rendered"])
                results["skipped"].extend(hr["skipped"])
                results["errors"].extend(hr["errors"])
            except Exception as e:
                results["errors"].append({**tag, "error": str(e)})
            continue
        try:
            results["rendered"].append(render_slide(state, slug, deck_id, s["id"]))
        except Exception as e:
            results["errors"].append({**tag, "error": str(e)})

    refreshed = _decks.list_slides(state, slug, deck_id)
    if all(_slide_is_rendered(s) for s in refreshed):
        _decks.update_deck(state, slug, deck_id, status="rendered")
    return results


# ─── PPTX export ─────────────────────────────────────────────────────────────


def _theme_colors(concept: str | None) -> dict[str, str]:
    """Harvest every documented Palette key as hex (todo 007 axis 4).
    Concept's `Palette:` block exposes 7 named colors; we propagate all
    of them, computing sensible defaults for any missing keys so the
    snippet doesn't have to hardcode hex literals when it wants e.g.
    `palette["muted"]`."""
    kv = _parse_concept(concept)
    preset = THEME_REGISTRY.get(_theme_slug(kv) or "", {}).get("palette", {})

    def g(k: str) -> str | None:
        # concept value wins; else the theme preset; else per-key default below
        return _scoped(kv, k, _PALETTE_SECTIONS) or preset.get(k)

    accent = g("accent") or "#2E7D32"
    background = g("bg") or g("background") or "#FFFFFF"
    foreground = g("text") or g("foreground") or "#1A1A1A"
    surface = g("surface") or background
    # `muted` defaults to a 65/35 blend of foreground+background (a
    # legible secondary-text gray that adapts to dark/light themes).
    # `secondary` falls back to a darker accent shift; `highlight` to a
    # warmer accent shift — both rough heuristics that the agent can
    # override via the concept's Palette block when precision matters.
    muted = g("muted") or _blend_hex(foreground, background, 0.45)
    secondary = g("secondary") or _shift_hex(accent, -0.18)
    highlight = g("highlight") or _shift_hex(accent, +0.18)
    return {
        "accent": accent,
        "background": background,
        "foreground": foreground,
        # Alias: the concept's `Palette:` block names this key `text:`, so
        # snippets naturally reach for palette["text"]. Expose it as a synonym
        # of foreground so that doesn't KeyError (the documented key name and
        # the runtime dict were out of sync — dev-todo deck API-1).
        "text": foreground,
        "surface": surface,
        "muted": muted,
        "secondary": secondary,
        "highlight": highlight,
    }


def _hex_to_tuple(hexstr: str) -> tuple[int, int, int]:
    raw = (hexstr or "").lstrip("#")
    if len(raw) != 6:
        raw = "000000"
    try:
        return (int(raw[0:2], 16), int(raw[2:4], 16), int(raw[4:6], 16))
    except ValueError:
        return (0, 0, 0)


def _tuple_to_hex(rgb: tuple[int, int, int]) -> str:
    r, g, b = (max(0, min(255, int(c))) for c in rgb)
    return f"#{r:02x}{g:02x}{b:02x}"


def _blend_hex(a: str, b: str, t: float) -> str:
    """Linear interpolation between two hex colors. t=0 → all a, t=1 → all b."""
    ar, ag, ab = _hex_to_tuple(a)
    br, bg, bb = _hex_to_tuple(b)
    return _tuple_to_hex((
        ar * (1 - t) + br * t,
        ag * (1 - t) + bg * t,
        ab * (1 - t) + bb * t,
    ))


def _shift_hex(hexstr: str, delta: float) -> str:
    """Shift each channel of a hex color by `delta` (-1..+1) toward
    white (delta > 0) or black (delta < 0). Cheap accent-variant
    generator for `secondary`/`highlight` defaults."""
    target = "#FFFFFF" if delta > 0 else "#000000"
    return _blend_hex(hexstr, target, abs(delta))


def _hex_to_rgb(value: str, fallback: str):
    """Parse '#rrggbb' into a python-pptx RGBColor, tolerating junk."""
    from pptx.dml.color import RGBColor  # type: ignore
    raw = (value or "").lstrip("#")
    if len(raw) != 6:
        raw = fallback.lstrip("#")
    try:
        return RGBColor(int(raw[0:2], 16), int(raw[2:4], 16), int(raw[4:6], 16))
    except ValueError:
        fb = fallback.lstrip("#")
        return RGBColor(int(fb[0:2], 16), int(fb[2:4], 16), int(fb[4:6], 16))


def _rel_luminance(hexstr: str) -> float:
    """WCAG relative luminance of an '#rrggbb' color."""
    raw = (hexstr or "").lstrip("#")
    if len(raw) != 6:
        raw = "000000"

    def _chan(v: int) -> float:
        c = v / 255
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4

    try:
        r, g, b = (int(raw[i:i + 2], 16) for i in (0, 2, 4))
    except ValueError:
        return 0.0
    return 0.2126 * _chan(r) + 0.7152 * _chan(g) + 0.0722 * _chan(b)


def _contrast_ratio(hex1: str, hex2: str) -> float:
    """WCAG contrast ratio between two colors (1.0 … 21.0)."""
    lo, hi = sorted((_rel_luminance(hex1), _rel_luminance(hex2)))
    return (hi + 0.05) / (lo + 0.05)


def _ensure_contrast(fg_hex: str, bg_hex: str) -> str:
    """Guarantee legible text: if `fg` on `bg` fails WCAG AA (4.5:1),
    snap it to black or white — whichever reads better on `bg`."""
    if _contrast_ratio(fg_hex, bg_hex) >= 4.5:
        return fg_hex
    return ("#000000" if _contrast_ratio("#000000", bg_hex)
            >= _contrast_ratio("#FFFFFF", bg_hex) else "#FFFFFF")


def _see_through(img) -> bool:
    """Does this picture have a pixel that lets what is behind it show? An
    alpha channel that is solid everywhere does not count."""
    if img.mode not in ("RGBA", "LA") and "transparency" not in img.info:
        return False
    return img.convert("RGBA").getchannel("A").getextrema()[0] < 255


def _normalize_image_for_pptx(img_path: str, target_width: int = 1920, *,
                              keep_alpha: bool = False):
    """RGBA / palette PNGs and oversized images → RGB JPEG ≤ target_width px,
    returned as a BytesIO. Mirrors the original co-scientist's todo 032
    normalization: Keynote rejects python-pptx output when slides embed RGBA
    or huge PNGs, so every picture goes through this guard before
    `add_picture`. If PIL can't process the source (corrupt, exotic format,
    Pillow missing), returns the original path so embedding still works.

    `keep_alpha=True` is the one way round the flattening: a picture that
    really has see-through pixels stays an RGBA PNG (still ≤ target_width), so
    the slide's ground and the pictures under it show through. A picture with
    nothing see-through takes the JPEG path whatever was asked — there is
    nothing to keep. The Keynote caution above was not re-measured for these
    files; that is why it is asked for and not the default."""
    try:
        import io
        from PIL import Image  # type: ignore — python-pptx pulls this in
        img = Image.open(img_path)
        img.load()  # surface truncation errors here, not on .split()
        if keep_alpha and _see_through(img):
            img = img.convert("RGBA")
            if img.width > target_width:
                new_h = round(img.height * target_width / img.width)
                img = img.resize((target_width, new_h), Image.LANCZOS)
            buf = io.BytesIO()
            img.save(buf, format="PNG", optimize=True)
            buf.seek(0)
            return buf
        if img.mode in ("RGBA", "LA", "P"):
            bg = Image.new("RGB", img.size, "white")
            if img.mode == "RGBA":
                bg.paste(img, mask=img.split()[-1])
            else:
                rgba = img.convert("RGBA")
                bg.paste(rgba, mask=rgba.split()[-1])
            img = bg
        elif img.mode != "RGB":
            img = img.convert("RGB")
        if img.width > target_width:
            new_h = round(img.height * target_width / img.width)
            img = img.resize((target_width, new_h), Image.LANCZOS)
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=92, optimize=True)
        buf.seek(0)
        return buf
    except Exception:
        # Last-ditch fallback — Keynote-safety is best-effort. Embedding the
        # original is still strictly better than failing the export.
        return img_path


def _place_picture(slide, img_path: str, *, left, top, box_w, box_h,
                   fit: str = "contain", inset: int = 0,
                   keep_alpha: bool = False):
    """Place an image inside the box at (left, top, box_w, box_h).

    fit='contain' — scaled to fit entirely, centered, letterboxed; never
    crops (figures, charts, tables). fit='cover' — fills the box, the
    overflowing edges cropped (eyecatch, decorative, photos).

    `inset` (EMU, all sides) shrinks the placement box slightly so the image
    doesn't paint over the box's own border — a hairline default keeps an
    image inside a card/box looking flush while its outline survives.

    Every image is normalized to Keynote-safe RGB JPEG ≤ 1920px (todo 032)
    before embedding — unless `keep_alpha` is set and the picture is really
    see-through, when it stays a PNG (see `_normalize_image_for_pptx`).

    Returns the picture shape."""
    if inset:
        inset = max(0, min(int(inset), int(min(box_w, box_h) // 2 - 1)))
        left, top = int(left) + inset, int(top) + inset
        box_w, box_h = int(box_w) - 2 * inset, int(box_h) - 2 * inset
    pic = slide.shapes.add_picture(
        _normalize_image_for_pptx(img_path, keep_alpha=keep_alpha), left, top)
    iw, ih = pic.width, pic.height
    if fit == "cover" and iw > 0 and ih > 0:
        image_ar, box_ar = iw / ih, box_w / box_h
        if image_ar > box_ar:            # too wide → crop left/right
            crop = (1 - box_ar / image_ar) / 2
            pic.crop_left = pic.crop_right = crop
        elif image_ar < box_ar:          # too tall → crop top/bottom
            crop = (1 - image_ar / box_ar) / 2
            pic.crop_top = pic.crop_bottom = crop
        pic.left, pic.top = int(left), int(top)
        pic.width, pic.height = int(box_w), int(box_h)
    else:                                # contain
        scale = min(box_w / iw, box_h / ih)
        pic.width = int(iw * scale)
        pic.height = int(ih * scale)
        pic.left = int(left + (box_w - pic.width) / 2)
        pic.top = int(top + (box_h - pic.height) / 2)
    return pic


# Typography for native text. Presentation-scale but tuned a notch down
# from "shouty" — readable from a room without dominating dense content.
# Defaults; the deck concept can override any via a `Type scale:` block.
_BODY_PT = 20
_HEAD_PT = 26
_TITLE_PT = 32
_LINE_SPACING = 1.22

_DEFAULT_TYPE_SCALE = {
    # ─── legacy keys (kept for back-compat with existing callers) ────
    "title": _TITLE_PT,        # content-slide title
    "head": _HEAD_PT,          # body markdown # heading
    "body": _BODY_PT,          # body bullets / paragraphs
    "hybrid_body": 18,         # narrower body box → smaller body type
    "hybrid_head": 22,
    "cover_title": 40,         # title slide hero (kept; new code: display_cover)
    "cover_subtitle": 20,
    "caption": 12,             # region captions
    "line_spacing": _LINE_SPACING,
    # ─── semantic role keys (todo 004 §E — canonical naming) ─────────
    # New code is encouraged to use these by *role* instead of by
    # arbitrary pixel size. Old keys above stay as informal aliases.
    "display_cover":    48,    # cover slide title (slide 1)
    "display_hero":     44,    # thesis / takeaway hero line
    "display_chapter":  56,    # mid-deck chapter divider
    "headline_section": 28,    # in-slide section header
    "title_slide":      _TITLE_PT,   # standard slide title
    "body_large":       22,    # generous body
    "body_standard":    _BODY_PT,    # standard body
    "body_small":       16,    # small body / dense lists
    "label_tag":        12,    # pills, tags
    "label_caption":    12,    # figure captions
    "scale_ratio":      1.25,  # perfect-fourth ratio (relationship constant)
}


# ──────────────────────────────────────────────────────────────────────────────
# Theme registry (deck feedback: "PPT style comes out as one look").
#
# Each preset is FULLY specified — palette + fonts + type_scale + a `motif`
# knob-set that drives structural variation (rule / card / divider / numeral
# treatment) beyond just color. A concept's `Theme: <slug>` line selects a
# preset; anything the concept spells out (Palette / Typography / Type scale)
# OVERRIDES the preset (concept always wins). This lets a user pick a style by
# name from the gallery and get a complete distinct look without the agent
# hand-writing every value — which is why decks used to converge on the single
# fully-specified slug (`data-infra-console`).
#
# `motif.family` values are consumed by the render helpers; an unknown/missing
# family reproduces the historical look, so decks with no Theme slug are
# unchanged.
# ──────────────────────────────────────────────────────────────────────────────

THEME_REGISTRY: dict[str, dict] = {
    "minimal-modern-academic": {
        "palette": {"bg": "#FAFAFB", "surface": "#FFFFFF", "text": "#1A1D23",
                    "accent": "#3B5BDB", "secondary": "#5C7CFA",
                    "muted": "#868E96", "highlight": "#E8590C"},
        "fonts": {"display": "Noto Sans CJK KR", "body": "Noto Sans CJK KR",
                  "mono": "Noto Sans Mono CJK KR"},
        "type_scale": {"title": 30, "head": 22, "body": 18, "line_spacing": 1.32,
                       "cover_title": 46, "caption": 11, "body_standard": 18},
        "motif": {"family": "minimal", "stripe": "hairline", "rule": "hairline",
                  "card": "outline"},
    },
    "classical-academic": {
        "palette": {"bg": "#FBFAF7", "surface": "#FFFFFF", "text": "#1B1B1B",
                    "accent": "#1A3A6B", "secondary": "#8A6D1F",
                    "muted": "#6B6459", "highlight": "#8A6D1F"},
        "fonts": {"display": "Noto Serif CJK KR", "body": "Noto Serif CJK KR",
                  "mono": "Noto Sans Mono CJK KR"},
        "type_scale": {"title": 30, "head": 23, "body": 18, "line_spacing": 1.34,
                       "cover_title": 46, "caption": 11, "body_standard": 18},
        "motif": {"family": "classical", "stripe": "bar", "rule": "bar",
                  "card": "filled"},
    },
    "mono-chrome-scholarly": {
        "palette": {"bg": "#FFFFFF", "surface": "#FAFAFA", "text": "#111111",
                    "accent": "#111111", "secondary": "#555555",
                    "muted": "#8A8A8A", "highlight": "#111111"},
        "fonts": {"display": "Noto Sans CJK KR", "body": "Noto Sans CJK KR",
                  "mono": "Noto Sans Mono CJK KR"},
        "type_scale": {"title": 28, "head": 21, "body": 17, "line_spacing": 1.40,
                       "cover_title": 44, "caption": 11, "body_standard": 17},
        "motif": {"family": "mono", "stripe": "hairline", "rule": "hairline",
                  "card": "hairline"},
    },
    "data-botanical": {
        "palette": {"bg": "#F6F4EC", "surface": "#FFFDF8", "text": "#26241E",
                    "accent": "#2E7D4F", "secondary": "#7A8450",
                    "muted": "#8A8577", "highlight": "#C9772B"},
        "fonts": {"display": "Noto Sans CJK KR", "body": "Noto Sans CJK KR",
                  "mono": "Noto Sans Mono CJK KR"},
        "type_scale": {"title": 30, "head": 22, "body": 18, "line_spacing": 1.30,
                       "cover_title": 46, "caption": 11, "body_standard": 18},
        "motif": {"family": "botanical", "stripe": "organic", "rule": "hairline",
                  "card": "rounded"},
    },
    "tricolor-brief": {
        "palette": {"bg": "#FFFFFF", "surface": "#FFF8E1", "text": "#1A1A1A",
                    "accent": "#D7263D", "secondary": "#F4B400",
                    "muted": "#6B7280", "highlight": "#D7263D"},
        "fonts": {"display": "Noto Sans CJK KR", "body": "Noto Sans CJK KR",
                  "mono": "Noto Sans Mono CJK KR"},
        "type_scale": {"title": 34, "head": 26, "body": 20, "line_spacing": 1.24,
                       "cover_title": 54, "caption": 12, "body_standard": 20},
        "motif": {"family": "brief", "stripe": "bar", "rule": "bar",
                  "card": "filled"},
    },
    "data-infra-console": {
        "palette": {"bg": "#F7F8FA", "surface": "#FFFFFF", "text": "#161B22",
                    "accent": "#1F6FEB", "secondary": "#0E7C66",
                    "muted": "#6B7280", "highlight": "#E8590C"},
        "fonts": {"display": "Noto Sans CJK KR", "body": "Noto Sans CJK KR",
                  "mono": "Noto Sans Mono CJK KR"},
        "type_scale": {"title": 28, "head": 22, "body": 17, "line_spacing": 1.30,
                       "cover_title": 48, "caption": 11, "body_standard": 17},
        "motif": {"family": "console", "stripe": "bar", "rule": "bar",
                  "card": "filled"},
    },
}

# The motif every deck gets when its concept names no known theme — reproduces
# the look decks had before the registry existed (no regression).
_DEFAULT_MOTIF = {"family": "default", "stripe": "bar", "rule": "bar",
                  "card": "filled"}


def _theme_slug(kv: dict) -> str | None:
    """The theme preset slug from a parsed concept's `Theme:` line, if it names
    a registered preset. `Theme: data-infra-console (adapted …)` → the slug is
    the first token; trailing descriptions are ignored."""
    raw = (kv.get("theme") or "").strip().lower()
    if not raw:
        return None
    slug = raw.split()[0].strip("():,")
    return slug if slug in THEME_REGISTRY else None


def _theme_preset(concept: str | None) -> dict:
    """The registry entry for a concept's theme slug, or {} if none/unknown."""
    return THEME_REGISTRY.get(_theme_slug(_parse_concept(concept)) or "", {})


def _theme_motif(concept: str | None) -> dict:
    """Structural motif knobs for a concept — the theme preset's motif merged
    over `_DEFAULT_MOTIF`, so unspecified knobs keep the historical look."""
    preset = _theme_preset(concept)
    return {**_DEFAULT_MOTIF, **(preset.get("motif") or {})}


def _theme_type_scale(concept: str | None) -> dict:
    """Per-deck typography sizes — title / head / body / cover_* / caption /
    line_spacing. The concept can override any with a 'Type scale:' block:

        Type scale:
          title: 30  head: 24  body: 18  line_spacing: 1.2

    Unspecified keys fall back to `_DEFAULT_TYPE_SCALE`. Mirrors the
    original co-scientist's todo 035 (theme JSON `type_scale`).
    """
    kv = _parse_concept(concept)
    # Defaults, then the theme preset's sizes, then concept overrides below.
    preset_ts = THEME_REGISTRY.get(_theme_slug(kv) or "", {}).get("type_scale", {})
    out = {**_DEFAULT_TYPE_SCALE, **preset_ts}
    # Float-valued keys; everything else (point sizes) coerces to int.
    float_keys = {"line_spacing", "scale_ratio"}
    for k in out:
        val = _scoped(kv, k, _TYPE_SCALE_SECTIONS)
        if val is not None:
            try:
                out[k] = (
                    float(val) if k in float_keys else int(float(val))
                )
            except (ValueError, TypeError):
                pass  # malformed value → keep default
    return out

_WEIGHT_WORDS = {
    "thin", "extralight", "ultralight", "light", "regular", "book", "normal",
    "medium", "semibold", "demibold", "bold", "extrabold", "ultrabold",
    "black", "heavy", "italic", "oblique",
}


def _font_family(value: str | None) -> str | None:
    """'Inter Bold' → 'Inter' — drop trailing weight/style words so the
    name is a font *family* PowerPoint can resolve."""
    if not value or not value.strip():
        return None
    words = value.strip().split()
    while len(words) > 1 and words[-1].lower() in _WEIGHT_WORDS:
        words.pop()
    return " ".join(words) or None


def _theme_fonts(concept: str | None) -> dict[str, str | None]:
    """Display / body / mono font families from the concept's Typography
    block. None when unspecified — PowerPoint's default is then kept."""
    kv = _parse_concept(concept)

    def g(*keys: str) -> str | None:
        for k in keys:
            v = _scoped(kv, k, _TYPOGRAPHY_SECTIONS)
            # A purely-numeric value is a Type-scale size that leaked into the
            # flat namespace, never a font name — skip it (deck bug 3b).
            if v and not v.strip().replace(".", "", 1).isdigit():
                return v
        return None

    preset_fonts = THEME_REGISTRY.get(_theme_slug(kv) or "", {}).get("fonts", {})
    body = _font_family(g("body", "body_font")) or _font_family(preset_fonts.get("body"))
    display = (_font_family(g("display", "heading", "title_font"))
               or _font_family(preset_fonts.get("display")))
    mono = _font_family(g("mono", "code_font")) or _font_family(preset_fonts.get("mono"))
    return {"display": display or body, "body": body or display, "mono": mono}


@functools.lru_cache(maxsize=1)
def _installed_font_families() -> frozenset[str] | None:
    """Lowercased font family names known to fontconfig on the render host,
    or None if `fc-list` is unavailable (then we skip the check rather than
    emit false warnings).

    Cached for speed, and the cache is CLEARED before a warning is emitted
    (`_font_warnings`) — installing a font is the one thing that changes this
    set mid-process, and it is exactly what someone is doing when they re-render
    to see whether their new font works."""
    try:
        proc = subprocess.run(
            ["fc-list", ":", "family"],
            capture_output=True, text=True, timeout=10,
        )
    except (FileNotFoundError, OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    fams: set[str] = set()
    for line in proc.stdout.splitlines():
        # "Family One,Alias Two:..." — the family list is before the first ':'
        for fam in line.split(":", 1)[0].split(","):
            f = fam.strip().lower()
            if f:
                fams.add(f)
    return frozenset(fams)


def _font_warnings(fonts: dict) -> list[dict]:
    """Flag concept fonts (display/body/mono) not installed on the render
    host. LibreOffice silently substitutes a missing face, so the exported
    PDF/PNG previews diverge from PowerPoint — the "PPT is fine but the PDF is
    misaligned" failure mode (dev-todo deck font-availability). Best-effort:
    empty when fc-list is unavailable."""
    installed = _installed_font_families()
    if not installed:
        return []
    out: list[dict] = []
    seen: set[str] = set()
    rechecked = False
    for role in ("display", "body", "mono"):
        fam = fonts.get(role)
        if not fam:
            continue
        key = fam.strip().lower()
        if key in seen:
            continue
        seen.add(key)
        # Installed if some fontconfig family equals the request or starts with
        # it (covers "Noto Sans KR" matching an installed "Noto Sans KR <wght>").
        if any(f == key or f.startswith(key) for f in installed):
            continue
        # Before saying a font is missing, look again with a fresh fc-list.
        # The cached set was read when this process started, and a font
        # installed since then reads as absent — which sends the user to
        # replace a font that renders perfectly well. The warning would then
        # cause the divergence between preview and PowerPoint that it exists to
        # prevent. Costs one subprocess call, and only on the path that was
        # about to warn.
        if not rechecked:
            # getattr: tests substitute a plain function here, which has no
            # cache to clear.
            clear = getattr(_installed_font_families, "cache_clear", None)
            if clear:
                clear()
            installed = _installed_font_families() or installed
            rechecked = True
            if any(f == key or f.startswith(key) for f in installed):
                continue
        out.append({
            "role": role,
            "font": fam,
            "note": (
                f"'{fam}' is not installed on the render host — LibreOffice "
                "will substitute it, so the exported PDF/PNG previews may not "
                "match PowerPoint. Use a font present on this host (a static, "
                "non-variable build is safest) in the concept Typography."
            ),
        })
    return out


_DECK_PLACEHOLDER_RE = re.compile(
    r"\b(?:lorem ipsum|TODO|FIXME|TBD|TK|XXXX+)\b", re.IGNORECASE
)
_DECK_BRACKET_PLACEHOLDER_RE = re.compile(
    r"\[(?:\.{3}|placeholder|tbd|todo|your [^\]]{0,30}|insert [^\]]{0,30})\]",
    re.IGNORECASE,
)


def _scan_deck_placeholders(prs) -> list[dict]:
    """Catch leftover placeholder text in the RENDERED deck — 'Lorem ipsum',
    'TODO', '[placeholder]', 'XXXX', etc. (inspired by the Anthropic pptx
    skill's content-QA grep). Deterministic complement to the vision critique:
    scans every shape's text in the built presentation, so it catches
    placeholders regardless of whether the slide was code / text / hybrid.
    Returns [{slide_number, markers:[...]}] for slides with hits."""
    out: list[dict] = []
    for i, slide in enumerate(prs.slides, start=1):
        hits: set[str] = set()
        for shape in slide.shapes:
            if not getattr(shape, "has_text_frame", False):
                continue
            text = shape.text_frame.text or ""
            for m in _DECK_PLACEHOLDER_RE.finditer(text):
                hits.add(m.group(0))
            for m in _DECK_BRACKET_PLACEHOLDER_RE.finditer(text):
                hits.add(m.group(0))
        if hits:
            out.append({"slide_number": i, "markers": sorted(hits)})
    return out


_EMU_PER_IN = 914400
# Below this an in-flow image reads as too small at projection distance.
# Raised 0.7"→1.3" (deck feedback): a ~1.0" image inside a flow box was still
# unreadable but slipped under the old bar. Corner logos (≤_CORNER_LOGO_IN) are
# exempt so intentionally-small chrome isn't flagged.
_MIN_VISIBLE_IN = 1.3
_HEADER_BAND_FRAC = 0.18  # top ~18% of the slide = title/eyebrow/accent-stripe zone
_SHAPE_GAP_PT = 6         # two shapes closer than this (or intersecting) → shape_overlap
_UNEVEN_CARD_PT = 8       # cards sharing a row-top differing by more than this → uneven_card_heights
_FOOTER_BAND_FRAC = 0.93  # text/shape below this y-fraction sits in the footer zone


_CORNER_LOGO_IN = 1.5  # a small image hugging the top-right corner = a logo
_INNER_MARGIN_PT = 8   # a label closer than this to its container's inner edge reads as cramped
# How much of the smaller box the two must share for one to be the other's
# container. Deliberately NOT an area RATIO: a ratio floor ("the card must be
# at least 1.05x the label") re-creates the exact cliff this check had — a
# label overflowing so badly that it is LARGER than its card would fall back
# under the floor and go silent again, and that is the worst case, not the
# least. An overlap fraction has no such cliff: the more the label covers the
# card, the more certainly the card is its container. 0.7 still excludes a
# caption that merely starts on top of a small icon (~0.6 there).
_CONTAINER_OVERLAP = 0.7
# How far into a card a text box must reach before it counts as IN it, and how
# far past an edge before it counts as ACROSS it. Just over the text frame's own
# inset (3.6pt top and bottom): a box that overlaps a card by less than that has
# no ink in the card.
_EDGE_DEPTH_PT = 4
_EMU_PER_PT = 12700


# Which findings a deck must not ship with, and which are a judgement the
# author makes. `tiny_image` is right about a figure and wrong about a badge —
# a country flag enlarged to 1.3" is not a title slide any more — and with no
# way to say "deliberate" the done-gate could never read zero, which teaches
# the next agent that some warnings are decoration (feedback 67de38826ad2).
# Nothing is suppressed: every finding is still returned, and each now says
# which kind it is, so the gate has something unambiguous to read.
ADVISORY_LAYOUT_KINDS = frozenset({
    "tiny_image",                 # a badge, a QR code, an icon row
    "inner_margin_tight",         # close to the edge, not over it
    "uneven_card_heights",        # deliberate asymmetry is a design choice
})


def layout_severity(kind: str) -> str:
    return "advisory" if kind in ADVISORY_LAYOUT_KINDS else "blocking"


def _scan_deck_layout(prs, sh: int) -> list[dict]:
    """Flag layout problems the text-overlap detector misses (it only looks at
    text↔text): a picture too small to read, a picture overlapping the title,
    and a label cramped against the inner edge of its container band/card
    ("inner-margin"). Returns [{slide_number, issues}].

    header_overlap requires a REAL bbox intersection with a header text box
    (top of the slide) — not just sitting in the top y-band — so a left-
    aligned title isn't flagged against a top-right corner logo. A small
    top-right corner image (a logo, common deck chrome) is exempted outright.

    inner_margin_tight: a text label whose bbox sits < _INNER_MARGIN_PT from
    the inner edge of an earlier-drawn autoshape that fully contains it and is
    ≥ 2× its area (a band/card) — but not a full-bleed background (≤ 90% of the
    slide). Helper cards/text_blocks aren't flagged: their text box ~fills the
    band (< 2× area), so they fall below the container-size threshold.

    inner_margin_overflow: the same relationship gone WRONG — the label crosses
    its container's edge and renders outside the card/band border. Reported
    instead of `inner_margin_tight` for that label, since it is the worse of
    the two and one defect should produce one finding. Its container test is
    looser on purpose: containment cannot qualify a container when the thing
    being detected is a failure of containment, and no area-ratio floor applies,
    because a label big enough to burst out of a small card would drop under any
    such floor and go quiet exactly when it matters most.

    Measured from the WRAPPED bottom (_effective_text_bottom), not the declared
    one: an author rarely places a box that already overruns, but routinely
    underestimates how far text wraps, so the declared box misses the common
    case. Which container a label belongs to is still decided on the DECLARED
    box — that is a question about where the author put it, and judging it on
    the wrapped box would shrink the shared area as the spill grew, dropping the
    label out of its own container just as the defect got worse.

    And "mostly inside" by area was the same cliff a third time: a box the
    author placed 13pt past the bottom of its card shares 57% of its area with
    the card and was dropped, while one 2pt past was reported — the reported
    slide sat at "blocking 0" with a whole line printed under the card
    (feedback 52b48b70cfb3). So a label in the card's COLUMN (its width mostly
    within the card's) that starts inside the card is the card's, however far
    down it runs.

    What this cannot see is in `_rendered_text_crossings`: everything here is
    read from boxes, and a box says where the author put the text, not where
    the renderer put the ink.
    """
    try:
        from pptx.enum.shapes import MSO_SHAPE_TYPE  # type: ignore
    except ImportError:
        return []
    sw = int(prs.slide_width or 0)
    header_band = int(sh * _HEADER_BAND_FRAC)
    min_emu = int(_MIN_VISIBLE_IN * _EMU_PER_IN)
    corner = int(_CORNER_LOGO_IN * _EMU_PER_IN)

    def _overlap_area(a, b) -> int:
        al, at, aw, ah = a
        bl, bt, bw, bh = b
        ix = max(0, min(al + aw, bl + bw) - max(al, bl))
        iy = max(0, min(at + ah, bt + bh) - max(at, bt))
        return ix * iy

    def _is_corner_logo(l, t, w, h) -> bool:
        # top-right corner, small → a chrome logo, not a title collision.
        return (w < corner and h < corner and t < corner
                and sw and (sw - (l + w)) < corner)

    slide_area = max(1, sw * sh)
    edge_depth = int(_EDGE_DEPTH_PT * _EMU_PER_PT)
    inner_tol = int(2 * _EMU_PER_PT)          # containment slack
    inner_thr = int(_INNER_MARGIN_PT * _EMU_PER_PT)

    gap_thr = int(_SHAPE_GAP_PT * _EMU_PER_PT)
    uneven_thr = int(_UNEVEN_CARD_PT * _EMU_PER_PT)
    row_top_tol = int(4 * _EMU_PER_PT)
    stripe_thr = int(8 * _EMU_PER_PT)          # a rule/accent-stripe: min dim ≤ 8pt
    footer_y = int(sh * _FOOTER_BAND_FRAC)

    out: list[dict] = []
    # Per slide, the smallest inner gap between a card and the labels in it —
    # for the deck-level consistency check after the loop (a deck whose cards
    # pad 8 / 12 / 14 / 16 / 18pt on different slides looks wrong flipping
    # through, and no per-slide check can see it; feedback 6716ecc73b6f).
    deck_card_gaps: dict[int, float] = {}
    for idx, slide in enumerate(prs.slides, start=1):
        pics: list[tuple] = []
        header_texts: list[tuple] = []
        autoshapes: list[tuple] = []          # (z, l, t, w, h) — bands/cards
        boxes: list[tuple] = []               # (z, l, t, w, h, filled) — shapes+pics+tables for overlap
        tables: list[tuple] = []              # (z, l, t, w, declared_h, effective_h)
        table_overflows: list[dict] = []      # filled in the loop, added once `issues` exists
        footer_texts: list[tuple] = []        # (l, t, w, h) — labels in the footer band
        labels: list[tuple] = []              # (z, l, t, w, h, text)
        for z, shape in enumerate(slide.shapes):
            try:
                l, t, w, h = shape.left, shape.top, shape.width, shape.height
            except Exception:
                continue
            if w is None or h is None or t is None or l is None:
                continue
            if shape.shape_type == MSO_SHAPE_TYPE.PICTURE:
                pics.append((l, t, w, h))
                boxes.append((z, l, t, w, h, True))
            if getattr(shape, "has_table", False):
                # The RENDERED height: a table that outgrew its declared one is
                # exactly the case this missed.
                eff_h = max(h, _effective_table_bottom(shape, t, h) - t)
                tables.append((z, l, t, w, h, eff_h))
                boxes.append((z, l, t, w, eff_h, True))
                if eff_h > h * 1.05:
                    table_overflows.append({
                        "kind": "table_overflow",
                        "declared_in": f'{h / _EMU_PER_IN:.2f}"',
                        "rendered_in": f'{eff_h / _EMU_PER_IN:.2f}"',
                        "note": ("the table's cells wrap to more lines than its declared "
                                 "height allows, so it renders taller and covers whatever "
                                 "is below it — shorten the wrapping cells, widen their "
                                 "column, or move what follows down"),
                    })
            if shape.shape_type == MSO_SHAPE_TYPE.AUTO_SHAPE:
                filled = False
                try:
                    from pptx.enum.dml import MSO_FILL  # type: ignore
                    filled = shape.fill.type == MSO_FILL.SOLID
                except Exception:
                    filled = True   # assume filled if the fill API can't say
                autoshapes.append((z, l, t, w, h, filled))
                boxes.append((z, l, t, w, h, filled))
            if getattr(shape, "has_text_frame", False):
                text = (shape.text_frame.text or "").strip()
                if text:
                    # The RENDERED height, not the declared one. A text box is
                    # declared with a height the author thought was roomy; the
                    # text then wraps to two or three times that and the last
                    # line prints outside the card. That is the COMMON way this
                    # fails — an author rarely places a box that already
                    # overruns, but they routinely underestimate wrapping — and
                    # the inner-margin check was reading the declared box, so it
                    # stayed silent on exactly the frequent case while catching
                    # the rare one (feedback 24cab5ea139c, reopened).
                    #
                    # `_effective_text_bottom` already existed for the text↔text
                    # overlap detector and was never wired to this path. It is
                    # conservative by construction: declared height when the box
                    # shrinks text to fit, when any run lacks an explicit size,
                    # or when the measurement is within 1.2x — so it extends the
                    # box only when wrapping clearly did.
                    eff_h = max(h, _effective_text_bottom(shape, t, w, h) - t)
                    labels.append((z, l, t, w, h, eff_h, text))
                    if t < header_band:
                        header_texts.append((l, t, w, h))
                    if t >= footer_y:
                        footer_texts.append((l, t, w, h))

        issues: list[dict] = []
        issues.extend(table_overflows)
        for pic in pics:
            l, t, w, h = pic
            if w < min_emu and h < min_emu and not _is_corner_logo(l, t, w, h):
                issues.append({
                    "kind": "tiny_image",
                    "size_in": f'{w / _EMU_PER_IN:.2f}"×{h / _EMU_PER_IN:.2f}"',
                    "note": (f"image is under {_MIN_VISIBLE_IN}\" — too small to "
                             "read at projection distance; enlarge it"),
                })
            if _is_corner_logo(l, t, w, h):
                continue  # a top-right corner logo never collides with the title
            # Flag only a REAL overlap with a header text box (x AND y), >5%
            # of the picture's area, so adjacency / different columns don't fire.
            pic_area = max(1, w * h)
            if any(_overlap_area(pic, ht) > 0.05 * pic_area for ht in header_texts):
                issues.append({
                    "kind": "header_overlap",
                    "top_in": f'{t / _EMU_PER_IN:.2f}"',
                    "note": ("image overlaps the title text — move it below the "
                             "title block or shrink/relocate it"),
                })

        # Inner-margin: a label hugging — or bursting through — the inside edge
        # of a band/card.
        #
        # This check used to run BACKWARDS, and the report that caught it named
        # the shape of the bug better than any comment could: the worse the
        # defect, the quieter the check (feedback 24cab5ea139c). A label
        # stopping 0.4pt short of the card's edge was flagged; the same label
        # overrunning the edge by 6.6pt — text rendering outside the card
        # border, visible to anyone looking at the slide — produced no warning
        # at all. Two filters did it, both assuming the answer:
        #
        #   1. containment qualified the CONTAINER. Overflow past the 2pt slack
        #      meant "this card is not this label's container", so the check was
        #      skipped entirely. Overflow was being used as a reason not to look
        #      for overflow.
        #   2. `0 <= v` then dropped every negative gap — and a negative gap IS
        #      the overflow.
        #
        # So containment no longer decides eligibility. A container is a shape
        # the label STARTS inside and overlaps; the winner is the one it sits in
        # most, which keeps a badly-overflowing label attached to its card
        # instead of falling off the end of the list again.
        # Two heights per label, and which one is used where is the whole
        # point. WHICH container a label belongs to is a question about the
        # author's intent, so it is answered with the DECLARED box they
        # positioned. WHETHER the text stays inside it is a question about what
        # renders, so it is answered with the EFFECTIVE box after wrapping.
        #
        # Judging attribution on the effective box looks equivalent and is not:
        # the further text wraps past its card, the smaller the shared area
        # becomes, so a fraction-of-overlap test would drop the label out of its
        # own container precisely as the spill got worse — the same cliff this
        # check has now had twice, in two different disguises.
        for lz, ll, lt, lw, lh, leff_h, ltext in labels:
            child_area = max(1, lw * lh)
            # Text that wraps past its own declared box, wherever the box sits.
            # Reported before any container question: the common case is a
            # mono line in a card row that folds onto a second line and prints
            # across the 1pt separator drawn under it — no card edge is
            # crossed, so the inner-margin checks never saw it, and the export
            # said clean (feedback c7226bc1f531). `leff_h > lh` only when the
            # estimate clearly exceeds the box (see _effective_text_bottom).
            overflow_issue = None
            if leff_h > lh:
                overflow_issue = ({
                    "kind": "text_overflow",
                    "declared_pt": round(lh / _EMU_PER_PT, 1),
                    "rendered_pt": round(leff_h / _EMU_PER_PT, 1),
                    "label": ltext[:40],
                    "note": (f"text wraps to ~{round(leff_h / _EMU_PER_PT)}pt in a "
                             f"{round(lh / _EMU_PER_PT)}pt box — the last line prints "
                             "below the box, across whatever is drawn under it. "
                             "Widen the box, shorten the line, or lower the size"),
                })
            # Two candidates, deliberately. `tight` keeps the ORIGINAL rule —
            # fully contained, container ≥ 2× the label — so nothing that used
            # to be flagged changes. `over` uses the looser rule, because text
            # spilling out of a chip that only just wraps it is still text
            # outside its box, and the 2× threshold hid exactly those (the
            # report's point (a): a hand-built card that its body text fills).
            best_over = None   # (-overlap, area, box)
            best_tight = None  # (area, box)
            for az, al, at, aw, ah, a_filled in autoshapes:
                # A container is normally drawn BEHIND the label. An UNFILLED
                # outline is the exception: a border drawn last over finished
                # content hides nothing, so drawing order says nothing about
                # containment — and a card built that way (content first,
                # border on top) had every label exempted from the inner-margin
                # checks (feedback 6716ecc73b6f).
                if az >= lz and a_filled:
                    continue
                a_area = aw * ah
                if a_area > 0.9 * slide_area:
                    continue  # full-bleed background, not a card
                starts_inside = (ll >= al - inner_tol and lt >= at - inner_tol
                                 and ll < al + aw and lt < at + ah)
                if starts_inside:
                    ov = _overlap_area((ll, lt, lw, lh), (al, at, aw, ah))
                    ix = min(ll + lw, al + aw) - max(ll, al)
                    iy = min(lt + lh, at + ah) - max(lt, at)
                    # Mostly inside by area: the card is its container on
                    # every side, as it always was.
                    by_area = ov >= _CONTAINER_OVERLAP * min(child_area, a_area)
                    # Or in the card's column and started inside it: then the
                    # card is its container however far DOWN the box runs. By
                    # area, a box 13pt past the bottom of its card shares 57%
                    # with it and was dropped, while one 2pt past was reported.
                    in_column = (ix > edge_depth and iy > edge_depth
                                 and ix >= _CONTAINER_OVERLAP * min(lw, aw))
                    if by_area or in_column:
                        cand = (-ov, a_area, (al, at, aw, ah), by_area)
                        if best_over is None or cand[:2] < best_over[:2]:
                            best_over = cand
                fully = (starts_inside
                         and ll + lw <= al + aw + inner_tol
                         and lt + lh <= at + ah + inner_tol)
                if (fully and a_area >= child_area * 2
                        and (best_tight is None or a_area < best_tight[0])):
                    best_tight = (a_area, (al, at, aw, ah))

            def _gaps(box):
                # Effective height: a last line printed outside the card is
                # outside the card whether or not the box said it would be.
                bl, bt, bw, bh = box
                return {"left": ll - bl, "top": lt - bt,
                        "right": (bl + bw) - (ll + lw),
                        "bottom": (bt + bh) - (lt + leff_h)}

            over = _gaps(best_over[2]) if best_over else {}
            # A label that is the card's only by its column can be said to
            # leave it by the bottom, and nothing else: its box being wider
            # than the card says little — boxes are routinely declared wider
            # than what is written in them.
            over = {k: v for k, v in over.items() if v < 0
                    and (best_over[3] or k in ("top", "bottom"))}
            if over:
                side = min(over, key=over.get)
                out_pt = round(-over[side] / _EMU_PER_PT, 1)
                issues.append({
                    "kind": "inner_margin_overflow",
                    "sides": sorted(over, key=lambda k: over[k]),
                    "over_pt": out_pt,
                    "label": ltext[:40],
                    # A distance between boxes, not a measurement of ink: the
                    # report this came from read "7.0pt" as where the text was.
                    "measured_from": "the text box, not the rendering",
                    "note": (f"label overruns its container's {side} edge by "
                             f"{out_pt}pt — the text renders OUTSIDE the "
                             "card/band border. Shrink the text box, cut "
                             "content, or grow the container"
                             + ("" if best_over[3] else
                                "; if it is a caption meant to sit under the "
                                "card, move it clear of the edge")),
                })
                continue  # overflow supersedes tightness on the same label
            # The same wrap, with no card edge crossed: one finding, the
            # plainer one. (When a card edge IS crossed, inner_margin_overflow
            # above already said so — one defect, one finding.)
            if overflow_issue is not None:
                issues.append(overflow_issue)
            if best_tight is None:
                continue
            all_gaps = _gaps(best_tight[1])
            side_gap = min(v for k, v in all_gaps.items() if k in ("left", "right"))
            if side_gap >= 0:
                prev = deck_card_gaps.get(idx)
                deck_card_gaps[idx] = side_gap if prev is None else min(prev, side_gap)
            tight = {k: v for k, v in all_gaps.items()
                     if 0 <= v < inner_thr}
            if tight:
                side = min(tight, key=tight.get)
                issues.append({
                    "kind": "inner_margin_tight",
                    "sides": sorted(tight, key=lambda k: tight[k]),
                    "gap_pt": round(tight[side] / _EMU_PER_PT, 1),
                    "label": ltext[:40],
                    "measured_from": "the text box, not the rendering",
                    "note": (f"label sits {round(tight[side] / _EMU_PER_PT, 1)}pt "
                             f"from its container's {side} edge (< {_INNER_MARGIN_PT}"
                             "pt) — anchor labels to the band's rail/centre "
                             "(rail_y ± offset), not its edge"),
                })

        # ── shape↔shape overlap (deck feedback #1): two non-nested,
        # non-stripe, non-background shapes whose bboxes intersect or sit
        # < _SHAPE_GAP_PT apart on their aligned axis. Catches band/card
        # borders that touch (the text-overlap detector only looks at text).
        def _is_stripe(w, h):
            return min(w, h) <= stripe_thr

        def _is_bg(w, h):
            return w * h > 0.9 * slide_area

        def _contains(a, b):  # does a fully contain b (± tol)?
            al, at, aw, ah = a
            bl, bt, bw, bh = b
            return (bl >= al - inner_tol and bt >= at - inner_tol
                    and bl + bw <= al + aw + inner_tol
                    and bt + bh <= at + ah + inner_tol)

        seen_pairs: set = set()
        n = len(boxes)
        for i in range(n):
            zi, li, ti, wi, hi, _fi = boxes[i]
            for j in range(i + 1, n):
                zj, lj, tj, wj, hj, _fj = boxes[j]
                a, b = (li, ti, wi, hi), (lj, tj, wj, hj)
                if _is_bg(wi, hi) or _is_bg(wj, hj):
                    continue                       # full-bleed background
                if _is_stripe(wi, hi) or _is_stripe(wj, hj):
                    continue                       # accent stripe / rule
                if _contains(a, b) or _contains(b, a):
                    continue                       # parent card ⊃ child
                ix = min(li + wi, lj + wj) - max(li, lj)
                iy = min(ti + hi, tj + hj) - max(ti, tj)
                hit = None
                if ix > inner_tol and iy > inner_tol:
                    hit = "intersect"
                elif ix > 0 and -gap_thr < iy <= 0:
                    hit = "gap"                     # stacked, near-touching vertically
                elif iy > 0 and -gap_thr < ix <= 0:
                    hit = "gap"                     # side-by-side, near-touching
                if hit:
                    key = (round(ti / _EMU_PER_PT), round(tj / _EMU_PER_PT), hit)
                    if key in seen_pairs:
                        continue
                    seen_pairs.add(key)
                    issues.append({
                        "kind": "shape_overlap",
                        "how": hit,
                        "tops_in": f'{ti / _EMU_PER_IN:.2f}",{tj / _EMU_PER_IN:.2f}"',
                        "note": ("two shapes " + ("overlap" if hit == "intersect"
                                 else f"sit < {_SHAPE_GAP_PT}pt apart") +
                                 " — separate them or nest one fully inside the "
                                 "other; touching band/card borders read as a defect"),
                    })

        # ── band-over-footer (deck feedback #2): a filled band whose bottom
        # grows down into the footer text zone. Fires only when a footer label
        # exists and the band isn't a full-bleed background.
        if footer_texts:
            for zk, lk, tk, wk, hk, filled in boxes:
                if not filled or _is_bg(wk, hk) or _is_stripe(wk, hk):
                    continue
                if tk < footer_y <= tk + hk:       # starts above, spills into footer
                    if any(min(lk + wk, fl + fw) - max(lk, fl) > 0
                           for fl, ft, fw, fh in footer_texts):
                        issues.append({
                            "kind": "footer_overlap",
                            "bottom_in": f'{(tk + hk) / _EMU_PER_IN:.2f}"',
                            "note": ("a filled band overflows into the footer text "
                                     "(likely body wrapped to an extra line) — shorten "
                                     "it or raise the footer / shrink the band"),
                        })
                        break

        # ── uneven card row (deck feedback #3): 2+ card-like shapes sharing a
        # row-top (± 4pt) whose heights differ by > _UNEVEN_CARD_PT. Excludes
        # stripes, backgrounds, and full-width bands (a card is < 60% wide).
        cards = [(li, ti, wi, hi) for (_z, li, ti, wi, hi, _f) in boxes
                 if not _is_stripe(wi, hi) and not _is_bg(wi, hi)
                 and wi < 0.6 * sw]
        cards.sort(key=lambda c: c[1])
        used = [False] * len(cards)
        for a in range(len(cards)):
            if used[a]:
                continue
            row = [cards[a]]
            used[a] = True
            for b in range(a + 1, len(cards)):
                if not used[b] and abs(cards[b][1] - cards[a][1]) <= row_top_tol:
                    row.append(cards[b])
                    used[b] = True
            if len(row) >= 2:
                heights = [c[3] for c in row]
                if max(heights) - min(heights) > uneven_thr:
                    issues.append({
                        "kind": "uneven_card_heights",
                        "count": len(row),
                        "spread_pt": round((max(heights) - min(heights)) / _EMU_PER_PT, 1),
                        "top_in": f'{row[0][1] / _EMU_PER_IN:.2f}"',
                        "note": ("cards in this row have unequal heights "
                                 f"(Δ{round((max(heights) - min(heights)) / _EMU_PER_PT)}pt) "
                                 "— pass fixed_height=True (or equal explicit heights) "
                                 "so the row bottoms align"),
                    })

        if issues:
            for issue in issues:
                issue.setdefault("severity", layout_severity(issue.get("kind", "")))
            out.append({
                "slide_number": idx,
                "issues": issues,
                # The done-gate reads this: advisory findings are the author's
                # call, blocking ones are defects.
                "blocking": sum(1 for i in issues if i["severity"] == "blocking"),
                "advisory": sum(1 for i in issues if i["severity"] == "advisory"),
            })
    # Deck-level: cards padded differently from slide to slide. Each slide
    # passes on its own; the inconsistency is only visible flipping through.
    if len(deck_card_gaps) >= 3:
        pts = {n: round(g / _EMU_PER_PT) for n, g in deck_card_gaps.items()}
        spread = max(pts.values()) - min(pts.values())
        if spread > _UNEVEN_CARD_PT:
            out.append({
                "slide_number": 0, "deck_level": True,
                "issues": [{
                    "kind": "inner_margin_inconsistent",
                    "gaps_pt": pts,
                    "spread_pt": spread,
                    "note": (f"card inner padding differs by {spread}pt across slides "
                             f"({min(pts.values())}–{max(pts.values())}pt) — pick one "
                             "inset and use it on every card"),
                }],
            })
    return out


def _render_simple_body(slide, body: str, *, box, fg, fonts, Pt,
                        body_pt: int = _BODY_PT,
                        line_spacing: float = _LINE_SPACING) -> None:
    """Plain-text body. Each non-empty line becomes one paragraph at
    `body_pt` (Korean-aware autofit may shrink further to fit the box),
    with any leading bullet/star marker stripped. **No markdown
    parsing** — see docs/todo/002."""
    from . import slide_render_helpers as _h
    left, top, w, h = box
    # Strip leading markers and gather lines so the autofit calc sees
    # the same text that ends up rendered.
    lines = [raw.strip().lstrip("-•*").lstrip()
             for raw in body.splitlines() if raw.strip()]
    if not lines:
        return
    # Autofit considers the entire body's wrap + line count, then sets
    # one font size for every paragraph in the textbox so the rhythm
    # stays even.
    actual_pt = _h.autofit_pt(
        "\n".join(lines),
        max_width_emu=w, max_height_emu=h,
        start_pt=body_pt, line_spacing=line_spacing,
        min_pt=max(12, body_pt - 6),
    )
    tb = slide.shapes.add_textbox(left, top, w, h)
    tf = tb.text_frame
    tf.word_wrap = True
    try:
        from pptx.enum.text import MSO_AUTO_SIZE  # type: ignore
        tf.auto_size = MSO_AUTO_SIZE.TEXT_TO_SHAPE
    except Exception:
        pass
    first = True
    for ln in lines:
        para = tf.paragraphs[0] if first else tf.add_paragraph()
        first = False
        para.line_spacing = line_spacing
        run = para.add_run()
        run.text = ln
        run.font.size = Pt(actual_pt)
        run.font.color.rgb = fg
        if fonts.get("body"):
            run.font.name = fonts["body"]



def _add_slide_frame(slide, row, *, sw, sh, accent, fg, bg, fonts,
                     Inches, Pt, MSO_SHAPE,
                     type_scale: dict = _DEFAULT_TYPE_SCALE) -> None:
    """Themed background + accent stripe + native title — the shared shell
    of native text slides and hybrid (multi-region) slides."""
    try:
        slide.background.fill.solid()
        slide.background.fill.fore_color.rgb = bg
    except Exception:
        pass  # leave the default background if this build won't set it
    stripe = slide.shapes.add_shape(MSO_SHAPE.RECTANGLE, 0, 0, sw, Inches(0.16))
    stripe.line.fill.background()
    stripe.fill.solid()
    stripe.fill.fore_color.rgb = accent
    stripe.shadow.inherit = False

    title_box = slide.shapes.add_textbox(
        Inches(0.7), Inches(0.45), sw - Inches(1.4), Inches(1.0),
    )
    tf = title_box.text_frame
    tf.word_wrap = True
    # Auto-shrink the title when it would overflow the box (long titles).
    try:
        from pptx.enum.text import MSO_AUTO_SIZE  # type: ignore
        tf.auto_size = MSO_AUTO_SIZE.TEXT_TO_SHAPE
    except Exception:
        pass
    p = tf.paragraphs[0]
    p.line_spacing = 1.05
    run = p.add_run()
    run.text = row.get("title") or ""
    run.font.size = Pt(type_scale["title"])
    run.font.bold = True
    run.font.color.rgb = fg
    if fonts.get("display"):
        run.font.name = fonts["display"]

    # Short accent rule under the title — a visual anchor for the slide.
    rule = slide.shapes.add_shape(
        MSO_SHAPE.RECTANGLE, Inches(0.72), Inches(1.52), Inches(2.2), Pt(4),
    )
    rule.line.fill.background()
    rule.fill.solid()
    rule.fill.fore_color.rgb = accent
    rule.shadow.inherit = False


def _add_text_slide(slide, row, *, sw, sh, accent, fg, bg, fonts,
                    Inches, Pt, MSO_SHAPE,
                    type_scale: dict = _DEFAULT_TYPE_SCALE) -> None:
    """Themed title frame + plain-text body bullets. The body is
    rendered straight (no markdown parsing) — slides that need richer
    visual treatment should set a `code` field with a python-pptx
    render function (see docs/todo/002)."""
    _add_slide_frame(slide, row, sw=sw, sh=sh, accent=accent, fg=fg, bg=bg,
                     fonts=fonts, Inches=Inches, Pt=Pt, MSO_SHAPE=MSO_SHAPE,
                     type_scale=type_scale)
    body = (row.get("body") or "").strip()
    if body:
        _render_simple_body(
            slide, body,
            box=(Inches(0.7), Inches(1.95),
                 sw - Inches(1.4), sh - Inches(2.5)),
            fg=fg, fonts=fonts, Pt=Pt,
            body_pt=type_scale["body"],
            line_spacing=type_scale["line_spacing"],
        )


def _add_title_slide(slide, row, *, sw, sh, accent, fg, bg, fonts,
                     Inches, Pt, MSO_SHAPE, PP_ALIGN, MSO_ANCHOR,
                     type_scale: dict = _DEFAULT_TYPE_SCALE) -> None:
    """A cover layout for role='title' slides — the title large and
    centered (vertically + horizontally), the body as a centered
    subtitle. Distinct from the top-anchored content-slide frame."""
    try:
        slide.background.fill.solid()
        slide.background.fill.fore_color.rgb = bg
    except Exception:
        pass
    box = slide.shapes.add_textbox(
        Inches(1.0), Inches(0.5), sw - Inches(2.0), sh - Inches(1.0),
    )
    tf = box.text_frame
    tf.word_wrap = True
    tf.vertical_anchor = MSO_ANCHOR.MIDDLE
    # Auto-shrink for very long cover titles.
    try:
        from pptx.enum.text import MSO_AUTO_SIZE  # type: ignore
        tf.auto_size = MSO_AUTO_SIZE.TEXT_TO_SHAPE
    except Exception:
        pass

    p = tf.paragraphs[0]
    p.alignment = PP_ALIGN.CENTER
    p.line_spacing = 1.1
    run = p.add_run()
    run.text = row.get("title") or ""
    run.font.size = Pt(type_scale["cover_title"])
    run.font.bold = True
    run.font.color.rgb = fg
    if fonts.get("display"):
        run.font.name = fonts["display"]

    body = (row.get("body") or "").strip()
    first_sub = True
    for raw in body.splitlines():
        line = raw.strip().lstrip("#-*•> ").strip()
        if not line:
            continue
        sp = tf.add_paragraph()
        sp.alignment = PP_ALIGN.CENTER
        sp.line_spacing = 1.2
        if first_sub:
            sp.space_before = Pt(18)
            first_sub = False
        run = sp.add_run()
        run.text = line
        run.font.size = Pt(type_scale["cover_subtitle"])
        run.font.color.rgb = fg
        if fonts.get("body"):
            run.font.name = fonts["body"]


def _add_hybrid_slide(slide, row, state, tmpd, *, sw, sh, accent, fg, bg,
                      fonts, Inches, Pt, MSO_SHAPE,
                      type_scale: dict = _DEFAULT_TYPE_SCALE) -> int:
    """Themed title frame + native body bullets (left half, when body is
    set) + each region placed as its own picture. The body-on-the-left
    convention gives the "title + bullets + figure-on-the-right" layout
    natively; agents position image regions (typically on the right)
    accordingly. Returns the count of unrendered regions."""
    _add_slide_frame(slide, row, sw=sw, sh=sh, accent=accent, fg=fg, bg=bg,
                     fonts=fonts, Inches=Inches, Pt=Pt, MSO_SHAPE=MSO_SHAPE,
                     type_scale=type_scale)
    body = (row.get("body") or "").strip()
    if body:
        # Half-width box wraps more, so smaller body type than a text slide.
        _render_simple_body(
            slide, body,
            box=(Inches(0.7), Inches(1.65),
                 int(sw / 2) - Inches(0.8), sh - Inches(1.95)),
            fg=fg, fonts=fonts, Pt=Pt,
            body_pt=type_scale["hybrid_body"],
            line_spacing=type_scale["line_spacing"],
        )
    unrendered = 0
    for r in row.get("regions") or []:
        left = int(r["x"] * sw)
        top = int(r["y"] * sh)
        box_w = int(r["w"] * sw)
        box_h = int(r["h"] * sh)
        caption = r.get("caption")
        cap_h = Inches(0.34) if caption else 0
        img_h = box_h - cap_h
        blob = (
            state.backend.get_blob(r["image_blob_path"])
            if r.get("image_blob_path") else None
        )
        if blob:
            tmp = pathlib.Path(tmpd) / f"region_{row['id']}_{r['id']}.png"
            tmp.write_bytes(blob)
            _place_picture(slide, str(tmp),
                           left=left, top=top, box_w=box_w, box_h=img_h,
                           fit=r.get("fit") or "contain")
        else:
            unrendered += 1
            box = slide.shapes.add_textbox(left, top, box_w, img_h)
            box.text_frame.word_wrap = True
            box.text_frame.text = (
                f"[region {r.get('id')}: {r.get('render_mode')} — not rendered]"
            )
        if caption:
            cap = slide.shapes.add_textbox(left, top + img_h, box_w, cap_h)
            cf = cap.text_frame
            cf.word_wrap = True
            run = cf.paragraphs[0].add_run()
            run.text = caption
            run.font.size = Pt(type_scale["caption"])
            run.font.color.rgb = fg
            if fonts.get("body"):
                run.font.name = fonts["body"]
    return unrendered


# ─── code slides: agent-authored python-pptx snippets ───────────────────


def _build_code_namespace(slide, row, state, slug, tmpd, *,
                          palette, fonts, type_scale, aspect, sw, sh,
                          slide_count=None, motif=None, placed_regions=None):
    """Build the namespace handed to a code slide's `exec()`. Pre-binds
    the slide object, theme primitives, python-pptx imports, and the
    `h` helpers namespace — including image-loading closures that
    capture `state` so the snippet doesn't have to thread it through.

    The snippet runs as top-level statements (not a function). The
    convention: `slide`, `title`, `body`, `row`, `palette`, `fonts`,
    `type_scale`, `aspect`, `sw`, `sh`, plus python-pptx (`Pt`,
    `Inches`, `MSO_SHAPE`, `PP_ALIGN`, `MSO_ANCHOR`, `RGBColor`), plus
    `h` for the helpers. See docs/todo/002 + paper-deck SKILL §5a.
    """
    from pptx.util import Pt, Inches, Emu                  # type: ignore
    from pptx.enum.shapes import MSO_SHAPE                 # type: ignore
    from pptx.enum.text import PP_ALIGN, MSO_ANCHOR        # type: ignore
    from pptx.dml.color import RGBColor                    # type: ignore
    from types import SimpleNamespace
    from . import slide_render_helpers as _h
    from . import slide_patterns as _p

    # Image helpers accept slide as the first positional arg for
    # consistency with every other helper / pattern (todo 007 axis 1).
    # Calls without slide still work via the closure capture — that
    # keeps the older `h.image_path("/path", ...)` form running.

    def _peel_slide(args, want_one_after: bool):
        """Resolve a varargs call shape: (target,) or (slide, target).
        Returns (target_slide, target). Falls back to the closure-
        captured `slide` when the caller omitted it."""
        if len(args) == (2 if want_one_after else 1):
            target_slide, *rest = args
            if rest:
                return target_slide, rest[0]
            return target_slide, None
        if len(args) == (1 if want_one_after else 0):
            return (slide, args[0]) if want_one_after else (slide, None)
        raise TypeError(
            "expected (slide, value) or (value,); got "
            f"{len(args)} positional args"
        )

    def _inset_emu(inner_margin):
        """Resolve inner_margin → EMU inset. 'hairline' (default, ~1.5pt) keeps
        an image inside a box looking flush while its border survives; 'none'/0
        = true flush; a number = that many points."""
        if inner_margin in (None, "hairline"):
            return int(Pt(1.5))
        if inner_margin in ("none", 0, "0"):
            return 0
        try:
            return int(Pt(float(inner_margin)))
        except (TypeError, ValueError):
            return int(Pt(1.5))

    def _image_from_path(*args, left, top, width, height, fit="contain",
                         inner_margin="hairline", keep_alpha=False):
        _, path = _peel_slide(args, want_one_after=True)
        _place_picture(slide, str(path),
                       left=left, top=top, box_w=width, box_h=height, fit=fit,
                       inset=_inset_emu(inner_margin), keep_alpha=keep_alpha)

    def _image_from_region(*args, left, top, width, height, fit="contain",
                           inner_margin="hairline", keep_alpha=False):
        _, region_id = _peel_slide(args, want_one_after=True)
        if placed_regions is not None:
            placed_regions.add(region_id)
        region = next(
            (r for r in (row.get("regions") or [])
             if r.get("id") == region_id), None,
        )
        if region is None:
            raise ValueError(f"region {region_id!r} not on this slide")
        bp = region.get("image_blob_path")
        if not bp:
            raise ValueError(
                f"region {region_id!r} has no image_blob_path — "
                "render it via render_region first"
            )
        blob = state.backend.get_blob(bp)
        if not blob:
            raise ValueError(f"region {region_id!r} blob is empty")
        tmp = pathlib.Path(tmpd) / f"region_{row['id']}_{region_id}.png"
        tmp.write_bytes(blob)
        _place_picture(slide, str(tmp),
                       left=left, top=top, box_w=width, box_h=height, fit=fit,
                       inset=_inset_emu(inner_margin), keep_alpha=keep_alpha)

    def _image_from_figure(*args, left, top, width, height, fit="contain",
                           inner_margin="hairline", keep_alpha=False):
        _, figure_number = _peel_slide(args, want_one_after=True)
        png = _figure_png(state, slug, int(figure_number))
        tmp = pathlib.Path(tmpd) / f"figure_{figure_number}_{row['id']}.png"
        tmp.write_bytes(png)
        _place_picture(slide, str(tmp),
                       left=left, top=top, box_w=width, box_h=height, fit=fit,
                       inset=_inset_emu(inner_margin), keep_alpha=keep_alpha)

    # ── assets and layers ────────────────────────────────────────────────
    # An asset is what `generate_image(asset_filename=…)` stores: the paper's
    # own first, then the project's. These two keep a see-through picture
    # see-through, which the three helpers above do only when asked.
    _asset_files: dict[str, pathlib.Path] = {}

    def _asset_file(ref) -> pathlib.Path:
        ref = str(ref)
        if ref in _asset_files:
            return _asset_files[ref]
        from . import images as _images
        try:
            data = _images._resolve_image_ref(state, slug, ref)
        except NotFound:
            try:
                data = _images._resolve_image_ref(state, None, ref)
            except NotFound:
                raise ValueError(
                    f"asset {ref!r} is not among this paper's assets or the "
                    "project's — pass its filename or asset_id as "
                    "generate_image stored it") from None
        tmp = pathlib.Path(tmpd) / f"asset_{row['id']}_{len(_asset_files)}.png"
        tmp.write_bytes(data)
        _asset_files[ref] = tmp
        return tmp

    def _rect(pic):
        return (pic.left, pic.top, pic.width, pic.height)

    def _image_from_asset(*args, left, top, width, height, fit="contain",
                          inner_margin="hairline", keep_alpha=True):
        _, ref = _peel_slide(args, want_one_after=True)
        return _rect(_place_picture(
            slide, str(_asset_file(ref)),
            left=left, top=top, box_w=width, box_h=height, fit=fit,
            inset=_inset_emu(inner_margin), keep_alpha=keep_alpha))

    def _image_layers(*args, left, top, width, height, fit="contain",
                      inner_margin="hairline"):
        """Several pictures in ONE box, the first at the bottom. Refused —
        before anything is placed — when the pictures are not one shape (they
        would not sit on each other) or when one over the bottom has nothing
        see-through (it would hide everything under it)."""
        from PIL import Image  # type: ignore — python-pptx pulls this in
        _, refs = _peel_slide(args, want_one_after=True)
        if isinstance(refs, (str, bytes, pathlib.Path)):
            refs = [refs]
        refs = list(refs or [])
        if not refs:
            raise ValueError("image_layers needs at least one picture, bottom first")
        files = [_asset_file(r) for r in refs]
        shapes = []
        for i, (ref, f) in enumerate(zip(refs, files)):
            with Image.open(f) as img:
                img.load()
                shapes.append(img.width / img.height)
                if i and not _see_through(img):
                    raise ValueError(
                        f"layer {i + 1} ({ref!r}) is opaque: nothing in it is "
                        "see-through, so it would cover the layers under it. "
                        'Generate it with background="transparent", or put it '
                        "first if it is the base")
        for i, ar in enumerate(shapes[1:], start=2):
            if abs(ar - shapes[0]) / shapes[0] > 0.01:
                raise ValueError(
                    f"layer {i} ({refs[i - 1]!r}) has aspect ratio {ar:.3f} and "
                    f"the bottom layer {shapes[0]:.3f} — layers of different "
                    "shapes do not sit on each other. Generate every layer at "
                    "the base's aspect_ratio")
        pics = [
            _place_picture(slide, str(f), left=left, top=top, box_w=width,
                           box_h=height, fit=fit, inset=_inset_emu(inner_margin),
                           keep_alpha=True)
            for f in files
        ]
        # One rectangle for all: pixel rounding between files of one shape
        # must not leave a layer a hair off the one under it.
        for pic in pics[1:]:
            pic.left, pic.top = pics[0].left, pics[0].top
            pic.width, pic.height = pics[0].width, pics[0].height
            pic.crop_left, pic.crop_right = pics[0].crop_left, pics[0].crop_right
            pic.crop_top, pic.crop_bottom = pics[0].crop_top, pics[0].crop_bottom
        return _rect(pics[0])

    def _deck_chrome(*args, page_number=_PAGE_AUTO, total=_TOTAL_AUTO, **kwargs):
        """Wrap h.deck_chrome to default `page_number` to this slide's
        `slide_number` and `total` to the deck's slide count. Inserting a
        slide then only requires a renumber — not a rewrite of every
        following slide's literal page number OR total. Pass
        `page_number=None` / `total=None` explicitly to skip either."""
        target_slide = args[0] if args else slide
        if page_number is _PAGE_AUTO:
            page_number = row.get("slide_number")
        if total is _TOTAL_AUTO:
            total = slide_count  # deck total (None for a lone-slide render)
        return _h.deck_chrome(
            target_slide, page_number=page_number, total=total, **kwargs)

    # Auto-inject the deck's theme motif into the motif-aware helpers so that
    # EXISTING slide code (which never passes `motif=`) renders in the chosen
    # theme's structural style. An explicit `motif=` at the call site still
    # wins. `motif=None`/default family reproduces the historical look.
    _deck_motif = motif or _DEFAULT_MOTIF

    def _with_motif(fn):
        import functools

        @functools.wraps(fn)
        def _wrapped(*a, **kw):
            kw.setdefault("motif", _deck_motif)
            return fn(*a, **kw)
        return _wrapped

    # Combine static helpers + state-aware image helpers into one `h`.
    h = SimpleNamespace(
        accent_stripe=_with_motif(_h.accent_stripe),
        title_block=_with_motif(_h.title_block),
        bullet_list=_h.bullet_list,
        card=_with_motif(_h.card),
        card_grid=_with_motif(_h.card_grid),
        pull_quote=_h.pull_quote,
        image_path=_image_from_path,
        image_region=_image_from_region,
        image_figure=_image_from_figure,
        image_asset=_image_from_asset,      # a generated asset, see-through kept
        image_layers=_image_layers,         # assets stacked in one box, bottom first
        grid=_h.grid,                       # todo 004 §D — design grid
        SPACING_UNIT_PT=_h.SPACING_UNIT_PT,  # 8pt vertical rhythm
        icon=_h.icon,                       # todo 004 §C — iconography
        icon_names=_h.icon_names,           # list available icon names
        autofit_pt=_h.autofit_pt,           # Korean-aware text autofit
        estimate_text_width_pt=_h.estimate_text_width_pt,
        text=_h.text,                       # todo 007 §D — one-call textbox
        text_block=_h.text_block,           # todo text-block — fixed box, centered, per-line color
        vstack=_h.vstack,                   # todo 014 — auto-stacked text lines
        callout=_h.callout,                 # todo 014 — self-sizing filled box
        Cell=_h.Cell,                       # Grid.cell() return type
        deck_chrome=_deck_chrome,           # todo 009 B — eyebrow/footer/page
        table=_h.table,                     # todo 009 C — native pptx table
    )
    # Mechanical structural layouts only — bound as `p`. Content-framing
    # patterns (hero/evidence/comparison/etc.) were removed so the agent
    # designs body slides bespoke from `h.*` instead of slotting content
    # into a canned shape.
    p = SimpleNamespace(
        title_slide=_p.title_slide,
        chapter_divider=_p.chapter_divider,
        metric_tile_row=_p.metric_tile_row,
        flow_pipeline=_p.flow_pipeline,
        gantt_chart=_p.gantt_chart,          # todo 009 D
        figure_full=_p.figure_full,          # todo 008 §A
        title_and_image_grid=_p.title_and_image_grid,
    )

    return {
        # Slide + content
        "slide": slide,
        "title": row.get("title") or "",
        "body": row.get("body") or "",
        "notes": row.get("notes") or "",
        "row": row,
        # Theme
        "palette": palette,
        "fonts": fonts,
        "type_scale": type_scale,
        "aspect": aspect,
        # Canvas
        "sw": sw, "sh": sh,
        # python-pptx imports the snippet will reach for
        "Pt": Pt, "Inches": Inches, "Emu": Emu,
        "MSO_SHAPE": MSO_SHAPE,
        "PP_ALIGN": PP_ALIGN,
        "MSO_ANCHOR": MSO_ANCHOR,
        "RGBColor": RGBColor,
        # Helpers (full + short alias)
        "h": h, "helpers": h,
        # Whole-slide patterns
        "p": p, "patterns": p,
    }


def _para_font(para) -> str | None:
    """The font family a paragraph renders in, as the .pptx names it.

    Only the name is available — the lint runs where the font file may not be —
    and that is enough to tell a CJK line box (1.45 em) from a Latin one
    (1.17 em), which is the difference that made a Korean card pass while its
    last line sat on the border.
    """
    for run in para.runs:
        name = getattr(run.font, "name", None)
        if name:
            return name
    return None


def _effective_table_bottom(shape, top: int, height: int) -> int:
    """Bottom EMU of a TABLE, accounting for cells whose text wraps.

    `h.table(..., height=...)` is a request, not a constraint: a native PPTX
    table grows past it the moment a cell wraps to a second line, and the extra
    rows print over whatever sits below. The lint could not see any of that
    because a table is a GraphicFrame — neither a picture nor an autoshape nor
    a text frame — so it was in none of the collections the overlap and bounds
    checks read. Empty warning lists on a slide whose last row was printed
    through its caption (feedback 5fcb1bbc4df8, twice in one deck).

    Measured like a textbox: per cell, at that cell's own font size, across
    that column's width, plus the cell margins; a row is as tall as its tallest
    cell and never shorter than declared.
    """
    from pptx.util import Pt  # type: ignore
    from .slide_render_helpers import measure_text_height_pt
    declared = top + height
    try:
        table = shape.table
        columns = [c.width for c in table.columns]
    except Exception:
        return declared
    total = 0
    for row in table.rows:
        row_h = row.height or 0
        for index, cell in enumerate(row.cells):
            width = columns[index] if index < len(columns) else 0
            if not width:
                continue
            inner = max(1, width - (cell.margin_left or 0) - (cell.margin_right or 0))
            measured_pt = 0.0
            for para in cell.text_frame.paragraphs:
                sizes = [r.font.size.pt for r in para.runs if r.font.size is not None]
                text = para.text or ""
                if not text.strip():
                    measured_pt += (max(sizes) if sizes else 11) * 0.8
                    continue
                # A cell with no explicit run size is the common case in a
                # generated table, so unlike the textbox path this estimates at
                # the deck's body size rather than giving up: giving up here
                # would put the check back where it was, silent.
                font_pt = int(round(max(sizes))) if sizes else 11
                measured_pt += measure_text_height_pt(
                    text, max_width_emu=inner, font_pt=font_pt, line_spacing=1.15,
                    font_name=_para_font(para))
            cell_emu = int(Pt(measured_pt)) + (cell.margin_top or 0) + (cell.margin_bottom or 0)
            row_h = max(row_h, cell_emu)
        total += row_h
    return max(declared, top + total) if total else declared


def _effective_text_bottom(shape, top: int, width: int, height: int) -> int:
    """Bottom EMU of a textbox accounting for text that WRAPS taller than its
    declared height (dev-todo deck wrap-overlap). A big number / long line in
    a narrow box wraps to extra lines that spill below the box and collide with
    whatever sits underneath — the declared bbox misses it.

    Conservative: only extends the bottom when the box does NOT shrink text to
    fit (auto_size != TEXT_TO_SHAPE), every run carries an explicit size, and
    the measured height clearly exceeds the declared one (>1.2x, to stay clear
    of estimator noise). Otherwise returns the plain declared bottom."""
    declared = top + height
    tf = shape.text_frame
    # No auto-size guard, deliberately: python-pptx has no TEXT_TO_SHAPE
    # member (the old check raised and was swallowed, so it never applied),
    # and LibreOffice — which renders the PNG the author looks at — does not
    # honour shrink-to-fit anyway. The estimate is what prints.
    from pptx.util import Pt  # type: ignore
    from .slide_render_helpers import measure_text_height_pt
    # Per PARAGRAPH at that paragraph's own size, summed — the shape
    # h.text_block's own auto-height path uses. Measuring the whole frame at
    # the LARGEST run size tripled the estimate of every metric card (a 34pt
    # value over 12pt body text) and reported phantom overflow on the most
    # ordinary card in the corpus (feedback dfa25910c188). A paragraph with
    # no explicit size is unknown → don't guess, as before.
    measured_pt = 0.0
    for para in tf.paragraphs:
        sizes = [run.font.size.pt for run in para.runs if run.font.size is not None]
        if not sizes:
            return declared
        text = para.text or ""
        if not text.strip():
            measured_pt += max(sizes) * 0.8      # a blank line at its own size
            continue
        ls = para.line_spacing if isinstance(para.line_spacing, (int, float)) and para.line_spacing else 1.15
        measured_pt += measure_text_height_pt(
            text, max_width_emu=width, font_pt=int(round(max(sizes))),
            line_spacing=float(ls), font_name=_para_font(para))
        if para.space_before is not None:
            measured_pt += para.space_before.pt
    measured_emu = int(Pt(measured_pt))
    if measured_emu > height * 1.2:
        return top + measured_emu
    return declared


_DESCENDERS = frozenset("gjpqy,;()[]{}/|_")


def _rendered_text_crossings(prs, pdf_path) -> dict[int, list[dict]] | None:
    """Text that crosses the edge of a filled card or band — read from the
    RENDERED PDF, not estimated. {slide_number: [issue, …]}; None when it
    could not be assessed (no PDF, no PyMuPDF, pages that do not match the
    slides), which the caller must say rather than report nothing.

    Why this exists beside `_scan_deck_layout`. That scan reads boxes and
    estimates how far text wraps inside them, and over the account's real
    decks (7,008 text boxes matched to their rendered lines, 2026-11-24) the
    estimate undercounts the lines of 15% of the boxes that really wrap; no
    variant of it got under 2% wrong, because it does not have the font. The
    renderer does. A deck was reported done at "blocking 0" with text outside
    its cards on four slides (feedback c6bfac0d3576, 52b48b70cfb3), and on the
    same decks the PDF shows text across a card's edge on slides the scan
    passes — a value label half under its bar, a last line cut by the card's
    bottom, a header row dipping into the band under it.

    The card rectangles come from the .pptx (exact); the text comes from the
    PDF (what was drawn). A line's box in a PDF is its font's full height, so
    it is first narrowed to the ink: from just under the cap height above the
    baseline to the descender — or barely below the baseline when the line has
    no descending letter. Lines with no letter or digit (an arrow drawn between
    two cards, a bullet) are skipped: their box is all side bearing.
    """
    try:
        import fitz  # type: ignore
        from pptx.enum.shapes import MSO_SHAPE_TYPE  # type: ignore
        from pptx.enum.dml import MSO_FILL  # type: ignore
    except ImportError:
        return None
    try:
        doc = fitz.open(str(pdf_path))
    except Exception:
        return None
    if doc.page_count != len(prs.slides):
        return None
    sw_pt = (prs.slide_width or 0) / _EMU_PER_PT
    sh_pt = (prs.slide_height or 0) / _EMU_PER_PT
    slack = 1.5                      # pt on BOTH sides of an edge to count as across it
    out: dict[int, list[dict]] = {}
    for idx, (slide, page) in enumerate(zip(prs.slides, doc), start=1):
        if abs(page.rect.width - sw_pt) > 1 or abs(page.rect.height - sh_pt) > 1:
            return None              # not this deck's rendering
        cards: list[tuple] = []
        for shape in slide.shapes:
            try:
                if shape.shape_type != MSO_SHAPE_TYPE.AUTO_SHAPE or shape.fill.type != MSO_FILL.SOLID:
                    continue
                if shape.has_text_frame and (shape.text_frame.text or "").strip():
                    continue         # its own text lives in it
                w, h = shape.width / _EMU_PER_PT, shape.height / _EMU_PER_PT
                left, top = shape.left / _EMU_PER_PT, shape.top / _EMU_PER_PT
            except Exception:
                continue
            if min(w, h) <= 8:
                continue             # a rule, an accent bar, a dot
            cards.append((left, top, left + w, top + h))
        issues: list[dict] = []
        if not cards:
            continue
        for block in page.get_text("dict").get("blocks", []):
            for line in block.get("lines", []):
                spans = [sp for sp in line.get("spans", []) if (sp.get("text") or "").strip()]
                if not spans:
                    continue
                text = "".join(sp.get("text") or "" for sp in line["spans"]).strip()
                if not any(ch.isalnum() for ch in text):
                    continue
                size = max(sp["size"] for sp in spans)
                base = spans[0]["origin"][1]
                x0, _y0, x1, _y1 = line["bbox"]
                x0, x1 = x0 + 0.04 * size, x1 - 0.04 * size
                top = base - 0.74 * size
                bottom = base + (0.22 if any(ch in _DESCENDERS for ch in text) else 0.08) * size
                if x1 <= x0:
                    continue
                worst = None
                for cx0, cy0, cx1, cy1 in cards:
                    in_column = min(x1, cx1) - max(x0, cx0) >= 0.5 * min(x1 - x0, cx1 - cx0)
                    in_row = min(bottom, cy1) - max(top, cy0) >= 0.5 * min(bottom - top, cy1 - cy0)
                    for side, across in (
                            ("bottom", in_column and top < cy1 - slack and bottom - cy1),
                            ("top", in_column and bottom > cy0 + slack and cy0 - top),
                            ("right", in_row and x0 < cx1 - slack and x1 - cx1),
                            ("left", in_row and x1 > cx0 + slack and cx0 - x0)):
                        if across is not False and across > slack and (worst is None or across > worst[1]):
                            worst = (side, across)
                if worst is not None:
                    issues.append({
                        "kind": "rendered_text_crosses_card",
                        "sides": [worst[0]],
                        "across_pt": round(worst[1], 1),
                        "label": text[:40],
                        "measured_from": "the rendered PDF",
                        "note": (f"in the rendering this line is across a card's {worst[0]} edge "
                                 f"({round(worst[1], 1)}pt past it) — text printed over the card's "
                                 "border, or cut by a card drawn over it. Measured from the PDF, "
                                 "not estimated: move or shorten the text, or resize the card, "
                                 "and render again"),
                        "severity": "blocking",
                    })
        if issues:
            out[idx] = issues
    return out


def _with_rendered(layout: list[dict], rendered: dict[int, list[dict]] | None) -> list[dict]:
    """The layout findings with the measured ones added to their slides, so
    the done-gate that counts `blocking` counts them."""
    if not rendered:
        return layout
    by_slide = {entry.get("slide_number"): entry for entry in layout}
    out = list(layout)
    for number, issues in sorted(rendered.items()):
        entry = by_slide.get(number)
        if entry is None:
            entry = {"slide_number": number, "issues": [], "blocking": 0, "advisory": 0}
            out.append(entry)
        entry["issues"] = list(entry["issues"]) + issues
        entry["blocking"] = entry.get("blocking", 0) + len(issues)
    out.sort(key=lambda e: (e.get("deck_level", False), e.get("slide_number") or 0))
    return out


def rendered_check(rendered: dict | None, *, pdf: bool) -> dict:
    """What to say about the measured check: that it ran, or why it did not."""
    if rendered is not None:
        return {"assessed": True,
                "slides_with_findings": sorted(rendered),
                "what": "text across a card's edge, read from the rendered PDF"}
    return {"assessed": False,
            "why": ("there is no rendering to read" if not pdf else
                    "the rendering could not be read against the slides"),
            "consequence": ("text across a card's edge is NOT checked: `layout_warnings` "
                            "reads boxes and estimates wrapping, and passes slides whose "
                            "rendering has text outside its card. Read every slide's PNG "
                            "before calling the deck done")}


def _detect_text_overlaps(slide, *, min_overlap_ratio: float = 0.2) -> list[dict]:
    """Walk `slide.shapes` and find pairs of textbox shapes whose
    bounding boxes intersect by at least `min_overlap_ratio` of the
    SMALLER box's area (todo 016).

    Only textbox↔textbox pairs count: card border rectangles, accent
    rules, dividers, and other decorative shapes lack `text_frame` so
    they're filtered out automatically — that's intentional, since a
    card border rect always "overlaps" the title textbox inside it
    and we don't want to flag those.

    Returns a list of `{a_preview, b_preview, overlap_ratio}` dicts.
    Empty list = clean slide.
    """
    boxes = []
    for shape in slide.shapes:
        if not shape.has_text_frame:
            continue
        text = (shape.text_frame.text or "").strip()
        if not text:
            continue
        try:
            l, t, w, h = shape.left, shape.top, shape.width, shape.height
        except AttributeError:
            continue
        if w <= 0 or h <= 0:
            continue
        preview = text.splitlines()[0][:40]
        # Use the EFFECTIVE bottom so a box whose text wraps past its declared
        # height (and spills onto the box below) is caught (dev-todo deck
        # wrap-overlap), not just literal declared-bbox intersections.
        bottom = _effective_text_bottom(shape, t, w, h)
        boxes.append(((l, t, l + w, bottom), preview))

    out: list[dict] = []
    for i in range(len(boxes)):
        for j in range(i + 1, len(boxes)):
            (l1, t1, r1, b1), p1 = boxes[i]
            (l2, t2, r2, b2), p2 = boxes[j]
            ix1, iy1 = max(l1, l2), max(t1, t2)
            ix2, iy2 = min(r1, r2), min(b1, b2)
            if ix1 >= ix2 or iy1 >= iy2:
                continue
            inter = (ix2 - ix1) * (iy2 - iy1)
            a1 = (r1 - l1) * (b1 - t1)
            a2 = (r2 - l2) * (b2 - t2)
            min_area = min(a1, a2) or 1
            ratio = inter / min_area
            if ratio >= min_overlap_ratio:
                out.append({
                    "a_preview": p1,
                    "b_preview": p2,
                    "overlap_ratio": round(ratio, 2),
                })
    return out


def _detect_offslide_shapes(slide, *, sw: int, sh: int,
                            tol_emu: int = 36576) -> list[dict]:
    """Walk `slide.shapes` and flag text-bearing shapes whose bounding box
    runs past the slide edges by more than `tol_emu` (default 0.04" ≈ Pt(3)).

    Only text shapes are checked — same population as
    `_detect_text_overlaps`. Decorative full-bleed images / accent stripes
    are MEANT to touch or bleed past the edge, so checking them would
    false-positive; text is never intended to leave the canvas, so a text
    box past the edge is always a real overflow bug (e.g. a stacked
    proportion bar or box row whose segment widths sum past the slide).

    Returns a list of `{preview, sides, over_in}` where `sides` is which
    edges it crosses ("right", "left", "top", "bottom") and `over_in` is
    the largest overflow in inches. Empty list = every text box is on-canvas.
    """
    out: list[dict] = []
    for shape in slide.shapes:
        if not getattr(shape, "has_text_frame", False):
            continue
        text = (shape.text_frame.text or "").strip()
        if not text:
            continue
        try:
            l, t, w, h = shape.left, shape.top, shape.width, shape.height
        except AttributeError:
            continue
        if w is None or h is None or w <= 0 or h <= 0:
            continue
        r, b = l + w, t + h
        sides = []
        over = 0
        if l < -tol_emu:
            sides.append("left"); over = max(over, -l)
        if t < -tol_emu:
            sides.append("top"); over = max(over, -t)
        if r > sw + tol_emu:
            sides.append("right"); over = max(over, r - sw)
        if b > sh + tol_emu:
            sides.append("bottom"); over = max(over, b - sh)
        if sides:
            out.append({
                "preview": text.splitlines()[0][:40],
                "sides": sides,
                "over_in": round(over / 914400, 2),
            })
    return out


def _add_code_slide(slide, row, state, slug, tmpd, *, sw, sh,
                    accent, fg, bg, fonts, palette_full, Inches, Pt,
                    MSO_SHAPE, slide_count=None, motif=None,
                    type_scale: dict = _DEFAULT_TYPE_SCALE) -> tuple[str | None, list[dict], list[dict]]:
    """Execute the slide's `code` against a prepared namespace.

    Returns `(err, overlap_warnings, offslide_warnings)`. `err` is the
    error message string when execution raises (the caller then degrades
    to plain text), or None on success. `overlap_warnings` is the list of
    text-on-text overlap pairs found AFTER successful execution;
    `offslide_warnings` is the list of text boxes that run past the slide
    edges. Both empty when clean or when execution failed (no shapes to
    check).
    """
    code = (row.get("code") or "").strip()
    if not code:
        return "no code on slide", [], []
    # Full 7-key palette as RGBColor objects (todo 007 axis 4). `text` is an
    # alias of foreground: the concept's Palette block names the key `text:`,
    # so snippets reach for palette["text"] — expose it here too or it
    # KeyErrors at render time (dev-todo deck API-1).
    palette = {
        "accent": accent, "background": bg, "foreground": fg, "text": fg,
        "surface": _hex_to_rgb(palette_full["surface"], "#FFFFFF"),
        "muted": _hex_to_rgb(palette_full["muted"], "#6C757D"),
        "secondary": _hex_to_rgb(palette_full["secondary"], "#2E7D32"),
        "highlight": _hex_to_rgb(palette_full["highlight"], "#FFC107"),
    }
    aspect = "16:9"  # only used as a hint inside the snippet
    placed_regions: set = set()
    ns = _build_code_namespace(
        slide, row, state, slug, tmpd,
        palette=palette, fonts=fonts, type_scale=type_scale,
        aspect=aspect, sw=sw, sh=sh, slide_count=slide_count, motif=motif,
        placed_regions=placed_regions,
    )
    try:
        exec(compile(code, f"<slide {row.get('id', '?')} code>", "exec"), ns)
    except Exception as e:  # noqa: BLE001 — surface to the caller
        return f"{type(e).__name__}: {e}", [], [], []
    # Auto-place any uploaded/rendered region image the code never positioned,
    # using the region's OWN geometry, so an uploaded image doesn't silently
    # vanish (feedback b1c750b12460). Warn so the author can fine-tune.
    unplaced: list[dict] = []
    for r in (row.get("regions") or []):
        rid = r.get("id")
        bp = r.get("image_blob_path")
        if not bp or rid in placed_regions:
            continue
        blob = state.backend.get_blob(bp)
        if not blob:
            continue
        has_geom = all(k in r for k in ("x", "y", "w", "h"))
        if has_geom:
            tmp = pathlib.Path(tmpd) / f"autoregion_{row.get('id')}_{rid}.png"
            tmp.write_bytes(blob)
            _place_picture(slide, str(tmp),
                           left=int(r["x"] * sw), top=int(r["y"] * sh),
                           box_w=int(r["w"] * sw), box_h=int(r["h"] * sh),
                           fit=r.get("fit") or "contain", inset=int(Pt(1.5)))
            unplaced.append({"region": rid, "auto_placed": True,
                             "note": "uploaded image auto-placed at its region "
                                     "geometry; call h.image_region to position it"})
        else:
            unplaced.append({"region": rid, "auto_placed": False,
                             "note": "uploaded image not placed and the region has "
                                     "no geometry — call h.image_region(id, ...)"})
    warnings = _detect_text_overlaps(slide)
    offslide = _detect_offslide_shapes(slide, sw=sw, sh=sh)
    return None, warnings, offslide, unplaced


def _render_pdf_to_pngs(pdf_path: pathlib.Path, out_dir: pathlib.Path,
                        *, dpi: int = 150) -> list[pathlib.Path]:
    """Render each page of `pdf_path` to a PNG at out_dir/slide_{N:03d}.png
    via PyMuPDF (todo 004 §A). Per-slide PNGs let the agent run a vision
    critique loop — Read each PNG, score against a design rubric, rewrite
    weak slides' `code`, re-export. Best-effort: returns [] when PyMuPDF
    is missing or the PDF can't be opened, so the rest of the export
    still succeeds."""
    try:
        import pymupdf  # type: ignore
    except ImportError:
        return []
    try:
        doc = pymupdf.open(str(pdf_path))
    except Exception:
        return []
    mat = pymupdf.Matrix(dpi / 72, dpi / 72)
    pngs: list[pathlib.Path] = []
    try:
        for i in range(len(doc)):
            page = doc[i]
            pix = page.get_pixmap(matrix=mat, alpha=False)
            out = out_dir / f"slide_{i + 1:03d}.png"
            pix.save(str(out))
            pngs.append(out)
    except Exception:
        pass  # partial results returned (best-effort)
    finally:
        doc.close()
    return pngs


def render_requirements() -> dict:
    """What the PNG preview needs on THIS machine, and what is missing.

    `pdf_skipped: true` used to be the whole report. On a host with no
    LibreOffice, no PyMuPDF and no Korean font, the agent got no PNG and no
    reason, and the user heard "the preview does not render" with nothing to
    install (feedback 635e07ec5631). Each requirement is named with the
    command that provides it."""
    import shutil
    soffice = shutil.which("soffice") or shutil.which("libreoffice")
    try:
        import pymupdf  # type: ignore  # noqa: F401
        has_pymupdf = True
    except ImportError:
        has_pymupdf = False
    fams = _installed_font_families()
    korean = None if fams is None else any(
        k in f for f in fams for k in ("noto sans cjk", "noto sans kr", "nanum", "malgun",
                                       "apple sd gothic", "batang", "gulim", "dotum", "d2coding"))
    missing: list[dict] = []
    if not soffice:
        missing.append({
            "what": "LibreOffice (soffice)", "for": "rendering the .pptx to PDF, the step every PNG comes from",
            "install": "Debian/Ubuntu: sudo apt install -y libreoffice-impress · macOS: brew install --cask libreoffice",
        })
    if not has_pymupdf:
        missing.append({
            "what": "PyMuPDF (python module `pymupdf`)", "for": "rasterising the PDF pages to PNG",
            "install": "<the MCP's python> -m pip install pymupdf   (it is a declared dependency — "
                       "its absence means the install skipped dependencies; re-run pip without --no-deps)",
        })
    if korean is False:
        missing.append({
            "what": "a Korean font", "for": "Korean text on slides (otherwise boxes in the PDF/PNG)",
            "install": "Debian/Ubuntu: sudo apt install -y fonts-noto-cjk · macOS: built in",
        })
    return {"soffice": soffice, "pymupdf": has_pymupdf,
            "korean_font": korean, "missing": missing}


def _render_skip_reason(req: dict, soffice_error: str | None = None) -> str | None:
    if soffice_error:
        return f"LibreOffice ran but produced no PDF: {soffice_error}"
    if req["missing"]:
        return "no PNG: missing " + "; ".join(
            f"{m['what']} — install: {m['install']}" for m in req["missing"]
            if m["what"] != "a Korean font")
    return None


_LAST_SOFFICE_ERROR: list[str | None] = [None]


def _pdf_via_soffice(pptx_path: pathlib.Path) -> pathlib.Path | None:
    """Convert the .pptx to a sibling .pdf via LibreOffice. Returns the PDF
    path, or None if soffice/libreoffice is missing or the conversion fails.
    The PDF is a read-only convenience; the exported PPTX itself already
    opens in Keynote (see export_deck_to_pptx)."""
    for binary in ("soffice", "libreoffice"):
        try:
            proc = subprocess.run(
                [binary, "--headless", "--convert-to", "pdf",
                 "--outdir", str(pptx_path.parent), str(pptx_path)],
                capture_output=True, text=True, timeout=180,
            )
        except FileNotFoundError:
            continue  # try the next binary name
        except subprocess.TimeoutExpired:
            _LAST_SOFFICE_ERROR[0] = "timed out after 180 s"
            return None
        pdf = pptx_path.with_suffix(".pdf")
        if proc.returncode == 0 and pdf.is_file():
            _LAST_SOFFICE_ERROR[0] = None
            return pdf
        _LAST_SOFFICE_ERROR[0] = (f"exit {proc.returncode}: "
                                  f"{(proc.stderr or proc.stdout or '').strip()[-300:] or 'no output'}")
        return None
    _LAST_SOFFICE_ERROR[0] = None
    return None


def preview_slide(
    state: State,
    slug: str,
    deck_id: str,
    slide_id: str,
    *,
    output_path: str | None = None,
) -> dict:
    """Fast single-slide preview for the iteration loop: build a ONE-slide PPTX
    with just this slide, render it to a PNG via LibreOffice, and return the PNG
    path + this slide's warnings — WITHOUT re-exporting the whole deck (which
    re-renders every slide and is slow on a big deck).

    Use this while iterating on a `code`/`hybrid` slide: edit → preview → Read
    the PNG → fix → repeat; run `export_deck_to_pptx` once at the very end for
    the final bundle. Image-only slides (paper-figure / ai-image / code-shape)
    should use `render_slide`, which is already fast (no LibreOffice pass).

    The PNG is written to `output_path` (a .png) if given, else a persistent
    temp file (`preview_png_local_path`, for the agent to Read), AND uploaded
    to the slide's dashboard preview blob (`preview_png_blob_path` stamped on
    the slide doc) — so the dashboard's slide preview refreshes live without a
    full export. Returns code_errors / overlap_warnings / bounds_warnings /
    font_warnings / placeholder_warnings / layout_warnings for this slide."""
    try:
        from pptx import Presentation
        from pptx.util import Inches, Pt
        from pptx.enum.shapes import MSO_SHAPE
        from pptx.oxml.ns import qn
    except ImportError as e:
        raise RuntimeError("python-pptx not installed") from e

    deck = _decks.get_deck(state, slug, deck_id)
    slides = _decks.list_slides(state, slug, deck_id)
    target = next((s for s in slides if s.get("id") == slide_id), None)
    if target is None:
        raise NotFound(f"slide not found: {slide_id!r}")
    mode = _resolve_mode(target)
    if mode != "code":
        return {
            "slide_id": slide_id,
            "slide_number": target.get("slide_number"),
            "mode": mode,
            "hint": "non-code slide — use render_slide (already fast; no "
                    "LibreOffice pass needed).",
        }

    aspect = deck.get("aspect_ratio") or "16:9"
    w_in, h_in = _ASPECT_TO_SIZE.get(aspect, _ASPECT_TO_SIZE["16:9"])
    colors = _theme_colors(deck.get("concept"))
    fg_hex = _ensure_contrast(colors["foreground"], colors["background"])
    accent = _hex_to_rgb(colors["accent"], "#2E7D32")
    fg = _hex_to_rgb(fg_hex, "#1A1A1A")
    bg = _hex_to_rgb(colors["background"], "#FFFFFF")
    fonts = _theme_fonts(deck.get("concept"))
    type_scale = _theme_type_scale(deck.get("concept"))
    motif = _theme_motif(deck.get("concept"))

    prs = Presentation()
    sw, sh = Inches(w_in), Inches(h_in)
    prs.slide_width, prs.slide_height = sw, sh
    _sldSz = prs._element.find(qn("p:sldSz"))
    if _sldSz is not None and _sldSz.get("type") is not None:
        del _sldSz.attrib["type"]

    code_errors: list[dict] = []
    overlap_warnings: list[dict] = []
    bounds_warnings: list[dict] = []
    image_placement_warnings: list[dict] = []
    png_local: str | None = None
    png_blob: str | None = None
    sn = target.get("slide_number")
    with tempfile.TemporaryDirectory() as tmpd:
        slide_obj = prs.slides.add_slide(prs.slide_layouts[6])
        err, overlaps, offslide, unplaced = _add_code_slide(
            slide_obj, target, state, slug, tmpd, sw=sw, sh=sh,
            accent=accent, fg=fg, bg=bg, fonts=fonts, palette_full=colors,
            Inches=Inches, Pt=Pt, MSO_SHAPE=MSO_SHAPE,
            type_scale=type_scale, slide_count=len(slides), motif=motif,
        )
        if err:
            code_errors.append({"slide_number": sn, "slide_id": slide_id, "error": err})
        if unplaced:
            image_placement_warnings.append({"slide_number": sn, "slide_id": slide_id, "regions": unplaced})
        if overlaps:
            overlap_warnings.append({"slide_number": sn, "slide_id": slide_id, "pairs": overlaps})
        if offslide:
            bounds_warnings.append({"slide_number": sn, "slide_id": slide_id, "shapes": offslide})

        pptx_tmp = pathlib.Path(tmpd) / "preview.pptx"
        prs.save(str(pptx_tmp))
        pdf_path = _pdf_via_soffice(pptx_tmp)
        # Read where the text actually went, while the PDF still exists.
        rendered = _rendered_text_crossings(prs, pdf_path) if pdf_path is not None else None
        had_pdf = pdf_path is not None
        if pdf_path is not None:
            pngs = _render_pdf_to_pngs(pdf_path, pathlib.Path(tmpd))
            if pngs:
                png_bytes = pngs[0].read_bytes()
                dest = (pathlib.Path(output_path).expanduser() if output_path
                        else pathlib.Path(tempfile.mkstemp(
                            prefix=f"slide_{sn}_", suffix=".png")[1]))
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(png_bytes)
                png_local = str(dest)
                # Also push the PNG to the SAME blob path + slide field the
                # full export uses, so the dashboard's slide preview updates
                # live (a single-slide refresh) instead of needing a full
                # export. Keyed by slide_id (not slide_number) so reorder /
                # renumber never makes two slides share one preview blob.
                png_blob = state.project_path(
                    "papers", slug, "decks", deck_id, "exports",
                    f"{slide_id}.png",
                )
                state.backend.put_blob(png_blob, png_bytes)
                state.backend.update_doc(
                    _decks._slide_path(state, slug, deck_id, slide_id),
                    {"preview_png_blob_path": png_blob,
                     "preview_png_at": now_iso()},
                )

    return {
        "slide_id": slide_id,
        "slide_number": sn,
        "mode": mode,
        "code_errors": code_errors,
        "overlap_warnings": overlap_warnings,
        "bounds_warnings": bounds_warnings,
        "image_placement_warnings": image_placement_warnings,
        "font_warnings": _font_warnings(fonts),
        "placeholder_warnings": _scan_deck_placeholders(prs),
        # The box scan, plus what was measured in the rendering — on the same
        # list, so a gate that counts `blocking` counts both.
        "layout_warnings": _with_rendered(_scan_deck_layout(prs, int(sh)), rendered),
        "rendered_check": rendered_check(rendered, pdf=had_pdf),
        "preview_png_local_path": png_local,
        "preview_png_blob_path": png_blob,
        "pdf_skipped": png_local is None,
        # WHY there is no PNG, when there is none — name the missing piece and
        # the install command, so "the preview does not render" becomes a
        # one-line fix instead of a report.
        "render_missing": (_req := render_requirements())["missing"] if png_local is None else [],
        "pdf_skipped_reason": _render_skip_reason(_req, _LAST_SOFFICE_ERROR[0]) if png_local is None else None,
    }


# ─── deck-wide contact sheet ─────────────────────────────────────────────────
# A faults sheet, not a pretty one: `preview_slide` shows one slide, and the
# faults it cannot show are the ones that only exist ACROSS slides — an accent
# used on every slide so it marks nothing, chrome that thins out after slide 8,
# the same element drawn two different ways. Those are invisible one slide at a
# time, which is how todo 009/011 kept finding them late.
_SHEET_TILE_W = 480
_SHEET_GAP = 12
_SHEET_CAPTION_H = 30
_SHEET_BORDER = 3
_SHEET_PAD = 16
# Border per tile state. The caption says the same thing in words, because the
# agent reads the caption and the colour is for the human looking over its
# shoulder.
_SHEET_EDGE = {"ok": "#CFCFCF", "stale": "#D98200", "missing": "#C62828"}


def _sheet_tile_state(slide: dict, has_png: bool) -> tuple[str, str | None]:
    """One tile's state — "ok" / "stale" / "missing" — and why, in words.

    A sheet of stale PNGs read as current is worse than no sheet: the agent
    scores a deck it is not looking at. So currency is PROVEN per tile
    (`preview_png_at` after the slide's own `updated_at`) and anything
    unproven is called stale."""
    if not has_png:
        return "missing", ("no PNG yet — run preview_slide on this slide, or "
                           "export_deck_to_pptx once for the whole deck")
    shot = slide.get("preview_png_at")
    if not shot:
        return "stale", ("the PNG predates per-slide render timestamps, so it "
                         "cannot be shown to match the slide as it stands")
    edited = slide.get("updated_at")
    if edited and edited > shot:
        return "stale", f"edited {edited} after its PNG was rendered {shot}"
    return "ok", None


def _contact_sheet(tiles: list[dict], *, cols: int, tile_w: int) -> bytes:
    """Tile the per-slide PNGs into one image, captioned with slide number
    and tile state. Captions stay ASCII on purpose: a slide title would need
    a CJK face the render host may not have, and a caption of tofu boxes is
    worse than no caption — the slide's own title is inside the tile anyway."""
    from PIL import Image, ImageDraw, ImageFont
    import io

    try:
        font = ImageFont.truetype("DejaVuSans-Bold.ttf", 18)
    except OSError:
        font = ImageFont.load_default()

    cells: list[tuple[Image.Image, dict]] = []
    for t in tiles:
        if t["png"] is None:
            h = max(1, round(tile_w * 9 / 16))
            im = Image.new("RGB", (tile_w, h), "#EFEFEF")
            d = ImageDraw.Draw(im)
            d.text((tile_w // 2, h // 2), "no render", fill="#8A8A8A",
                   font=font, anchor="mm")
        else:
            im = Image.open(io.BytesIO(t["png"])).convert("RGB")
            if im.width != tile_w:
                im = im.resize(
                    (tile_w, max(1, round(im.height * tile_w / im.width))),
                    Image.LANCZOS)
        cells.append((im, t))

    rows = [cells[i:i + cols] for i in range(0, len(cells), cols)]
    row_h = [max(im.height for im, _ in r) + _SHEET_CAPTION_H for r in rows]
    width = _SHEET_PAD * 2 + cols * tile_w + (cols - 1) * _SHEET_GAP
    height = _SHEET_PAD * 2 + sum(row_h) + _SHEET_GAP * (len(rows) - 1)
    sheet = Image.new("RGB", (width, height), "white")
    draw = ImageDraw.Draw(sheet)

    y = _SHEET_PAD
    for r, rh in zip(rows, row_h):
        x = _SHEET_PAD
        for im, t in r:
            sheet.paste(im, (x, y))
            edge = _SHEET_EDGE[t["state"]]
            draw.rectangle([x, y, x + tile_w - 1, y + im.height - 1],
                           outline=edge, width=_SHEET_BORDER)
            caption = str(t["caption"])
            draw.text((x + 2, y + im.height + 6), caption,
                      fill="#1A1A1A" if t["state"] == "ok" else edge, font=font)
            x += tile_w + _SHEET_GAP
        y += rh + _SHEET_GAP

    out = io.BytesIO()
    sheet.save(out, format="PNG")
    return out.getvalue()


def preview_deck_sheet(
    state: State,
    slug: str,
    deck_id: str,
    *,
    output_path: str | None = None,
    cols: int = 4,
) -> dict:
    """The whole deck on ONE sheet, built from the per-slide PNGs that
    `preview_slide` and `export_deck_to_pptx` have already rendered — Read the
    returned PNG and the cross-slide faults are in one glance.

    This renders nothing itself (no LibreOffice pass), so it is cheap and it is
    only as current as the last render. Every tile is captioned with its slide
    number and, when its PNG cannot be shown to match the slide as it stands,
    the word STALE — refresh those with `preview_slide`, or run
    `export_deck_to_pptx` once, before scoring the deck off this sheet.

    Use it for what a single slide cannot show: one accent doing every job,
    chrome that fades out down the deck, two slides drawing the same thing
    differently, a density cliff in the back half.
    """
    deck = _decks.get_deck(state, slug, deck_id)
    slides = _decks.list_slides(state, slug, deck_id)
    if not slides:
        raise NotFound(f"deck {deck_id!r} has no slides to sheet")
    cols = max(1, min(int(cols or 4), 8))

    tiles: list[dict] = []
    report: list[dict] = []
    for s in slides:
        blob = s.get("preview_png_blob_path")
        data = state.backend.get_blob(blob) if blob else None
        st, why = _sheet_tile_state(s, data is not None)
        n = s.get("slide_number")
        tiles.append({
            "png": data,
            "state": st,
            "caption": f"{n}" if st == "ok" else f"{n}  {st.upper()}",
        })
        report.append({"slide_number": n, "slide_id": s.get("id"),
                       "title": s.get("title"), "state": st, "why": why})

    sheet = _contact_sheet(tiles, cols=cols, tile_w=_SHEET_TILE_W)
    dest = (pathlib.Path(output_path).expanduser() if output_path
            else pathlib.Path(tempfile.mkstemp(
                prefix=f"deck_sheet_{deck_id}_", suffix=".png")[1]))
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(sheet)

    stale = [r["slide_number"] for r in report if r["state"] == "stale"]
    missing = [r["slide_number"] for r in report if r["state"] == "missing"]
    return {
        "deck_id": deck_id,
        "deck_title": deck.get("title"),
        "slide_count": len(slides),
        "cols": cols,
        "sheet_png_local_path": str(dest),
        "slides": report,
        "stale_slides": stale,
        "missing_renders": missing,
        # Said once, here, so the caller does not have to work out what a
        # sheet with 4 stale tiles is worth.
        "current": not stale and not missing,
    }


def _strip_slide_number_placeholders(prs) -> int:
    """Remove the template's slide-number (`sldNum`) placeholders from the
    master, layouts, and slides.

    The default python-pptx template ships a `sldNum` placeholder on every
    layout + the master. PowerPoint auto-renders it, which collides with the
    "N / total" that `h.deck_chrome` draws — two page numbers overlapping at the
    bottom-right (DECK-1). LibreOffice ignores the placeholder, so it never
    showed in the PNG/PDF preview. Since the deck draws its own number, drop the
    template one. Returns how many were removed."""
    try:
        from pptx.enum.shapes import PP_PLACEHOLDER
    except ImportError:
        return 0
    parts = []
    for master in prs.slide_masters:
        parts.append(master)
        parts.extend(master.slide_layouts)
    parts.extend(prs.slides)
    removed = 0
    for part in parts:
        try:
            phs = list(part.placeholders)
        except Exception:
            continue
        for ph in phs:
            try:
                is_num = ph.placeholder_format.type == PP_PLACEHOLDER.SLIDE_NUMBER
            except Exception:
                is_num = False
            if is_num:
                el = ph._element
                el.getparent().remove(el)
                removed += 1
    return removed


def export_deck_to_pptx(
    state: State,
    slug: str,
    deck_id: str,
    *,
    output_path: str,
    skip_pdf: bool = False,
    skip_png: bool = False,
    only_slides: list[int] | None = None,
) -> dict:
    """Build a .pptx — and, when LibreOffice is available, a sibling .pdf.

    Iteration speed flags (a full export re-renders every slide → tens of
    seconds to minutes on a big deck):
      - skip_pdf=True  — skip the LibreOffice PPTX→PDF pass entirely (the
        dominant cost). Returns the .pptx only; no PDF and no PNGs. Use when
        you just want the file (e.g. final review in PowerPoint).
      - skip_png=True  — make the PDF but skip the per-slide PNG render.
      - only_slides=[N,…] — render PNGs for just these slide numbers (the PDF
        still covers the whole deck). Pair with the per-slide preview loop.
    For tight single-slide iteration prefer `preview_slide` (one slide only).

    Per slide render_mode:
      - image slides (paper-figure / ai-image / code-shape) embed the
        rendered PNG, aspect-fitted and centered.
      - `hybrid` slides get a themed title frame plus each region placed
        as its own picture at its x/y/w/h box.
      - `text` slides — and any slide still missing a render — become
        NATIVE editable text (title + bullets) themed from the deck
        concept's palette.
    The slide size follows the deck's `aspect_ratio`.
    """
    try:
        from pptx import Presentation                       # type: ignore
        from pptx.util import Inches, Pt                    # type: ignore
        from pptx.enum.shapes import MSO_SHAPE              # type: ignore
        from pptx.enum.text import PP_ALIGN, MSO_ANCHOR    # type: ignore
        from pptx.oxml.ns import qn                         # type: ignore
    except ImportError as e:
        raise RuntimeError(
            "python-pptx not installed — reinstall the package: "
            "pip install -e ~/co-scientist-mcp-public/apps/local-mcp"
        ) from e

    deck = _decks.get_deck(state, slug, deck_id)
    slides = _decks.list_slides(state, slug, deck_id)
    if not slides:
        raise ValueError(f"deck {deck_id!r} has no slides")

    aspect = deck.get("aspect_ratio") or "16:9"
    w_in, h_in = _ASPECT_TO_SIZE.get(aspect, _ASPECT_TO_SIZE["16:9"])
    colors = _theme_colors(deck.get("concept"))
    # Guarantee the body text is legible even if the concept's palette
    # pairs low-contrast colors.
    fg_hex = _ensure_contrast(colors["foreground"], colors["background"])
    accent = _hex_to_rgb(colors["accent"], "#2E7D32")
    fg = _hex_to_rgb(fg_hex, "#1A1A1A")
    bg = _hex_to_rgb(colors["background"], "#FFFFFF")
    fonts = _theme_fonts(deck.get("concept"))
    type_scale = _theme_type_scale(deck.get("concept"))
    motif = _theme_motif(deck.get("concept"))

    prs = Presentation()
    sw, sh = Inches(w_in), Inches(h_in)
    prs.slide_width, prs.slide_height = sw, sh
    # python-pptx's default template tags <p:sldSz> with type="screen4x3";
    # resizing only updates cx/cy and leaves that stale type behind. PowerPoint
    # and LibreOffice ignore it, but Keynote reads `type` and refuses to import
    # the file (16:9 dims vs 4:3 tag). Drop the attribute so it loads everywhere.
    _sldSz = prs._element.find(qn("p:sldSz"))
    if _sldSz is not None and _sldSz.get("type") is not None:
        del _sldSz.attrib["type"]
    blank_layout = prs.slide_layouts[6]

    missing_renders: list[int] = []
    code_errors: list[dict] = []
    overlap_warnings: list[dict] = []
    bounds_warnings: list[dict] = []
    image_placement_warnings: list[dict] = []
    image_slides = 0
    text_slides = 0
    hybrid_slides = 0
    code_slides = 0
    with tempfile.TemporaryDirectory() as tmpd:
        for s in slides:
            slide = prs.slides.add_slide(blank_layout)
            mode = _resolve_mode(s)
            if mode == "code":
                # Agent-authored python-pptx snippet builds the slide
                # natively (docs/todo/002). On exec failure we degrade
                # to plain text so the deck still exports — the error
                # surfaces in `code_errors[]` of the result.
                err, overlaps, offslide, unplaced = _add_code_slide(
                    slide, s, state, slug, tmpd, sw=sw, sh=sh,
                    accent=accent, fg=fg, bg=bg, fonts=fonts,
                    palette_full=colors,
                    Inches=Inches, Pt=Pt, MSO_SHAPE=MSO_SHAPE,
                    type_scale=type_scale, slide_count=len(slides), motif=motif,
                )
                if unplaced:
                    image_placement_warnings.append({
                        "slide_number": s.get("slide_number"),
                        "slide_id": s.get("id"),
                        "regions": unplaced,
                    })
                if overlaps:
                    overlap_warnings.append({
                        "slide_number": s.get("slide_number"),
                        "slide_id": s.get("id"),
                        "pairs": overlaps,
                    })
                if offslide:
                    bounds_warnings.append({
                        "slide_number": s.get("slide_number"),
                        "slide_id": s.get("id"),
                        "shapes": offslide,
                    })
                if err is None:
                    code_slides += 1
                else:
                    code_errors.append({
                        "slide_number": s.get("slide_number"),
                        "slide_id": s.get("id"),
                        "error": err,
                    })
                    # Wipe the (possibly partial) slide and rebuild as text.
                    # python-pptx doesn't expose a clean remove-slide API
                    # without rewriting the XML, so we re-add as a fresh
                    # slide at the end of the deck order. Simpler: just
                    # populate the existing slide via _add_text_slide;
                    # any partial shapes from the failed exec will still
                    # be there, but they don't crash the export.
                    _add_text_slide(
                        slide, s, sw=sw, sh=sh,
                        accent=accent, fg=fg, bg=bg, fonts=fonts,
                        Inches=Inches, Pt=Pt, MSO_SHAPE=MSO_SHAPE,
                        type_scale=type_scale,
                    )
                    text_slides += 1
            elif mode == "hybrid":
                n_missing = _add_hybrid_slide(
                    slide, s, state, tmpd, sw=sw, sh=sh,
                    accent=accent, fg=fg, bg=bg, fonts=fonts,
                    Inches=Inches, Pt=Pt, MSO_SHAPE=MSO_SHAPE,
                    type_scale=type_scale,
                )
                hybrid_slides += 1
                if n_missing:
                    missing_renders.append(s.get("slide_number") or 0)
            else:
                blob = (
                    state.backend.get_blob(s["image_blob_path"])
                    if s.get("image_blob_path") else None
                )
                if blob:
                    tmp = pathlib.Path(tmpd) / f"slide_{s['id']}.png"
                    tmp.write_bytes(blob)
                    # Full-bleed single image — always contain (a bare
                    # figure must never be cropped to fill the slide).
                    _place_picture(slide, str(tmp),
                                   left=0, top=0, box_w=sw, box_h=sh)
                    image_slides += 1
                elif (s.get("role") or "") == "title":
                    # Cover slide — centered hero layout, not the
                    # top-anchored content frame.
                    _add_title_slide(
                        slide, s, sw=sw, sh=sh, accent=accent, fg=fg, bg=bg,
                        fonts=fonts, Inches=Inches, Pt=Pt, MSO_SHAPE=MSO_SHAPE,
                        PP_ALIGN=PP_ALIGN, MSO_ANCHOR=MSO_ANCHOR,
                        type_scale=type_scale,
                    )
                    text_slides += 1
                    if mode != "text":
                        missing_renders.append(s.get("slide_number") or 0)
                else:
                    # Native editable text slide — a `text` slide by design,
                    # or a not-yet-rendered slide degraded gracefully.
                    _add_text_slide(
                        slide, s, sw=sw, sh=sh, accent=accent, fg=fg, bg=bg,
                        fonts=fonts, Inches=Inches, Pt=Pt, MSO_SHAPE=MSO_SHAPE,
                        type_scale=type_scale,
                    )
                    text_slides += 1
                    if mode != "text":
                        missing_renders.append(s.get("slide_number") or 0)
            if s.get("notes"):
                slide.notes_slide.notes_text_frame.text = s["notes"]

    # Keynote rejects a presentation that carries a notesMaster relationship
    # (python-pptx adds one the moment any slide gets speaker notes) but no
    # <p:notesMasterIdLst> registering it. PowerPoint/LibreOffice tolerate the
    # dangling relationship; Keynote refuses the whole file. Register it so the
    # deck opens everywhere. Must run AFTER the slide loop — the notesMaster
    # rel only exists once a slide's notes_slide has been touched.
    _NOTES_MASTER_RT = (
        "http://schemas.openxmlformats.org/officeDocument/2006/"
        "relationships/notesMaster"
    )
    _pres_el = prs._element
    if _pres_el.find(qn("p:notesMasterIdLst")) is None:
        _notes_rid = next(
            (rel.rId for rel in prs.part.rels.values()
             if rel.reltype == _NOTES_MASTER_RT),
            None,
        )
        if _notes_rid is not None:
            _lst = _pres_el.makeelement(qn("p:notesMasterIdLst"), {})
            _lst.append(_pres_el.makeelement(
                qn("p:notesMasterId"), {qn("r:id"): _notes_rid}))
            # Schema order: notesMasterIdLst follows sldMasterIdLst and
            # precedes sldIdLst.
            _sld_id_lst = _pres_el.find(qn("p:sldIdLst"))
            if _sld_id_lst is not None:
                _sld_id_lst.addprevious(_lst)
            else:
                _pres_el.append(_lst)

    # Drop the template's sldNum placeholders so PowerPoint doesn't render a
    # second page number over deck_chrome's "N / total" (DECK-1).
    _strip_slide_number_placeholders(prs)

    out = pathlib.Path(output_path).expanduser()
    out.parent.mkdir(parents=True, exist_ok=True)
    prs.save(str(out))
    # skip_pdf skips the (dominant) LibreOffice pass — and therefore the PNGs.
    pdf_path = None if skip_pdf else _pdf_via_soffice(out)
    rendered = _rendered_text_crossings(prs, pdf_path) if pdf_path is not None else None

    # Upload + index each artifact so the dashboard's Presentation tab
    # lists them.
    now = now_iso()

    def _publish(path: pathlib.Path, fmt: str) -> str:
        blob_path = state.project_path(
            "papers", slug, "decks", deck_id, "exports", path.name,
        )
        data = path.read_bytes()
        state.backend.put_blob(blob_path, data)
        state.backend.set_doc(blob_path, {
            "filename": path.name,
            "format": fmt,
            "blob_path": blob_path,
            "size_bytes": len(data),
            "slide_count": len(slides),
            "missing_renders": missing_renders,
            "created_at": now,
        })
        return blob_path

    pptx_blob = _publish(out, "pptx")
    pdf_blob = _publish(pdf_path, "pdf") if pdf_path else None

    # Per-slide PNGs for the agent's vision critique loop (todo 004 §A).
    # Needs the PDF as source; skipped silently when soffice/PyMuPDF
    # missing — same posture as the PDF itself.
    slide_pngs: list[dict] = []
    if pdf_path is not None and not skip_png:
        pngs = _render_pdf_to_pngs(pdf_path, out.parent)
        # Index slides by slide_number for stamping the per-slide
        # preview_png_blob_path back on each slide doc (todo 022 —
        # lets the web dashboard show the actual exported rendering
        # in its slide carousel instead of the CSS-synth fallback).
        slides_by_number = {
            (s.get("slide_number") or 0): s for s in slides
        }
        now_iso_str = now_iso()
        only = set(only_slides) if only_slides else None
        for i, p in enumerate(pngs, start=1):
            if only is not None and i not in only:
                continue  # only_slides → render PNGs for just those slides
            target = slides_by_number.get(i)
            # Key the blob by slide_id (stable across renumber/reorder), not by
            # the PDF page name (slide_number-based) — else a later reorder makes
            # two slides point at the same preview PNG. Fall back to page name
            # only if we can't map the page back to a slide.
            blob_name = (
                f"{target['id']}.png" if target and target.get("id") else p.name
            )
            blob_path = state.project_path(
                "papers", slug, "decks", deck_id, "exports", blob_name,
            )
            state.backend.put_blob(blob_path, p.read_bytes())
            slide_pngs.append({
                "slide_number": i,
                "local_path": str(p),
                "blob_path": blob_path,
            })
            if target and target.get("id"):
                state.backend.update_doc(
                    _decks._slide_path(state, slug, deck_id, target["id"]),
                    {
                        "preview_png_blob_path": blob_path,
                        "preview_png_at": now_iso_str,
                    },
                )

    return {
        "deck_id": deck_id,
        "deck_title": deck.get("title"),
        "aspect_ratio": aspect,
        "slide_count": len(slides),
        "image_slides": image_slides,
        "text_slides": text_slides,
        "hybrid_slides": hybrid_slides,
        "code_slides": code_slides,
        "missing_renders": missing_renders,
        "code_errors": code_errors,
        "overlap_warnings": overlap_warnings,
        "bounds_warnings": bounds_warnings,
        "image_placement_warnings": image_placement_warnings,
        "font_warnings": _font_warnings(fonts),
        "placeholder_warnings": _scan_deck_placeholders(prs),
        "layout_warnings": _with_rendered(_scan_deck_layout(prs, int(sh)), rendered),
        "rendered_check": rendered_check(rendered, pdf=pdf_path is not None),
        "local_path": str(out),
        "blob_path": pptx_blob,
        "pdf_local_path": str(pdf_path) if pdf_path else None,
        "pdf_blob_path": pdf_blob,
        "pdf_skipped": pdf_path is None,
        "size_bytes": os.path.getsize(out),
        "slide_pngs": slide_pngs,
        "slide_pngs_skipped": pdf_path is None or not slide_pngs,
        "render_missing": (_req := render_requirements())["missing"] if (pdf_path is None or not slide_pngs) else [],
        "pdf_skipped_reason": _render_skip_reason(_req, _LAST_SOFFICE_ERROR[0]) if (pdf_path is None or not slide_pngs) else None,
    }
