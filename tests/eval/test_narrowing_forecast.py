"""B97 item 2-4: the "calls matching X carry narrowing Y" scenario."""
from __future__ import annotations

import asyncio
import json

import pytest

from app.eval.narrowing import (
    NarrowingScenarioError, forecast, forecast_doc, load_scenario, matches, parse_scenario,
    render_forecast, share_hit,
)
from tests.eval.sim_fixtures import BASE_SETTINGS, app_entry, make_row, make_snapshot, onboarded_row

_INPUTS = {"export_sha256": "e", "snapshot_sha256": "s"}


def snap():
    return make_snapshot(
        onboarded=[onboarded_row("local-cheap", "cheap"),
                   onboarded_row("local-mid", "mid", price_input=5.0, price_output=9.0)],
        apps=[app_entry("app-a", max_cost_usd_per_request=100.0),
              app_entry("app-b", max_cost_usd_per_request=100.0)],
        providers={"azure": {"enabled": True}})


def row(rid, app="app-a", **over):
    return make_row(rid, app, complexity=0.6, prompt_tokens=900, **over)


def scn(narrowing=("placement=onprem_only",), **match):
    return parse_scenario({"schema": "routeforge.narrowing-scenario/v1",
                           "match": match, "narrowing": list(narrowing)})


def go(records, scenario):
    results, excluded, matched = asyncio.run(
        forecast(records, snap(), scenario, base=BASE_SETTINGS))
    return results, excluded, matched


def doc_of(records, scenario):
    results, excluded, matched = go(records, scenario)
    return forecast_doc(results, excluded, matched, scenario, inputs=_INPUTS)


# --- validation ---------------------------------------------------------------

@pytest.mark.parametrize("bad", [
    {"narrowing": ["placement=cloud"], "match": {"app": "a"}},
    {"narrowing": ["hold"], "match": {"app": "a"}},
    {"narrowing": [], "match": {"app": "a"}},
    {"narrowing": ["no_cache"], "match": {}},                        # matches everything
    {"narrowing": ["no_cache"], "match": {"app": "a", "colour": "x"}},
    {"narrowing": ["no_cache"], "match": {"share": 0.0}},
    {"narrowing": ["no_cache"], "match": {"share": 1.5}},
    {"narrowing": ["no_cache"], "match": {"share": True}},
    {"narrowing": ["no_cache"], "match": {"state": ""}},
    {"narrowing": ["no_cache"], "match": {"app": "a"}, "extra": 1},
])
def test_invalid_scenario_is_refused(bad):
    with pytest.raises(NarrowingScenarioError):
        parse_scenario({"schema": "routeforge.narrowing-scenario/v1", **bad})


def test_wrong_schema_and_unreadable_file(tmp_path):
    p = tmp_path / "s.json"
    p.write_text(json.dumps({"schema": "nope"}))
    with pytest.raises(NarrowingScenarioError):
        load_scenario(str(p))
    p.write_text("{")
    with pytest.raises(NarrowingScenarioError):
        load_scenario(str(p))


# --- matching -----------------------------------------------------------------

def test_matches_app_state_glob_workload():
    r = row("r", governance_state="degraded.mem", workload="triage")
    assert matches(scn(app="app-a"), r)
    assert not matches(scn(app="app-b"), r)
    assert matches(scn(state="degraded.*"), r)
    assert matches(scn(state="degraded.mem"), r)
    assert not matches(scn(state="stable"), r)
    assert not matches(scn(state="degraded.*"), row("r2"))           # no recorded state
    assert matches(scn(workload="triage"), r) and not matches(scn(workload="x"), r)
    assert matches(scn(app="app-a", state="d*", workload="triage"), r)
    assert not matches(scn(app="app-a", state="d*", workload="x"), r)


def test_share_is_deterministic_and_close_to_the_declared_fraction():
    ids = [f"req-{i}" for i in range(2000)]
    first = [share_hit(i, 0.3) for i in ids]
    assert first == [share_hit(i, 0.3) for i in ids]
    assert 0.25 < sum(first) / len(ids) < 0.35
    assert all(share_hit(i, 1.0) for i in ids[:50])
    # nested: a smaller share is a subset of a larger one
    assert all(share_hit(i, 0.5) for i in ids if share_hit(i, 0.2))


