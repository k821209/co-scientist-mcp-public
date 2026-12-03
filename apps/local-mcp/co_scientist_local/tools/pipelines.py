"""Workflow pipeline registry — ACCOUNT-wide, versioned.

Paths:
    doc: users/{uid}/pipelines/{pipeline}
    doc: users/{uid}/pipelines/{pipeline}/versions/{version}

Account-wide for the same reason the servers registry is: a pipeline is a tool
you own, not a fact about one manuscript. The same `rnaseq` workflow feeds every
project you run it in, and re-registering it per project would guarantee the
copies drift.

A pipeline record is the stable identity (name, repo, description). Everything
that can change between runs — the process graph, the parameters, the file
formats moving between steps — belongs to a VERSION, because "which version
produced this figure" is the question a methods section has to answer. Editing a
version in place would destroy exactly that.

The graph is stored as processes + edges rather than as the .nf source: the
dashboard draws it, `check_requirements`-style tooling can read it, and a methods
paragraph can be generated from it. Keeping the source instead would mean every
consumer has to parse Nextflow.
"""
from __future__ import annotations

import re

from ..backends.base import NotFound
from ..state import State
from ..util import now_iso, slugify

# What runs the workflow. Nextflow was the first case, but the processes/edges/
# params model turned out to fit a plain bash or python pipeline just as well —
# recording the edge formats and parameter defaults is exactly what makes those
# re-runnable. Registering them meant writing "NOT a Nextflow pipeline" in the
# notes of every one, which is a field pretending to be prose (feedback
# 3f65f2e18dd5). The record states it instead.
EXECUTORS = ("nextflow", "snakemake", "script", "wdl", "cwl", "make", "other")


# Fields of the pipeline record that `register_pipeline` does not set and must
# not drop: the newest version (written when a version is registered) and the
# projects it has been run in (written when a run names it).
_NOT_IDENTITY = ("latest_version", "used_in", "runs")


def _pipelines_path(state: State) -> str:
    return f"users/{state.owner_uid}/pipelines"


def _pipeline_path(state: State, name: str) -> str:
    return f"{_pipelines_path(state)}/{name}"


def _versions_path(state: State, name: str) -> str:
    return f"{_pipeline_path(state, name)}/versions"


def _version_path(state: State, name: str, version: str) -> str:
    return f"{_versions_path(state, name)}/{version}"


def _norm(name: str, what: str = "name") -> str:
    if not name or not str(name).strip():
        raise ValueError(f"{what} is required")
    return slugify(str(name)) or str(name).strip()


def register_pipeline(
    state: State,
    *,
    name: str,
    description: str | None = None,
    repo: str | None = None,
    notes: str | None = None,
    public_notes: str | None = None,
    executor: str | None = None,
    license: str | None = None,
    derived_from: dict | None = None,
) -> dict:
    """Create or update the pipeline's stable identity (not its graph).

    `repo` is where it comes from — `nf-core/rnaseq`, a git URL, or a local path.
    `executor` is what runs it (see EXECUTORS); defaults to "nextflow" for a new
    record, and is left alone on an update that does not mention it.

    TWO note fields, deliberately separate rather than one field with a mode:

      `notes`        — private, never leaves the account. Machine-specific facts
                       belong here ("egress to EBI 43 B/s, don't download here").
      `public_notes` — published with the pipeline. What someone adopting it needs
                       to know: resource requirements, what it was tested against,
                       known limitations.

    One field with a "share this?" flag would put the private text one wrong
    argument away from being published. Two fields cannot be confused by a typo.
    """
    pid = _norm(name)
    if executor is not None and executor not in EXECUTORS:
        raise ValueError(f"executor must be one of {EXECUTORS}, got {executor!r}")
    path = _pipeline_path(state, pid)
    existing = state.backend.get_doc(path)
    now = now_iso()
    doc = {
        "name": pid,
        "display_name": str(name).strip(),
        "description": description if description is not None
        else (existing or {}).get("description"),
        "repo": repo if repo is not None else (existing or {}).get("repo"),
        "notes": notes if notes is not None else (existing or {}).get("notes"),
        # Published with the pipeline (see PUBLIC_FIELDS); `notes` never is.
        "public_notes": public_notes if public_notes is not None
        else (existing or {}).get("public_notes"),
        # Terms an adopter is bound by, and whose work this started from. Both
        # published; both empty by default.
        "license": license if license is not None
        else (existing or {}).get("license"),
        "derived_from": derived_from if derived_from is not None
        else (existing or {}).get("derived_from"),
        "executor": executor if executor is not None
        else (existing or {}).get("executor") or "nextflow",
        # Private unless explicitly published. Never flipped by a plain update.
        "published": bool((existing or {}).get("published", False)),
        "created_at": (existing or {}).get("created_at", now),
        "updated_at": now,
    }
    # What this call does not own, kept. The record is rewritten whole from the
    # arguments above, so a field written by something else — the newest
    # version, where it has been run — went with the next edit of the notes:
    # 24 of 31 pipelines on record had no `latest_version` (2026-11-26).
    for kept in _NOT_IDENTITY:
        if existing and kept in existing:
            doc[kept] = existing[kept]
    state.backend.set_doc(path, doc)
    if doc["published"]:
        _sync_public(state, pid)
    return doc


def _norm_processes(processes) -> list[dict]:
    out: list[dict] = []
    seen: set[str] = set()
    for p in processes or []:
        if isinstance(p, str):
            p = {"name": p}
        if not isinstance(p, dict):
            continue
        pname = _norm(p.get("name", ""), "process name")
        if pname in seen:
            raise ValueError(f"duplicate process {pname!r}")
        seen.add(pname)
        out.append({
            "name": pname,
            "label": str(p.get("label") or p.get("name") or pname).strip(),
            "description": (str(p["description"]).strip()
                            if p.get("description") else None),
            "container": (str(p["container"]).strip()
                          if p.get("container") else None),
            "tool": str(p["tool"]).strip() if p.get("tool") else None,
            # WHICH MACHINE it runs on. `repo` is a path, and a path alone does
            # not say whose disk it is on — a pipeline that hops between a
            # laptop, a GPU node and a render box reads as one filesystem
            # without this, and the reader cannot re-run a single step.
            # Hostnames were being stuffed into `container`, which is for the
            # image, not the host.
            "host": str(p["host"]).strip() if p.get("host") else None,
        })
    return out


