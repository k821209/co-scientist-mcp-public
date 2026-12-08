---
name: prose-review
description: Read a written manuscript as the journal's copy-editor — or a report, proposal or plan as the office that receives it — and comment, with the replacement sentence, only where the prose is wrong for that reader. Use when the user says "the writing doesn't read like a paper", "문체가 논문 같지 않다", "보고서 문체 봐줘", "인공지능 말투 같다", "check the writing", "does this sound like a journal".
---

# /prose-review

**Triggers:** "the writing doesn't sound like a paper," "문체가 이상하다,"
"이거 논문 문장 맞나," "check the register," "read it as an editor,"
"이 표현 저널에 안 맞는 것 같은데."

Reads a finished draft the way a copy-editor at the journal would, and comments
where the SENTENCE is wrong for the venue. Not what it claims — `/paper-review`
does that.

## Which reader: a journal, or the office a report goes to

`get_paper_state(slug)` says which. A journal manuscript (`doc_type` `paper`)
is read by `journal-copyedit` against §1–§6 below. **Anything else (`proposal`,
`report`, `other`) — a commissioned-work report, a proposal, an operating
plan — is read by
`report-copyedit`, and what to look for is `REPORT-REGISTER.md` in this
directory, not §1–§6.** Read it before the pass.

It used to be the journal reader for everything, and on a report that reads
the wrong way: the conventions it enforces are a journal's, and what a
report's recipient actually strikes — a sentence about what was NOT done, a
metaphor where the form wants the plain statement — is not on its list. A
session then checked its own report by hand, which is the one reading this
skill exists to replace (feedback d0e961588f97).

The non-negotiable rules, the cold subagent, the flow and the budget below are
the same for both.

## What this skill is for, and what it must not become

Every writing rule this checks is already written down in `/paper-writing` §2,
§2a and §2b. **Read those first — they are the specification.** This skill is
the pass that applies them to prose that already exists, because the guidance
only ever ran while drafting, and most text in this system arrives some other
way: imported from a `.docx`, revised against a comment, or written by a session
that never opened the skill.

## Non-negotiable rules

1. **Every finding is a database row** — `add_review(..., source="ai",
   reviewer_name="AI prose editor")`. Markdown-only output does not reach the
   dashboard and `/paper-revision` never sees it.
2. **Every comment carries the REPLACEMENT sentence.** "This is too informal" is
   not actionable; the author now has to invent the fix that you already had in
   mind. Write: `현재: "…" → 제안: "…"`. A comment without a rewrite is not
   worth a round-trip.
3. **Run `lint_manuscript(slug)` FIRST and do not repeat it** (its
   description lists what it reports). Anything it caught is on its own rail; duplicating it means the author reads
   the same complaint twice from two places and starts skipping both.
4. **Comment, never edit.** Prose is the author's. Even an obvious fix goes in
   as a suggestion.
5. **Anchor to a verbatim span from the stored body** — the smallest phrase that
   carries the problem. Copy it out of `get_paper_state`, not from memory: an
   anchor that does not appear character-for-character resolves to nothing and
   the comment lands at the top of the section with no highlight.

## What to look for

### 1. Metaphor imported from another field

The one this exists for. See `/paper-writing` §2a for the list and the
replacements: *orthogonal* for uncorrelated, *buys / pays for / cheap /
expensive* for a trade-off, *surfaces*, *lands*, *knob*, *budget*, *no free
lunch*; in Korean 직교한다, 산다/판다, 값싸다, 표면화된다.

**The test is not a word list — it is whether the word is native to THIS
paper's field, and the paper's own references settle it.** Before flagging a
term, check `list_references(slug)`: `orthogonal` in a machine-learning paper
whose citations use it constantly is ordinary vocabulary and must not be
touched. The same word in a plant-genomics paper is a metaphor the reader has
to decode.

Say what the sentence owes instead: a metaphor names a quality where the
sentence owes a quantity, so the replacement is usually the measurement —
"ran cheaply" → "required 1200 CPU-hours".

### 2. Sentences left behind by a revision

