"""Deterministic manuscript QA lint (the prose analogue of the deck layout lint).

Addresses the three writing-quality failures reviewers reported:
  1. section leakage   — Results content inside Methods (or procedure inside Results)
  2. content duplication — the same sentence restated across sections
  3. non-academic style  — LLM-tell phrases / run-on sentences

`lint_manuscript(state, slug)` reads the paper's section bodies and returns
grouped warnings. Heuristic + conservative (report the offending sentence so a
human/agent can judge), bilingual EN + KO. Used as a hard done-gate: a section
isn't "complete" until its warnings are resolved.
"""
from __future__ import annotations

import re

from . import doc_profile as _doc_profile
from . import dollar_math as _dollar_math
from . import papers as _papers
from .figures import list_figures as _list_figures
from .tables import list_tables as _list_tables

# ── tunables ─────────────────────────────────────────────────────────────────
_DUP_JACCARD = 0.62        # sentence-pair similarity at/above this → duplication
_DUP_MIN_TOKENS = 6        # ignore very short sentences (boilerplate)
_LONG_SENTENCE_WORDS = 45  # a single sentence longer than this → run-on flag
_MAX_PER_KIND = 40         # cap noise

# Result signals that do NOT belong in Methods — split by confidence, because a
# bare reporting verb is ALSO an ordinary adjective. Reported from a real Methods
# section: "…appears in the null as well as in the observed value" was flagged as
# a finding on the strength of "observed". False positives here are expensive —
# they train the reader to dismiss the rule.
_RESULT_CUES_STRONG = re.compile(
    r"""(\bp\s*[<>=]\s*0?\.\d+ | \bp[-\s]?values?\b
       | \bsignificant(?:ly)?\b | 유의(?:하|미|성|한)
       | \bwe\s+(?:found|observed|showed|demonstrated|revealed|
             identified|detected|confirmed)\b
       | 나타났 | 확인(?:하였|되었|됐) | 관찰되 | 유의하게
       | \b(?:increased|decreased|higher|lower|greater|reduced|elevated|
             improved)\b[^.]{0,40}?(?:\d|%|배|fold))""",
    re.I | re.X,
)
# The same verbs without "we" — a finding when used as a verb ("observed a shift"),
# procedure prose when used as a modifier ("the observed value", "these identified
# genes"). The determiner in front is the discriminator.
_WEAK_REPORT_VERB = re.compile(
    r"""\b(?:found|observed|showed|demonstrated|revealed|identified|detected|
             confirmed)\b""",
    re.I | re.X,
)
_ADJECTIVAL_LEAD = re.compile(
    r"\b(?:the|a|an|these|those|this|that|our|its|their|any|each|both|all)\s+$", re.I)


def _result_cue(sent: str) -> "re.Match | None":
    """A reported finding in `sent`, or None. See _RESULT_CUES_STRONG."""
    m = _RESULT_CUES_STRONG.search(sent)
    if m:
        return m
    for m in _WEAK_REPORT_VERB.finditer(sent):
        if not _ADJECTIVAL_LEAD.search(sent[:m.start()]):
            return m
    return None


# A MEASURED MAGNITUDE reported in Methods — the shape a methods-paper benchmark
# takes, and the biggest blind spot the cue list had: it looked for statistical
# language, so an entire Methods paragraph of sizes, times and memory ("per-sample
# wall-clock time was 52.1 ± 8.5 s, peak resident memory was approximately
# 3.0 GB, end-to-end runtime was approximately 88 minutes") passed clean while
# appearing NOWHERE in Results.
#
# The discriminator is the verb: a past-tense report OF A MAGNITUDE ("was 52.1 s",
# "averaging 5.5 MB") versus a past-tense ACTION that happens to carry a duration
# ("were incubated for 30 s", "were shuffled up to 10,000 times"). Hence only
# hedge words may sit between the verb and the number — an action participle there
# means it is a procedure.
#
# Units are matched CASE-SENSITIVELY (via a scoped (?i:…) on the verb only): "kb"
# and "Mb" are genomic coordinates and legitimately parameterise Methods, while
# "KB"/"MB" are storage sizes.
_MEASURED_MAGNITUDE = re.compile(
    r"(?i:\b(?:was|were|averaged?|averaging|took|taking|required|requiring|"
    r"reached|reaching|peaked\s+at|totall?ed|totall?ing|measured|measuring)\b)"
    r"(?:\s+(?i:approximately|about|roughly|around|nearly|only|just|up\s+to|"
    r"on\s+average))?"
    r"\s*~?\s*\d[\d,]*(?:\.\d+)?(?:\s*(?:±|\+/-)\s*\d[\d.]*)?[\s-]*"
    r"(?:[KMGT]i?B|bytes?|s|sec|secs|second|seconds|min|mins|minute|minutes|"
    r"h|hr|hrs|hour|hours|ms|fold|×)\b"
)
# "…on a 64-core, 256 GB node" is a machine SPEC, not an outcome. The giveaway is
# a hardware noun immediately after the unit.
_SPEC_TAIL = re.compile(
    r"^\W{0,3}(?:nodes?|machines?|servers?|workstations?|clusters?|hosts?|CPUs?|"
    r"GPUs?|cores?|processors?|threads?|instances?)\b", re.I)


def _measured_magnitude(sent: str) -> "re.Match | None":
    for m in _MEASURED_MAGNITUDE.finditer(sent):
        if not _SPEC_TAIL.match(sent[m.end():m.end() + 24]):
            return m
    return None


# Numeric literals worth cross-checking between sections and display items:
# 2+ digits, or any decimal. Single digits are everywhere and carry no signal.
_SIGNIFICANT_NUMBER = re.compile(r"\d[\d,]*\.\d+|\d[\d,]{1,}")


def _numbers(text: str) -> set:
    """Normalised numeric literals in `text` (commas dropped so 6,255 == 6255)."""
    return {m.group(0).replace(",", "") for m in _SIGNIFICANT_NUMBER.finditer(text or "")}


# Citation/reference tokens the system resolves. Anything else in braces is a
# token that will never resolve.
#
# This is the quiet class of failure: {sharma2005} instead of {cite:sharma2005}
# saves clean, lints clean, and exports clean — the reference simply is not in
# the bibliography of the finished PDF. Every other citation error here is loud
# (a hallucinated DOI 404s at registration), and `validate_references` reports
# the same empty `manuscript_contexts` for "registered but not cited yet",
# which is a normal state, so the signal was indistinguishable from nothing
# being wrong (feedback 3e13dcc07a58).
_KNOWN_TOKEN_PREFIXES = ("doi:", "cite:", "ref:", "fig:", "tab:")
_BRACE_TOKEN = re.compile(r"\{([^{}\n]{1,120})\}")
# Math is the one place braces are structural rather than a token — `$\frac{a}{b}$`
# must not be read as a citation key. Which `$` open a formula is
# `dollar_math`'s to say: taking any two for a pair dropped everything between
# two PRICES from these checks.


def _unresolved_tokens(body: str) -> list[str]:
    """Brace tokens in `body` that no resolver claims, in order of appearance."""
    text = re.sub(r"```.*?```", " ", body or "", flags=re.S)
    text = re.sub(r"`[^`]*`", " ", text)
    text = _dollar_math.strip(text)
    out: list[str] = []
    for m in _BRACE_TOKEN.finditer(text):
        inner = m.group(1).strip()
        # Case-sensitive: {Fig:2} is a typo for {fig:2} and resolves to nothing,
        # so reporting it is the whole point.
        if any(inner.startswith(pre) for pre in _KNOWN_TOKEN_PREFIXES):
            continue
        out.append(m.group(0))
    return out


# Citation syntaxes this project does NOT use, but that a writer reaches for by
# habit: pandoc/BibTeX `[@key]`, LaTeX `\cite{key}`, and a bare numeric `[12]`
# that was typed rather than rendered from a token.
#
# These are worse than an unknown brace token, because nothing about them looks
# broken. `[@kim2026]` is the most standard citation syntax in markdown; it
# renders as literal text, it is invisible to the numbering pass, and
# validate_references finds no `{doi:}` occurrence to check context against — so
# the manuscript reads fine on screen and silently has no citations at all.
_FOREIGN_CITATION = [
    ("pandoc", re.compile(r"\[@[A-Za-z][\w:.#$%&+?<>~/-]*(?:\s*;\s*@[\w:.#$%&+?<>~/-]+)*\]")),
    ("latex", re.compile(r"\\(?:cite|citep|citet|autocite)\s*(?:\[[^\]]*\])?\{[^}]+\}")),
]
# Bare `[12]` / `[3,4]` / `[7-10]`. Only flagged when the manuscript has NO
# tokens anywhere: in a paper that uses tokens properly, a stray bracketed
# number is far more likely to be a range or an array index than a citation.
_BARE_NUMERIC_CITATION = re.compile(r"(?<![\w\]])\[\d{1,3}(?:\s*[,\u2013-]\s*\d{1,3})*\](?!\()")


def _foreign_citations(body: str, tokens_used: bool) -> list[tuple[str, str]]:
    """(syntax, matched text) for citations written in another system's syntax."""
    text = re.sub(r"```.*?```", " ", body or "", flags=re.S)
    text = re.sub(r"`[^`]*`", " ", text)
    text = _dollar_math.strip(text)
    # Markdown links and images own their brackets — [text](url) and ![](figure:1)
    # are not citations.
    text = re.sub(r"!?\[[^\]]*\]\([^)]*\)", " ", text)
    out = [(name, m.group(0)) for name, rx in _FOREIGN_CITATION for m in rx.finditer(text)]
    if not tokens_used:
        out += [("numeric", m.group(0)) for m in _BARE_NUMERIC_CITATION.finditer(text)]
    return out


