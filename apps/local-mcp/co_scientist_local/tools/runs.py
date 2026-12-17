"""Analysis runs: a record of one execution of an analysis.

Paths:
    doc: projects/{pid}/papers/{slug}/analyses/{analysis_name}/runs/{run_key}

`run_key` is a timestamp-derived id like `run_20260517_120453`. It's unique
per analysis. Runs carry: host ('local' or a server alias), command, pid,
exit_code, log path, start/finish timestamps.

`launch_local_job` is the only side-effecting tool here — it backgrounds the
command with `nohup … &` (the real work reparents to init) so it keeps
running even if Claude Code exits. The remote (SSH) job tools live in
`ssh_ops.py`.
"""
from __future__ import annotations

import os
import pathlib
import shlex
import socket
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone

from ..backends.base import NotFound
from ..state import State
from ..util import now_iso
from ..version_check import CLIENT_ID
from .exit_status import finished_caution, launch_warning
from .analyses import PROJECT_SCOPE, _analysis_path, is_project_scope, iter_analyses


# How far ahead of this machine's clock a supplied stamp may be: another
# machine's clock, not a typo.
_CLOCK_SKEW = timedelta(minutes=2)


def historical_stamp(value: str | None, field: str) -> str | None:
    """A caller-supplied timestamp, normalised to the one comparable shape.

    Every staleness comparison in the codebase is a string compare on
    `now_iso()`'s format — ISO-8601 UTC, microseconds, trailing Z — because in
    that shape lexicographic order IS chronological order. A back-filled stamp
    in any other shape ("2026-05-30 07:44:39", a local time with no offset)
    would compare wrong and silently, so this is strict about what it takes
    and loud about what it refuses.

    Refuses a stamp from the future, beyond a couple of minutes of clock
    skew: a typo'd year is exactly the poison this parameter exists to remove,
    and it would be permanent — every artifact older than the typo reads as
    stale forever (feedback 45eb88b50121). The tolerance is there because a
    finish time read off a compute node's log is that node's clock, which can
    legitimately sit a little ahead of this one.
    """
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as e:
        raise ValueError(
            f"{field}={value!r} is not an ISO-8601 timestamp. Use the shape "
            "'2026-05-30T07:44:39Z' — a run's own log line, not a reformatting "
            "of it.") from e
    if parsed.tzinfo is None:
        raise ValueError(
            f"{field}={value!r} has no timezone. A naive local time compares "
            "hours off against every other stamp here, in whichever direction "
            "the machine happens to sit — say the zone, or append 'Z' for UTC.")
    utc = parsed.astimezone(timezone.utc)
    if utc > datetime.now(timezone.utc) + _CLOCK_SKEW:
        raise ValueError(
            f"{field}={value!r} is in the future. A run that has not happened "
            "cannot have produced the figures linked to it, and this stamp is "
            "what every staleness check compares against.")
    return utc.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _runs_path(state: State, slug: str, analysis: str) -> str:
    return f"{_analysis_path(state, slug, analysis)}/runs"


def _run_path(state: State, slug: str, analysis: str, run_key: str) -> str:
    return f"{_analysis_path(state, slug, analysis)}/runs/{run_key}"


def _ensure_analysis(state: State, slug: str, analysis: str) -> str:
    """The id this analysis is stored under — RETURNED, because every caller
    then builds a run path from it. `create_analysis` slugifies, so a run filed
    under the author's own spelling would land beside the analysis rather than
    inside it (feedback bdd2d6dc8798)."""
    from .analyses import resolve_analysis
    return resolve_analysis(state, slug, analysis)


def local_hostname() -> str:
    """This machine's name, as a run records it. `host="local"` says WHICH KIND
    of place a run happened; with two laptops and a workstation it does not say
    which one, and a PID from another machine is not knowable here — so the
    reapers use this to leave other machines' runs alone."""
    try:
        return socket.gethostname().split(".")[0] or "localhost"
    except OSError:
        return "localhost"


def is_this_machine(run: dict) -> bool:
    """Whether a local run's PID can be checked from HERE. Runs recorded before
    `hostname` existed have none, and are treated as local to keep the old
    behaviour."""
    h = run.get("hostname")
    return not h or h == local_hostname()


def _new_run_key() -> str:
    return "run_" + datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f")


