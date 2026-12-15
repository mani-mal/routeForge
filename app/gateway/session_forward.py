"""B140: build the per-call session-affinity parameters for an on-prem backend.

RouteForge never picks replicas. It only forwards the CLIENT-supplied session id
(`x-routeforge-session`, sanitized in routes.py) as HTTP headers so the
operator's serving router can keep a session on one replica. Never sent to a
cloud provider, never on a content-guard call."""
from __future__ import annotations


def session_forward_params(pcfg, provider: str, session: str | None,
                           ) -> tuple[dict[str, str], str | None]:
    """(extra_headers, user) for one call; ({}, None) when nothing is forwarded."""
    if not session or provider != "onprem" or pcfg is None:
        return {}, None
    headers = {name: session for name in pcfg.session_headers}
    return headers, (session if pcfg.session_user_field else None)
