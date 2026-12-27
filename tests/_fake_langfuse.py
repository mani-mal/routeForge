"""A small in-memory stand-in for the Langfuse organization API (B15(c)).

Served through `httpx.MockTransport`, so no test opens a socket. It models the
parts RouteForge uses -- list org projects, create a project, mint a project
API key -- plus the failure modes that matter: an OSS install without the
Enterprise licence (403 on every org endpoint), a wrong key (401), an older
3.x without the list endpoint (404), a key mint that fails, and the unique
project-name check.
"""
from __future__ import annotations

import base64
import itertools
import json

import httpx

ORG_PK = "pk-lf-org-fake"
ORG_SK = "sk-lf-org-fake-0123456789"


class FakeLangfuse:
    def __init__(self, *, licensed: bool = True, has_list_endpoint: bool = True,
                 fail_key_mint: bool = False, org_pk: str = ORG_PK,
                 org_sk: str = ORG_SK) -> None:
        self.licensed = licensed
        self.has_list_endpoint = has_list_endpoint
        self.fail_key_mint = fail_key_mint
        self.org_pk, self.org_sk = org_pk, org_sk
        self.projects: dict[str, dict] = {}
        self.keys: dict[str, list[dict]] = {}
        self.requests: list[httpx.Request] = []
        self._ids = itertools.count(1)
        # Awaited after a successful key mint, before the response returns:
        # lets a test commit a competing write "while Langfuse is answering".
        self.on_key_mint = None

    # -- seeding -------------------------------------------------------------
    def add_project(self, name: str, metadata: dict | None = None) -> str:
        pid = f"proj-{next(self._ids)}"
        self.projects[pid] = {"id": pid, "name": name, "metadata": metadata or {},
                              "createdAt": "2026-12-27T00:00:00Z",
                              "updatedAt": "2026-12-27T00:00:00Z"}
        return pid

    # -- transport -----------------------------------------------------------
    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self.ahandle))

    async def ahandle(self, req: httpx.Request) -> httpx.Response:
        resp = self.handle(req)
        if (self.on_key_mint is not None and req.url.path.endswith("/apiKeys")
                and resp.status_code == 201):
            await self.on_key_mint()
        return resp

    def _authorised(self, req: httpx.Request) -> bool:
        auth = req.headers.get("authorization", "")
        if not auth.startswith("Basic "):
            return False
        return base64.b64decode(auth.split()[1]).decode() == f"{self.org_pk}:{self.org_sk}"

    def handle(self, req: httpx.Request) -> httpx.Response:
        self.requests.append(req)
        if not self._authorised(req):
            return httpx.Response(401, json={"message": "Invalid credentials"})
        if not self.licensed:
            return httpx.Response(403, json={"message": "Enterprise license required"})
        path, method = req.url.path, req.method
        if path == "/api/public/organizations/projects" and method == "GET":
            if not self.has_list_endpoint:
                return httpx.Response(404)
            return httpx.Response(200, json={"projects": list(self.projects.values())})
        if path == "/api/public/projects" and method == "POST":
            body = json.loads(req.content)
            if "retention" not in body:
                return httpx.Response(400, json={"message": "retention required"})
            if any(p["name"] == body["name"] for p in self.projects.values()):
                return httpx.Response(409, json={"message": "name exists"})
            pid = self.add_project(body["name"], body.get("metadata"))
            return httpx.Response(201, json={**self.projects[pid],
                                             "organization": {"id": "org-1"}})
        if (path.startswith("/api/public/projects/") and path.endswith("/apiKeys")
                and method == "POST"):
            pid = path.split("/")[4]
            if pid not in self.projects:
                return httpx.Response(404)
            if self.fail_key_mint:
                return httpx.Response(500)
            n = next(self._ids)
            key = {"id": f"key-{n}", "publicKey": f"pk-lf-app-{n}",
                   "secretKey": f"sk-lf-app-secret-{n:04d}-abcdef",
                   "displaySecretKey": "sk-lf-...cdef",
                   "note": json.loads(req.content or b"{}").get("note"),
                   "createdAt": "2026-12-27T00:00:00Z"}
            self.keys.setdefault(pid, []).append(key)
            return httpx.Response(201, json=key)
        return httpx.Response(404)

    # -- assertions ----------------------------------------------------------
    def calls(self) -> list[tuple[str, str]]:
        return [(r.method, r.url.path) for r in self.requests]

    def all_secrets(self) -> list[str]:
        return [k["secretKey"] for ks in self.keys.values() for k in ks]
