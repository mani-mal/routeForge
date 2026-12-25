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
    rc = {"risk_class": "medium"}
    assert recorded_floor_class({**rc, "floor_risk_class": "low"}, "medium") == "low"
    assert recorded_floor_class({**rc, "floor_risk_class": "medium"}, "medium") is None
    assert recorded_floor_class({**rc, "floor_risk_class": "high"}, "medium") is None
    assert recorded_floor_class({**rc, "floor_risk_class": "bogus"}, "medium") is None
    assert recorded_floor_class(rc, "medium") is None


def test_shadow_replay_risk_class_prefers_the_column():
    doc = make_snapshot(apps=[app_entry("app-a")])
    entry = doc["apps"][0]
    assert _replay_risk_class(doc, entry, _row()) == "medium"
    assert _replay_risk_class(doc, entry, _row(floor_risk_class="low")) == "low"


# --- review fix: a proposal that RAISES the class must not be masked ----------

def _raise_rule(risk_class):
    return [{"entities": ["PERSON"], "sensitivity": "restricted",
             "residency": "private_cloud_ok", "risk_class": risk_class,
             "require_verification": False}]


def _tiers(row, rules):
    """(current tier, proposed tier) when the proposal replaces app-a's rules."""
    snap = make_snapshot(apps=[app_entry("app-a", max_cost_usd_per_request=100.0)])
    prop = {"schema": P, "apps": {"app-a": {"sensitivity_rules": rules}}}
    results, _ = asyncio.run(simulate([row], snap, prop, base=BASE_SETTINGS))
    return results[0].current.tier, results[0].proposed.tier


def test_proposal_that_raises_the_class_is_not_masked_by_the_recorded_floor():
    row = _row(floor_risk_class="low", risk_ignored_entities={"PERSON": 1})
    current, proposed = _tiers(row, _raise_rule("high"))
    assert current == "cheap"            # unchanged policy: the recording stands
    assert proposed == "frontier"        # high floor replays high (rule 8)


def test_unchanged_policy_still_applies_the_recorded_floor():
    row = _row(floor_risk_class="low", risk_ignored_entities={"PERSON": 1})
    same = [{"entities": ["PERSON"], "sensitivity": "confidential",
             "residency": "private_cloud_ok", "risk_class": "medium",
             "require_verification": False}]
    assert _tiers(row, same) == ("cheap", "cheap")


def test_proposal_that_lowers_the_class_still_behaves_as_before():
    # rules lowered to low: rebuilt (low) is not above the recorded medium.
    row = _row()
    assert _tiers(row, _raise_rule("low")) == ("mid", "cheap")
    # a recorded floor at or above the rebuilt class is ignored (lower-only).
    row = _row(floor_risk_class="medium")
    assert _tiers(row, _raise_rule("low")) == ("mid", "cheap")


def test_function_rule_raise_unknown_and_missing_risk_class():
    row = {"floor_risk_class": "low", "risk_class": "medium"}
    assert recorded_floor_class(row, "medium") == "low"      # unchanged
    assert recorded_floor_class(row, "high") is None         # raised: use rebuilt
    assert recorded_floor_class(row, "low") is None          # lower-only
    assert recorded_floor_class({"floor_risk_class": "low"}, "medium") is None
    assert recorded_floor_class({**row, "risk_class": "bogus"}, "medium") is None


def test_shadow_both_arms_raise_is_not_masked():
    row = _row(floor_risk_class="low")
    base = make_snapshot(apps=[app_entry("app-a")])
    raised = make_snapshot(apps=[app_entry("app-a", sensitivity_rules=_raise_rule("high"))])
    assert _replay_risk_class(base, base["apps"][0], row) == "low"
    assert _replay_risk_class(raised, raised["apps"][0], row) == "high"
    lowered = make_snapshot(apps=[app_entry("app-a", sensitivity_rules=_raise_rule("low"))])
    assert _replay_risk_class(lowered, lowered["apps"][0], row) == "low"
