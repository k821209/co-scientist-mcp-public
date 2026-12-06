---
name: analysis-audit
description: Audit analysis scripts for hardcoded literals and verify that numbers cited in the manuscript match the live data. Use when the user says "audit the analysis," "check for hardcoded values," "verify the numbers," "is the paper consistent with the data," before export or submission.
---

# /analysis-audit

**Triggers:** "audit the analysis," "check hardcoded paths," "verify
figure 2's numbers," "are the manuscript stats correct," "pre-submission
check."

## Two passes

### Pass 1 — hardcoding scan

Read every script under `analysis/*/` and flag literals that shouldn't
be hardcoded. Severity buckets:

| Severity | Examples                                              | Action |
| -------- | ----------------------------------------------------- | ------ |
| `block`  | absolute user paths (`/Users/…`, `/home/…`), API keys, secrets, hash prefixes pinned to one machine | MUST be removed before submission |
| `warn`   | magic numbers (thresholds, sample counts) with no comment explaining them | verify each is intentional + documented |
| `info`   | config-ish constants that are fine (`N_THREADS = 8`)  | acceptable, no action |

The agent does the scan itself — grep each script for:
- `/Users/`, `/home/`, `C:\\`  → absolute paths
- `sk-`, `AIza`, `ghp_`, long hex strings  → keys / secrets
- bare numeric literals in filter/threshold positions
- in a script that writes a figure, a cap or a draw between the table and
  the plot: `.sample(`, `random.choice(`, `[:N]`, `.head(N)`  → the figure
  shows part of the data

**A figure that shows part of the data** is a `warn` with four questions, and
the answers go in the triage table. A top-N display (the ten largest hubs) is
a choice the legend already names, not a draw — skip it.

1. Is a number printed on the panel, or a fitted line, computed on the draw?
   Compute it on every row and draw the subset; a correlation of 20,000
   sampled points is not the correlation of the table.
2. Is the draw random, or the first N rows? The first N are the file's order.
3. Is the draw seeded? Without a seed the figure cannot be made again.
4. Does the legend say how many are drawn of how many? Read it with
   `get_figure(slug, n)`; if not, that is a sentence to add.

(Measured 2026-12-07 on 57 figure scripts: 8 drew part of their data; in 2
the printed statistic or trend line came from the draw, 1 took the first 200
rows of one arm against all rows of the other, 1 drew with no seed.)

Produce a triage table. **Don't auto-fix block-level issues** — the
user refactors them (parametrize paths, move secrets to env vars).

### Pass 2 — correctness validation

Verify that numbers cited in the manuscript actually match the data:

1. Read the manuscript: `mcp__scivo__get_paper_state(slug)`.
   For each figure/table, check `source_analysis` first (`list_figures`,
   `list_tables`) and `list_analysis_runs(slug, name)` — that is the recorded
   producer, and it answers "which run made this number" without reading a
   script. Fall back to tracing by hand only when it is unset.
   For every table or figure that compares arms, run
   `compare_run_params(slug, table_number=N)` and put the undeclared
   differences in the triage table: rows that differ in more than the
   variable the claim names are a **block**, not a note — the conclusion
   changes, and the cost of finding it later is a retraining. Runs it
   reports as having no `params` are a gap of the same class.
2. Extract every claim-worthy number (sample sizes, p-values, fold
   changes, percentages, counts).
3. For each, trace it back to the analysis output that produced it
   (the CSV in `analysis/<group>/out/`, the figure's source data).
4. Re-derive the number from the live file and compare.
5. Flag any mismatch: "Abstract says n=69 but
   `analysis/cohort/out/samples.csv` has 71 rows."
6. **Then the pairs — a number that re-derives correctly can still sit in a
   comparison that does not hold.** For every sentence that sets two numbers
   against each other (a comparative, "vs", a fold, percentage points, a
   ratio), resolve BOTH sides to the run or file that produced them and report
   every difference beyond the one the sentence names — the six slots in the
   guide's comparability rule (denominator, population, filter,
   unit/normalisation, statistic, n). This is `compare_run_params` applied to a
   claim instead of a table: where both sides are runs of one analysis, call it
   and read `report`; where they are not, diff the slots by hand from the
   producing scripts and CSVs.
   **A side with no traceable producer is itself the finding** — a literature
   value, a number typed in by hand, a figure with no `source_analysis`: the
   comparison then has one half whose construction nobody can see, and that is
   a `block` if the conclusion rests on it. Say which half.
   `/cold-read` on Results is the other half of this check and does not replace
   it: it reports what the TEXT fails to say, holding no data.

Where the user wants a durable contract, write an
`audit_sentinels.yaml` next to the analysis:

```yaml
# analysis/de-genes/audit_sentinels.yaml
- type: csv_count
  file: out/significant.csv
  filter: "padj < 0.05"
  expect: 142
  claim: "142 genes were differentially expressed (Results)"
- type: manuscript_match
  pattern: "142 (genes|loci)"
  expect: present
- type: csv_cell
  file: out/summary.csv
  row: 0
  column: mean_coverage
  expect: 31.4
  tolerance: 0.1
- type: comparison
  claim: "1.9-fold higher than the national mean (Results)"
  ours:   {file: out/summary.csv, column: yield_per_sown_area,
           filter: "treated", expect: 7.8}
  theirs: {source: "national statistics office, 2024 table 3", value: 4.12}
  varies: population         # the ONE slot the claim is allowed to differ in
  shared: [denominator, unit, statistic]
  note: "ours recomputed per sown area to match theirs; the per-harvested
         column is NOT comparable to this source"
```

The `comparison` type is for the pairs in Pass 2 step 6 whose other side has
no run to diff: it freezes both sides' provenance and the slot judgement next to the
numbers, so a re-run that moves `ours` **breaks the sentinel** and the pair is
re-judged instead of re-remembered six months later. Where both sides ARE runs
of one analysis, `compare_run_params` is the contract and no sentinel is
needed. Record the judgement itself with `record_decision`, rationale included
— the sentinel says what was compared, the decision says why it was allowed.

Re-run the sentinels each time the analysis changes — they're the
trust contract for cited numbers.

## Hard rules

- **No auto-fix of `block` issues.** Surface them; the user refactors.
- **Don't loosen a tolerance to make a check pass.** A failing
  sentinel means the data and the manuscript disagree — fix the
  underlying discrepancy, don't paper over it.
- **Sentinel YAMLs are trust contracts.** Every claim-worthy number
  in the manuscript should have a sentinel. No cited number without
  a check behind it.
- **Block escalation:** if Pass 1 leaves any `block`-level hit, advise
  the user NOT to run `/paper-export` until it's resolved. Hardcoded
  paths / secrets must not ship in a release.

## Output

A report with:
- Pass 1: the triage table (block / warn / info counts + each hit)
- Pass 2: per-number verification (✓ matches / ✗ mismatch with the
  file + expected vs actual)
- A go / no-go recommendation for `/paper-export` and
  `/release-publish`.
