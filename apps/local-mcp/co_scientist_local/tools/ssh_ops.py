"""SSH-bound server tools — port of the original src/servers.py operational layer.

All SSH and rsync calls go through `state.require_ssh()` / `state.require_rsync()`,
which fall back to subprocess-based executors in production and accept fakes
in tests.

Provides:
- server_status — live load/memory/our-jobs + politeness warnings
- submit_remote_job — politeness check + rsync + nohup launch (pidfile-idempotent)
- tail_remote_log — last N lines of run log (remote or local)
- kill_remote_job — SIGKILL recorded PID + mark run finished
- poll_remote_pids — close phantom rows for a host
- auto_finish_stale_runs — bulk cleanup across hosts (PID rows AND pid-less
  provenance rows, each counted separately in the result)
- scan_untracked_jobs — find detached job-like processes not in analysis_runs
"""
from __future__ import annotations

import hashlib
import json
import os
import pathlib
import re
import secrets
import time as _time
import shlex
from datetime import datetime, timedelta, timezone

from ..backends.base import NotFound
from ..state import State
from ..util import now_iso
from . import analyses as _analyses
from .runs import (
    _new_run_key,
    bump_heartbeat,
    get_analysis_run,
    list_analysis_runs,
    mark_run_finished,
    record_analysis_run,
)
from .servers import get_server, registered_env as _registered_env


# Marker echoed before a remote `ps`: its presence proves the remote shell ran, so
# `ps` exiting 1 ("no matching process" — the normal state once a batch finishes)
# is never mistaken for an ssh failure. See poll_remote_pids.
_PS_SENTINEL = "__cosci_ps__"

# ──────────────────────────────────────────────────────────────────────────────
# Parsers
# ──────────────────────────────────────────────────────────────────────────────


def _parse_uptime(s: str) -> dict:
    """Parse the load-average tail of `uptime`."""
    m = re.search(r"load average[s]?:\s*([\d.]+)[, ]+([\d.]+)[, ]+([\d.]+)", s)
    if not m:
        return {}
    return {
        "load_1": float(m.group(1)),
        "load_5": float(m.group(2)),
        "load_15": float(m.group(3)),
    }


def _parse_free_g(s: str) -> dict:
    """Parse `free -g` output (Linux). macOS lacks `free`, returns {}."""
    for line in s.splitlines():
        if line.lower().startswith("mem:"):
            parts = line.split()
            try:
                return {
                    "total_gb": int(parts[1]),
                    "used_gb": int(parts[2]),
                    "free_gb": int(parts[3]),
                    "available_gb": int(parts[6]) if len(parts) >= 7 else int(parts[3]),
                }
            except (ValueError, IndexError):
                return {}
    return {}


def _split_sections(out: str) -> dict[str, list[str]]:
    """Split `---marker---` delimited output into named sections."""
    sections: dict[str, list[str]] = {}
    cur: str | None = None
    for line in out.splitlines():
        m = re.match(r"^---(\w+)---$", line)
        if m:
            cur = m.group(1)
            sections[cur] = []
        elif cur is not None:
            sections[cur].append(line)
    return sections


# ──────────────────────────────────────────────────────────────────────────────
# server_status
# ──────────────────────────────────────────────────────────────────────────────


def server_status(
    state: State,
    alias: str,
    *,
    our_pids: list[int] | None = None,
) -> dict:
    """SSH the server and report load / memory / our jobs / warnings.

    If `our_pids` is None, the unfinished PIDs recorded for this host across
    all analyses (the user's papers) are queried automatically.
    """
    server = get_server(state, alias)
    ssh = state.require_ssh()
    cores = server.get("cores") or 1
    user = server["user"]

    if our_pids is None:
        our_pids = _collect_unfinished_pids_for_host(state, alias)

    pids_arg = ",".join(str(p) for p in our_pids) if our_pids else ""
    cmd = (
        "echo '---uptime---'; uptime; "
        "echo '---free---'; free -g 2>/dev/null || echo 'no-free'; "
        "echo '---others---'; "
        f"(ps -e -o user= -o pcpu= 2>/dev/null | "
        f"awk -v me={shlex.quote(user)} '$1!=me && $2+0>10 {{c++}} END{{print c+0}}'); "
        + (f"echo '---ours---'; ps -p {pids_arg} -o pid=,etime=,cmd= 2>/dev/null || true; "
           if pids_arg else "echo '---ours---'; ")
        + "true"
    )
    rc, out, err = ssh.run(server, cmd)
    if rc != 0:
        message = (err or "").strip() or f"ssh exit={rc}"
        # "unreachable" is a claim about the host, and it was wrong on the host
        # that produced this report: up, idle, accepting work, and 24 s into a
        # login that runs update-motd scripts. Say which of the two happened
        # (feedback 92515583fea8).
        timed_out = "no answer within" in message
        return {
            "alias": alias, "host": server["host"],
            # Not a claim either way when the probe simply ran out of time.
            "online": None if timed_out else False,
            "error": message,
            "warnings": [
                "the probe timed out — this says nothing about whether the host "
                "is up; a slow login looks exactly like this, and the next call "
                "reuses the multiplexed connection"
                if timed_out else "server unreachable"
            ],
        }

    sections = _split_sections(out)
    load = _parse_uptime("\n".join(sections.get("uptime", [])))
    mem = _parse_free_g("\n".join(sections.get("free", [])))

    others_heavy = 0
    if sections.get("others"):
        try:
            others_heavy = int(sections["others"][0].strip() or "0")
        except (ValueError, IndexError):
            others_heavy = 0

    our_running: list[dict] = []
    for line in sections.get("ours", []):
        line = line.strip()
        if not line or line.startswith("PID"):
            continue
        parts = line.split(None, 2)
        if len(parts) >= 3:
            try:
                our_running.append({
                    "pid": int(parts[0]), "etime": parts[1], "cmd": parts[2],
                })
            except ValueError:
                continue

    warnings: list[str] = []
    shared = bool(server.get("load_is_shared"))
    if load.get("load_1") is not None and load["load_1"] >= cores:
        warnings.append(
            f"load avg 1min={load['load_1']:.2f} >= {cores} cores; "
            + ("this machine is registered as shared, so it may be other tenants' work "
               "that `ps` here does not show" if shared else "another user may be busy")
        )
    if mem.get("total_gb") and mem.get("available_gb") is not None:
        if mem["available_gb"] < max(2, mem["total_gb"] * 0.10):
            warnings.append(
                f"available memory {mem['available_gb']}GB < 10% of {mem['total_gb']}GB"
            )
    if others_heavy > 0:
        warnings.append(f"{others_heavy} other-user process(es) using >10% CPU")

    alive = {r["pid"] for r in our_running}
    dead_pids = [p for p in our_pids if p not in alive]

    polite_max = int(cores * (server.get("polite_max_cores_pct") or 50) / 100)
    return {
        "alias": alias, "host": server["host"], "online": True,
        "cores": cores, "load": load, "load_is_shared": shared, "memory": mem,
        "other_users_heavy_count": others_heavy,
        "our_running": our_running,
        "dead_pids": dead_pids,
        "polite_max_workers": polite_max,
        "warnings": warnings,
    }


def _collect_unfinished_pids_for_host(state: State, host: str) -> list[int]:
    """Walk all papers/analyses for the user and gather unfinished PIDs on `host`."""
    out: list[int] = []
    for paper_slug, analysis_name in _analyses.iter_analyses(state):
        if True:
            for r in list_analysis_runs(
                state, paper_slug, analysis_name, unfinished_only=True, host=host,
            ):
                if r.get("pid"):
                    out.append(r["pid"])
    return out


# ──────────────────────────────────────────────────────────────────────────────
# submit_remote_job
# ──────────────────────────────────────────────────────────────────────────────


# Where a job reports its own state. Public on purpose: every call is
# authorised by a token that is good for one run and is cleared when that run
# closes (apps/cloud-functions/report-run).
REPORT_RUN_URL = "https://us-central1-co-scientist-5af1a.cloudfunctions.net/report_run"