# Conventional significance thresholds. Stating one is an ANALYSIS PLAN, which
# is what Methods is for; it is not a measured value that went missing from
# Results. Scoped to the checks below — a real finding OF 0.05 would be reported
# with a magnitude alongside it and is not what these two checks look at.
_ALPHA_LEVELS = {"0.05", "0.01", "0.001"}

# A capitalised or CamelCase word immediately before a number: "STEADi 24",
# "GENTi 32", "Illumina 6000", "NanoDrop 2000". The number is part of an
# instrument's NAME, so it can never appear in Results and no amount of writing
# will clear the warning. Excluded only when the word is not the sentence
# opener, since "The 24 samples…" starts with a capital for grammar, not naming.
_NAME_LEAD = re.compile(r"\b(?:[A-Z][A-Za-z0-9]*[a-z][A-Za-z0-9]*|[A-Z]{2,})\s+$")


def _partition_numbers(sentences: list[str]) -> tuple[set, set]:
    """(every number, numbers that ONLY ever appear bound to a proper name).

    The second set is subtracted from the first elsewhere. It is "only ever"
    rather than "ever" on purpose: if 24 also appears as "24 samples" somewhere,
    the model-number occurrence must not buy it an exemption."""
    every: set = set()
    bound: set = set()
    free: set = set()
    for sent in sentences:
        for m in _SIGNIFICANT_NUMBER.finditer(sent):
            num = m.group(0).replace(",", "")
            every.add(num)
            lead = _NAME_LEAD.search(sent[:m.start()])
            (bound if (lead and lead.start() > 0) else free).add(num)
    return every, bound - free


# The vocabulary of a statistical ANALYSIS PLAN — what test was applied, at what
# threshold. "Significant ANOVAs were followed by Tukey's HSD test at p < 0.05"
# is a correct Methods sentence by any style guide, but it trips the result cue
# on both `significant` and `p < 0.05`.
_STAT_PROCEDURE = re.compile(
    r"""\b(?: ANOVAs? | ANCOVAs? | MANOVAs? | t-tests? | tests? | Tukey | HSD
           | Bonferroni | Dunnett | Scheff | Kruskal | Wilcoxon | chi-square
           | post[-\s]?hoc | correction | corrected | threshold | alpha
           | significance\s+level | considered\s+(?:statistically\s+)?significant
           | (?:were|was)\s+(?:analy[sz]ed|compared|performed|conducted|used|set)
        )\b""",
    re.I | re.X,
)


def _analysis_plan(sent: str) -> bool:
    """True when a Methods sentence STATES THE TEST rather than a finding.

    Three conditions, all required. The report verb is the load-bearing one:
    "The treatment showed a significant effect in the ANOVA (p < 0.05)" also
    names a test and carries only an alpha level, and that sentence IS a result
    sitting in Methods. Naming the test does not earn an exemption; naming the
    test *without reporting anything* does."""
    if not _STAT_PROCEDURE.search(sent):
        return False
    if _WEAK_REPORT_VERB.search(sent):
        return False
    nums = {m.group(0).replace(",", "") for m in _SIGNIFICANT_NUMBER.finditer(sent)}
    return nums <= _ALPHA_LEVELS


# Figure/Table cited as a noun phrase instead of parenthetically. The author's
# convention: "…using metric MDS (Figure 4A)", never "The resulting projection is
# Figure 4A."
_DISPLAY_REF = re.compile(r"\b(?:S?Figures?|S?Tables?)\s+\d+[A-D]?\b")


def _outside_parentheses(sent: str, start: int) -> bool:
    """True when the character at `start` is not inside a (...) group.

    Scans OUTWARD for the enclosing delimiter rather than looking at adjacent
    characters: the multi-item parentheticals the harness already writes —
    "(Figures 3A, 4, Table 1; SFigure 2)", "(STable 6, Figure 6)" — put a comma or
    semicolon between the "(" and the match. Checking the two neighbouring
    characters produced 6 false positives out of 11 hits on a real manuscript.
    """
    depth = 0
    for ch in sent[:start]:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth = max(0, depth - 1)
    return depth == 0


# A line that is mostly one italic span. By the /response-letter convention a
# reviewer's verbatim point is written in italics ("**1.** *<reviewer point>*")
# while our reply is a blockquote — and `_strip_markdown` already drops blockquote
# lines, so the ONLY prose being style-checked in a response letter was the
# reviewer's own words. `run_on` fired on a 55-word quoted comment we are not
# allowed to edit. Threshold rather than any-italics: a letter may italicise a
# gene name inside its own sentence, and that sentence should still be checked.
_STARS = re.compile(r"\*+")
_QUOTED_SHARE = 0.6


def _italic_chars(line: str) -> int:
    """How many characters of `line` are set in italics (`*…*`, `***…***`,
    and italics opened inside bold: `**1.1. *the reviewer's point***`).

    The marks are paired in the order they come, the way markdown pairs them.
    A pattern that wanted four characters between two marks skipped `*E3*` and
    paired its closing mark with the next name's opening one, so "*E3*, *E9*
    and *Tof11* are recovered by both methods …; *J* is recovered by neither"
    read as one italic run: 10 of 902 lines of the authors' own prose in three
    real papers were exempted as quotations, and a reviewer's point set as
    `**1.1. *…***` was not."""
    inside = 0
    opened: int | None = None
    for m in _STARS.finditer(line):
        if len(m.group()) % 2 == 0:          # ** is bold: it does not open or close italics
            continue
        if opened is None:
            if line[m.end():m.end() + 1].strip():      # an opening mark touches the word after it
                opened = m.end()
        elif line[m.start() - 1].strip():              # a closing mark touches the word before it
            inside += len(line[opened:m.start()].replace("*", ""))
            opened = None
    return inside


def _is_quoted_source(line: str) -> bool:
    """True when `line` is predominantly an italic quotation — someone else's
    sentence, reproduced as evidence, and not ours to fix."""
    stripped = line.strip()
    if len(stripped) < 12:
        return False
    return _italic_chars(stripped) / len(stripped) >= _QUOTED_SHARE


# "Major 3" with nobody's name on it. In a response letter whose OWN sections are
# also headed "Major 1-4", a bare number reads as a self-reference and the reviewer
# cannot tell we are pointing back at them. Correspondence only.
_REVIEWER_REF = re.compile(r"\b(?:Major|Minor|Comment|Point)\s+\d+\b")
_ATTRIBUTED = re.compile(r"reviewer(?:'s|s')?\s*\d*\s*$", re.I)


def _unattributed_reviewer_ref(sent: str) -> "re.Match | None":
    for m in _REVIEWER_REF.finditer(sent):
        lead = sent[max(0, m.start() - 30):m.start()]
        if not _ATTRIBUTED.search(lead):
            return m
    return None


# Writing about the STATISTIC instead of the object it measures. Four corrections
# in one session traced to this single habit, three of them on one sentence: "the
# chance adjustment is not biased against fragmented genes, in that their typical
# adjusted value is no lower than other genes'" — precise, and nearly unreadable.
# The accepted version made the biological object the subject: "Fragmentation does
# not lower the score a gene typically gets. It lowers the highest score a gene can
# get." Estimator-property language is correct in METHODS, where the estimator IS
# the subject, so this fires everywhere else.
_ESTIMATOR_VOICE = [
    (r"\bis (?:not )?biased\b", "estimator property — make the biological object the subject"),
    (r"\bunbiased\b", "estimator property — say what it does to the object"),
    (r"\bin expectation\b", "estimator property — state the effect on the object"),
    (r"\bpenali[sz]ed on average\b", "estimator property — say what happens to the gene/sample"),
    (r"\b(?:adjusted|corrected) value is no (?:lower|higher)\b",
     "estimator property — state it as an event ('X does not lower Y')"),
    (r"\bdoes not receive an inflated\b", "estimator property — name the object and the effect"),
    (r"\btypical (?:adjusted|corrected) value\b", "estimator property — restate as an event"),
]
_ESTIMATOR_VOICE = [(re.compile(p, re.I), why) for p, why in _ESTIMATOR_VOICE]

# The OTHER failure mode, and the reason the two ship together: correcting
# estimator-voice overshoots into conversation ("the number that decides this",
# "does not tell you that"), which was rejected in the same session. Plain is not
# colloquial; both axes have to hold.
_COLLOQUIAL = [
    (r"\byou(?:r|rs)?\b", "second person — academic register is impersonal"),
    (r"\btells? you\b", "conversational — state the relation"),
    (r"\bdecides this\b", "vague verb standing in for a technical relation"),
    (r"\bsays so\b", "conversational — name what is claimed"),
    # Each of these was flagged 구어체 by hand on a real draft; see
    # skills/paper-writing/REGISTER-LEAKS.md Leak 4 for the accepted rewrites.
    (r"\bmatters too\b", "mid-stream concession — state the second cause as its own clause"),
    (r"\bthe point is\b", "speech — state the finding"),
    (r"\bwhich is what makes\b", "code-comment argument — state the property"),
    (r"\bturns out\b", "speech — 'was found to' or state it plainly"),
    (r"\bby eye\b", "speech — name the judgement ('visually, from the dendrogram')"),
    (r"\broom to (?:shuffle|move|work)\b", "idiom — state what the constraint allows"),
    (r"\bruns? away without bound\b", "idiom — 'did not converge' / 'is unbounded'"),
    (r"\bknife-edge\b", "idiom — give the band over which the outcome is unchanged"),
    (r"\bdata-hungry\b", "idiom — state the data requirement"),
    (r"\bexists to surface\b", "idiom — say what it does"),
    (r"% of the time\b", "speech — 'in N% of cases' / name the denominator"),
    (r"\bwould buy\b", "economics metaphor — state what it achieves"),
]
_COLLOQUIAL = [(re.compile(p, re.I), why) for p, why in _COLLOQUIAL]


