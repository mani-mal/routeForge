"""B64: RouteForge's token count against the backend's, per endpoint, and the
calibrated admission estimate built from it.

RouteForge sizes a request before it is sent with its own count (`len // 4`,
`app/gateway/backends/base.py::count_tokens`); the backend bills its own
tokenizer's count. Both are on every served `routing_outcomes` row
(`routing_tokens`, `prompt_tokens`). On English prose RouteForge's count runs
~1.5x the backend's, so the per-request budget check refuses requests the cap
would allow.

An app may opt into `cost_estimate_stance: calibrated`. Calibration is per
(application, endpoint), from that application's OWN served rows only, so no
tenant's traffic can move another tenant's estimate. For an (app, endpoint)
with at least `CALIBRATION_MIN_ROWS` served rows of at least
`CALIBRATION_MIN_ROUTING_TOKENS` RouteForge tokens, the estimate is

    ceil(a * rf) + b

where `a` is the LARGEST per-row ratio backend/RouteForge over those rows and
`b` the largest amount any served row (of any size) still exceeds `ceil(a*rf)`
by -- chat-template overhead on tiny prompts. So the estimate is an upper
envelope of every served row seen: it is never below what the backend counted
on any of them (the floor: 1.0x backend-equivalent). `a` is not capped at 1.0:
when the backend counts more than RouteForge, the honest estimate is higher.
`a` is clamped to [`CALIBRATION_MIN_FACTOR`, `CALIBRATION_MAX_FACTOR`] and `b`
to [0, `CALIBRATION_MAX_OVERHEAD`]: the low bound caps how far calibration can
relax an estimate (2x) whatever an app's rows say; the high bounds stop one
pathological row (an image-heavy prompt the text count cannot see) from making
an app's every estimate absurd -- at the cost of under-estimating that kind of
row, which the docs state.
Every other case -- the default `conservative` stance, an endpoint with too
few rows -- is RouteForge's own count, exactly as before.

Pure: no DB, no I/O, no serving import, so the offline outcome report
(`app/eval/outcomes.py`) and the admin endpoint share these numbers.
Content-free: counts only.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Iterable, Mapping

COST_ESTIMATE_STANCES = frozenset({"conservative", "calibrated"})
CALIBRATED = "calibrated"

CALIBRATION_MIN_ROWS = 20
CALIBRATION_MIN_FACTOR = 0.5
CALIBRATION_MAX_FACTOR = 4.0
CALIBRATION_MAX_OVERHEAD = 1024
CALIBRATION_MIN_ROUTING_TOKENS = 256
# What the serving process reads per (app, endpoint) (`store.load_token_count_rows`).
CALIBRATION_MAX_ROWS = 500
CALIBRATION_WINDOW_DAYS = 30
# How often each replica re-reads the rows (app/main.py).
CALIBRATION_REFRESH_S = 300.0


def _ceil(x: float) -> int:
    return math.ceil(x - 1e-9)


@dataclass(frozen=True)
class EndpointCalibration:
    a: float
    b: int
    n: int

    def estimate(self, routing_tokens: int) -> int:
        return _ceil(self.a * routing_tokens) + self.b


def fit_endpoint(rows: Iterable[tuple[int, int]]) -> EndpointCalibration | None:
    """`rows` = (routing_tokens, backend prompt_tokens) of one endpoint's
    served rows, both > 0. None when too few rows qualify."""
    rows = [(int(rf), int(be)) for rf, be in rows if rf and be and rf > 0 and be > 0]
    big = [(rf, be) for rf, be in rows if rf >= CALIBRATION_MIN_ROUTING_TOKENS]
    if len(big) < CALIBRATION_MIN_ROWS:
        return None
    a = min(CALIBRATION_MAX_FACTOR,
            max(CALIBRATION_MIN_FACTOR, max(be / rf for rf, be in big)))
    b = min(CALIBRATION_MAX_OVERHEAD,
            max(0, max(be - _ceil(a * rf) for rf, be in rows)))
    return EndpointCalibration(a=a, b=b, n=len(big))


def _qualifies(r: Mapping) -> bool:
    if r.get("status") != "ok" or r.get("cache_hit") is True:
        return False
    chosen, rf, be = r.get("chosen"), r.get("routing_tokens"), r.get("prompt_tokens")
    return (isinstance(chosen, str) and bool(chosen)
            and all(isinstance(v, int) and not isinstance(v, bool) and v > 0
                    for v in (rf, be)))


def served_pairs(records: Iterable[Mapping]) -> dict[str, list[tuple[int, int]]]:
    """Per `chosen` endpoint (all apps pooled -- the admin's aggregate view),
    the (routing_tokens, prompt_tokens) pairs of served (`ok`), non-cache-hit
    rows that carry both counts."""
    out: dict[str, list[tuple[int, int]]] = {}
    for r in records:
        if _qualifies(r):
            out.setdefault(r["chosen"], []).append((r["routing_tokens"], r["prompt_tokens"]))
    return out


def served_pairs_by_app(records: Iterable[Mapping]
                        ) -> dict[tuple[str, str], list[tuple[int, int]]]:
    """The same pairs keyed by (application_id, endpoint): what serving
    calibrates from."""
    out: dict[tuple[str, str], list[tuple[int, int]]] = {}
    for r in records:
        app = r.get("application_id")
        if _qualifies(r) and isinstance(app, str) and app:
            out.setdefault((app, r["chosen"]), []).append(
                (r["routing_tokens"], r["prompt_tokens"]))
    return out


def _endpoint_report(pairs: list[tuple[int, int]]) -> dict:
    cal = fit_endpoint(pairs)
    big = [(rf, be) for rf, be in pairs if rf >= CALIBRATION_MIN_ROUTING_TOKENS]
    rf_sum = sum(rf for rf, _ in pairs)
    be_sum = sum(be for _, be in pairs)
    return {
        "rows": len(pairs),
        "calibration_rows": len(big),
        "routing_tokens": rf_sum,
        "prompt_tokens": be_sum,
        "ratio": be_sum / rf_sum if rf_sum else None,
        "max_ratio": max((be / rf for rf, be in big), default=None),
        "factor": cal.a if cal else None,
        "overhead_tokens": cal.b if cal else None,
        "calibrated": cal is not None,
    }


def ratio_report(records: Iterable[Mapping]) -> dict[str, dict]:
    """Per endpoint, all apps pooled: how RouteForge's count compares with the
    backend's. `ratio` = sum(backend) / sum(RF). `calibrated`/`factor` say what
    a fit over the pooled rows would be -- descriptive only: serving fits per
    (app, endpoint), see `app_ratio_report`."""
    return {slug: _endpoint_report(pairs)
            for slug, pairs in sorted(served_pairs(records).items())}


def app_ratio_report(records: Iterable[Mapping]) -> dict[str, dict[str, dict]]:
    """Per application, per endpoint: the numbers serving actually uses."""
    out: dict[str, dict[str, dict]] = {}
    for (app, slug), pairs in sorted(served_pairs_by_app(records).items()):
        out.setdefault(app, {})[slug] = _endpoint_report(pairs)
    return out


Key = tuple[str, str]   # (application_id, endpoint slug)


class CostCalibration:
    """The serving process's snapshot: (app, slug) -> EndpointCalibration.
    Replaced whole on refresh; empty (everything conservative) until the
    first one."""

    def __init__(self, table: Mapping[Key, EndpointCalibration | None] | None = None):
        self._table: dict[Key, EndpointCalibration] = {
            k: v for k, v in (table or {}).items() if v is not None}

    def replace(self, table: Mapping[Key, EndpointCalibration | None]) -> None:
        self._table = {k: v for k, v in table.items() if v is not None}

    def get(self, app_id: str, slug: str) -> EndpointCalibration | None:
        return self._table.get((app_id, slug))

    def prompt_tokens(self, app_id: str, slug: str, routing_tokens: int,
                      stance: str | None) -> int:
        """The prompt size to price `slug` at for `app_id`: RouteForge's count
        unless the stance is calibrated and this app has a calibration for
        this endpoint."""
        cal = self._table.get((app_id, slug)) if stance == CALIBRATED else None
        return routing_tokens if cal is None else cal.estimate(routing_tokens)

    def admission_tokens(self, app_id: str, slugs: Iterable[str], routing_tokens: int,
                         stance: str | None) -> int:
        """The admission charge before the endpoint is known: the largest
        estimate over every endpoint the request could reach. No endpoint, or
        any uncalibrated one, is RouteForge's own count (never under-charged)."""
        slugs = list(slugs)
        if stance != CALIBRATED or not slugs:
            return routing_tokens
        return max(self.prompt_tokens(app_id, s, routing_tokens, stance) for s in slugs)