# Posted by the job, not by a session: python3 + stdlib only, no curl, and no
# credentials on disk beyond the one-run token. A failed report must never kill
# the job — but it must not be INVISIBLE either, which is what "every failure
# swallowed" bought: six 404s and then `rc=0`, under a `|| true`, so "reported"
# and "gave up" were the same observable. The POST is the only thing that
# carries this run's exit code off the machine; when it does not go through,
# the last error goes to stderr (the wrapper's stderr IS the job log) and the
# script exits non-zero (feedback 9e655a516640).
_REPORTER = r"""#!/usr/bin/env python3
import json, sys, time, urllib.request
CFG = __CFG__
def _tail():
    try:
        with open(CFG["log"], "rb") as fh:
            fh.seek(0, 2)
            size = fh.tell()
            fh.seek(max(0, size - 8000))
            text = fh.read().decode("utf-8", "replace")
        return "\n".join(text.splitlines()[-40:]) or None
    except Exception:
        return None
def main():
    event = sys.argv[1] if len(sys.argv) > 1 else "heartbeat"
    body = dict(CFG["ids"])
    body["event"] = "finished" if event == "finish" else "heartbeat"
    if event == "finish":
        try:
            body["exit_code"] = int(sys.argv[2])
        except (IndexError, ValueError):
            body["exit_code"] = -1
    tail = _tail()
    if tail:
        body["log_tail"] = tail
    data = json.dumps(body).encode("utf-8")
    # The finish report is the one that matters, so it retries: the run row is
    # written just after the launch returns, and a job that ends in under a
    # second can otherwise report before the row exists.
    attempts = 6 if event == "finish" else 2
    last = None
    for n in range(attempts):
        try:
            req = urllib.request.Request(
                CFG["url"], data=data,
                headers={"Content-Type": "application/json"}, method="POST")
            with urllib.request.urlopen(req, timeout=10) as resp:
                resp.read()
            return 0
        except Exception as exc:
            detail = ""
            try:
                detail = " " + exc.read().decode("utf-8", "replace")[:200]
            except Exception:
                pass
            last = "%s: %s%s" % (type(exc).__name__, exc, detail)
            # 403/400 will not become 200 by waiting: a spent or wrong token
            # and a malformed body are decided, and the ladder only buries the
            # server's own explanation under 23 seconds of silence. 404 DOES
            # retry — that is the sub-second race this ladder exists for, the
            # run row being written just after the launch returns.
            code = getattr(exc, "code", None)
            if code in (400, 403):
                sys.stderr.write(
                    "[scivo] self-report (%s) REFUSED, not retried: %s\n"
                    % (body["event"], last))
                return 1
            if n + 1 < attempts:
                # Short and bounded: the only race this retries around is the
                # run row being written just after the launch returns, which is
                # sub-second. The old 3/6/9/12/15 ladder kept the wrapper alive
                # ~70s past its payload, and `wait_for_run` honestly reported
                # the wrapper's pid as running all the while.
                time.sleep(min(2 ** n, 8))
    sys.stderr.write(
        "[scivo] self-report (%s) FAILED after %d attempts: %s\n"
        % (body["event"], attempts, last))
    return 1
sys.exit(main())
"""


def _reporter_script(ids: dict, log_filename: str) -> str:
    """The reporter, with this run's identifiers and token baked in."""
    cfg = json.dumps({"url": REPORT_RUN_URL, "ids": ids, "log": log_filename})
    return _REPORTER.replace("__CFG__", cfg)


# A script-driven run's real parameter set is the FILE, not the dict somebody
# retyped into `params`. The record pinned `command` and `workdir` and nothing
# about the code: edit a stage script tomorrow and the row still reads exactly
# the same while describing a computation that no longer exists — and
# `compare_run_params`, which the guide presents as the check that validates a
# comparison table, called two such runs comparable (feedback 22147cb7e721).
_SCRIPT_IN_COMMAND = re.compile(
    r"(?:^|[\s;&|])(?:bash|sh|zsh|python3?|Rscript|perl)\s+(?:-\S+\s+)*"
    r"(?P<path>[^\s;&|<>]+\.(?:sh|py|R|r|pl))"
    r"|(?:^|[\s;&|])(?P<direct>\./[^\s;&|<>]+)",
)
# Bounded on purpose: this runs before every launch and must not turn into a
# directory walk of someone's data.
_MAX_HASHED_SCRIPTS = 40


def script_in_command(command: str) -> str | None:
    """The script path a command runs, if it names one."""
    m = _SCRIPT_IN_COMMAND.search(command or "")
    if not m:
        return None
    return m.group("path") or m.group("direct")


def _hash_scripts(ssh, server, remote_dir: str, command: str) -> dict:
    """Pin the code: the script the command names, and every sibling script.

    One SSH round trip, `sha256sum` over a few kB. Returns the fields to store;
    empty when nothing could be hashed, and the CALLER says so rather than
    recording silence as "no scripts" — a run whose code was not pinned must
    not look like a run whose code has no scripts.
    """
    named = script_in_command(command)
    probe = (
        f"cd {shlex.quote(remote_dir)} 2>/dev/null || exit 0; "
        # The named script first, with its size and mtime; then every sibling
        # at depth 1, newest first, capped.
        + (f"if [ -f {shlex.quote(named)} ]; then "
           f"stat -c 'NAMED %n %s %Y' {shlex.quote(named)}; "
           f"sha256sum {shlex.quote(named)} | sed 's/^/HASH /'; fi; "
           if named else "")
        + "find . -maxdepth 1 -type f \\( -name '*.sh' -o -name '*.py' -o -name '*.R' \\) "
          f"-printf '%f\\n' 2>/dev/null | head -n {_MAX_HASHED_SCRIPTS} | "
          "while read -r f; do sha256sum \"$f\" | sed 's/^/SIB /'; done"
    )
    try:
        rc, out, _ = ssh.run(server, probe, timeout=30)
    except Exception:
        return {}
    if rc != 0:
        return {}
    fields: dict = {}
    scripts: list[dict] = []
    for line in (out or "").splitlines():
        parts = line.split()
        if parts[:1] == ["NAMED"] and len(parts) >= 4:
            fields["script_path"] = f"{remote_dir}/{parts[1].lstrip('./')}"
            try:
                fields["script_bytes"] = int(parts[2])
                fields["script_mtime"] = _iso_from_epoch(parts[3])
            except (ValueError, IndexError):
                pass
        elif parts[:1] == ["HASH"] and len(parts) >= 2:
            fields["script_sha256"] = parts[1]
        elif parts[:1] == ["SIB"] and len(parts) >= 3:
            scripts.append({"name": parts[2].lstrip("./"), "sha256": parts[1]})
    if scripts:
        fields["scripts"] = sorted(scripts, key=lambda x: x["name"])[:_MAX_HASHED_SCRIPTS]
    return fields


def _iso_from_epoch(value: str) -> str:
    import datetime
    return (datetime.datetime.fromtimestamp(int(value), datetime.timezone.utc)
            .isoformat().replace("+00:00", "Z"))


_ACTIVATE_FAILED = "SCIVO_ENV_NOT_ACTIVATED"
_ACTIVATE_RC = 97
_CD_RC = 96


class _NoActivation(ValueError):
    """The named env cannot be activated as it is registered."""


# Where the installer puts the binary when nobody chose: `~/.local/bin` (the
# install script), `~/bin`, `~/micromamba/bin` (older write-ups).
_MICROMAMBA_HOMES = ("$HOME/.local/bin/micromamba", "$HOME/bin/micromamba",
                     "$HOME/micromamba/bin/micromamba")


def _micromamba_activation(where: str | None, env_name: str) -> str:
    """Enter a micromamba env with the one call its own shell hook makes.

    `micromamba activate` is a shell FUNCTION the hook defines, and the hook
    is installed in a startup file a job's shell does not read. Under that
    function is `micromamba shell activate`, which prints the exports: no
    function, no startup file, and `-s posix` reads the same in bash, sh and
    zsh — the launch runs in whatever the account's login shell is.

    The binary is looked for because the same startup file is what put it on
    PATH: what the shell names (`MAMBA_EXE`), then PATH, then the home
    folders an installer uses. Not found is said in words on stderr, which
    the refusal carries back.
    """
    target = f"-p {shlex.quote(where)}" if where else f"-n {shlex.quote(env_name)}"
    homes = " ".join(f'"{h}"' for h in _MICROMAMBA_HOMES)
    return (
        '{ _mm="${MAMBA_EXE:-}"; [ -x "$_mm" ] || '
        "_mm=$(command -v micromamba 2>/dev/null) || _mm=; "
        f'for _c in {homes}; do [ -n "$_mm" ] && break; '
        '[ -x "$_c" ] && _mm=$_c; done; '
        '[ -n "$_mm" ] || { echo "micromamba was not found: not $MAMBA_EXE, '
        'not on PATH, not in ~/.local/bin, ~/bin or ~/micromamba/bin" >&2; '
        "false; }; } && "
        f'_act=$("$_mm" shell activate -s posix {target}) && eval "$_act"')


def _activation(state: State, server: dict, env_name: str) -> str:
    """The shell line that puts a job inside `env_name` on `server`.

    Read from how the env is REGISTERED. It was `conda activate <name>` for
    every env: a venv, which conda has never heard of, was named on the run
    row and never entered (feedback 06cccd6f261d).

    A name with no record is taken as a conda env, as before — most are, and
    not every one is registered — and so is a name that is a path (conda
    activates a prefix). Whether the line WORKS is the launch's to check.
    """
    alias = server.get("alias") or ""
    env = _registered_env(state, alias, env_name) or {}
    kind = env.get("env_type") or "conda"
    where = env.get("env_path")
    if kind == "venv":
        if not where:
            raise _NoActivation(
                f"env {env_name!r} on {alias!r} is registered as a venv with no "
                f"env_path, so there is nothing to activate it by. Say where it "
                f"lives — update_server_env({alias!r}, {env_name!r}, "
                f"env_path=\"/abs/path/to/venv\") — or pass env_name=\"\" and "
                f"call the venv's python by its path in the command.")
        return f". {shlex.quote(where + '/bin/activate')}"
    if kind == "module":
        # `module` is a shell function a non-interactive shell may not have.
        return ("{ command -v module >/dev/null 2>&1 || "
                ". /etc/profile.d/modules.sh; } && "
                f"module load {shlex.quote(env_name)}")
    if kind == "micromamba":
        return _micromamba_activation(where, env_name)
    target = shlex.quote(where or env_name)
    if server.get("conda_root"):
        return (f"source {shlex.quote(server['conda_root'])}/etc/profile.d/conda.sh"
                f" && conda activate {target}")
    return f"conda activate {target}"


