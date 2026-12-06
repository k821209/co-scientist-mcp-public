"""What a letter puts in quotation marks is in the manuscript.

A response letter says "we now write: "…"" and the reviewer goes looking for
that sentence. The letter is written while the manuscript is still being
revised, so the sentence it quotes is often edited once more afterwards, and
nothing compared the two: the letter then promises wording the reviewer cannot
find. (The check is nature-skills' QUOTE_NOT_IN_MANUSCRIPT — github.com/
Yuan1z0825/nature-skills, Apache-2.0, read 2026-12-06 — written again for
sections instead of LaTeX macros.)

Each quotation long enough to place is looked for in four kinds of text, in
this order, and the reply says which held it:

  manuscript — section text (headings included), the title and abstract, and
               the captions and legends of figures and tables
  reviewer   — a reviewer's registered comment, or an italic line of the
               letter itself (by convention the reviewer's verbatim words)
  previous   — wording a resolved comment replaced: what the reviewer read

The left side of `"old wording" → "new wording"` is the opposite claim — that
the manuscript no longer says it — so it is looked for and reported when it is
STILL there.

One found in none of them is a finding. `differs` names the closest passage
and the words on each side that the other lacks, so nobody diffs two sentences
by eye; `nowhere` offers no neighbour, because a far one would be a false lead.

What it does not do, and says: a quotation shorter than four words is a term
being named, not a sentence that can be placed — counted, not judged. The file
that was submitted is not read. And the letters on this account are each a
paper of their own beside the manuscript, so the manuscript is named by the
caller: it is never guessed from a slug.
"""
from __future__ import annotations

import re
from difflib import SequenceMatcher

from ..state import State
from . import doc_profile as _doc_profile
from . import manuscript_lint as _manuscript_lint

# Opening and closing marks. A straight `"` opens and closes itself, so a
# paragraph's straight marks are paired in order.
_PAIRS = (("“", "”"), ("「", "」"), ("『", "』"), ('"', '"'))
_MIN_WORDS = 4          # fewer is a term in quotation marks
_MIN_CHARS = 25         # …unless the language does not put spaces between words
_NEAR = 0.6             # words in common, over the longer of quotation and passage: "the same sentence, changed"
_PLACEHOLDER = "rebuttal missing"

_ARROW_NEXT = re.compile(r"\s*(?:→|⇒|->|=>)\s*[\"“「『]")   # …" → "the wording that replaced it
_ELLIPSIS = re.compile(r"\[\s*(?:…|\.{3})\s*\]|…|\.{3}")
_EDGE = " .,;:!?()[]\"'"


def _words(text: str) -> list[str]:
    """Words as they are compared: "markers." at a sentence's end and "markers"
    inside a quotation are one word."""
    return [w for w in (x.strip(_EDGE) for x in normalise(text).split()) if w]


def _is_reviewer_line(line: str) -> bool:
    """A line that is mostly an italic quotation — by the letter's convention
    the reviewer's own words. One definition with the lint, which exempts the
    same lines from the prose checks."""
    return _manuscript_lint._is_quoted_source(line)


def _item(token: str, number: str) -> str:
    n = int(number)
    kind = "figure" if token == "fig" else "table"
    return f"supplementary {kind} {n - 100}" if n > 100 else f"{kind} {n}"


def normalise(text: str) -> str:
    """Text as a reader compares it: no markup, one kind of dash and quotation
    mark, citations gone, a figure token as the words it prints as."""
    t = text or ""
    t = re.sub(r"\{(fig|tab):(\d+)\}", lambda m: _item(m.group(1), m.group(2)), t)
    t = re.sub(r"\{(?:doi|cite|ref):[^}]*\}", " ", t)
    # A tag, not a comparison: "insert size < 1,000 bp … (> 800 allele types)"
    # read as one tag swallowed the two sentences between the signs. A line
    # break in a table cell parts two words; CO<sub>2</sub> is one.
    t = re.sub(r"<br\s*/?>", " ", t, flags=re.I)
    t = re.sub(r"</?[A-Za-z][^<>\n]{0,80}>", "", t)
    t = re.sub(r"[*_`~]", "", t)
    t = t.translate(str.maketrans({"“": '"', "”": '"', "‘": "'", "’": "'", "–": "-", "—": "-", "‑": "-",
                                   " ": " ", "「": '"', "」": '"', "『": '"', "』": '"'}))
    t = re.sub(r"\s*-\s*", "-", t)                                # "a - b", "a—b" and "a-b" are one
    t = re.sub(r"\s+([,.;:)])", r"\1", t)
    t = re.sub(r"\s+", " ", t)
    return t.strip().lower()


