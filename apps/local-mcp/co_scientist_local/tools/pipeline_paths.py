"""Whether the files a pipeline record names are there.

A pipeline version is read as the procedure, before anything is run — that is
what the guide tells a session to do with it. So a path in it is acted on: a
step whose `tool` is `h3_scene_v2.py` sends the reader looking for that file.
Twice in one project the file was not there (the real one was `h3_scene.py`,
and before that a script recorded under a directory it had moved out of), and
both times `get_pipeline` returned the record exactly as it returns a correct
one. A person found it by eye; nothing here had looked (feedback
736adeea5bfd).

`check(pipeline, version)` looks. Of every file a step names it answers one of
three things, and keeps them apart:

- **found** — it is on this disk, and where;
- **missing** — it was looked for where the record says, and is not there;
- **not_checked** — it could not be looked for, with the reason: the step runs
  on another machine, the repository is a URL or on another host, there is no
  repository to look under.

"Not looked for" is the one that must not be read as "fine". Most of a real
registry is on a machine other than the one asking (of 753 steps read when
this was written, 323 named one host and 430 named another or none), so a
check that returned only what it found missing would report a record as clean
for the plain reason that it could see none of it.

Nothing is run and nothing is fetched: the disk is listed, and `git` is asked
two questions about a checkout that is already there. A step on another
machine is a `find` on that machine, which is the session's to run under its
own approval — the reply says which host.

`tool` and `repo` are free text in every record (the shapes are in
tests/test_pipeline_paths.py, taken from the registry). Only a word that reads
as a script or config FILE is looked for; a program name, a module path, a
person and a pattern are not files and are not counted as anything.
"""
from __future__ import annotations

import difflib
import os
import re
import socket
import subprocess
from pathlib import Path

# A word that is a file: an optional directory part and a name ending in an
# extension a step is written in. Compiled once; matched against each word of
# a `tool`, whole — "vh.steps.beats.build_beat_short" ends in no such
# extension, "python/PIL+ffmpeg" in none either, and a pattern ("gfx_*.py",
# "episodes/*/anim.py") or an address has a character no file name here has.
_FILE = re.compile(r"(?:~/|/|\.{1,2}/)?[\w.\-]+(?:/[\w.\-]+)*"
                   r"\.(?:py|sh|bash|R|r|nf|smk|pl|js|mjs|ts|ipynb|json|ya?ml|toml|wdl|cwl|lua|jl)")
_SPLIT = re.compile(r"[\s,;·→()\[\]+]+|\s/\s")
_HOST_PATH = re.compile(r"^([A-Za-z0-9][\w.\-]*):(/\S*)")

# How many directory entries one search may read. A repository is thousands
# of files; a home directory given as `repo` is millions, and the answer to
# that is "stopped looking", said, not a minute of walking.
WALK_LIMIT = 40_000
WALK_DEPTH = 7
_SKIP = {".git", "node_modules", "__pycache__", ".venv", "venv", ".mypy_cache", ".pytest_cache", ".cache"}


def this_host() -> str:
    return socket.gethostname()


def _address() -> str | None:
    """This machine's address on the route out, or None. No packet is sent:
    connecting a datagram socket only picks the interface."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(("192.0.2.1", 9))
            return probe.getsockname()[0]
    except OSError:
        return None


def also_called(servers: list[dict]) -> set[str]:
    """What the servers registry calls this machine, besides its hostname.

    A step is written with the registry's name for a machine — `deevo-219` —
    and the machine may call itself something else (`ubuntu`). Without this,
    every step on it reads as "another machine" on the machine itself, and
    nothing is ever looked for there. A registered server is this machine
    when its `host` is this hostname or this machine's address.
    """
    names: set[str] = set()
    mine = {this_host().lower()}
    address = _address()
    if address:
        mine.add(address)
    for server in servers or []:
        host = str(server.get("host") or "").strip().lower()
        if host and host in mine:
            names.update(str(server.get(key) or "") for key in ("alias", "host"))
    return {name for name in names if name}


def _plain(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text.lower())


def _roots() -> list[Path]:
    """Where a relative `repo` may be relative to: the home directory (how the
    registry writes them — `works/aivo/…`), then where the session runs."""
    return [Path.home(), Path.cwd()]


def _expand(text: str) -> Path:
    """`~/x` under the home directory this module looks in (one place, so a
    test — or a session run as another user — moves both together)."""
    return _roots()[0] / text[2:] if text.startswith("~/") else Path(text)


def files_named(tool) -> list[str]:
    """The files a step's `tool` names, in the order written."""
    out: list[str] = []
    for word in _SPLIT.split(str(tool or "")):
        word = word.strip().strip("'\"`.")
        if not word:
            continue
        if _FILE.fullmatch(word) and word not in out:
            out.append(word)
    return out