def submit_remote_job(
    state: State,
    paper_slug: str,
    analysis_name: str,
    *,
    command: str,
    server_alias: str,
    env_name: str | None = None,
    workers: int | None = None,
    local_dir: str | None = None,
    sync_files: bool = True,
    force: bool = False,
    params: dict | None = None,
    datasets: list[str] | None = None,
    pipeline: str | None = None,
    pipeline_version: str | None = None,
) -> dict:
    """Politeness-checked SSH job submission with pidfile idempotency.

    Steps:
        1. server_status → block if load >= cores or workers > polite cap (unless force=True)
        2. SSH `mkdir -p remote_dir`
        3. rsync local_dir → remote_dir (if sync_files=True)
        4. SSH-launch under nohup, capture PID via deterministic pidfile.
           If a live PID already runs the same command, return "existing".
        5. Record an analysis_runs row.
    """
    # Before the server is touched: a pipeline name that is not registered
    # stops the call here, not after a job is already running.
    from . import pipelines as _pipelines
    made_by = _pipelines.for_run(state, pipeline, pipeline_version)
    # Everything that can fail is checked BEFORE a process is spawned. It was
    # not: `record_analysis_run` is step 5, and it is what raises "analysis
    # 'x' not found" — so a submit against a typo'd or not-yet-created analysis
    # launched the job, failed on the record, and left a RUNNING process with
    # no run row, which is the exact gap this tool exists to close. The retry
    # after `create_analysis` then hit the idempotency lock the first call had
    # left and returned `existing: true` with `run_key: null`, which reads like
    # a successful no-op (feedback 22147cb7e721, twice in one session).
    from .runs import _ensure_analysis
    called = analysis_name
    analysis_name = _ensure_analysis(state, paper_slug, analysis_name)
    server = get_server(state, server_alias)
    # The project's root on this server: its binding, else
    # <default_workdir>/<project-slug> (workdirs.project_root). Every run of
    # this project lands under it, in analysis/<name>.
    from . import workdirs as _workdirs
    root_info = _workdirs.project_root(state, server)
    base_workdir = root_info["root"] or ""
    if not base_workdir:
        return {
            "error": f"server {server_alias!r} has no working directory for this "
                     "project — set the server's default_workdir (update_server), "
                     "or bind one for this project with set_project_workdir(alias, "
                     "workdir, description=..., env_name=...)."
        }
    if env_name is None and root_info.get("env_name"):
        env_name = root_info["env_name"]   # default env from the project binding
    # Before the server is touched: an env that cannot be activated as it is
    # registered stops the call here.
    activation = ""
    if env_name:
        try:
            activation = _activation(state, server, env_name)
        except _NoActivation as exc:
            return {"error": str(exc), "started": False}
    ssh = state.require_ssh()

    # 1. Politeness
    status = server_status(state, server_alias)
    polite_warnings: list[str] = []
    if not status.get("online", False):
        return {"error": f"server unreachable: {status.get('error', '?')}"}
    polite_workers = status["polite_max_workers"]
    if not force:
        load_1 = (status.get("load") or {}).get("load_1")
        if load_1 is not None and load_1 >= server["cores"]:
            # On an instance shared with other tenants the load average is
            # theirs as much as ours: it does not show in `ps` here, and it
            # does not go down by waiting. Refusing for it stopped a job that
            # needed two idle GPUs, every time, and `force` became the habit
            # (feedback 7ee0c7a6a170). Whether a machine is that kind is a
            # fact about the machine, said once in the registry — so the
            # refusal stays for every other server, and here it is a line
            # the caller reads.
            if server.get("load_is_shared"):
                polite_warnings.append(
                    f"{server_alias} load avg {load_1:.2f} >= {server['cores']} cores — "
                    "not refused: this server is registered with load_is_shared, its "
                    "load includes other tenants' work. A job that needs many cores "
                    "will still be slow at this load.")
            else:
                return {
                    "error": f"{server_alias} load avg {load_1:.2f} >= {server['cores']} cores; "
                             "another user appears busy. Pass force=True to override. "
                             "If this machine is an instance shared with other tenants — "
                             "their work is in the load and not in `ps` here — that is "
                             "said once, from what the user says about the machine: "
                             f"update_server({server_alias!r}, load_is_shared=True)."
                }
        if workers is not None and workers > polite_workers:
            return {
                "error": f"requested {workers} workers > polite cap {polite_workers} "
                         f"(= {server['cores']} cores * "
                         f"{server.get('polite_max_cores_pct', 50)}%). "
                         "Pass force=True to override."
            }
    if status.get("warnings"):
        polite_warnings.extend(status["warnings"])

    # 2. Resolve remote dir + create (under the project's root)
    remote_dir = _workdirs.analysis_dir(base_workdir, analysis_name)
    rc, _, err = ssh.run(server, f"mkdir -p {shlex.quote(remote_dir)}")
    if rc != 0:
        return {"error": f"failed to create remote dir: {(err or '').strip()}"}
    # The folder here is named after the analysis as it is STORED. Where the
    # caller's own spelling differs — the name it passed, the folder it is
    # sending — say so beside the path, because the next path is typed by
    # hand: a grep of `analysis/stageA-pretrain/…` on this server finds
    # nothing, and nothing reads as "not finished yet" (feedback 0f8a11a98a38).
    local_name = os.path.basename(os.path.normpath(local_dir)) if local_dir else None
    if (spelled := _analyses.other_spellings(analysis_name, called, local_name)):
        polite_warnings.append(
            f"the folder on {server_alias} is {remote_dir} — the analysis is stored as "
            f"{analysis_name!r}, and here it was spelled "
            f"{' and '.join(repr(s) for s in spelled)}. A path on {server_alias} written "
            "in that spelling does not exist.")

    # 3. rsync (only if local_dir is provided)
    if sync_files and local_dir:
        rsync = state.require_rsync()
        rc, _, err = rsync.mirror(server, local_dir, remote_dir)
        if rc != 0:
            return {"error": f"rsync failed: {(err or '').strip() or f'rc={rc}'}"}

    # 4. Launch script with pidfile idempotency (matches original submit_remote_job)
    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    log_filename = f"run_{ts}.log"
    log_path_remote = f"{remote_dir}/{log_filename}"
    log_path_relative = f"analysis/{analysis_name}/{log_filename}"
    # A step that fails ENDS the launch. This read `cd dir && conda activate x
    # && if …; fi; <the launch>`: `&&` reached only as far as the first `;`,
    # so a failed activation skipped the duplicate check and the job was
    # started anyway — in the login shell's own python, exit 0, with the env's
    # name on the run row (feedback 06cccd6f261d). The same went for the `cd`.
    enter = (f"cd {shlex.quote(remote_dir)} || "
             f"{{ echo {_ACTIVATE_FAILED}:cd; exit {_CD_RC}; }}; ")
    if activation:
        enter += (f"{{ {activation}; }} || "
                  f"{{ echo {_ACTIVATE_FAILED}:env; exit {_ACTIVATE_RC}; }}; ")
    marker = hashlib.sha256(f"{analysis_name}|{command}".encode("utf-8")).hexdigest()[:12]
    pidfile = f".pidfile_{marker}"

    # The job reports for itself: a heartbeat with the tail of its log while it
    # runs, and the real exit code when it ends. Everything here is written
    # BEFORE the launch, because the wrapper has to carry the run_key and the
    # token, and the row is only written afterwards (a duplicate submit must not
    # create one). `|| true` throughout: reporting is never allowed to change
    # whether the job runs or what it returns, and `.exitcode_<run_key>` is
    # still written, so the session-driven reap path keeps working unchanged
    # on a host with no python3 or no outbound network.
    run_key = _new_run_key()
    report_token = secrets.token_urlsafe(24)
    # PER RUN, not per directory. `.scivo_report.py` was one file in
    # remote_dir — which is one directory per ANALYSIS — with a single run's
    # run_key and token baked inside it. A second submit under the same
    # analysis overwrote it, and from that moment the FIRST job reported as the
    # SECOND run: it closed the second run's row with its own exit code, spent
    # that row's token, and left its own row open forever, while the second
    # job's honest finish came back 403 (feedback dc798ec49587, measured on two
    # arms of `readlm` on b200 — the 0.667 arm closed the 0.936 arm's row).
    # Running two arms under one analysis is normal, so the identity has to
    # live in the filename.
    reporter = f".scivo_report_{run_key}.py"
    rc_rep, _, err_rep = ssh.run(server, (
        f"cat > {shlex.quote(f'{remote_dir}/{reporter}')} <<'SCIVO_REPORTER_EOF'\n"
        + _reporter_script({
            "project_id": state.project_id,
            "paper_slug": paper_slug,
            "analysis_name": analysis_name,
            "run_key": run_key,
            "token": report_token,
        }, log_filename)
        + "\nSCIVO_REPORTER_EOF"
    ), timeout=20)
    self_reporting = rc_rep == 0
    if not self_reporting:
        polite_warnings.append(
            "could not install the self-report script on "
            f"{server_alias} ({(err_rep or '').strip() or f'rc={rc_rep}'}); this run "
            "will stay open until a session polls it")
    beat = (
        f"( while kill -0 $MAIN 2>/dev/null; do sleep 300; "
        f"python3 {reporter} heartbeat >/dev/null 2>&1 || true; done ) & HB=$!; "
    ) if self_reporting else ""
    # NOT >/dev/null: the wrapper's own output is already redirected into the
    # job log, so letting the reporter speak puts its failure where
    # `tail_remote_log` will show it. `|| true` stays — the dashboard being
    # unreachable must not change the job's exit code. Heartbeats stay quiet
    # (every 300s, they would fill the log with the same line).
    finish = (
        f"python3 {reporter} finish \"$EC\" || "
        f"echo '[scivo] the run row was NOT closed by the job'; "
    ) if self_reporting else ""
    wrapped = (
        # The reporter is named here only when one was actually installed: a
        # wrapper must not mention a file that does not exist.
        f"trap 'rm -f {pidfile}{' ' + reporter if self_reporting else ''}' EXIT; "
        f"( {command} ) & MAIN=$!; "
        + beat
        + f"wait $MAIN; EC=$?; "
        + ("kill $HB 2>/dev/null || true; " if self_reporting else "")
        + f"echo $EC > .exitcode_{run_key}; "
        + finish
    )
    launch = (
        enter
        + f"if [ -f {pidfile} ]; then "
        f"  EXIST=$(cat {pidfile}); "
        f"  if kill -0 \"$EXIST\" 2>/dev/null; then "
        f"    echo \"EXISTING:$EXIST\"; exit 0; "
        f"  fi; "
        f"  rm -f {pidfile}; "
        f"fi; "
        # setsid, so the job is its own SESSION and process GROUP and the
        # whole tree can be signalled at once. Without it, killing the run
        # could only reach the wrapper and its direct children: a script whose
        # work is done by `xargs -P 3` left the xargs parent alive, and it
        # went on starting fresh curls for 30 minutes while the run row said
        # finished (feedback ccfba10f37e6). `setsid` makes the leader's pid the
        # PGID, so the pid already recorded on the row IS the group.
        #
        # Falls back when the host has no setsid — the launch must not depend
        # on it — and the row says which happened, because a kill that cannot
        # reach the group must not claim it did.
        f"if command -v setsid >/dev/null 2>&1; then "
        f"  setsid nohup bash -c {shlex.quote(wrapped)} > {shlex.quote(log_filename)} 2>&1 & "
        f"  PID=$!; GROUP=1; "
        f"else "
        f"  nohup bash -c {shlex.quote(wrapped)} > {shlex.quote(log_filename)} 2>&1 & "
        f"  PID=$!; GROUP=0; "
        f"fi; "
        f"echo $PID > {pidfile}; sync; "
        f"echo \"GROUP:$GROUP\"; echo \"PID:$PID\""
    )
    rc, out, err = ssh.run(server, launch, timeout=30)
    if _ACTIVATE_FAILED in (out or "") or rc in (_ACTIVATE_RC, _CD_RC):
        # Nothing was started, so nothing is left behind for this run_key.
        if self_reporting:
            try:
                ssh.run(server, f"rm -f {shlex.quote(remote_dir)}/{reporter}",
                        timeout=10)
            except Exception:
                pass
        said = (err or "").strip()
        if f"{_ACTIVATE_FAILED}:cd" in (out or "") or rc == _CD_RC:
            return {"error": f"could not enter {remote_dir} on {server_alias} — "
                             f"the job was NOT started"
                             + (f": {said}" if said else "."),
                    "started": False}
        return {
            "error": (
                f"env {env_name!r} could not be activated on {server_alias} — the "
                f"job was NOT started" + (f": {said}" if said else ".")),
            "started": False,
            "activation": activation,
            "ways_forward": (
                f"The line above is what was run. If the env is a venv or lives "
                f"at a path, register that — add_server_env / update_server_env("
                f"{server_alias!r}, …, env_type=, env_path=). An env made with "
                f"micromamba, on a machine with no `conda`, is its own kind: "
                f"env_type=\"micromamba\". If `conda` itself was not found, set "
                f"the server's conda_root (update_server). To run with no "
                f"activation and enter the env inside the command (a venv's "
                f"python by its path), pass env_name=\"\"."),
        }
    if rc != 0:
        return {
            "error": f"launch failed (rc={rc}): {(err or '').strip()}",
            "stdout": out,
        }
    # Whether the job got its own process group, from the launcher that knows.
    own_group = "GROUP:1" in (out or "")
    last = (out.strip().splitlines() or [""])[-1]
    existing = False
    pid: int | None = None
    if last.startswith("EXISTING:"):
        existing = True
        try: pid = int(last.split(":", 1)[1])
        except ValueError: pid = None
    elif last.startswith("PID:"):
        try: pid = int(last.split(":", 1)[1])
        except ValueError: pid = None
    if pid is None:
        return {"error": f"could not parse launch output: {out!r}"}

    if existing:
        polite_warnings.append(
            f"Duplicate submit blocked: PID {pid} already running on "
            f"{server_alias} (idempotency lock via {pidfile})."
        )
        # The reporter for THIS run_key was installed before the launch, and
        # no row will ever be created for it. Take it back out: a stray
        # reporter in a shared analysis directory is how the bug above
        # started.
        if self_reporting:
            try:
                ssh.run(server, f"rm -f {shlex.quote(remote_dir)}/{reporter}",
                        timeout=10)
            except Exception:
                pass
        # `run_key: null` with a live `pid` read like a successful no-op, and
        # on the one occasion it mattered the process the lock pointed at had
        # NO run row at all — it came from a call that launched and then failed
        # to record. So say which it is, by looking (feedback 22147cb7e721).
        tracked = None
        try:
            tracked = next(
                (r for r in list_analysis_runs(state, paper_slug, analysis_name)
                 if r.get("pid") == pid and r.get("finished_at") is None), None)
        except Exception:
            tracked = None
        if tracked is None:
            polite_warnings.append(
                f"NOT TRACKED: PID {pid} is running and no open run row names "
                f"it. Back-fill now — record_analysis_run(slug, analysis, "
                f"command=…, host={server_alias!r}, pid={pid}, "
                f"workdir={remote_dir!r}, log_path={log_path_remote!r}) — or "
                f"the work finishes with no provenance.")
        return {
            "run_key": tracked.get("run_key") if tracked else None,
            "tracked": tracked is not None,
            "pid": pid, "host": server_alias,
            "log_path": log_path_remote, "remote_dir": remote_dir,
            "remote_log_path": log_path_remote,
            "warnings": polite_warnings, "existing": True,
        }

    # A line whose exit status is not the work's records a crash as exit 0.
    if (masked := _launch_warning(command)):
        polite_warnings.append(masked)
    notes = "; ".join(polite_warnings) if polite_warnings else None
    started_at = now_iso()
    code = _hash_scripts(ssh, server, remote_dir, command)
    if not code.get("script_sha256") and script_in_command(command):
        # Said out loud: a row with no hash and a command that names a script
        # is a row whose code is unpinned, and that must not read as "this
        # analysis has no scripts".
        polite_warnings.append(
            f"could not hash {script_in_command(command)} in {remote_dir} — the "
            f"code behind this run is NOT pinned; `compare_run_params` cannot "
            f"tell a later edit from the same program.")
        notes = "; ".join(polite_warnings)
    try:
        run = record_analysis_run(
            state, paper_slug, analysis_name,
            command=command, host=server_alias, env_name=env_name,
            # ABSOLUTE. It was stored relative here and absolute by
            # record_analysis_run, in the same collection, so a consumer could not
            # resolve a log path without knowing which tool wrote the row
            # (feedback 22147cb7e721).
            pid=pid, started_at=started_at, log_path=log_path_remote,
            workdir=remote_dir,
            notes=notes,
            params=params,
            run_key=run_key,
            report_token=report_token if self_reporting else None,
            process_group=own_group,
            pipeline=made_by.get("pipeline"),
            pipeline_version=made_by.get("pipeline_version"),
            # ONE dict, not five keywords — `**code` was a splat that worked
            # only while the probe found nothing, so the feature was broken in
            # exactly the case it exists for (feedback 75d99ef71d98,
            # 13bffa107f9e, 183136d23a72).
            code=code,
        )
    except Exception as exc:
        # The job is ALREADY RUNNING: the launch is above this line. Raising
        # here reads to the caller as "the submission failed", and the three
        # reports all record the same consequence — a retry, and a remote
        # process no run row names. So report both facts, and hand over
        # everything a back-fill needs (the hashes included: they are computed
        # only on this path and cannot be recovered afterwards). The token is
        # deliberately not here; a hand-filed row cannot self-report, and
        # `poll_remote_pids` closes it instead.
        polite_warnings.append(
            f"THE JOB IS RUNNING but its run row was NOT written "
            f"({type(exc).__name__}: {exc}). PID {pid} on {server_alias}, "
            f"pidfile {pidfile}. Back-fill it now — record_analysis_run("
            f"slug, analysis, command=…, host={server_alias!r}, pid={pid}, "
            f"workdir={remote_dir!r}, log_path={log_path_remote!r}, "
            f"started_at={started_at!r}, params=…"
            + (f", code={code!r}" if code else "")
            + ") — or kill it. Do NOT re-submit blind: the pidfile will block "
              "the duplicate, but nothing will name the work.")
        return {
            "run_key": None, "tracked": False, "recorded": False,
            "pid": pid, "host": server_alias,
            "log_path": log_path_relative, "remote_dir": remote_dir,
            "remote_log_path": log_path_remote, "pidfile": pidfile,
            "started_at": started_at, "code": code or None,
            "warnings": polite_warnings, "existing": False,
            "self_reporting": False,
        }
    return {
        "run_key": run["run_key"], "pid": pid, "host": server_alias,
        "log_path": log_path_relative, "remote_dir": remote_dir,
        "remote_log_path": log_path_remote,
        "warnings": polite_warnings, "existing": False,
        # True when the job will close its own row (and send log tails) with no
        # session alive. False means the old behaviour: it stays open until a
        # session polls, or until the hourly reaper calls it stale.
        "self_reporting": self_reporting,
        # The line that put the job inside its env, or None when none was
        # asked for. The launch stops when it fails, so this one worked.
        "activation": activation or None,
    }