# In-session registry of local PIDs we launched, so the background reaper can
# check liveness with `os.kill` alone (no Firestore reads) and only write when a
# job actually dies. Cleared as entries finish; cross-session leftovers are
# handled by the one-shot startup sweep (`reap_all_local_runs`).
_LOCAL_PIDS: list[tuple[str, str, str, int]] = []  # (slug, analysis, run_key, pid)
_LOCAL_PIDS_LOCK = threading.Lock()


def _register_local_pid(slug: str, analysis: str, run_key: str, pid: int | None) -> None:
    if pid is None:
        return
    with _LOCAL_PIDS_LOCK:
        _LOCAL_PIDS.append((slug, analysis, run_key, pid))


def record_analysis_run(
    state: State,
    slug: str,
    analysis: str,
    *,
    command: str,
    host: str = "local",
    env_name: str | None = None,
    pid: int | None = None,
    started_at: str | None = None,
    finished_at: str | None = None,
    exit_code: int | None = None,
    log_path: str | None = None,
    workdir: str | None = None,
    notes: str | None = None,
    run_key: str | None = None,
    params: dict | None = None,
    hostname: str | None = None,
    report_token: str | None = None,
    # True when the job was launched with `setsid`, so `pid` is also its
    # process GROUP and the whole tree can be signalled at once. Recorded
    # rather than assumed: a host without setsid gets the old single-process
    # launch, and a kill that cannot reach the group must not claim it did
    # (feedback ccfba10f37e6).
    process_group: bool | None = None,
    # What the run RAN, as opposed to what someone typed into `params`:
    # script_path / script_sha256 / script_bytes / script_mtime, and
    # `scripts`, the sibling scripts' hashes. One dict rather than five
    # keywords because the set is produced in one place
    # (ssh_ops._hash_scripts) and read in one (compare_run_params).
    code: dict | None = None,
    # Registered datasets this run READ, snapshotted at record time: name,
    # path, size and mtime. `link_dataset` attaches a dataset to an ANALYSIS,
    # so two runs of the same analysis against different input files were
    # indistinguishable — and "which bytes did this run read" is the question a
    # reviewer actually asks (feedback 22147cb7e721).
    datasets: list[str] | None = None,
    # The registered pipeline this run was made by, and which version of it.
    # The registry said "which version produced this figure" was its purpose,
    # and no run could name one (2026-11-26). `pipeline_version` defaults to
    # the newest registered; the version's commit is copied onto the row.
    pipeline: str | None = None,
    pipeline_version: str | None = None,
) -> dict:
    """Insert a new analysis_runs doc. Used by `launch_local_job` and
    `submit_remote_job`.

    `hostname`: for a local run, the machine it ran on — recorded as this
    machine's name unless given (back-filling a run from another laptop).
    Remote runs carry the server alias in `host` and need none.

    `workdir` is the absolute directory the command ran in (local path, or
    the resolved remote dir). Persisted so a run stays self-contained — the
    location survives even if a server's `default_workdir` later changes.

    `params` is the dict of arguments that DEFINE this run — every value that
    could change the result. The harness never interprets it; it diffs it
    against the other runs behind the same table (see tools/provenance.py).

    `report_token` is a bearer secret for the report_run endpoint, so the job
    itself can beat and close this row with no session alive — the case that
    leaves an eternal spinner. `submit_remote_job` generates it, embeds it in
    the job it launches and passes it here, so the row and the job agree on it.
    It authorises exactly this one run and the endpoint clears it on finish.

    `started_at` / `finished_at` / `exit_code` are for BACK-FILLING a run that
    already happened: pass the times from its own log. Without them the row is
    stamped at insert time, so a May run filed in October claims to have
    produced output in October and every artifact made in between reads as
    stale — 13 of 24 export warnings on one paper, all false, all from
    following the guide's "back-fill immediately" (feedback 45eb88b50121).
    `last_heartbeat` follows the run's own clock for the same reason: a row
    later auto-closed with exit_code -2 is measured from its last proof of
    life, which must not be the moment someone filed it."""
    from .provenance import normalize_params
    analysis = _ensure_analysis(state, slug, analysis)
    started_at = historical_stamp(started_at, "started_at")
    finished_at = historical_stamp(finished_at, "finished_at")
    if started_at and finished_at and finished_at < started_at:
        raise ValueError(
            f"finished_at ({finished_at}) is before started_at ({started_at})")
    if exit_code is not None and finished_at is None:
        raise ValueError(
            "exit_code without finished_at would leave the run open forever in "
            "the Running Jobs panel — pass the finish time from its log, or "
            "close it later with mark_run_finished")
    run_key = run_key or _new_run_key()
    inputs: list[dict] = []
    for name in (datasets or []):
        from .datasets import get_dataset
        try:
            ds = get_dataset(state, name)
        except Exception:
            # A name that does not resolve is reported, not dropped: a run that
            # claims an input it could not pin is worse than one that says it
            # could not pin it.
            inputs.append({"name": name, "error": "no such registered dataset"})
            continue
        inputs.append({
            "name": ds.get("dataset_id") or name,
            "path": ds.get("path"),
            "size_bytes": ds.get("size_bytes"),
            "mtime": ds.get("mtime"),
            "host": ds.get("host"),
        })
    from . import pipelines as _pipelines
    made_by = _pipelines.for_run(state, pipeline, pipeline_version)
    doc = {
        # First, so a key the caller spells wrong cannot shadow a real field.
        **{k: v for k, v in (code or {}).items()
           if k in ("script_path", "script_sha256", "script_bytes",
                    "script_mtime", "scripts")},
        "run_key": run_key,
        **({"datasets": inputs} if inputs else {}),
        # Denormalized fields so cross-paper collectionGroup queries on
        # "runs" can filter by project_id and link back to origin paper.
        "project_id": state.project_id,
        # PROJECT_SCOPE for a paper-less project's run (the dashboard shows
        # "project" instead of a paper link).
        "paper_slug": PROJECT_SCOPE if is_project_scope(slug) else slug,
        "analysis_name": analysis,
        "command": command,
        "host": host,
        "env_name": env_name,
        "pid": pid,
        "started_at": started_at or now_iso(),
        "finished_at": finished_at,
        "exit_code": exit_code,
        "log_path": log_path,
        "workdir": workdir,
        "notes": notes,
        "params": normalize_params(params),
        # Which machine, for a local run. "local" alone does not say.
        "hostname": (hostname or local_hostname()) if (host or "local") == "local"
        else hostname,
        # Liveness: the dashboard shows a live spinner only while a run is fresh
        # (now - last_heartbeat < TTL); a run whose session died goes "stale"
        # instead of spinning forever. Bumped by poll_remote_pids / heartbeat_run;
        # the reap_stale_runs scheduled CF flips `stale` on server-side after TTL.
        "last_heartbeat": finished_at or started_at or now_iso(),
        "stale": False,
        "created_at": now_iso(),
        # A bearer secret scoped to this ONE run (see cloud-functions/report-run).
        # Deliberately not the project key, which reaches the whole account and
        # would be world-readable in `ps` on a shared compute server.
        "report_token": report_token,
        "process_group": process_group,
        # WHO to tell when this closes. The row knew a job had finished —
        # self-report, poll, or sweep — and the session that launched it had no
        # way to be told, so an agent blocked on `wait_for_run` for seven
        # minutes and then reported a finished job as still running (feedback
        # ecba6396d9b4). The MCP process is the session, so its id is the
        # address. Not a secret and not an identity check: a label.
        "client_id": CLIENT_ID,
        # WHO ALREADY KNOWS it finished (see `run_notices`). A row recorded
        # with its finish time is one this client is telling US about.
        **({"told_to": [CLIENT_ID]} if finished_at else {}),
        **made_by,
    }
    state.backend.set_doc(_run_path(state, slug, analysis, run_key), doc)
    _pipelines.note_use(state, made_by)
    return doc