def _norm_edges(edges, process_names: set[str]) -> list[dict]:
    """Normalize edges and REJECT ones that point at a process that isn't there.

    A dangling edge would silently vanish from the drawing, leaving a graph that
    looks complete and is not — the failure mode being avoided everywhere else in
    this codebase. Better to refuse the write.
    """
    out: list[dict] = []
    for e in edges or []:
        if not isinstance(e, dict):
            continue
        src = _norm(e.get("from", ""), "edge 'from'")
        dst = _norm(e.get("to", ""), "edge 'to'")
        for endpoint in (src, dst):
            if endpoint not in process_names:
                raise ValueError(
                    f"edge {src!r} → {dst!r} references unknown process "
                    f"{endpoint!r}; declare it in `processes` first")
        out.append({
            "from": src,
            "to": dst,
            # What actually moves along this edge. The point of showing it.
            "format": (str(e["format"]).strip() if e.get("format") else None),
            "label": str(e["label"]).strip() if e.get("label") else None,
            # A REPEAT, not a circular dependency. A pipeline that generates 65
            # frames at a time and feeds the last five into the next call is six
            # passes over the same processes with a different offset each time;
            # nothing waits on its own output. Refusing it forced the loop to be
            # folded into one opaque box, which removed from the graph the one
            # thing the graph was there to show.
            "loop_back": bool(e.get("loop_back")),
        })
    return out


# What a parameter record holds. A key outside this set used to be dropped
# without a word — including, until 2026-11-16, the two this section adds.
PARAM_FIELDS = ("name", "default", "type", "description", "required",
                "enforced_by", "check")


def _text(value) -> str | None:
    text = str(value).strip() if value is not None else ""
    return text or None


def _norm_params(params) -> list[dict]:
    out: list[dict] = []
    for p in params or []:
        if not isinstance(p, dict):
            continue
        pname = str(p.get("name") or "").strip()
        if not pname:
            continue
        out.append({
            "name": pname,
            "default": p.get("default"),
            "type": str(p["type"]).strip() if p.get("type") else None,
            "description": (str(p["description"]).strip()
                            if p.get("description") else None),
            "required": bool(p.get("required", False)),
            # What refuses a run that breaks this — a file, a lint, an assert.
            "enforced_by": _text(p.get("enforced_by")),
            # A command that fails when it is broken. TEXT: nothing in this
            # package runs it (see `enforcement`).
            "check": _text(p.get("check")),
        })
    return out


def enforcement(raw_params, stored: list[dict]) -> dict:
    """Which parameters name something that enforces them, and which only say.

    Most parameters in this registry are not settings. Measured on the 656
    registered when this was written: 246, in 18 of 24 pipelines, are worded
    as rules — "★… 금지", "must", "never". A rule written here and nowhere
    else is a sentence: one was broken two hours after it was registered, by
    the session that wrote it, while the same rule as a line of build.py held
    on every build (feedback 6b469a596e2b). In the registry the two looked
    alike.

    So a parameter can say what stands behind it — `enforced_by`, `check` —
    and registering a version answers with the ones that say nothing. It does
    not call those wrong: `--fps 30` is a setting and needs no guard. It asks,
    at the one moment the author is looking at the rule.

    `check` is stored and never executed here. Running a command is the
    session's act, under the session's own approval; a registry that ran what
    it holds would run whatever an imported pipeline brought with it.
    """
    enforced = [p["name"] for p in stored if p.get("enforced_by") or p.get("check")]
    stated = [p["name"] for p in stored if not (p.get("enforced_by") or p.get("check"))]
    ignored: dict[str, list[str]] = {}
    for p in raw_params or []:
        if isinstance(p, dict) and str(p.get("name") or "").strip():
            extra = sorted(k for k in p if k not in PARAM_FIELDS)
            if extra:
                ignored[str(p["name"]).strip()] = extra
    notes = []
    if stated:
        notes.append(
            f"{len(stated)} of {len(stored)} parameters name nothing that enforces them. "
            "For a setting that is as it should be. For a RULE — something a run must "
            "not do — it means nothing stops the run that breaks it: give `enforced_by` "
            "(what refuses it: a file, a lint, an assert) or `check` (a command that "
            "fails when it is broken), or accept that it is a sentence.")
    if ignored:
        notes.append(
            "Not stored — a parameter holds " + ", ".join(PARAM_FIELDS) + ": "
            + "; ".join(f"{name}: {', '.join(keys)}" for name, keys in ignored.items()))
    return {"enforced": enforced, "stated_only": stated,
            "note": " ".join(notes) or None, "ignored_fields": ignored}


def topological_order(processes: list[dict], edges: list[dict]) -> list[str]:
    """Process names in dependency order; raises on a cycle.

    Nextflow DAGs are acyclic, so a cycle means the registration is wrong — and a
    layered drawing would loop forever or silently drop nodes. Fail at write time
    where the message can name the processes involved.
    """
    names = [p["name"] for p in processes]
    incoming = {n: 0 for n in names}
    downstream: dict[str, list[str]] = {n: [] for n in names}
    for e in edges:
        downstream[e["from"]].append(e["to"])
        incoming[e["to"]] += 1
    queue = [n for n in names if incoming[n] == 0]
    order: list[str] = []
    while queue:
        n = queue.pop(0)
        order.append(n)
        for m in downstream[n]:
            incoming[m] -= 1
            if incoming[m] == 0:
                queue.append(m)
    if len(order) != len(names):
        stuck = sorted(set(names) - set(order))
        raise ValueError(
            f"the process graph has a cycle involving: {', '.join(stuck)}")
    return order


