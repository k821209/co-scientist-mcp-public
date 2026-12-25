"""Entry point: `python -m co_scientist_local`.

Startup modes, in priority order:

  1. **Memory** (CO_SCIENTIST_USE_MEMORY=1) — InMemoryBackend, no network.
  2. **API-key mode** (CO_SCIENTIST_API_KEY set) — preferred multi-user path.
     Exchanges the key via /exchange_key Cloud Function, signs in with the
     resulting custom token, uses the ID token for all Firestore + Storage
     writes. Security rules enforce per-project scope.
  3. **Service-account mode** (GOOGLE_APPLICATION_CREDENTIALS + CO_SCIENTIST_PROJECT_ID)
     — developer / smoke fallback. Bypasses rules. End users never need this.

Env vars per mode:

    API-key mode:
        CO_SCIENTIST_API_KEY          per-project API key from the dashboard
        FIREBASE_PROJECT_ID           the Firebase project (e.g. co-scientist-5af1a)
        FIREBASE_STORAGE_BUCKET       the bucket
        FIREBASE_WEB_API_KEY          public web SDK API key (Identity Toolkit)
        CO_SCIENTIST_EXCHANGE_URL     [optional] override the default Cloud Function URL

    Service-account mode (developer):
        CO_SCIENTIST_PROJECT_ID, FIREBASE_PROJECT_ID, FIREBASE_STORAGE_BUCKET,
        GOOGLE_APPLICATION_CREDENTIALS
"""
from __future__ import annotations

import json
import os
import pathlib
import re
import sys

from .backends import InMemoryBackend
from .state import State


# The project context file, by host. Claude Code and Pi read CLAUDE.md; Codex
# reads AGENTS.md only (its fallback filename list is empty by default —
# `codex-rs/config/src/config_toml.rs`), so the Codex setup writes that name.
_CONTEXT_FILES = ("CLAUDE.md", "AGENTS.md")


LEGACY_SERVER_KEY = "co_scientist"
SERVER_KEY = "scivo"


def detect_legacy_server_key(project_dir: pathlib.Path) -> str | None:
    """The config file that still names the server `co_scientist`, or None.

    The skills call `mcp__scivo__*` since 2026-09-09; a config from before
    that exposes the tools as `mcp__co_scientist__*`, and every skill's tool
    reference misses — which reads as "the tools are gone". Checked here, at
    the one moment the MCP is certainly running under that config."""
    mcp_json = project_dir / ".mcp.json"
    if mcp_json.is_file():
        try:
            servers = (json.loads(mcp_json.read_text(encoding="utf-8")) or {}).get("mcpServers") or {}
            if LEGACY_SERVER_KEY in servers and SERVER_KEY not in servers:
                return str(mcp_json)
        except (OSError, ValueError):
            pass
    toml = project_dir / ".codex" / "config.toml"
    if toml.is_file():
        try:
            text = toml.read_text(encoding="utf-8")
            if re.search(r"^\[mcp_servers\.co_scientist\]", text, re.M) and \
               not re.search(r"^\[mcp_servers\.scivo\]", text, re.M):
                return str(toml)
        except OSError:
            pass
    return None


def _warn_legacy_server_key() -> None:
    hit = detect_legacy_server_key(pathlib.Path.cwd())
    if hit:
        sys.stderr.write(
            "\n"
            "  ╭─ ⚠  MCP server key is still `co_scientist` ───────────────────╮\n"
            f"  │  {hit[-58:]:<62} │\n"
            "  │  The skills call mcp__scivo__* now. Rename the key to `scivo`  │\n"
            "  │  (or run the Setup tab's line again) and restart the session.  │\n"
            "  ╰────────────────────────────────────────────────────────────────╯\n\n"
        )


def _warn_legacy_context() -> None:
    """A CLAUDE.md / AGENTS.md that still tells the model to call
    `mcp__co_scientist__*`. The config can be current while this is not, and
    then every tool works and the instructions point at none of them."""
    try:
        from .context_file import stale_context_files
        hits = stale_context_files(pathlib.Path.cwd())
    except Exception:  # noqa: BLE001 — a guard must not stop the server
        return
    if not hits:
        return
    lines = "".join(f"  │  {str(path)[-52:]:<52} {calls:>3} call(s) │\n" for path, calls in hits[:4])
    sys.stderr.write(
        "\n"
        "  ╭─ ⚠  a context file still calls mcp__co_scientist__* ──────────╮\n"
        + lines +
        "  │  Those tools are mcp__scivo__* now. Run the Setup tab's line   │\n"
        "  │  again in that directory: it renames them and keeps the rest.  │\n"
        "  ╰────────────────────────────────────────────────────────────────╯\n\n"
    )


