"""Compute-server registry: user's HPC nodes and workstations.

ACCOUNT-scoped (a server is the user's asset, shared across every project):
    doc:  users/{uid}/servers/{alias}
    sub:  users/{uid}/servers/{alias}/envs/{env_name}

`alias` is the natural key — same string the user puts in `~/.ssh/config`.
Register a node once; every project on every machine can submit to it.

**Important security boundary:** the `ssh_key` field stores a *path on the
user's disk* (e.g. `~/.ssh/id_ed25519`), never the private key material
itself. The SSH executor (in `ssh_ops.py`) reads keys from disk on the
user's laptop — they never touch Firestore.
"""
from __future__ import annotations

import re

from ..backends.base import NotFound
from ..state import State
from ..util import now_iso


def _servers_col(state: State) -> str:
    return f"users/{state.owner_uid}/servers"


def _server_path(state: State, alias: str) -> str:
    return f"users/{state.owner_uid}/servers/{alias}"


def _envs_col(state: State, alias: str) -> str:
    return f"users/{state.owner_uid}/servers/{alias}/envs"


def _env_path(state: State, alias: str, env_name: str) -> str:
    return f"users/{state.owner_uid}/servers/{alias}/envs/{env_name}"


# In the order they are named to a person. micromamba is its own kind: one
# binary, no `conda.sh` beside it and usually no `conda` on the machine, so
# `conda activate` cannot enter an env it made.
_VALID_ENV_TYPES = ("conda", "micromamba", "venv", "module")


def _checked_env_type(env_type: str) -> str:
    if env_type not in _VALID_ENV_TYPES:
        raise ValueError(
            f"env_type {env_type!r} is not one of "
            + ", ".join(_VALID_ENV_TYPES)
            + " — an env made with mamba or conda is \"conda\", one made with "
              "micromamba alone is \"micromamba\".")
    return env_type


def env_name_problem(env_name: str, env_type: str | None = None) -> str | None:
    """Why `env_name` cannot be the name of a registered env, or None.

    The name is the record's id, and an id cannot hold a slash. A venv has no
    name of its own — its path is what identifies it — so the path was given
    as the name and the store's own refusal came back ("Invalid path … must
    have an even number of segments", feedback f6127ef50f38). The path has a
    field: `env_path`.
    """
    name = env_name if isinstance(env_name, str) else ""
    if not name.strip():
        return "env_name is empty — give the env a short name."
    if "/" in name and env_type == "module":
        return (f"env_name {name!r} holds a slash, and the name is the record's "
                f"id. A module known as name/version cannot be registered under "
                f"that name: register a short name for the notes' sake and load "
                f"it in the command itself (`module load {name} && …`) with "
                f"env_name=\"\".")
    if "/" in name:
        return (f"env_name {name!r} holds a slash, and the name is the record's "
                f"id. Give a short name (the folder's own name will do: "
                f"{name.rstrip('/').rsplit('/', 1)[-1]!r}) and pass the path as "
                f"env_path.")
    if name in (".", "..") or (name.startswith("__") and name.endswith("__")):
        return f"env_name {name!r} cannot be a record's id — give a short plain name."
    return None


def _checked_env_path(env_type: str, env_path: str | None) -> str | None:
    if env_path is None:
        return None
    path = env_path.strip()
    if not path:
        return None
    if env_type == "module":
        raise ValueError("env_path is for a venv or a conda / micromamba "
                         "prefix; an environment module is loaded by its name.")
    if not path.startswith("/"):
        raise ValueError(
            f"env_path {env_path!r} is not an absolute path — it is used on the "
            f"server as written (`. <env_path>/bin/activate` for a venv), where "
            f"`~` and a relative path mean something else per shell.")
    path = path.rstrip("/") or "/"
    for tail in ("/bin/activate", "/bin"):
        if path.endswith(tail):
            raise ValueError(
                f"env_path is the env's own folder, not {tail!r} inside it: "
                f"{path[:-len(tail)]!r}.")
    return path