def register_pipeline_version(
    state: State,
    name: str,
    version: str,
    *,
    processes: list | None = None,
    edges: list | None = None,
    params: list | None = None,
    engine_version: str | None = None,
    nextflow_version: str | None = None,
    description: str | None = None,
    commit: str | None = None,
    overwrite: bool = False,
) -> dict:
    """Register one version's process graph, edge formats and parameters.

    A version is IMMUTABLE by default — `overwrite=True` is required to replace
    one. "Which version produced this figure" is a methods-section question, and
    quietly editing a released version's graph makes every past answer wrong.

    When is overwrite legitimate? While NOTHING has referenced the version yet.
    Filling in a field you forgot minutes after registering is fine — no run, no
    figure and no methods paragraph points at it, so nothing that was true
    becomes false. Once a run record or a manuscript names the version, register
    a NEW one instead: the old answer has to keep meaning what it meant.
    """
    pid = _norm(name)
    if state.backend.get_doc(_pipeline_path(state, pid)) is None:
        raise NotFound(f"pipeline not found: {pid!r} — call register_pipeline first")
    vid = str(version).strip()
    if not vid:
        raise ValueError("version is required")
    vkey = slugify(vid) or vid
    path = _version_path(state, pid, vkey)
    existing = state.backend.get_doc(path)
    if existing is not None and not overwrite:
        raise ValueError(
            f"version {vid!r} of {pid!r} already exists — versions are immutable "
            f"so a recorded run keeps meaning what it meant; pass overwrite=True "
            f"only to fix a mis-registration")
    if existing is not None and (existing.get("run_count") or 0) > 0:
        # The rule the docstring always stated, now that a run CAN name a
        # version: what those runs were made by must not change under them.
        raise ValueError(
            f"version {vid!r} of {pid!r} is named by {existing['run_count']} run(s) "
            f"(last {existing.get('last_run_at')}) — it cannot be overwritten. "
            f"Register a new version; the runs keep meaning what they meant.")

    procs = _norm_processes(processes)
    edge_list = _norm_edges(edges, {p["name"] for p in procs})
    # Loop-back edges are excluded: they are the only edges allowed to close a
    # cycle, and they are declared, not inferred. Every other edge is still
    # checked, so a genuine circular dependency is still refused.
    topological_order(procs, [e for e in edge_list if not e.get("loop_back")])

    now = now_iso()
    doc = {
        "version": vid,
        "pipeline": pid,
        "description": description,
        # One field for "which version of the thing that runs this".
        # `nextflow_version=` is still accepted so records written before the
        # registry covered other executors keep working.
        "engine_version": engine_version or nextflow_version,
        # The commit that IS this version. `repo` names a path; a path is
        # mutable, so without this the record silently stops describing the code
        # that produced the result the moment anyone edits the repo. Stored
        # rather than copied: a second copy of the code in the dashboard is the
        # drift this is meant to prevent.
        "commit": str(commit).strip() if commit else None,
        "processes": procs,
        "edges": edge_list,
        "params": _norm_params(params),
        "created_at": (existing or {}).get("created_at", now),
        "updated_at": now,
    }
    state.backend.set_doc(path, doc)
    state.backend.update_doc(_pipeline_path(state, pid),
                             {"latest_version": vid, "runs": runs_line(pid, doc), "updated_at": now})
    _sync_public(state, pid)      # no-op unless published
    # In the reply, not in the record: it is said once, to whoever just wrote
    # the parameters down.
    # `paths` likewise: whether the files this version names are on this disk
    # is a fact about today and this machine, not part of the version.
    return {**doc, "enforcement": enforcement(params, doc["params"]),
            "paths": _paths(state, state.backend.get_doc(_pipeline_path(state, pid)) or {}, doc)}


def _edge_name(edge: dict) -> str:
    return f"{edge.get('from')} → {edge.get('to')}"


