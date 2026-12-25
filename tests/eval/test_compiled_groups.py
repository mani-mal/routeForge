"""B67 item 2: groups by the compiled policy, beside the author's tags.

A case tagged `placement: any` whose policy is `onprem_only` used to be
grouped as `any`. The run already compiles each case's policy through the
gate; the group report (and the router-version check) now also group by the
compiled residency and the compiled protection posture, and flag every case
whose tag disagrees with its compiled value.
"""
from __future__ import annotations

import json

from app.eval.groups import (
    COMPILED_DIMENSIONS,
    DIMENSIONS,
    case_keys,
    dimensions_of,
    group_report,
    label_mismatches,
    protection_label,
    render_group_report,
)
from app.eval.oracle import CaseScore
from tests.eval.test_runner import DEFAULT_CASES, _case, _run, _write_inputs


def test_protection_label_names_the_preset_when_it_is_one():
    assert protection_label("redact", "redact") == "enforced"
    assert protection_label("raw", "raw") == "passthrough"
    assert protection_label("raw", "redact") == "model_input=raw,client_output=redact"


def test_case_keys_without_compiled_values_are_unchanged():
    keys = case_keys({"placement": "any"}, {"residency": "any"})
    assert set(keys) == set(DIMENSIONS)


def test_case_keys_with_compiled_values_add_the_two_dimensions():
    keys = case_keys({"placement": "any"}, {"residency": "onprem_only"},
                     compiled={"compiled_placement": "onprem_only",
                               "compiled_protection": "enforced"})
    assert keys["placement"] == "any"
    assert keys["compiled_placement"] == "onprem_only"
    assert keys["compiled_protection"] == "enforced"


def test_dimensions_of_adds_compiled_only_when_every_case_has_them():
    plain = {"a": case_keys({}, {})}
    assert dimensions_of(plain) == DIMENSIONS
    full = {"a": case_keys({}, {}, compiled={"compiled_placement": "any",
                                            "compiled_protection": "enforced"})}
    assert dimensions_of(full) == DIMENSIONS + COMPILED_DIMENSIONS


def test_a_mismatch_is_flagged_and_an_incomparable_tag_is_not():
    tags = {"a": {"placement": "any", "protection": "enforced"},
            "b": {"placement": "us_only", "protection": "enforced"},
            "c": {"placement": "onprem_only", "protection": "passthrough"},
            "d": {},
            "e": {"placement": "any"}}
    compiled = {"a": {"compiled_placement": "onprem_only", "compiled_protection": "enforced",
                      "placement_raised": False},
                "e": {"compiled_placement": "onprem_only", "compiled_protection": "enforced",
                      "placement_raised": True},
                "b": {"compiled_placement": "any", "compiled_protection": "enforced"},
                "c": {"compiled_placement": "onprem_only",
                      "compiled_protection": "model_input=raw,client_output=redact"},
                "d": {"compiled_placement": "any", "compiled_protection": "enforced"}}
    assert label_mismatches(tags, compiled) == [
        {"case_id": "a", "dimension": "placement", "tag": "any", "compiled": "onprem_only",
         "cause": "tag_differs"},
        {"case_id": "c", "dimension": "protection", "tag": "passthrough",
         "compiled": "model_input=raw,client_output=redact", "cause": "tag_differs"},
        {"case_id": "e", "dimension": "placement", "tag": "any", "compiled": "onprem_only",
         "cause": "gate_raised"},
    ]


def _score(case_id: str) -> CaseScore:
    return CaseScore(case_id=case_id, empty=False, violation=False,
                     empty_mismatch=False, infeasible_at_floor=False, passed=1.0,
                     quality_regret=0.0, floor_miss=None, cost_regret=0.0,
                     latency_regret=0.0, chosen_cost=0.0, wasted_attempts=0.0,
                     exhausted=0.0)


def test_the_report_carries_both_and_the_mismatches():
    keys = {"a": case_keys({"placement": "any"}, {}, compiled={
        "compiled_placement": "onprem_only", "compiled_protection": "enforced"})}
    mismatches = [{"case_id": "a", "dimension": "placement", "tag": "any",
                   "compiled": "onprem_only", "cause": "tag_differs"}]
    doc = group_report({"s": [_score("a")]}, keys, min_size=1, mode="simulated",
                       mismatches=mismatches)
    assert doc["dimensions"] == list(DIMENSIONS + COMPILED_DIMENSIONS)
    assert doc["group_sizes"]["placement"] == {"any": 1}
    assert doc["group_sizes"]["compiled_placement"] == {"onprem_only": 1}
    assert doc["label_mismatches"] == mismatches
    md = render_group_report(doc, detail="s")
    assert "## Tag and compiled policy disagree" in md
    assert "| a | placement | any | onprem_only | tag_differs |" in md