def update_analysis_run(
    state: State,
    slug: str,
    analysis: str,
    run_key: str,
    *,
    params: dict | None = None,
    notes: str | None = None,
    started_at: str | None = None,
    finished_at: str | None = None,
    log_path: str | None = None,
    workdir: str | None = None,
    exit_code: int | None = None,
    pipeline: str | None = None,
    pipeline_version: str | None = None,
) -> dict:
    """Back-fill `params` (replacing the whole dict) and/or append notes on an
    existing run.

    `pipeline` / `pipeline_version` name the registered pipeline a run already
    on record was made by — the back-fill for runs filed before a run could
    say so. A run that already names a version is not counted twice.

    `exit_code` CORRECTS the status of a run that is already closed. The code
    on the row is whatever the launched line exited with, and a line ending in
    `; echo done` exits 0 over a crash — a failed run then read as a successful
    provenance record, and the only correction available was free text in
    `notes` (feedback 99b682e3ce17). It needs `notes` saying what shows the
    recorded code is wrong, because the next reader has only the row. What the
    job itself reported is kept beside it (`exit_code_reported`), once: a
    correction of a correction does not lose the original. An open run is
    closed with `mark_run_finished`, not corrected.

    `log_path` and `workdir` are correctable because they were not, and a run
    whose recorded log filename never existed could only be annotated — the
    correction went into `notes`, which then carried what `notes` was never
    meant to carry (feedback 22147cb7e721). The back-fill path exists because the runs that most need
    comparing are the ones recorded before anyone thought to compare them.

    `started_at` / `finished_at` correct the TIMES on a row already filed —
    the repair path for rows stamped at insert time, which claim an old run
    produced output the day it was recorded and so make every artifact in
    between read as stale. `last_heartbeat` is moved with them, because the
    auto-close path measures from it (feedback 45eb88b50121).
    """
    from .provenance import normalize_params
    analysis = _ensure_analysis(state, slug, analysis)
    path = _run_path(state, slug, analysis, run_key)
    existing = state.backend.get_doc(path)
    if existing is None:
        raise NotFound(f"run {run_key!r} not found")
    started_at = historical_stamp(started_at, "started_at")
    finished_at = historical_stamp(finished_at, "finished_at")
    effective_start = started_at or existing.get("started_at")
    effective_finish = finished_at or existing.get("finished_at")
    if effective_start and effective_finish and effective_finish < effective_start:
        raise ValueError(
            f"finished_at ({effective_finish}) is before started_at "
            f"({effective_start})")
    fields: dict = {}
    made_by: dict = {}
    if pipeline is not None or pipeline_version is not None:
        from . import pipelines as _pipelines
        made_by = _pipelines.for_run(state, pipeline or existing.get("pipeline"), pipeline_version)
        fields.update(made_by)
    if exit_code is not None:
        if not existing.get("finished_at"):
            raise ValueError(
                "this run is still open: close it with mark_run_finished(exit_code=…). "
                "update_analysis_run(exit_code=…) corrects the code of a run that is "
                "already closed.")
        if not (notes or "").strip():
            raise ValueError(
                "correcting exit_code needs `notes`: what shows that the recorded "
                f"code ({existing.get('exit_code')!r}) is wrong — the line of the log, "
                "the missing output. The row is all the next reader has.")
        fields.update(_exit_correction(existing, int(exit_code)))
    if log_path is not None:
        fields["log_path"] = log_path
    if workdir is not None:
        fields["workdir"] = workdir
    if started_at is not None:
        fields["started_at"] = started_at
    if finished_at is not None:
        fields["finished_at"] = finished_at
    if started_at is not None or finished_at is not None:
        # The row's last proof of life is its own finish (or start) — never the
        # moment of this correction, which is what poisons the comparison.
        fields["last_heartbeat"] = effective_finish or effective_start
    if params is not None:
        fields["params"] = normalize_params(params)
    if notes:
        prior = existing.get("notes") or ""
        fields["notes"] = (prior + " " + notes).strip()
    if fields:
        state.backend.update_doc(path, fields)
    if made_by and (made_by["pipeline"], made_by["pipeline_version"]) != (
            existing.get("pipeline"), existing.get("pipeline_version")):
        _pipelines.note_use(state, made_by)
    return state.backend.get_doc(path)


