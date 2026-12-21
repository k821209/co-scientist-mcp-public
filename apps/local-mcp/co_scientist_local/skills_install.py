"""Install the bundled skills into a project's skills directory.

The skills (`/paper-deck`, `/paper-export`, …) ship *with* the
co-scientist-local package, so a plain `pip install` carries them. They are
linked into the **project directory** — not a global location — so the session
launched in that directory uses exactly the skill set the project was set up
with. Where they go depends on the host:

    Claude Code   <project>/.claude/skills/
    Codex         <project>/.agents/skills/   (a repo-scope skills root Codex
                                               scans from the project root down
                                               to the cwd; `codex-rs/ext/skills/
                                               src/host_roots.rs`)
    Pi            nowhere — Pi reads them from the installed package.

The SKILL.md files are identical across hosts; only the directory differs.

This runs idempotently on MCP startup (cwd = the project dir) and is also
exposed as `co-scientist-local install-skills [--dir .] [--copy] [--host codex]`.
"""
from __future__ import annotations

import os
import pathlib
import re
import shutil
import sys

from . import features as _features
from . import maintainer as _maintainer

_PKG_DIR = pathlib.Path(__file__).resolve().parent


def _has_any_skill(d: pathlib.Path) -> bool:
    return d.is_dir() and any(
        (c / "SKILL.md").is_file() for c in d.iterdir() if c.is_dir()
    )


def find_skills_source(project_dir: pathlib.Path | str | None = None) -> pathlib.Path | None:
    """Locate the canonical skills directory.

    0. `project_dir` is the Scivo source checkout itself: its own
       `packages/skills` (see `maintainer.checkout_packages`).
    1. Bundled inside the installed package (wheel / `pip install git+…`):
       `co_scientist_local/skills/`.
    2. The repo's `packages/skills` — for an editable install *or* a repo
       cloned into the project. `parents[2]` of the package dir is the repo
       root (apps/local-mcp/co_scientist_local → repo).
    """
    if project_dir is not None:
        own = _maintainer.checkout_packages(project_dir, "skills")
        if own is not None and _has_any_skill(own):
            return own
    bundled = _PKG_DIR / "skills"
    if _has_any_skill(bundled):
        return bundled
    repo_skills = _PKG_DIR.parents[2] / "packages" / "skills"
    if _has_any_skill(repo_skills):
        return repo_skills
    return None


def _skill_names(source: pathlib.Path) -> list[str]:
    """Real skills only (dirs with a SKILL.md) — skips CLAUDE.md.template etc."""
    return sorted(
        c.name
        for c in source.iterdir()
        if c.is_dir() and (c / "SKILL.md").is_file()
    )


def skill_requires(skill_dir: pathlib.Path) -> set[str]:
    """What a skill says it needs: the frontmatter line `requires: video`.

    A skill whose every step calls a tool this machine does not have is not a
    skill here; it is a description that fires on "make a short" and then
    cannot do it. The video tools are gated (`features.video_enabled`) and the
    guide's video section with them — the seven video skills were not, so they
    were advertised on every machine (review 2026-11-11).
    """
    try:
        text = (skill_dir / "SKILL.md").read_text(encoding="utf-8")
    except OSError:
        return set()
    front = re.match(r"---\n(.*?)\n---", text, re.S)
    line = re.search(r"^requires:\s*(.+)$", front.group(1), re.M) if front else None
    return {w.strip().lower() for w in line.group(1).split(",")} - {""} if line else set()


def _video_wanted(project_dir: pathlib.Path) -> bool:
    """Is video on for THIS project — asked the way the server will ask.

    The server decides from its own environment, and that environment is
    written in the project's config (`.mcp.json` → env). A shell that runs
    `install-skills` does not have it. Deciding from the shell alone would
    unlink the video skills of a machine whose video is switched on in the
    config, on every update, until the next server start put them back. So
    the config is read too; only then the machine-wide signal (a token).
    """
    if os.environ.get("CO_SCIENTIST_ENABLE_VIDEO") is not None:
        return _features.video_enabled()
    for name in (".mcp.json", ".codex/config.toml", ".pi/mcp.json",
                 ".agents/mcp_config.json"):
        try:
            text = (project_dir / name).read_text(encoding="utf-8")
        except OSError:
            continue
        found = re.search(r"CO_SCIENTIST_ENABLE_VIDEO[\"']?\s*[:=]\s*[\"']?([A-Za-z0-9]+)", text)
        if found:
            return found.group(1).strip().lower() in ("1", "true", "yes", "on")
    return _features.video_enabled()