def test_without_compiled_values_the_report_has_no_new_key():
    keys = {"a": case_keys({"placement": "any"}, {})}
    doc = group_report({"s": [_score("a")]}, keys, min_size=1, mode="simulated")
    assert "label_mismatches" not in doc
    assert doc["dimensions"] == list(DIMENSIONS)


# --- the run ---------------------------------------------------------------------

def test_the_run_groups_by_the_compiled_policy(tmp_path):
    # One case tagged `any` whose policy is onprem_only: the tag is wrong.
    mislabeled = _case("mislabeled", "Where is the Louvre?", residency="onprem_only")
    mislabeled["tags"]["placement"] = "any"
    cases = [*json.loads(json.dumps(DEFAULT_CASES)), mislabeled]
    suite, eps = _write_inputs(tmp_path, cases)
    doc = _run(suite, eps, tmp_path / "out", group_report=True, min_group_size=1).groups
    assert doc["group_sizes"]["placement"] == {"any": 5, "onprem_only": 1}
    # The two SSN cases are tagged (and written) `any`; the gate's
    # sensitivity rule placed them on-prem. The compiled dimension says so.
    assert doc["group_sizes"]["compiled_placement"] == {"any": 2, "onprem_only": 4}
    assert doc["group_sizes"]["compiled_protection"] == {"enforced": 5, "passthrough": 1}
    assert doc["label_mismatches"] == [
        {"case_id": "claim-enforced", "dimension": "placement", "tag": "any",
         "compiled": "onprem_only", "cause": "gate_raised"},
        {"case_id": "claim-passthrough", "dimension": "placement", "tag": "any",
         "compiled": "onprem_only", "cause": "gate_raised"},
        {"case_id": "mislabeled", "dimension": "placement", "tag": "any",
         "compiled": "onprem_only", "cause": "tag_differs"}]
    md = (tmp_path / "out" / "groups.md").read_text()
    assert "| mislabeled | placement | any | onprem_only | tag_differs |" in md


# --- review minor 1: the tag is compared with the policy as written ----------------

def test_an_authoring_mismatch_is_not_hidden_behind_a_gate_raise():
    """Tagged `any`, written `private_cloud_ok`, raised to `onprem_only` by the
    gate: the tag was wrong before the gate ran, so the cause is
    `tag_differs`, not `gate_raised`."""
    tags = {"a": {"placement": "any"}}
    compiled = {"a": {"compiled_placement": "onprem_only", "compiled_protection": "enforced",
                      "written_placement": "private_cloud_ok",
                      "written_protection": "enforced", "placement_raised": True}}
    assert label_mismatches(tags, compiled) == [
        {"case_id": "a", "dimension": "placement", "tag": "any",
         "compiled": "onprem_only", "cause": "tag_differs"}]


def test_a_tag_matching_the_written_policy_is_gate_raised():
    tags = {"a": {"placement": "any"}}
    compiled = {"a": {"compiled_placement": "onprem_only", "compiled_protection": "enforced",
                      "written_placement": "any", "written_protection": "enforced",
                      "placement_raised": True}}
    assert [m["cause"] for m in label_mismatches(tags, compiled)] == ["gate_raised"]


def test_a_ceiling_forced_protection_has_its_own_cause():
    """Tagged (and written) `passthrough`, but the deployment ceiling forbids
    raw I/O and compiled it to `enforced`."""
    tags = {"a": {"protection": "passthrough"}}
    compiled = {"a": {"compiled_placement": "any", "compiled_protection": "enforced",
                      "written_placement": "any", "written_protection": "enforced",
                      "protection_ceiling_forced": True}}
    assert label_mismatches(tags, compiled) == [
        {"case_id": "a", "dimension": "protection", "tag": "passthrough",
         "compiled": "enforced", "cause": "ceiling_forced"}]


def test_the_run_flags_an_authoring_mismatch_under_a_gate_raise(tmp_path):
    case = _case("pc-ssn", "Summarise the claim for SSN 482-73-1946. Is it approved?",
                 expected="approved", workload="claim", residency="private_cloud_ok",
                 synthetic=True)
    case["tags"]["placement"] = "any"
    suite, eps = _write_inputs(tmp_path, [*json.loads(json.dumps(DEFAULT_CASES)), case])
    doc = _run(suite, eps, tmp_path / "out", group_report=True, min_group_size=1).groups
    (row,) = [m for m in doc["label_mismatches"] if m["case_id"] == "pc-ssn"]
    assert row["cause"] == "tag_differs"
    assert row["compiled"] == "onprem_only"
