"""B140: build the per-call session-affinity parameters for an on-prem backend.

RouteForge never picks replicas. It only forwards an application-scoped opaque session key (derived from the client's x-routeforge-session)
as HTTP headers so the
operator's serving router can keep a session on one replica. Never sent to a
cloud provider, never on a content-guard call."""
from __future__ import annotations

import hashlib


def session_forward_params(pcfg, provider: str, session: str | None,
                           ) -> tuple[dict[str, str], str | None]:
    """(extra_headers, user) for one call; ({}, None) when nothing is forwarded."""
    if not session or provider != "onprem" or pcfg is None:
        return {}, None
    headers = {name: session for name in pcfg.session_headers}
    return headers, (session if pcfg.session_user_field else None)


def session_affinity_key(application_id: str, session: str) -> str:
    """Application-scoped opaque routing key: stable across requests, processes
    and replicas (plain SHA-256, no per-replica secret) so affinity survives
    across API pods, yet two applications sending the same session value never
    share a key and the backend never sees the raw client id."""
    return hashlib.sha256(f"{application_id}\0{session}".encode()).hexdigest()[:32]