def _strip_code(body: str) -> str:
    return re.sub(r"`[^`\n]*`", " ", re.sub(r"```.*?```", " ", body or "", flags=re.S))


def _quotations(body: str) -> tuple[list[tuple[str, bool]], list[str], int]:
    """((quotation of ours, is it wording the letter says was replaced), the
    reviewer's lines, how many quotations sit inside those lines) of one
    letter section.

    A quotation inside a reviewer's line is theirs — of the version they read,
    in their words — and is not examined; it is counted, because an italic line
    is only a convention (/response-letter sets the reviewer's point in italics
    and quotes manuscript text) and a manuscript sentence the author set in
    italics would be passed over the same way."""
    ours: list[tuple[str, bool]] = []
    theirs: list[str] = []
    patterns = [(re.compile(re.escape(a) + r"([^" + re.escape(a + b) + r"]{2,1500})" + re.escape(b)))
                for a, b in _PAIRS]
    for para in re.split(r"\n\s*\n", _strip_code(body)):
        kept = []
        for line in para.splitlines():
            if _is_reviewer_line(line):
                theirs.append(line)
            else:
                kept.append(line.strip().lstrip(">").strip())
        text = " ".join(kept)
        for pattern in patterns:
            ours.extend((m.group(1), bool(_ARROW_NEXT.match(text, m.end())))
                        for m in pattern.finditer(text))
    inside = sum(len(pattern.findall(line)) for line in theirs for pattern in patterns)
    return ours, theirs, inside


def _too_short(quote: str) -> bool:
    return len(quote.split()) < _MIN_WORDS and len(quote.strip()) < _MIN_CHARS


def _parts(quote: str) -> list[str]:
    """The pieces of a quotation an ellipsis joins, each as it is compared."""
    return [p for p in (normalise(x).strip(" .,;:") for x in _ELLIPSIS.split(quote)) if p]


def _holds(haystack: str, parts: list[str]) -> bool:
    at = 0
    for part in parts:
        found = haystack.find(part, at)
        if found < 0:
            return False
        at = found + len(part)
    return True


def _units(texts: list[dict]) -> list[tuple[str, str]]:
    """(where, a sentence or heading as written) — and each pair of neighbours,
    for a quotation that runs across a full stop."""
    out: list[tuple[str, str]] = []
    for unit in texts:
        # A heading is a passage of its own, with or without a blank line under it.
        text = re.sub(r"(?m)^(\s{0,3}#{1,6}\s[^\n]*)$", r"\n\1\n", unit.get("text") or "")
        for block in re.split(r"\n\s*\n", text):
            flat = " ".join(block.split())
            if not flat:
                continue
            sentences = [s for s in re.split(r"(?<=[.!?])\s+", flat) if s.strip()]
            out.extend((unit["where"], s) for s in sentences)
            out.extend((unit["where"], a + " " + b) for a, b in zip(sentences, sentences[1:]))
    return out


def _closest(quote: str, units: list[tuple[str, str]]) -> dict | None:
    words = _words(_ELLIPSIS.sub(" ", quote))
    if not words:
        return None
    best: tuple[float, str, str, list[str]] | None = None
    for where, raw in units:
        theirs = _words(raw)
        known = set(theirs)
        if sum(w in known for w in words) < _NEAR * len(words):     # speed only: it could not reach _NEAR
            continue
        blocks = [b for b in SequenceMatcher(None, words, theirs, autojunk=False).get_matching_blocks() if b.size]
        if not blocks:
            continue
        # The part of the passage the quotation runs over, so what the
        # manuscript "has" is not the rest of a long sentence — widened by the
        # quotation's own unmatched first and last words, or a changed first
        # word would show on the letter's side only.
        first, last = blocks[0], blocks[-1]
        lo = max(0, first.b - first.a)
        hi = min(len(theirs), last.b + last.size + len(words) - (last.a + last.size))
        # Shared words over the longer of the two: a passage that holds every
        # word of the quotation scattered through forty others is not it.
        share = sum(b.size for b in blocks) / max(len(words), hi - lo)
        if best is None or share > best[0]:        # the first of equals: a sentence before the pair it is in
            best = (share, where, raw, theirs[lo:hi])
    if best is None or best[0] < _NEAR:
        return None
    share, where, raw, span = best
    mine: list[str] = []
    yours: list[str] = []
    for tag, i1, i2, j1, j2 in SequenceMatcher(None, words, span, autojunk=False).get_opcodes():
        if tag != "equal":
            mine.extend(words[i1:i2])
            yours.extend(span[j1:j2])
    return {"where": where, "text": raw, "share": round(share, 2), "letter_has": mine, "manuscript_has": yours}