SKILL_DEST = {
    "claude": pathlib.Path(".claude") / "skills",
    "codex": pathlib.Path(".agents") / "skills",
    # Antigravity CLI reads the same directory Codex does.
    "agy": pathlib.Path(".agents") / "skills",
}


def install_skills(
    project_dir: pathlib.Path | str = ".",
    *,
    source: pathlib.Path | None = None,
    strategy: str = "symlink",  # or "copy"
    host: str = "claude",
) -> dict:
    """Link/copy each bundled skill into the host's skills dir under `project_dir`.

    Replaces an existing entry for any of *our* skill names (a stale symlink or
    a stale plain-dir copy) so an upgrade / `git pull` is reflected. Names that
    are not part of our set are never touched. Returns a summary dict.
    """
    if host not in SKILL_DEST:
        raise ValueError(f"unknown host {host!r}; one of {sorted(SKILL_DEST)}")
    project_dir = pathlib.Path(project_dir).resolve()
    source = source or find_skills_source(project_dir)
    # Also covers an explicitly-passed path that does not exist or holds no
    # skills: iterating it would raise FileNotFoundError rather than returning
    # the documented error dict.
    if source is None or not _has_any_skill(pathlib.Path(source)):
        return {"installed": [], "skipped": [], "source": None,
                "error": "no skills source found"}

    dest_root = project_dir / SKILL_DEST[host]
    dest_root.mkdir(parents=True, exist_ok=True)

    installed: list[str] = []
    skipped: list[str] = []
    held: list[str] = []
    video = _video_wanted(project_dir)
    for name in _skill_names(source):
        src = source / name
        dst = dest_root / name
        if "video" in skill_requires(src) and not video:
            # Not linked — and a link WE made earlier is taken away, so the
            # skill stops being offered. Only a symlink into this package: a
            # directory someone put there by hand is theirs.
            try:
                if dst.is_symlink() and pathlib.Path(os.readlink(dst)).resolve().parent == source.resolve():
                    dst.unlink()
            except OSError:
                pass
            held.append(name)
            continue
        try:
            if dst.is_symlink() or dst.is_file():
                dst.unlink()
            elif dst.is_dir():
                shutil.rmtree(dst)
            if strategy == "symlink":
                try:
                    dst.symlink_to(src, target_is_directory=True)
                except OSError:
                    shutil.copytree(src, dst)
            else:
                shutil.copytree(src, dst)
            installed.append(name)
        except OSError as e:
            skipped.append(f"{name}: {e}")

    out = {"installed": installed, "skipped": skipped, "host": host,
           "source": str(source), "dest": str(dest_root), "strategy": strategy}
    if held:
        out["held"] = held
        out["held_reason"] = ("video tools are off on this machine — set "
                              "CO_SCIENTIST_ENABLE_VIDEO=1 in the MCP env, or connect a "
                              "YouTube channel, and these link on the next start")
    return out


def _skill_description(skill_dir: pathlib.Path) -> str:
    """The frontmatter `description:` of a SKILL.md, first line only."""
    try:
        text = (skill_dir / "SKILL.md").read_text(encoding="utf-8")
    except OSError:
        return ""
    m = re.search(r"^description:\s*(.+)$", text, re.M)
    return (m.group(1).strip() if m else "")[:200]


def find_installed_skills(start: pathlib.Path | str | None = None) -> dict:
    """Where the skills a session can use actually are, seen from `start`.

    Walks UP from `start` (default: cwd) looking for a `.claude/skills` or
    `.agents/skills` that holds at least one skill. The host lists skills from
    the directory it was launched in; a session started two levels below the
    project root sees an empty listing, concludes the skills do not exist, and
    does the work by hand (feedback 7e36bc1d1d74). Skill INVOCATION by name
    still works from there — only the listing is quiet — so the fix is to say,
    from a call the agent must make anyway, where the skills are and how far
    above the session they sit.

    Returns {found, host, root, dest, levels_above, cwd, skills:[{name,
    description}]}; when nothing is found, `source` names the package's own
    copy so the agent can still see what exists.
    """
    cwd = pathlib.Path(start or pathlib.Path.cwd()).resolve()
    for levels, d in enumerate([cwd, *cwd.parents]):
        for host, rel in SKILL_DEST.items():
            dest = d / rel
            if _has_any_skill(dest):
                names = _skill_names(dest)
                return {
                    "found": True, "host": host, "root": str(d), "dest": str(dest),
                    "levels_above": levels, "cwd": str(cwd),
                    "skills": [{"name": n, "description": _skill_description(dest / n)}
                               for n in names],
                }
    source = find_skills_source()
    names = _skill_names(source) if source else []
    return {
        "found": False, "host": None, "root": None, "dest": None,
        "levels_above": None, "cwd": str(cwd),
        "source": str(source) if source else None,
        "skills": [{"name": n, "description": _skill_description(source / n)}
                   for n in names],
    }


