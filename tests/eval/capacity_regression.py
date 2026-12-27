"""Shared by the capacity regression tests (B66 items 3 and 6): a block with
exactly what item 6's token spread changes by design taken out, so the rest
can be compared with a block written by an older tree.

Taken out, and nothing else:

- on an endpoint whose limits state `output_tokens_per_minute` in EITHER arm
  (the spread's basis is per endpoint, both arms): each arm's
  `limits.output_tokens_per_minute` and `demand.output_tokens_per_minute`,
  the spread's keys (`ADDED`), and `output_tokens_spanning_share` on an arm
  that does not itself state the limit;
- any peak object on that limit (a headline or a shadow variant/baseline);
- a shadow load cell of that limit, and the shadow head's
  `output_tokens_spread`.

So an endpoint that states no output limit -- its output-token demand
included -- is compared exactly, even beside one that does.
"""
from __future__ import annotations

import copy

OTPM = "output_tokens_per_minute"
#: Keys item 6 adds beside a stated output-token limit.
ADDED = ("output_tokens_moved_share", "output_tokens_after_window",
         "output_tokens_after_window_share")
PEAK_ON_OTPM = "peak on output_tokens_per_minute"


def _is_capacity_endpoints(value) -> bool:
    return isinstance(value, dict) and all(
        isinstance(entry, dict) and entry and all(
            isinstance(figures, dict) and "limits" in figures and "demand" in figures
            for figures in entry.values())
        for entry in value.values())


def _strip_endpoints(endpoints: dict) -> None:
    for entry in endpoints.values():
        if not any(OTPM in figures["limits"] for figures in entry.values()):
            continue                                   # compared exactly
        for figures in entry.values():
            if OTPM not in figures["limits"]:
                figures.pop("output_tokens_spanning_share", None)
            figures["limits"].pop(OTPM, None)
            figures["demand"].pop(OTPM, None)
            for key in ADDED:
                figures.pop(key, None)


def _walk(node):
    if isinstance(node, dict):
        if node.get("limit") == OTPM:
            return PEAK_ON_OTPM
        if _is_capacity_endpoints(node.get("endpoints")):
            _strip_endpoints(node["endpoints"])
        out = {}
        for key, value in node.items():
            if key == "output_tokens_spread":
                continue
            # A shadow entry's `{limit: {"baseline": ..., "variant": ...}}`.
            if key == OTPM and isinstance(value, dict) and set(value) == {"baseline", "variant"}:
                continue
            out[key] = _walk(value)
        return out
    if isinstance(node, list):
        return [_walk(value) for value in node]
    return node


def without_output_figures(block: dict) -> dict:
    """A copy of `block` without what item 6 changes by design (module doc)."""
    return _walk(copy.deepcopy(block))