def update_pipeline_version(
    state: State,
    name: str,
    version: str,
    *,
    new_version: str | None = None,
    processes: list | None = None,
    edges: list | None = None,
    params: list | None = None,
    remove_processes: list | None = None,
    remove_edges: list | None = None,
    remove_params: list | None = None,
    description: str | None = None,
    engine_version: str | None = None,
    commit: str | None = None,
) -> dict:
    """Change part of a version's graph by sending only that part.

    `processes` and `params` are merged by `name`, `edges` by their two ends:
    an entry that exists keeps every field the patch does not name, a new one
    is added (a step goes last, or after the step named in its `after`).
    `remove_*` take names (edges: `{"from", "to"}`); removing a step removes
    its edges. The whole patch is applied or none of it.

    With `new_version` the result is registered as that version and the one
    it started from is untouched — the way to change a version that runs
    already name. Without it the version is edited in place, which is refused
    once a run names it, as `register_pipeline_version(overwrite=True)` is.

    The whole graph used to be the only unit: one more step meant sending ten
    steps, thirteen edges and eleven parameters again, 17.5 KB that did not
    survive the trip (feedback 9bb35406e9c2).
    """
    pid = _norm(name)
    if state.backend.get_doc(_pipeline_path(state, pid)) is None:
        raise NotFound(f"pipeline not found: {pid!r} — call register_pipeline first")
    vid = str(version).strip()
    base = state.backend.get_doc(_version_path(state, pid, slugify(vid) or vid))
    if base is None:
        have = [v["version"] for v in list_pipeline_versions(state, pid)]
        raise NotFound(f"version {vid!r} of {pid!r} not found — registered: {have}")
    target = str(new_version).strip() if new_version is not None else vid
    if not target:
        raise ValueError("new_version is empty")
    in_place = target == vid
    if in_place and (base.get("run_count") or 0) > 0:
        raise ValueError(
            f"version {vid!r} of {pid!r} is named by {base['run_count']} run(s) "
            f"(last {base.get('last_run_at')}) — it cannot be edited in place. Send the same "
            f"patch with new_version=\"<next version>\": that version is {vid} plus the patch, "
            f"and the runs keep meaning what they meant.")

    fields = {k: v for k, v in (("description", description), ("engine_version", engine_version),
                                ("commit", commit)) if v is not None}
    if not any((processes, edges, params, remove_processes, remove_edges, remove_params, fields)):
        raise ValueError("nothing to change: give processes, edges, params, a remove_* list, "
                         "description, engine_version or commit")

    changed: dict = {"version": target, "from_version": vid,
                     "processes": {"added": [], "changed": [], "removed": []},
                     "edges": {"added": [], "changed": [], "removed": []},
                     "params": {"added": [], "changed": [], "removed": []}}

    # ── steps ──
    steps = [dict(p) for p in base.get("processes") or []]
    for gone in remove_processes or []:
        key = _norm(gone, "process name")
        if not any(p["name"] == key for p in steps):
            raise ValueError(f"no step {key!r} in version {vid!r} — it has: {[p['name'] for p in steps]}")
        steps = [p for p in steps if p["name"] != key]
        changed["processes"]["removed"].append(key)
    for patch in processes or []:
        if isinstance(patch, str):
            patch = {"name": patch}
        if not isinstance(patch, dict) or not str(patch.get("name") or "").strip():
            raise ValueError("every entry of processes needs a name: it is what the entry is merged by")
        patch = dict(patch)
        after = patch.pop("after", None)
        key = _norm(patch["name"], "process name")
        patch["name"] = key
        at = next((i for i, p in enumerate(steps) if p["name"] == key), None)
        if at is not None:
            steps[at] = {**steps[at], **patch}
            changed["processes"]["changed"].append(key)
        else:
            where = len(steps)
            if after is not None:
                anchor = _norm(after, "after")
                found = next((i for i, p in enumerate(steps) if p["name"] == anchor), None)
                if found is None:
                    raise ValueError(f"step {key!r} is to go after {anchor!r}, which is not a step of "
                                     f"this version — it has: {[p['name'] for p in steps]}")
                where = found + 1
            steps.insert(where, patch)
            changed["processes"]["added"].append(key)

    # ── edges ──
    gone_steps = set(changed["processes"]["removed"])
    links = []
    for edge in base.get("edges") or []:
        if edge.get("from") in gone_steps or edge.get("to") in gone_steps:
            changed["edges"]["removed"].append(_edge_name(edge))
        else:
            links.append(dict(edge))
    for gone in remove_edges or []:
        if isinstance(gone, str) and "->" in gone:
            src, dst = (part.strip() for part in gone.split("->", 1))
            gone = {"from": src, "to": dst}
        ends = (_norm((gone or {}).get("from", ""), "edge 'from'"), _norm((gone or {}).get("to", ""), "edge 'to'"))
        if not any((e["from"], e["to"]) == ends for e in links):
            raise ValueError(f"no edge {ends[0]} → {ends[1]} in version {vid!r} — it has: "
                             f"{[_edge_name(e) for e in links]}")
        links = [e for e in links if (e["from"], e["to"]) != ends]
        changed["edges"]["removed"].append(f"{ends[0]} → {ends[1]}")
    for patch in edges or []:
        if not isinstance(patch, dict):
            raise ValueError("every entry of edges is {\"from\": …, \"to\": …, \"format\": …}")
        ends = (_norm(patch.get("from", ""), "edge 'from'"), _norm(patch.get("to", ""), "edge 'to'"))
        patch = {**patch, "from": ends[0], "to": ends[1]}
        at = next((i for i, e in enumerate(links) if (e["from"], e["to"]) == ends), None)
        if at is not None:
            links[at] = {**links[at], **patch}
            changed["edges"]["changed"].append(_edge_name(patch))
        else:
            links.append(patch)
            changed["edges"]["added"].append(_edge_name(patch))

    # ── parameters ──
    settings = [dict(p) for p in base.get("params") or []]
    for gone in remove_params or []:
        key = str(gone or "").strip()
        if not any(p["name"] == key for p in settings):
            raise ValueError(f"no parameter {key!r} in version {vid!r} — it has: {[p['name'] for p in settings]}")
        settings = [p for p in settings if p["name"] != key]
        changed["params"]["removed"].append(key)
    for patch in params or []:
        if not isinstance(patch, dict) or not str(patch.get("name") or "").strip():
            raise ValueError("every entry of params needs a name: it is what the entry is merged by")
        key = str(patch["name"]).strip()
        patch = {**patch, "name": key}
        at = next((i for i, p in enumerate(settings) if p["name"] == key), None)
        if at is not None:
            settings[at] = {**settings[at], **patch}
            changed["params"]["changed"].append(key)
        else:
            settings.append(patch)
            changed["params"]["added"].append(key)
    if fields:
        changed["fields"] = sorted(fields)

    # Registered through the one door: the same normalising, the same refusal
    # of an edge to a step that is not there, the same rule about a version a
    # run has named. Nothing is written before that has passed.
    out = register_pipeline_version(
        state, pid, target, processes=steps, edges=links, params=settings,
        engine_version=fields.get("engine_version", base.get("engine_version")),
        description=fields.get("description", base.get("description")),
        commit=fields.get("commit", base.get("commit")),
        overwrite=in_place)
    return {"changed": changed, **out}


def _one_line(text: str | None, limit: int = 110) -> str:
    """The first line of a description, cut at a sentence when it is long."""
    line = next((ln.strip() for ln in (text or "").splitlines() if ln.strip()), "")
    if len(line) <= limit:
        return line
    cut = line[:limit]
    stop = max(cut.rfind(". "), cut.rfind("。"), cut.rfind("다. "))
    return (cut[:stop + 1] if stop > limit * 0.5 else cut.rstrip() + "…")


def _latest_version(state: State, doc: dict) -> str | None:
    """The newest registered version, from the record — or, for a record that
    lost the field, from its versions, written back so this is asked once."""
    if "latest_version" in doc:
        return doc["latest_version"]
    versions = list_pipeline_versions(state, doc["name"])
    latest = versions[0]["version"] if versions else None
    try:
        state.backend.update_doc(_pipeline_path(state, doc["name"]), {"latest_version": latest})
    except Exception:
        pass        # the answer is still right; it is just asked again next time
    doc["latest_version"] = latest
    return latest


