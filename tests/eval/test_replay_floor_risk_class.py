"""B150: replay prefers the row's recorded `floor_risk_class` (what the live
router's tier floor read) over the class rebuilt from its entity types, so an
app that opted into `risk_min_score` is not forecast onto the mid tier. A
NULL / absent column replays exactly as before."""
from __future__ import annotations

import asyncio

from app.eval.shadow import _replay_risk_class
from app.eval.simulate import recorded_floor_class, simulate
from tests.eval.sim_fixtures import BASE_SETTINGS, app_entry, make_row, make_snapshot

P = "routeforge.policy-proposal/v1"


def _tier(row):
    snap = make_snapshot(apps=[app_entry("app-a", max_cost_usd_per_request=100.0)])
    results, _ = asyncio.run(simulate([row], snap, {"schema": P}, base=BASE_SETTINGS))
    assert len(results) == 1
    return results[0].current.tier


def _row(**over):
    # PERSON matches the `confidential` rule: risk medium -> mid-tier floor.
    return make_row("r", "app-a", detected_entity_types=["PERSON"], risk_class="medium",
                    complexity=0.05, prompt_tokens=100, **over)


def test_replay_without_the_column_floors_to_mid_as_before():
    assert _tier(_row()) == "mid"
    assert _tier(_row(floor_risk_class=None, risk_ignored_entities=None)) == "mid"


def test_replay_prefers_the_recorded_floor():
    row = _row(floor_risk_class="low", risk_ignored_entities={"PERSON": 1})
    assert _tier(row) == "cheap"


def test_recorded_floor_is_lower_only_and_validated():
    assert recorded_floor_class({"floor_risk_class": "low"}, "medium") == "low"
    assert recorded_floor_class({"floor_risk_class": "medium"}, "medium") is None
    assert recorded_floor_class({"floor_risk_class": "high"}, "medium") is None
    assert recorded_floor_class({"floor_risk_class": "bogus"}, "medium") is None
    assert recorded_floor_class({}, "medium") is None


def test_shadow_replay_risk_class_prefers_the_column():
    doc = make_snapshot(apps=[app_entry("app-a")])
    entry = doc["apps"][0]
    assert _replay_risk_class(doc, entry, _row()) == "medium"
    assert _replay_risk_class(doc, entry, _row(floor_risk_class="low")) == "low"