# ──────────────────────────────────────────────────────────────────────────────
# tail / kill / poll / scan
# ──────────────────────────────────────────────────────────────────────────────


def tail_remote_log(
    state: State,
    paper_slug: str,
    analysis_name: str,
    run_key: str,
    *,
    lines: int = 50,
) -> dict:
    """Return the last N lines of a run's log file (remote or local)."""
    run = get_analysis_run(state, paper_slug, analysis_name, run_key)
    log_path = run.get("log_path")
    if not log_path:
        return {"error": "run has no log_path"}
    host = run.get("host") or "local"
    if host == "local":
        p = pathlib.Path(log_path)
        if not p.is_file():
            return {"error": f"log file not found: {p}"}
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError as e:
            return {"error": f"read failed: {e}"}
        tail = "\n".join(text.splitlines()[-lines:])
        return {"run_key": run_key, "host": host, "log_path": log_path, "tail": tail}

    server = get_server(state, host)
    ssh = state.require_ssh()
    if log_path.startswith("/"):
        remote_log = log_path
    elif run.get("workdir"):
        # Prefer the absolute workdir recorded at submit time — robust even if
        # the server's default_workdir was changed afterwards.
        remote_log = f"{run['workdir'].rstrip('/')}/{pathlib.PurePosixPath(log_path).name}"
    else:
        wd = (server.get("default_workdir") or "").rstrip("/")
        remote_log = f"{wd}/{log_path}" if wd else log_path
    rc, out, err = ssh.run(server, f"tail -n {int(lines)} {shlex.quote(remote_log)}", timeout=15)
    if rc != 0:
        return {"error": f"remote tail failed: {(err or '').strip() or f'rc={rc}'}"}
    return {"run_key": run_key, "host": host, "log_path": log_path, "tail": out}