def _is_here(host, names: frozenset[str] = frozenset()) -> bool | None:
    """True: this machine. False: another. None: the step does not say.

    Compared letters and digits only: the registry has `deevo-219` and
    `deevo219` for one machine, and a step is written with either.
    """
    text = str(host or "").strip().lower()
    if not text:
        return None
    if text.startswith("local"):
        return True
    plain = _plain(text)
    return any(_plain(name) and _plain(name) in plain for name in {this_host(), *names})


def _repo(said, expected_here: bool, names: frozenset[str] = frozenset()) -> dict:
    """Where the record says the code is, and whether that is a directory here.

    `expected_here`: most of the steps that say where they run say this
    machine. A path alone does not say whose disk it is on — the same
    `works/aivo/…` is a directory on one machine and nothing on the next — so
    a directory that is not here is only called MISSING when the record itself
    puts the pipeline here. Run over the real registry from a machine that
    hosts one step of several pipelines, the looser rule ("any step here")
    called three repos missing that were sitting on another machine.
    """
    text = str(said or "").strip()
    if not text:
        return {"said": None, "state": "not_checked", "path": None,
                "why": "the pipeline names no repo to look under"}
    first = text.split()[0].rstrip(",;")
    if "://" in first or first.startswith(("git@", "github.com/", "gitlab.com/")):
        return {"said": text, "state": "not_checked", "path": None,
                "why": "the repo is an address, not a directory on a disk"}
    on_host = _HOST_PATH.match(first)
    if on_host:
        host, where = on_host.group(1), on_host.group(2)
        if not _is_here(host, names):
            return {"said": text, "state": "not_checked", "path": None,
                    "why": f"the repo is on {host}, and this is {this_host()}"}
        first = where
    path = _expand(first)
    places = [path] if path.is_absolute() else [root / first for root in _roots()]
    for place in places:
        if place.is_dir():
            return {"said": text, "state": "found", "path": str(place), "why": None}
    looked = ", ".join(str(place) for place in places)
    if expected_here or on_host:
        # The record puts it on this machine — by naming the machine, or
        # because that is where its steps run.
        return {"said": text, "state": "missing", "path": None,
                "why": f"no such directory on {this_host()}: {looked}"}
    # Nothing ties it to this machine: `nf-core/rnaseq` is a repository's
    # short name, and `works/aivo/…` is a directory on the machine the steps
    # run on. Not here is not gone.
    return {"said": text, "state": "not_checked", "path": None,
            "why": f"{first} is not a directory on {this_host()}, and the record does not put "
                   "the pipeline on this machine (a repository's short name, or a path on "
                   "the machine its steps run on)"}


def _index(root: Path) -> tuple[dict[str, list[str]], bool]:
    """Every file under `root` by name → relative paths, and whether the walk
    was cut short."""
    names: dict[str, list[str]] = {}
    seen = 0
    base = len(root.parts)
    for here, dirs, files in os.walk(root):
        depth = len(Path(here).parts) - base
        dirs[:] = [] if depth >= WALK_DEPTH else [d for d in dirs if d not in _SKIP]
        for name in files:
            seen += 1
            if seen > WALK_LIMIT:
                return names, True
            names.setdefault(name, []).append(os.path.relpath(os.path.join(here, name), root))
    return names, False


def _git(root: str) -> dict | None:
    """The checkout `root` is in: its commit and how many files differ from it."""
    def ask(*args: str) -> str | None:
        try:
            out = subprocess.run(["git", "-C", root, *args], capture_output=True, text=True, timeout=8)
        except (OSError, subprocess.SubprocessError):
            return None
        return out.stdout.strip() if out.returncode == 0 else None
    head = ask("rev-parse", "HEAD")
    if not head:
        return None
    changed = ask("status", "--porcelain", "--untracked-files=no")
    return {"head": head, "dirty": len([line for line in (changed or "").splitlines() if line.strip()])}


def _commit(recorded, repo: dict) -> dict:
    recorded = str(recorded or "").strip() or None
    if repo["state"] != "found":
        return {"recorded": recorded, "head": None, "dirty": None, "state": "not_checked",
                "why": "there is no checkout on this machine to compare with"}
    git = _git(repo["path"])
    if git is None:
        return {"recorded": recorded, "head": None, "dirty": None, "state": "not_checked",
                "why": f"{repo['path']} is not a git checkout"}
    head, dirty = git["head"], git["dirty"]
    base = {"recorded": recorded, "head": head[:12], "dirty": dirty, "why": None}
    if dirty:
        # Said first, whatever the commit: a change that exists only as a
        # modified file is one `git checkout` from gone, and no commit names it.
        return {**base, "state": "uncommitted"}
    if not recorded:
        return {**base, "state": "not_recorded"}
    same = head.startswith(recorded) or recorded.startswith(head)
    return {**base, "state": "matches" if same else "differs"}


