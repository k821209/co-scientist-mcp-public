"""Wire a project directory to a host, from the host table.

`python -m co_scientist_local wire --host claude --project <pid> --key <key>`

This is the branching the one-line installer needs, kept in Python rather than
in shell: it is a per-host table lookup plus two file writes, and in a shell
script it would be a `case` statement that nothing tests. The installer stays
thin — a virtualenv, a symlink, and a call to this.

What differs per host comes from `hosts.py`, which is the one copy. What is the
same for every host lives here: the server name (`scivo`), the key in the
environment rather than on a command line in the shell's history, the skills
linked where that host looks for them, and the config kept out of git.

The harness is deliberately NOT handled here: `scivo setup` already writes the
same file AND verifies that the key binds to the project it was given, which is
the check that catches a key pasted from another project's Setup tab. Having
two code paths write the same file, one of them weaker, is how they drift.
"""
from __future__ import annotations

import argparse
import json
import pathlib
import subprocess
import sys

from . import context_file
from .hosts import host as get_host
from .pi_direct import PI_DIRECT_TOOLS

SERVER_NAME = "scivo"

# Environment variable NAMES forwarded to the MCP under Codex, which hands a
# server only HOME/PATH/LANG/… and never the shell's environment.
# tests/test_skill_audit.py derives the truth from what the MCP source actually
# reads and fails if this list drifts. (The dashboard kept a second copy until
# its by-hand steps were removed, 2026-11-16.)
CODEX_FORWARDED_ENV = (
    "CO_SCIENTIST_CHECKOUT",
    "CO_SCIENTIST_DASHBOARD_URL",
    "CO_SCIENTIST_ENABLE_VIDEO",
    "CO_SCIENTIST_EXCHANGE_URL",
    "CO_SCIENTIST_FIRESTORE_TIMEOUT",
    "CO_SCIENTIST_GENERATE_IMAGE_URL",
    "CO_SCIENTIST_MEMORY_SEED",
    "CO_SCIENTIST_PROJECT_ID",
    "CO_SCIENTIST_SERVERS_CACHE",
    "CO_SCIENTIST_SKIP_AGENT_INSTALL",
    "CO_SCIENTIST_SKIP_SKILL_INSTALL",
    "CO_SCIENTIST_SKIP_VERSION_CHECK",
    "CO_SCIENTIST_UID",
    "CO_SCIENTIST_USE_MEMORY",
    "CO_SCIENTIST_YOUTUBE_TOKEN",
    "FASTMCP_LOG_LEVEL",
    "FIREBASE_PROJECT_ID",
    "FIREBASE_STORAGE_BUCKET",
    "FIREBASE_WEB_API_KEY",
    "GOOGLE_APPLICATION_CREDENTIALS",
    "SCIVO_CLIENT_ID",
    "SCIVO_NETLOG",
    "SCIVO_NETLOG_PATH",
    "SCIVO_USAGE",
    "SCIVO_USAGE_AS",
    "SCIVO_USAGE_DIR",
    "YOUTUBE_CLIENT_ID",
    "YOUTUBE_CLIENT_SECRET",
)


def mcp_json(api_key: str, interpreter: str, *, host_id: str = "claude") -> str:
    """The `.mcp.json` Claude Code and Pi both read — and, for `agy`, the
    `.agents/mcp_config.json` Antigravity CLI reads: the same `mcpServers` map.

    `command` is the interpreter that HAS the package, never a bare `python3`:
    that resolves through PATH and picks a different one under another shell,
    which is the single most common way a working install stops working.

    Pi's adapter reads two more keys from the same file, and without them a
    Pi install does not work with the skills at all:
      - `toolPrefix: "mcp"` yields `mcp__scivo__<tool>`, the name every skill
        writes. The adapter's DEFAULT is `<server>_<tool>`.
      - `directTools` is a LIST (pi_direct.py), not `true`.
    """
    doc: dict = {"mcpServers": {SERVER_NAME: {
        "type": "stdio",
        "command": interpreter,
        "args": ["-m", "co_scientist_local"],
        "env": {"CO_SCIENTIST_API_KEY": api_key},
    }}}
    if host_id == "pi":
        doc["directTools"] = list(PI_DIRECT_TOOLS)
        doc["toolPrefix"] = "mcp"
    if host_id == "agy":
        # Antigravity's entry is told apart by its transport key — `command`
        # for a local server — and its page lists no `type`. An entry is
        # written with the keys that page names and no others.
        del doc["mcpServers"][SERVER_NAME]["type"]
    return json.dumps(
        doc,
        indent=2,
    ) + "\n"