def refresh_log_tail(
    state: State,
    paper_slug: str,
    analysis_name: str,
    run_key: str,
    *,
    lines: int = 50,
) -> dict:
    """Like tail_remote_log, but ALSO writes the result onto the run doc so
    the dashboard's Runs tab can render it via its Firestore listener.

    Skill flow: user opens Runs tab, asks Claude to "tail run_xyz", Claude
    calls this tool, the run doc gets `log_tail` + `log_tail_updated_at`
    fields, the dashboard updates within ~50ms via the Firestore listener.

    Future: a background thread spawned by launch_local_job / submit_remote_job
    auto-calls this every 30s while finished_at is null — fully live tail
    without the agent's involvement.
    """
    res = tail_remote_log(state, paper_slug, analysis_name, run_key, lines=lines)
    if "tail" not in res:
        return res  # propagate error
    # Write back onto the run doc
    from .runs import _run_path
    state.backend.update_doc(
        _run_path(state, paper_slug, analysis_name, run_key),
        {
            "log_tail": res["tail"],
            "log_tail_lines": lines,
            "log_tail_updated_at": now_iso(),
        },
    )
    return {**res, "persisted": True}


def kill_remote_job(
    state: State,
    paper_slug: str,
    analysis_name: str,
    run_key: str,
) -> dict:
    """SIGKILL a recorded remote (or local) PID and mark its run finished."""
    run = get_analysis_run(state, paper_slug, analysis_name, run_key)
    if run.get("finished_at"):
        return {"error": f"run {run_key!r} already finished at {run['finished_at']}"}
    pid = run.get("pid")
    if not pid:
        return {"error": "run has no pid recorded"}
    host = run.get("host") or "local"

    # What the recorded pid is NOT: the job. A kill reported success because
    # `kill -9 <pid>` returned 0, the row was stamped finished, and the
    # training ran 27 more minutes holding 31 GB on the GPU — the recorded pid
    # was a shell that had already exited, and the python child was never
    # signalled (feedback cc8b965626ca). Two changes follow. The job's own
    # pidfile is the target and the evidence: the wrapper's EXIT trap removes
    # it, so its absence is the one thing that says the work stopped. And
    # `killed` is only true when that is established — an unconfirmed kill
    # leaves the row OPEN, because an open row with a live heartbeat is the
    # true state and the permissive reading is the one that gets believed.
    marker = hashlib.sha256(
        f"{analysis_name}|{run.get('command') or ''}".encode("utf-8")).hexdigest()[:12]
    pidfile = f".pidfile_{marker}"
    workdir = run.get("workdir") or ""
    evidence: dict = {"pidfile": pidfile, "workdir": workdir}

    if host == "local":
        import signal as _signal

        def _alive(target: int) -> bool:
            try:
                os.kill(target, 0)
                return True
            except (ProcessLookupError, PermissionError):
                return False
            except OSError:
                return True

        for sig in (_signal.SIGTERM, _signal.SIGKILL):
            try:
                os.kill(int(pid), sig)
            except ProcessLookupError:
                break
            except Exception as e:  # noqa: BLE001
                return {"error": f"local kill failed: {e}"}
            _time.sleep(1.0)
            if not _alive(int(pid)):
                break
        killed = not _alive(int(pid))
        evidence["alive"] = not killed
    else:
        server = get_server(state, host)
        ssh = state.require_ssh()
        in_group = bool(run.get("process_group"))
        evidence["process_group"] = in_group
        # One round trip. With a process GROUP the whole tree is signalled at
        # once and the group is then asked whether anything is left; without
        # one, only the pid and its direct children can be reached.
        #
        # The pidfile is NOT the proof any more. The wrapper's EXIT trap
        # removes it, so its absence says the wrapper exited — and a script
        # whose work is done by `xargs -P 3` leaves the xargs parent alive,
        # starting fresh curls, while the pidfile is already gone and this
        # reported killed:true (feedback ccfba10f37e6). What is left in the
        # group is the only answer that means "the work stopped".
        cd = f"cd {shlex.quote(workdir)} 2>/dev/null; " if workdir else ""
        if in_group:
            script = (
                f"{cd}"
                f"kill -TERM -- -{int(pid)} 2>/dev/null || true; "
                f"for i in 1 2 3 4 5; do "
                f"  ps -o pid= -g {int(pid)} 2>/dev/null | grep -q . || break; "
                f"  sleep 1; "
                f"done; "
                f"if ps -o pid= -g {int(pid)} 2>/dev/null | grep -q .; then "
                f"  kill -KILL -- -{int(pid)} 2>/dev/null || true; sleep 1; "
                f"fi; "
                f"echo LEFT:$(ps -o pid= -g {int(pid)} 2>/dev/null | wc -l | tr -d ' '); "
                f"echo PIDFILE:$([ -f {pidfile} ] && echo present || echo gone)"
            )
        else:
            script = (
                f"{cd}P=$(cat {pidfile} 2>/dev/null || true); "
                f"for T in \"$P\" {int(pid)}; do "
                f"  [ -n \"$T\" ] || continue; "
                f"  pkill -TERM -P \"$T\" 2>/dev/null || true; "
                f"  kill -TERM \"$T\" 2>/dev/null || true; "
                f"done; "
                f"for i in 1 2 3 4 5; do "
                f"  [ -f {pidfile} ] || break; sleep 1; "
                f"done; "
                f"if [ -f {pidfile} ]; then "
                f"  P=$(cat {pidfile} 2>/dev/null || true); "
                f"  for T in \"$P\" {int(pid)}; do "
                f"    [ -n \"$T\" ] || continue; "
                f"    pkill -KILL -P \"$T\" 2>/dev/null || true; "
                f"    kill -KILL \"$T\" 2>/dev/null || true; "
                f"  done; sleep 1; "
                f"fi; "
                f"echo PIDFILE:$([ -f {pidfile} ] && echo present || echo gone); "
                f"P=$(cat {pidfile} 2>/dev/null || true); "
                f"echo ALIVE:$(kill -0 \"${{P:-{int(pid)}}}\" 2>/dev/null && echo yes || echo no)"
            )
        rc, out, err = ssh.run(server, script, timeout=40)
        if rc != 0 and not (out or "").strip():
            return {"error": f"remote kill failed: {(err or '').strip() or f'rc={rc}'}",
                    **evidence}
        text = out or ""
        evidence["pidfile_state"] = "present" if "PIDFILE:present" in text else "gone"
        if in_group:
            left = re.search(r"LEFT:(\d+)", text)
            evidence["left_in_group"] = int(left.group(1)) if left else None
            # None, not 0: a reply that did not carry the count establishes
            # nothing, and "nothing left" is exactly the claim that was wrong.
            killed = evidence["left_in_group"] == 0
        else:
            evidence["alive"] = "ALIVE:yes" in text
            evidence["left_in_group"] = None
            # The honest ceiling without a group: the wrapper and its direct
            # children are gone. A grandchild cannot be seen from here.
            killed = evidence["pidfile_state"] == "gone" and not evidence["alive"]
            if killed:
                evidence["caveat"] = (
                    "this run was launched before process groups were used, so "
                    "only the wrapper and its direct children could be "
                    "signalled; a worker started by the script (xargs, GNU "
                    "parallel, a background loop) may still be running. Check "
                    "with `ps -eo pid,etime,args` on the host.")

    if not killed:
        # The row stays open on purpose: it is the only surface that would
        # still say "this is running", and a session that believes the GPU is
        # free launches the next job on top of this one.
        return {
            "run_key": run_key, "host": host, "pid": pid, "killed": False,
            "finished_at": None, **evidence,
            "warning": (
                "could not confirm the job stopped, so the run row is LEFT "
                "OPEN and nothing was marked finished. Check the host — "
                f"`ps -eo pid,etime,args` and {workdir or '<workdir>'}/"
                f"{pidfile} — before launching anything that needs the same "
                "resources: a kill that cannot say the work ended has not "
                "ended it."),
        }

    from ..version_check import CLIENT_ID
    fin = mark_run_finished(
        state, paper_slug, analysis_name, run_key,
        exit_code=-1, notes="[killed]",
        by=CLIENT_ID,                # whoever killed it knows it ended
    )
    return {
        "run_key": run_key, "host": host, "pid": pid,
        "killed": True, "finished_at": fin["finished_at"], **evidence,
    }


