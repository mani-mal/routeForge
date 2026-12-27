"""B72 step 4: task-level reporting per trajectory.

An agent's task is a sequence of model calls. RouteForge meters each call on
its own; this module adds them back up into the task. A trajectory is the
`routing_outcomes` rows of one application that share one `trajectory_key`
(the app-scoped hash written per B72 step 1). The anonymous key `-` is the
`sticky` envelope every id-less call of an application shares, so its
"trajectory" mixes unrelated calls; it is reported, and flagged.

Content-free by contract: ids, counts, money, enums, entity TYPES and
timestamps. Nothing here reads or returns text.

`trajectory_summary` is a pure function over plain row dicts so the console,
the admin API and the tests all see the same arithmetic.
"""
from __future__ import annotations

import datetime as dt
import re
from collections import Counter

from app.apps.cache_miss import cache_report
from app.policy.trajectory import ANONYMOUS_KEY

#: What a stored key looks like: `trajectory_key()`'s 32 hex chars, or `-`.
_KEY_PAT = re.compile(r"[0-9a-f]{32}")

#: Why the served endpoint changed from the previous call's.
SWITCH_CAUSES: tuple[str, ...] = (
    "policy",    # the previous endpoint was not eligible for this call
    "failover",  # it was eligible, but failed on this call
    "score",     # it was eligible and did not fail: the router chose another
)


def is_valid_key(key: str) -> bool:
    return key == ANONYMOUS_KEY or bool(_KEY_PAT.fullmatch(key))


def _utc(ts: dt.datetime) -> dt.datetime:
    return ts if ts.tzinfo is not None else ts.replace(tzinfo=dt.timezone.utc)


def _iso(ts: dt.datetime | None) -> str | None:
    return None if ts is None else _utc(ts).isoformat()


def switch_cause(prev_endpoint: str, cur: dict) -> str:
    """Same reading as B82's cache-miss causes (`app/apps/cache_miss.py`)."""
    if prev_endpoint not in (cur.get("eligible") or []):
        return "policy"
    attempts = list(cur.get("attempts") or [])
    if prev_endpoint in attempts and attempts[-1:] != [prev_endpoint]:
        return "failover"
    return "score"


def trajectory_summary(key: str, rows: list[dict]) -> dict:
    """The task-level summary of one trajectory's outcome rows (any order)."""
    rows = sorted(rows, key=lambda r: (_utc(r["ts"]), r["request_id"]))
    served = [r for r in rows if r.get("status") == "ok"]
    # The model-call sequence: served calls that reached a model. A
    # semantic-cache hit never did, and a failed call served nothing.
    calls = [r for r in served if not r.get("cache_hit") and r.get("chosen")]

    latencies = [float(r.get("latency_ms") or 0.0) for r in rows]
    guard = [float(r["guard_cost_usd"]) for r in rows if r.get("guard_cost_usd") is not None]
    reported = [r for r in calls if r.get("cached_prompt_tokens") is not None]

    models: dict[str, dict] = {}
    for r in calls:
        m = models.setdefault(r["chosen"], {"model": r["chosen"], "calls": 0, "cost_usd": 0.0})
        m["calls"] += 1
        m["cost_usd"] += float(r.get("cost_usd") or 0.0)

    switches = []
    resent_estimate = 0
    for prev, cur in zip(calls, calls[1:]):
        # Research note §2.2's reading: each call extends the previous one, so
        # the smaller prompt of the pair was sent before. An estimate: the
        # content-free rows cannot prove it.
        resent_estimate += min(int(prev.get("prompt_tokens") or 0),
                               int(cur.get("prompt_tokens") or 0))
        if prev["chosen"] != cur["chosen"]:
            switches.append({"request_id": cur["request_id"], "ts": _iso(cur["ts"]),
                             "from": prev["chosen"], "to": cur["chosen"],
                             "cause": switch_cause(prev["chosen"], cur)})

    tightenings = [{"request_id": r["request_id"], "ts": _iso(r["ts"]),
                    "raised_to": r["placement_raised_to"],
                    "raised_by": sorted(r.get("placement_raised_by") or [])}
                   for r in rows if r.get("placement_raised_to")]
    inherited_rows = [r for r in rows if r.get("inherited_entity_types")]
    inherited_types = sorted({t for r in inherited_rows for t in r["inherited_entity_types"]})

    first = rows[0]["ts"] if rows else None
    last = rows[-1]["ts"] if rows else None
    uncached = cache_report(rows, {})["resent_tokens"] if reported else None
    return {
        "trajectory_key": key,
        "anonymous": key == ANONYMOUS_KEY,
        "first_seen": _iso(first),
        "last_seen": _iso(last),
        "duration_s": (_utc(last) - _utc(first)).total_seconds() if rows else None,
        "calls": len(rows),
        "served": len(served),
        "semantic_cache_hits": sum(1 for r in served if r.get("cache_hit")),
        "by_status": dict(Counter(r.get("status") for r in rows)),
        "cost_usd": sum(float(r.get("cost_usd") or 0.0) for r in rows),
        "guard_cost_usd": sum(guard) if guard else None,
        "latency_ms_total": sum(latencies),
        "latency_ms_mean": (sum(latencies) / len(latencies)) if latencies else None,
        "latency_ms_max": max(latencies) if latencies else None,
        "prompt_tokens": sum(int(r.get("prompt_tokens") or 0) for r in rows),
        "completion_tokens": sum(int(r.get("completion_tokens") or 0) for r in rows),
        "cached_prompt_tokens": (sum(int(r["cached_prompt_tokens"]) for r in reported)
                                 if reported else None),
        "cache_reported_calls": len(reported),
        "resent_prompt_tokens_estimate": resent_estimate,
        "uncached_resent_tokens": uncached,
        "models": sorted(models.values(), key=lambda m: (-m["calls"], m["model"])),
        "model_switches": len(switches),
        "switches_by_cause": dict(Counter(s["cause"] for s in switches)),
        "switches": switches,
        "onprem_only_calls": sum(1 for r in rows if r.get("onprem_only")),
        "placement_raised_calls": len(tightenings),
        "placement_tightenings": tightenings,
        "inherited_calls": len(inherited_rows),
        "inherited_entity_types": inherited_types,
    }


#: The per-call timeline the detail view returns beside the summary.
TIMELINE_COLUMNS: tuple[str, ...] = (
    "request_id", "status", "chosen", "tier_target", "cost_usd", "latency_ms",
    "prompt_tokens", "completion_tokens", "cached_prompt_tokens", "cache_hit",
    "onprem_only", "placement_raised_to")


def timeline(rows: list[dict]) -> list[dict]:
    out = []
    for r in sorted(rows, key=lambda r: (_utc(r["ts"]), r["request_id"])):
        d = {c: r.get(c) for c in TIMELINE_COLUMNS}
        d["ts"] = _iso(r["ts"])
        d["inherited"] = bool(r.get("inherited_entity_types"))
        out.append(d)
    return out
