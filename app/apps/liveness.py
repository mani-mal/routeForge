"""B156: periodic, observational liveness check of onboarded on-prem models.

The onboarding probe (`app/apps/probe.py::probe_endpoint`) runs only when a
model is onboarded or edited, so a model whose server disappears later keeps
its stored `probe_status: healthy` until the next edit. This module answers a
narrower question on a timer -- "does the endpoint still answer?" -- so an
operator can see a dead endpoint without sending a request.

**Observational only.** Nothing here writes the database, `enabled`,
`probe_status`/`probe_error`, the circuit breaker, `has_healthy_onprem`,
candidate filtering or scoring. The state is in memory, per replica, and is
read only by `GET /admin/infra/models`, `/health` (a count) and `/metrics`
(counts by state).

**Never inference.** Each check is `GET {endpoint}/models` -- the request the
onboarding probe sends -- with the model's key resolved exactly as
`probe_endpoint` resolves it (stored key, else the value of `api_key_env` when
set, else no Authorization header). A guard row with the
`nemoguard_jailbreak_detect` protocol falls back to
`GET .../v1/health/ready` on a 404, as the onboarding probe does. Only GETs
are ever sent.

**Bounded error kinds.** A failure is recorded as one of `ERROR_KINDS`, never
as an exception string (which can carry a URL with credentials in it).

YAML cloud-pool models are out of scope: only onboarded rows are checked.
"""
from __future__ import annotations

import asyncio
import logging
import os
import random
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Iterable

import httpx

from app.obs import metrics

_log = logging.getLogger("serving.routing")

STATES: tuple[str, ...] = ("up", "down", "unknown")

#: The closed set of failure kinds. `model_not_served` = the endpoint answered
#: but its `/models` list no longer names the slug (the model was unloaded or
#: renamed); `bad_response` = a 2xx whose body is not an OpenAI model list.
ERROR_KINDS: tuple[str, ...] = (
    "timeout", "connect", "http_4xx", "http_5xx", "auth", "bad_response",
    "model_not_served",
)


@dataclass
class LivenessEntry:
    """One model's liveness as THIS replica last saw it."""
    state: str = "unknown"
    last_ok_at: datetime | None = None
    last_checked_at: datetime | None = None
    consecutive_failures: int = 0
    last_error_kind: str | None = None

    def as_dict(self) -> dict:
        return {"state": self.state,
                "last_ok_at": _iso(self.last_ok_at),
                "last_checked_at": _iso(self.last_checked_at),
                "consecutive_failures": self.consecutive_failures,
                "last_error_kind": self.last_error_kind}


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt is not None else None


@dataclass(frozen=True)
class LivenessTarget:
    """What one check needs. Built from a registry row; `api_key` is never
    logged or stored in the state."""
    slug: str
    endpoint: str
    api_key: str | None = None
    guard_protocol: str | None = None

    def __repr__(self) -> str:   # never show the key
        return f"LivenessTarget(slug={self.slug!r})"


def target_from_row(row) -> LivenessTarget:
    """A registry `_OnboardedRow` -> a target, resolving the key exactly as
    `probe_endpoint` does: a stored key wins, else the value of
    `api_key_env` when it is set and non-empty, else no key."""
    key: str | None = None
    stored = getattr(row, "stored_key", None)
    if stored is not None:
        key = stored.get_secret_value()
    elif row.api_key_env and os.environ.get(row.api_key_env):
        key = os.environ[row.api_key_env]
    protocol = row.guard_protocol if getattr(row, "role", "chat") == "guard" else None
    return LivenessTarget(slug=row.slug, endpoint=row.endpoint, api_key=key,
                          guard_protocol=protocol)


def _kind_for_status(code: int) -> str:
    if code in (401, 403):
        return "auth"
    if code >= 500:
        return "http_5xx"
    if code >= 400:
        return "http_4xx"
    return "bad_response"   # 1xx/3xx: redirects are not followed


async def check_one(client: httpx.AsyncClient, target: LivenessTarget) -> str | None:
    """One liveness check. Returns None when the endpoint is up, else one of
    `ERROR_KINDS`. Never raises; sends GET requests only."""
    headers = {"Authorization": f"Bearer {target.api_key}"} if target.api_key else {}
    base = target.endpoint.rstrip("/")
    try:
        resp = await client.get(base + "/models", headers=headers)
        if (resp.status_code == 404
                and target.guard_protocol == "nemoguard_jailbreak_detect"):
            ready = (f"{base}/health/ready" if base.endswith("/v1")
                     else f"{base}/v1/health/ready")
            resp = await client.get(ready, headers=headers)
            if 200 <= resp.status_code < 300:
                return None
            return _kind_for_status(resp.status_code)
        if not 200 <= resp.status_code < 300:
            return _kind_for_status(resp.status_code)
        try:
            entries = resp.json().get("data")
        except Exception:
            return "bad_response"
        if not isinstance(entries, list):
            return "bad_response"
        ids = {e.get("id") for e in entries if isinstance(e, dict)}
        return None if target.slug in ids else "model_not_served"
    except httpx.TimeoutException:
        return "timeout"
    except httpx.TransportError:
        return "connect"
    except Exception:
        return "bad_response"