# What a row says a pipeline runs: so many script names and machines, and a
# count of the rest. A session told "YOU run the generator" read 32 rows that
# each gave a name and a purpose and opened none of them; the script it was
# looking for was three steps into one (feedback cfd10da11d73).
RUNS_SCRIPTS = 6
RUNS_HOSTS = 3
_MACHINE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.\-]*")
_SCRIPT = re.compile(r"\.(?:py|sh|bash|R|r|nf|smk|pl|js|mjs|ts|ipynb|wdl|cwl|lua|jl)$")


def runs_line(name: str, version: dict | None) -> str | None:
    """One line for the listing: how many steps the version has, on which
    machines, and the scripts those steps name, in step order. None for a
    pipeline with no steps. A parameter file a step is handed (`plan.json`) is
    not something it runs and is left out."""
    from . import pipeline_paths
    steps = (version or {}).get("processes") or []
    if not steps:
        return None
    scripts: list[str] = []
    hosts: list[str] = []
    for step in steps:
        for named in pipeline_paths.files_named(step.get("tool")):
            base = named.rsplit("/", 1)[-1]
            if _SCRIPT.search(base) and base not in scripts:
                scripts.append(base)
        # "node2 (comfyui-h3:8189)" is node2. A host written as a phrase
        # ("모델을 쓸 머신") names no machine and is left for get_pipeline.
        host = re.split(r"[\s(]", str(step.get("host") or "").strip(), maxsplit=1)[0]
        if _MACHINE.fullmatch(host) and host not in hosts:
            hosts.append(host)
    line = f"{len(steps)} step{'s' if len(steps) != 1 else ''}"
    if hosts:
        line += " on " + ", ".join(hosts[:RUNS_HOSTS])
        line += f" +{len(hosts) - RUNS_HOSTS}" if len(hosts) > RUNS_HOSTS else ""
    if not scripts:
        return f"{line}: no script named — get_pipeline({name!r}) has the commands"
    more = f" +{len(scripts) - RUNS_SCRIPTS} more" if len(scripts) > RUNS_SCRIPTS else ""
    return f"{line}: " + ", ".join(scripts[:RUNS_SCRIPTS]) + more


def _runs(state: State, doc: dict) -> str | None:
    """`runs_line` of the newest version, from the record — or, for a record
    written before the record carried it, from that version, written back so
    it is read once. The listing is built at every session start."""
    if "runs" in doc:
        return doc["runs"]
    latest = _latest_version(state, doc)
    version = None
    if latest is not None:
        vkey = slugify(str(latest)) or str(latest)
        version = state.backend.get_doc(_version_path(state, doc["name"], vkey))
    line = runs_line(doc["name"], version)
    try:
        state.backend.update_doc(_pipeline_path(state, doc["name"]), {"runs": line})
    except Exception:
        pass        # the answer is still right; it is just worked out again next time
    doc["runs"] = line
    return line


def summarize(state: State, doc: dict) -> dict:
    """What a session needs to decide whether this pipeline is the one: its
    name, what it is for, what it runs, the version it would get, and whether
    this project has run it. Not the notes and not the graph — `get_pipeline`
    has those."""
    used = (doc.get("used_in") or {}).get(state.project_id)
    return {
        "name": doc.get("name"),
        "for": _one_line(doc.get("description")),
        "runs": _runs(state, doc),
        "executor": doc.get("executor"),
        "latest_version": _latest_version(state, doc),
        "used_here": used,              # when this project last ran it, or None
        "updated_at": doc.get("updated_at"),
    }


def list_pipelines(state: State, *, detail: bool = False) -> list[dict]:
    """The account's pipelines. A summary of each by default — one line of what
    it is for — because the full records are what made looking expensive: 118 KB
    for 31 pipelines, 90 KB of it private notes (measured 2026-11-26), read to
    answer "is there one for this?". `detail=True` is the records as stored."""
    rows = [d for _, d in state.backend.list_collection(_pipelines_path(state))]
    rows.sort(key=lambda d: d.get("updated_at") or "", reverse=True)
    if detail:
        return rows
    out = [summarize(state, d) for d in rows]
    # What this project has run comes first, most recently run at the top: it
    # is the likeliest answer. The rest stay in order of last change.
    here = sorted((r for r in out if r["used_here"]), key=lambda r: r["used_here"], reverse=True)
    return here + [r for r in out if not r["used_here"]]


# How many pipelines the index spells out. Past it the rest are named, so that
# none is invisible, and `list_pipelines()` has their lines.
INDEX_LINES = 40


def pipeline_index(state: State) -> dict:
    """The index a session starts with: what is registered, in a form short
    enough to be in front of the model for the whole conversation.

    A skill is matched to a request because its one-line description is always
    in context. A pipeline was in a registry nobody had been told to open, so
    it was opened when the user said the word "pipeline" and at no other time.
    """
    rows = list_pipelines(state)
    shown, rest = rows[:INDEX_LINES], rows[INDEX_LINES:]
    return {
        "count": len(rows),
        # Only what decides "is this the one": the index is carried by every
        # session from its first call, so each field in it is paid for 31 times.
        "pipelines": [{k: r[k] for k in ("name", "for", "latest_version", "used_here")} for r in shown],
        "also_registered": [r["name"] for r in rest],
        "how": ("Before running or building something one of these covers, "
                "get_pipeline(name): the steps, the format between them, and the "
                "parameters with what went wrong before. Then pass pipeline=name to "
                "the run tool, so the run says which version made it.") if rows else None,
    }


