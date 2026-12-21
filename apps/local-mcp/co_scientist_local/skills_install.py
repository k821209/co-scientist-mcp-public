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


# Hosts that get real directories, not links. agy 1.6.1 listed none of the
# skills linked into `.agents/skills/` — only its own six (a live session's
# report, feedback a91b70ce5e8b, 2026-12-21). Its documentation says the
# directory is scanned one level deep and says nothing about links. Whether a
# copy IS listed has not been seen either; it is what the documentation
# describes, which a link was not.
COPIED_FOR = frozenset({"agy"})
# Inside a copy we made: that it is ours (so a later run may replace or remove
# it) and what it was copied from (so an unchanged one is left alone — the
# server starts while the host is reading this directory).
COPY_MARK = ".scivo-skill"


def default_strategy(host: str, project_dir: pathlib.Path) -> str:
    """Copy for a host that does not read links — and for any host sharing
    that host's directory in a project wired for both. Codex and agy both read
    `.agents/skills/`: linking for one and copying for the other would rewrite
    every skill twice at each start."""
    if host in COPIED_FOR:
        return "copy"
    for other in COPIED_FOR:
        if SKILL_DEST.get(other) == SKILL_DEST.get(host) and _wired_for(other, project_dir):
            return "copy"
    return "symlink"


def _wired_for(host: str, project_dir: pathlib.Path) -> bool:
    return host == "agy" and _agy_project(project_dir)


def _fingerprint(src: pathlib.Path) -> str:
    """Files, bytes and the newest change under a skill: enough to tell that
    the package's copy has moved since ours was made."""
    count = size = newest = 0
    for path in src.rglob("*"):
        try:
            if path.is_file():
                st = path.stat()
                count, size, newest = count + 1, size + st.st_size, max(newest, st.st_mtime_ns)
        except OSError:
            continue
    return f"{count}:{size}:{newest}"


def _mark_of(dst: pathlib.Path) -> str | None:
    """What our mark in `dst` says, or None when `dst` is not a copy of ours."""
    try:
        if dst.is_symlink() or not dst.is_dir():
            return None
        return (dst / COPY_MARK).read_text(encoding="utf-8")
    except OSError:
        return None


def _copy_skill(src: pathlib.Path, dst: pathlib.Path) -> bool:
    """A real directory at `dst` holding `src`. False when the one there is
    already ours and current, and nothing was touched.

    Built beside the skills directory and moved in, so a host scanning the
    directory meanwhile sees the old skill or the new one, never half of one
    — and never a scratch folder it would list as a skill.
    """
    mark = f"{src}\n{_fingerprint(src)}\n"
    if _mark_of(dst) == mark:
        return False
    scratch = dst.parent.parent / f".{dst.parent.name}-{dst.name}.{os.getpid()}.new"
    if scratch.exists():
        shutil.rmtree(scratch)
    try:
        shutil.copytree(src, scratch)
        (scratch / COPY_MARK).write_text(mark, encoding="utf-8")
        if dst.is_symlink() or dst.is_file():
            dst.unlink()
        elif dst.is_dir():
            shutil.rmtree(dst)
        os.replace(scratch, dst)
    finally:
        if scratch.exists():
            shutil.rmtree(scratch, ignore_errors=True)
    return True