# Prose whose frame is the AUTHORING SESSION rather than the work. For a revision
# the reader's frame is exactly (what they received) → (what they are receiving
# now); a draft they never saw, or an option we rejected, is noise, and reads as
# retracting something that never existed for them. Caught three times by hand on
# one revision, in the manuscript, the response letter and the cover letter — and
# it produced a factual error too (a removed panel described as having shown the
# 285 accessions, when the panel the reviewers saw was the 69-accession one).
_INSIDER_CONTEXT = [
    # Draft history — the reader saw the submitted version, not our drafts.
    (r"an earlier (?:draft|version)", "draft history — the reader never saw it"),
    (r"a previous (?:draft|version)", "draft history — the reader never saw it"),
    (r"in our first attempt", "draft history — the reader never saw it"),
    (r"\bwe initially\b", "draft history — state the current claim, not its history"),
    (r"\boriginally,? we\b", "draft history — state the current claim, not its history"),
    (r"\bwe had written\b", "draft history — the reader never saw it"),
    # Roads not taken — if we didn't do it, there is nothing to report.
    (r"\bwe considered\b", "road not taken — if it was rejected, don't raise it"),
    (r"\bwe decided against\b", "road not taken — if it was rejected, don't raise it"),
    (r"\bwe (?:chose|opted) not to\b", "road not taken — don't raise it"),
    (r"\bwe opted against\b", "road not taken — don't raise it"),
    # Authoring-process narration — the process is not the finding.
    (r"\bon reflection\b", "narrates the authoring process, not the work"),
    (r"\bwe (?:judged|felt|realised|realized)\b",
     "narrates the authoring process — state the claim and its basis"),
    (r"more than we (?:expected|anticipated)",
     "narrates the authoring process, not the work"),
    # The workshop floor — paths, specs and implementation trivia. The reader
    # has no checkout, no server and no JSON (REGISTER-LEAKS.md Leak 3).
    (r"\b(?:analysis|scripts?|data|bin|src)/[\w.-]+/", "repo path — the reader has no checkout"),
    (r"\b[\w/]+\.(?:py|sh|ipynb)\b", "script name — name the method, not the file"),
    (r"\bmanifest table\b", "internal bookkeeping — not a result"),
    (r"\bbyte[- ]identical\b", "implementation detail — 'the same'"),
    (r"\bworkstation with\b", "our hardware — report runtime only if it is a claim"),
    (r"\b\d+\s*(?:CPU\s*)?cores?\b[^.]{0,40}\bRAM\b", "our hardware — not a finding"),
    (r"\bat the time of writing\b", "authoring moment — date it or drop it"),
    (r"본 보고서 작성 시점", "작성 시점 기준 서술 — 날짜로 쓰거나 삭제"),
    (r"전달받지 못(?:하|했)", "받지 못한 것에 대한 서술 — 보고서에는 수행한 것을 쓴다"),
    (r"아직 수행하지 않았", "하지 않은 일 — 수행한 것만 쓴다"),
    # Reader-management asides — write one document for one reader.
    (r"for readers who\b", "reader-management aside — decide, don't offer options"),
    (r"readers who (?:want|prefer)\b", "reader-management aside — decide"),
    (r"a reader who prefers\b", "reader-management aside — decide"),
]
_INSIDER_CONTEXT = [(re.compile(p, re.I), why) for p, why in _INSIDER_CONTEXT]
# A claim is made, then a clause is appended that qualifies, disclaims,
# pre-empts or justifies it. The author deletes the clause and keeps the claim:
# 119 of 818 comments on AI-drafted prose are deletions, and this is most of
# them — the largest single defect in the corpus. See
# skills/paper-writing/REGISTER-LEAKS.md Leak 1 for the five shapes and the
# test (delete it; if the claim still stands, the deletion WAS the fix).
_DEFENSIVE_ASIDE = [
    # Telling the reader how not to read a number.
    (r"should not be (?:read|taken|interpreted|understood) as",
     "reading instruction — report the measurement; its scope belongs once, in Methods"),
    (r"would not mean what it appears to mean", "disclaimer — state what the value does measure"),
    (r"is not a substitute for", "scope disclaimer — delete, or state the scope once in the Discussion"),
    (r"\bis not designed to\b", "scope disclaimer — say what it is designed to do"),
    (r"\bis not intended to\b", "scope disclaimer — say what it does"),
    (r"\b(?:used or needed|needed or used)\b", "pre-empted objection — nobody asked"),
    # Volunteering limits no reader has raised.
    (r"\b(?:has|have|report|reports) (?:two|three) limits?\b",
     "pre-emptive limit — a limitation goes once in the Discussion, as a statement"),
    (r"\ba deeper caveat\b", "pre-emptive limit — state it once in the Discussion"),
    (r"\bcarries a caveat\b", "pre-emptive limit — state the limitation, not that one exists"),
    (r"\bone caution against\b", "pre-emptive limit — state the fact"),
    # Our own correctness, advertised. Doing it right is the baseline.
    (r"\bwe should say so\b", "self-virtue — report the result; honesty is not a finding"),
    (r"rather than present(?:ing)? (?:them|it) as", "self-virtue — just report what it is"),
    (r"\bas plainly as\b", "self-virtue — report both numbers and stop"),
    (r"\bguaranteeing that\b", "self-virtue — describe the design, not its guarantee"),
    (r"so that no result can", "self-virtue — describe the design"),
    (r"and the manuscript says so", "self-reference — the manuscript is the text, not its witness"),
    # Running ourselves down.
    (r"\bthe wrong choice\b", "self-undermining — nobody writes this of their own method"),
    (r"\bdeliberately narrow\b", "self-undermining — state the intended scope positively"),
    (r"occupies a .{0,20}niche", "self-undermining — state what it is for"),
    # Asserting the negative of something never claimed.
    (r"\bwas not (?:benchmarked|measured|attempted|tested|added|run|performed)\b",
     "states what was NOT done — write what was done, with its reason if a request was declined"),
    # A declined request stated WITH its reason is the form /response-letter
    # asks for ("we did not run X because it selects markers rather than
    # building haplotypes"), so the reason clause exempts it; the bare
    # assertion does not. Measured against the corpus: without this, the rule
    # fires on the one shape the skills explicitly require.
    (r"\bwe (?:did not|do not|deliberately do not)\b"
     r"(?![^.]*\b(?:because|since|so that|as it|instead|rather than)\b)",
     "states what was NOT done with no reason given — write what was done, or "
     "name the declined request together with its reason (부정어를 최소화)"),
    (r"^\s*No [a-z]+ (?:is|was|are|were) ",
     "opens on a negation — lead with what the work does"),
]
_DEFENSIVE_ASIDE = [(re.compile(p, re.I | re.M), why) for p, why in _DEFENSIVE_ASIDE]

# Procedure signals that (in force) do NOT belong in Results.
_METHOD_CUES = re.compile(
    r"""(\b(?:was|were)\s+(?:performed|conducted|carried\s+out|prepared|
             incubated|centrifuged|amplified)\b
       | according\s+to\s+(?:the\s+)?manufacturer
       | 제조사(?:의)?\s*지침 | 프로토콜에\s*따라 | 지침(?:에|을)\s*따라
       | \bwe\s+used\b[^.]{0,50}?\b(?:kit|reagent|instrument|software|
             package|version|apparatus)\b
       | 를\s*사용하여\s*(?:수행|측정|분석)하 )""",
    re.I | re.X,
)
# Well-known LLM / non-academic tells (EN + KO).
_STYLE_TELLS = [
    (r"it is (?:important|worth|interesting) to note", "hedge filler — state it directly"),
    (r"it should be noted", "hedge filler — cut or state directly"),
    (r"plays? an? (?:crucial|key|vital|pivotal|important|significant) role",
     "vague importance claim — say what it does"),
    (r"a wide (?:range|variety) of", "vague quantifier — be specific"),
    (r"in the realm of", "wordy — 'in'"),
    (r"delve into", "LLM tell — 'examine'/'analyze'"),
    (r"shed(?:s|ding)? light on", "cliché — 'clarifies'/'shows'"),
    (r"pave(?:s|d)? the way", "cliché"),
    (r"it is well known that", "cut — cite instead"),
    (r"needless to say|last but not least", "filler"),
    (r"\butiliz(?:e|es|ed|ing)\b", "prefer 'use'"),
    (r"in order to\b", "prefer 'to'"),
    (r"due to the fact that", "prefer 'because'"),
    # Forward references / signpost pointers — keep each paragraph self-contained.
    (r"(?:is|are|will be) (?:developed|discussed|described|addressed|presented|examined) (?:in|below|later)(?: the)? (?:Discussion|Results|Methods|section|below)",
     "forward reference — say it here, don't point elsewhere"),
    (r"as (?:discussed|described|shown|noted|mentioned) (?:below|later|above|earlier)",
     "signpost pointer — state it in place or cross-reference a figure/section number"),
    (r"\bsee (?:the )?(?:Discussion|Results|Methods|section) below\b",
     "forward pointer — reorder so the reader has it when needed"),
    # 'not X but Y' writerly construction — prefer a plain declarative.
    (r"\bnot\b[^.,;]{1,40}\bbut (?:rather|instead)\b",
     "'not X but Y' — state Y plainly"),
    (r"\brather than a\b", "writerly contrast — a plain declarative usually reads clearer"),
    (r"매우 중요한 역할을", "막연한 중요성 — 무엇을 하는지 서술"),
    (r"아무리 강조해도 지나치지 않", "상투구 — 삭제"),
    (r"할 수 있을 것으로 사료된다", "완곡 남발 — 단정하거나 근거 제시"),
]
_STYLE_TELLS = [(re.compile(p, re.I), why) for p, why in _STYLE_TELLS]