def _check_claude_md_project_id(state: State) -> None:
    """Compare the project context file's stated project id (if any) against
    the one the MCP actually authenticated to. A mismatch usually means the
    user mixed the MCP config and the context file from two different
    dashboard projects — the source of the long-running 'paper not found' bug.

    Prints a prominent banner to stderr; doesn't fail startup so the
    user can still operate (just with the wrong project bound).
    """
    cwd = pathlib.Path.cwd()
    ctx = next((cwd / n for n in _CONTEXT_FILES if (cwd / n).is_file()), None)
    if ctx is None:
        return
    try:
        text = ctx.read_text(encoding="utf-8")
    except OSError:
        return
    # The dashboard template writes `Project id: \`<pid>\``; older
    # templates may say `id: \`<pid>\`` or embed the pid in the heading.
    pid_pattern = re.compile(r"[Pp]roject\s+id\s*:\s*`([a-zA-Z0-9_-]+)`")
    m = pid_pattern.search(text)
    claimed = m.group(1) if m else None
    if claimed is None:
        return
    if claimed != state.project_id:
        name = ctx.name
        sys.stderr.write(
            "\n"
            f"  ╭─ ⚠  {name} / API key mismatch ─────────────────────────────╮\n"
            f"  │  {name:<9} project_id : {claimed:<36} │\n"
            f"  │  MCP authenticated as : {state.project_id:<36} │\n"
            "  │                                                                │\n"
            "  │  These should match. You probably mixed the MCP config and     │\n"
            f"  │  {name:<9} from two different dashboard projects. Run the     │\n"
            "  │  install line from the right project's Setup tab again here.   │\n"
            "  ╰────────────────────────────────────────────────────────────────╯\n\n"
        )


def _build_dev_state() -> State:
    pid = os.environ.get("CO_SCIENTIST_PROJECT_ID", "dev-project")
    uid = os.environ.get("CO_SCIENTIST_UID", "local-dev")
    backend = InMemoryBackend()
    _seed_memory(backend)
    return State(project_id=pid, owner_uid=uid, backend=backend)


def _seed_memory(backend: InMemoryBackend) -> None:
    """Start the in-memory store from `CO_SCIENTIST_MEMORY_SEED`, if named.

    A session starts two servers — the harness's own connection and the one
    the model calls — and in memory they share nothing. A project both of them
    see the same way has to come from a file both read:
    `{"docs": {path: fields}, "blobs": {path: base64}}`.

    A seed that is named and cannot be used stops the start. Carrying on empty
    would look exactly like a run against the described project.
    """
    path = os.environ.get("CO_SCIENTIST_MEMORY_SEED", "").strip()
    if not path:
        return
    import base64
    try:
        seed = json.loads(pathlib.Path(path).read_text(encoding="utf-8"))
        if not isinstance(seed, dict):
            raise ValueError("the file is not an object with `docs` / `blobs`")
        for doc_path, fields in (seed.get("docs") or {}).items():
            backend.set_doc(doc_path, fields)
        for blob_path, content in (seed.get("blobs") or {}).items():
            backend.put_blob(blob_path, base64.b64decode(content))
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        sys.exit(f"co-scientist-local: CO_SCIENTIST_MEMORY_SEED={path} could not be "
                 f"loaded ({type(exc).__name__}: {exc}). Not starting on an empty store.")


