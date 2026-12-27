---
name: paper-review
description: Act as a virtual expert reviewer on a paper. Surfaces methodological, statistical, and domain issues, and sentences that cite a figure for something the figure does not show, then writes EACH finding to the database as a Firestore review row (source='ai') so the dashboard and the user can see them inline. Use when the user says "review my paper," "give me reviewer comments," "find weaknesses," "critique the methods/results," "do the figures show what the text says."
---

# /paper-review

**Triggers:** "review my paper," "critique X," "play reviewer 2,"
"check the stats," "what would a reviewer find wrong," "AI review,"
"get me reviewer feedback," "check the figures against the text,"
"그림이랑 본문이 맞는지 봐줘."

## Non-negotiable rules (do NOT violate)

1. **Every finding becomes a database row**, written via
   `mcp__scivo__add_review(...)` with `source="ai"`. No
   markdown-only output. The dashboard's Comments card lists these
   alongside user comments; the bidirectional `/paper-revision` loop
   reads them from there.
2. **Anchor each finding to the smallest passage that triggers it**.
   Use the same `anchor_text` field that user selection comments use —
   the exact quoted phrase from the manuscript. This lets the
   dashboard render an inline yellow highlight on the problem text and
   lets the next round of `/paper-revision` jump straight to it.
3. **Verify after writing**, and **don't duplicate** what an open AI review
   already says — both are steps of the flow below.
4. **A referee is a separate reader.** The session that wrote the paper does
   not referee it, and two findings count as independent only when two
   referees who could not see each other each made them.

## Four modes

### A. Full review (default)

Three referees, one lens each — **methods**, **statistics**, **domain** — each
in a context of its own. Beside them a figure reader, and after them an
arithmetic audit; neither is a referee.

Run one after another in the session that wrote the paper, the three were one
reader under three names: the second had read the first's findings, and all
three knew what the authors meant. Their agreeing showed nothing, and none of
them could see what the authoring session cannot see. So the referees are
spawned, they do not see each other, and what counts as agreement is defined
below.

### B. Specialist addendum

User says: "give me a statistician's take" or "review from a TE biology
perspective." One referee, spawned the same way: the lens that fits, with the
specialty given as the field. Skip findings already covered by existing AI
reviews.

### C. Custom opinion

User pastes a critique they want formatted. Convert it into one or
more structured review docs — break compound critiques into separate
rows ("the methodology is weak AND the writing is unclear" → two
reviews).

### D. Figures against the text

User says: "do the figures show what the text says", "is n = 14 anywhere on
Figure 2". The figure reader alone: steps 1, 5 and 7 of the flow, no referee
and no audit. It is the pass to run again after a figure is regenerated or a
Results paragraph is rewritten.

## Flow (full mode)

### 1. The bundle — what a referee receives, and nothing else

Write ONE file: `get_manuscript(slug)`, then every figure's title, caption and
legend and every table with its cells (`list_figures`, `list_tables`,
supplementary included), then the reference list (`list_references(slug)`) —
a referee who cannot see what a citation is cannot judge whether the nearest
work is cited.

Put every figure's image beside it — `get_figure(slug, n, dest_dir=…)` for
each number, supplementary included — and keep the list of which file is which
figure. The referees are given the images and the figure reader cannot work
without them. A figure with no stored image is named in the summary: what the
text says of that plot was then read by nobody.

Not in the file and not in the prompt: anything from this session — the
analysis, your own view of the weak point, what a number "really" refers to —
the comments and reviews already on the paper, and any other referee's report.
`/reviewer-frame-check` "Making the isolation real" is the rule and its
reasons; it applies here unchanged.

### 2. Three referees, side by side

The referee SHIPS as a definition, `subagent_type: "paper-reviewer"`. Spawn all
three in one step, so that none can be handed another's output:

```
Task(subagent_type="paper-reviewer",
     prompt="""Journal: <target journal, or the kind of venue>
     Field: <the field, as the journal would name it>
     lens: methods

     The manuscript you were sent: /abs/path/manuscript_for_referees.md""")
```

and the same with `lens: statistics` and `lens: domain`. A host without a
fresh-context subagent runs the definition in three separate sessions with
only the bundle open.

