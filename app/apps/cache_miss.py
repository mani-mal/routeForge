"""B82: why a prompt-cache miss happened, and a per-trajectory cache report.

Three caches, kept apart in every name here:

- **provider prompt cache** -- a cloud provider's prompt caching, reported as
  `cached_prompt_tokens` by a non-`onprem` endpoint;
- **self-hosted prefix cache** -- vLLM/Dynamo KV prefix reuse, reported as
  `cached_prompt_tokens` by an `onprem` endpoint;
- **semantic cache** -- RouteForge's own response cache (`cache_hit` rows):
  no model call, so never a prompt-cache miss; counted separately.

A request is classified against its PREDECESSOR: the latest earlier served,
non-semantic-cache-hit `routing_outcomes` row of the same application with the
same trajectory key (else the same client session label). In an agent loop
that predecessor's whole prompt is the prefix of this one, so a provider that
kept it warm reports most of it as cached.

Content-free by contract: endpoint names, version hashes, token counts, times.
"""
from __future__ import annotations

import datetime as dt
from collections import Counter

CACHE_MISS_CAUSES: tuple[str, ...] = (
    "endpoint_switch_policy",     # the previous endpoint was not available
    "endpoint_switch_score",      # it was available; the score chose another
    "prefix_changed",             # the prompt is shorter (history rewritten)
    "ttl_expired",                # same endpoint/config, gap past the TTL
    "provider_or_config_change",  # endpoint registry or routing policy changed
    "unknown",
)

#: Below this many expected prefix tokens nothing is expected to be cached
#: (the providers' minimum cacheable prefix is about 1 024 tokens).
CACHE_MISS_MIN_PREFIX = 1024
#: A request is a miss when fewer than this share of the expected prefix
#: came back cached.
CACHE_MISS_RATIO = 0.5
#: The common provider prompt-cache TTL (seconds). A self-hosted prefix cache
#: evicts by LRU instead; a long gap there reads `ttl_expired` too.
CACHE_TTL_S = 300.0


def _utc(ts):
    if ts is None:
        return None
    return ts if ts.tzinfo is not None else ts.replace(tzinfo=dt.timezone.utc)


def expected_prefix(cur: dict, prev: dict) -> int:
    """Prompt tokens of `cur` expected to be served from cache: the smaller of
    the two prompts (the predecessor's prompt is the prefix in a loop)."""
    return min(int(prev.get("prompt_tokens") or 0), int(cur.get("prompt_tokens") or 0))


def classify_miss(cur: dict, prev: dict | None) -> str | None:
    """The cause of `cur`'s prompt-cache miss, or None when it is not a miss
    or cannot be classified: no predecessor, not served, a semantic-cache hit,
    an endpoint that reports no cached counts (never guessed), or a prefix
    below `CACHE_MISS_MIN_PREFIX`. First match wins (design R18)."""
    if prev is None or cur.get("status") != "ok" or cur.get("cache_hit"):
        return None
    cached = cur.get("cached_prompt_tokens")
    if cached is None:
        return None
    expected = expected_prefix(cur, prev)
    if expected < CACHE_MISS_MIN_PREFIX or int(cached) >= CACHE_MISS_RATIO * expected:
        return None
    prev_ep, cur_ep = prev.get("chosen"), cur.get("chosen")
    if prev_ep and cur_ep and prev_ep != cur_ep:
        attempts = list(cur.get("attempts") or [])
        failed_here = prev_ep in attempts and attempts[-1:] != [prev_ep]
        if prev_ep not in (cur.get("eligible") or []) or failed_here:
            return "endpoint_switch_policy"
        return "endpoint_switch_score"
    if (cur.get("endpoint_registry_version") != prev.get("endpoint_registry_version")
            or cur.get("routing_policy_version") != prev.get("routing_policy_version")):
        return "provider_or_config_change"
    t_cur, t_prev = _utc(cur.get("ts")), _utc(prev.get("ts"))
    if t_cur is not None and t_prev is not None \
            and (t_cur - t_prev).total_seconds() > CACHE_TTL_S:
        return "ttl_expired"
    if int(cur.get("prompt_tokens") or 0) < int(prev.get("prompt_tokens") or 0):
        return "prefix_changed"
    return "unknown"


def cache_kind(provider: str | None) -> str:
    """Which prompt cache an endpoint's `cached_prompt_tokens` measure."""
    return "self_hosted_prefix_cache" if provider == "onprem" else "provider_prompt_cache"


def cache_report(outcomes: list[dict], usage: dict[str, dict]) -> dict:
    """The per-trajectory report (design R20) over one key's outcome rows
    (any order) and their usage rows keyed by request id (`provider`,
    `cost_usd`, `prompt_cache_saved_usd`). Only served rows count; a
    semantic-cache hit is counted on its own line and nowhere else."""
    rows = sorted((o for o in outcomes if o.get("status") == "ok"),
                  key=lambda o: _utc(o.get("ts")) or dt.datetime.min.replace(
                      tzinfo=dt.timezone.utc))
    hits = [o for o in rows if o.get("cache_hit")]
    calls = [o for o in rows if not o.get("cache_hit")]
    input_tokens = sum(int(o.get("prompt_tokens") or 0) for o in calls)
    reported = [o for o in calls if o.get("cached_prompt_tokens") is not None]
    cached = sum(int(o["cached_prompt_tokens"]) for o in reported)
    reported_input = sum(int(o.get("prompt_tokens") or 0) for o in reported)
    resent = 0
    for prev, cur in zip(calls, calls[1:]):
        if cur.get("cached_prompt_tokens") is None:
            continue
        resent += max(0, expected_prefix(cur, prev) - int(cur["cached_prompt_tokens"]))
    saved = sum(float((usage.get(o["request_id"]) or {}).get("prompt_cache_saved_usd") or 0.0)
                for o in rows)
    cost = sum(float((usage.get(o["request_id"]) or {}).get("cost_usd") or 0.0)
               for o in rows)
    endpoints: dict[str, dict] = {}
    for o in calls:
        name = o.get("chosen") or "-"
        e = endpoints.setdefault(name, {
            "endpoint": name,
            "cache_kind": cache_kind((usage.get(o["request_id"]) or {}).get("provider")),
            "calls": 0, "input_tokens": 0, "cached_tokens": 0, "reports_cache": False})
        e["calls"] += 1
        e["input_tokens"] += int(o.get("prompt_tokens") or 0)
        if o.get("cached_prompt_tokens") is not None:
            e["reports_cache"] = True
            e["cached_tokens"] += int(o["cached_prompt_tokens"])
    return {
        "calls": len(calls),
        "semantic_cache_hits": len(hits),
        "input_tokens": input_tokens,
        "cached_tokens": cached,
        "resent_tokens": resent,
        "hit_rate": (cached / reported_input) if reported_input else None,
        "cost_usd": cost,
        "realised_saving_usd": saved,
        "estimated_uncached_cost_usd": cost + saved,
        "misses_by_cause": dict(Counter(o["cache_miss_cause"] for o in calls
                                        if o.get("cache_miss_cause"))),
        "endpoints": sorted(endpoints.values(), key=lambda e: e["endpoint"]),
    }