def test_declared_share_forecast_is_reproducible_and_matches_only_the_hash_hits():
    recs = [row(f"req-{i}") for i in range(40)]
    s = scn(app="app-a", share=0.5)
    d1, d2 = doc_of(recs, s), doc_of(recs, s)
    assert d1 == d2
    hits = sum(1 for r in recs if share_hit(r["request_id"], 0.5))
    assert d1["matched"]["rows"] == hits and 0 < hits < 40


# --- the forecast -------------------------------------------------------------

def test_forcing_onprem_moves_cloud_rows_to_onprem_or_rejection_never_cloud():
    recs = [row(f"r{i}") for i in range(6)]
    results, _, matched = go(recs, scn(app="app-a"))
    assert len(matched) == 6
    assert all(r.current.provider == "azure" for r in results)
    for r in results:
        assert r.proposed.provider != "azure"
        assert r.proposed.outcome == "rejected" or r.proposed.provider == "onprem"


def test_unmatched_rows_are_untouched():
    recs = [row("a1"), row("b1", "app-b")]
    results, _, matched = go(recs, scn(app="app-a"))
    assert matched == {"a1"}
    b = next(r for r in results if r.row["request_id"] == "b1")
    assert b.current == b.proposed


def test_recorded_hint_rides_under_the_scenario_in_both_arms():
    # recorded cap max_tier=cheap stays in force in the proposed arm too
    recs = [row("r1", governance_state="s", governance_narrowing=["max_tier=cheap"])]
    results, _, _ = go(recs, scn(narrowing=("no_cache",), app="app-a"))
    assert results[0].current.tier == "cheap" and results[0].proposed.tier == "cheap"


def test_report_content_moves_rejections_load_and_cost():
    recs = [row(f"r{i}") for i in range(4)]
    d = doc_of(recs, scn(app="app-a"))
    assert d["schema"] == "routeforge.narrowing-forecast/v1"
    assert d["label"] == "fixed-feature replay"
    assert d["scenario"]["narrowing"] == ["placement=onprem_only"]
    assert d["routes_moved"]["count"] == 4
    assert d["routes_moved"]["by_endpoint"][0]["from"] == "azure-gpt-mid"
    assert d["routes_moved"]["by_tier"][0]["from"] == "mid"
    load = d["onprem_load"]
    assert set(load) == {"current", "proposed"}
    assert sum(v["calls"] for v in load["current"].values()) == 0
    proposed_calls = sum(v["calls"] for v in load["proposed"].values())
    assert proposed_calls + d["totals"]["newly_rejected"] == 4
    for v in load["proposed"].values():
        assert v["tokens"] > 0
    assert "cost_usd" in d["totals"] and d["new_rejections"]["by_core"] is not None


def test_new_rejections_name_conflicting_cores():
    # only a mid cloud model + no on-prem endpoint: onprem_only has nothing to route to
    s = make_snapshot(onboarded=[], apps=[app_entry("app-a", max_cost_usd_per_request=100.0)],
                      providers={"azure": {"enabled": True}})
    results, excluded, matched = asyncio.run(
        forecast([row("r1")], s, scn(app="app-a"), base=BASE_SETTINGS))
    d = forecast_doc(results, excluded, matched, scn(app="app-a"), inputs=_INPUTS)
    assert d["totals"]["newly_rejected"] == 1
    assert d["new_rejections"]["by_core"]
    assert "(unknown)" not in d["new_rejections"]["by_core"]


def test_no_match_says_so_and_changes_nothing():
    d = doc_of([row("r1")], scn(state="never"))
    assert d["matched"]["rows"] == 0 and d["routes_moved"]["count"] == 0
    assert "matched 0" in render_forecast(d)


def test_report_is_labelled_and_states_the_limit():
    text = render_forecast(doc_of([row("r1")], scn(app="app-a")))
    assert "fixed-feature replay" in text.lower()
    assert "does not predict" in text and "trajectory" in text


def test_output_is_content_free():
    recs = [row("secret-req-id", governance_state="very.private.state")]
    d = doc_of(recs, scn(app="app-a"))
    blob = json.dumps(d) + render_forecast(d)
    assert "secret-req-id" not in blob and "very.private.state" not in blob


def test_by_endpoint_truncation_is_flagged_and_labelled():
    from app.eval import narrowing as n
    recs = [row("r1")]
    d = doc_of(recs, scn(app="app-a"))
    assert d["routes_moved"]["by_endpoint_truncated"] is False
    assert "top 20" not in render_forecast(d)
    d["routes_moved"]["by_endpoint_truncated"] = True
    assert "top 20" in render_forecast(d)
    assert n.TOP_ENDPOINT_MOVES == 20