def _exit_correction(existing: dict, exit_code: int) -> dict:
    """The fields that change when a CLOSED run's exit code is corrected. What
    the job reported is kept, the first time only."""
    recorded = existing.get("exit_code")
    if recorded == exit_code:
        return {}
    fields: dict = {"exit_code": exit_code, "exit_code_corrected_at": now_iso()}
    if "exit_code_reported" not in existing:
        fields["exit_code_reported"] = recorded
    return fields


def bump_heartbeat(state: State, slug: str, analysis: str, run_key: str) -> None:
    """Mark a run as still alive (best-effort) — keeps the dashboard spinner
    live past the staleness TTL. No-op if the run is already finished."""
    try:
        path = _run_path(state, slug, analysis, run_key)
        doc = state.backend.get_doc(path)
        if doc is None or doc.get("finished_at") is not None:
            return
        # Proof of life also un-stales a run the reaper had flipped.
        state.backend.update_doc(path, {"last_heartbeat": now_iso(),
                                        "stale": False, "stale_at": None})
    except Exception:
        pass


def list_analysis_runs(
    state: State,
    slug: str,
    analysis: str,
    *,
    unfinished_only: bool = False,
    host: str | None = None,
) -> list[dict]:
    analysis = _ensure_analysis(state, slug, analysis)
    pairs = state.backend.list_collection(_runs_path(state, slug, analysis))
    runs = [data for _, data in pairs]
    if unfinished_only:
        runs = [r for r in runs if r.get("finished_at") is None]
    if host is not None:
        runs = [r for r in runs if r.get("host") == host]
    runs.sort(key=lambda r: r.get("started_at", ""), reverse=True)
    return runs


