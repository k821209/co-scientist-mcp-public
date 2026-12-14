"""Firestore + Cloud Storage backend.

Two auth modes, same `Backend` interface:

1. **User-token mode** (preferred, multi-user): pass `user_token_provider`,
   a callable that returns a valid Firebase ID token.
     - Firestore: google.cloud.firestore.Client with OAuth2 user creds.
       Firestore's API endpoint accepts Firebase Auth ID tokens.
     - Storage: **Firebase Storage REST API** (firebasestorage.googleapis.com).
       The GCS API (storage.googleapis.com) does NOT accept Firebase Auth
       tokens, so we go through Firebase's own endpoint which applies
       Storage security rules.

2. **Service-account mode** (developer / smoke / admin): pass `credentials_path`
   or rely on Application Default Credentials. Uses firebase-admin SDK.
   Bypasses security rules.
"""
from __future__ import annotations

import base64
import binascii
import json
import mimetypes
import os

import urllib.error
import urllib.parse
import urllib.request
from typing import Callable

from .base import Backend, NotFound


# ──────────────────────────────────────────────────────────────────────────────
# Firebase Storage REST client (used in user-token mode)
# ──────────────────────────────────────────────────────────────────────────────


class _FirebaseStorageBucket:
    """Bucket-compatible wrapper that talks to firebasestorage.googleapis.com
    with a Firebase Auth ID token; security rules apply.

    Mirrors `google.cloud.storage.Bucket.blob(path).{upload_from_string,
    exists, download_as_bytes, delete}` — the only methods our FirestoreBackend
    uses.
    """

    def __init__(self, bucket_name: str, token_provider: Callable[[], str]) -> None:
        self._bucket = bucket_name
        self._token = token_provider

    def blob(self, path: str) -> "_FirebaseStorageBlob":
        return _FirebaseStorageBlob(self._bucket, path, self._token)


_UPLOAD_HOST = "://firebasestorage.googleapis.com/"


def _close_upload(address: str) -> bool:
    """Cancel an upload by its address. True if the store took the cancel —
    it does for one cancelled before, too (measured 2026-12-14); False for one
    that already has its file. An address that is not the store's is never
    requested."""
    if _UPLOAD_HOST not in str(address) or not str(address).startswith("https://"):
        return False
    req = urllib.request.Request(address, data=b"", method="POST",
                                 headers={"X-Goog-Upload-Command": "cancel"})
    try:
        with urllib.request.urlopen(req, timeout=60) as reply:
            return reply.status == 200
    except urllib.error.HTTPError as e:
        if e.code in (400, 404, 410):
            return False
        # The address is in the URL of this error; say only the status.
        raise RuntimeError(f"Storage would not close an upload (HTTP {e.code}).") from None