def check(pipeline: dict, version: dict | None, names=()) -> dict | None:
    """Look for what a version names. None when there is no version to read.

    `names` is what else this machine is called (see `also_called`).
    """
    if not version:
        return None
    names = frozenset(names)
    steps = [p for p in (version.get("processes") or []) if isinstance(p, dict)]
    here = {id(p): _is_here(p.get("host"), names) for p in steps}
    on_this, elsewhere = (sum(1 for v in here.values() if v is flag) for flag in (True, False))
    repo = _repo(pipeline.get("repo"), on_this > elsewhere, names)
    index: dict[str, list[str]] | None = None
    cut = False
    root = Path(repo["path"]) if repo["state"] == "found" else None

    # One entry per file, with every step that names it.
    asked: dict[tuple[str, bool | None, str], list[str]] = {}
    for step in steps:
        for name in files_named(step.get("tool")):
            asked.setdefault((name, here[id(step)], str(step.get("host") or "")), []).append(str(step.get("name") or "?"))

    found, missing, not_checked = [], [], []
    for (name, is_here, host), by in asked.items():
        entry = {"file": name, "process": ", ".join(by)}
        if is_here is False:
            not_checked.append({**entry, "why": f"the step runs on {host}, and this is {this_host()}"})
            continue
        path = _expand(name)
        if path.is_absolute():
            (found if path.is_file() else missing).append(
                {**entry, "at": str(path)} if path.is_file() else {**entry, "near": []})
            continue
        if root is None:
            why = repo["why"] if repo["state"] != "missing" else f"its repo is not there — {repo['why']}"
            not_checked.append({**entry, "why": why})
            continue
        if (root / name).is_file():
            found.append({**entry, "at": str(root / name)})
            continue
        if index is None:
            index, cut = _index(root)
        hits = [rel for rel in index.get(Path(name).name, [])
                if rel == name or rel.endswith("/" + name) or "/" not in name]
        if hits:
            found.append({**entry, "at": str(root / hits[0])})
        elif cut:
            not_checked.append({**entry, "why": f"stopped looking after {WALK_LIMIT:,} files under {root}"})
        else:
            near = difflib.get_close_matches(Path(name).name, list(index), n=2, cutoff=0.6)
            missing.append({**entry, "near": [index[n][0] for n in near]})

    commit = _commit(version.get("commit"), repo)
    # `note` first: it is the whole answer in a few sentences, and the lists
    # after it are its evidence. A reader that takes in only the start of a
    # reply — a small model, a truncated one — has then read the verdict.
    return {"note": _note(repo, found, missing, not_checked, commit),
            "host": this_host(), "missing": missing, "not_checked": not_checked,
            "found": found, "repo": repo, "commit": commit}


def _note(repo: dict, found: list, missing: list, not_checked: list, commit: dict) -> str:
    """The answer in plain sentences, worst first.

    Written to be acted on by a reader with no guide in front of it: each
    sentence says one thing, names the file and the step, and says what to do.
    """
    said: list[str] = []
    total = len(found) + len(missing) + len(not_checked)
    if repo["state"] == "missing":
        said.append(f"The repo is MISSING: {repo['why']}.")
    for item in missing:
        near = f" The nearest name there is {', '.join(item['near'])}." if item.get("near") else ""
        said.append(f"MISSING: {item['file']} (step {item['process']}) is not on this machine "
                    f"({this_host()}). Do not run that step as written.{near}")
    if not total:
        said.append("No step names a file, so there was nothing to look for.")
    elif not missing and not not_checked:
        said.append(f"All {total} file{'s' if total != 1 else ''} the steps name are on this machine ({this_host()}).")
    else:
        parts = [f"{len(found)} found"]
        if missing:
            parts.append(f"{len(missing)} MISSING")
        if not_checked:
            parts.append(f"{len(not_checked)} not looked for")
        said.append(f"{total} file{'s' if total != 1 else ''} named by the steps: " + ", ".join(parts) + ".")
    if not_checked:
        reasons: dict[str, int] = {}
        for item in not_checked:
            reasons[item["why"]] = reasons.get(item["why"], 0) + 1
        said.append("Not looked for is NOT found: "
                    + "; ".join(f"{n} because {why}" for why, n in reasons.items())
                    + ". Look on that machine before relying on those paths.")
    state = commit["state"]
    if state == "uncommitted":
        said.append(f"The checkout has {commit['dirty']} file(s) changed and not committed "
                    f"(at {commit['head']}): what runs is not what any commit holds, and a "
                    "`git checkout` would discard it. Commit it, then record that commit.")
    elif state == "not_recorded":
        said.append(f"This version records no commit, so it does not say which code it is. "
                    f"The checkout is at {commit['head']} — pass commit=\"{commit['head']}\" "
                    "when registering if that is the code this version describes.")
    elif state == "differs":
        said.append(f"The recorded commit ({commit['recorded']}) differs from the checkout "
                    f"({commit['head']}): the record describes other code than what is on this disk.")
    return " ".join(said)