def quote_findings(letter: list[dict], manuscript: list[dict], *,
                   reviewer: list[str] | tuple[str, ...] = (),
                   previous: list[str] | tuple[str, ...] = ()) -> dict:
    """Place every quotation of `letter` ([{key, title, body}]) in `manuscript`
    ([{where, text}]), the reviewers' words or the wording that was replaced."""
    letter_words = sum(len((s.get("body") or "").split()) for s in letter)
    ms_units = [u for u in manuscript if (u.get("text") or "").strip()]
    out: dict = {"found": {"manuscript": 0, "reviewer": 0, "previous": 0}, "not_found": [],
                 "replaced": {"gone": 0, "still_there": []},
                 "placeholders": [], "skipped_short": 0, "skipped_in_reviewer_lines": 0, "not_assessed": [],
                 "examined": {"quotes": 0, "letter_words": letter_words, "manuscript_units": len(ms_units)}}
    if not letter_words:
        out["not_assessed"].append("the letter has no text — there was nothing to compare")
    if not ms_units:
        out["not_assessed"].append(
            "the manuscript has no text — the letter's quotations were NOT looked for, "
            "which is not the same as finding them")
    for sec in letter:
        for line in (sec.get("body") or "").splitlines():
            if _PLACEHOLDER in line:
                out["placeholders"].append({"section": sec.get("key", ""), "line": line.strip()})
    if out["not_assessed"]:
        out["summary"] = {"differs": 0, "nowhere": 0, "still_there": 0,
                          "placeholders": len(out["placeholders"]),
                          "total": len(out["placeholders"]), "clean": None}
        return out

    theirs_all: list[str] = list(reviewer)
    asked: dict[str, dict] = {}                      # normalised quotation -> finding in the making
    for sec in letter:
        ours, theirs, inside = _quotations(sec.get("body") or "")
        theirs_all.extend(theirs)
        out["skipped_in_reviewer_lines"] += inside
        for quote, replaced in ours:
            if _too_short(quote):
                out["skipped_short"] += 1
                continue
            key = (normalise(quote), replaced)
            if key in asked:
                asked[key]["times"] += 1
                continue
            asked[key] = {"quote": " ".join(quote.split()), "section": sec.get("key", ""), "times": 1,
                          "replaced": replaced}

    haystacks = (("manuscript", [normalise(u["text"]) for u in ms_units]),
                 ("reviewer", [normalise(t) for t in theirs_all]),
                 ("previous", [normalise(t) for t in previous]))
    sentence_units = _units(ms_units)
    out["examined"]["quotes"] = len(asked)
    for row in asked.values():
        parts = _parts(row["quote"])
        if row.pop("replaced"):
            where = sorted({u["where"] for u in ms_units if _holds(normalise(u["text"]), parts)})
            if where:
                out["replaced"]["still_there"].append({**row, "where": where})
            else:
                out["replaced"]["gone"] += 1
            continue
        source = next((name for name, texts in haystacks if any(_holds(t, parts) for t in texts)), None)
        if source:
            out["found"][source] += 1
            continue
        near = _closest(row["quote"], sentence_units)
        out["not_found"].append({**row, "kind": "differs" if near else "nowhere", "closest": near})
    if out["skipped_in_reviewer_lines"]:
        out["not_assessed"].append(
            f"{out['skipped_in_reviewer_lines']} quotation(s) sit inside an italic line of the letter and were "
            "taken as the reviewer's words, not examined — a manuscript sentence set in italics would be among them")
    counts = {"differs": sum(f["kind"] == "differs" for f in out["not_found"]),
              "nowhere": sum(f["kind"] == "nowhere" for f in out["not_found"]),
              "still_there": len(out["replaced"]["still_there"]),
              "placeholders": len(out["placeholders"])}
    total = sum(counts.values())
    out["summary"] = {**counts, "total": total, "clean": total == 0}
    return out


# ------------------------------------------------------------------ the tool