# Rhetorical / AI-favored words that read as filler when repeated — flagged when
# one appears >= _RHETORICAL_MAX times across the manuscript (a PI bounced
# "vetted" used 6x). Domain nouns legitimately repeat, so this is a CURATED list
# of non-domain rhetorical words only, to keep false positives near zero.
_RHETORICAL = {
    "vetted", "robust", "robustly", "leverage", "leverages", "leveraged",
    "delve", "seamless", "seamlessly", "comprehensive", "comprehensively",
    "nuanced", "intricate", "pivotal", "crucial", "crucially", "notably",
    "importantly", "arguably", "meticulous", "meticulously", "underscore",
    "underscores", "underscoring", "showcase", "showcases", "myriad",
    "furthermore", "moreover", "additionally",
}
_RHETORICAL_MAX = 4

# Em-dash (U+2014) or a double-hyphen used as one. NOT an en-dash (– U+2013,
# legitimate numeric range) or a minus (− U+2212). Advisory — many journal
# reviewers read em-dashes as informal.
_EM_DASH = re.compile(r"—|(?<=\w)--(?=\w)|(?<=\w) -- (?=\w)")

# Bare comparatives that hide WHAT varies (size? count? length?) — advisory.
# Only flagged when NOT part of an explicit "… than …" comparison (checked in
# code): "a larger set" fires; "higher than the 2-fold cutoff" does not.
_VAGUE_COMPARATIVE = re.compile(
    r"\b(larger|bigger|smaller|greater|higher|lower)\b", re.I)


def _is_vague_comparative(sent: str, m: "re.Match") -> bool:
    """True if the comparative isn't resolved by a 'than …' clause soon after."""
    tail = sent[m.end():m.end() + 40].lower()
    return " than " not in tail and not tail.lstrip().startswith("than ")

# Which canonical sections each check applies to.
# ── heavy subject: a long noun phrase before the main verb ────────────────
# "이제 글을 읽기 힘든 이유를 알았다. 주어를 니가 너무 길게 뽑네" — a PI, on
# lint-clean prose (feedback c24501bdf365). Every term defined, every number
# scaled; the defect was only the order of the words, and a model produces it
# systematically because packing the qualifications in front of the verb is
# the shortest way to make one sentence carry everything. Two details decide
# whether the rule finds anything: a relative marker before the main verb
# consumes the next finite verb (else "Structure whose introns WERE carried
# ... is confirmed" reports a 3-word subject), and a leading adverbial closed
# by a comma is not the subject ("Because it learns ..., GeneMark-ETP
# detects" reads fine).
_HEAVY_SUBJECT_WORDS = 12
_ADVERBIAL_LEAD = re.compile(
    r"^(?:because|although|though|when|whenever|while|if|unless|after|before|since|as|once|"
    r"in|on|at|for|with|within|without|across|under|over|among|between|given|using|following|"
    r"to|despite|during|unlike|like|here|thus|hence|finally|overall|however|therefore|"
    r"moreover|first|second|third|next|then|instead|by|from|of|beyond|throughout|per|"
    r"consistent|compared|relative|according|based|where|beginning|starting|except|notably|"
    r"importantly|specifically|together|conversely|similarly|in\s+contrast)\b", re.I)
_RELATIVE_MARKER = re.compile(r"^(?:that|which|whose|who|whom|where|when)$", re.I)
_AUX_VERB = re.compile(
    r"^(?:is|are|was|were|has|have|had|does|do|did|can|could|may|might|must|shall|should|"
    r"will|would|cannot|isn't|aren't|wasn't|weren't|doesn't|don't|didn't)$", re.I)
_VERB_STEMS = (
    "occur require detect learn show indicate reveal suggest confirm score measure use provide "
    "yield contain produce remain increase decrease differ reduce improve allow represent "
    "correspond depend result lead cause affect include exclude form give take make find report "
    "compare exhibit display reach exceed match fail account appear become follow precede achieve "
    "obtain perform apply define describe place put set return hold carry support need lack retain "
    "recover generate predict estimate identify assign classify cluster map align share tend vary "
    "range span cover drop rise fall grow change contribute enable capture drive occupy involve "
    "emerge propose revise explain determine limit constrain distinguish separate combine collect "
    "sample select filter remove add count report record note mean imply argue assume treat consider "
    "reflect mark flag call name label present offer serve act rely rest lie stand come go run work "
    "hold keep leave begin start end stop continue seem prove turn bring pass raise lower highlight "
    "underlie outperform recapitulate replicate reproduce validate verify test evaluate assess rank "
    "sort order group split merge join link connect map bind encode express regulate mediate "
    "modulate inhibit activate suppress enhance promote trigger induce"
).split()
def _verb_forms(stems: list[str]) -> set[str]:
    out: set[str] = set()
    for s in stems:
        out.add(s)
        out.add(s + "es" if s.endswith(("s", "x", "sh", "ch")) else (s[:-1] + "ies" if s.endswith("y") and s[-2] not in "aeiou" else s + "s"))
        out.add(s + "d" if s.endswith("e") else (s[:-1] + "ied" if s.endswith("y") and s[-2] not in "aeiou" else s + "ed"))
    return out
_FINITE_VERBS = _verb_forms(_VERB_STEMS)


_FUNCTION_WORDS = set(
    "the a an this these those that which whose who whom where when in on at for with within without "
    "across under over among between of to from by as than and or but nor so yet because although "
    "though while if unless after before since once given using following despite during unlike like "
    "not never also still only both either neither all each every some any no such more most less very "
    "too per via toward towards into onto upon about against through throughout beyond except".split())
_RELATIVE_OPENERS = {"the", "a", "an", "this", "these", "those", "it", "they", "we", "he", "she", "i", "you"}


_IRREGULAR_PAST = set(
    "ran found gave took made built led held kept left began became came went got had did was were "
    "saw set put rose fell grew drove chose wrote read met lost won bound split cut hit brought thought "
    "taught caught sought bought fed bred spread shed drew threw knew sold told paid said meant sent "
    "spent dealt felt slept swept stood understood withstood arose broke spoke woke froze stole rode "
    "strove bled sped hid slid bit lit quit hung stuck struck swung flung clung sprang sang rang drank "
    "sank shrank swam forgot lay laid shown shrunk".split())
_SUBJECT_PRONOUNS = {"it", "we", "they", "he", "she", "i", "you", "this", "these", "those", "that", "which", "who", "what"}
_POST_NOUN_PREP = {"by", "to", "with", "from", "in", "on", "at", "as", "for", "into", "onto", "under", "over", "across", "against", "through", "via"}
_PAREN = re.compile(r"\([^()]*\)|\[[^\[\]]*\]")
_CLAUSE_SPLIT = re.compile(r"[;:]|,\s+(?=(?:and|but|so|because|while|then|whereas|although)\b)", re.I)
_LEAD_COMMA = re.compile(r",(?!\d)")        # a comma, but not the one inside 5,686
_ASIDE = re.compile(r",\s*(?:or|and|but)\s[^,]*,")   # ", or revises a coding boundary," carries no main verb


def _heavy_subject(sent: str) -> dict | None:
    """The first clause whose main verb comes after more than
    _HEAVY_SUBJECT_WORDS words, or None. English prose only.

    What is NOT the main verb (feedback 52369b261936, six misparses in
    seven findings): a participle after a noun and before a preposition
    ("proteins ALIGNED to", "genes, MATCHED by"), a verb inside a relative
    clause, anything after a colon or semicolon (its own clause, measured
    on its own), and a verb-form right after an auxiliary. What is not the
    subject: a parenthetical ("(13,962 genes / 30,752 transcripts)") and a
    leading adverbial — closed by a comma, or, with no comma, ending where
    the subject pronoun starts ("Against the annotation IT recovered")."""
    if not re.search(r"[A-Za-z]{3,}", sent) or re.search(r"[가-힣]", sent):
        return None
    sent = _PAREN.sub(" ", sent)
    for clause in _CLAUSE_SPLIT.split(sent):
        clause = clause.strip()
        if not clause:
            continue
        if _ADVERBIAL_LEAD.match(clause):
            m = _LEAD_COMMA.search(clause)
            if m and len(clause[:m.start()].split()) <= 20:
                clause = clause[m.end():].strip()
            else:
                # no comma: the adverbial runs up to the subject pronoun
                toks = clause.split()
                for k, t in enumerate(toks[1:16], start=1):
                    if t.lower() in _SUBJECT_PRONOUNS and t.lower() not in ("that", "which", "who", "what"):
                        clause = " ".join(toks[k:]); break
        aside: set[int] = set()
        for m in _ASIDE.finditer(clause):
            before = len(re.findall(r"[A-Za-z][A-Za-z'\-]*|\d[\d.,%]*", clause[:m.start()]))
            inside = len(re.findall(r"[A-Za-z][A-Za-z'\-]*|\d[\d.,%]*", m.group(0)))
            aside.update(range(before, before + inside))
        words = re.findall(r"[A-Za-z][A-Za-z'\-]*|\d[\d.,%]*", clause)
        if len(words) <= _HEAVY_SUBJECT_WORDS:
            continue
        pending = 0
        for i, w in enumerate(words):
            lw = w.lower()
            prev = words[i - 1].lower() if i else ""
            nxt = words[i + 1].lower() if i + 1 < len(words) else ""
            if i in aside:
                continue
            if _RELATIVE_MARKER.match(lw):
                pending += 1
                continue
            if i and lw in _RELATIVE_OPENERS and prev not in _FUNCTION_WORDS \
                    and prev not in _FINITE_VERBS and prev not in _IRREGULAR_PAST and not _AUX_VERB.match(prev) \
                    and not prev.endswith(("ing", "ed")):
                pending += 1          # a reduced relative: "libraries THE catalogue was …"
                continue
            after_aux = bool(_AUX_VERB.match(prev)) or prev in ("not", "to", "never", "also", "still", "only")
            past = lw.endswith("ed") and (lw in _FINITE_VERBS or lw in _IRREGULAR_PAST)
            # "proteins aligned to", "genes matched by": a participle on a noun
            participle = (past and i > 0 and prev not in _SUBJECT_PRONOUNS and prev not in _FUNCTION_WORDS
                          and not _AUX_VERB.match(prev) and nxt in _POST_NOUN_PREP
                          and not re.match(r"^(?:the|a|an)$", words[i - 2].lower() if i >= 2 else ""))
            finite = ((bool(_AUX_VERB.match(lw)) or lw in _FINITE_VERBS or lw in _IRREGULAR_PAST)
                      and not after_aux and not participle
                      and prev not in ("the", "a", "an", "this", "these", "those", "of"))
            if not finite:
                continue
            if pending:
                pending -= 1          # the embedded clause's own verb
                continue
            if i > _HEAVY_SUBJECT_WORDS:
                return {"words": i, "subject": " ".join(words[:i])[:160], "verb": w}
            break
    return None


