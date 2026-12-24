"""B64: RouteForge's token count against the backend's, per endpoint, and the
calibrated admission estimate built from it.

RouteForge sizes a request before it is sent with its own count (`len // 4`,
`app/gateway/backends/base.py::count_tokens`); the backend bills its own
tokenizer's count. Both are on every served `routing_outcomes` row
(`routing_tokens`, `prompt_tokens`). On English prose RouteForge's count runs
~1.5x the backend's, so the per-request budget check refuses requests the cap
would allow.

An app may opt into `cost_estimate_stance: calibrated`. For an endpoint with
at least `CALIBRATION_MIN_ROWS` served rows of at least
`CALIBRATION_MIN_ROUTING_TOKENS` RouteForge tokens, the estimate is

    ceil(a * rf) + b

where `a` is the LARGEST per-row ratio backend/RouteForge over those rows and
`b` the largest amount any served row (of any size) still exceeds `ceil(a*rf)`
by -- chat-template overhead on tiny prompts. So the estimate is an upper
envelope of every served row seen: it is never below what the backend counted
on any of them (the floor: 1.0x backend-equivalent). `a` is not capped at 1.0:
when the backend counts more than RouteForge, the honest estimate is higher.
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
CALIBRATION_MIN_ROUTING_TOKENS = 256
# What the serving process reads per endpoint (`store.load_token_count_rows`).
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
    a = max(be / rf for rf, be in big)
    b = max(0, max(be - _ceil(a * rf) for rf, be in rows))
    return EndpointCalibration(a=a, b=b, n=len(big))


def served_pairs(records: Iterable[Mapping]) -> dict[str, list[tuple[int, int]]]:
    """Per `chosen` endpoint, the (routing_tokens, prompt_tokens) pairs of
    served (`ok`), non-cache-hit rows that carry both counts."""
    out: dict[str, list[tuple[int, int]]] = {}
    for r in records:
        if r.get("status") != "ok" or r.get("cache_hit") is True:
            continue
        chosen, rf, be = r.get("chosen"), r.get("routing_tokens"), r.get("prompt_tokens")
        if not isinstance(chosen, str) or not chosen:
            continue
        if not all(isinstance(v, int) and not isinstance(v, bool) and v > 0
                   for v in (rf, be)):
            continue
        out.setdefault(chosen, []).append((rf, be))
    return out


def ratio_report(records: Iterable[Mapping]) -> dict[str, dict]:
    """Per endpoint: how RouteForge's count compares with the backend's, and
    what the calibrated stance would use. `ratio` = sum(backend) / sum(RF)."""
    report: dict[str, dict] = {}
    for slug, pairs in sorted(served_pairs(records).items()):
        cal = fit_endpoint(pairs)
        big = [(rf, be) for rf, be in pairs if rf >= CALIBRATION_MIN_ROUTING_TOKENS]
        rf_sum = sum(rf for rf, _ in pairs)
        be_sum = sum(be for _, be in pairs)
        report[slug] = {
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
    return report


class CostCalibration:
    """The serving process's snapshot: slug -> EndpointCalibration. Replaced
    whole on refresh; empty (everything conservative) until the first one."""

    def __init__(self, table: Mapping[str, EndpointCalibration | None] | None = None):
        self._table: dict[str, EndpointCalibration] = {
            k: v for k, v in (table or {}).items() if v is not None}

    def replace(self, table: Mapping[str, EndpointCalibration | None]) -> None:
        self._table = {k: v for k, v in table.items() if v is not None}

    def get(self, slug: str) -> EndpointCalibration | None:
        return self._table.get(slug)

    def prompt_tokens(self, slug: str, routing_tokens: int, stance: str | None) -> int:
        """The prompt size to price `slug` at: RouteForge's count unless the
        stance is calibrated and the endpoint has a calibration."""
        cal = self._table.get(slug) if stance == CALIBRATED else None
        return routing_tokens if cal is None else cal.estimate(routing_tokens)

    def admission_tokens(self, slugs: Iterable[str], routing_tokens: int,
                         stance: str | None) -> int:
        """The admission charge before the endpoint is known: the largest
        estimate over every endpoint the request could reach. No endpoint, or
        any uncalibrated one, is RouteForge's own count (never under-charged)."""
        slugs = list(slugs)
        if stance != CALIBRATED or not slugs:
            return routing_tokens
        return max(self.prompt_tokens(s, routing_tokens, stance) for s in slugs)
