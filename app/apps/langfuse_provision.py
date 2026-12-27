"""Per-application Langfuse provisioning + secret encryption (Phase 5, B15(c)).

An admin can ask RouteForge (via Langfuse's organization-scoped API) to create a
dedicated *project* and project API key for an application, so each
application owner sees only their own traces. The project secret key is
encrypted at rest with the same ENCRYPTION_KEY the Langfuse stack already uses.

Provisioning is opt-in (`observability.langfuse.provision_projects`, and
`provision_on_create` for app creation) and never fatal: if it fails, nothing
is stored and the app keeps exporting to the shared project, where capture is
never raw (`resolve_capture_io` fails `full` closed to `redacted`).
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass

from app.apps.secret_box import fernet

log = logging.getLogger("serving.obs")


# --- secret encryption ------------------------------------------------------

def _fernet():
    """Fernet built from ENCRYPTION_KEY (shared helper in
    `app/apps/secret_box.py`). Returns None if unset -- callers here then store
    the Langfuse secret unencrypted (dev). Onboarded endpoint keys do not get
    that fallback (see `secret_box.encrypt_required`)."""
    return fernet()


def encrypt_secret(plaintext: str) -> bytes:
    f = _fernet()
    return f.encrypt(plaintext.encode()) if f else plaintext.encode()


def decrypt_secret(blob: bytes) -> str:
    f = _fernet()
    if f is None:
        return bytes(blob).decode()
    try:
        return f.decrypt(bytes(blob)).decode()
    except Exception:
        # Stored without encryption (ENCRYPTION_KEY was absent at write time).
        return bytes(blob).decode()


def needs_encryption(blob: bytes | None) -> bool:
    """True when `blob` is a secret stored in cleartext although encryption is
    now configured -- written by an image that predates `cryptography`, or
    while ENCRYPTION_KEY was unset. A Fernet token always starts with
    `gAAAAA`; one that fails to decrypt (key changed) is left alone rather than
    wrapped a second time."""
    f = _fernet()
    if f is None or not blob:
        return False
    raw = bytes(blob)
    if raw.startswith(b"gAAAAA"):
        return False
    try:
        raw.decode()
    except UnicodeDecodeError:
        return False
    return True


async def encrypt_plaintext_secrets(session) -> int:
    """Encrypt, in place, every application's Langfuse secret still stored in
    cleartext. Idempotent; returns how many rows it changed. The values are
    never logged. Rotating the key in Langfuse is still the owner's call: the
    cleartext copy may survive in earlier database backups."""
    from sqlalchemy import select

    from app.apps.models import Application

    changed = 0
    rows = (await session.execute(
        select(Application).where(Application.langfuse_secret_key_enc.is_not(None))
    )).scalars().all()
    if rows and _fernet() is None:
        log.warning("ENCRYPTION_KEY is unset: %d app Langfuse secret(s) are stored "
                    "in cleartext; set ENCRYPTION_KEY to encrypt them on next boot",
                    len(rows))
        return 0
    for app in rows:
        if needs_encryption(app.langfuse_secret_key_enc):
            app.langfuse_secret_key_enc = encrypt_secret(
                bytes(app.langfuse_secret_key_enc).decode())
            changed += 1
    if changed:
        log.warning("encrypted %d Langfuse secret(s) that were stored in cleartext; "
                    "rotate them in Langfuse if older backups exist", changed)
    return changed


# --- the per-app Langfuse identity ------------------------------------------

@dataclass(frozen=True)
class AppLangfuse:
    project_id: str
    public_key: str
    secret_key: str
    host: str


def load_app_langfuse(app) -> AppLangfuse | None:
    """Build an AppLangfuse from a stored Application row, or None if it has no
    provisioned project. Host prefers the per-app `langfuse_host` (for an
    air-gapped operator pointing an app at its own Langfuse instance), falling
    back to the env-global LANGFUSE_HOST (the OTLP ingestion host)."""
    if not (app.langfuse_project_id and app.langfuse_public_key
            and app.langfuse_secret_key_enc):
        return None
    host = getattr(app, "langfuse_host", None) or os.environ.get("LANGFUSE_HOST", "")
    if not host:
        return None
    return AppLangfuse(
        project_id=app.langfuse_project_id,
        public_key=app.langfuse_public_key,
        secret_key=decrypt_secret(app.langfuse_secret_key_enc),
        host=host,
    )


# --- provisioning against the Langfuse org API (B15(c)) ----------------------
#
# Langfuse's Organization Management API (an Enterprise-Edition feature on
# self-hosted Langfuse) lets an organization-scoped key create a project and
# mint that project's API keys:
#   GET  /api/public/organizations/projects
#   POST /api/public/projects                      {name, metadata, retention}
#   POST /api/public/projects/{id}/apiKeys         {note}
# https://langfuse.com/docs/administration/scim-and-org-api
#
# Nothing here is ever deleted in Langfuse: a project holds an app's traces.
# Every error message is built from status codes and ids only -- never a key.

MAX_BODY_BYTES = 4 * 1024 * 1024
_TOTAL_TIMEOUT_S = 30.0
PROJECT_NAME_MIN = 3     # Langfuse projectNameSchema: 3-60 characters
_PROJECT_NAME_MAX = 60
_META_APP = "routeforge_app"
_META_CREATED = "routeforge_app_created_at"


class ProvisionError(Exception):
    """Provisioning failed. The message is content-free and safe to return."""


@dataclass(frozen=True)
class Provisioned:
    creds: AppLangfuse
    key_id: str | None
    reused_project: bool


def project_name_for(app_id: str) -> str:
    """The Langfuse project name: the app id (a content-free slug; the app's
    free-text display name is never sent). Long ids are shortened
    deterministically so a retry computes the same name."""
    if len(app_id) <= _PROJECT_NAME_MAX:
        return app_id
    import hashlib
    digest = hashlib.sha256(app_id.encode()).hexdigest()[:8]
    return f"{app_id[:51]}-{digest}"


def created_at_tag(value) -> str:
    """`applications.created_at` as UTC seconds, the same on SQLite (naive) and
    Postgres (aware). Tagged on the project so a later app that reuses this id
    is never attached to the earlier app's project."""
    import datetime as dt
    if value.tzinfo is not None:
        value = value.astimezone(dt.timezone.utc).replace(tzinfo=None)
    return value.replace(microsecond=0).isoformat()