class LivenessTracker:
    """slug -> `LivenessEntry`, in memory, per replica. Only the checker
    writes it; readers get copies."""

    def __init__(self) -> None:
        self._entries: dict[str, LivenessEntry] = {}

    def get(self, slug: str) -> LivenessEntry | None:
        e = self._entries.get(slug)
        return LivenessEntry(**vars(e)) if e is not None else None

    def snapshot(self) -> dict[str, LivenessEntry]:
        return {s: LivenessEntry(**vars(e)) for s, e in self._entries.items()}

    def count(self, state: str) -> int:
        return sum(1 for e in self._entries.values() if e.state == state)

    def counts(self) -> dict[str, int]:
        return {s: self.count(s) for s in STATES}

    def retain(self, slugs: Iterable[str]) -> None:
        """Forget every slug not in `slugs` (removed or disabled models), so
        a stale `down` never outlives the row."""
        keep = set(slugs)
        for slug in list(self._entries):
            if slug not in keep:
                del self._entries[slug]

    def record(self, slug: str, error_kind: str | None,
               now: datetime | None = None) -> None:
        if error_kind is not None and error_kind not in ERROR_KINDS:
            error_kind = "bad_response"   # never a free-text value
        now = now or datetime.now(timezone.utc)
        e = self._entries.setdefault(slug, LivenessEntry())
        before = e.state
        e.last_checked_at = now
        if error_kind is None:
            e.state, e.last_ok_at = "up", now
            e.consecutive_failures, e.last_error_kind = 0, None
        else:
            e.state = "down"
            e.consecutive_failures += 1
            e.last_error_kind = error_kind
        if before != e.state and not (before == "unknown" and e.state == "up"):
            # Slug and the bounded kind only -- never an exception string.
            _log.warning("model liveness changed slug=%s %s->%s error_kind=%s",
                         slug, before, e.state, e.last_error_kind)


class LivenessChecker:
    """Runs a sweep over the registry's enabled onboarded rows every
    `interval_s` (plus up to 10% jitter), at most `max_concurrency` checks at
    once, each bounded by `timeout_s`."""

    def __init__(self, registry, tracker: LivenessTracker, *,
                 interval_s: float = 300.0, timeout_s: float = 5.0,
                 max_concurrency: int = 4,
                 transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._registry = registry
        self.tracker = tracker
        self._interval_s = float(interval_s)
        self._timeout_s = float(timeout_s)
        self._max_concurrency = max(1, int(max_concurrency))
        self._transport = transport
        self._stop = asyncio.Event()
        self._task: asyncio.Task | None = None

    def targets(self) -> list[LivenessTarget]:
        return [target_from_row(r) for r in self._registry.enabled_onboarded_rows()]

    async def sweep(self) -> None:
        """One pass. Never raises."""
        try:
            targets = self.targets()
            self.tracker.retain(t.slug for t in targets)
            if targets:
                sem = asyncio.Semaphore(self._max_concurrency)
                async with httpx.AsyncClient(timeout=self._timeout_s,
                                             transport=self._transport,
                                             follow_redirects=False) as client:
                    async def _one(t: LivenessTarget) -> None:
                        async with sem:
                            kind = await check_one(client, t)
                        self.tracker.record(t.slug, kind)
                    await asyncio.gather(*(_one(t) for t in targets))
            metrics.set_model_liveness(self.tracker.counts())
        except Exception as exc:
            _log.warning("model liveness sweep failed (%s)", type(exc).__name__)

    def _delay(self) -> float:
        return self._interval_s + random.uniform(0, self._interval_s * 0.1)

    async def _loop(self) -> None:
        # First sweep after a short jitter, so a fresh replica does not report
        # `unknown` for a whole interval, and replicas booted together spread out.
        first = random.uniform(0, min(self._interval_s, 30.0) * 0.1)
        delay = first
        while not self._stop.is_set():
            try:
                await asyncio.wait_for(self._stop.wait(), delay)
            except asyncio.TimeoutError:
                pass
            if self._stop.is_set():
                break
            started = time.monotonic()
            await self.sweep()
            _log.debug("model liveness sweep took %.2fs", time.monotonic() - started)
            delay = self._delay()

    def start(self) -> None:
        self._stop.clear()
        self._task = asyncio.get_running_loop().create_task(self._loop())

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    async def stop(self) -> None:
        """Ask the loop to stop; cancel on timeout. Never raises. It only
        reads and keeps state in memory, so cancelling loses nothing."""
        self._stop.set()
        task, self._task = self._task, None
        if task is None:
            return
        try:
            await asyncio.wait_for(task, timeout=self._timeout_s + 5)
        except (Exception, asyncio.CancelledError):
            task.cancel()