def _manuscript_units(bundle: dict, sections: list[dict], figures: list[dict], tables: list[dict]) -> tuple[list[dict], list[str]]:
    paper = bundle.get("paper") or {}
    units = [{"where": sec.get("key", ""), "text": "\n\n".join(
        x for x in (f"# {sec.get('title')}" if sec.get("title") else "", sec.get("body") or "") if x)}
        for sec in sections if (sec.get("body") or "").strip()]
    also: list[str] = []
    for name in ("title", "abstract"):
        if str(paper.get(name) or "").strip():
            units.append({"where": f"the paper's {name}", "text": str(paper[name])})
            also.append(f"the paper's {name}")
    for kind, rows, number in (("figure", figures, "figure_number"), ("table", tables, "table_number")):
        read = 0
        for row in rows:
            text = "\n\n".join(str(row.get(f) or "") for f in ("title", "caption", "legend") if row.get(f))
            if kind == "table" and row.get("content"):
                text += "\n\n" + str(row["content"])
            if text.strip():
                units.append({"where": f"{kind} {row.get(number)}", "text": text})
                read += 1
        if read:
            also.append(f"{read} {kind}(s): title, caption, legend" + (", cells" if kind == "table" else ""))
    return units, also


def check_letter_quotes(state: State, slug: str, manuscript_slug: str | None = None) -> dict:
    from . import figures as _figures
    from . import papers as _papers
    from . import reviews as _reviews
    from . import tables as _tables

    bundle = _papers.get_paper_state(state, slug)
    paper = bundle.get("paper") or {}
    letter = [s for s in bundle["sections"] if _doc_profile.is_correspondence(s.get("key", ""), paper)]
    beside = [s for s in bundle["sections"] if not _doc_profile.is_correspondence(s.get("key", ""), paper)]
    head = {"letter": {"slug": slug, "sections": [s.get("key", "") for s in letter]}}
    if not letter:
        return {**head, "manuscript": None, "not_found": [], "placeholders": [],
                "not_assessed": [f"no letter in {slug!r}: none of its sections is a response or cover letter "
                                 "(a section keyed `response_letter`, or a report whose title says so)"],
                "summary": {"total": 0, "clean": None}}

    ms_slug = manuscript_slug or slug
    if manuscript_slug and manuscript_slug != slug:
        ms_bundle = _papers.get_paper_state(state, manuscript_slug)
        # A letter kept inside the manuscript's own paper is not evidence for another letter.
        ms_sections = [sec for sec in ms_bundle["sections"]
                       if not _doc_profile.is_correspondence(sec.get("key", ""), ms_bundle.get("paper") or {})]
    else:
        ms_bundle, ms_sections = bundle, beside
        if not any((s.get("body") or "").strip() for s in beside):
            others = sorted(p.get("slug", "") for p in _papers.list_papers(state)
                            if p.get("slug") != slug and _doc_profile.paper_kind(p) == _doc_profile.MANUSCRIPT)
            return {**head, "manuscript": None, "not_found": [], "placeholders": [],
                    "not_assessed": [
                        f"{slug!r} is a letter with no manuscript sections beside it, so its quotations were "
                        "NOT compared with anything — pass manuscript_slug= (it is not guessed from the name). "
                        + ("Papers in this project: " + ", ".join(others) if others
                           else "This project has no other paper")],
                    "summary": {"total": 0, "clean": None}}

    units, also = _manuscript_units(ms_bundle, ms_sections,
                                    _figures.list_figures(state, ms_slug, supplementary=None),
                                    _tables.list_tables(state, ms_slug, supplementary=None))
    # Reviewer comments and replaced wording may be filed on either paper.
    rows = _reviews.list_reviews(state, slug)
    if ms_slug != slug:
        rows = rows + _reviews.list_reviews(state, ms_slug)
    reviewer = [str(r.get("comment") or "") for r in rows if r.get("source") == "reviewer"]
    previous = [str(r.get("original_anchor_text")) for r in rows if r.get("original_anchor_text")]
    out = quote_findings(letter, units, reviewer=reviewer, previous=previous)
    out["not_assessed"].append(
        "the file that was submitted is not read: a quotation of wording as it was sent is found only "
        "when a resolved comment kept it"
        + ("" if reviewer else "; no reviewer comment is registered on these papers, so the reviewers' words "
                               "are known only from the letter's own italic lines"))
    return {**head,
            "manuscript": {"slug": ms_slug, "sections": [s.get("key", "") for s in ms_sections
                                                         if (s.get("body") or "").strip()],
                           "also_read": also},
            **out}