def build_api_key_state(api_key: str) -> State:
    """API key → custom token → ID token → Firestore, as that key's owner.

    Takes the key as an argument because a hosted server (`remote_http`) builds
    one State per caller; the stdio server passes the one it was started with.
    The backend this returns holds the USER's token and nothing else, so what
    it can read and write is decided by the security rules — on a hosted
    server too, which is why that server needs no credentials of its own."""
    from .auth import (
        FirebaseAuthClient,
        HttpCustomTokenSignIn,
        exchange_api_key,
    )
    from .backends.firestore import FirestoreBackend
    from .image_gen import CloudFunctionImageGenerator

    from .constants import (
        DEFAULT_EXCHANGE_URL_TEMPLATE,
        DEFAULT_FIREBASE_PROJECT_ID,
        DEFAULT_FIREBASE_STORAGE_BUCKET,
        DEFAULT_FIREBASE_WEB_API_KEY,
        DEFAULT_GENERATE_IMAGE_URL_TEMPLATE,
    )

    # Only the API key is user-specific. The Firebase project/bucket/web-key are
    # constants of the hosted service; defaults are baked into constants.py and
    # can be overridden via env (for self-hosted forks).
    fb_project = os.environ.get("FIREBASE_PROJECT_ID", DEFAULT_FIREBASE_PROJECT_ID)
    bucket = os.environ.get("FIREBASE_STORAGE_BUCKET", DEFAULT_FIREBASE_STORAGE_BUCKET)
    web_api_key = os.environ.get("FIREBASE_WEB_API_KEY", DEFAULT_FIREBASE_WEB_API_KEY)
    exchange_url = os.environ.get(
        "CO_SCIENTIST_EXCHANGE_URL",
        DEFAULT_EXCHANGE_URL_TEMPLATE.format(project_id=fb_project),
    )

    # An address given in the environment is the operator's own word about
    # where this install's functions live. The function that signs requests
    # (bearer.py) otherwise sends a credential only to the service's hosts.
    from . import bearer
    for name in ("CO_SCIENTIST_EXCHANGE_URL", "CO_SCIENTIST_GENERATE_IMAGE_URL"):
        if os.environ.get(name):
            try:
                bearer.trust_endpoint(os.environ[name])
            except ValueError as why:
                raise ValueError(f"{name} cannot be used: {why}") from None

    # 1. Exchange API key for custom token + project/owner ids
    exch = exchange_api_key(api_key=api_key, exchange_url=exchange_url)
    project_id = exch["projectId"]
    owner_uid = exch["ownerUid"]

    # 2. Custom token → ID token + refresh token
    signin = HttpCustomTokenSignIn().sign_in(exch["customToken"], web_api_key)

    # 3. Auth client seeded with the initial token
    auth_client = FirebaseAuthClient(
        web_api_key=web_api_key,
        refresh_token=signin["refreshToken"],
        initial_id_token=signin["idToken"],
        initial_expires_in=int(signin.get("expiresIn", 3600)),
    )

    # 4. FirestoreBackend authenticated as the user
    backend = FirestoreBackend(
        project_id=fb_project,
        bucket_name=bucket,
        user_token_provider=auth_client.get_id_token,
    )

    # 5. Image generator — always the Cloud Function. The function gates on
    #    plan_id (free → 403, Pro+ → quota check → gpt-image). Free-tier
    #    users who want image generation wire up their own provider through
    #    Claude Code (other MCPs / built-in tools) — outside our scope.
    gen_image_url = os.environ.get(
        "CO_SCIENTIST_GENERATE_IMAGE_URL",
        DEFAULT_GENERATE_IMAGE_URL_TEMPLATE.format(project_id=fb_project),
    )
    image_gen = CloudFunctionImageGenerator(
        function_url=gen_image_url,
        get_id_token=auth_client.get_id_token,
    )

    return State(
        project_id=project_id, owner_uid=owner_uid, backend=backend,
        image_gen=image_gen, get_id_token=auth_client.get_id_token,
    )


def _build_service_account_state() -> State:
    """Developer fallback: service-account JSON, bypasses rules."""
    from .backends.firestore import FirestoreBackend

    pid = os.environ["CO_SCIENTIST_PROJECT_ID"]
    fb_project = os.environ["FIREBASE_PROJECT_ID"]
    bucket = os.environ["FIREBASE_STORAGE_BUCKET"]
    backend = FirestoreBackend(project_id=fb_project, bucket_name=bucket)

    project_doc = backend.get_doc(f"projects/{pid}")
    if project_doc is None:
        raise RuntimeError(
            f"project {pid!r} not found in Firestore. Create it via the dashboard first."
        )
    owner_uid = project_doc.get("owner_uid")
    if not owner_uid:
        raise RuntimeError(f"project {pid!r} has no owner_uid set")
    return State(project_id=pid, owner_uid=owner_uid, backend=backend)


def sign_in_is_final(exc: BaseException) -> bool:
    """Whether a failed sign-in can only be put right by a person and a restart.

    A key the server refused, a disabled project, a setting that is missing or
    cannot be used: the process was started with these and trying again reads
    the same ones. The network, or the service failing, can pass."""
    from .auth import ExchangeKeyError
    if isinstance(exc, ExchangeKeyError):
        return exc.status in (400, 401, 403, 404)
    return isinstance(exc, (KeyError, ValueError))