def install_skills(
    project_dir: pathlib.Path | str = ".",
    *,
    source: pathlib.Path | None = None,
    strategy: str | None = None,  # "symlink" or "copy"; None = what the host reads
    host: str = "claude",
) -> dict:
    """Link/copy each bundled skill into the host's skills dir under `project_dir`.

    Replaces an existing entry for any of *our* skill names (a stale symlink or
    a stale plain-dir copy) so an upgrade / `git pull` is reflected. Names that
    are not part of our set are never touched. Returns a summary dict:
    `installed` is every skill of ours that is there now, `written` the ones
    this call had to write.
    """
    if host not in SKILL_DEST:
        raise ValueError(f"unknown host {host!r}; one of {sorted(SKILL_DEST)}")
    project_dir = pathlib.Path(project_dir).resolve()
    strategy = strategy or default_strategy(host, project_dir)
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
    written: list[str] = []
    skipped: list[str] = []
    held: list[str] = []
    video = _video_wanted(project_dir)
    names = _skill_names(source)
    for name in names:
        src = source / name
        dst = dest_root / name
        if "video" in skill_requires(src) and not video:
            # Not linked — and one WE put there earlier is taken away, so the
            # skill stops being offered. Only a symlink into this package or a
            # copy carrying our mark: a directory someone put there by hand is
            # theirs.
            try:
                if dst.is_symlink() and pathlib.Path(os.readlink(dst)).resolve().parent == source.resolve():
                    dst.unlink()
                elif _mark_of(dst) is not None:
                    shutil.rmtree(dst)
            except OSError:
                pass
            held.append(name)
            continue
        try:
            if strategy == "symlink":
                if dst.is_symlink() or dst.is_file():
                    dst.unlink()
                elif dst.is_dir():
                    shutil.rmtree(dst)
                try:
                    dst.symlink_to(src, target_is_directory=True)
                except OSError:
                    shutil.copytree(src, dst)
                written.append(name)
            elif _copy_skill(src, dst):
                written.append(name)
            installed.append(name)
        except OSError as e:
            skipped.append(f"{name}: {e}")

    removed: list[str] = []
    if strategy == "copy":
        # A skill the package no longer has. A link to it would dangle and the
        # host would drop it; a copy would go on being offered for good.
        try:
            entries = sorted(dest_root.iterdir())
        except OSError:
            entries = []
        for entry in entries:
            if entry.name not in names and _mark_of(entry) is not None:
                try:
                    shutil.rmtree(entry)
                    removed.append(entry.name)
                except OSError:
                    pass

    out = {"installed": installed, "written": written, "skipped": skipped, "host": host,
           "source": str(source), "dest": str(dest_root), "strategy": strategy}
    if removed:
        out["removed"] = removed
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
            did = "linked" if res.get("strategy") == "symlink" else "copied"
            print(
                f"co-scientist-local: {did} {len(res['installed'])} skills -> "
                f"{res.get('dest')}",
                file=sys.stderr,
            )
        elif res.get("error"):
            print(f"co-scientist-local: skills not installed ({res['error']})",
                  file=sys.stderr)
        # The note on how this host calls the tools, too. `update` run in
        # another folder upgrades the package and says "skills are refreshed
        # when the project's next session starts" — and this is that start. A
        # project was left with the note an earlier build wrote, the one that
        # sent the model looking for a fault (feedback d0a26560b703). Only our
        # own paragraph is added or replaced (`context_file.add_host_note`).
        try:
            from . import context_file as _context_file
            if _context_file.add_host_note(cwd, host):
                print(f"co-scientist-local: brought the context file's note on how {host} "
                      "calls the tools up to date", file=sys.stderr)
        except Exception:  # never break server startup
            pass


def cli(argv: list[str]) -> int:
    """`co-scientist-local install-skills` — explicit, pre-launch install."""
    import argparse

    p = argparse.ArgumentParser(
        prog="co-scientist-local install-skills",
        description="Link bundled skills into a project's skills dir "
                    "(.claude/skills for Claude Code, .agents/skills for Codex; "
                    "copied, not linked, for Antigravity CLI)",
    )
    p.add_argument("--dir", default=".", help="project dir (default: cwd)")
    p.add_argument("--copy", action="store_true",
                   help="copy skills instead of symlinking (already the way for "
                        "a host that does not read links: agy)")
    p.add_argument("--host", default="claude", choices=sorted(SKILL_DEST),
                   help="which host's skills dir to write (default: claude)")
    args = p.parse_args(argv)

    res = install_skills(
        args.dir, strategy="copy" if args.copy else None, host=args.host,
    )
    if res.get("error"):
        print(f"✗ {res['error']}", file=sys.stderr)
        return 1
    did = "Linked" if res["strategy"] == "symlink" else "Copied"
    print(f"✓ {did} {len(res['installed'])} skills into {res['dest']}")
    print(f"  source: {res['source']} ({res['strategy']})")
    # The skills name tools as `mcp__scivo__<name>`. Where a host calls them
    # another way, the context file has to say so, and this command is what an
    # update runs for a project wired before it did.
    from . import context_file as _context_file
    if _context_file.add_host_note(args.dir, args.host):
        print(f"  added to the context file: how {args.host} calls the tools")
    if res["installed"]:
        print("  " + ", ".join(res["installed"]))
    for s in res["skipped"]:
        print(f"  ⚠ {s}", file=sys.stderr)
    return 0