# ── deictics with no named referent; facts deferred to elsewhere ────────────
# "의미가 헷갈리는건 니가 대명사나 용어/은어를 막 쓰기 때문이거든" (feedback
# a70583df0346). The author always knows what 그것 refers to, so re-reading
# confirms rather than catches; and `it`/`this`/`that` as a sentence subject
# reads fluent and passed every check here. Deterministic halves only: a
# Korean sentence that opens on a demonstrative and names nothing (no
# numeral, no Latin term), and an English sentence whose subject is a bare
# demonstrative while the previous sentence offered two or more candidate
# antecedents — under-determined whichever one the author meant.
_KO_DEICTIC_OPEN = re.compile(
    r"^(?:(?:그런데|그리고|하지만|그러나|또한|즉|따라서|결국|그래서)\s*)?"
    r"(?:(?:이|그|저)\s?(?:것|게|사실|점|경우|수치|값|결과|차이|현상)|여기서|거기서|이때|그때|이것이|그것이|이게|그게)")
_EN_DEICTIC_OPEN = re.compile(
    # a bare demonstrative SUBJECT: the next word is a verb (an auxiliary, or
    # a 3rd-person -s / past -ed form), not a noun as in "This model …"
    r"^(?:This|That|It|These|Those)\s+(?:is|was|are|were|has|have|had|does|did|can|could|will|would|"
    r"may|might|must|should|[a-z]{2,}(?:s|ed))\b")
_EN_CANDIDATE = re.compile(r"\b(?:the|a|an|this|these|those|our|their|its|each|every)\s+(?:[a-z-]+\s+){0,2}[a-z-]{3,}|\b[A-Z][A-Za-z0-9-]{2,}", re.I)
_DEFERRED = [
    (re.compile(r"\b(?:as (?:noted|mentioned|described|discussed|shown|stated) (?:above|earlier|previously|before)|"
                r"as we (?:will|shall) see|(?:described|discussed|explained|shown) (?:below|later)|"
                r"later in this (?:section|paper|talk)|will become (?:clear|important|apparent)|"
                r"(?:this|that) (?:point|fact|distinction) (?:matters|becomes important) (?:later|below)|"
                r"we (?:return|come back) to this)\b", re.I),
     "the fact itself, here — a section that must stand alone cannot send the reader elsewhere"),
    (re.compile(r"(?:앞서\s?(?:말했|언급했|보았|설명했)듯이|전술한|후술하|(?:뒤에서|아래에서|나중에)[^.。]{0,24}?(?:중요해|다시|설명|다루|보겠))"),
     "여기에서 그 사실을 바로 말할 것 — 청중은 앞뒤로 넘길 수 없고, 섹션은 홀로 서야 한다"),
]


# A short Korean line that stands alone — a heading, a question, a one-line
# claim — with no case particle at all names neither who nor what. Korean
# drops what the context restores, and a heading has no context (feedback
# 611d981eccce: 16 of 31 slides). Predicate lines only: a noun-phrase title
# has no verb to want a subject.
_KO_PARTICLE = re.compile(r"[가-힣](이|가|은|는|을|를|께서|에서는)(?=\s|$|[,.?!])")
# ㅂ니다 is a jamo and never matches a composed syllable (집니다, 릅니다):
# any …니다 is a polite predicate ending.
_KO_PREDICATE_END = re.compile(r"(?:는가|습니까|입니까|니까|나요|가요|는지)\s*\??$|니다\.?$|\?$")


def _ko_omitted_argument(sent: str) -> str | None:
    s = sent.strip()
    if not re.search(r"[가-힣]", s) or len(s) > 24 or len(s) < 4:
        return None
    if not _KO_PREDICATE_END.search(s):
        return None
    if _KO_PARTICLE.search(s):
        return None
    return "a predicate line with no subject or object marked (이/가/은/는/을/를) — say who and what; a heading has no sentence before it to restore them from"


def _unnamed_referent(sent: str, prev: str | None) -> str | None:
    """Why this sentence points at something it does not name, or None."""
    if _KO_DEICTIC_OPEN.match(sent):
        if not re.search(r"\d|[A-Za-z]{2,}|[「『\"“][^」』\"”]+[」』\"”]", sent):
            return "opens on a demonstrative (이/그/거기서…) and names nothing — say which number, which term"
        return None
    if _EN_DEICTIC_OPEN.match(sent):
        if prev is None:
            return "opens on a bare 'this/that/it' with no sentence before it — name the referent"
        candidates = {m.group(0).lower() for m in _EN_CANDIDATE.finditer(prev)}
        if len(candidates) >= 2:
            return (f"'{sent.split()[0]}' could point at {len(candidates)} things in the previous "
                    "sentence — name the one you mean")
    return None


_METHODS_KEYS = {"methods", "materials", "materials_and_methods", "methods_and_materials"}
_RESULTS_KEYS = {"results"}


def _strip_markdown(body: str, *, drop_quotes: bool = False) -> str:
    """Drop code fences, tables, headings, images/links, HTML, citation tokens —
    keep only prose so sentence checks don't trip on structure.

    `drop_quotes` additionally removes lines that are predominantly an italic
    quotation. Used for correspondence, where by convention those lines are the
    REVIEWER's verbatim words: they are evidence, not our prose, and we do not get
    to edit them, so no check should fire on them."""
    text = body or ""
    text = re.sub(r"```.*?```", " ", text, flags=re.S)      # code fences
    text = re.sub(r"`[^`]*`", " ", text)                      # inline code
    out_lines = []
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("#") or s.startswith("|") or s.startswith(">"):
            continue                                          # heading / table / quote
        if drop_quotes and _is_quoted_source(s):
            continue                                          # someone else's sentence
        if re.match(r"^[-*+]\s|^\d+\.\s", s):                 # list marker → keep text
            s = re.sub(r"^[-*+]\s|^\d+\.\s", "", s)
        out_lines.append(s)
    text = " ".join(out_lines)
    text = re.sub(r"!?\[[^\]]*\]\([^)]*\)", " ", text)        # images / links
    text = re.sub(r"\{doi:[^}]*\}|\{cite:[^}]*\}", " ", text)  # citation tokens
    text = re.sub(r"<[^>]+>", " ", text)                      # html (<br> etc.)
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def _sentences(text: str) -> list[str]:
    """Split cleaned prose into sentences (EN . ! ? and KO endings)."""
    parts = re.split(r"(?<=[.!?])\s+|(?<=다\.)\s+|(?<=요\.)\s+", text)
    return [p.strip() for p in parts if len(p.strip()) > 1]


def _tokens(sentence: str) -> list[str]:
    """Normalised word tokens (keep Latin + Korean + digits)."""
    s = sentence.lower()
    return re.findall(r"[0-9a-z가-힣]+", s)


def _jaccard(a: set, b: set) -> float:
    if not a or not b:
        return 0.0
    inter = len(a & b)
    return inter / len(a | b)


# A token with at least two capitals: DNA, qPCR, LoRA, scRNA, SNPs. Plain
# capitalised words (Methods, Korea) have one and are not abbreviations.
_ACRONYM = re.compile(r"\b[A-Za-z0-9]{2,8}\b")


def _acronyms(text: str) -> set[str]:
    out = set()
    for m in _ACRONYM.finditer(text):
        tok = m.group(0)
        if tok.endswith("s") and sum(c.isupper() for c in tok[:-1]) >= 2:
            tok = tok[:-1]                       # SNPs → SNP
        if sum(c.isupper() for c in tok) >= 2 and not tok.isdigit():
            out.add(tok)
    return out


def _defined_after_abstract(sections: list[dict]) -> list[dict]:
    """Acronyms used in the abstract whose parenthetical expansion `… (ACR)`
    first appears in a later section and nowhere in the abstract."""
    ordered = sorted(sections, key=lambda x: (x.get("sort_order") is None, x.get("sort_order") or 0))
    abstract = next((x for x in ordered if (x.get("key") or "") == "abstract"), None)
    if abstract is None:
        return []
    a_body = abstract.get("body") or ""
    used = _acronyms(a_body)
    if not used:
        return []
    out: list[dict] = []
    for acr in sorted(used):
        expanded_here = re.search(r"\w[^()\n]{2,80}\(" + re.escape(acr) + r"s?\)", a_body)
        if expanded_here:
            continue
        for sec in ordered:
            if sec is abstract:
                continue
            body = sec.get("body") or ""
            m = re.search(r"([^()\n.]{3,80}?)\s*\(" + re.escape(acr) + r"s?\)", body)
            if m:
                out.append({
                    "kind": "defined_after_abstract", "section": abstract.get("title") or "Abstract",
                    "match": acr, "defined_in": sec.get("title") or sec.get("key"),
                    "note": f"'{acr}' is used in the abstract and expanded only in "
                            f"{sec.get('title') or sec.get('key')} ('{m.group(1).strip()[-60:]} ({acr})'); "
                            f"the abstract's reader never gets there — expand it on first use",
                    "sentence": next((sn for sn in re.split(r"(?<=[.!?])\s+", a_body) if acr in sn), "")[:180],
                })
                break
    return out


_MAX_DECISIONS = 10
_MAX_PER_DECISION = 5


