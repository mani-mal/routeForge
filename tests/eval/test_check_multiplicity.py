"""B67 items 2 and 4 on the router-version check.

Item 2: with compiled dimensions in the keys, the check also groups by them.
A compiled group holding exactly the cases of a group already judged is
listed (`same_cases_as`) and not judged again: the same cases judged twice
add a figure and no information.

Item 4: every verdict states how many figures were judged; `--check-holm`
corrects the regression calls for that number (Holm's step-down,
family-wise). Without the flag the check document is unchanged.
"""
from __future__ import annotations

import pytest

from app.eval.groups import COMPILED_DIMENSIONS, DIMENSIONS
from app.eval.version_check import (
    CHECK_HOLM,
    CHECK_MULTIPLICITY,
    CheckPlan,
    holm_regressions,
    render_check,
    run_check,
    verdict_count_line,
)
from tests.eval.test_version_check import ARMS, CAND, _ids, _keys, _score


def _run(base, cand, keys, **plan):
    return run_check(base, cand, keys, ({}, {}), CheckPlan(**plan), arms=ARMS,
                     candidate_doc=CAND, run_exit_code=0, mode="simulated")


def _compiled_keys(ids, placement):
    keys = _keys(ids)
    for i in ids:
        keys[i] = {**keys[i], "compiled_placement": placement(i),
                   "compiled_protection": "enforced"}
    return keys


# --- item 2 ------------------------------------------------------------------------

def test_the_check_groups_by_the_compiled_dimensions():
    ids = _ids(10)
    keys = _compiled_keys(ids, lambda i: "onprem_only" if i <= "k05" else "any")
    base = [_score(i) for i in ids]
    doc = _run(base, base, keys, tolerances={"pass_rate": 0.0})
    assert list(doc["groups"]) == list(DIMENSIONS + COMPILED_DIMENSIONS)
    assert set(doc["groups"]["compiled_placement"]) == {"any", "onprem_only"}
    assert "metrics" in doc["groups"]["compiled_placement"]["any"]


def test_a_compiled_group_with_the_same_cases_is_listed_not_judged():
    ids = _ids(10)
    keys = _compiled_keys(ids, lambda i: "any")      # same cases as placement=any
    base = [_score(i) for i in ids]
    doc = _run(base, base, keys, tolerances={"pass_rate": 0.0})
    block = doc["groups"]["compiled_placement"]["any"]
    assert block == {"n_cases": 10, "same_cases_as": "placement=any"}
    assert block == doc["groups"]["compiled_protection"]["enforced"] | {
        "same_cases_as": "placement=any"}
    plain = _run(base, base, _keys(ids), tolerances={"pass_rate": 0.0})
    assert doc["judged"]["figures"] == plain["judged"]["figures"]
    assert "same cases as placement=any" in render_check(doc)


def test_without_compiled_keys_the_check_is_unchanged():
    ids = _ids(10)
    base = [_score(i) for i in ids]
    doc = _run(base, base, _keys(ids), tolerances={"pass_rate": 0.0})
    assert list(doc["groups"]) == list(DIMENSIONS)


# --- item 4: the count beside the verdict --------------------------------------------

def test_the_count_line_names_the_figures_and_the_correction():
    ids = _ids(10)
    base = [_score(i) for i in ids]
    doc = _run(base, base, _keys(ids), tolerances={"pass_rate": 0.0})
    n = doc["judged"]["figures"]
    assert verdict_count_line(doc) == (
        f"figures judged: {n}, each at the 0.9 level; no multiplicity correction")
    holm = _run(base, base, _keys(ids), tolerances={"pass_rate": 0.0}, correction="holm")
    assert verdict_count_line(holm) == (
        f"figures judged: {n}; Holm family-wise correction across them at 0.05 one-sided")


def test_the_default_document_carries_no_correction_key():
    ids = _ids(10)
    base = [_score(i) for i in ids]
    doc = _run(base, base, _keys(ids), tolerances={"pass_rate": 0.0})
    assert "correction" not in doc["plan"]
    assert CHECK_MULTIPLICITY in doc["caveats"] and CHECK_HOLM not in doc["caveats"]
    holm = _run(base, base, _keys(ids), tolerances={"pass_rate": 0.0}, correction="holm")
    assert holm["plan"]["correction"] == "holm"
    assert CHECK_HOLM in holm["caveats"] and CHECK_MULTIPLICITY not in holm["caveats"]


def test_an_unknown_correction_is_refused():
    with pytest.raises(ValueError, match="correction"):
        CheckPlan(correction="bonferroni")


# --- item 4: Holm's step-down ----------------------------------------------------------

def test_holm_with_one_figure_is_the_uncorrected_rule():
    # 100 samples, 3 at or below the tolerance: p = 0.03 < 0.05 -> regressed,
    # and the uncorrected lower end (5th smallest) is above the tolerance too.
    samples = [0.0] * 3 + [1.0] * 97
    assert holm_regressions({("overall", "m"): samples}, {("overall", "m"): 0.5},
                            interval=0.90) == {("overall", "m")}


def test_holm_steps_down_and_stops_at_the_first_figure_it_cannot_reject():
    # alpha = 0.05 over three figures: thresholds 0.05/3, 0.05/2, 0.05/1.
    # With 100 samples a figure is rejected at level a when at most
    # floor(a * 100) samples are at or below its tolerance.
    a = [0.0] * 1 + [1.0] * 99      # 1 <= floor(1.67) -> rejected
    c = [0.0] * 3 + [1.0] * 97      # 3 >  floor(2.5)  -> stop here
    b = [0.0] * 4 + [1.0] * 96      # never reached, though 4 <= 5 uncorrected
    samples = {("s", "a"): a, ("s", "b"): b, ("s", "c"): c}
    tols = {k: 0.5 for k in samples}
    assert holm_regressions(samples, tols, interval=0.90) == {("s", "a")}
    # A figure with no samples counts in the family and is never rejected.
    samples[("s", "d")] = None
    tols[("s", "d")] = 0.5
    # Four figures now: a's threshold is floor(0.05 / 4 * 100) = 1, still met.
    assert holm_regressions(samples, tols, interval=0.90) == {("s", "a")}