def _once_signed_in(state: State) -> None:
    """What a start used to do between signing in and serving, now after both."""
    print(
        f"co-scientist-local: token-auth, "
        f"project={state.project_id}, owner={state.owner_uid}",
        file=sys.stderr,
    )
    _check_claude_md_project_id(state)
    _with_the_project(state)


def _with_the_project(state: State) -> None:
    """The two things a start does in the background once it has a project."""
    # The ssh guard reads ~/.co-scientist/cache/servers.json; this is the write
    # the hook, the Pi extension and the docs always said happened here.
    # Off the path to the first answer: it reads the registry (0.8 s).
    from .tools.servers_cache import write_servers_cache_soon
    write_servers_cache_soon(state)

    # Start the background reaper, which ALSO does the one-shot sweep for local
    # jobs that died while no session was running. Deliberately not awaited here:
    # that sweep is O(papers × analyses) sequential Firestore round-trips, and
    # doing it before mcp.run() delayed the stdio server's first response by that
    # whole time — a server Claude Code reports as "still connecting"
    # (feedback bfa97278f680). Nothing needs it finished before the first call.
    from .tools.runs import start_local_reaper
    start_local_reaper(state)


def signing_in(api_key: str, *, make=None, say=None):
    """The State of this key's project, to be made while the host is answered.

    Returns a `StateLater`; nothing has gone to the network when it returns.
    `main` builds the tool list round it and then calls its `start`.

    The modules of ours that the sign-in uses are imported HERE, on the
    calling thread. The sign-in then runs on a thread beside the one building
    the tool list, and two threads importing modules that import each other
    can hand one of them a module half made; with these in place the sign-in
    thread imports only the network libraries, which the other thread never
    touches (held by tests/test_start_before_sign_in.py)."""
    from . import auth, bearer, image_gen, usage  # noqa: F401
    from .backends import firestore  # noqa: F401
    from .state import StateLater

    extra = {} if say is None else {"say": say}
    return StateLater(
        make or (lambda: build_api_key_state(api_key)),
        why=lambda exc: startup_failure_message(exc, api_key),
        final=sign_in_is_final,
        then=_once_signed_in,
        **extra,
    )


KEY_SHAPE = "csk_ followed by 48 hex characters"


def startup_failure_message(exc: BaseException, api_key: str = "") -> str:
    """One actionable line for a sign-in that failed.

    Since 2026-12-22 this is the text of every tool call's error after such a
    failure (`signing_in`, `state.StateLater`) as well as a line on stderr:
    the program answers its host first and no longer dies of it. The history
    below is why the line exists at all.

    Everything here is a configuration mistake a person can fix, and every one
    of them used to arrive as a traceback. Worse, under a host the traceback is
    not even what the person sees: the server dies before answering
    `initialize`, so the client reports "Connection closed" and the only line
    that said why is inside stderr nobody prints. One real install ended in a
    60-line ExceptionGroup whose actual cause was a key typed blind into a
    prompt (the harness, 2026-10-26).

    The message names the shape of a key on purpose: a key pasted short is the
    most common cause and looks identical to a wrong one.
    """
    from .auth import ExchangeKeyError

    detail = str(exc).strip()
    if isinstance(exc, ExchangeKeyError):
        low = detail.lower()
        if "invalid api key" in low:
            shape = ""
            if api_key and not re.fullmatch(r"csk_[0-9a-f]{48}", api_key):
                shape = (f" The key given is {len(api_key)} characters and does not "
                         f"match the expected shape ({KEY_SHAPE}), so it is probably "
                         f"truncated or has something extra around it.")
            return ("the project API key was refused by the server (invalid api "
                    f"key).{shape} Copy it again from the dashboard's Setup tab, "
                    "or rotate it there. The key and the project id must come "
                    "from the SAME project.")
        if "project disabled" in low:
            return ("this project is disabled, so its key is refused. Re-enable it "
                    "in the dashboard, or use another project's key.")
        return f"the key exchange failed: {detail}"
    if isinstance(exc, KeyError):
        return f"a required environment variable is missing: {detail}"
    # Anything else: say what it was. A failure nobody anticipated still has to
    # arrive as a line, not as a stack.
    return f"{type(exc).__name__}: {detail}"