def _all_unfinished_runs_for_host(state: State, host: str) -> list[dict]:
    """Walk all papers/analyses for the user, gather unfinished runs on `host`.

    Returns dicts with paper_slug + analysis_name injected for easy follow-up.
    """
    out: list[dict] = []
    for paper_slug, analysis_name in _analyses.iter_analyses(state):
        if True:
            for r in list_analysis_runs(
                state, paper_slug, analysis_name, unfinished_only=True, host=host,
            ):
                out.append({**r, "paper_slug": paper_slug, "analysis_name": analysis_name})
    return out


def poll_remote_pids(state: State, alias: str, *, rows: list[dict] | None = None) -> dict:
    """One SSH round-trip: detect dead PIDs for `alias` and auto-finish their runs.

    Only rows that carry a PID are pollable — a pid-less row has no process to
    ask about, so it is not this tool's business (auto_finish_stale_runs closes
    those). `rows` is an internal hook letting auto_finish_stale_runs poll the
    exact set it already collected; callers normally omit it.

    Returns {alias, checked, finished, still_running} and, when the probe could
    not be run at all, `error` + `undetermined` — the count of rows left open
    *because liveness is unknown*, not because they are known to be alive.
    """
    if rows is None:
        rows = _all_unfinished_runs_for_host(state, alias)
    rows = [r for r in rows if r.get("pid")]
    if not rows:
        return {"alias": alias, "checked": 0, "finished": 0, "still_running": 0}

    server = get_server(state, alias)
    ssh = state.require_ssh()
    pid_list = ",".join(str(r["pid"]) for r in rows)
    # `ps -p` exits 1 when NONE of the listed PIDs is alive — i.e. exactly the
    # normal "the batch finished" case. Treating that rc (or ssh's harmless
    # "Warning: Permanently added … to the list of known hosts" on stderr) as a
    # failure left every run marked running forever (feedback aa02e57c6f16).
    # So: `|| true` for the rc, and a sentinel that proves the remote shell
    # actually ran — no sentinel means a real transport/auth failure, while
    # sentinel + no PID lines means everything is dead.
    rc, out, err = ssh.run(
        server,
        f"echo {_PS_SENTINEL}; ps -p {pid_list} -o pid= 2>/dev/null || true",
        timeout=10)
    if _PS_SENTINEL in (out or ""):
        ps_out = (out or "").split(_PS_SENTINEL, 1)[1]
    elif rc == 0:
        ps_out = out or ""            # ran fine, just no sentinel echoed
    else:
        # Neither sentinel nor clean rc → the remote shell never ran the probe
        # (transport/auth failure, a forced command, or a login shell that exits
        # for non-interactive sessions). Liveness is UNKNOWN, so the rows stay
        # open — but say so, rather than implying the PIDs were seen alive.
        return {
            "alias": alias, "checked": len(rows),
            "finished": 0, "still_running": len(rows),
            "undetermined": len(rows),
            "error": (err or "").strip() or (
                f"ssh rc={rc} with no output — the remote liveness probe never "
                f"ran, so PID state is unknown; {len(rows)} run row(s) left open"
            ),
        }
    alive: set[int] = set()
    for line in ps_out.splitlines():
        try:
            alive.add(int(line.strip()))
        except ValueError:
            continue

    finished = 0
    for r in rows:
        if r["pid"] in alive:
            # Still running — a live PID is proof of life; refresh the heartbeat
            # so the dashboard keeps it spinning rather than aging it to "stale".
            bump_heartbeat(state, r["paper_slug"], r["analysis_name"], r["run_key"])
            continue
        mark_run_finished(
            state, r["paper_slug"], r["analysis_name"], r["run_key"],
            exit_code=-2, notes="auto-detected: process no longer running",
        )
        finished += 1
    return {
        "alias": alias, "checked": len(rows),
        "finished": finished, "still_running": len(rows) - finished,
    }


# ── waiting for a run: three states, because two is how a wait goes wrong ──

_WAIT_MAX_S = 600.0
_WAIT_MIN_POLL_S = 5.0

# What -2 means on a row this closed: the process is gone and nothing said it
# SUCCEEDED. Reported every time, because "finished" read as "worked" is the
# next mistake after "stopped" read as "finished".
# One definition, in runs.py: `run_notices` says the same thing for the same
# rows, and two copies of a caution drift.
from .runs import GONE_NOTE as _GONE_NOTE  # noqa: E402
from .exit_status import finished_caution as _finished_caution, launch_warning as _launch_warning  # noqa: E402


def _state_once(state: State, slug: str, analysis: str, run_key: str) -> dict:
    """One honest look at a run. Never guesses, never collapses two states."""
    from .runs import get_analysis_run, is_this_machine

    run = get_analysis_run(state, slug, analysis, run_key)
    base = {"run_key": run_key, "host": run.get("host") or "local",
            "pid": run.get("pid"), "log_path": run.get("log_path"),
            "exit_code": run.get("exit_code")}

    def closed(reason: str) -> dict:
        row = get_analysis_run(state, slug, analysis, run_key)
        code = row.get("exit_code")
        out = {**base, "state": "finished", "exit_code": code,
               "finished_at": row.get("finished_at"), "why": reason,
               "log_path": row.get("log_path")}
        if code == -2:
            out["caution"] = _GONE_NOTE
        elif (masked := _finished_caution(row.get("command"), code)):
            out["caution"] = masked
        return out

    if run.get("finished_at"):
        return closed("the run row is already closed")
    pid = run.get("pid")
    if pid is None:
        # A provenance row for work that was never a tracked process. Not
        # running, and not something this can call finished either.
        return {**base, "state": "undetermined",
                "why": "this row has no pid, so there is no process to ask "
                       "about — it was recorded after the fact, or the "
                       "submission failed to record one"}
    host = base["host"]
    # `host == "local"` is the only thing that makes a pid checkable here.
    # `is_this_machine` answers a narrower question — it defaults to True for
    # rows written before `hostname` existed — so using it to choose the branch
    # sent a REMOTE run down the local path, where `os.kill` found no such pid
    # and closed a running job as finished. Caught by the first test written
    # for this function, which is the whole reason it exists.
    if host == "local":
        if not is_this_machine(run):
            return {**base, "state": "undetermined",
                    "why": f"pid {pid} was recorded on another machine "
                           f"({run.get('hostname')}), which cannot be asked from here"}
        from .runs import reap_local_run
        after = reap_local_run(state, slug, analysis, run_key)
        if after.get("finished_at"):
            return closed("the local process is gone")
        return {**base, "state": "running", "why": f"local pid {pid} is alive"}

    # Remote: one SSH round trip through the probe that already tells "no such
    # process" apart from "could not ask" (feedback aa02e57c6f16).
    probe = poll_remote_pids(state, host, rows=[{
        "pid": pid, "paper_slug": slug, "analysis_name": analysis,
        "run_key": run_key}])
    if probe.get("undetermined"):
        return {**base, "state": "undetermined",
                "why": probe.get("error") or "the liveness probe did not run",
                "host_unreachable": True}
    if probe.get("finished"):
        return closed(f"{host} reports pid {pid} is no longer running")
    return {**base, "state": "running", "why": f"{host} reports pid {pid} alive"}


def wait_for_run(
    state: State,
    slug: str,
    analysis: str,
    run_key: str,
    *,
    timeout_s: float = 0.0,
    poll_s: float = 15.0,
) -> dict:
    """Is this run still going? Answered in THREE states, never two.

    An agent wrote its own wait condition:

        until ! ssh host 'ps -p $(cat .../.pidfile_* 2>/dev/null) >/dev/null'; \
            do sleep 60; done

    With no pidfile `$(cat …)` is empty, `ps -p ""` fails at once, and the loop
    exits on its first pass. The job ran 23 more minutes while the user was
    told it had finished (feedback 89a37dd28ffc). The condition could not tell
    "no such process" from "could not ask", and a hand-written wait almost
    always collapses the two — the honest third state has no shell syntax.

    `state` is "running", "finished" or "undetermined", and the last is an
    answer, not a failure: an unreachable host is not a dead job. A finished
    run with `exit_code` -2 carries `caution`, because the row was closed by
    the process being absent and nothing recorded success.

    `timeout_s=0` (default) asks once. Above zero it polls until the run leaves
    "running" or the time is up — that blocks this session, so it is capped at
    600s — and reports `waited_s` either way.
    """
    import time as _t

    limit = min(max(float(timeout_s), 0.0), _WAIT_MAX_S)
    gap = max(float(poll_s), _WAIT_MIN_POLL_S)
    started = _t.monotonic()
    while True:
        out = _state_once(state, slug, analysis, run_key)
        waited = _t.monotonic() - started
        if out["state"] == "finished":
            # The caller has now been told. Without this the same session was
            # woken a moment later by `run_notices` to hear it again.
            from .runs import note_told
            note_told(state, slug, analysis, run_key)
        if out["state"] != "running" or waited >= limit:
            out["waited_s"] = round(waited, 1)
            if out["state"] == "running" and limit:
                out["why"] += f" — still running after {out['waited_s']}s"
            return out
        _t.sleep(min(gap, max(limit - waited, 0.0)) or gap)