class _FirebaseStorageBlob:
    def __init__(self, bucket: str, path: str, token_provider: Callable[[], str]) -> None:
        self._bucket = bucket
        self._path = path
        self._token = token_provider

    def _object_url(self) -> str:
        # Object path is URL-encoded with slashes preserved as %2F
        encoded = urllib.parse.quote(self._path, safe="")
        return f"https://firebasestorage.googleapis.com/v0/b/{self._bucket}/o/{encoded}"

    def upload_from_string(
        self, content: bytes | str,
        content_type: str = "application/octet-stream",
    ) -> None:
        if isinstance(content, str):
            content = content.encode("utf-8")
        encoded = urllib.parse.quote(self._path, safe="")
        url = (
            f"https://firebasestorage.googleapis.com/v0/b/{self._bucket}/o"
            f"?name={encoded}&uploadType=media"
        )
        req = urllib.request.Request(
            url, data=content, method="POST",
            headers={
                "Authorization": f"Bearer {self._token()}",
                "Content-Type": content_type,
            },
        )
        try:
            urllib.request.urlopen(req, timeout=60).read()
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", errors="replace")[:300]
            raise RuntimeError(f"Storage upload failed (HTTP {e.code}): {body}") from e

    def upload_from_filename(
        self, filename: str,
        content_type: str = "application/octet-stream",
    ) -> None:
        """Upload a file from disk, streamed. `upload_from_string` needs the
        whole body in memory, which a video of a few hundred megabytes is not
        asked to be; with a length given, urllib sends an open file in blocks.
        The timeout is per socket operation, not for the whole upload."""
        encoded = urllib.parse.quote(self._path, safe="")
        url = (
            f"https://firebasestorage.googleapis.com/v0/b/{self._bucket}/o"
            f"?name={encoded}&uploadType=media"
        )
        size = os.path.getsize(filename)
        with open(filename, "rb") as handle:
            req = urllib.request.Request(
                url, data=handle, method="POST",
                headers={
                    "Authorization": f"Bearer {self._token()}",
                    "Content-Type": content_type,
                    "Content-Length": str(size),
                },
            )
            try:
                urllib.request.urlopen(req, timeout=120).read()
            except urllib.error.HTTPError as e:
                body = e.read().decode("utf-8", errors="replace")[:300]
                raise RuntimeError(f"Storage upload failed (HTTP {e.code}): {body}") from e

    def open_upload(self, size: int, content_type: str) -> str:
        """Open a resumable upload of exactly `size` bytes to this object and
        return its address. The address is on the storage host, carries an
        upload id and not the token, and is all a client needs to write this
        one object (measured 2026-12-14)."""
        encoded = urllib.parse.quote(self._path, safe="")
        req = urllib.request.Request(
            f"https://firebasestorage.googleapis.com/v0/b/{self._bucket}/o?name={encoded}",
            data=json.dumps({"name": self._path, "contentType": content_type}).encode(),
            method="POST",
            headers={
                "Authorization": f"Bearer {self._token()}",
                "Content-Type": "application/json",
                "X-Goog-Upload-Protocol": "resumable",
                "X-Goog-Upload-Command": "start",
                "X-Goog-Upload-Header-Content-Length": str(size),
                "X-Goog-Upload-Header-Content-Type": content_type,
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=60) as reply:
                address = reply.headers.get("X-Goog-Upload-URL")
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", errors="replace")[:300]
            raise RuntimeError(f"Storage would not open an upload (HTTP {e.code}): {body}") from e
        if not address or _UPLOAD_HOST not in address:
            # Never say what came back: if it is an address, it is a credential.
            raise RuntimeError("Storage opened an upload and gave no address for it.")
        return address

    def info(self) -> dict | None:
        """The store's own size and MD5 of this object, or None if there is
        no object. The MD5 is None when the store reports none."""
        req = urllib.request.Request(
            self._object_url(), method="GET",
            headers={"Authorization": f"Bearer {self._token()}"})
        try:
            with urllib.request.urlopen(req, timeout=60) as reply:
                meta = json.loads(reply.read())
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            body = e.read().decode("utf-8", errors="replace")[:300]
            raise RuntimeError(f"Storage metadata read failed (HTTP {e.code}): {body}") from e
        md5 = meta.get("md5Hash")
        try:
            md5 = base64.b64decode(md5, validate=True).hex() if md5 else None
        except (binascii.Error, ValueError):
            md5 = None
        return {"size": int(meta["size"]), "md5": md5 if md5 and len(md5) == 32 else None}

    def exists(self) -> bool:
        req = urllib.request.Request(
            self._object_url(), method="GET",
            headers={"Authorization": f"Bearer {self._token()}"},
        )
        try:
            urllib.request.urlopen(req, timeout=30).read()
            return True
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return False
            raise

    def download_as_bytes(self) -> bytes:
        url = self._object_url() + "?alt=media"
        req = urllib.request.Request(
            url, method="GET",
            headers={"Authorization": f"Bearer {self._token()}"},
        )
        with urllib.request.urlopen(req, timeout=60) as resp:
            return resp.read()

    def delete(self) -> None:
        req = urllib.request.Request(
            self._object_url(), method="DELETE",
            headers={"Authorization": f"Bearer {self._token()}"},
        )
        try:
            urllib.request.urlopen(req, timeout=30).read()
        except urllib.error.HTTPError as e:
            if e.code != 404:
                raise


# ──────────────────────────────────────────────────────────────────────────────
# OAuth2 user credentials wrapper for Firestore client
# ──────────────────────────────────────────────────────────────────────────────


def _build_user_credentials(token_provider: Callable[[], str]):
    """Wrap a token-fetcher callable as a google.auth.credentials.Credentials.

    The wrapper's `refresh()` re-asks the provider for a fresh token; the
    provider (FirebaseAuthClient.get_id_token) handles expiry caching itself.
    """
    from google.oauth2 import credentials as gauth

    class _ProviderCredentials(gauth.Credentials):
        def __init__(self, provider: Callable[[], str]) -> None:
            super().__init__(token=provider())
            self._provider = provider

        @property
        def expired(self) -> bool:
            # ALWAYS report expired so google-auth calls refresh() before
            # every request. refresh() then asks the provider
            # (FirebaseAuthClient.get_id_token), which is itself cached —
            # it only does a network round-trip when the ID token is
            # actually near expiry, otherwise returns the cached token
            # instantly. So this is cheap per request.
            #
            # The previous value (False) was the bug: google-auth saw the
            # credential as permanently valid, never called refresh(), and
            # the Firestore client kept sending the construction-time token.
            # After ~1h that token expired and every call 401'd until the
            # process restarted.
            return True

        def refresh(self, request) -> None:  # noqa: ARG002
            self.token = self._provider()

    return _ProviderCredentials(token_provider)


# Every Firestore document/collection call is bounded by this (seconds). gRPC has
# no default deadline, so an unbounded call can hang the whole MCP tool — see the
# note on the document methods. Override with CO_SCIENTIST_FIRESTORE_TIMEOUT.
_FS_TIMEOUT = float(os.environ.get("CO_SCIENTIST_FIRESTORE_TIMEOUT", "60"))


# ──────────────────────────────────────────────────────────────────────────────
# FirestoreBackend
# ──────────────────────────────────────────────────────────────────────────────


class _FirestoreWatch:
    """A live `on_snapshot` listener.

    The library reconnects by itself on the errors a long-lived stream meets
    (an expired token among them), and when it gives up it does so SILENTLY:
    the callback simply never fires again. `alive` is therefore something the
    caller must ask, every time, before believing that silence means "nothing
    changed"."""

    def __init__(self, watch) -> None:
        self._watch = watch

    @property
    def alive(self) -> bool:
        try:
            return bool(self._watch.is_active)
        except Exception:  # noqa: BLE001 — a handle we cannot ask is not alive
            return False

    def close(self) -> None:
        try:
            self._watch.unsubscribe()
        except Exception:  # noqa: BLE001
            pass


class FirestoreBackend(Backend):
    def __init__(
        self,
        project_id: str,
        bucket_name: str,
        *,
        credentials_path: str | None = None,
        user_token_provider: Callable[[], str] | None = None,
        app_name: str = "co-scientist-local",
    ) -> None:
        if user_token_provider is not None:
            # --- User-token mode -----------------------------------------
            from google.cloud import firestore as gcf
            creds = _build_user_credentials(user_token_provider)
            self._db = gcf.Client(project=project_id, credentials=creds)
            self._bucket = _FirebaseStorageBucket(bucket_name, user_token_provider)
        else:
            # --- Service-account mode ------------------------------------
            import firebase_admin
            from firebase_admin import credentials as fb_credentials
            from firebase_admin import firestore, storage

            if app_name in firebase_admin._apps:
                app = firebase_admin.get_app(app_name)
            else:
                if credentials_path:
                    cred = fb_credentials.Certificate(credentials_path)
                else:
                    cred = fb_credentials.ApplicationDefault()
                app = firebase_admin.initialize_app(
                    cred,
                    {"projectId": project_id, "storageBucket": bucket_name},
                    name=app_name,
                )
            self._app = app
            self._db = firestore.client(app=app)
            self._bucket = storage.bucket(name=bucket_name, app=app)

    # --- documents -----------------------------------------------------------
    #
    # EVERY Firestore call passes an explicit timeout. Without one the gRPC call
    # can block forever, and a tool that hangs after finishing its real work is
    # worse than one that fails: an export wrote its file and uploaded its blob,
    # then stalled on the metadata write, so the client aborted a SUCCESSFUL
    # export and the natural response (retry) burned another 30 minutes on work
    # already done (feedback cd408408c7bd). A bounded call raises instead, which
    # the caller can see and report.

    def get_doc(self, path: str) -> dict | None:
        snap = self._db.document(path).get(timeout=_FS_TIMEOUT)
        return snap.to_dict() if snap.exists else None

    def set_doc(self, path: str, data: dict) -> None:
        self._db.document(path).set(data, timeout=_FS_TIMEOUT)

    def set_doc_merge(self, path: str, data: dict) -> None:
        self._db.document(path).set(data, merge=True, timeout=_FS_TIMEOUT)

    def update_doc(self, path: str, fields: dict) -> None:
        from google.api_core import exceptions as gax_exc
        try:
            self._db.document(path).update(fields, timeout=_FS_TIMEOUT)
        except gax_exc.NotFound as e:
            raise NotFound(f"doc not found: {path!r}") from e

    def delete_doc(self, path: str) -> bool:
        ref = self._db.document(path)
        snap = ref.get(timeout=_FS_TIMEOUT)
        if not snap.exists:
            return False
        ref.delete(timeout=_FS_TIMEOUT)
        return True

    # Read, compute, then write ON CONDITION that the document is still the
    # version that was read (its `update_time`), or still absent — and take it
    # again from the read when it is not. This is what the web SDK does for a
    # transaction. The server kind (`db.transaction()`) is not available here:
    # with a user's token, BeginTransaction is refused by the security rules
    # ("403 Missing or insufficient permissions", seen 2026-12-01), which a
    # test on the in-memory backend cannot show.
    SWAP_ATTEMPTS = 12

    def swap_doc(self, path: str, change) -> dict | None:
        import random
        import time

        from google.api_core import exceptions as gax_exc
        from google.cloud import firestore as gcf
        from google.cloud.firestore_v1.field_path import FieldPath

        ref = self._db.document(path)
        lost: BaseException | None = None
        for attempt in range(self.SWAP_ATTEMPTS):
            snap = ref.get(timeout=_FS_TIMEOUT)
            old = snap.to_dict() if snap.exists else None
            new = change(old)                # what it raises comes out as it is
            if new is None:
                return None
            try:
                if old is None:
                    ref.create(new, timeout=_FS_TIMEOUT)
                else:
                    # `update` with every field named, and the ones that are
                    # gone deleted, is a replacement that can carry a
                    # precondition; `set` cannot.
                    fields = {FieldPath(k).to_api_repr(): v for k, v in new.items()}
                    fields.update({FieldPath(k).to_api_repr(): gcf.DELETE_FIELD
                                   for k in old if k not in new})
                    ref.update(
                        fields,
                        option=self._db.write_option(last_update_time=snap.update_time),
                        timeout=_FS_TIMEOUT)
                return new
            except (gax_exc.FailedPrecondition, gax_exc.Conflict, gax_exc.NotFound) as exc:
                # Written, created or deleted by someone else since the read.
                lost = exc
                time.sleep(random.uniform(0.02, 0.12) * (attempt + 1))
        raise RuntimeError(
            f"{path} kept changing: it was written by someone else during each "
            f"of {self.SWAP_ATTEMPTS} attempts, and nothing was written here."
        ) from lost

    def list_collection(self, path: str) -> list[tuple[str, dict]]:
        col = self._db.collection(path)
        out: list[tuple[str, dict]] = []
        for snap in col.stream(timeout=_FS_TIMEOUT):
            out.append((snap.id, snap.to_dict() or {}))
        out.sort(key=lambda kv: kv[0])
        return out

    def watch_collection(self, path: str, on_change) -> "_FirestoreWatch":
        def on_snapshot(_docs, changes, _read_time):
            on_change([(change.type.name, change.document.id,
                        change.document.to_dict() or {}) for change in changes])

        return _FirestoreWatch(self._db.collection(path).on_snapshot(on_snapshot))

    def query_collection(self, path: str, field: str, value,
                         op: str = "==") -> list[tuple[str, dict]]:
        from google.cloud.firestore_v1.base_query import FieldFilter
        if op not in ("==", ">", ">="):
            raise ValueError(f"unsupported operator: {op!r}")
        col = self._db.collection(path).where(filter=FieldFilter(field, op, value))
        out = [(snap.id, snap.to_dict() or {}) for snap in col.stream(timeout=_FS_TIMEOUT)]
        out.sort(key=lambda kv: kv[0])
        return out

    # --- blobs ---------------------------------------------------------------

    def put_blob(self, path: str, content: bytes | str) -> None:
        blob = self._bucket.blob(path)
        if isinstance(content, str):
            blob.upload_from_string(content, content_type="text/markdown")
        else:
            # Name the type from the extension. Without it every upload is
            # application/octet-stream, which a browser downloads rather than
            # opens — wrong for an .html export meant to be read in place, and
            # not right for a .pdf either.
            ctype, _ = mimetypes.guess_type(path)
            blob.upload_from_string(content, content_type=ctype or "application/octet-stream")

    def put_blob_file(self, path: str, local_path: str, content_type: str | None = None) -> None:
        ctype = content_type or mimetypes.guess_type(path)[0] or "application/octet-stream"
        self._bucket.blob(path).upload_from_filename(local_path, content_type=ctype)

    def get_blob(self, path: str) -> bytes | None:
        blob = self._bucket.blob(path)
        if not blob.exists():
            return None
        return blob.download_as_bytes()

    def delete_blob(self, path: str) -> bool:
        blob = self._bucket.blob(path)
        if not blob.exists():
            return False
        blob.delete()
        return True

    # --- a blob sent by somebody else ----------------------------------------
    #
    # Only where storage is reached with the project's own token (an API-key
    # session, the hosted connector). With a service account the store has a
    # different upload protocol, and nothing here asks for it.

    def _sent_blob(self, path: str) -> "_FirebaseStorageBlob":
        if not isinstance(self._bucket, _FirebaseStorageBucket):
            raise NotImplementedError(
                "this store opens no upload address: it is reached with a service "
                "account, and an address is opened only with a project's own token")
        return self._bucket.blob(path)

    def open_upload(self, path: str, size: int, content_type: str | None = None) -> str:
        ctype = content_type or mimetypes.guess_type(path)[0] or "application/octet-stream"
        return self._sent_blob(path).open_upload(int(size), ctype)

    def blob_info(self, path: str) -> dict | None:
        return self._sent_blob(path).info()

    def close_upload(self, address: str) -> bool:
        self._sent_blob("x")  # the same refusal where there is no such address
        return _close_upload(address)