In the same step, the figure reader. It ships as a definition too and takes no
lens — it does not judge the science, it reads each sentence that cites a
figure against that figure's image:

```
Task(subagent_type="figure-reader",
     prompt="""Field: <the field>

     The manuscript: /abs/path/manuscript_for_referees.md
     Figure 1: /abs/path/figure_1.png
     Figure 2: /abs/path/figure_2.png
     Supplementary Figure 1: /abs/path/figure_101.png""")
```

One line for every figure that has an image, named as the text names it.

**If neither is possible, the review is degraded, not performed.** Run the
three lenses yourself only then, say in the summary that the referees shared
one context with the authoring session, and mark nothing as raised
independently.

### 3. Freeze the three reports before comparing them

Save each report to its own file exactly as it came back, before reading any
of them against another. After that a report is not edited, and a referee is
never sent another's findings or asked to reconsider in their light — a second
round that has seen the first is the sequential review again.

### 4. From reports to rows

Read each report's `BUNDLE_NOTE` first: a referee that was handed the wrong
material has findings that look valid and are not.

For every finding, in this order:

- **The span is in the manuscript.** A `span` that is not verbatim there is a
  finding about a text the referee half-remembered: find the passage it means
  and re-anchor, or drop it. Count the dropped.
- **Work outside the manuscript is looked up.** A finding with `to_verify`
  rests on the referee's memory. `search_works(query)` for it; name the work in the
  row only when it is found, and drop a finding that depended on a paper that
  does not exist. Found means the work exists: what it showed is still the
  referee's recollection unless the abstract says it, and the row says which.
- **Not already there.** `list_reviews(slug, source="ai")`; skip what an open
  AI review already says.
- **Raised independently — only when two frozen reports hold it.** The same
  `span` in two reports is the plain case; the same weakness quoted from two
  different sentences counts too, and is yours to recognise. Two referees
  who each reported the same weakness on their own are one row that names both
  (`reviewer_name="Methods Reviewer + Statistics Reviewer"`) and says so in the
  comment. Nothing else is called agreement: one referee's point is one
  referee's point, and your own assent is not a vote — you are the author's
  session.

Then `add_review(slug, comment=…)` — `source="ai"`, the referee as `reviewer_name`
("Methods Reviewer" | "Statistics Reviewer" | "Domain Reviewer"), the referee's
`span` as `anchor_text`, `manuscript_ref=f"section:{section}"`, and a comment
that carries the point, what would settle it, and the referee's confidence
when it is low. Thirty findings are thirty rows.

### 5. The figure reader — each citing sentence against its figure

Freeze its report like the others, and read its `BUNDLE_NOTE` first.

- **Did it read every sentence?** Its `CHECKED` block has one line for each
  sentence that cites a figure. Count those sentences in the manuscript
  yourself — the figure tokens and the typed forms both, "Figures 2 and 3"
  included — and compare. The
  ones it has no line for were not read: say how many. That is not a pass.
- **`could_not_assess` is not a pass either, and not yet a defect.** When the
  reason is lettering it could not make out, crop that panel, enlarge it, and
  give the one sentence and the crop to a fresh figure reader. If the crop at
  the size the journal prints is still unreadable, the paper's reader cannot
  read it either: a `minor` row. When the reason is a missing image, it goes
  in the summary, not in a row.
- **`not_on_figure` becomes a row — after you open the figure.** Whether a
  panel has a letter, or a label says 32, is a fact you can read as well as it
  can; whether the science holds is not, and that is why a referee's point is
  never second-guessed here and this one is checked. Drop what you can see was
  a misreading and count the dropped. Then `add_review(slug, comment=…)` with
  `reviewer_name="Figure Reader"`, its `span` as `anchor_text`, and a comment
  that carries what the sentence claims, what the figure shows instead, and
  the change it proposed — which may be to the figure, to its legend or to the
  sentence. A figure is changed by the analysis that draws it, not by hand.

Measured once, on the paper this reader was written for (2026-12-27: 39
citing sentences, 10 figures, 8 mismatches planted in a copy — five changed
numbers, two panel letters, one count): all 8 were reported; the untouched
text drew 4 more `not_on_figure`, of which the two that were then looked up
on the figure were real, and 1 `could_not_assess` on a crowded network panel.
One run of about 170k tokens. It shows the lettering of a journal figure can
be read whole; it does not show how often a digit is misread, which is why
the row waits for you to open the figure.