def _claude_code_project(project_dir: pathlib.Path) -> bool:
    """Whether this directory is a Claude Code project.

    `.claude/` and `CLAUDE.md` are both written by `co-scientist link` before the
    MCP ever starts, so their presence is a reliable marker — and their ABSENCE
    means another host launched us. The same MCP now serves Pi (via
    pi-mcp-adapter, same .mcp.json), and Pi reads its skills from
    ~/.pi/agent/skills, never from .claude/. Creating .claude/ there would
    scatter symlinks nothing reads through the user's repo.

    Refresh what exists; never conjure it where it does not.
    """
    return (project_dir / ".claude").is_dir() or (project_dir / "CLAUDE.md").is_file()


def _codex_project(project_dir: pathlib.Path) -> bool:
    """Whether this directory was set up for Codex.

    Same principle as `_claude_code_project`: refresh what the setup script
    created (`.agents/skills`, or a `.codex/` config folder), never conjure it.
    `AGENTS.md` alone is NOT a marker — Pi reads that name too, and a Pi project
    must not grow an `.agents/skills` nothing reads.
    """
    if (project_dir / ".codex").is_dir():
        return True
    # `.agents/skills` alone is Codex's — unless the directory was wired for
    # Antigravity CLI, which reads the same one: calling that a Codex project
    # would have an update write `.codex/hooks.json` into it.
    return (project_dir / ".agents" / "skills").is_dir() and not _agy_project(project_dir)


def _agy_project(project_dir: pathlib.Path) -> bool:
    """Whether this directory was wired for Antigravity CLI: the workspace
    MCP config the setup writes is there."""
    return (project_dir / ".agents" / "mcp_config.json").is_file()


def hosts_to_refresh(project_dir: pathlib.Path) -> list[str]:
    """Which hosts' skill dirs exist here and should be re-linked on startup.

    A directory can be both (Claude Code and Codex used on the same checkout);
    then both are refreshed, so the two never run different skill versions.
    """
    hosts = []
    if _claude_code_project(project_dir):
        hosts.append("claude")
    if _codex_project(project_dir):
        hosts.append("codex")
    if _agy_project(project_dir):
        hosts.append("agy")
    return hosts


def install_skills_quietly() -> None:
    """Best-effort install for MCP startup. Never raises; logs to stderr.

    Disable with CO_SCIENTIST_SKIP_SKILL_INSTALL=1.
    """
    if os.environ.get("CO_SCIENTIST_SKIP_SKILL_INSTALL") == "1":
        return
    cwd = pathlib.Path.cwd()
    for host in hosts_to_refresh(cwd):   # empty under Pi — see _claude_code_project
        try:
            res = install_skills(cwd, host=host)
        except Exception as e:  # never break server startup
            print(f"co-scientist-local: skill install skipped ({e})", file=sys.stderr)
            continue
        if res.get("installed"):
            print(
                f"co-scientist-local: linked {len(res['installed'])} skills -> "
                f"{res.get('dest')}",
                file=sys.stderr,
            )
        elif res.get("error"):
            print(f"co-scientist-local: skills not installed ({res['error']})",
                  file=sys.stderr)


def cli(argv: list[str]) -> int:
    """`co-scientist-local install-skills` — explicit, pre-launch install."""
    import argparse

    p = argparse.ArgumentParser(
        prog="co-scientist-local install-skills",
        description="Link bundled skills into a project's skills dir "
                    "(.claude/skills for Claude Code, .agents/skills for Codex)",
    )
    p.add_argument("--dir", default=".", help="project dir (default: cwd)")
    p.add_argument("--copy", action="store_true",
                   help="copy skills instead of symlinking")
    p.add_argument("--host", default="claude", choices=sorted(SKILL_DEST),
                   help="which host's skills dir to write (default: claude)")
    args = p.parse_args(argv)

    res = install_skills(
        args.dir, strategy="copy" if args.copy else "symlink", host=args.host,
    )
    if res.get("error"):
        print(f"✗ {res['error']}", file=sys.stderr)
        return 1
    print(f"✓ Linked {len(res['installed'])} skills into {res['dest']}")
    print(f"  source: {res['source']} ({res['strategy']})")
    if res["installed"]:
        print("  " + ", ".join(res["installed"]))
    for s in res["skipped"]:
        print(f"  ⚠ {s}", file=sys.stderr)
    return 0