def test_holm_demotes_regression_calls_whose_evidence_is_thin():
    """Ten workload groups of six; the candidate fails one case in each (a
    pass-rate drop of 1/6), tolerance 0.05. Uncorrected, four figures read
    `regressed` (measured); across the 14 figures judged, Holm keeps one and
    demotes three to `inconclusive`. Holm never adds a regression."""
    ids = _ids(60)
    workload = {i: f"w{n // 6}" for n, i in enumerate(ids)}
    keys = _keys(ids, workload=lambda i: workload[i])
    base = [_score(i) for i in ids]
    cand = [_score(i, passed=0.0 if n % 6 == 0 else 1.0) for n, i in enumerate(ids)]
    plain = _run(base, cand, keys, tolerances={"pass_rate": 0.05})
    holm = _run(base, cand, keys, tolerances={"pass_rate": 0.05}, correction="holm")
    assert plain["judged"]["figures"] == holm["judged"]["figures"] == 14
    assert len(plain["regressed"]) == 4 and len(holm["regressed"]) == 1
    assert holm["judged"]["holm_demoted"] == 3
    kept = {(r["scope"], r["metric"]) for r in holm["regressed"]}
    assert kept <= {(r["scope"], r["metric"]) for r in plain["regressed"]}
    demoted = [(f"{dim}={label}", m) for dim, blocks in holm["groups"].items()
               for label, block in blocks.items()
               for m, f in block.get("metrics", {}).items() if f.get("holm_demoted")]
    demoted += [("overall", m) for m, f in holm["overall"].items() if f.get("holm_demoted")]
    assert len(demoted) == 3
    inconclusive = {(r["scope"], r["metric"]) for r in holm["inconclusive"]}
    assert set(demoted) <= inconclusive
    assert "(holm-demoted)" in render_check(holm)
    assert "Holm correction across them: 3 regression call(s) demoted" in render_check(holm)


# --- compiled groups are shown by default, judged only on request -----------------

def _differing():
    """Compiled groups that differ from every tag group, and a candidate that
    regresses pass_rate only on the compiled `onprem_only` cases."""
    ids = _ids(20)
    onprem = set(ids[:6])
    keys = _compiled_keys(ids, lambda i: "onprem_only" if i in onprem else "any")
    base = [_score(i) for i in ids]
    cand = [_score(i, passed=0.0 if i in onprem else 1.0) for i in ids]
    return ids, keys, base, cand


def test_by_default_compiled_groups_are_shown_not_judged():
    ids, keys, base, cand = _differing()
    tag_only = _run(base, cand, _keys(ids), tolerances={"pass_rate": 0.05})
    doc = _run(base, cand, keys, tolerances={"pass_rate": 0.05})
    assert doc["verdict"] == tag_only["verdict"]
    assert doc["exit_code"] == tag_only["exit_code"]
    assert doc["judged"] == tag_only["judged"]
    assert doc["regressed"] == tag_only["regressed"]
    assert doc["inconclusive"] == tag_only["inconclusive"]
    assert "judge_compiled_groups" not in doc["plan"]
    block = doc["groups"]["compiled_placement"]["onprem_only"]
    assert block["judged"] is False
    assert block["metrics"]["pass_rate"]["state"] == "not_checked"
    assert block["metrics"]["pass_rate"]["worsening"] == pytest.approx(1.0)
    assert "shown, not judged" in render_check(doc)


def test_the_flag_judges_the_compiled_groups():
    ids, keys, base, cand = _differing()
    plain = _run(base, cand, keys, tolerances={"pass_rate": 0.05})
    flagged = _run(base, cand, keys, tolerances={"pass_rate": 0.05},
                   judge_compiled_groups=True)
    assert flagged["plan"]["judge_compiled_groups"] is True
    assert flagged["judged"]["figures"] > plain["judged"]["figures"]
    assert {"scope": "compiled_placement=onprem_only", "metric": "pass_rate",
            "state": "regressed"} in flagged["regressed"]
    assert "judged" not in flagged["groups"]["compiled_placement"]["onprem_only"]


@pytest.mark.parametrize("candidate_pass", [1.0, 0.0])
def test_one_figure_holm_and_uncorrected_agree(candidate_pass):
    """With one judged figure (one metric, groups below the minimum) Holm is
    the uncorrected rule: same verdict, same states."""
    ids = _ids(10)
    keys = {i: {"placement": i, "protection": i, "application": i, "workload": i}
            for i in ids}                                    # every group has 1 case
    base = [_score(i) for i in ids]
    cand = [_score(i, passed=candidate_pass if n < 5 else 1.0) for n, i in enumerate(ids)]
    plain = _run(base, cand, keys, tolerances={"pass_rate": 0.05})
    holm = _run(base, cand, keys, tolerances={"pass_rate": 0.05}, correction="holm")
    assert plain["judged"]["figures"] == holm["judged"]["figures"] == 1
    assert plain["verdict"] == holm["verdict"]
    assert plain["overall"]["pass_rate"]["state"] == holm["overall"]["pass_rate"]["state"]
    assert holm["judged"]["holm_demoted"] == 0
