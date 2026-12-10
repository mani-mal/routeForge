"""Deterministic content guard layer: keyword/regex rules (spec 5.8).

Sync and CPU-bound; the pipeline runs it on the detector executor. The result
carries rule ids and operator-declared categories only, never text.
"""

from __future__ import annotations

import time

from app.models import GuardLayerResult
from app.policy.guard.config import GuardRule

REGEX_TIMEOUT_S = 0.05


def run_deterministic(rules: tuple[GuardRule, ...], text: str) -> GuardLayerResult:
    start = time.perf_counter()

    def done(outcome, categories=(), rule_ids=(), error=None) -> GuardLayerResult:
        return GuardLayerResult(
            layer="deterministic",
            model=None,
            outcome=outcome,
            categories=list(categories),
            rule_ids=list(rule_ids),
            score=None,
            error=error,
            latency_ms=(time.perf_counter() - start) * 1000.0,
            cost_usd=0.0,
        )

    ids: list[str] = []
    cats: list[str] = []
    timed_out: list[str] = []
    for rule in rules:
        try:
            hit = rule.pattern.search(text, timeout=REGEX_TIMEOUT_S)
        except TimeoutError:
            timed_out.append(rule.id)
            continue
        if hit:
            if rule.id not in ids:
                ids.append(rule.id)
            if rule.category not in cats:
                cats.append(rule.category)
    if ids:
        return done("block", cats, ids, "regex_timeout" if timed_out else None)
    if timed_out:
        return done("error", rule_ids=timed_out, error="regex_timeout")
    return done("allow")