def index_lines(index: dict) -> list[str]:
    """The index as the lines a briefing prints."""
    lines = []
    for r in index.get("pipelines") or []:
        version = f" · v{r['latest_version']}" if r.get("latest_version") else " · no version registered"
        here = " · run in this project" if r.get("used_here") else ""
        lines.append(f"- `{r['name']}` — {r.get('for') or '(no description)'}{version}{here}")
    if index.get("also_registered"):
        lines.append("- also registered: " + ", ".join(f"`{n}`" for n in index["also_registered"]))
    return lines


def list_pipeline_versions(state: State, name: str) -> list[dict]:
    pid = _norm(name)
    rows = [d for _, d in state.backend.list_collection(_versions_path(state, pid))]
    rows.sort(key=lambda d: d.get("created_at") or "", reverse=True)
    return rows


def get_pipeline(state: State, name: str, version: str | None = None, *,
                 verify: bool = True) -> dict:
    """A pipeline with one version's graph, and FIRST in the reply whether the
    files that version names are on this machine (`paths`, see
    `pipeline_paths`).

    First, and without being asked for. It was an option (`verify=True`), and
    an option is something a reader has to know to pass: the sessions that run
    these pipelines are mostly local models on a short guide, which never
    hear of it (user, 2026-11-29: "Gemma4같은 로컬 모델도 알아볼 수 있게
    되야함"). A record is long — tens of kilobytes of steps — so the verdict
    goes before it, where a reader that stops early has already read it.
    `verify=False` skips the look."""
    pid = _norm(name)
    doc = state.backend.get_doc(_pipeline_path(state, pid))
    if doc is None:
        raise NotFound(f"pipeline not found: {pid!r}")
    versions = list_pipeline_versions(state, pid)
    if version is None:
        wanted = doc.get("latest_version")
        current = next((v for v in versions if v["version"] == wanted),
                       versions[0] if versions else None)
    else:
        vkey = slugify(str(version)) or str(version)
        current = state.backend.get_doc(_version_path(state, pid, vkey))
        if current is None:
            raise NotFound(f"version {version!r} of {pid!r} not found")
    out = {**doc, "versions": [v["version"] for v in versions], "current": current}
    if verify:
        out = {"paths": _paths(state, doc, current), **out}
    return out


def _paths(state: State, pipeline: dict, version: dict | None) -> dict | None:
    """Whether the files a version names are on this machine (pipeline_paths),
    with the registry's own names for this machine counted as this machine."""
    from . import pipeline_paths, servers
    try:
        names = pipeline_paths.also_called(servers.list_servers(state, active_only=False))
    except Exception:  # noqa: BLE001 — an unreadable registry costs the aliases, not the check
        names = set()
    return pipeline_paths.check(pipeline, version, names)


def registered(state: State, pipeline: str) -> str:
    """The name as stored, for a pipeline that is registered; NotFound, with
    the names that are, for one that is not."""
    pid = _norm(pipeline, "pipeline")
    if state.backend.get_doc(_pipeline_path(state, pid)) is None:
        known = [d.get("name") for _, d in state.backend.list_collection(_pipelines_path(state))]
        near = [n for n in known if n and (pid in n or n in pid)]
        raise NotFound(
            f"pipeline not found: {pid!r}"
            + (f" — did you mean {near}?" if near else f" — registered: {sorted(n for n in known if n)[:20]}"))
    return pid


def for_run(state: State, pipeline: str | None, version: str | None = None) -> dict:
    """The fields a run record carries when it was made by a registered
    pipeline — checked BEFORE anything is launched, so a misspelt name stops
    the call instead of producing a run that names nothing.

    `version` defaults to the newest registered one. The version's `commit` is
    copied onto the run: the registry can gain versions, the run cannot.
    """
    if not pipeline:
        if version:
            raise ValueError("pipeline_version without pipeline: say which pipeline")
        return {}
    pid = _norm(pipeline, "pipeline")
    doc = state.backend.get_doc(_pipeline_path(state, pid))
    if doc is None:
        known = [d.get("name") for _, d in state.backend.list_collection(_pipelines_path(state))]
        near = [n for n in known if n and (pid in n or n in pid)]
        raise NotFound(
            f"pipeline not found: {pid!r}"
            + (f" — did you mean {near}?" if near else f" — registered: {sorted(n for n in known if n)[:20]}")
            + " Nothing was launched. Pass a registered name, or leave pipeline= out.")
    if version is None:
        latest = _latest_version(state, doc)
        if latest is None:
            raise NotFound(
                f"pipeline {pid!r} has no registered version, so there is nothing for "
                f"this run to name — register_pipeline_version first. Nothing was launched.")
        version = latest
    vkey = slugify(str(version)) or str(version)
    ver = state.backend.get_doc(_version_path(state, pid, vkey))
    if ver is None:
        have = [v["version"] for v in list_pipeline_versions(state, pid)]
        raise NotFound(f"version {version!r} of {pid!r} not found — registered: {have}. Nothing was launched.")
    return {"pipeline": pid, "pipeline_version": ver["version"], "pipeline_commit": ver.get("commit")}


def note_use(state: State, link: dict) -> None:
    """A run was recorded as made by this pipeline version: count it there, and
    note on the pipeline that this project runs it. Best effort — the run is
    the record; these are what make it findable from the other side."""
    if not link.get("pipeline"):
        return
    pid, version = link["pipeline"], link["pipeline_version"]
    now = now_iso()
    try:
        vpath = _version_path(state, pid, slugify(str(version)) or str(version))
        ver = state.backend.get_doc(vpath) or {}
        state.backend.update_doc(vpath, {"run_count": int(ver.get("run_count") or 0) + 1,
                                         "last_run_at": now})
        ppath = _pipeline_path(state, pid)
        doc = state.backend.get_doc(ppath) or {}
        state.backend.update_doc(ppath, {"used_in": {**(doc.get("used_in") or {}),
                                                     state.project_id: now}})
    except Exception:
        pass