# ─── one machine, several entries ────────────────────────────────────────────
#
# The registry is keyed by alias, and nothing said that two aliases were one
# machine: 11 active entries for 8 machines (feedback 877d7bf59165). Entries
# for one machine disagreed with each other, and what had been measured there
# was split between them. Sameness is worked out here on every read — from
# the address each entry gives, and from what the entry was declared to be —
# so it is never something a second copy can get out of step with.

_COMPARED = ("user", "port", "cores", "memory_gb", "gpus", "conda_root", "default_workdir")
_DERIVED = ("machine_note", "same_machine", "also_registered_as", "port_note")
_resolved: dict[str, str | None] = {}


def ssh_hostname(host: str) -> str | None:
    """What this machine's ssh would connect to for `host`, when its config
    gives the name another address (`deevo-219` → 203.255.11.219); else None.
    Nothing is contacted: `ssh -G` only prints the configuration."""
    if host in _resolved:
        return _resolved[host]
    found = None
    try:
        import subprocess
        out = subprocess.run(["ssh", "-G", host], capture_output=True, text=True, timeout=5)
        for line in out.stdout.splitlines() if out.returncode == 0 else []:
            if line.lower().startswith("hostname "):
                name = line.split(None, 1)[1].strip().lower()
                found = name if name and name != host.strip().lower() else None
                break
    except (OSError, ValueError, subprocess.SubprocessError):
        found = None
    _resolved[host] = found
    return found


_NUMERIC = re.compile(r"[0-9a-f:.]+")      # an IPv4 or IPv6 address, as written


def _key(name) -> str:
    """A name or an address as it is compared. An address is compared as
    written. A NAME is compared on its letters and digits only: the registry
    held `deevo-219` and `deevo219` for one machine, and no two machines of
    one person differ by a hyphen."""
    text = str(name or "").strip().lower()
    if not text or _NUMERIC.fullmatch(text):
        return text
    return re.sub(r"[^a-z0-9]", "", text)


def _addresses(server: dict, resolve) -> set[str]:
    """Everything this entry calls its machine: the host, what ssh's config
    turns that host into, and the alias — which is by design the name the
    user's ~/.ssh/config has for it, so another entry whose host IS that name
    is the same machine even where the name does not resolve (on the machine
    itself, for one)."""
    host = str(server.get("host") or "").strip()
    if not host:
        return set()
    other = resolve(host)
    return {k for k in (_key(host), _key(other), _key(server.get("alias"))) if k}


def _machines(servers: list[dict], resolve) -> dict[str, list[str]]:
    """{alias: the OTHER aliases that are the same machine}, for those that
    have any. Two entries are one machine when they give the same address, or
    one was registered with `same_machine_as` naming the other; and so on
    through a chain of those."""
    group = {str(s.get("alias")): str(s.get("alias")) for s in servers}

    def top(alias: str) -> str:
        while group[alias] != alias:
            alias = group[alias]
        return alias

    seen: dict[str, str] = {}
    for server in servers:
        alias = str(server.get("alias"))
        for address in _addresses(server, resolve):
            if address in seen:
                group[top(alias)] = top(seen[address])
            else:
                seen[address] = alias
        declared = server.get("same_machine_as")
        if declared in group:
            group[top(alias)] = top(str(declared))
    together: dict[str, list[str]] = {}
    for alias in group:
        together.setdefault(top(alias), []).append(alias)
    return {alias: sorted(a for a in members if a != alias)
            for members in together.values() if len(members) > 1 for alias in members}


def _named(server: dict) -> str:
    return str(server.get("alias")) + ("" if server.get("active", True) else " (switched off)")


def _check_port(port) -> None:
    if port is not None and not (isinstance(port, int) and 1 <= port <= 65535):
        raise ValueError("port must be a whole number from 1 to 65535")


def _port_note(server: dict, resolve) -> str | None:
    """What ssh will do for an entry that records no port. An address ssh's
    own config knows needs no note — the config carries the port."""
    if server.get("port") or resolve(str(server.get("host") or "").strip().lower()):
        return None
    alias = server.get("alias")
    return (f"No port is recorded: ssh and rsync use 22 for {server.get('host')!r} unless this "
            f"machine's ~/.ssh/config says otherwise. If it listens elsewhere, "
            f"update_server({alias!r}, port=…) — do not register the machine again under another name.")