def _parse_iso(value) -> datetime | None:
    """Best-effort ISO-8601 → aware datetime. None when absent/unparseable."""
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def auto_finish_stale_runs(state: State, *, since_hours: float | None = None) -> dict:
    """Cleanup across all hosts: close every unfinished run that cannot be live.

    Three kinds of unfinished row exist, and all three are now handled and
    counted separately — a cleanup tool must never report success while
    silently excluding rows:

    - local PID  → `os.kill(pid, 0)`; gone → finished (`exit_code=-2`).
    - remote PID → one `poll_remote_pids` SSH round-trip per host. A host we
      cannot reach keeps its rows OPEN (in `still_running`/`undetermined`, plus
      an entry in `errors`): unreachable never means dead.
    - **no PID at all** → a provenance row written by `record_analysis_run`
      after a foreground command already finished. There is no process to ask
      about and no SSH needed, so it is closed directly (`exit_code=-2`, note
      "auto-closed: provenance row, no PID recorded") and counted in
      `provenance_closed`. Before this, such rows were skipped and stayed
      unfinished forever while the sweep reported 0 checked / 0 finished.

    `since_hours` (default None) NARROWS the sweep to rows *started* within the
    last N hours. Leave it unset to sweep every unfinished row regardless of
    age — that is what cleaning up months-old rows needs. When it is set, older
    rows are left untouched and counted in `skipped_older_than_window`, so a
    too-narrow window can never masquerade as "nothing needed doing". A row
    with a missing/unparseable `started_at` is always included.

    Returns {checked, finished, provenance_closed, still_running, undetermined,
    skipped_older_than_window, errors}. `checked` counts every row the sweep
    considered (pid-less ones included); `finished` counts PID-checked rows
    only, so rows closed in total = `finished` + `provenance_closed`;
    `undetermined` is the subset of `still_running` left open because a host
    could not be probed.
    """
    finished = 0
    provenance_closed = 0
    still_running = 0
    undetermined = 0
    skipped_old = 0
    errors: list[str] = []

    cutoff: datetime | None = None
    if since_hours is not None:
        cutoff = datetime.now(timezone.utc) - timedelta(hours=float(since_hours))

    # Build per-host buckets, keeping pid-less rows in their own bucket
    by_host: dict[str, list[dict]] = {}
    no_pid: list[dict] = []
    for paper_slug, analysis_name in _analyses.iter_analyses(state):
        if True:
            for r in list_analysis_runs(
                state, paper_slug, analysis_name, unfinished_only=True,
            ):
                if cutoff is not None:
                    started = _parse_iso(r.get("started_at") or r.get("created_at"))
                    if started is not None and started < cutoff:
                        skipped_old += 1
                        continue
                row = {**r, "paper_slug": paper_slug, "analysis_name": analysis_name}
                if not row.get("pid"):
                    no_pid.append(row)
                else:
                    by_host.setdefault(row.get("host") or "local", []).append(row)

    checked = len(no_pid) + sum(len(v) for v in by_host.values())

    # Pid-less provenance rows: nothing was ever running, so close them.
    for r in no_pid:
        try:
            mark_run_finished(
                state, r["paper_slug"], r["analysis_name"], r["run_key"],
                exit_code=-2, notes="auto-closed: provenance row, no PID recorded",
            )
            provenance_closed += 1
        except Exception as e:  # pragma: no cover — defensive
            errors.append(f"{r.get('run_key')}: {e}")

    # Local cleanup — only for runs of THIS machine; another laptop's PID
    # cannot be checked from here and must not be closed as "gone".
    from .runs import is_this_machine
    for r in by_host.pop("local", []):
        if not is_this_machine(r):
            still_running += 1
            continue
        try:
            os.kill(int(r["pid"]), 0)  # still alive
            still_running += 1
        except ProcessLookupError:
            mark_run_finished(
                state, r["paper_slug"], r["analysis_name"], r["run_key"],
                exit_code=-2, notes="auto-detected: local PID gone (backfill)",
            )
            finished += 1
        except PermissionError:
            still_running += 1  # exists but not ours
        except (TypeError, ValueError) as e:  # unusable pid value — say so
            errors.append(f"{r.get('run_key')}: bad pid {r.get('pid')!r}: {e}")
            still_running += 1

    # Remote cleanup, one SSH per host
    for alias, rows in by_host.items():
        try:
            res = poll_remote_pids(state, alias, rows=rows)
            finished += res.get("finished", 0)
            still_running += res.get("still_running", 0)
            undetermined += res.get("undetermined", 0)
            if res.get("error"):
                errors.append(f"{alias}: {res['error']}")
        except Exception as e:  # pragma: no cover — defensive
            errors.append(f"{alias}: {e}")
            still_running += len(rows)
            undetermined += len(rows)
    return {
        "checked": checked,
        "finished": finished,
        "provenance_closed": provenance_closed,
        "still_running": still_running,
        "undetermined": undetermined,
        "skipped_older_than_window": skipped_old,
        "errors": errors,
    }


# ──────────────────────────────────────────────────────────────────────────────
# scan_untracked_jobs
# ──────────────────────────────────────────────────────────────────────────────

_JOB_LIKE_RE = re.compile(
    r"^(?:nohup\b|"
    r"\S*python\d?(?:\s+-\w+)*\s+\S+\.py\b|"
    r"\S*Rscript\b|"
    r"\S*julia\b|"
    r"\S*java\s+-(?:jar|cp)\b|"
    r"\S*bash\s+\S+\.sh\b|"
    r"\S*sh\s+\S+\.sh\b)",
)
_DAEMON_EXCLUDE_RE = re.compile(
    r"\b(?:sshd|tmux|screen|dbus|gpg-agent|systemd|init|"
    r"agetty|cron|crond|atd|nginx|sudo|login|getty|udisksd|"
    r"jupyter[- ]?(?:lab|notebook)|jupyter-server|"
    r"code-server|"
    r"vim|emacs|nano|less|htop|top|"
    r"bash|zsh|fish|sh)\b",
    re.IGNORECASE,
)


def _parse_etime_seconds(etime: str) -> int:
    """Parse `ps etime` (e.g. 12-04:55:30, 04:55:30, 55:30, 30) → seconds."""
    s = etime.strip()
    days = 0
    if "-" in s:
        d, s = s.split("-", 1)
        days = int(d)
    parts = [int(p) for p in s.split(":")]
    while len(parts) < 3:
        parts.insert(0, 0)
    h, m, sec = parts[-3], parts[-2], parts[-1]
    return days * 86400 + h * 3600 + m * 60 + sec


def scan_untracked_jobs(
    state: State,
    alias: str,
    *,
    min_etime_seconds: int = 60,
) -> dict:
    """List detached job-like processes on `alias` that aren't in analysis_runs.

    Returns {alias, tracked: [pid], untracked: [{pid, ppid, etime, etime_sec, cmd}]}.
    """
    server = get_server(state, alias)
    ssh = state.require_ssh()
    user = server["user"]
    # Same `ps` rc trap as poll_remote_pids: no matching process → rc=1, which is
    # a legitimate "nothing running", not an ssh failure. Sentinel proves the
    # remote shell ran (feedback aa02e57c6f16).
    cmd = (f"echo {_PS_SENTINEL}; ps -u {shlex.quote(user)} "
           f"-o pid=,ppid=,etime=,cmd= --no-headers 2>/dev/null || true")
    rc, out, err = ssh.run(server, cmd, timeout=12)
    if _PS_SENTINEL in (out or ""):
        out = (out or "").split(_PS_SENTINEL, 1)[1]
    elif rc != 0:
        return {
            "alias": alias,
            "error": (err or "").strip() or f"ssh rc={rc}",
            "tracked": [], "untracked": [],
        }

    tracked_pids = set(_collect_unfinished_pids_for_host(state, alias))
    tracked_seen: list[int] = []
    untracked: list[dict] = []
    for line in out.splitlines():
        parts = line.strip().split(None, 3)
        if len(parts) < 4:
            continue
        try:
            pid = int(parts[0]); ppid = int(parts[1])
        except ValueError:
            continue
        etime, cmdline = parts[2], parts[3]
        try:
            etime_sec = _parse_etime_seconds(etime)
        except (ValueError, IndexError):
            etime_sec = 0
        if etime_sec < min_etime_seconds:
            continue
        if _DAEMON_EXCLUDE_RE.search(cmdline):
            continue
        is_detached = (ppid == 1)
        is_job_like = bool(_JOB_LIKE_RE.match(cmdline))
        if not (is_detached and is_job_like):
            continue
        if pid in tracked_pids:
            tracked_seen.append(pid)
        else:
            untracked.append({
                "pid": pid, "ppid": ppid, "etime": etime,
                "etime_sec": etime_sec, "cmd": cmdline,
            })
    return {"alias": alias, "tracked": tracked_seen, "untracked": untracked}