def get_analysis_run(state: State, slug: str, analysis: str, run_key: str) -> dict:
    analysis = _ensure_analysis(state, slug, analysis)
    doc = state.backend.get_doc(_run_path(state, slug, analysis, run_key))
    if doc is None:
        raise NotFound(f"run {run_key!r} not found")
    return doc


def mark_run_finished(
    state: State,
    slug: str,
    analysis: str,
    run_key: str,
    *,
    exit_code: int,
    finished_at: str | None = None,
    notes: str | None = None,
    by: str | None = None,
) -> dict:
    """Stamp finished_at + exit_code on a run; optionally append notes.

    `finished_at` takes the run's real finish time — pass it when closing a
    row for work that ended earlier, so the staleness check compares against
    when output actually appeared rather than when the bookkeeping happened.

    `by` is the client whose own call this is — the session closing a row by
    hand. It is then not told, a moment later, that the run finished (see
    `run_notices`). Every close made FOR a session — the poll, the sweep, the
    reaper — leaves it out, and is news.
    """
    analysis = _ensure_analysis(state, slug, analysis)
    finished_at = historical_stamp(finished_at, "finished_at")
    path = _run_path(state, slug, analysis, run_key)
    existing = state.backend.get_doc(path)
    if existing is None:
        raise NotFound(f"run {run_key!r} not found")
    if existing.get("finished_at"):
        # Already closed: this is a correction, not a finish. The time it
        # finished stays the time it finished — stamping "now" over it made a
        # run corrected a week later read as having produced output today —
        # and what the job reported is kept beside the new code.
        fields: dict = {**_exit_correction(existing, exit_code)}
        if finished_at:
            fields["finished_at"] = finished_at
    else:
        fields = {"finished_at": finished_at or now_iso(), "exit_code": exit_code}
        if by:
            # Only on the close itself: a later correction by someone else
            # does not make the launching session any better informed.
            fields["told_to"] = sorted({*(existing.get("told_to") or []), by})
    if notes:
        prior = existing.get("notes") or ""
        fields["notes"] = (prior + " " + notes).strip()
    if fields:
        state.backend.update_doc(path, fields)
    return state.backend.get_doc(path)