def codex_toml(api_key: str, interpreter: str) -> str:
    """The `.codex/config.toml` Codex reads, walking up from the cwd."""
    q = json.dumps                      # TOML basic strings share JSON escapes
    names = "\n".join(f"  {q(name)}," for name in CODEX_FORWARDED_ENV)
    return f"""# Scivo — Codex project config. Holds this project's API key in
# clear text: keep it out of git.

[mcp_servers.{SERVER_NAME}]
command = {q(interpreter)}
args = ["-m", "co_scientist_local"]
env = {{ CO_SCIENTIST_API_KEY = {q(api_key)} }}
# Codex gives a server 10 s to start by default. This one exchanges the API key
# for a token and links the skills first, which on a slow network is longer —
# and the failure reads as "no scivo tools", not as a timeout.
startup_timeout_sec = 30
# Codex hands an MCP server only HOME/PATH/LANG/… — not your shell's
# environment. Names only; values come from your shell, and a name that is not
# set is skipped.
env_vars = [
{names}
]

# The skills run ssh, pip and curl through Codex's shell tool. The default
# workspace-write sandbox has no network, so without this every remote job and
# every install is a sandbox denial rather than a run.
[sandbox_workspace_write]
network_access = true
"""


def existing_key(path: pathlib.Path) -> str | None:
    """The API key already in a host config we wrote, or None.

    What it answers is "is this the same project's config as the one being
    asked for?", which decides between an idempotent rewrite and a refusal.
    None covers both "no file" and "a file this did not write", and both get
    the refusal: a config with content we do not recognise is the one case
    where overwriting could destroy something a person wrote by hand.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    if path.suffix == ".json":
        try:
            servers = (json.loads(text) or {}).get("mcpServers") or {}
        except ValueError:
            return None
        # Hand-edited configs are the reason this is defensive: a `scivo`
        # entry that is a string, not an object, raised AttributeError here
        # instead of returning "not ours" — turning a refusal into a crash.
        server = servers.get(SERVER_NAME)
        env = server.get("env") if isinstance(server, dict) else None
        key = env.get("CO_SCIENTIST_API_KEY") if isinstance(env, dict) else None
        return str(key) if key else None
    import re
    m = re.search(r'CO_SCIENTIST_API_KEY\s*=\s*"([^"]+)"', text)
    return m.group(1) if m else None


def _ignore(root: pathlib.Path, *entries: str) -> None:
    """Add entries to .gitignore once. A config holding an API key that is also
    tracked is the loudest way to leak one."""
    path = root / ".gitignore"
    have = path.read_text().splitlines() if path.is_file() else []
    missing = [e for e in entries if e not in have]
    if not missing:
        return
    text = ("\n".join(have) + "\n" if have and have[-1].strip() else "".join(
        line + "\n" for line in have))
    path.write_text(text + "\n".join(
        ["# Scivo — holds this project's API key"] + missing) + "\n")


def wire(host_id: str, *, api_key: str, project: str | None, root: pathlib.Path,
         interpreter: str, force: bool = False) -> dict:
    """Write the host's config and link its skills. Returns what it did."""
    spec = get_host(host_id)
    if host_id == "harness":
        raise SystemExit(
            "the harness wires itself, and verifies the key against the "
            "project while doing it:\n"
            f"  scivo setup --project {project or '<pid>'} --key <key>")

    target = root / spec.config_path
    # Re-running the installer is how an install is UPDATED — the pip install
    # is an --upgrade — and for anyone whose install predates `co_scientist_local
    # update` it is the only way. So a config that is already this project's is
    # rewritten rather than refused: the first version died here with "pass
    # --force", after the upgrade had already succeeded, which reads as a
    # failed update. A config holding a DIFFERENT key, or one this did not
    # write, is still refused — that is the case where overwriting loses
    # something.
    rewriting = False
    if target.exists() and not force:
        if existing_key(target) == api_key:
            rewriting = True
        else:
            raise SystemExit(
                f"{target} already exists and is not this project's config — "
                "pass --force to replace it, or edit it by hand. Refusing to "
                "overwrite a config that may hold another project's key.")
    target.parent.mkdir(parents=True, exist_ok=True)
    body = (codex_toml(api_key, interpreter) if spec.config_format == "toml"
            else mcp_json(api_key, interpreter, host_id=host_id))
    target.write_text(body)
    _ignore(root, spec.config_path)
    # The file the session reads first. Not ignored: it holds no key.
    context = context_file.ensure(root, project, config=spec.config_path,
                                  context=spec.context_file, host_id=host_id)

    # Skills, where this host looks for them — from the table, not from a
    # default here. Two bugs came out of deciding it in this function: the
    # first version ran `install-agents`, which installs Claude Code SUBAGENTS
    # into .claude/agents and left a Codex project with an empty skills
    # directory; the second ran `install-skills --host claude` for Pi, which
    # creates a `.claude/skills` Pi does not read, in a project the table's own
    # caveat says keeps no `.claude/` at all. An empty tuple is now a host
    # saying "nothing to link", which is Pi's actual answer.
    steps = [list(step) for step in spec.skill_steps]
    linked = []
    for step in steps:
        done = subprocess.run(
            [interpreter, "-m", "co_scientist_local", *step, "--dir", str(root)],
            capture_output=True, text=True)
        linked.append({"command": " ".join(step), "ok": done.returncode == 0,
                       "detail": (done.stdout or done.stderr).strip()[-200:]})
    return {"host": host_id, "config": str(target), "rewritten": rewriting,
            "context": context, "skills": linked,
            "next": [spec.sign_in, spec.start], "caveats": list(spec.caveats)}


