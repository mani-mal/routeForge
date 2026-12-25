"""B97 item 1: replay honours a row's RECORDED governance hint, in both arms.

Fixture: azure is enabled with one mid-tier cloud model, and the on-prem pool
holds one cheap and one mid endpoint -- so a mid-complexity row routes to the
cloud model unless its recorded hint narrowed it."""
from __future__ import annotations

import asyncio

import pytest

from app.eval.simulate import select_rows, simulate
from app.policy.governance import GovernanceHintError, hint_from_record, merge_hints
from tests.eval.sim_fixtures import BASE_SETTINGS, app_entry, make_row, make_snapshot, onboarded_row

P = "routeforge.policy-proposal/v1"


def snap(**kw):
    return make_snapshot(
        onboarded=[onboarded_row("local-cheap", "cheap"),
                   onboarded_row("local-mid", "mid", price_input=5.0, price_output=9.0)],
        apps=[app_entry("app-a", max_cost_usd_per_request=100.0)],
        providers={"azure": {"enabled": True}}, **kw)


def row(rid="r", **over):
    return make_row(rid, "app-a", complexity=0.6, prompt_tokens=900, **over)


def run(records, snapshot=None):
    results, excluded = asyncio.run(simulate(records, snapshot or snap(), {"schema": P},
                                             base=BASE_SETTINGS))
    return results, excluded


def test_unhinted_row_is_unchanged_and_routes_to_cloud():
    (r,), _ = run([row()])
    assert r.current.provider == "azure" and r.proposed.provider == "azure"


def test_recorded_onprem_hint_is_replayed_in_both_arms():
    (r,), _ = run([row(governance_state="degraded",
                       governance_narrowing=["placement=onprem_only"])])
    assert r.current.provider != "azure" and r.proposed.provider != "azure"
    assert r.current.model == r.proposed.model       # no proposal -> no move


def test_recorded_max_tier_cap_is_replayed():
    (r,), _ = run([row(governance_state="degraded", governance_narrowing=["max_tier=cheap"])])
    assert r.current.tier == "cheap"


def test_state_only_hint_changes_nothing():
    (a,), _ = run([row()])
    (b,), _ = run([row(governance_state="steady", governance_narrowing=[])])
    assert a.current == b.current


def test_malformed_recorded_hint_is_a_counted_exclusion_not_a_crash():
    bad = [row("r1", governance_state="s", governance_narrowing=["placement=cloud"]),
           row("r2", governance_state="s", governance_narrowing="max_tier=cheap"),
           row("r3", governance_state=7, governance_narrowing=[])]
    rows, excluded = select_rows(bad, {"app-a"})
    assert rows == [] and excluded["missing_features"] == 3


def test_hint_from_record_is_strict_and_canonical():
    h = hint_from_record("M", ["max_tier=mid", "placement=onprem_only"])
    assert h.narrowing == ("placement=onprem_only", "max_tier=mid") and h.state == "M"
    for bad in (["max_tier=gold"], ["hold"], ["no_cache=1"], ["no_cache", "no_cache"]):
        with pytest.raises(GovernanceHintError):
            hint_from_record("M", bad)


def test_merge_is_raise_only():
    a = hint_from_record("s", ["max_tier=mid", "no_cache"])
    b = hint_from_record("x", ["max_tier=cheap", "placement=onprem_only"])
    m = merge_hints(a, b)
    assert m.state == "s" and m.max_tier == "cheap" and m.onprem_only and m.no_cache
    assert merge_hints(None, b) == b
    # a looser cap never loosens
    assert merge_hints(b, hint_from_record("x", ["max_tier=frontier"])).max_tier == "cheap"


def test_item_with_comma_or_semicolon_is_refused_and_counted():
    for bad in ("max_tier=cheap, no_cache", "no_cache;max_tier=cheap"):
        with pytest.raises(GovernanceHintError):
            hint_from_record("M", [bad])
    rows, excluded = select_rows(
        [row("r1", governance_state="s", governance_narrowing=["max_tier=cheap,no_cache"])],
        {"app-a"})
    assert rows == [] and excluded["missing_features"] == 1
