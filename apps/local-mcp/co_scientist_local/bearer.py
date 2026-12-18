"""The one place a credential is put on an outgoing request.

Every call that carries a token — this account's ID token to the store and to
our functions, the user's OpenAI key, a YouTube access token — builds its
request with `request(url, token=…)`. Two things then hold without a caller
having to remember them:

- **The token goes only to a host this package signs in to.** Any other
  address is refused before a request exists, so an address that arrived as
  data (a field in a reply, a stored document) cannot be handed a token by a
  call site that trusted it.
- **A redirect does not take the token along.** `urllib` copies a request's
  ordinary headers onto the request it makes for a redirect, to whatever host
  the reply named (measured 2026-12-18 on Python 3.11 between two loopback
  servers; `tests/test_bearer.py` keeps the measurement). The header is set
  here as one `urllib` sends on the first request only.

  That is first-hop only, the same host included. None of the services below
  answers a signed call with a redirect; if one starts to, the second request
  arrives unsigned and the call fails with that service's own 401.

Before this the header was written by hand in eighteen places, and what kept
the token at home was that each of those addresses happened to be a constant.
`tests/test_bearer.py` fails when a file other than this one writes it.

The form — one function that holds the credential and checks the destination
— is the one `huggingface/diffusers.js` uses for its Hub token
(`createBearerFetch`, Apache-2.0); read 2026-12-18, no code taken.
"""
from __future__ import annotations

import os
import urllib.parse
import urllib.request

from .constants import DEFAULT_EXCHANGE_URL_TEMPLATE, DEFAULT_FIREBASE_PROJECT_ID

# What each is for. A host is added here when a call that signs in to it is
# added, not before.
_HOSTS = {
    "firebasestorage.googleapis.com": "the project's files",
    "firestore.googleapis.com": "a shared paper, read with its own token",
    "www.googleapis.com": "the YouTube Data API",
    "api.openai.com": "image generation with the user's own key",
}

_LOOPBACK = {"127.0.0.1", "localhost", "::1"}

# Origins the operator named in configuration: (scheme, host, port).
_trusted: set[tuple[str, str, int]] = set()


class NotOurHost(RuntimeError):
    """A credential was about to be sent to an address this package does not
    sign in to. Nothing was sent."""


def _functions_host() -> str:
    """The host of this service's own functions, for the Firebase project in
    use — a fork that sets FIREBASE_PROJECT_ID gets its own, and not ours."""
    project = os.environ.get("FIREBASE_PROJECT_ID", DEFAULT_FIREBASE_PROJECT_ID)
    return urllib.parse.urlsplit(
        DEFAULT_EXCHANGE_URL_TEMPLATE.format(project_id=project)).hostname or ""


def _origin(url: str) -> tuple[str, str, int] | None:
    """(scheme, host, port) of an http(s) address, or None when it is not one."""
    try:
        parts = urllib.parse.urlsplit(str(url or ""))
        host = (parts.hostname or "").lower()
        port = parts.port
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https") or not host:
        return None
    return scheme, host, port or (443 if scheme == "https" else 80)


def trust_endpoint(url: str) -> None:
    """Accept the origin of an address the OPERATOR set — an environment
    variable or the config file naming where this install's functions live.
    Never call it with an address that came from a reply or a stored record:
    that is the case the list exists to refuse.

    https to any host; plain http only to this machine (an emulator).
    """
    origin = _origin(url)
    if origin is None:
        raise ValueError("not an http(s) address, so it cannot be trusted with a token")
    scheme, host, _ = origin
    if scheme == "http" and host not in _LOOPBACK:
        raise ValueError(
            f"{host} was given without https: a token is sent in the clear "
            "only to this machine")
    _trusted.add(origin)


def _shown(url: str) -> str:
    """An address as an error may print it: its origin, never its path or
    query — those can carry an upload id or a record's name."""
    origin = _origin(url)
    if origin is None:
        return "an address that is not http(s)"
    scheme, host, port = origin
    default = 443 if scheme == "https" else 80
    return f"{scheme}://{host}" + ("" if port == default else f":{port}")


def _check(url: str) -> None:
    origin = _origin(url)
    if origin is not None:
        if origin in _trusted:
            return
        scheme, host, port = origin
        if scheme == "https" and port == 443 and (
                host in _HOSTS or host == _functions_host()):
            return
    accepted = sorted([*_HOSTS, _functions_host()])
    raise NotOurHost(
        f"refusing to send a credential to {_shown(url)}. This package signs in "
        f"only over https to: {', '.join(accepted)} — and to an address set in "
        "configuration (CO_SCIENTIST_EXCHANGE_URL, CO_SCIENTIST_GENERATE_IMAGE_URL). "
        "Nothing was sent.")


def request(
    url: str,
    *,
    token: str,
    data=None,
    method: str | None = None,
    headers: dict | None = None,
) -> urllib.request.Request:
    """A request to `url` that carries `token` as its bearer credential.

    Raises NotOurHost when `url` is not one of ours, ValueError when there is
    no token (an unsigned request is never what a caller here meant) or when
    `headers` tries to carry the credential itself.
    """
    if not token:
        raise ValueError("no token to sign the request with")
    headers = dict(headers or {})
    if any(str(name).lower() == "authorization" for name in headers):
        raise ValueError("the credential is passed as token=, not in headers")
    _check(url)
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    # First request only: urllib builds a redirect's request from `headers`,
    # and this one is not among them.
    req.add_unredirected_header("Authorization", f"Bearer {token}")
    return req