# Files that look like an analysis PRODUCED them, as opposed to inputs or
# scratch. Deliberately a list: a scan that returns every file in a work
# directory is one nobody reads. A list also stops covering whatever comes next
# — a video project writes nothing but .mp4 and was told "0 output files" — so
# the scan counts, by suffix, the recent files it does NOT list and returns that
# beside the list (`not_listed`). Matched without regard to case.
_OUTPUT_SUFFIXES = (
    ".pt", ".pth", ".ckpt", ".safetensors", ".onnx", ".gguf",
    ".h5", ".hdf5", ".pkl", ".joblib", ".model",
    ".csv", ".tsv", ".parquet", ".xlsx", ".json", ".npy", ".npz",
    ".png", ".jpg", ".jpeg", ".webp", ".tif", ".tiff", ".gif",
    ".pdf", ".svg",
    ".mp4", ".mov", ".webm", ".mkv", ".wav", ".mp3", ".m4a", ".flac",
    ".log", ".txt", ".bed", ".vcf", ".gff",
)
# Folders of installed or versioned material, never of results. Left out of
# both the list and the count, and named in the reply (`not_scanned`).
_SCAN_PRUNED = (".git", "node_modules", "__pycache__", "site-packages")
_SCAN_SENTINEL = "__CS_SCAN_OK__"
_SCAN_FIND_RC = "__CS_FIND_RC__"
_SCAN_OTHER_RC = "__CS_OTHER_RC__"
_SCAN_OTHER = "__CS_OTHER__"
_SCAN_OTHER_KINDS = 12


def _scan_command(root: str, minutes: int, limit: int) -> str:
    """The remote command of `scan_recent_outputs`, for a POSIX `sh`.

    Two passes over the tree: the newest output-looking files, then a count by
    suffix of the other recent files. Each `find` reports its own exit status
    on a line of its own — written to descriptor 3, past the pipe it feeds,
    because the status of a pipeline is its LAST command's and `head` always
    succeeds. `find`'s messages are left on stderr. Nothing is discarded: the
    first version sent stderr to /dev/null and ended in `|| true`, and a `find`
    that died on its first argument was reported as "0 files" on every call
    (feedback d6f07954e23e).

    The window is whole minutes for `-mmin`. `-newermt '-24.0 hours'` — what a
    float `since_hours` used to produce — is not a date GNU find can read.
    """
    names = " -o ".join(f"-iname {shlex.quote('*' + s)}" for s in _OUTPUT_SUFFIXES)
    pruned = " -o ".join(f"-name {shlex.quote(d)}" for d in _SCAN_PRUNED)
    walk = (f"find {shlex.quote(root)} -xdev \\( {pruned} \\) -prune -o "
            f"-type f -mmin -{int(minutes)}")
    script = (
        f"echo {_SCAN_SENTINEL}\n"
        f"{{ {{ {walk} \\( {names} \\) -printf '%T@\\t%s\\t%p\\n'; "
        f"echo \"{_SCAN_FIND_RC} $?\" >&3; }} "
        f"| sort -rn | head -n {int(limit)}; }} 3>&1\n"
        f"{{ {{ {walk} ! \\( {names} \\) -printf '%f\\n'; "
        f"echo \"{_SCAN_OTHER_RC} $?\" >&3; }} "
        f"| sed -n 's/.*\\(\\.[^./]*\\)$/\\1/p' | tr 'A-Z' 'a-z' | sort | uniq -c "
        f"| sort -rn | head -n {_SCAN_OTHER_KINDS} "
        f"| sed 's/^ */{_SCAN_OTHER} /'; }} 3>&1\n"
    )
    # The login shell on the other side may be fish or csh; `sh` reads this.
    return f"sh -c {shlex.quote(script)}"


def _scan_status(lines: list[str], marker: str) -> int | None:
    for line in lines:
        if line.startswith(marker + " "):
            try:
                return int(line.split()[1])
            except (IndexError, ValueError):
                return None
    return None


def scan_recent_outputs(
    state: State,
    alias: str,
    *,
    workdir: str | None = None,
    since_hours: float = 168.0,
    limit: int = 200,
) -> dict:
    """Output-looking files recently written on `alias`, beside the runs we recorded.

    The counterpart `scan_untracked_jobs` cannot be. That tool reads `ps`, so it
    only ever sees a job that is still ALIVE — while almost every provenance gap
    is a job that already finished and whose process is gone. Detector and
    failure mode were misaligned, so it returned clean no matter how diligently
    it was called (feedback f3f9b4b56577). This one looks at what a run leaves
    behind instead of at what is running.

    Returns {alias, workdir, since, files: [{path, mtime, size_bytes}],
    not_listed: [{suffix, count}], not_scanned: [folder names],
    recorded_runs: [{run_key, paper_slug, analysis_name, started_at, command}],
    note}. Files are newest-first.

    `files` holds the suffixes in `_OUTPUT_SUFFIXES`; `not_listed` counts the
    other recent files by suffix (the commonest dozen), so a kind of output the
    list does not know shows as a count and not as nothing.

    A scan that could not look says so: `error`, with no `note`, when the
    remote shell or `find` did not run; `incomplete: true` with `find_errors`
    when it listed files and part of the tree could not be read.

    It reports BOTH sides and does not compute "orphans". A recorded run does not
    declare which files it wrote, so nothing here can prove a given file came
    from no recorded run — claiming that would be false precision of exactly the
    kind these guards exist to avoid. Seven checkpoints in the window against
    zero recorded runs is the answer; the agent draws it.
    """
    server = get_server(state, alias)
    ssh = state.require_ssh()
    if not workdir:
        from . import workdirs as _workdirs
        workdir = _workdirs.project_root(state, server)["root"]
    root = workdir or server.get("default_workdir") or "."
    since_hours = max(0.1, float(since_hours))
    minutes = max(1, int(round(since_hours * 60)))
    rc, out, err = ssh.run(server, _scan_command(root, minutes, limit), timeout=120)

    def could_not_look(why: str) -> dict:
        # An empty list here would read as "clean" — the single worst answer
        # this tool could give. No `note`, so nothing reads as a result.
        return {"alias": alias, "workdir": root, "error": why,
                "files": [], "recorded_runs": []}

    said = (err or "").strip()
    if _SCAN_SENTINEL not in (out or ""):
        # The remote shell itself never ran — an ssh failure, whatever rc says.
        return could_not_look(said or f"ssh rc={rc}: the remote shell did not answer")
    lines = (out or "").split(_SCAN_SENTINEL, 1)[1].splitlines()
    find_rc = _scan_status(lines, _SCAN_FIND_RC)
    other_rc = _scan_status(lines, _SCAN_OTHER_RC)

    files: list[dict] = []
    not_listed: list[dict] = []
    for line in lines:
        if line.startswith(_SCAN_OTHER + " "):
            bits = line.split()
            if len(bits) == 3 and bits[1].isdigit():
                not_listed.append({"suffix": bits[2], "count": int(bits[1])})
            continue
        parts = line.strip().split("\t")
        if len(parts) != 3:
            continue
        epoch, size, path = parts
        try:
            mtime = datetime.fromtimestamp(float(epoch), tz=timezone.utc)
        except (ValueError, OSError):
            continue
        files.append({"path": path, "mtime": mtime.isoformat().replace("+00:00", "Z"),
                      "size_bytes": int(size) if size.isdigit() else None})

    if find_rc is None:
        return could_not_look(
            "the scan started on the server and did not report how `find` ended"
            + (f": {said}" if said else f" (ssh rc={rc})"))
    if find_rc != 0 and not files:
        # `find` failed and listed nothing: a folder that is not there, an
        # argument it cannot read. "Could not look", not "nothing there".
        return could_not_look(said or f"find exited {find_rc} and listed nothing")

    cutoff = datetime.now(timezone.utc) - timedelta(hours=since_hours)
    recorded: list[dict] = []
    for r in _runs_for_host_since(state, alias, cutoff):
        recorded.append({k: r.get(k) for k in
                         ("run_key", "paper_slug", "analysis_name",
                          "started_at", "command", "workdir")})

    note = (
        f"{len(files)} output file(s) written in the last {since_hours:g}h under "
        f"{root}, against {len(recorded)} recorded run(s) on '{alias}' in the same "
        f"window."
    )
    if len(files) >= int(limit):
        note += f" The list stops at the newest {int(limit)}; there may be more."
    if not_listed:
        n_other = sum(r["count"] for r in not_listed)
        note += (f" {n_other} more recent file(s) with other suffixes were counted, "
                 f"not listed — see `not_listed`; an output format this scan does "
                 f"not know is in there.")
    if files and not recorded:
        note += (" Nothing was recorded: back-fill with create_analysis + "
                 "record_analysis_run(command=…, host=alias, workdir=…) and link "
                 "the artifacts via source_analysis, while you can still tell "
                 "which command produced which file.")
    res = {"alias": alias, "workdir": root,
           "since": cutoff.isoformat().replace("+00:00", "Z"),
           "files": files, "not_listed": not_listed,
           "not_scanned": list(_SCAN_PRUNED),
           "recorded_runs": recorded, "note": note}
    if find_rc != 0 or other_rc != 0:
        res["incomplete"] = True
        res["find_errors"] = said.splitlines()[:8]
        res["note"] += (" Part of the tree could not be read (`find_errors`): "
                        "what is listed is what could be seen, not all there is.")
        if other_rc is None:
            res["note"] += " The count of other recent files did not finish."
    return res


def _runs_for_host_since(state: State, host: str, cutoff: datetime) -> list[dict]:
    """Every recorded run on `host` started at/after `cutoff`, across all papers."""
    out: list[dict] = []
    for slug, analysis in _analyses.iter_analyses(state):
        if True:
            for r in list_analysis_runs(state, slug, analysis):
                if (r.get("host") or "local") != host:
                    continue
                started = _parse_iso(r.get("started_at"))
                if started is not None and started >= cutoff:
                    out.append({**r, "paper_slug": slug, "analysis_name": analysis})
    out.sort(key=lambda r: r.get("started_at") or "", reverse=True)
    return out