def provision_http_client():
    """Outbound client for the org API. A seam so tests never touch the network.
    Per-phase timeouts plus a total deadline in `provision`; no redirects, so
    the org key is never replayed to another host."""
    import httpx
    return httpx.AsyncClient(timeout=httpx.Timeout(10.0, connect=5.0),
                             follow_redirects=False)


def _unexpected(what: str) -> ProvisionError:
    return ProvisionError(f"Langfuse returned an unexpected response ({what})")


def _as_object(body, what: str) -> dict:
    """A 2xx body must be a JSON object; anything else is Langfuse's fault."""
    if not isinstance(body, dict):
        raise _unexpected(what)
    return body


class LangfuseProvisioner:
    """Creates (or reuses) one Langfuse project per application and mints a
    project API key for it, with an organization-scoped key pair.

    Built with `from_settings`, which reads the key pair ONLY from the env vars
    that `observability.langfuse.org_public_key_env` / `org_secret_key_env`
    name. The constructor has no env fallback: a missing value means
    unconfigured, and an unconfigured provisioner refuses.
    """

    def __init__(self, host: str | None, org_public: str | None,
                 org_secret: str | None, client=None) -> None:
        self._host = (host or "").rstrip("/")
        self._pub = org_public or None
        self._sec = org_secret or None
        self._client = client  # injectable httpx.AsyncClient (tests)
        self._env_names: tuple[str, str] | None = None

    @classmethod
    def from_settings(cls, lf, client=None) -> "LangfuseProvisioner":
        prov = cls(host=lf.host,
                   org_public=os.environ.get(lf.org_public_key_env),
                   org_secret=os.environ.get(lf.org_secret_key_env),
                   client=client)
        prov._env_names = (lf.org_public_key_env, lf.org_secret_key_env)
        return prov

    def is_configured(self) -> bool:
        return bool(self._host and self._pub and self._sec)

    def missing_env(self) -> list[str]:
        """Names (never values) of the unset org-key env vars."""
        if self._env_names is None:
            return []
        return [name for name, val in zip(self._env_names, (self._pub, self._sec))
                if not val]

    async def provision(self, app_id: str, app_created_at: str) -> Provisioned:
        if not self.is_configured():
            raise ProvisionError("Langfuse project provisioning is not configured "
                                 "(host or organization key missing)")
        if len(app_id) < PROJECT_NAME_MIN:
            raise ProvisionError(f"application id {app_id!r} is too short to name a "
                                 f"Langfuse project ({PROJECT_NAME_MIN}-60 characters)")
        import asyncio
        import httpx
        client = self._client
        close = client is None
        if client is None:
            client = provision_http_client()
        try:
            async with asyncio.timeout(_TOTAL_TIMEOUT_S):
                return await self._provision(client, app_id, app_created_at)
        except ProvisionError:
            raise
        except (httpx.HTTPError, httpx.InvalidURL, OSError, TimeoutError):
            raise ProvisionError(f"Langfuse at {self._host} is not reachable from the "
                                 "RouteForge API process")
        except Exception as exc:  # noqa: BLE001 -- a malformed 2xx body (list, string,
            # entry without an id): report it as Langfuse's fault (502), not ours.
            log.warning("Langfuse returned an unexpected response while provisioning "
                        "app %r (%s)", app_id, type(exc).__name__)
            raise ProvisionError("Langfuse returned an unexpected response")
        finally:
            if close:
                await client.aclose()

    async def _provision(self, client, app_id: str, created: str) -> Provisioned:
        project_id = await self._find_own_project(client, app_id, created)
        reused = project_id is not None
        if project_id is None:
            status, body = await self._call(
                client, "POST", "/api/public/projects", "create the project",
                json={"name": project_name_for(app_id),
                      "metadata": {_META_APP: app_id, _META_CREATED: created},
                      # Required by the API; 0 = no retention policy (non-zero
                      # needs Langfuse's data-retention entitlement).
                      "retention": 0})
            project_id = _as_object(body, "create the project").get("id")
            if not isinstance(project_id, str) or not project_id:
                raise _unexpected("created project has no id")
        status, key = await self._call(
            client, "POST", f"/api/public/projects/{project_id}/apiKeys",
            f"mint an API key for project {project_id}",
            # `note` is a deprecated alias of `name` on current Langfuse, but it
            # is the field every 3.x accepts; `name` is unknown to older 3.x
            # images a floating `:3` pull may still run. Switch when the pin is
            # a fixed version that has `name`.
            json={"note": f"routeforge:{app_id}"})
        key = _as_object(key, "mint an API key")
        pub, sec = key.get("publicKey"), key.get("secretKey")
        if not (isinstance(pub, str) and isinstance(sec, str) and pub and sec):
            raise _unexpected(f"no key pair for project {project_id}")
        log.info("Langfuse project %s %s for app %r (key id %s)", project_id,
                 "reused" if reused else "created", app_id, key.get("id"))
        return Provisioned(
            creds=AppLangfuse(project_id=project_id, public_key=pub,
                              secret_key=sec, host=self._host),
            key_id=key.get("id"), reused_project=reused)

    async def _find_own_project(self, client, app_id: str, created: str) -> str | None:
        """A project an earlier, unfinished run made for THIS app (same id and
        created_at tag). A project tagged with this id but another created_at
        belongs to a deleted app whose id was reused -- refuse it."""
        status, body = await self._call(
            client, "GET", "/api/public/organizations/projects", "list projects",
            allow_missing=True)
        if status == 404:
            # Older 3.x: no list endpoint, so no reuse. Langfuse's own name check
            # is check-then-act, not a unique index, so it does not reliably stop
            # a duplicate; the per-app lock in the admin route does, per replica.
            return None
        projects = _as_object(body, "list projects").get("projects") or []
        if not isinstance(projects, list):
            raise _unexpected("list projects")
        for proj in projects:
            if not isinstance(proj, dict) or not isinstance(proj.get("id"), str):
                raise _unexpected("project entry without an id")
            meta = proj.get("metadata") or {}
            if not isinstance(meta, dict) or meta.get(_META_APP) != app_id:
                continue
            if meta.get(_META_CREATED) == created:
                return proj["id"]
            raise ProvisionError(
                f"Langfuse project {proj['id'][:64]} is tagged for an earlier "
                f"application with id {app_id!r}; attach it by hand or rename it in "
                "Langfuse first")
        return None

    async def _call(self, client, method: str, path: str, what: str, *,
                    json: dict | None = None, allow_missing: bool = False):
        import json as _json
        body = b""
        async with client.stream(method, self._host + path, json=json,
                                 auth=(self._pub, self._sec)) as r:
            status = r.status_code
            async for chunk in r.aiter_bytes():
                body += chunk
                if len(body) > MAX_BODY_BYTES:
                    raise ProvisionError(f"Langfuse returned an oversized body ({what})")
        if allow_missing and status == 404:
            return status, None
        if status == 401:
            raise ProvisionError(f"Langfuse rejected the organization key ({what}, HTTP 401)")
        if status == 403:
            raise ProvisionError(
                f"Langfuse refused to {what} (HTTP 403): this needs an "
                "organization-scoped API key, and on self-hosted Langfuse the "
                "Enterprise Edition licence (LANGFUSE_EE_LICENSE_KEY)")
        if not 200 <= status < 300:
            raise ProvisionError(f"Langfuse could not {what} (HTTP {status})")
        try:
            return status, _json.loads(body) if body else None
        except ValueError:
            raise ProvisionError(f"Langfuse returned an unreadable body ({what})")