Text that answers a reviewer instead of stating a finding: *"As noted, we now
clarify…"*, *"This has been revised to…"*, *"we have added"*. That is the
response letter's voice. The reader of the published paper never saw the
comment. Flag every one — they are invisible to the author, who remembers the
exchange.

### 2b. Clauses that defend a claim instead of reporting it

Reading instructions ("should not be read as"), limits no reader raised ("This
comparison has two limits"), scope disclaimers ("is not a substitute for"),
advertised honesty ("we should say so"), and assertions of what was NOT done.
The largest class of correction in this project's history — see
`/paper-writing` `REGISTER-LEAKS.md` Leak 1. Delete the clause and ask whether
the claim still stands.

### 2c. A session incident written up as a fact about the field

"any per-cell tokenization of expression is unstable", "most such
architectures suffer information leakage" — sentences of this shape are
literature claims and need a citation. When the only source is something that
happened while the work was being done, it is a result (report it with its
evidence) or it is nothing. The gravest leak in the corpus, because it is a
fabricated claim rather than a style defect.

### 3. Chat and engineering register

*"The point is…"*, *"which is what makes this safe"*, *"that is the whole
feature"*, *"basically"*, *"obviously"*, *"turns out"*. A code comment argues
this way; a manuscript states the finding and its support.

### 4. Register breaks INSIDE a paragraph

One patched sentence in a consistent paragraph — a tense shift, a synonym for a
term already named, a sudden first-person aside. Read paragraphs whole; this is
invisible sentence by sentence, which is why drafting checks miss it.

### 4b. Heavy subjects — the verb arrives too late

A clause whose main verb comes after a dozen or more words ("Structure whose
introns were carried by … the catalogue was built from **is confirmed** …").
`lint_manuscript` flags the worst as `heavy_subject`; what it cannot see is
the cumulative load — a paragraph of eight-word subjects that is tiring
without any one sentence crossing the line. Read `/paper-writing` §2b.7b for
the before/after; flag the paragraph, and give the reordered first sentence.

### 5. Elegant variation

The same thing called three names across a paper — "the model" / "our
framework" / "the pipeline". Name it once and reuse the name. Flag the paper's
worst offender, not every instance.

Start from `lint_manuscript`'s `terminology.candidates` — names that share a
word, counted — and decide for each whether it is one thing or two; the list
cannot. It is not a style point when a number hangs on the name: "신규
18,934개" read as loci or as transcripts while both went by "신규 유전자", and
the transcript count was missing from the report with nothing to show it. When
you settle one, declare it (`set_paper_glossary`) so every later revision is
held to it instead of to your one comment.

### 6. Deictics with no referent, coined terms, deferred facts

`/paper-writing` §2d-quinque, with the before/after pairs. The author always
knows what 그것 refers to, so this survives drafting; the cold reader is the
one who can catch it. `lint_manuscript` reports the decidable cases
(`unnamed_referent`, `deferred_fact`) — do not repeat those. What only you can
see: a demonstrative whose single "candidate" is itself a coined term; a term
that names a measurement (*the interpretability floor*, 팔, 창) standing where
the number should be — test it against `list_references(slug)` the way §1
tests a metaphor; and a section that only makes sense after another one.

## Do NOT flag

- **Field-standard terms.** GWAS, BLUP, transcript abundance, orthology, F4.
  These are the readers' shared vocabulary. Stripping them makes the paper
  vaguer, and this is the over-correction that would make the skill harmful.
- **Anything `lint_manuscript` reported** (rule 3).
- **Claims, statistics, citations, structure.** `/paper-review`'s job. If you
  notice a real scientific problem, say so once in the summary and leave it —
  do not file it here, or the two rails' findings interleave and neither reads
  as a coherent review.
- **Korean manuscripts judged against English conventions.** Check §2's Korean
  register rules (`~하였다 / ~로 나타났다`, consistent endings) instead.

## Run it cold, in a subagent — the session that wrote the prose cannot do this

Everything below is the specification. Applying it from inside the session that
drafted the text does not work, for the same reason `/cold-read` exists: the
author picked each word because it was the natural word **to them**, and
re-reading confirms the choice. A manuscript in this project used **artefact** as
a column head meaning "the distributed file". It survived five drafts, the
`/paper-writing` rule that forbids exactly this, and `lint_legends` — because it
was perfectly clear to everyone who had been in the room.

So hand the text to the shipped reader. For a report, the same call with
`subagent_type="report-copyedit"` and, in place of venue and field, the kind
of document and who receives it:

```
Task(subagent_type="report-copyedit",
     prompt="""Document: 국문 용역 결과보고서.
     Recipient: 발주처 담당 연구관 — 납품물을 검수하는 해당 분야 전문가.
     Rendering: generated — a script builds the submitted .hwpx from these sections.

     The section, titled "Ⅱ-1. 교과목 개요":  /tmp/copyedit-<slug>-<key>.md
     """)
```

For a journal manuscript:

```
Task(subagent_type="journal-copyedit",
     prompt="""Venue: Genome Biology (BMC). Field: plant computational genomics.
     This section must stand alone; it is Results.

     The section:  /tmp/copyedit-<slug>-<key>.md
     """)
```

Give it **only** the section text written to a temp file, plus the venue and the
field. Not the other sections, not the figures, not anything from this session —
the isolation is what makes the pass work. Write `get_section(slug, key)`'s
`body` to the file verbatim, **and nothing else: no title line, no second
section.** The title goes in the prompt. A heading you type into the file is
read as the author's — a caller joined three sections under `##` titles of its
own, and two readers reported the mismatch with the author's bold sub-titles
that the caller had just made (feedback 87c137f8d07c).

It returns `--- FINDINGS --- / PASSED / PATTERN / BUNDLE_NOTE`. Each finding
carries `kind`, a verbatim `span`, and the replacement sentence, which is what
rule 2 below demands. Map them to `add_review(source="ai",
reviewer_name="AI prose editor (<venue>)", anchor_text=<span>, …)` and apply the
budget below to what comes back. **Read `PATTERN` first** — a defect repeated
nine times is one editing decision, and filing nine rows for it wastes the
author's attention.

`REGISTER-BIO-AI.md` in `/paper-writing`'s directory is the same standard in
reference form, for drafting. This skill is the pass that catches what drafting
missed.

Both definitions SHIP (`packages/agents/journal-copyedit.md` and
`report-copyedit.md`, linked into `.claude/agents/` on MCP startup,
`tools: Read`), the same way `reviewer-frame-check` does; a harness without a fresh-context subagent runs
the check in a separate session with only the temp file open — the isolation
is the point, not the mechanism. Run the pass yourself, in-session, only when
neither is possible, and say so in the summary rather than reporting a clean
result: a session checking its own register can only degrade the check.

## Flow

1. `get_paper_state(slug)` — the stored bodies, which are what anchors match.
2. `lint_manuscript(slug)` — note every span it already flagged; those are off
   limits.
3. `list_references(slug)` — the field's own vocabulary, for the §1 test
   (a journal manuscript only).
4. Read **section by section, paragraphs whole.** Not sentence by sentence: §4
   only exists at paragraph scale.
5. File each finding with `add_review`, `severity="suggestion"` by default
   (`minor` when the sentence would actually confuse a reader, never `major` —
   register is not a reason to reject a paper).
6. Report the count per section and the single change that would improve the
   manuscript most.

## Budget: at most ~15 comments

A pass that leaves eighty comments is one the author closes without reading, and
it will contain your weakest calls alongside your strongest. Rank, keep the top
findings, and say in the summary how many you set aside and why. **Silence is a
valid result** — a draft written after `/paper-writing` §2a may genuinely have
nothing worth flagging, and inventing findings to look useful teaches the author
to ignore this skill.

## After

`/paper-revision` picks these up like any other open comment. Warn the user
before they run it that a register fix is exactly where a NEW register break
gets introduced (`/paper-revision`'s own section on this), so re-read the
paragraph after each edit.