def delete_pipeline_version(state: State, name: str, version: str) -> bool:
    pid = _norm(name)
    vkey = slugify(str(version)) or str(version)
    deleted = state.backend.delete_doc(_version_path(state, pid, vkey))
    # The record names its newest version and what that version runs; with
    # that version gone both are forgotten, to be worked out again from what
    # is left, instead of describing a version nobody can open.
    path = _pipeline_path(state, pid)
    doc = state.backend.get_doc(path)
    if deleted and doc is not None and (doc.pop("latest_version", None), doc.pop("runs", None)) != (None, None):
        state.backend.set_doc(path, doc)
    return deleted


def delete_pipeline(state: State, name: str) -> bool:
    pid = _norm(name)
    for v in list_pipeline_versions(state, pid):
        delete_pipeline_version(state, pid, v["version"])
    return state.backend.delete_doc(_pipeline_path(state, pid))


# ── publishing ────────────────────────────────────────────────────────────────
#
# A published pipeline is a CURATED COPY at /public_pipelines/{uid}__{name}, not a
# security rule opened onto the private record. Two reasons, and the second is the
# one that decides it:
#
#  1. `notes` must not go out. The guide tells users to keep measured
#     infrastructure facts there ("egress to EBI 43 B/s, don't download here"),
#     which is exactly what you do not hand to strangers.
#  2. With a rule on the private doc, EVERY field is public — including every
#     field added later. Publishing would then retroactively expose things nobody
#     considered at the time. An explicit allowlist fails the other way: a new
#     field stays private until someone adds it here on purpose.
#
# Same reasoning as the co-author share grant, where enumerating the readable
# collections beat a recursive wildcard.
PUBLIC_FIELDS = ("name", "display_name", "description", "repo", "executor",
                 # The note written FOR adopters. Its private sibling `notes`
                 # is absent by design — see the docstring below.
                 "public_notes",
                 # Attribution. `derived_from` HAS to be published: the first
                 # version of import recorded provenance as prose in the private
                 # `notes`, which is the one field that never goes out — so
                 # improving someone's pipeline and republishing it presented
                 # their work as original. A structured field in the public
                 # projection makes the lineage travel with the copy.
                 "derived_from", "license")
_MAX_PUBLIC_VERSIONS = 20


def _public_id(uid: str, name: str) -> str:
    return f"{uid}__{name}"


def _public_path(uid: str, name: str) -> str:
    return f"public_pipelines/{_public_id(uid, name)}"


def _search_terms(pipeline: dict, versions: list[dict]) -> list[str]:
    """Lowercased tokens an agent might search on: the name, the repo, the words
    of the description, and every tool/process name in the graph. Stored so a
    search does not have to fetch and scan every published pipeline."""
    words: set[str] = set()
    for field in ("name", "display_name", "repo", "description", "executor"):
        for tok in str(pipeline.get(field) or "").lower().replace("/", " ").split():
            tok = tok.strip(".,;:()[]\"'")
            if len(tok) >= 2:
                words.add(tok)
    for v in versions:
        for proc in v.get("processes") or []:
            for key in ("name", "tool"):
                val = str(proc.get(key) or "").lower().strip()
                if len(val) >= 2:
                    words.add(val)
    return sorted(words)


def _public_doc(state: State, pipeline: dict, versions: list[dict]) -> dict:
    """The public projection. Only PUBLIC_FIELDS plus the graphs — never `notes`."""
    kept = versions[:_MAX_PUBLIC_VERSIONS]
    doc = {k: pipeline.get(k) for k in PUBLIC_FIELDS}
    doc.update({
        "owner_uid": state.owner_uid,
        "latest_version": pipeline.get("latest_version"),
        "versions": [
            {
                "version": v.get("version"),
                "description": v.get("description"),
                "engine_version": v.get("engine_version"),
                "processes": v.get("processes") or [],
                "edges": v.get("edges") or [],
                "params": v.get("params") or [],
            }
            for v in kept
        ],
        "version_count": len(versions),
        # Never truncate silently: if the cap bites, the copy says so.
        "versions_truncated": len(versions) > len(kept),
        "search_terms": _search_terms(pipeline, kept),
        "updated_at": now_iso(),
    })
    return doc


def _sync_public(state: State, name: str) -> dict | None:
    """Refresh the public copy if this pipeline is published; remove it if not.

    Called from register_pipeline / register_pipeline_version so a published
    pipeline's copy cannot silently fall behind the record it claims to mirror —
    the standing hazard of any denormalised copy.
    """
    pipeline = state.backend.get_doc(_pipeline_path(state, name))
    if pipeline is None:
        return None
    path = _public_path(state.owner_uid, name)
    if not pipeline.get("published"):
        state.backend.delete_doc(path)
        return None
    versions = list_pipeline_versions(state, name)
    doc = _public_doc(state, pipeline, versions)
    existing = state.backend.get_doc(path)
    doc["published_at"] = (existing or {}).get("published_at") or doc["updated_at"]
    state.backend.set_doc(path, doc)
    return doc