def _decision_pairs(state, sections: list[dict]) -> dict:
    """Active decisions and the sections written before each one.

    Bounded and best-effort: a lint must not fail because the decision store
    is unreachable, and a project with a hundred decisions must not turn this
    reply into the longest thing in it.
    """
    try:
        from . import discussion as _discussion
        decisions = [d for d in _discussion.list_decisions(state)
                     if not d.get("superseded_by")]
    except Exception:
        return {"active": 0, "items": []}
    if not decisions:
        return {"active": 0, "items": []}
    items = []
    for d in decisions[:_MAX_DECISIONS]:
        decided_at = d.get("decided_at") or ""
        # The same judgement record_decision makes, over this paper's
        # sections: at least two of the decision's own words, none of them a
        # word most sections share.
        written = {sec.get("key"): sec.get("body") or "" for sec in sections
                   if (sec.get("word_count") or 0)}
        discussing = _discussion.sections_discussing(
            written, text=d.get("text") or "", rationale=d.get("rationale"))
        before = []
        for sec in sections:
            hits = discussing.get(sec.get("key"))
            if not hits:
                continue
            updated = sec.get("updated_at") or ""
            if decided_at and updated and updated >= decided_at:
                continue      # already revised since this was decided
            before.append({"section": sec.get("key"), "mentions": hits[:5]})
        if before:
            items.append({
                "decision_id": d.get("decision_id"),
                "text": (d.get("text") or "")[:200],
                "decided_at": decided_at or None,
                "sections_not_revised_since": before[:_MAX_PER_DECISION],
            })
    return {
        "active": len(decisions),
        "items": items,
        "note": ("each listed section discusses what the decision is about and "
                 "has not been edited since it was recorded — read the pair; "
                 "nothing here checks whether the prose complies"),
    }


def terminology_report(state, slug: str, *, bundle: dict | None = None) -> dict:
    """One thing, one name — what a program can say about it (terminology.py).

    `glossary` is None when none is declared, which is NOT "consistent": the
    declared check did not run. `error` set means nothing here ran at all.
    """
    from . import figures as _figures_mod
    from . import tables as _tables_mod
    from . import terminology as _terminology

    bundle = bundle or _papers.get_paper_state(state, slug)
    sections = bundle["sections"]
    glossary = (bundle.get("paper") or {}).get("glossary") or []
    try:
        items = []
        for table in _tables_mod.list_tables(state, slug, supplementary=None):
            items.append({"item": f"Table {table.get('table_number')}", "text": "\n".join(
                str(table.get(field) or "") for field in ("title", "caption", "legend", "content"))})
        for figure in _figures_mod.list_figures(state, slug, supplementary=None):
            items.append({"item": f"Figure {figure.get('figure_number')}", "text": "\n".join(
                str(figure.get(field) or "") for field in ("title", "caption", "legend"))})
        found = _terminology.variant_findings(sections, glossary, items)
        candidates = _terminology.candidate_groups(sections)
    except Exception as exc:  # noqa: BLE001 — a check that cannot run says so
        return {"glossary": len(glossary) or None, "variants": [], "contrasted": [],
                "by_term": {}, "candidates": [], "total": 0, "examined": None,
                "error": f"{type(exc).__name__}: {exc}"}
    return {
        "glossary": len(glossary) or None,
        "variants": found["variants"],
        "contrasted": found["contrasted"],
        "by_term": found["by_term"],
        "candidates": candidates,
        "total": found["total"],
        "examined": found["examined"],
    }