def add_server(
    state: State,
    *,
    alias: str,
    host: str,
    user: str,
    cores: int = 1,
    memory_gb: int | None = None,
    gpus: int = 0,
    ssh_key: str | None = None,
    conda_root: str | None = None,
    default_workdir: str | None = None,
    polite_max_cores_pct: int = 50,
    notes: str | None = None,
    port: int | None = None,
    same_machine_as: str | None = None,
    resolve=ssh_hostname,
) -> dict:
    """Register a compute server. `alias` must be unique per user, and a
    machine that is already registered is not registered again unless
    `same_machine_as` names the entry it duplicates."""
    if not alias.strip() or "/" in alias:
        raise ValueError("alias is required and must contain no '/'")
    if not host.strip():
        raise ValueError("host is required")
    if not user.strip():
        raise ValueError("user is required")
    if not (1 <= polite_max_cores_pct <= 100):
        raise ValueError("polite_max_cores_pct must be in [1, 100]")
    _check_port(port)
    path = _server_path(state, alias)
    there = state.backend.get_doc(path)
    if there is not None:
        if there.get("active", True):
            raise ValueError(
                f"server {alias!r} already exists. To change it: update_server({alias!r}, …) — "
                f"every field can be corrected, and its notes are kept.")
        raise ValueError(
            f"server {alias!r} already exists and is switched off, which is why list_servers() "
            f"does not show it. update_server({alias!r}, active=True, …) brings it back with its "
            f"notes; get_server({alias!r}) reads it as it is.")
    everyone = [data for _, data in state.backend.list_collection(_servers_col(state))]
    if same_machine_as is not None and not any(s.get("alias") == same_machine_as for s in everyone):
        raise ValueError(f"same_machine_as names {same_machine_as!r}, which is not registered.")
    mine = _addresses({"host": host, "alias": alias}, resolve)
    same = [s for s in everyone if mine & _addresses(s, resolve)]
    if same and same_machine_as is None:
        names = ", ".join(_named(s) for s in sorted(same, key=lambda s: str(s.get("alias"))))
        first = same[0].get("alias")
        raise ValueError(
            f"NOT REGISTERED: {host.strip()} is already registered as {names}. To correct that "
            f"entry — any field, the port included — update_server({first!r}, …). A second entry "
            f"splits what is known about one machine between two records. If a second name is "
            f"really needed (another machine reaches it by another address), pass "
            f"same_machine_as={first!r} and say why in notes.")
    now = now_iso()
    doc = {
        "alias": alias, "host": host, "user": user,
        "cores": cores, "memory_gb": memory_gb, "gpus": gpus,
        "ssh_key": ssh_key, "conda_root": conda_root,
        "default_workdir": default_workdir,
        "polite_max_cores_pct": polite_max_cores_pct,
        "notes": notes, "active": True,
        "created_at": now, "updated_at": now,
    }
    if port is not None:
        doc["port"] = port
    if same_machine_as is not None:
        doc["same_machine_as"] = same_machine_as
    state.backend.set_doc(path, doc)
    return _with_port_note(doc, resolve)


def _with_port_note(doc: dict, resolve) -> dict:
    note = _port_note(doc, resolve)
    return {**doc, "port_note": note} if note else doc


def list_servers(state: State, *, active_only: bool = True, resolve=None) -> list[dict]:
    """List registered servers, sorted by alias. With `resolve` (how a host
    name becomes an address), each row that shares its machine with other
    entries names them in `also_registered_as` — the ones not shown too."""
    pairs = state.backend.list_collection(_servers_col(state))
    everyone = [data for _, data in pairs]
    servers = [s for s in everyone if s.get("active", True)] if active_only else list(everyone)
    if resolve is not None:
        by_alias = {str(s.get("alias")): s for s in everyone}
        others = _machines(everyone, resolve)
        servers = [
            {**s, "also_registered_as": [_named(by_alias[a]) for a in others[str(s.get("alias"))]]}
            if str(s.get("alias")) in others else s
            for s in servers]
    servers.sort(key=lambda s: s.get("alias", ""))
    # The text a replacement displaced is read with get_server: this listing
    # is what every session-start briefing carries, for every machine.
    return [_without_kept_notes(s) for s in servers]