def cli(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m co_scientist_local wire",
        description="wire this directory to an agent host, from the host table")
    parser.add_argument("--host", required=True)
    parser.add_argument("--key", help="the project API key (else $CO_SCIENTIST_API_KEY)")
    parser.add_argument("--project", help="the project id — written into the context file "
                                          "(CLAUDE.md / AGENTS.md), which is what a session "
                                          "checks the key against")
    parser.add_argument("--dir", default=".", help="the project directory")
    parser.add_argument("--python", default=sys.executable,
                        help="the interpreter that HAS the package")
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args(argv)

    import os
    api_key = args.key or os.environ.get("CO_SCIENTIST_API_KEY") or ""
    if not api_key:
        print("no key: pass --key or set CO_SCIENTIST_API_KEY", file=sys.stderr)
        return 2
    out = wire(args.host, api_key=api_key, project=args.project,
               root=pathlib.Path(args.dir).expanduser().resolve(),
               interpreter=args.python, force=args.force)
    print(f"{'rewrote' if out['rewritten'] else 'wrote'} {out['config']}")
    context = out["context"]
    if context.get("renamed"):
        print(f"{context['renamed']} call{'s' if context['renamed'] != 1 else ''} in "
              f"{context['file']} named the server's old name — now mcp__scivo__*")
    if context["state"] == "written":
        print(f"wrote {context['file']}")
    elif context["state"] == "kept":
        print(f"kept your {context['file']}")
    elif context["state"] == "names another project":
        print(f"\n  !! {context['file']} exists and does not name project {args.project}.")
        print("     It was left alone. A session here will stop at its first step, or skip")
        print("     the check — fix the project id in it, or delete it and run this again.\n")
    else:
        print(f"no {context['file']} ({context['state']}) — a session has nothing to check "
              "the key against")
    for row in out["skills"]:
        if row["ok"]:
            print(f"{row['command']}: ok")
            continue
        # Not fatal — the config is written and the tools work — but a session
        # with no skills looks like a session with no workflows, and the line
        # that said only "FAILED" gave nothing to do about it.
        print(f"\n  !! {row['command']} did not link the skills: {row['detail']}")
        print("     The tools work without them; the /paper-export, /analysis-run "
              "… workflows do not.")
        print(f"     Retry:  {args.python} -m co_scientist_local {row['command']} "
              f"--dir {args.dir}\n")
    print("\nnext:")
    for line in out["next"]:
        print(f"  {line}")
    for caveat in out["caveats"]:
        print(f"  · {caveat}")
    return 0