def lint_manuscript(state, slug: str) -> dict:
    """Return QA warnings for a paper's sections:

    {duplication: [...], section_leakage: [...], style: [...],
     summary: {total, by_kind}}

    Empty lists everywhere == a clean manuscript.
    """
    bundle = _papers.get_paper_state(state, slug)
    sections = bundle["sections"]
    paper = bundle.get("paper") or {}

    # Captions/legends are prose too. Run the sibling lint and fold a summary in
    # so this tool's `clean` cannot mean "clean, except where I did not look".
    from . import legend_lint as _legend_lint
    _legends = _legend_lint.lint_legends(state, slug)
    _examined = _legends["summary"].get("examined") or {}
    display_items = {
        "total": _legends["summary"]["total"],
        # Zero means the legend checks had nothing to read — which is not the
        # same as "the legends are fine", and `clean` used to say the latter.
        "examined_count": (_examined.get("figures", 0) + _examined.get("tables", 0)),
        "warn": _legends["summary"]["warn"],
        "info": _legends["summary"]["info"],
        "items": [
            {"item": f["item"], "level": f["level"], "flags": f["flags"],
             "word_count": f["word_count"]}
            for f in _legends["findings"]
        ],
        "detail": "run lint_legends(slug) for the offending sentences",
    }

    # A number in a sentence that cites a table or figure is IN that item —
    # see cited_numbers.py for the rule and for why only the provable part is
    # counted. Letters are skipped: a response letter quotes the manuscript's
    # numbers at a reviewer, it does not report them.
    from . import cited_numbers as _cited_numbers
    from . import figures as _figures_mod
    from . import tables as _tables_mod
    try:
        _all_tables = _tables_mod.list_tables(state, slug, supplementary=None)
        _all_figures = _figures_mod.list_figures(state, slug, supplementary=None)
        cited = _cited_numbers.cited_number_findings(
            [sec for sec in sections
             if not _doc_profile.is_correspondence(sec.get("key", ""), paper)],
            _all_tables, _all_figures)
    except Exception as exc:  # noqa: BLE001 — a check that cannot run says so
        cited = {"derived_not_printed": [], "not_in_table": [], "check_on_figure": [],
                 "unknown_items": [], "examined": None, "total": 0,
                 "error": f"{type(exc).__name__}: {exc}"}

    # One thing under several names (terminology.py): the declared variants
    # count; the names that merely share a word are a list.
    terms = terminology_report(state, slug, bundle=bundle)

    # Which sections are correspondence. The section KEY is checked first, but a
    # letter is often its own paper, and then its keys are structural rather than
    # type-declaring — a real response letter came back with `opening`,
    # `reviewer1_major`, `reviewer2`, a cover letter with `letter`. Key matching
    # alone therefore classified every one of them as manuscript and the profile
    # never engaged on the documents it exists for, so the paper decides when the
    # key does not. See doc_profile.resolve_kind.
    corr_by_key = {
        sec.get("key", ""): _doc_profile.is_correspondence(sec.get("key", ""), paper)
        for sec in sections
    }

    # Flatten to (section_key, section_title, sentence, token_set) once.
    sents: list[tuple[str, str, str, set]] = []
    # The same sentences WITHOUT the duplication token floor. `sents` exists for
    # near-duplicate matching, which needs a minimum length to mean anything, and
    # every later rule reused it — so a short sentence passed every check. The
    # shortest sentences are the dangerous ones for the defensive-aside rule:
    # "MDSearch was not benchmarked." is four tokens and is the canonical case.
    all_sents: list[tuple[str, str, str]] = []
    unresolved: list[dict] = []
    math_prose: list[dict] = []
    # Whether the manuscript uses the real convention ANYWHERE, which decides
    # how a bare `[12]` should be read.
    tokens_used = any(
        re.search(r"\{(?:doi|cite|ref):", sec.get("body", "") or "")
        for sec in sections)
    heading_hits: list[dict] = []
    for sec in sections:
        key = sec.get("key", "")
        title = sec.get("title", key)
        for syntax, match in _foreign_citations(sec.get("body", ""), tokens_used):
            unresolved.append({
                "kind": "foreign_citation_syntax", "section": title,
                "token": match, "syntax": syntax,
                "note": (
                    f"{match} is {syntax} citation syntax, which this project "
                    "does not resolve — citations are {doi:10.…} when a DOI "
                    "exists and {cite:key} when one does not. Nothing about "
                    "this looks broken: it renders as literal text, the "
                    "numbering pass does not see it, and validate_references "
                    "has no occurrence to check, so the paper reads as cited "
                    "and exports with no bibliography entry for it."),
            })
        for span in _dollar_math.spans(sec.get("body", "")):
            why = None if span.display else _dollar_math.looks_like_prose(span.content)
            if why:
                written = (sec.get("body") or "")[span.start:span.end]
                math_prose.append({
                    "kind": "prose_in_math", "section": title,
                    "span": written if len(written) <= 160 else written[:157] + "…",
                    "note": (
                        f"this is printed as a formula ({why} between two `$`): italic, "
                        "spaces removed, and any ** inside it shown as asterisks — in the "
                        "exported file as well as on the dashboard. If the `$` are dollar "
                        "signs, write the amounts in words (2,400달러, USD 2,400) or escape "
                        "each sign as \\$. If it is a formula, put its words in \\text{…}"),
                })
        for tok in _unresolved_tokens(sec.get("body", "")):
            unresolved.append({
                "kind": "unresolved_token", "section": title, "token": tok,
                "note": ("no resolver handles this token — citations are "
                         "{doi:10.…} when a DOI exists and {cite:key} when one "
                         "does not; display items are {fig:N}/{tab:N}. It will "
                         "vanish from the export instead of failing"),
            })
        body = _strip_markdown(sec.get("body", ""), drop_quotes=corr_by_key.get(key, False))
        for sent in _sentences(body):
            toks = _tokens(sent)
            all_sents.append((key, title, sent))
            if len(toks) >= _DUP_MIN_TOKENS:
                sents.append((key, title, sent, set(toks)))
        # Headings and short standalone lines never reach the sentence loop
        # (under the duplication token floor); the one rule about them runs
        # here. Korean only.
        for line in (sec.get("body") or "").splitlines():
            text = line.strip().lstrip("#").strip()
            why = _ko_omitted_argument(text)
            if why and len(_tokens(text)) < _DUP_MIN_TOKENS:
                heading_hits.append({"kind": "omitted_argument", "section": title, "note": why,
                                     "sentence": text[:180]})

    # ── 1. duplication (near-duplicate sentences, any two sections/positions) ──
    duplication: list[dict] = []
    suppressed: list[dict] = []
    seen_pairs: set = set()
    for i in range(len(sents)):
        ki, ti, si, tsi = sents[i]
        for j in range(i + 1, len(sents)):
            kj, tj, sj, tsj = sents[j]
            sim = _jaccard(tsi, tsj)
            if sim >= _DUP_JACCARD:
                pair_key = (min(si, sj), max(si, sj))
                if pair_key in seen_pairs:
                    continue
                seen_pairs.add(pair_key)
                # "Say it once" is a MANUSCRIPT rule. A response/cover letter
                # restating what the manuscript now says is doing its job — the
                # recipient is deciding whether a point was met, so the letter
                # tells them and points. Flagging it pushes the document the wrong
                # way. Recorded rather than dropped, so the exemption is auditable
                # if it is ever wrong.
                #
                # Scoped to DIFFERENT sections: repetition ACROSS documents that
                # involves correspondence is expected (a cover letter and a
                # response letter also legitimately overlap — different readers),
                # but a letter repeating itself is plain redundancy, and a letter
                # that pads is a defect in its own right.
                if ki != kj and (corr_by_key.get(ki, False)
                                 or corr_by_key.get(kj, False)):
                    suppressed.append({
                        "kind": "duplicate_sentence", "sections": sorted({ti, tj}),
                        "why": ("correspondence restating the manuscript is expected "
                                "— 'say it once' applies to the manuscript body"),
                    })
                    continue
                duplication.append({
                    "kind": "duplicate_sentence",
                    "cross_section": ki != kj,
                    "sections": sorted({ti, tj}),
                    "similarity": round(sim, 2),
                    "a": si[:200], "b": sj[:200],
                    "note": ("near-identical sentence " +
                             (f"in {ti} and {tj}" if ki != kj else f"twice in {ti}") +
                             " — state each fact once, in its home section"),
                })
    duplication.sort(key=lambda d: (-d["cross_section"], -d["similarity"]))

    # ── 2. section leakage ────────────────────────────────────────────────────
    leakage: list[dict] = []
    for key, title, sent, _t in sents:
        if key in _METHODS_KEYS and _result_cue(sent):
            if _analysis_plan(sent):
                # Recorded, not dropped: the exemption stays auditable, and an
                # unfixable warning must not sit in the bucket that gates
                # `clean` — a gate that can never close teaches everyone to
                # wave the list through, which costs more than the noise.
                suppressed.append({
                    "kind": "results_in_methods", "section": title,
                    "sentence": sent[:180],
                    "why": ("states the statistical test and its significance "
                            "level — an analysis plan belongs in Methods"),
                })
            else:
                leakage.append({
                    "kind": "results_in_methods", "section": title,
                    "sentence": sent[:220],
                    "note": ("a finding/statistic in Methods — Methods states what "
                             "you DID (past tense, procedures); move results to "
                             "Results"),
                })
        elif key in _METHODS_KEYS and (mm := _measured_magnitude(sent)):
            leakage.append({
                "kind": "measurement_in_methods", "section": title,
                "match": mm.group(0)[:80], "sentence": sent[:220],
                "note": ("a MEASURED magnitude in Methods (size/time/memory/fold) — "
                         "Methods describes the benchmark, Results reports what it "
                         "measured; move the number and cite the table"),
            })
        elif key in _RESULTS_KEYS and _METHOD_CUES.search(sent):
            leakage.append({
                "kind": "methods_in_results", "section": title, "sentence": sent[:220],
                "note": ("procedure detail in Results — Results states what you "
                         "FOUND; move the how-to to Methods"),
            })

    # ── 2b. a number that lives in Methods and in a display item, but not in
    #        Results. No NLP: if the value is important enough to tabulate and it
    #        is stated in Methods while Results never mentions it, the result is
    #        simply in the wrong section. This is what actually happened —
    #        52.1 ± 8.5 s and 88 minutes sat in Methods and in Table 2, with zero
    #        occurrences in Results, and the benchmark answered a reviewer's major
    #        point. ────────────────────────────────────────────────────────────
    methods_text = " ".join(s for k, _t, s, _x in sents if k in _METHODS_KEYS)
    results_text = " ".join(s for k, _t, s, _x in sents if k in _RESULTS_KEYS)
    if methods_text and results_text:
        display_text_parts: list[str] = []
        try:
            for fig in _list_figures(state, slug, supplementary=None):
                display_text_parts += [str(fig.get("caption") or ""),
                                       str(fig.get("legend") or "")]
            for tbl in _list_tables(state, slug, supplementary=None):
                display_text_parts += [str(tbl.get("caption") or ""),
                                       str(tbl.get("legend") or ""),
                                       str(tbl.get("content") or "")]
        except Exception:      # display items are optional context, never fatal
            display_text_parts = []
        display_nums = _numbers(" ".join(display_text_parts))
        methods_sents = [s_ for k_, _t, s_, _x in sents if k_ in _METHODS_KEYS]
        every_num, name_bound = _partition_numbers(methods_sents)
        orphaned = sorted((every_num & display_nums) - _numbers(results_text))
        real: list[str] = []
        for num in orphaned:
            why = None
            if num in _ALPHA_LEVELS:
                why = ("a conventional significance threshold, not a measured "
                       "value — stating it is what Methods is for")
            elif num in name_bound:
                why = ("part of an instrument/product name, not a measurement — "
                       "it cannot appear in Results")
            if why:
                suppressed.append({"kind": "result_only_in_methods",
                                   "value": num, "why": why})
            else:
                real.append(num)
        for num in real[:10]:
            leakage.append({
                "kind": "result_only_in_methods", "value": num,
                "note": (f"{num} appears in Methods and in a figure/table, but "
                         f"never in Results — a measured value important enough to "
                         f"tabulate belongs in Results; Methods should describe how "
                         f"it was obtained"),
            })

    # ── 3. style tells + run-on sentences ─────────────────────────────────────
    style: list[dict] = list(heading_hits)
    prev_key: str | None = None
    prev_sent: str | None = None
    for key, title, sent, _t in sents:
        prev = prev_sent if prev_key == key else None
        prev_key, prev_sent = key, sent
        why = _unnamed_referent(sent, prev)
        if why:
            style.append({"kind": "unnamed_referent", "section": title, "note": why,
                          "sentence": sent[:180]})
        why = _ko_omitted_argument(sent)
        if why:
            style.append({"kind": "omitted_argument", "section": title, "note": why,
                          "sentence": sent[:180]})
        for rx, why in _DEFERRED:
            m = rx.search(sent)
            if m:
                style.append({"kind": "deferred_fact", "section": title, "match": m.group(0),
                              "note": why, "sentence": sent[:180]})
                break
        for rx, why in _STYLE_TELLS:
            m = rx.search(sent)
            if m:
                style.append({"kind": "style_tell", "section": title,
                              "match": m.group(0), "note": why, "sentence": sent[:180]})
        if len(re.findall(r"[A-Za-z]+", sent)) > _LONG_SENTENCE_WORDS:
            style.append({"kind": "run_on", "section": title,
                          "words": len(re.findall(r"[A-Za-z]+", sent)),
                          "note": f"sentence > {_LONG_SENTENCE_WORDS} words — split it",
                          "sentence": sent[:180]})
        heavy = _heavy_subject(sent)
        if heavy:
            style.append({"kind": "heavy_subject", "section": title, "words": heavy["words"],
                          "subject": heavy["subject"],
                          "note": (f"{heavy['words']} words before the main verb "
                                   f"'{heavy['verb']}' — move the qualification behind the verb, "
                                   "or split the sentence; the reader holds nothing until the verb"),
                          "sentence": sent[:180]})
        m = _VAGUE_COMPARATIVE.search(sent)
        if m and _is_vague_comparative(sent, m):
            style.append({"kind": "vague_comparative", "section": title,
                          "match": m.group(0),
                          "note": "ambiguous comparative — state exactly what varies "
                                  "(more isoforms? longer CDS? higher score?)",
                          "sentence": sent[:180]})
        for m in _DISPLAY_REF.finditer(sent):
            if not _outside_parentheses(sent, m.start()):
                continue
            # Parenthetical citation is a MANUSCRIPT convention: there a display
            # item is evidence for a claim. In a letter reporting what changed the
            # figures ARE the subject ("The submitted Figure 5 becomes the new
            # Figure 4"), and rewriting those sentences would destroy the
            # paragraph. 17 such findings landed on one real response letter.
            if corr_by_key.get(key, False):
                suppressed.append({
                    "kind": "prose_cross_reference", "section": title,
                    "match": m.group(0),
                    "why": ("correspondence may make a display item the subject — "
                            "parenthetical citation is a manuscript convention"),
                })
                continue
            style.append({
                "kind": "prose_cross_reference", "section": title,
                "match": m.group(0), "sentence": sent[:180],
                "note": ("cite a display item parenthetically — "
                         f"'… ({m.group(0)})', not woven into the sentence as a "
                         "noun phrase ('The resulting projection is "
                         f"{m.group(0)}')"),
            })
        # Estimator voice: correct in Methods (the estimator IS the subject there),
        # a readability failure anywhere else.
        if key not in _METHODS_KEYS:
            for rx, why in _ESTIMATOR_VOICE:
                m = rx.search(sent)
                if m:
                    style.append({"kind": "estimator_voice", "section": title,
                                  "match": m.group(0), "note": why,
                                  "sentence": sent[:180]})
        # Shipped WITH estimator_voice on purpose: fixing one by hand overshoots
        # into the other, and both were rejected in the same session.
        for rx, why in _COLLOQUIAL:
            m = rx.search(sent)
            if m:
                style.append({"kind": "colloquial_register", "section": title,
                              "match": m.group(0), "note": why,
                              "sentence": sent[:180]})
        if corr_by_key.get(key, False) and (m := _unattributed_reviewer_ref(sent)):
            style.append({
                "kind": "unattributed_reviewer_reference", "section": title,
                "match": m.group(0), "sentence": sent[:180],
                "note": (f"'{m.group(0)}' with nobody's name on it — this letter's own "
                         f"sections are numbered the same way, so write \"the "
                         f"reviewer's {m.group(0)}\" / \"Reviewer 1's "
                         f"{m.group(0)}\""),
            })
        for m in _EM_DASH.finditer(sent):
            style.append({"kind": "em_dash", "section": title, "match": m.group(0),
                          "note": "em-dash reads as informal to many reviewers — "
                                  "a single dash → comma (or colon if it introduces "
                                  "a list/definition); a paired aside → parentheses",
                          "sentence": sent[:180]})

    # Overused rhetorical words across the whole manuscript (count once).
    from collections import Counter
    word_counts: Counter = Counter()
    for _k, _t, sent, _toks in sents:
        for w in re.findall(r"[a-z]+", sent.lower()):
            if w in _RHETORICAL:
                word_counts[w] += 1
    for word, cnt in word_counts.items():
        if cnt >= _RHETORICAL_MAX:
            style.append({"kind": "overused_word", "word": word, "count": cnt,
                          "note": f"'{word}' used {cnt}x — vary or cut repeated "
                                  "rhetorical words"})

    # ── 3b. defined after the abstract ────────────────────────────────────────
    # An abbreviation the abstract uses and a LATER section expands — "(LoRA)"
    # after "low-rank adaptation" in Methods — so the abstract's reader, who
    # never reaches Methods, meets it undefined. Narrow on purpose: an acronym
    # nobody expands anywhere may be field-native (DNA, PCR) and is not judged
    # here; one the paper itself expands has said it needs expanding. The
    # general form of this defect (any undefined term) is a reader's job
    # (/cold-read), not a regex's (feedback a5423a3f59dd).
    for hit in _defined_after_abstract(sections):
        style.append(hit)

    # ── 4. insider context — prose framed from inside the authoring session ───
    insider: list[dict] = []
    for _key, title, sent, _t in sents:
        for rx, why in _INSIDER_CONTEXT:
            m = rx.search(sent)
            if m:
                insider.append({
                    "kind": "insider_context", "section": title,
                    "match": m.group(0), "note": why, "sentence": sent[:180],
                })

    # ── 5. defensive asides — a claim defended instead of reported ───────────
    defensive: list[dict] = []
    for _key, title, sent in all_sents:
        for rx, why in _DEFENSIVE_ASIDE:
            m = rx.search(sent)
            if m:
                defensive.append({
                    "kind": "defensive_aside", "section": title,
                    "match": m.group(0).strip(), "note": why, "sentence": sent[:180],
                })

    duplication = duplication[:_MAX_PER_KIND]
    defensive = defensive[:_MAX_PER_KIND]
    leakage = leakage[:_MAX_PER_KIND]
    style = style[:_MAX_PER_KIND]
    insider = insider[:_MAX_PER_KIND]
    unresolved = unresolved[:_MAX_PER_KIND]
    math_prose = math_prose[:_MAX_PER_KIND]
    total = (len(duplication) + len(leakage) + len(style) + len(insider)
             + len(defensive) + len(unresolved) + len(math_prose)
             + cited["total"] + terms["total"])
    # Derived from the text the checks actually read, not from the stored
    # `word_count`: that is a proxy, it can be absent or stale, and counting it
    # reported "nothing was read" for sections the lint had just scanned. A
    # covered set has to come from the input, not from a field beside it.
    bodies = [(sec.get("body") or "").strip() for sec in sections]
    sections_with_text = sum(1 for b in bodies if b)
    words_examined = sum(len(b.split()) for b in bodies)
    not_assessed: list[str] = []
    if not sections_with_text:
        not_assessed.append(
            f"no section has any text ({len(sections)} section(s) registered, "
            f"all empty) — the prose checks had nothing to read, so this is "
            f"not a clean manuscript")
    if not display_items["examined_count"]:
        not_assessed.append(
            "no figures or tables are registered — the caption/legend checks "
            "had nothing to read")
    if cited.get("error"):
        not_assessed.append(
            f"the cited-number check did not run ({cited['error']}) — numbers quoted "
            "beside a table or figure were NOT compared with it")
    elif cited["check_on_figure"]:
        not_assessed.append(
            f"{len(cited['check_on_figure'])} number(s) cite a figure and are not in its "
            "caption, legend or a cited table — whether each is printed on the plot cannot "
            "be read from here; they are listed in `cited_numbers.check_on_figure`")
    if terms.get("error"):
        not_assessed.append(
            f"the terminology check did not run ({terms['error']}) — whether one thing "
            "goes by several names was NOT checked")
    elif terms["glossary"] is None:
        groups = len(terms["candidates"])
        not_assessed.append(
            "no glossary is declared (set_paper_glossary), so whether one thing goes by "
            "several names was NOT checked — `terminology.variants` is empty because "
            "nothing was looked for. "
            + (f"`terminology.candidates` lists {groups} group(s) of names that share a "
               "word, as a place to look" if groups else
               "No two names used five times or more share a word"))
    if any(_doc_profile.is_correspondence(sec.get("key", ""), paper) for sec in sections):
        not_assessed.append(
            "this is a letter, and what it quotes was NOT compared with the manuscript — "
            "check_letter_quotes does that (a letter kept as its own paper has to be told "
            "which manuscript it answers for)")
    return {
        "slug": slug,
        "duplication": duplication,
        "section_leakage": leakage,
        "style": style,
        # Reader-frame problems, reported separately from `style` because they are
        # judgement calls the author must make: not every hit is guilty ("we
        # withdraw the original explanation" is fine — the reviewer read the
        # original). Advisory, never a gate.
        "insider_context": insider,
        # The largest defect class in the correction corpus, and the one a
        # revision re-creates while fixing something else: a clause that
        # defends, disclaims or pre-empts instead of reporting. Same judgement
        # character as insider_context — the fix is usually deletion, but "a
        # limitation stated once in the Discussion" is a legitimate hit.
        "defensive_aside": defensive,
        # Counts toward `total`, unlike insider_context: this is not a judgement
        # call. A token no resolver handles is a reference that will be missing
        # from the finished document, and export is where that becomes permanent.
        "unresolved_tokens": unresolved,
        # A sentence between two `$` that pandoc — and the dashboard, by the
        # same rule — prints as a formula. Counts toward `total`: the file
        # that is sent has it wrong. A `$` that is a dollar sign under that
        # rule ("US$ 2,400", "$20,000 and $30,000") is not listed; it prints
        # as written (tools/dollar_math.py).
        "prose_in_math": math_prose,
        # Findings a document-kind profile deliberately withheld. Surfaced rather
        # than dropped: a silent exemption makes the lint unauditable, and this
        # list is exactly what you would want to see if a profile were wrong.
        "suppressed_by_profile": suppressed[:_MAX_PER_KIND],
        # Captions and legends, from lint_legends. Included because this tool's
        # `clean` is the gate skills re-run until it goes true, and it used to
        # cover section text ONLY — so a manuscript whose figure legends restated
        # whole paragraphs of the synthesis reported "clean: 0 warnings"
        # (feedback 81d4a52c0212). Duplication does not stop being duplication
        # because it is under a figure, and a gate that cannot see half the prose
        # is the quiet failure this codebase keeps meeting. Summary only; the
        # per-sentence detail stays in lint_legends(slug).
        "display_items": display_items,
        # Numbers quoted beside a table or a figure, against that item.
        # `derived_not_printed` counts toward `total` — a fold, a percent
        # change, or a value that IS a column's sum or two cells' ratio, and
        # that the table does not print: the reader was left to calculate it.
        # `not_in_table` and `check_on_figure` are lists to read, not verdicts
        # (a parameter, a count from elsewhere; a value printed on the plot).
        "cited_numbers": cited,
        # One thing, one name. `variants` — uses of a name the author DECLARED
        # a variant (set_paper_glossary) — count toward `total`. `candidates`
        # — names that share a word — are a list to read: sharing a word is
        # what different things do too. `glossary: null` means none is
        # declared, and then nothing was checked (see `not_assessed`).
        "terminology": terms,
        # Recorded decisions, against the sections that predate them. The lint
        # does not judge whether the prose complies — no regex sees "this is a
        # performance claim from transformer training" — it names the pairs,
        # because the agent can read a named paragraph and could not remember a
        # decision from nine turns ago (feedback 0408a9a45b3b). `stale` catches
        # "what I quoted changed"; this is the other half, "what was decided
        # next reverses how to read this".
        "decisions": _decision_pairs(state, sections),
        # What was actually looked at, and what could not be. `/paper-writing`
        # re-runs this "until summary.clean == true", so an UNWRITTEN
        # manuscript passed that gate: every section empty produced the same
        # `clean: true` as a manuscript that had been written and checked.
        # A dimension with nothing in it is `None` (null over the wire), not
        # true — unknown outranks the pass value, and never a failure.
        "not_assessed": not_assessed,
        "summary": {
            "total": total,
            "by_kind": {
                "duplication": len(duplication),
                "section_leakage": len(leakage),
                "style": len(style),
                "insider_context": len(insider),
                "defensive_aside": len(defensive),
                "unresolved_tokens": len(unresolved),
                "prose_in_math": len(math_prose),
                "cited_numbers": cited["total"],
                "terminology": terms["total"],
            },
            "suppressed_by_profile": len(suppressed),
            "display_items": display_items["total"],
            "examined": {"sections_with_text": sections_with_text,
                         "words": words_examined,
                         "display_items": display_items["examined_count"]},
            # Body only — kept so "is the prose clean?" is still answerable.
            "body_clean": (total == 0) if sections_with_text else None,
            "clean": ((total == 0 and display_items["total"] == 0)
                      if (sections_with_text or display_items["examined_count"])
                      else None),
        },
    }