### 6. The arithmetic audit — the manuscript against itself

A separate pass and not a judgement. It is done here, by you, after the rows
above: nothing about it needs a cold reader, and a referee's report must not
be padded with it.

List every place where the manuscript states numbers that determine another
number it also states: parts and their total; a count, its denominator and the
percentage; two values and the difference, ratio or fold change given for
them; a range and the values said to lie in it; group sizes and the total n;
one quantity given in the abstract, the results, a table and a legend.

Compute each one — with code, not by eye — and give it one of three outcomes:

- **passed** — recomputed, and it agrees within the rounding the text uses.
- **failed** — recomputed, and it does not: a `major` row,
  `reviewer_name="Arithmetic audit"`, anchored on the number, saying what was
  computed from what.
- **not assessable** — it could not be recomputed from the manuscript, with the
  reason: the denominator is nowhere stated, the value is only on a figure, two
  rounding conventions both fit. This is neither a pass nor a failure. When the
  reason is something the reader also lacks (a percentage with no denominator
  anywhere), it is a `minor` row.

The audit checks that the manuscript agrees with itself, not that it is right.
A number against the table or figure it cites, and a reference to a figure or
table that does not exist, are `lint_manuscript`'s; a number against the data
that produced it is `/analysis-audit`'s. Run those; do not redo them by hand
here.

### 7. Verify, then tell the user

`list_reviews(slug, source="ai", status="open")` holds at least the rows you
meant to write; retry the missing ones.

Say how the review was run and what it covered — a count the user cannot see
is a check they cannot weigh:

- how the referees were run (three contexts, or degraded and why);
- findings per referee, how many were raised independently by two, how many
  were dropped for a span that is not in the manuscript or a work that could
  not be found;
- the figure reader as its own line: how many sentences cite a figure, how
  many of them it read, and of what it looked for how much was seen, was not
  on the figure, and could not be assessed. With no image on disk the figure
  reader did not run — say that, not that the figures agree;
- the arithmetic audit as three numbers — passed, failed, not assessable — and,
  when nothing was checked, that sentence instead of a pass;
- each referee's `PATTERN`, since a weakness repeated seven times is one
  decision.

The rows are yellow highlights on the dashboard's Paper page; `/paper-revision`
walks through them.

## Anti-patterns

- **Markdown-only output** ("here's a review for you ↓ ... ↓") — that
  doesn't land in Firestore, the dashboard won't see it, and the
  bidirectional loop dies. Always `add_review`.
- **One row containing 20 issues** — break them up. Each row gets its
  own highlight, severity, and resolution state.
- **Vague anchors** like a whole paragraph — pick the smallest phrase
  that triggers the critique. If the user/agent fixes it, the
  highlight goes with the change naturally.
- **Inventing citations in the critique** — a referee speaks from memory and
  memory invents papers; a work named in a row has been found with
  `search_works` first (flow step 4).
- **Calling it consensus** — "all three reviewers agree" from a session that
  wrote all three. Agreement is two frozen reports holding the same point, and
  nothing else.
- **A second round that has read the first** — sending a referee the others'
  findings "to confirm". What comes back is not independent of them.

## Severity guidance

- `major` — manuscript can't be accepted as-is. Wrong stats, missing
  control, unsupported claim, missing data.
- `minor` — accept-after-revision. Writing clarity, missing detail,
  small inconsistency.
- `suggestion` — editorial taste; optional improvement. A referee does not
  return these (its report has two grades); they come from mode C.

## After /paper-review, before re-submission

Run `/paper-revision` (it now handles `source='ai'` findings too) — it
iterates the open reviews, addresses each, and marks them resolved. The
dashboard's Comments card shows the resolution history.

**Close the loop on every finding.** Resolving each addressed finding against
the revised text (`resolve_paper_comment(slug, review_id, …)`), giving a
deferred one a `response`, and driving `review_triage_summary(slug)['ai_open']`
to 0 is the guide's session-start step 3 ("How this project works"); the
manuscript edit never auto-resolves a `/paper-review` row.