def switched_off(state: State) -> list[str]:
    """The aliases that are registered and not active — what the default
    listing leaves out."""
    return sorted(str(data.get("alias")) for _, data in state.backend.list_collection(_servers_col(state))
                  if not data.get("active", True))


def get_server(state: State, alias: str, *, resolve=None) -> dict:
    """One entry. With `resolve`, an entry whose machine has other entries
    comes with them: their notes are facts about the same machine, and where
    the records disagree is listed."""
    doc = state.backend.get_doc(_server_path(state, alias))
    if doc is None:
        raise NotFound(f"server {alias!r} not registered")
    if resolve is None:
        return doc
    everyone = [data for _, data in state.backend.list_collection(_servers_col(state))]
    others = _machines(everyone, resolve).get(alias)
    if not others:
        return doc
    by_alias = {str(s.get("alias")): s for s in everyone}
    entries = [by_alias[a] for a in others]
    disagree = {}
    for key in _COMPARED:
        values = {alias: doc.get(key), **{str(e.get("alias")): e.get(key) for e in entries}}
        said = {v for v in values.values() if v is not None}
        if len(said) > 1:
            disagree[key] = values
    names = ", ".join(_named(e) for e in entries)
    note = (f"This machine has {len(entries)} other entr{'y' if len(entries) == 1 else 'ies'} in the "
            f"registry: {names}. Their notes, under `same_machine`, are facts about the SAME machine — "
            f"read them with this one.")
    if disagree:
        note += (f" The records disagree on {', '.join(disagree)} (values under "
                 f"`same_machine.disagree`): check on the machine before relying on any of them, "
                 f"and correct the entry that is wrong with update_server.")
    same = {"entries": [{k: e.get(k) for k in ("alias", "active", "host", *_COMPARED, "notes")} for e in entries],
            "disagree": disagree}
    return {"machine_note": note, **doc, "same_machine": same}


def update_server(
    state: State,
    alias: str,
    *,
    host: str | None = None,
    user: str | None = None,
    cores: int | None = None,
    memory_gb: int | None = None,
    gpus: int | None = None,
    ssh_key: str | None = None,
    conda_root: str | None = None,
    default_workdir: str | None = None,
    polite_max_cores_pct: int | None = None,
    notes: str | None = None,
    append_notes: bool = False,
    replace_notes: bool = False,
    active: bool | None = None,
    port: int | None = None,
    same_machine_as: str | None = None,
    load_is_shared: bool | None = None,
) -> dict:
    """Amend a registered server. With `append_notes=True`, `notes` is added as
    a new dated line under what is there — measured facts about a machine
    accumulate after registration (a warm-up that looks like a slow API, a
    loopback-only service), and re-sending the whole text to add one line is
    how the previous lines get lost (feedback c239b8f55a62). Without it,
    `notes` is the whole new text, and is written only if it loses none of the
    lines there now, or with `replace_notes=True` (`_notes_fields`)."""
    path = _server_path(state, alias)
    existing = state.backend.get_doc(path)
    if existing is None:
        raise NotFound(f"server {alias!r} not registered")
    fields: dict = {"updated_at": now_iso()}
    if notes is not None:
        # First, so a refusal leaves the whole call unwritten.
        fields.update(_notes_fields(existing.get("notes"), notes, append=append_notes,
                                    replace=replace_notes, what=f"server {alias!r}"))
    if host is not None: fields["host"] = host
    if user is not None: fields["user"] = user
    if cores is not None: fields["cores"] = cores
    if memory_gb is not None: fields["memory_gb"] = memory_gb
    if gpus is not None: fields["gpus"] = gpus
    if ssh_key is not None: fields["ssh_key"] = ssh_key
    if conda_root is not None: fields["conda_root"] = conda_root
    if default_workdir is not None: fields["default_workdir"] = default_workdir
    if polite_max_cores_pct is not None:
        if not (1 <= polite_max_cores_pct <= 100):
            raise ValueError("polite_max_cores_pct must be in [1, 100]")
        fields["polite_max_cores_pct"] = polite_max_cores_pct
    if active is not None: fields["active"] = active
    if load_is_shared is not None: fields["load_is_shared"] = bool(load_is_shared)
    if port is not None:
        _check_port(port)
        fields["port"] = port
    if same_machine_as is not None:
        if same_machine_as == alias or state.backend.get_doc(_server_path(state, same_machine_as)) is None:
            raise ValueError(f"same_machine_as names {same_machine_as!r}, which is not another registered entry.")
        fields["same_machine_as"] = same_machine_as
    state.backend.update_doc(path, fields)
    return state.backend.get_doc(path)