def main() -> None:
    argv = sys.argv[1:]
    if argv and argv[0] == "install-skills":
        from .skills_install import cli as _install_skills_cli
        sys.exit(_install_skills_cli(argv[1:]))
    if argv and argv[0] == "install-agents":
        from .agents_install import cli as _install_agents_cli
        sys.exit(_install_agents_cli(argv[1:]))
    if argv and argv[0] == "install-hooks":
        from .hooks_install import cli as _install_hooks_cli
        sys.exit(_install_hooks_cli(argv[1:]))
    if argv and argv[0] == "wire":
        from .wire import cli as _wire_cli
        sys.exit(_wire_cli(argv[1:]))
    if argv and argv[0] == "hosts":
        from .hosts import cli as _hosts_cli
        sys.exit(_hosts_cli(argv[1:]))
    if argv and argv[0] == "update":
        from .update import cli as _update_cli
        sys.exit(_update_cli(argv[1:]))
    if argv and argv[0] == "usage":
        from .usage import cli as _usage_cli
        sys.exit(_usage_cli(argv[1:]))
    if argv and argv[0] == "doctor":
        from .doctor import cli as _doctor_cli
        sys.exit(_doctor_cli(argv[1:]))

    # From here this is the stdio program. Its stderr is a log the host may
    # close or never read, and must not be able to end or stop it.
    from . import quiet_stderr
    quiet_stderr.install()

    if os.environ.get("CO_SCIENTIST_USE_MEMORY") == "1":
        state = _build_dev_state()
        print("co-scientist-local: in-memory (dev mode)", file=sys.stderr)
    elif os.environ.get("CO_SCIENTIST_API_KEY"):
        # Not signed in here: the host is answered first (`signing_in`), and a
        # key that is refused becomes the answer to each tool call instead of
        # a program that never came up.
        state = signing_in(os.environ["CO_SCIENTIST_API_KEY"])
        _warn_legacy_server_key()
        _warn_legacy_context()
    elif os.environ.get("CO_SCIENTIST_PROJECT_ID") and os.environ.get("GOOGLE_APPLICATION_CREDENTIALS"):
        try:
            state = _build_service_account_state()
        except (KeyError, RuntimeError) as e:
            print(f"co-scientist-local: {e}", file=sys.stderr)
            sys.exit(2)
        print(
            f"co-scientist-local: service-account (developer fallback), "
            f"project={state.project_id}, owner={state.owner_uid}",
            file=sys.stderr,
        )
    else:
        print(
            "co-scientist-local: no credentials.\n"
            "Set CO_SCIENTIST_API_KEY (preferred) and FIREBASE_* env vars,\n"
            "or CO_SCIENTIST_USE_MEMORY=1 for dev mode.",
            file=sys.stderr,
        )
        sys.exit(2)

    # Link bundled skills + subagents into this project's .claude/ (best-effort;
    # cwd is the project dir). Takes effect on the next Claude Code launch.
    from .skills_install import install_skills_quietly
    install_skills_quietly()
    # `scivo update` for an install made before that command existed.
    from .command import ensure_link_quietly
    ensure_link_quietly()
    from .agents_install import install_agents_quietly
    install_agents_quietly()

    from .mcp_server import build_mcp
    from .state import StateLater
    if isinstance(state, StateLater):
        # What a host waits for is `initialize` and `tools/list`, and neither
        # needs the project: so the sign-in runs on a thread of its own while
        # the tool list is built and served, and the first tool call that
        # needs the project waits for it. Measured with a real key, 12 starts
        # each, medians (2026-12-22): sign-in first, then the list — answer to
        # `initialize` 2.53 s, first `whoami` 2.86 s; sign-in beside the
        # building of the list — 0.85 s and 2.35 s; sign-in started only once
        # the list was built — 0.71 to 1.00 s and 2.51 to 2.79 s (no sooner
        # an answer than beside it, and a later first call).
        state.start()
        mcp = build_mcp(state)
    else:
        _with_the_project(state)
        mcp = build_mcp(state)
    quiet_stderr.quiet_the_library()     # after the library set its own logging up
    # No host keeps this program's stderr: an end by an exception leaves a
    # record a later session can read (~/.co-scientist/mcp-last-exit.txt).
    from . import last_exit
    last_exit.watched(mcp.run)


if __name__ == "__main__":
    main()