def publish_pipeline(state: State, name: str, *, published: bool = True,
                     public_notes: str | None = None,
                     license: str | None = None) -> dict:
    """Make a pipeline visible to other accounts, or take it back private.

    Private is the default and stays the default. Publishing copies only
    PUBLIC_FIELDS and the process graphs — `notes` is never included, because
    that is where machine-specific facts live.

    `public_notes` is the note written FOR adopters (resource requirements, what
    it was tested against, limitations) and IS published. The reply reports
    whether one is set, since a pipeline published with nothing said to whoever
    picks it up is usually an oversight rather than a decision.
    """
    pid = _norm(name)
    path = _pipeline_path(state, pid)
    if state.backend.get_doc(path) is None:
        raise NotFound(f"pipeline not found: {pid!r}")
    patch: dict = {"published": bool(published), "updated_at": now_iso()}
    if public_notes is not None:
        patch["public_notes"] = public_notes
    if license is not None:
        patch["license"] = license
    state.backend.update_doc(path, patch)
    public = _sync_public(state, pid)
    record = state.backend.get_doc(path) or {}
    has_public_note = bool((record.get("public_notes") or "").strip())
    derived = record.get("derived_from") or None
    out = {
        "name": pid,
        "published": bool(published),
        "public_id": _public_id(state.owner_uid, pid) if published else None,
        "shared_fields": list(PUBLIC_FIELDS) + ["versions (graph/params)"],
        "withheld": ["notes"],
        "public_notes_set": has_public_note,
        "derived_from": derived,
        "license": record.get("license"),
        "version_count": (public or {}).get("version_count", 0),
    }
    notes: list[str] = []
    if published and not has_public_note:
        notes.append(
            "No public_notes set. Whoever adopts this sees the graph and the "
            "parameters but nothing about resource requirements, what it was "
            "tested against, or known limitations. Add one with "
            "publish_pipeline(name, public_notes=...) — it does NOT touch your "
            "private notes.")
    if published and derived:
        # Republishing someone else's work with improvements. The attribution
        # rides along automatically; the two things a human still has to decide
        # are the terms and whether the inherited note still describes the thing.
        notes.append(
            f"This is a derivative of {derived.get('public_id')} and is published "
            f"WITH that attribution. Confirm the original's license permits it — "
            f"this record says "
            f"{record.get('license') or 'nothing about a license'} — and check "
            f"that `public_notes` describes YOUR version, since it was inherited "
            f"from the original author.")
    if notes:
        out["suggestion"] = " ".join(notes)
    return out


def search_public_pipelines(
    state: State,
    query: str | None = None,
    *,
    executor: str | None = None,
    include_own: bool = False,
    limit: int = 25,
) -> list[dict]:
    """Search pipelines other accounts have published.

    Matching is done here rather than in the query because Firestore cannot do
    substrings: every term of `query` must appear in the pipeline's name, repo,
    description or in one of its process/tool names. Returns summaries; call
    `get_public_pipeline` for the full graph.
    """
    rows = [d for _, d in state.backend.list_collection("public_pipelines")]
    if not include_own:
        rows = [d for d in rows if d.get("owner_uid") != state.owner_uid]
    if executor:
        rows = [d for d in rows if (d.get("executor") or "nextflow") == executor]
    if query and query.strip():
        for term in query.lower().split():
            rows = [d for d in rows
                    if any(term in t for t in (d.get("search_terms") or []))]
    rows.sort(key=lambda d: d.get("updated_at") or "", reverse=True)
    out = []
    for d in rows[:limit]:
        latest = next((v for v in d.get("versions") or []
                       if v.get("version") == d.get("latest_version")),
                      (d.get("versions") or [None])[0])
        out.append({
            "public_id": _public_id(d.get("owner_uid", ""), d.get("name", "")),
            "name": d.get("name"),
            "display_name": d.get("display_name"),
            "description": d.get("description"),
            "repo": d.get("repo"),
            "executor": d.get("executor"),
            "public_notes": d.get("public_notes"),
            "latest_version": d.get("latest_version"),
            "version_count": d.get("version_count"),
            "process_count": len((latest or {}).get("processes") or []),
            "mine": d.get("owner_uid") == state.owner_uid,
        })
    return out


def get_public_pipeline(state: State, public_id: str) -> dict:
    doc = state.backend.get_doc(f"public_pipelines/{public_id.strip()}")
    if doc is None:
        raise NotFound(f"published pipeline not found: {public_id!r}")
    return {**doc, "public_id": public_id.strip(),
            "mine": doc.get("owner_uid") == state.owner_uid}


def import_public_pipeline(
    state: State, public_id: str, *, name: str | None = None,
    overwrite: bool = False,
) -> dict:
    """Copy a published pipeline into your own account, PRIVATE.

    A copy, deliberately, not a reference: the original owner can unpublish or
    change it at any time, and a workflow you have run against needs to keep
    meaning what it meant. The copy starts unpublished — republishing someone
    else's work is a decision, not a side effect of adopting it.
    """
    src = get_public_pipeline(state, public_id)
    target = _norm(name or src.get("name") or "imported")
    if state.backend.get_doc(_pipeline_path(state, target)) is not None and not overwrite:
        raise ValueError(
            f"pipeline {target!r} already exists — pass name= or overwrite=True")
    register_pipeline(
        state, name=target,
        description=src.get("description"),
        repo=src.get("repo"),
        executor=src.get("executor") or "nextflow",
        # The author's note to adopters is exactly what a copy should keep.
        public_notes=src.get("public_notes"),
        license=src.get("license"),
        # Structured, and in PUBLIC_FIELDS — so if this copy is improved and
        # republished, the attribution goes with it. Recording it as prose in the
        # private `notes` (the first version of this) meant a republished
        # derivative carried no credit at all.
        derived_from={
            "public_id": public_id.strip(),
            "owner_uid": src.get("owner_uid"),
            "name": src.get("name"),
            "version": src.get("latest_version"),
            "imported_at": now_iso(),
        },
    )
    imported = []
    checks = 0
    for v in src.get("versions") or []:
        register_pipeline_version(
            state, target, v.get("version") or "1.0",
            processes=v.get("processes"), edges=v.get("edges"),
            params=v.get("params"), engine_version=v.get("engine_version"),
            description=v.get("description"), overwrite=overwrite,
        )
        imported.append(v.get("version"))
        checks += sum(1 for p in v.get("params") or [] if isinstance(p, dict) and p.get("check"))
    return {
        "name": target, "imported_versions": imported,
        "published": False, "source": public_id,
        "license": src.get("license"),
        "checks_imported": checks,
        "note": (
            (f"{checks} parameter(s) came with a `check` command. Each is someone else's "
             "shell command, written for their machine: READ it before running it, and "
             "run none of them unasked. " if checks else "")
            +
            "Private copy. If you improve it and publish, the attribution to "
            f"{public_id} travels with it automatically (derived_from). Review "
            "`public_notes` before republishing — it is currently the ORIGINAL "
            "author's note and may not describe your changes."
            + ("" if src.get("license") else
               " The original states no license, so ask the owner before "
               "republishing a derivative.")),
    }