def _append_notes(current: str | None, addition: str) -> str:
    stamp = now_iso()[:10]
    line = f"[{stamp}] {addition.strip()}"
    return f"{current.rstrip()}\n{line}" if current and current.strip() else line


NOTES_KEPT = "notes_previous"


def _without_kept_notes(row: dict) -> dict:
    return {k: v for k, v in row.items() if k != NOTES_KEPT} if NOTES_KEPT in row else row


def _notes_fields(current: str | None, notes: str, *, append: bool, replace: bool,
                  what: str) -> dict:
    """What a `notes=` argument writes, or why it writes nothing.

    Notes here are measured facts added a paragraph at a time by sessions
    months apart, and the registry is the account's: one entry held 9,700
    characters in twelve dated entries when `notes="<one new paragraph>"` left
    that paragraph alone in the field and answered with success (feedback
    cf9ae9c78321). Sending only the new paragraph is the reasonable thing to
    do with a long note, which is why it is the mistake that gets made.

    So text that would lose a line now there is not written unless the caller
    says it is a replacement, and a replacement keeps the text it displaced in
    `notes_previous` — one copy back, not a history. A rewrite that still
    holds every line (a summary added on top, a line added below) loses
    nothing and needs no flag."""
    if append and replace:
        raise ValueError("append_notes and replace_notes ask for two different things; pass one.")
    current = current or ""
    if append:
        return {"notes": _append_notes(current, notes)}
    lost = [line.strip() for line in current.splitlines()
            if line.strip() and line.strip() not in notes]
    if not lost:
        return {"notes": notes}
    if not replace:
        dated = sum(1 for line in lost if re.match(r"\[?\d{4}-\d{2}-\d{2}", line))
        raise ValueError(
            f"NOT WRITTEN: {what} has {len(current)} characters of notes, and the text given "
            f"leaves out {len(lost)} line(s) of them"
            + (f", {dated} of them dated entries" if dated else "")
            + ". `notes` is the whole new text, not an addition. To ADD under what is there, "
            "pass append_notes=True (the date is put in front for you). To replace it all the "
            "same, pass replace_notes=True: the text replaced is kept in `notes_previous`. "
            "Nothing in this call was written.")
    return {"notes": notes, NOTES_KEPT: current, "notes_replaced_at": now_iso()}