def launch_local_job(
    state: State,
    slug: str,
    analysis: str,
    *,
    command: str,
    workdir: str,
    env_name: str | None = None,
    conda_root: str | None = None,
    params: dict | None = None,
    pipeline: str | None = None,
    pipeline_version: str | None = None,
    # The registered datasets this run reads — the same snapshot
    # record_analysis_run takes. The remote launch took it and this one did
    # not: 778 of the account's 1,284 runs since 2026-11-15 were local, so
    # most runs had no way to say which bytes they read (counted 2026-12-17).
    datasets: list[str] | None = None,
) -> dict:
    """Spawn `command` on the user's laptop, detached, log streamed to file.

    Uses the same `nohup … &` pattern as the original repo's `submit_remote_job`:
    a short-lived bash launcher backgrounds the real work and prints its PID.
    We synchronously wait for the launcher (microseconds), so no zombie of
    *our* parent process remains. The real job is reparented to init.

    Returns the analysis_runs row with `pid` and `log_path` set. The wrapper
    writes the exit code to `.exitcode_<run_key>` so `reap_local_run` can
    recover it once the PID is gone.
    """
    analysis = _ensure_analysis(state, slug, analysis)
    # Before anything is started: a pipeline name that is not registered stops
    # the call, rather than leaving a running job whose row could not be written.
    from . import pipelines as _pipelines
    made_by = _pipelines.for_run(state, pipeline, pipeline_version)
    wd = pathlib.Path(workdir).expanduser().resolve()
    if not wd.is_dir():
        raise FileNotFoundError(f"workdir not found: {wd}")

    run_key = _new_run_key()
    log_file = wd / f"{run_key}.log"
    exit_sidecar = wd / f".exitcode_{run_key}"

    if env_name and conda_root:
        activate = (
            f"source {shlex.quote(conda_root)}/etc/profile.d/conda.sh && "
            f"conda activate {shlex.quote(env_name)} && "
        )
    else:
        activate = ""

    # Inner script runs the user's command, captures its exit code into a
    # sidecar file that reap_local_run reads after the PID disappears.
    inner = f"{activate}( {command} ); echo $? > {shlex.quote(str(exit_sidecar))}"

    # Launcher backgrounds `inner` via nohup, echoes the inner PID, then exits.
    # We Popen the launcher and wait for it — it exits in milliseconds, leaving
    # the inner process running and reparented to init.
    launcher = (
        f"nohup bash -c {shlex.quote(inner)} "
        f"> {shlex.quote(str(log_file))} 2>&1 & "
        f"echo $!"
    )
    result = subprocess.run(
        ["bash", "-c", launcher],
        cwd=str(wd),
        capture_output=True,
        text=True,
        timeout=15,
    )
    if result.returncode != 0:
        raise RuntimeError(f"launch failed (rc={result.returncode}): {result.stderr.strip()}")
    try:
        pid = int(result.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        raise RuntimeError(f"could not parse PID from launcher output: {result.stdout!r}")

    # Said at launch, and written on the row: a line whose exit status is not
    # the work's will record a crash as exit 0 (exit_status.py).
    masked = launch_warning(command)
    run = record_analysis_run(
        state, slug, analysis,
        command=command, host="local", env_name=env_name,
        pid=pid,
        log_path=str(log_file),
        workdir=str(wd),
        run_key=run_key,
        params=params,
        notes=masked,
        datasets=datasets,
        pipeline=made_by.get("pipeline"),
        pipeline_version=made_by.get("pipeline_version"),
    )
    _register_local_pid(slug, analysis, run_key, pid)
    return {**run, "warnings": [masked]} if masked else run


def read_local_exitcode(workdir: str, run_key: str) -> int | None:
    """Read `.exitcode_<key>` written by the wrapper. Returns None if absent."""
    p = pathlib.Path(workdir).expanduser() / f".exitcode_{run_key}"
    if not p.is_file():
        return None
    try:
        return int(p.read_text().strip())
    except (ValueError, OSError):
        return None


def handed(state: State, slug: str, analysis: str, run_key: str, row: dict) -> dict:
    """A run's row, as a tool is about to hand it to the session that asked
    for it (`get_analysis_run`, `update_analysis_run`). Returned as it is.

    If the run is over and is the caller's own, the caller has now been told,
    and `run_notices` must not say it again. Only `wait_for_run` counted: a
    session read three finished runs and wrote its findings on each at 01:17,
    and "run … finished — pick the work back up" for them reached the model
    at 07:06 (feedback 5eac21d1d14e, from that session's own log).

    Its own only (`client_id`): nobody else has a notice coming, so a read of
    someone else's run writes nothing."""
    if row.get("finished_at") and row.get("client_id") == CLIENT_ID:
        note_told(state, slug, analysis, run_key)     # writes only the first time
    return row


# What `exit_code: -2` means, in one place: the process is gone and NOTHING
# recorded whether it worked. Said by `wait_for_run` and by `run_notices`,
# because "finished" read as "succeeded" is the next mistake after "stopped"
# read as "finished".
GONE_NOTE = ("the process is gone; nothing recorded an exit status, so read "
             "the log before reporting a result — `tail_remote_log` also "
             "shows whether the job TRIED to report and could not, which is "
             "the difference between a lost status and a job that never ran")


def note_told(state: State, slug: str, analysis: str, run_key: str,
              client_id: str | None = None) -> None:
    """Record that this client has been told the run finished — it asked
    (`wait_for_run`) and was answered — so `run_notices` does not say it again.
    Never raises: a note that cannot be written costs one repeated notice."""
    try:
        analysis = _ensure_analysis(state, slug, analysis)
        path = _run_path(state, slug, analysis, run_key)
        row = state.backend.get_doc(path)
        who = client_id or CLIENT_ID
        if row and who not in (row.get("told_to") or []):
            state.backend.update_doc(path, {"told_to": sorted({*(row.get("told_to") or []), who})})
    except Exception:  # noqa: BLE001
        return


def run_notices(state: State, *, since: str | None = None,
                client_id: str | None = None,
                analyses: list | None = None) -> dict:
    """Runs THIS session launched that have closed since `since`, and how many
    of its runs are still open.

    The gap this fills: a remote job finishes, the row is closed — by the job's
    own self-report, by `poll_remote_pids`, by the stale sweep, or by hand —
    and the session that launched it is never told. An agent blocked on
    `wait_for_run` for seven minutes, then told the user a finished job was
    still running, because the only way to know was to ask (feedback
    ecba6396d9b4).

    Watching the ROW rather than the self-report event is deliberate: every
    close path then produces the same notice, including the ones where the job
    could not report for itself.

    `still_open` is here so a caller can stop polling: no open runs of its own
    means nothing to wait for, and the cheapest poll is the one not made.

    **A notice is news, or it is not sent.** Two kinds of row never are:

    - a row with no `pid` — a record of work that ran under nobody's watch
      (back-filled after the fact). Nothing was running, so nothing finished,
      and it is not something to wait for either: such rows are counted in
      `open_without_pid`, not in `still_open`, which kept a watcher polling
      every thirty seconds for a process that did not exist;
    - a row this client has already been told about (`told_to`): it closed
      the row itself, recorded it already finished, or asked `wait_for_run`
      and was answered.

    Both used to be announced. A session that back-filled a finished job and
    closed the row at once — what the guide tells it to do — was woken a
    moment later with "run … finished — pick the work back up", three times
    in one session, with nothing to pick up (feedback bcad809fa840). A model
    that tracks less would have re-run the job, or reported on one.

    `analyses` is `[[slug, analysis], ...]` — where the caller's runs ARE. With
    it, only those analyses are read, and in each only the runs carrying this
    client's id. Without it every run of every analysis in the project is
    read to find them: 800 documents a call in one real project, every thirty
    seconds for as long as one run stayed open (measured 2026-11-11). A
    watcher knows where it filed its runs — it made the calls — so it should
    say. `scope` in the reply says which was done.
    """
    from . import analyses as _analyses

    who = client_id or CLIENT_ID
    closed: list[dict] = []
    still_open = 0
    if analyses:
        seen: set[tuple[str, str]] = set()
        rows: list[dict] = []
        for pair in analyses:
            slug, name = str(pair[0]), str(pair[1])
            try:
                name = _ensure_analysis(state, slug, name)
            except NotFound:
                continue             # deleted since: none of its runs can be open
            if (slug, name) in seen:
                continue
            seen.add((slug, name))
            rows += [data for _id, data in state.backend.query_collection(
                _runs_path(state, slug, name), "client_id", who)]
        scope = f"{len(seen)} analyses"
    else:
        rows = [row for slug, name in _analyses.iter_analyses(state)
                for row in list_analysis_runs(state, slug, name)]
        scope = "project"
    open_without_pid = 0
    for row in rows:
        if row.get("client_id") != who:
            continue
        when = row.get("finished_at")
        watched = bool(row.get("pid"))
        if not when:
            if watched:
                still_open += 1
            else:
                open_without_pid += 1
            continue
        if not watched or who in (row.get("told_to") or []):
            continue
        if since and str(when) <= str(since):
            continue
        notice = {
            "slug": row.get("paper_slug"), "analysis": row.get("analysis_name"),
            "run_key": row.get("run_key"), "host": row.get("host"),
            "command": (row.get("command") or "")[:120],
            "exit_code": row.get("exit_code"), "finished_at": when,
            "log_path": row.get("log_path"), "notes": row.get("notes"),
        }
        if row.get("exit_code") == -2:
            notice["caution"] = GONE_NOTE
        elif (masked := finished_caution(row.get("command"), row.get("exit_code"))):
            notice["caution"] = masked
        closed.append(notice)
    closed.sort(key=lambda n: str(n.get("finished_at") or ""))
    return {"client_id": who, "now": now_iso(), "scope": scope,
            "closed": closed, "still_open": still_open,
            # Open, and nothing will close them but whoever recorded them.
            "open_without_pid": open_without_pid}


def reap_local_run(state: State, slug: str, analysis: str, run_key: str) -> dict:
    """Check whether a local run's PID is still alive; if not, mark it finished.

    Reads the .exitcode sidecar to recover the real exit code if the wrapper
    wrote one. Returns the (possibly-updated) run doc.
    """
    run = get_analysis_run(state, slug, analysis, run_key)
    if run.get("finished_at"):
        return run
    pid = run.get("pid")
    if pid is None:
        return run
    if not is_this_machine(run):
        return run  # a PID on another machine is not knowable here
    try:
        os.kill(pid, 0)
        return run  # still alive
    except ProcessLookupError:
        # Process is gone — try to recover exit code from the sidecar
        log_path = run.get("log_path") or ""
        workdir = str(pathlib.Path(log_path).parent) if log_path else ""
        ec = read_local_exitcode(workdir, run_key) if workdir else None
        return mark_run_finished(
            state, slug, analysis, run_key,
            exit_code=ec if ec is not None else -2,
            notes="auto-reaped: local PID gone",
        )
    except PermissionError:
        # Process exists but is owned by someone else (shouldn't happen for local)
        return run


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # exists but not ours


def reap_registered_local_runs(state: State) -> dict:
    """Reap dead jobs from the in-session registry. PID check is `os.kill`
    only — no Firestore reads for live jobs; a write happens only when one
    actually died. Driven by the background reaper thread.
    """
    with _LOCAL_PIDS_LOCK:
        snapshot = list(_LOCAL_PIDS)
    dead: list[tuple[str, str, str, int]] = [
        entry for entry in snapshot if not _pid_alive(entry[3])
    ]
    finished = 0
    for slug, analysis, run_key, _pid in dead:
        try:
            reap_local_run(state, slug, analysis, run_key)
            finished += 1
        except Exception as e:  # pragma: no cover — defensive; never break the loop
            print(f"co-scientist-local: reap {run_key} failed: {e}", file=sys.stderr)
    if dead:
        dead_set = set(dead)
        with _LOCAL_PIDS_LOCK:
            _LOCAL_PIDS[:] = [e for e in _LOCAL_PIDS if e not in dead_set]
    return {"checked": len(snapshot), "finished": finished}


def reap_all_local_runs(state: State) -> dict:
    """One-shot full sweep across every paper/analysis: mark finished any
    unfinished *local* run whose PID is gone. Used at MCP startup to clean up
    jobs that died while no session was running (the registry is empty then).
    """
    checked = finished = other_machine = 0
    for slug, analysis in iter_analyses(state):
        if True:
            for r in list_analysis_runs(state, slug, analysis, unfinished_only=True):
                if (r.get("host") or "local") != "local" or not r.get("pid"):
                    continue
                if not is_this_machine(r):
                    other_machine += 1     # its own machine's session reaps it
                    continue
                checked += 1
                try:
                    updated = reap_local_run(state, slug, analysis, r["run_key"])
                    if updated.get("finished_at"):
                        finished += 1
                except Exception as e:  # pragma: no cover — defensive
                    print(f"co-scientist-local: sweep {r.get('run_key')} failed: {e}",
                          file=sys.stderr)
    return {"checked": checked, "finished": finished, "other_machine": other_machine}


def start_local_reaper(state: State, *, interval_seconds: float = 30.0,
                       full_sweep_first: bool = True) -> threading.Thread:
    """Spawn a daemon thread that periodically reaps dead local jobs so the
    dashboard (a Firestore listener) reflects kills/crashes within one
    interval — without the agent calling `reap_local_run` by hand.

    `full_sweep_first` runs the one-shot `reap_all_local_runs` HERE, on this
    thread, rather than on the caller's startup path. That sweep is
    O(papers × analyses) SEQUENTIAL backend round-trips — 66 of them for a modest
    5-paper project — and it used to run before `mcp.run()`, so Claude Code saw a
    server that had not finished starting for as long as those round-trips took.
    On a slow link (a container talking to Firestore) that is seconds of a stdio
    server that looks stuck "still connecting". Nothing needs the sweep to have
    completed before the first tool call: the worst case is one stale "running"
    row for a moment, which the sweep then corrects.
    """
    def _loop() -> None:
        if full_sweep_first:
            try:
                reap_all_local_runs(state)
            except Exception as e:  # pragma: no cover — best-effort startup cleanup
                print(f"co-scientist-local: startup reap failed: {e}", file=sys.stderr)
        while True:
            time.sleep(interval_seconds)
            try:
                reap_registered_local_runs(state)
            except Exception as e:  # pragma: no cover — defensive; keep the thread alive
                print(f"co-scientist-local: reaper tick failed: {e}", file=sys.stderr)

    t = threading.Thread(target=_loop, name="co-scientist-local-reaper", daemon=True)
    t.start()
    return t