def update_server_env(
    state: State, alias: str, env_name: str, *,
    notes: str | None = None, append_notes: bool = False, replace_notes: bool = False,
    python_version: str | None = None, key_packages: list[str] | None = None,
    env_type: str | None = None, env_path: str | None = None,
) -> dict:
    """Amend a registered env — its notes (replace, or append a dated line),
    python version, key packages, its type, or the path it lives at."""
    if (problem := env_name_problem(env_name)):
        raise NotFound(f"env {env_name!r} not registered on {alias!r} ({problem})")
    path = _env_path(state, alias, env_name)
    existing = state.backend.get_doc(path)
    if existing is None:
        raise NotFound(f"env {env_name!r} not registered on {alias!r}")
    fields: dict = {"updated_at": now_iso()}
    if notes is not None:
        fields.update(_notes_fields(existing.get("notes"), notes, append=append_notes,
                                    replace=replace_notes,
                                    what=f"env {env_name!r} on {alias!r}"))
    if env_type is not None:
        fields["env_type"] = _checked_env_type(env_type)
    kind = fields.get("env_type") or existing.get("env_type") or "conda"
    if env_path is not None:
        fields["env_path"] = _checked_env_path(kind, env_path)
    elif env_type == "module" and existing.get("env_path"):
        raise ValueError(
            f"env {env_name!r} has env_path {existing['env_path']!r}; a module "
            f"has none. Pass env_path=\"\" with env_type=\"module\" to drop it.")
    if python_version is not None:
        fields["python_version"] = python_version
    if key_packages is not None:
        fields["key_packages"] = list(key_packages)
    state.backend.update_doc(path, fields)
    return state.backend.get_doc(path)


def delete_server(state: State, alias: str) -> bool:
    path = _server_path(state, alias)
    if state.backend.get_doc(path) is None:
        return False
    # Cascade-delete envs
    for env_id, _ in state.backend.list_collection(_envs_col(state, alias)):
        state.backend.delete_doc(_env_path(state, alias, env_id))
    state.backend.delete_doc(path)
    return True


def add_server_env(
    state: State,
    alias: str,
    *,
    env_name: str,
    env_type: str = "conda",
    python_version: str | None = None,
    key_packages: list[str] | None = None,
    notes: str | None = None,
    env_path: str | None = None,
) -> dict:
    """Register a conda/micromamba/venv/module env on a known server.

    `env_name` is a short name and the record's id. `env_path` is where the
    env lives on the server: required to ACTIVATE a venv (`submit_remote_job`
    runs `. <env_path>/bin/activate`), optional for a conda or micromamba env
    — needed there only when the env is kept at a prefix its tool would not
    find by name.
    """
    if state.backend.get_doc(_server_path(state, alias)) is None:
        raise NotFound(f"server {alias!r} not registered")
    _checked_env_type(env_type)
    if (problem := env_name_problem(env_name, env_type)):
        raise ValueError(problem)
    path = _env_path(state, alias, env_name)
    now = now_iso()
    doc = {
        "env_name": env_name, "env_type": env_type,
        "env_path": _checked_env_path(env_type, env_path),
        "python_version": python_version,
        "key_packages": list(key_packages) if key_packages else None,
        "notes": notes,
        "created_at": now,
    }
    state.backend.set_doc(path, doc)  # idempotent (replace)
    if env_type == "venv" and not doc["env_path"]:
        # Said in the reply, not stored: the record is fine as a note of what
        # exists; it is the launch that cannot use it.
        return {**doc, "warning": (
            f"registered, but a venv with no env_path cannot be entered: "
            f"submit_remote_job(env_name={env_name!r}) will be refused. Say where "
            f"it lives — update_server_env({alias!r}, {env_name!r}, "
            f"env_path=\"/abs/path/to/venv\").")}
    return doc


def list_server_envs(state: State, alias: str) -> list[dict]:
    if state.backend.get_doc(_server_path(state, alias)) is None:
        raise NotFound(f"server {alias!r} not registered")
    pairs = state.backend.list_collection(_envs_col(state, alias))
    envs = [_without_kept_notes(data) for _, data in pairs]
    envs.sort(key=lambda e: e.get("env_name", ""))
    return envs


def delete_server_env(state: State, alias: str, env_name: str) -> bool:
    if state.backend.get_doc(_server_path(state, alias)) is None:
        raise NotFound(f"server {alias!r} not registered")
    if env_name_problem(env_name):
        return False          # such a name was never a record
    path = _env_path(state, alias, env_name)
    if state.backend.get_doc(path) is None:
        return False
    state.backend.delete_doc(path)
    return True


def registered_env(state: State, alias: str, env_name: str) -> dict | None:
    """The env record `env_name` on `alias`, or None when there is none."""
    if env_name_problem(env_name):
        return None
    return state.backend.get_doc(_env_path(state, alias, env_name))
