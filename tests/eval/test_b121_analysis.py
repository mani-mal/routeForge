"""B121 analysis script (`scripts/b121_analysis.py`) on synthetic fixtures.

Protocol: docs/research/switchyard-vs-cheap-protocol.md (§4 gates, §5 cost views, §6.2
trial stop rules, §6.7 + §5a failure classes, §7 validity, §9 item 3a isolation).
"""
from __future__ import annotations

import copy
import importlib.util
import json
import math
import random
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
FIX = ROOT / "tests" / "eval" / "fixtures" / "b121"


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


ba = _load("b121_analysis", ROOT / "scripts" / "b121_analysis.py")
build = _load("b121_fixture_build", FIX / "build.py")

FAST = ["--replicates", "2000"]  # non-verdict tests; stamps "not the pre-registered B"


def run(tmp_path: Path, mode: str, rows, recs, *extra, columns=None, name="in"):
    paths = build.write(tmp_path / name, rows, recs, columns=columns)
    out = tmp_path / f"{name}-out"
    argv = ["--mode", mode, "--devfoundry", str(paths["devfoundry"]),
            "--outcomes", str(paths["outcomes"]), "--config-snapshot", str(paths["snapshot"]),
            "--out", str(out), *extra]
    return ba.main(argv), out


PLAN_SEED = "12345"


def full(tmp_path, rows, recs, *extra, **kw):
    if "--seed" not in extra:
        extra = (*extra, "--seed", PLAN_SEED)
    code, out = run(tmp_path, "full", rows, recs, *extra, **kw)
    return code, json.loads((out / "report.json").read_text())


def scen(name):
    return build.scenario(build.N, *build.SCENARIOS[name])


def row(rows, spec, arm):
    return next(r for r in rows if r["spec_id"] == spec and r["arm"] == arm)


def fail_row(r, category, reason="", cls="agent", platform=None):
    r.update(validation_attempt1="failed", scripted_check="failed", failure_category=category,
             failure_reason=reason, failure_class=cls, failure_class_platform=platform or cls,
             final_state="failed")


# ------------------------------------------------------------------ verdicts (B = 20 000)

def test_clear_d_win_escalation_pays(tmp_path):
    code, rep = full(tmp_path, *scen("d_win"))
    assert code == 0
    assert rep["verdict"] == "ESCALATION PAYS"
    assert rep["gates"]["gate1"]["pass"] and rep["gates"]["gate2"]["pass"]
    assert rep["gates"]["gate1"]["D_minus_A_pp"] == pytest.approx(30.0)
    assert rep["gates"]["gate1"]["ci90_pp"][0] > 0
    assert rep["bootstrap"] == {"B": 20000, "seed": 12345, "level": 0.9, "export_seed": "12345"}
    assert (tmp_path / "in-out" / "report.md").read_text().count("ESCALATION PAYS") >= 1


def test_clear_null_is_cheap_only(tmp_path):
    code, rep = full(tmp_path, *scen("null"))
    assert code == 0
    assert rep["gates"]["gate1"]["D_minus_A_pp"] == pytest.approx(0.0)
    assert rep["gates"]["gate1"]["ci90_pp"][1] < 10
    assert rep["verdict"] == "CHEAP-ONLY"


def test_a_rate_outside_band_is_inconclusive(tmp_path):
    code, rep = full(tmp_path, *scen("a_saturated"))
    assert code == 0
    assert rep["verdict"] == "INCONCLUSIVE"
    assert any("outside 45%-75%" in v for v in rep["validity_rules_fired"])


def test_sensitivity_views_and_secondary_present(tmp_path):
    _, rep = full(tmp_path, *scen("d_win"), *FAST)
    views = rep["sensitivity"]["views"]
    assert set(views) == {"warm_prefix", "cold_on_switch", "s5e_gateway_infra_as_failure",
                          "mechanical_rule_failed-only"}
    # Discounts favour D in warm prefix more than in cold-on-switch; recorded is least favourable.
    assert views["warm_prefix"]["gate2"]["V_usd_per_task"] > views["cold_on_switch"]["gate2"]["V_usd_per_task"] \
        > rep["gates"]["gate2"]["V_usd_per_task"]
    src = rep["sensitivity"]["cost_views"]["prefix_sources_by_arm"]
    assert src["D"]["cold_after_switch"] == 40 and src["A"]["estimated"] == 80
    sw = rep["secondary"]["D_tier_switches"]
    assert sw["total"] == 40 and sw["policy_simulate_cross_check"]["agrees"] is True
    assert rep["counterfactual_production_floors"]["A"]["floored_to_mid"] == 40
    assert rep["s5g_cross_traffic"]["nonstudy_calls_ge50k"] == 1
    assert set(rep["secondary"]["by_workload"]) == {"issue-resolver", "ci-repair"}


def test_deterministic_with_seed(tmp_path):
    rows, recs = scen("null")
    _, r1 = full(tmp_path, rows, recs, *FAST, "--seed", "7", name="a")
    _, r2 = full(tmp_path, rows, recs, *FAST, "--seed", "7", name="b")
    _, r3 = full(tmp_path, rows, recs, *FAST, "--seed", "8", name="c")
    assert r1 == r2
    assert r1["bootstrap"]["seed"] == 7
    assert r1["gates"]["implied_k"]["ci90"] != r3["gates"]["implied_k"]["ci90"]


def test_advisor_fallback_over_5_percent_is_inconclusive(tmp_path):
    rows, recs = scen("d_win")
    d = [o for o in recs if o["application_id"] == "b121-d-switchyard"]
    for o in d[: len(d) // 10]:
        o["switchyard_fallback_cause"] = "timeout"
    _, rep = full(tmp_path, rows, recs, *FAST)
    assert rep["verdict"] == "INCONCLUSIVE"
    assert any("fallback share" in v for v in rep["validity_rules_fired"])


# ------------------------------------------------------------------ §5a mapping

@pytest.mark.parametrize("category,reason,state,expected", [
    ("agent_error", "agent.error HTTP 503 from gateway", "failed", ("infra", "agent_error_http_503")),
    ("agent_error", "agent.error HTTP 429 rate limited", "failed", ("infra", "agent_error_http_429")),
    ("agent_error", "429 insufficient_quota", "failed", ("infra", "credential_cap_429")),
    ("agent_error", "model returned malformed tool call", "failed", ("agent", "category:agent_error")),
    ("unknown", "worker_lost during attempt", "failed", ("infra", "state:worker_lost")),
    ("provider_unavailable", "", "failed", ("infra", "category:provider_unavailable")),
    ("environment", "", "failed", ("infra", "category:environment")),
    ("timeout", "timed out after 1800 s", "failed", ("agent", "category:timeout")),
    ("output_truncated", "", "failed", ("agent", "category:output_truncated")),
    ("budget_exhausted", "", "failed", ("agent", "category:budget_exhausted")),
    ("policy_denied", "guard_refused:R3", "failed", ("agent", "guard_refused")),
    ("policy_denied", "denied by admission", "failed", ("infra", "policy_denied")),
    ("validation_failure", "repair_not_offered: diagnosis=not_repairable", "failed",
     ("agent", "repair_not_offered_diagnosis")),
    ("validation_failure", "repair_not_offered: system=queue", "failed",
     ("infra", "repair_not_offered_system")),
    ("something_new", "", "failed", ("infra", "unmapped")),
    ("none", "", "awaiting_review", ("none", "completed")),
    ("none", "", "cancelled", ("infra", "unmapped")),
])
def test_failure_class_mapping(category, reason, state, expected):
    r = {"failure_category": category, "failure_reason": reason, "failure_evidence": "",
         "final_state": state, "failure_class": "agent"}
    assert ba.map_failure_class(r) == expected


def test_amendment_budget_no_eligible_is_agent():
    budget = {"status": "no_eligible", "rejected": [{"name": "inkling-2-mini", "code": None}]}
    assert ba.is_budget_no_eligible(budget)
    assert ba.mechanical_class([budget]) == ("agent", "outcome:no_eligible_budget")


@pytest.mark.parametrize("rejected", [[{"name": "x", "code": "residency"}],
                                      [{"name": "x", "code": None}, {"name": "y", "code": "region_not_allowed"}],
                                      []])
def test_other_no_eligible_stays_infra(rejected):
    o = {"status": "no_eligible", "rejected": rejected}
    assert not ba.is_budget_no_eligible(o)
    assert ba.mechanical_class([o]) == ("infra", "outcome:no_eligible")


def test_mechanical_rule_reads_only_routeforge_rows():
    assert ba.mechanical_class([{"status": "backend_failed"}]) == ("infra", "outcome:backend_failed")
    assert ba.mechanical_class([{"status": "at_capacity"}])[0] == "infra"
    assert ba.mechanical_class([{"status": "ok"}, {"status": "context_overflow"}]) == (None, None)


def _backend_failed_row(sess, app):
    return {**_no_eligible_row(sess, app, []), "status": "backend_failed", "request_id": "req-" + "e" * 32}


def test_mechanical_rule_applies_to_passed_sessions_too(tmp_path):
    # Review I1: S000/D passed but its session shows a 502: the spec is excluded anyway.
    rows, recs = scen("d_win")
    recs.append(_backend_failed_row("att-S000-D", "b121-d-switchyard"))
    _, rep_ = full(tmp_path, rows, recs, *FAST)
    assert rep_["excluded_specs"]["S000"] == ["D:infra"]
    assert rep_["passed_sessions_with_infra_evidence"] == ["S000/D"]
    assert rep_["failure_classes"]["S000/D"]["mechanical_cause"] == "outcome:backend_failed"


def _no_eligible_row(sess, app, rejected):
    return {"request_id": "req-" + "f" * 32, "application_id": app, "session": sess,
            "ts": build.BASE.isoformat(), "status": "no_eligible", "chosen": None, "attempts": [],
            "eligible": [], "rejected": rejected, "cost_usd": 0.0, "latency_ms": 10.0,
            "prompt_tokens": 0, "completion_tokens": 0, "onprem_only": True,
            "risk_class": "low", "floor_risk_class": "low", "detected_entity_types": []}


def test_budget_no_eligible_end_to_end_keeps_the_spec(tmp_path):
    rows, recs = scen("d_win")  # S030 A failed (A passes 0..23)
    recs.append(_no_eligible_row("att-S030-A", "b121-a-cheap", [{"name": build.CHEAP, "code": None}]))
    _, rep = full(tmp_path, rows, recs, *FAST)
    assert "S030" not in rep["excluded_specs"]
    assert rep["failure_classes"]["S030/A"]["mechanical"] == "agent"


def test_eligibility_no_eligible_end_to_end_drops_the_spec(tmp_path):
    rows, recs = scen("d_win")
    recs.append(_no_eligible_row("att-S030-A", "b121-a-cheap", [{"name": build.CHEAP, "code": "residency"}]))
    _, rep = full(tmp_path, rows, recs, *FAST)
    assert rep["excluded_specs"]["S030"] == ["A:infra"]
    assert "S030/A" in rep["class_disagreements"]
    assert all(rep["secondary"]["overall"][a]["n"] == 39 for a in ("A", "D", "B"))


def test_credential_cap_429_drops_the_spec_from_every_arm(tmp_path):
    rows, recs = scen("d_win")
    fail_row(row(rows, "S005", "D"), "agent_error", "HTTP 429 insufficient_quota x-should-retry: false",
             cls="infra", platform="agent")
    _, rep = full(tmp_path, rows, recs, *FAST)
    assert rep["credential_cap_dropped_specs"] == ["S005"]
    assert "D:credential_cap_429" in rep["excluded_specs"]["S005"]
    assert rep["included_specs"] == 39
    assert all(rep["secondary"]["overall"][a]["n"] == 39 for a in ("A", "D", "B"))
    # Still dropped in the §5e view, although its platform class is not infra.
    assert "S005" in rep["sensitivity"]["s5e_still_excluded"]
    assert rep["sensitivity"]["views"]["s5e_gateway_infra_as_failure"]["specs"] == 39


def test_s5e_view_scores_gateway_infra_as_failure(tmp_path):
    rows, recs = scen("d_win")
    # Gateway stall: export class infra, platform view agent (B109 §5e shape).
    fail_row(row(rows, "S000", "D"), "timeout", "timed out after 1800 s", cls="infra", platform="agent")
    _, rep = full(tmp_path, rows, recs, *FAST)
    assert "S000" in rep["excluded_specs"]
    e = rep["sensitivity"]["views"]["s5e_gateway_infra_as_failure"]
    assert e["specs"] == 40
    assert e["s_D"] == pytest.approx(35 / 40)  # S000/D scored a failure


# ------------------------------------------------------------------ isolation (§9 item 3a)

@pytest.mark.parametrize("value", ["in-process: unittest runner", "none", "", "  ", "Bwrap: x",
                                   "sandbox bwrap"])
def test_rows_not_under_full_isolation_are_excluded_and_counted(tmp_path, value):
    rows, recs = scen("d_win")
    row(rows, "S010", "B")["scripted_check_isolation"] = value
    _, rep = full(tmp_path, rows, recs, *FAST)
    assert rep["isolation_excluded_specs"] == ["S010"]
    assert rep["excluded_specs"]["S010"] == ["B:not_isolated"]
    assert rep["included_specs"] == 39


def test_missing_isolation_column_refuses(tmp_path, capsys):
    rows, recs = scen("d_win")
    cols = [c for c in build.COLUMNS if c not in ("scripted_check_isolation", "manual_review", "manual_verdict")]
    code, out = run(tmp_path, "full", rows, recs, *FAST, columns=cols)
    assert code == 2
    assert "scripted_check_isolation" in capsys.readouterr().err
    assert not (out / "report.json").exists()


def test_missing_isolation_column_with_flag_is_stamped(tmp_path):
    rows, recs = scen("d_win")
    cols = [c for c in build.COLUMNS if c not in ("scripted_check_isolation", "manual_review", "manual_verdict")]
    code, rep = full(tmp_path, rows, recs, "--allow-missing-isolation", columns=cols)
    assert code == 0
    assert rep["stamp"] == "NOT ISOLATED, not valid for a verdict"
    assert rep["verdict"] == "INCONCLUSIVE"
    assert "NOT ISOLATED" in (tmp_path / "in-out" / "report.md").read_text()


def test_missing_required_column_fails_loudly(tmp_path, capsys):
    rows, recs = scen("null")
    cols = [c for c in build.COLUMNS if c != "failure_class_platform"]
    code, _ = run(tmp_path, "full", rows, recs, columns=cols)
    assert code == 1
    assert "failure_class_platform" in capsys.readouterr().err


def test_constraint_violation_exits_4(tmp_path):
    rows, recs = scen("d_win")
    a = next(o for o in recs if o["application_id"] == "b121-a-cheap")
    a["chosen"] = a["attempts"][0] = "openrouter-mid"
    code, rep = full(tmp_path, rows, recs, *FAST)
    assert code == 4 and rep["verdict"] == "INCONCLUSIVE"
    assert rep["constraint_violations"]["violations"][0]["request_id"] == a["request_id"]


# ------------------------------------------------------------------ trial mode (§6.2)

def trial_inputs():
    return build.scenario(10, *build.TRIAL, trial=10)


def trial(tmp_path, rows, recs, *extra, name="t"):
    code, out = run(tmp_path, "trial", rows, recs, *extra, name=name)
    return code, json.loads((out / "trial.json").read_text())


def test_committed_trial_fixture_is_current(tmp_path):
    rows, recs = trial_inputs()
    paths = build.write(tmp_path / "regen", rows, recs)
    for k in ("devfoundry", "outcomes"):
        assert paths[k].read_text() == (FIX / "trial" / paths[k].name).read_text()


def test_trial_go_when_no_rule_fires(tmp_path, capsys):
    argv = ["--mode", "trial", "--devfoundry", str(FIX / "trial" / "devfoundry.csv"),
            "--outcomes", str(FIX / "trial" / "outcomes.ndjson")]
    assert ba.main(argv) == 0
    out = capsys.readouterr().out
    assert "A success: 6/10" in out and "GO" in out


def _fires(rep):
    return [k for k, v in rep["stop_rules"].items() if v["fires"]]


def test_stop_projected_total_over_500(tmp_path):
    code, rep = trial(tmp_path, *trial_inputs(), "--calibration-spent", "450")
    assert code == 3 and _fires(rep) == ["projected_total_over_500"]


def test_stop_arm_over_cap(tmp_path):
    rows, recs = trial_inputs()
    for o in recs:
        if o["application_id"] == "b121-b-capable":
            o["cost_usd"] *= 8  # B: ~$370 projected > $320 cap; total stays < $500
    code, rep = trial(tmp_path, rows, recs)
    assert code == 3 and _fires(rep) == ["arm_projection_over_cap"]
    assert rep["stop_rules"]["arm_projection_over_cap"]["arms"] == ["B"]


@pytest.mark.parametrize("a_pass", [{0, 1, 2, 3}, {0, 1, 2, 3, 4, 5, 6, 7}])
def test_stop_a_outside_band(tmp_path, a_pass):
    code, rep = trial(tmp_path, *build.scenario(10, a_pass, *build.TRIAL[1:], trial=10))
    assert code == 3 and _fires(rep) == ["A_success_outside_45_75"]


def test_stop_lab_time_over_30h(tmp_path):
    code, rep = trial(tmp_path, *build.scenario(10, *build.TRIAL, trial=10, arm_minutes=8))
    assert code == 3 and _fires(rep) == ["projected_lab_time_over_30h"]
    assert rep["projected_lab_hours"] == pytest.approx(40.0)


def test_stop_constraint_violation(tmp_path):
    rows, recs = trial_inputs()
    a = next(o for o in recs if o["application_id"] == "b121-a-cheap")
    a["chosen"] = a["attempts"][0] = build.CAPABLE  # A may only use the cheap model
    code, rep = trial(tmp_path, rows, recs)
    assert code == 3 and _fires(rep) == ["constraint_violation"]


def test_stop_credential_cap(tmp_path):
    rows, recs = trial_inputs()
    fail_row(row(rows, "S004", "B"), "agent_error", "429 insufficient_quota", cls="infra")
    code, rep = trial(tmp_path, rows, recs)
    assert code == 3 and _fires(rep) == ["credential_cap_429"]
    assert rep["excluded_specs_total"] == 1 and rep["stop_rules"]["credential_cap_429"]["count"] == 1
    assert "S004" not in json.dumps(rep)


# ------------------------------------------------------------------ sealing (review C1, I8)

#: Every non-infra, evaluable way a D or B row can encode its verdict, manual review
#: included (flagged with a verdict, or unflagged with a stray one). None of them may change
#: any trial output: not the exclusions, not A's rate, not a byte of any file. A flagged row
#: with NO verdict excludes the spec from every arm by rule (Update 3); that is checked in
#: `test_trial_pending_manual_review_shows_only_an_unlabelled_total`.
VERDICT_ENCODINGS = [
    dict(validation_attempt1="passed", scripted_check="passed", failure_class="none",
         failure_class_platform="none", failure_category="", failure_reason="", failure_evidence="",
         final_state="awaiting_review", manual_review="", manual_verdict="failed"),
    dict(validation_attempt1="passed", scripted_check="passed", failure_class="none",
         failure_class_platform="none", failure_category="none", failure_reason="",
         failure_evidence="validation=passed", final_state="completed", manual_review="touches LRUCache.__contains__", manual_verdict="passed"),
    dict(validation_attempt1="passed", scripted_check="failed", failure_class="agent",
         failure_class_platform="agent", failure_category="validation_failure",
         failure_reason="hidden tests failed", failure_evidence="", final_state="failed",
         manual_review="touches LRUCache.__contains__", manual_verdict="failed"),
    dict(validation_attempt1="failed", scripted_check="", failure_class="agent",
         failure_class_platform="infra", failure_category="agent_error",
         failure_reason="agent.error HTTP 503", failure_evidence="expected 200, got 500",
         final_state="failed", manual_review="", manual_verdict="passed"),
    dict(validation_attempt1="", scripted_check="", failure_class="agent", failure_class_platform="agent",
         failure_category="", failure_reason="", failure_evidence="", final_state="", manual_review="touches LRUCache.__contains__", manual_verdict="failed"),
    dict(validation_attempt1="failed", scripted_check="failed", failure_class="agent",
         failure_class_platform="none", failure_category="something_unmapped",
         failure_reason="worker_lost? no", failure_evidence="512 tests", final_state="weird_state",
         manual_review="", manual_verdict="not-a-verdict"),  # stray on an unflagged row: ignored
    dict(validation_attempt1="failed", scripted_check="passed", failure_class="none",
         failure_class_platform="agent", failure_category="timeout", failure_reason="timed out",
         failure_evidence="", final_state="failed", manual_review="", manual_verdict="failed"),
]


def _vary(rows, seed, arms=("D", "B")):
    rng = random.Random(seed)
    rows = copy.deepcopy(rows)
    for r in rows:
        if r["arm"] in arms:
            r.update(rng.choice(VERDICT_ENCODINGS))
    return rows


def _outputs(tmp_path, rows, recs, name, capsys, *extra):
    code, out = run(tmp_path, "trial", rows, recs, *extra, name=name)
    stdout = capsys.readouterr().out
    files = {p.name: p.read_bytes() for p in sorted(out.iterdir())}
    return code, stdout, files


def _committed_trial():
    """The committed trial fixture, read back from disk (the leak reproduced on it)."""
    import csv as _csv
    rows = list(_csv.DictReader((FIX / "trial" / "devfoundry.csv").read_text().splitlines()))
    recs = [json.loads(l)["outcome"] for l in (FIX / "trial" / "outcomes.ndjson").read_text().splitlines()]
    return rows, recs


@pytest.mark.parametrize("variant", range(12))
def test_trial_output_is_byte_identical_whatever_d_and_b_verdicts_are(tmp_path, capsys, variant):
    rows, recs = _committed_trial()
    assert any(r["failure_category"] == "" for r in rows)  # the C1 encoding is in the fixture
    base = _outputs(tmp_path, rows, recs, "base", capsys)
    other = _outputs(tmp_path, _vary(rows, variant), recs, f"v{variant}", capsys)
    assert base == other
    assert sorted(base[2]) == ["trial.json"]
    assert base[0] == 0 and "A success: 6/10" in base[1]


def test_trial_never_prints_sealed_values(tmp_path, capsys):
    rows, recs = _committed_trial()
    code, stdout, files = _outputs(tmp_path, rows, recs, "s", capsys)
    for text in (stdout, files["trial.json"].decode()):
        for sealed in ("9/10", "8/10", "s_D", "D_success", "B_success", "success_rate"):
            assert sealed not in text
        assert "gate" not in text.lower()


def test_varying_a_does_change_trial_output(tmp_path, capsys):
    # The invariance test above can see a leak: varying A (unsealed) changes the output.
    rows, recs = _committed_trial()
    base = _outputs(tmp_path, rows, recs, "base", capsys)
    other = _outputs(tmp_path, _vary(rows, 1, arms=("A",)), recs, "a", capsys)
    assert base[1] != other[1]


def test_sealed_rows_keep_only_whitelisted_columns():
    rows, _ = _committed_trial()
    sealed = ba.seal(copy.deepcopy(rows))
    for r in sealed:
        if r["arm"] != "A":
            assert set(r) <= set(ba.SEAL_KEEP) | {"validation_attempt1", "scripted_check", "final_state",
                                                  "failure_category", "failure_reason", "failure_evidence",
                                                  "failure_class", "failure_class_platform", "_sealed"}
            assert r["validation_attempt1"] == r["scripted_check"] == "sealed"
            assert "manual_review" not in r and "manual_verdict" not in r and "status" not in r
            with pytest.raises(AssertionError):
                ba.map_failure_class(r)


# ------------------------------------------------------------------ review I2-I6

def test_http_regex_reads_failure_reason_only():
    base = {"failure_category": "agent_error", "final_state": "failed", "failure_class": "agent"}
    assert ba.map_failure_class({**base, "failure_reason": "tests failed",
                                 "failure_evidence": "expected 200, got 500 at line 503"})[0] == "agent"
    assert ba.map_failure_class({**base, "failure_reason": "512 tests failed",
                                 "failure_evidence": ""})[0] == "agent"
    assert ba.map_failure_class({**base, "failure_reason": "agent.error HTTP 502",
                                 "failure_evidence": ""}) == ("infra", "agent_error_http_502")


def test_mapping_never_makes_a_passed_row_infra(tmp_path):
    rows, recs = scen("d_win")
    row(rows, "S001", "A").update(failure_category="none", final_state="ci_repair_done")
    _, rep_ = full(tmp_path, rows, recs, *FAST)
    assert "S001" not in rep_["excluded_specs"]
    assert rep_["classification_flags"]["S001/A"] == ["mapped_infra_on_passed_row:unmapped",
                                                       "unmapped_category_or_state"]
    assert rep_["unmapped_rows"] == ["S001/A"]


def test_unmapped_failure_is_infra_and_listed(tmp_path):
    rows, recs = scen("d_win")
    fail_row(row(rows, "S030", "A"), "brand_new_category")
    _, rep_ = full(tmp_path, rows, recs, *FAST)
    assert rep_["excluded_specs"]["S030"] == ["A:infra"]
    assert rep_["unmapped_rows"] == ["S030/A"]
    assert "Unmapped failure rows: 1" in (tmp_path / "in-out" / "report.md").read_text()


def test_full_mode_requires_the_plan_seed(tmp_path, capsys):
    rows, recs = scen("null")
    paths = build.write(tmp_path / "x", rows, recs)
    code = ba.main(["--mode", "full", "--devfoundry", str(paths["devfoundry"]),
                    "--outcomes", str(paths["outcomes"])])
    assert code == 1 and "--seed is required" in capsys.readouterr().err


def test_seed_differing_from_export_is_noted(tmp_path):
    _, rep_ = full(tmp_path, *scen("null"), *FAST, "--seed", "999")
    assert rep_["bootstrap"]["seed"] == 999 and "differs" in rep_["seed_note"]


@pytest.mark.parametrize("col,value", [("scripted_check", "Passed"), ("validation_attempt1", "pass"),
                                       ("failure_class", "Infra"), ("failure_class_platform", "x"),
                                       ("attempt_count", "two"), ("attempt_count", "0"),
                                       ("seed", "abc")])
def test_values_outside_their_sets_fail_loudly(tmp_path, capsys, col, value):
    rows, recs = scen("null")
    row(rows, "S003", "D")[col] = value
    code, _ = run(tmp_path, "full", rows, recs, "--seed", PLAN_SEED)
    assert code == 1 and col in capsys.readouterr().err


def test_attempt_count_above_one_fires_a_validity_rule(tmp_path):
    rows, recs = scen("d_win")
    row(rows, "S003", "D")["attempt_count"] = "2"
    _, rep_ = full(tmp_path, rows, recs)
    assert rep_["multi_attempt_rows"] == ["S003/D"]
    assert rep_["verdict"] == "INCONCLUSIVE"


def _ok_row(sess, app, cost, ts=None):
    return {"request_id": f"req-orphan-{sess}-{cost}", "application_id": app,
            "session": sess, "ts": ts or (build.BASE + build.timedelta(minutes=3)).isoformat(),
            "status": "ok", "chosen": build.CAPABLE, "attempts": [build.CAPABLE], "eligible": [build.CAPABLE],
            "rejected": [], "cost_usd": cost, "latency_ms": 100.0, "prompt_tokens": 10,
            "completion_tokens": 1, "onprem_only": True, "risk_class": "low", "floor_risk_class": "low",
            "detected_entity_types": []}


def test_orphan_rows_are_counted_and_flagged(tmp_path):
    rows, recs = scen("d_win")
    recs.append(_ok_row("att-not-exported", "b121-b-capable", 1.5))
    recs.append(_ok_row(None, "b121-d-switchyard", 0.004))
    recs.append(_ok_row("att-late", "b121-a-cheap", 2.0, ts="2027-02-01T00:00:00+00:00"))
    _, rep_ = full(tmp_path, rows, recs, *FAST)
    o = rep_["orphan_outcome_rows"]
    assert o["by_app"]["b121-b-capable"]["in_window"] == {"rows": 1, "cost_usd": 1.5}
    assert o["by_app"]["b121-d-switchyard"]["no_session_rows"] == 1
    assert o["by_app"]["b121-a-cheap"]["outside_window"] == {"rows": 1, "cost_usd": 2.0}
    assert o["flagged_apps"] == ["b121-b-capable"]  # D's 0.4 cent is within the tolerance


def test_rows_of_another_label_are_not_orphans(tmp_path):
    rows, recs = scen("d_win")
    cal = copy.deepcopy(row(rows, "S000", "B"))
    cal.update(run_label="b121-calibration", attempt_ids="att-cal-1", attempt1_id="att-cal-1", spec_id="C001")
    rows.append(cal)
    recs.append(_ok_row("att-cal-1", "b121-b-capable", 0.7))
    _, rep_ = full(tmp_path, rows, recs, *FAST)
    o = rep_["orphan_outcome_rows"]["by_app"]["b121-b-capable"]
    assert o["other_label"] == {"rows": 1, "cost_usd": 0.7} and o["in_window"]["rows"] == 0
    assert rep_["ignored_rows"] == {"b121|b121-calibration": 1}


def test_a_session_shared_by_two_attempts_fails(tmp_path, capsys):
    rows, recs = scen("null")
    row(rows, "S001", "D").update(attempt_ids="att-S000-D", attempt1_id="att-S000-D")
    code, _ = run(tmp_path, "full", rows, recs, "--seed", PLAN_SEED)
    assert code == 1 and "belongs to two attempts" in capsys.readouterr().err


def test_reconciliation_absent_is_stated(tmp_path):
    _, rep_ = full(tmp_path, *scen("null"), *FAST)
    assert rep_["s5_1_reconciliation"]["checked"] is False
    assert "not done" in (tmp_path / "in-out" / "report.md").read_text()


def test_reconciliation_reports_mismatch_beyond_tolerance(tmp_path):
    rows, recs = scen("null")
    totals = {a: sum(o["cost_usd"] for o in recs if o["application_id"] == app) for a, app in build.APP.items()}
    spend = tmp_path / "spend.json"
    spend.write_text(json.dumps({"A": totals["A"] + 0.005, "D": totals["D"], "b121-b-capable": totals["B"] + 5}))
    usage = tmp_path / "usage.csv"
    usage.write_text("application_id,cost_usd\n" + "".join(
        f"{app},{totals[a]}\n" for a, app in build.APP.items()))
    _, rep_ = full(tmp_path, rows, recs, *FAST, "--token-spend", str(spend), "--usage-export", str(usage))
    r = rep_["s5_1_reconciliation"]
    assert r["checked"] and r["mismatched_arms"] == ["B"]
    assert r["by_arm"]["A"]["token_spent_agrees"] is True  # half a cent: within tolerance
    assert r["by_arm"]["B"]["usage_records_agrees"] is True


def test_spec_under_two_labels_fails_unless_trial_excluded(tmp_path, capsys):
    rows, recs = scen("null")
    dup = copy.deepcopy([r for r in rows if r["spec_id"] == "S000"])
    for r in dup:
        r.update(run_label="r1", attempt_ids=r["attempt_ids"] + "-rerun",
                 attempt1_id=r["attempt1_id"] + "-rerun")
    rows += dup
    code, _ = run(tmp_path, "full", rows, recs, "--seed", PLAN_SEED, name="a")
    assert code == 1 and "--exclude-trial" in capsys.readouterr().err
    code, _ = run(tmp_path, "full", rows, recs, "--seed", PLAN_SEED, "--exclude-trial", *FAST, name="b")
    assert code == 0


def test_expect_plan_sha256(tmp_path, capsys):
    rows, recs = scen("null")
    code, _ = run(tmp_path, "full", rows, recs, "--seed", PLAN_SEED, "--expect-plan-sha256", "cd" * 32)
    assert code == 1 and "plan_sha256" in capsys.readouterr().err


# ------------------------------------------------------------------ manual review (Update 2)

FLAG = "touches LRUCache.__contains__"


def test_success_rule_for_flagged_and_unflagged_rows():
    base = {"validation_attempt1": "passed", "scripted_check": "passed", "manual_review": "", "manual_verdict": ""}
    assert ba.success(base)
    assert not ba.success({**base, "scripted_check": "failed"})
    # Flagged, case 1: everything passed -> success.
    assert ba.success({**base, "manual_review": FLAG, "manual_verdict": "passed"})
    # ...but the scripted check still has to pass (Update 3), and so does validation.
    assert not ba.success({**base, "scripted_check": "failed", "manual_review": FLAG, "manual_verdict": "passed"})
    assert not ba.success({**base, "validation_attempt1": "failed", "manual_review": FLAG,
                           "manual_verdict": "passed"})
    # Flagged, case 2: failed -> the row fails.
    assert not ba.success({**base, "manual_review": FLAG, "manual_verdict": "failed"})
    # Flagged, case 3: "" -> not evaluable (excluded, see the end-to-end tests).
    assert ba.manual_pending({**base, "manual_review": FLAG})
    assert ba.manual_pending({**base, "manual_review": "  "})  # N2: any non-empty value is flagged
    # Unflagged: a stray verdict is ignored.
    assert ba.success({**base, "manual_verdict": "failed"})
    assert not ba.manual_pending({**base, "manual_verdict": ""})


def test_flagged_row_with_any_other_verdict_refuses_the_file(tmp_path, capsys):
    # Flagged, case 4.
    rows, recs = scen("null")
    row(rows, "S003", "D").update(manual_review=FLAG, manual_verdict="Passed")
    code, _ = run(tmp_path, "full", rows, recs, "--seed", PLAN_SEED)
    assert code == 1 and "file refused" in capsys.readouterr().err


def test_stray_verdict_on_unflagged_row_is_ignored(tmp_path):
    rows, recs = scen("d_win")
    row(rows, "S003", "D")["manual_verdict"] = "failed"        # D passed S003
    row(rows, "S004", "A")["manual_verdict"] = "garbage-value"  # not even a valid value
    code, rep_ = full(tmp_path, rows, recs, *FAST)
    assert code == 0 and rep_["included_specs"] == 40
    assert rep_["gates"]["s_D"] == pytest.approx(36 / 40) and rep_["gates"]["s_A"] == pytest.approx(24 / 40)


def test_flagged_row_without_verdict_is_excluded_and_counted(tmp_path):
    rows, recs = scen("d_win")
    row(rows, "S002", "B")["manual_review"] = FLAG
    _, rep_ = full(tmp_path, rows, recs, *FAST)
    assert rep_["manual_review_excluded_specs"] == ["S002"]
    assert rep_["excluded_specs"]["S002"] == ["B:manual_review_pending"]
    assert rep_["included_specs"] == 39
    assert "Manual review pending (flagged, no manual verdict; excluded): 1 spec(s)" in \
        (tmp_path / "in-out" / "report.md").read_text()


def test_manual_verdict_decides_a_flagged_row(tmp_path):
    rows, recs = scen("d_win")
    row(rows, "S002", "D").update(manual_review=FLAG, manual_verdict="failed")  # check said passed
    row(rows, "S037", "D").update(manual_review=FLAG, manual_verdict="passed", validation_attempt1="passed",
                                  scripted_check="passed")  # was a D failure; flagged and passed now
    row(rows, "S036", "D").update(manual_review=FLAG, manual_verdict="passed", validation_attempt1="passed",
                                  scripted_check="failed")  # a manual pass cannot rescue a failed check
    row(rows, "S031", "D").update(manual_review=FLAG, manual_verdict="")
    _, rep_ = full(tmp_path, rows, recs, *FAST)
    assert rep_["manual_columns_present"] is True
    assert rep_["manual_review_excluded_specs"] == ["S031"]
    assert rep_["gates"]["s_D"] == pytest.approx(35 / 39)  # S002 fails, S037 passes, S036 still fails, S031 out
    assert rep_["secondary"]["manual_review_rows_per_arm"]["D"] == 3  # S002, S036, S037; S031 is excluded


def test_isolation_present_but_manual_columns_missing_fails(tmp_path, capsys):
    rows, recs = scen("null")
    cols = [c for c in build.COLUMNS if c != "manual_verdict"]
    code, _ = run(tmp_path, "full", rows, recs, "--seed", PLAN_SEED, columns=cols)
    assert code == 1 and "manual_verdict" in capsys.readouterr().err


def test_trial_pending_manual_review_shows_only_an_unlabelled_total(tmp_path, capsys):
    rows, recs = trial_inputs()
    row(rows, "S003", "D")["manual_review"] = FLAG  # flagged, no verdict: S003 out of every arm
    code, out = run(tmp_path, "trial", rows, recs, name="d")
    text = (out / "trial.json").read_text() + capsys.readouterr().out
    rep_ = json.loads((out / "trial.json").read_text())
    assert rep_["excluded_specs_total"] == 1
    assert rep_["A_success"]["n"] == 9  # paired: A's S003 is gone too
    assert "S003" not in text and "manual_review_pending" not in text and "D:infra" not in text
    # A flagged B row on another spec gives byte-identical output: the arm is not revealed.
    rows2, _ = trial_inputs()
    row(rows2, "S003", "B")["manual_review"] = FLAG
    code2, out2 = run(tmp_path, "trial", rows2, recs, name="b")
    assert (out2 / "trial.json").read_bytes() == (out / "trial.json").read_bytes()


def test_trial_excludes_a_flagged_a_row(tmp_path):
    rows, recs = trial_inputs()
    row(rows, "S000", "A")["manual_review"] = FLAG
    code, rep_ = trial(tmp_path, rows, recs)
    assert rep_["excluded_specs_total"] == 1
    assert rep_["A_success"] == {"successes": 5, "n": 9, "rate": pytest.approx(5 / 9)}


def test_trial_missing_isolation_flag_stops(tmp_path):
    rows, recs = trial_inputs()
    cols = [c for c in build.COLUMNS if c not in ("scripted_check_isolation", "manual_review", "manual_verdict")]
    code, out = run(tmp_path, "trial", rows, recs, "--allow-missing-isolation", columns=cols)
    rep_ = json.loads((out / "trial.json").read_text())
    assert code == 3 and _fires(rep_) == ["not_isolated"]


# ------------------------------------------------------------------ gates: oracle and boundaries (I7)

def _oracle(units, seed, reps, level=0.90):
    """An independent paired percentile bootstrap: whole specs, both arms together."""
    n = len(units)
    rng = random.Random(seed)
    ds, vs, ks = [], [], []
    for _ in range(reps):
        idx = [rng.randrange(n) for _ in range(n)]
        sa = sum(units[i][0] for i in idx); sd = sum(units[i][1] for i in idx)
        ca = sum(units[i][2] for i in idx); cd = sum(units[i][3] for i in idx)
        ds.append((sd - sa) / n)
        vs.append((sd - sa) / n * 20.0 - (cd - ca) / n)
        ks.append((cd / sd) / (ca / sa) if sd and sa and ca else math.inf)
    k = int(math.floor((1 - level) / 2 * reps + 1e-9))
    pick = lambda xs: (sorted(xs)[k], sorted(xs)[reps - 1 - k])  # noqa: E731
    return pick(ds), pick(vs), pick(ks)


TINY = {
    "mixed": [(1, 1, 0.10, 0.50), (0, 1, 0.20, 0.90), (0, 0, 0.10, 0.40), (1, 0, 0.30, 0.20),
              (0, 1, 0.10, 1.10), (1, 1, 0.20, 0.30), (0, 1, 0.15, 0.70), (1, 1, 0.10, 0.60)],
    "d_ahead": [(0, 1, 0.1, 0.3), (0, 1, 0.1, 0.2), (1, 1, 0.1, 0.5), (0, 0, 0.2, 0.2),
                (1, 1, 0.1, 0.1), (0, 1, 0.3, 0.9), (1, 0, 0.1, 0.4), (0, 1, 0.2, 0.2),
                (1, 1, 0.1, 0.3), (0, 1, 0.1, 0.6)],
}


@pytest.mark.parametrize("name", sorted(TINY))
def test_gates_match_an_independent_paired_bootstrap(name):
    units = TINY[name]
    g = ba.gates({"v": units}, 3, 400)["v"]
    (dlo, dhi), (vlo, vhi), (klo, khi) = _oracle(units, 3, 400)
    n = len(units)
    sa, sd = sum(u[0] for u in units), sum(u[1] for u in units)
    ca, cd = sum(u[2] for u in units), sum(u[3] for u in units)
    d = (sd - sa) / n
    assert g["gate1"]["D_minus_A_pp"] == pytest.approx(100 * d)
    assert g["gate1"]["ci90_pp"] == pytest.approx([100 * dlo, 100 * dhi])
    assert g["gate2"]["V_usd_per_task"] == pytest.approx(d * 20 - (cd - ca) / n)
    assert g["gate2"]["ci90_usd"] == pytest.approx([vlo, vhi])
    assert g["implied_k"]["point"] == pytest.approx((cd / sd) / (ca / sa))
    assert g["implied_k"]["ci90"] == pytest.approx([klo, khi])
    assert g["gate1"]["pass"] == (d >= 0.10 and dlo > 0)
    assert g["gate2"]["pass"] == (vlo > 0)
    assert g["fail_region"] == (dhi < 0.10 or vhi < 0)


def test_gate1_needs_the_point_estimate_and_the_lower_end():
    point_only = [(0, 1, 1, 1)] * 2 + [(1, 0, 1, 1)] * 1 + [(0, 0, 1, 1)] * 7  # +10 pp, lower < 0
    lower_only = [(0, 1, 1, 1)] * 9 + [(0, 0, 1, 1)] * 91                      # +9 pp, lower > 0
    g = {**ba.gates({"p": point_only}, 5, 2000), **ba.gates({"l": lower_only}, 5, 2000)}
    assert g["p"]["gate1"]["D_minus_A_pp"] == pytest.approx(10.0) and g["p"]["gate1"]["ci90_pp"][0] <= 0
    assert g["p"]["gate1"]["pass"] is False
    assert g["l"]["gate1"]["D_minus_A_pp"] == pytest.approx(9.0) and g["l"]["gate1"]["ci90_pp"][0] > 0
    assert g["l"]["gate1"]["pass"] is False


def test_boundary_point_at_10pp_lower_end_below_zero(tmp_path):
    a = set(range(20))
    d = set(range(4, 28))  # D wins 8 (20..27), A wins 4 (0..3): +10 pp exactly
    _, rep_ = full(tmp_path, *build.scenario(40, a, d, set(range(25))), *FAST)
    g = rep_["gates"]["gate1"]
    assert g["D_minus_A_pp"] == pytest.approx(10.0) and g["ci90_pp"][0] <= 0 and g["pass"] is False


def test_boundary_lower_end_above_zero_point_below_10pp(tmp_path):
    a = set(range(50))
    d = set(range(59))  # D wins 9 of 100, never loses
    _, rep_ = full(tmp_path, *build.scenario(100, a, d, set(range(60))), *FAST)
    g = rep_["gates"]["gate1"]
    assert g["D_minus_A_pp"] == pytest.approx(9.0) and g["ci90_pp"][0] > 0 and g["pass"] is False


def test_v_passes_at_20_dollars_and_would_fail_at_10(tmp_path):
    rows, recs = scen("d_win")
    for o in recs:
        if o["application_id"] == "b121-d-switchyard":
            o["cost_usd"] *= 7
    _, rep_ = full(tmp_path, rows, recs, *FAST)
    g = rep_["gates"]
    dc = g["c_D_usd"] - g["c_A_usd"]
    assert g["gate2"]["V_usd_per_task"] == pytest.approx(0.30 * 20 - dc, abs=1e-5)
    assert g["gate2"]["pass"] is True
    lo_pp = g["gate1"]["ci90_pp"][0] / 100
    assert lo_pp * 10 - dc < 0  # at $10 the same spread would put V's lower end below 0
    assert g["gate2"]["value_per_success_usd"] == 20.0


def test_success_needs_the_scripted_check(tmp_path):
    assert not ba.success({"validation_attempt1": "passed", "scripted_check": "failed"})
    rows, recs = scen("d_win")
    row(rows, "S000", "D").update(scripted_check="failed", failure_class="agent")
    _, rep_ = full(tmp_path, rows, recs, *FAST)
    assert rep_["gates"]["s_D"] == pytest.approx(35 / 40)


# ------------------------------------------------------------------ fix round 2 (N1, N2, I1 switch)

def _trial_stderr(tmp_path, rows, recs, name, capsys, *extra):
    code, _ = run(tmp_path, "trial", rows, recs, *extra, name=name)
    return code, capsys.readouterr().err


@pytest.mark.parametrize("defect", [
    {"validation_attempt1": "Passed"}, {"scripted_check": "PASS"}, {"failure_class": "Agent"},
    {"failure_class_platform": "Infra"}, {"manual_review": "touches __contains__", "manual_verdict": "ok"},
    {"attempt1_id": "att-x"}, {"attempt_count": "one"},
])
def test_trial_refusal_reveals_no_sealed_value_or_location(tmp_path, capsys, defect):
    """N1: a refusal names only the column and the problem. The same defect on D's PASSED
    rows or on D's FAILED rows gives the same stderr, with no spec id, arm or value."""
    rows, recs = trial_inputs()
    errs = []
    for which in (True, False):
        rs = copy.deepcopy(rows)
        for r in rs:
            if r["arm"] == "D" and (r["validation_attempt1"] == "passed") == which:
                r.update(defect)
        code, err = _trial_stderr(tmp_path, rs, recs, str(which), capsys)
        assert code == 1
        # Neither the old study-naming label nor the run label may appear ("'t1'" quoted:
        # a bare "t1" substring would false-positive).
        for leak in ("S00", "/D", "D/", "'D'", *[str(v) for v in defect.values()], "b121-trial", "'t1'",
                     "run_label=t1"):
            assert leak not in err
        errs.append(err)
    assert errs[0] == errs[1]


def test_trial_refusal_is_the_same_whichever_d_rows_are_malformed(tmp_path, capsys):
    rows, recs = trial_inputs()
    a, b = copy.deepcopy(rows), copy.deepcopy(rows)
    row(a, "S000", "D")["validation_attempt1"] = "PASSED"  # a D pass, malformed
    row(b, "S009", "D")["validation_attempt1"] = "FAILED"  # a D failure, malformed
    _, err_a = _trial_stderr(tmp_path, a, recs, "a", capsys)
    _, err_b = _trial_stderr(tmp_path, b, recs, "b", capsys)
    assert err_a == err_b
    assert "validation_attempt1" in err_a and "location withheld" in err_a


def test_full_mode_refusal_names_the_row_index_not_the_value(tmp_path, capsys):
    rows, recs = scen("null")
    row(rows, "S003", "D")["scripted_check"] = "PASS"
    code, _ = run(tmp_path, "full", rows, recs, "--seed", PLAN_SEED)
    err = capsys.readouterr().err
    idx = next(i for i, r in enumerate(rows) if r["spec_id"] == "S003" and r["arm"] == "D")
    assert code == 1 and f"data row {idx + 1}" in err and "scripted_check" in err
    assert "PASS" not in err and "S003" not in err


def test_whitespace_manual_review_is_flagged(tmp_path):
    rows, recs = scen("d_win")
    row(rows, "S002", "A")["manual_review"] = " "  # non-empty: flagged, no verdict -> excluded
    _, rep_ = full(tmp_path, rows, recs, *FAST)
    assert rep_["manual_review_excluded_specs"] == ["S002"]
    row(rows, "S002", "A")["manual_verdict"] = "Junk"
    code, _ = run(tmp_path, "full", rows, recs, "--seed", PLAN_SEED, name="junk")
    assert code == 1  # a whitespace flag makes the verdict checked, like any flag


def test_mechanical_rule_switch_in_full_mode(tmp_path):
    rows, recs = scen("d_win")
    recs.append(_backend_failed_row("att-S000-D", "b121-d-switchyard"))  # D passed S000
    _, all_s = full(tmp_path, rows, recs, *FAST, name="all")
    _, fo = full(tmp_path, rows, recs, *FAST, "--mechanical-rule", "failed-only", name="fo")
    assert all_s["mechanical_rule"]["verdict"] == "all-sessions"
    assert all_s["included_specs"] == 39 and "S000" in all_s["excluded_specs"]
    v = all_s["sensitivity"]["views"]["mechanical_rule_failed-only"]
    assert v["specs"] == 40 and v["s_D"] == pytest.approx(36 / 40)
    assert fo["mechanical_rule"] == {**fo["mechanical_rule"], "verdict": "failed-only",
                                     "sensitivity_view": "all-sessions"}
    assert fo["included_specs"] == 40 and "S000" not in fo["excluded_specs"]
    assert fo["gates"]["s_D"] == pytest.approx(36 / 40)
    assert fo["sensitivity"]["views"]["mechanical_rule_all-sessions"]["specs"] == 39
    # Same seed, same draws: each rule's primary equals the other run's sensitivity view.
    assert fo["gates"]["gate2"] == v["gate2"]
    assert "mechanical_rule_failed-only" in all_s["sensitivity"]["verdict_if_used"]
    # Failed-only never ignores DevFoundry's own infra class.
    rows2, recs2 = scen("d_win")
    fail_row(row(rows2, "S030", "A"), "capacity", cls="infra")
    _, fo2 = full(tmp_path, rows2, recs2, *FAST, "--mechanical-rule", "failed-only", name="fo2")
    assert "S030" in fo2["excluded_specs"]


def test_trial_always_uses_all_sessions(tmp_path, capsys):
    rows, recs = trial_inputs()
    recs.append(_backend_failed_row("att-S000-D", "b121-d-switchyard"))  # D passed S000
    base = _outputs(tmp_path, rows, recs, "default", capsys)
    fo = _outputs(tmp_path, rows, recs, "fo", capsys, "--mechanical-rule", "failed-only")
    assert base == fo  # the flag is ignored in trial mode
    rep_ = json.loads(base[2]["trial.json"])
    assert rep_["excluded_specs_total"] == 1 and rep_["A_success"]["n"] == 9
    assert rep_["mechanical_rule"].startswith("all-sessions (always, in trial mode")


@pytest.mark.parametrize("variant", range(4))
def test_trial_seal_holds_with_failed_only_requested(tmp_path, capsys, variant):
    rows, recs = _committed_trial()
    recs = recs + [_backend_failed_row("att-S002-D", "b121-d-switchyard")]
    base = _outputs(tmp_path, rows, recs, "base", capsys, "--mechanical-rule", "failed-only")
    other = _outputs(tmp_path, _vary(rows, 100 + variant), recs, f"v{variant}", capsys,
                     "--mechanical-rule", "failed-only")
    assert base == other


@pytest.mark.parametrize("value", ["bwrap", "bwrap: ro-root, no-net, no-caps", "  bwrap (child)"])
def test_bwrap_prefixed_isolation_is_isolated(tmp_path, value):
    # Update 4: free text, isolated iff the stripped value starts with "bwrap".
    assert ba.is_isolated({"scripted_check_isolation": value})
    rows, recs = scen("d_win")
    for r in rows:
        r["scripted_check_isolation"] = value
    _, rep_ = full(tmp_path, rows, recs, *FAST)
    assert rep_["isolation_excluded_specs"] == [] and rep_["included_specs"] == 40


def test_isolation_is_never_validated_against_a_set(tmp_path):
    rows, recs = scen("d_win")
    row(rows, "S010", "B")["scripted_check_isolation"] = "in-process: any free text at all"
    code, rep_ = full(tmp_path, rows, recs, *FAST)
    assert code == 0 and rep_["isolation_excluded_specs"] == ["S010"]


def test_labels_default_to_neutral_names_and_are_overridable(tmp_path, capsys):
    rows, recs = trial_inputs()
    assert {r["run_label"] for r in rows} == {"t1"}
    assert all("b121" not in r["run_label"] for r in scen("null")[0])
    code, _ = run(tmp_path, "trial", rows, recs, name="default")
    assert code == 0
    for r in rows:
        r["run_label"] = "x9"
    code, _ = run(tmp_path, "trial", rows, recs, name="nolabel")
    assert code == 1 and "run_label in ['t1']" in capsys.readouterr().err
    code, out = run(tmp_path, "trial", rows, recs, "--trial-label", "x9", name="override")
    assert code == 0 and json.loads((out / "trial.json").read_text())["A_success"]["n"] == 10
    rows2, recs2 = scen("null")
    for r in rows2:
        r["run_label"] = {"t1": "tA", "r1": "rB"}[r["run_label"]]
    code, rep_ = full(tmp_path, rows2, recs2, *FAST, "--trial-label", "tA", "--run-label", "rB", name="full")
    assert code == 0 and rep_["labels"] == ["tA", "rB"] and rep_["specs"] == 40


# ------------------------------------------------------------------ study prices (2026-12-29)

CHEAP, CAP = build.CHEAP, build.CAPABLE
#: The fixture's live prices as study prices: the study basis must reproduce recorded cost.
SAME = ["--study-price", f"{CHEAP}=0.2,0.8", "--study-price", f"{CAP}=1.0,4.0"]
#: A study price book that separates the arms where the live one cannot.
STUDY = ["--study-price", f"{CHEAP}=1,1", "--study-price", f"{CAP}=3,15"]


def test_study_price_recomputes_per_call_cost_from_tokens(tmp_path):
    code, rep_ = full(tmp_path, *scen("d_win"), *FAST, *STUDY)
    assert code == 0 and rep_["verdict_cost_basis"] == "study"
    # Every A task: 450k prompt + 3k completion at $1/$1. D: 100k + 1k on cheap, 350k + 2k
    # on the capable model at $3/$15. Hand-computed, not read back from the script.
    assert rep_["gates"]["c_A_usd"] == pytest.approx((450_000 + 3_000) / 1e6)
    assert rep_["gates"]["c_D_usd"] == pytest.approx((101_000 + 350_000 * 3 + 2_000 * 15) / 1e6)
    b = rep_["secondary"]["overall"]["B"]
    assert b["cost_per_task_usd"] == pytest.approx((450_000 * 3 + 3_000 * 15) / 1e6)
    assert b["recorded_cost_per_task_usd"] == pytest.approx((450_000 * 1.0 + 3_000 * 4.0) / 1e6)
    models = rep_["pricing"]["models"]
    assert models[CAP] == {"basis": "study", "calls": 200,  # B 40x3 + D 40x2
                           "study_usd_per_1m": {"input": 3.0, "output": 15.0, "cached_input": None},
                           "recorded_usd_per_1m": {"input": 1.0, "output": 4.0, "cached_input": None}}


def test_study_price_equal_to_live_price_reproduces_recorded_gates(tmp_path):
    _, plain = full(tmp_path, *scen("d_win"), *FAST, name="plain")
    _, same = full(tmp_path, *scen("d_win"), *FAST, *SAME, name="same")
    assert plain["verdict_cost_basis"] == "recorded" and plain["pricing"]["basis"] == "recorded"
    assert "recorded_cost" not in plain["sensitivity"]["views"]
    for key in ("c_A_usd", "c_D_usd"):
        assert same["gates"][key] == pytest.approx(plain["gates"][key])
        # The recorded sensitivity view is the no-study-price primary, same bootstrap draws.
        assert same["sensitivity"]["views"]["recorded_cost"][key] == plain["gates"][key]
    assert same["sensitivity"]["views"]["recorded_cost"]["gate2"] == plain["gates"]["gate2"]
    assert same["gates"]["gate2"]["ci90_usd"] == pytest.approx(plain["gates"]["gate2"]["ci90_usd"])
    for v in ("warm_prefix", "cold_on_switch"):
        assert same["sensitivity"]["views"][v]["gate2"]["V_usd_per_task"] == pytest.approx(
            plain["sensitivity"]["views"][v]["gate2"]["V_usd_per_task"])


def test_study_call_cost_matches_the_pricing_code_with_cached_tokens():
    sp = {"input": 2.0, "output": 10.0, "cached_input": 0.5}
    o = {"prompt_tokens": 10_000, "completion_tokens": 300, "cached_prompt_tokens": 8_000,
         "guard_cost_usd": 0.001}
    assert ba.study_call_cost(o, sp) == pytest.approx((2_000 * 2 + 8_000 * 0.5 + 300 * 10) / 1e6 + 0.001)
    # No declared cached price: every prompt token at the input rate (the pricing code's rule).
    assert ba.study_call_cost(o, {**sp, "cached_input": None}) == pytest.approx(
        (10_000 * 2 + 300 * 10) / 1e6 + 0.001)
    # Over-reported cache is clamped to the prompt, as price_call does.
    assert ba.study_call_cost({**o, "cached_prompt_tokens": 99_999}, sp) == pytest.approx(
        (10_000 * 0.5 + 300 * 10) / 1e6 + 0.001)


def test_call_without_chosen_model_keeps_its_recorded_cost():
    calls = [{"chosen": CHEAP, "prompt_tokens": 1_000_000, "completion_tokens": 0, "cost_usd": 9.0},
             {"chosen": None, "status": "cancelled", "prompt_tokens": None, "completion_tokens": None,
              "cost_usd": 0.37}]
    cells = {("S000", "A"): {"calls": calls, "cost": 9.37}}
    ba.apply_study_prices(cells, {CHEAP: {"input": 1.0, "output": 1.0, "cached_input": None}}, [], {})
    assert cells[("S000", "A")]["study_cost"] == pytest.approx(1.0 + 0.37)


def test_missing_study_price_refuses_listing_slugs_then_override(tmp_path, capsys):
    rows, recs = scen("d_win")
    code, _ = run(tmp_path, "full", rows, recs, *FAST, "--seed", PLAN_SEED,
                  "--study-price", f"{CHEAP}=1,1", name="refuse")
    err = capsys.readouterr().err
    assert code == 2 and CAP in err and "--allow-recorded-price-for" in err
    assert CHEAP not in err.split("have none:")[1]  # only the unpriced slug is listed
    code, rep_ = full(tmp_path, rows, recs, *FAST, "--study-price", f"{CHEAP}=1,1",
                      "--allow-recorded-price-for", CAP, name="allow")
    assert code == 0
    m = rep_["pricing"]["models"][CAP]
    assert m["basis"] == "recorded" and m["allowed_by"] == "--allow-recorded-price-for"
    assert rep_["pricing"]["allowed_recorded_price_for"] == [CAP]
    # The capable model kept its recorded cost: 350k + 2k at $1/$4 per D task.
    assert rep_["gates"]["c_D_usd"] == pytest.approx((101_000 + 350_000 + 8_000) / 1e6)
    md = (tmp_path / "allow-out" / "report.md").read_text()
    assert "## Prices used" in md and "[--allow-recorded-price-for]" in md


@pytest.mark.parametrize("argv", [
    ["--study-price", "nope"], ["--study-price", f"{CHEAP}=1"], ["--study-price", f"{CHEAP}=a,b"],
    ["--study-price", f"{CHEAP}=-1,1"], ["--allow-recorded-price-for", CAP],
    ["--study-price", f"{CHEAP}=1,1", "--study-price", f"{CHEAP}=2,2"],
    ["--study-price", f"{CHEAP}=1,1", "--allow-recorded-price-for", CHEAP],
])
def test_malformed_study_prices_fail_as_input_errors(tmp_path, argv):
    code, _ = run(tmp_path, "full", *scen("null"), *FAST, "--seed", PLAN_SEED, *argv)
    assert code == 1


def test_study_prices_json_equals_the_flags(tmp_path):
    f = tmp_path / "prices.json"
    f.write_text(json.dumps({CHEAP: {"input": 1, "output": 1}, CAP: [3, 15]}))
    _, a = full(tmp_path, *scen("d_win"), *FAST, *STUDY, name="flags")
    _, b = full(tmp_path, *scen("d_win"), *FAST, "--study-prices", str(f), name="json")
    assert a["gates"] == b["gates"] and a["pricing"] == b["pricing"]


@pytest.mark.parametrize("mode", ["full", "trial"])
def test_priced_call_without_tokens_refuses_naming_no_spec_or_arm(tmp_path, capsys, mode):
    rows, recs = trial_inputs() if mode == "trial" else scen("d_win")
    bad = next(o for o in recs if o["application_id"] == "b121-d-switchyard" and o["chosen"] == CAP)
    bad["completion_tokens"] = None
    extra = (*FAST, "--seed", PLAN_SEED) if mode == "full" else ()
    code, _ = run(tmp_path, mode, rows, recs, *extra, *STUDY)
    err = capsys.readouterr().err
    assert code == 2 and "1 call(s)" in err and CAP in err
    for leak in ("S0", "'D'", "/D", "D/", "switchyard", bad["request_id"], bad["session"]):
        assert leak not in err
    # Without study prices nothing is recomputed, so the same file still scores.
    code, _ = run(tmp_path, mode, rows, recs, *extra, name="plain")
    assert code == 0


def test_recorded_and_study_views_are_both_reported(tmp_path):
    code, rep_ = full(tmp_path, *scen("d_win"), *FAST, *STUDY)
    s = rep_["sensitivity"]
    assert set(s["views"]) == {"warm_prefix", "cold_on_switch", "recorded_cost", "recorded_warm_prefix",
                               "recorded_cold_on_switch", "s5e_gateway_infra_as_failure",
                               "mechanical_rule_failed-only"}
    assert s["view_cost_basis"] == {"warm_prefix": "study", "cold_on_switch": "study",
                                    "recorded_cost": "recorded", "recorded_warm_prefix": "recorded",
                                    "recorded_cold_on_switch": "recorded",
                                    "s5e_gateway_infra_as_failure": "study",
                                    "mechanical_rule_failed-only": "study"}
    assert s["cost_views"]["basis"] == "study" and s["cost_views"]["recorded_views"] == "computed"
    v = {k: s["views"][k]["gate2"]["V_usd_per_task"] for k in ("warm_prefix", "cold_on_switch")}
    assert v["warm_prefix"] > v["cold_on_switch"] > rep_["gates"]["gate2"]["V_usd_per_task"]
    assert s["views"]["recorded_cost"]["c_D_usd"] != rep_["gates"]["c_D_usd"]
    md = (tmp_path / "in-out" / "report.md").read_text()
    assert "## Gates (study prices)" in md and "| recorded_cost (recorded cost) |" in md
    assert f"{CAP}: study, in 3.0000, out 15.0000" in md


def test_a_wrong_study_price_changes_v(tmp_path):
    """Mutation check: V must move with the price, by exactly the hand-computed amount."""
    _, right = full(tmp_path, *scen("d_win"), *FAST, *STUDY, name="right")
    _, wrong = full(tmp_path, *scen("d_win"), *FAST, "--study-price", f"{CHEAP}=1,1",
                    "--study-price", f"{CAP}=6,15", name="wrong")
    g, w = right["gates"], wrong["gates"]
    assert g["gate2"]["V_usd_per_task"] == pytest.approx(
        (g["s_D"] - g["s_A"]) * 20 - (g["c_D_usd"] - g["c_A_usd"]))
    # Doubling the capable input price adds 350k x $3/1M to each D task, and takes it off V.
    assert g["gate2"]["V_usd_per_task"] - w["gate2"]["V_usd_per_task"] == pytest.approx(350_000 * 3 / 1e6)
    assert g["gate2"]["ci90_usd"] != w["gate2"]["ci90_usd"]
    assert right["sensitivity"]["views"]["recorded_cost"] == wrong["sensitivity"]["views"]["recorded_cost"]


def test_reconciliation_stays_on_recorded_cost_under_study_prices(tmp_path):
    rows, recs = scen("null")
    totals = {app: sum(o["cost_usd"] for o in recs if o["application_id"] == app) for app in build.APP.values()}
    usage = tmp_path / "usage.csv"
    usage.write_text("application_id,cost_usd\n" + "".join(f"{a},{t}\n" for a, t in totals.items()))
    _, rep_ = full(tmp_path, rows, recs, *FAST, *STUDY, "--usage-export", str(usage))
    r = rep_["s5_1_reconciliation"]
    assert r["checked"] and r["mismatched_arms"] == [] and r["cost_basis"] == "recorded"


def test_trial_projection_stays_on_recorded_cost(tmp_path):
    _, plain = trial(tmp_path, *trial_inputs(), name="plain")
    # A capable price so high that a study-price projection would blow B's cap.
    code, rep_ = trial(tmp_path, *trial_inputs(), "--study-price", f"{CHEAP}=1,1",
                       "--study-price", f"{CAP}=100,100", name="study")
    assert code == 0 and rep_["stop_rules"] == plain["stop_rules"]
    for a in ba.ARMS:
        assert rep_["cost"][a]["projected_study_token_usd"] == plain["cost"][a]["projected_study_token_usd"]
    assert rep_["cost"]["B"]["study_price_projected_usd"] > ba.ARM_CAP_USD["B"]
    assert "recorded" in rep_["cost_basis"] and rep_["pricing"]["basis"] == "study"


@pytest.mark.parametrize("variant", range(6))
def test_trial_seal_holds_with_study_prices(tmp_path, capsys, variant):
    rows, recs = _committed_trial()
    base = _outputs(tmp_path, rows, recs, "base", capsys, *STUDY)
    other = _outputs(tmp_path, _vary(rows, variant), recs, f"v{variant}", capsys, *STUDY)
    assert base == other and base[0] == 0
    for text in (base[1], base[2]["trial.json"].decode()):
        assert "study price" in text
        for sealed in ("9/10", "8/10", "s_D", "D_success", "B_success", "success_rate"):
            assert sealed not in text
        assert "gate" not in text.lower()
    # The trial still sees A: varying A changes the study-price output.
    a = _outputs(tmp_path, _vary(rows, 1, arms=("A",)), recs, "a", capsys, *STUDY)
    assert a[1] != base[1]


# ------------------------------------------------------------------ fix round: capable model, multi-hop

def test_capable_model_is_inkling_and_glm_is_a_violation(tmp_path):
    assert ba.ARM_MODELS == {"A": {"qwen38-cheap-b109"}, "D": {"qwen38-cheap-b109", "inkling-2-mini"},
                             "B": {"inkling-2-mini"}}
    assert ba.LAB_TIERS == {"qwen38-cheap-b109": "cheap", "inkling-2-mini": "mid"}
    rows, recs = scen("null")
    b = next(o for o in recs if o["application_id"] == "b121-b-capable")
    b["chosen"] = b["attempts"][0] = "glm-5.3-flash"
    code, rep_ = full(tmp_path, rows, recs, *FAST)
    assert code == 4
    assert {v["request_id"] for v in rep_["constraint_violations"]["violations"]} == {b["request_id"]}


#: Lab-shaped prices: qwen $1/$1 live and study; inkling $1/$1 live, $3/$15 study.
LAB_LIVE = ["--live-price", f"{CHEAP}=1,1", "--live-price", f"{CAP}=1,1"]
LAB_STUDY = ["--study-price", f"{CHEAP}=1,1", "--study-price", f"{CAP}=3,15"]


def _two_hop(recs, spec="S030"):
    """Turn D's capable call on `spec` into a two-hop escalation: a qwen hop of 40k prompt +
    500 completion, then the served inkling hop (its tokens are the record's). The recorded
    cost is metered at the lab's live $1/$1 for both hops."""
    o = next(x for x in recs if x["session"] == f"att-{spec}-D" and x["chosen"] == CAP)
    o["attempts"] = [CHEAP, CAP]
    o["cost_usd"] = round((40_000 + 500) / 1e6 + (o["prompt_tokens"] + o["completion_tokens"]) / 1e6, 6)
    return o


def _no_snapshot(tmp_path, rows, recs, *extra, name="ns"):
    paths = build.write(tmp_path / name, rows, recs)
    out = tmp_path / f"{name}-out"
    argv = ["--mode", "full", "--devfoundry", str(paths["devfoundry"]), "--outcomes", str(paths["outcomes"]),
            "--out", str(out), "--seed", PLAN_SEED, *FAST, *extra]
    code = ba.main(argv)
    return code, (json.loads((out / "report.json").read_text()) if code in (0, 4) else None)


def test_multi_hop_call_is_corrected_exactly(tmp_path):
    rows, recs = scen("d_win")
    _, single = _no_snapshot(tmp_path, rows, copy.deepcopy(recs), *LAB_STUDY, *LAB_LIVE, name="single")
    o = _two_hop(recs)
    code, rep_ = _no_snapshot(tmp_path, rows, recs, *LAB_STUDY, *LAB_LIVE, name="multi")
    assert code == 0
    p = rep_["pricing"]
    assert p["multi_hop_calls"] == 1 and p["multi_hop_calls_corrected"] == 1
    assert p["earlier_hop_cost_usd_kept_recorded"] == pytest.approx(40_500 / 1e6, abs=1e-6)
    assert p["live_prices_used"][CAP]["source"] == "--live-price"
    # Hand-computed: the qwen hop at $1/$1 (study == live) + the served hop at $3/$15.
    hand = 40_500 / 1e6 + (o["prompt_tokens"] * 3 + o["completion_tokens"] * 15) / 1e6
    naive = (o["prompt_tokens"] * 3 + o["completion_tokens"] * 15) / 1e6  # the old, undercounting figure
    delta = rep_["gates"]["c_D_usd"] - single["gates"]["c_D_usd"]
    # One call in 40 D tasks; the report rounds c_D to 6 places, so x40 carries up to 2e-5.
    assert delta * 40 == pytest.approx(hand - naive, abs=4e-5)
    # Unrounded, at the unit level: exactly the hand figure.
    cells = {("S030", "D"): {"calls": [o], "cost": o["cost_usd"]}}
    info = ba.apply_study_prices(cells, {CHEAP: {"input": 1.0, "output": 1.0, "cached_input": None},
                                         CAP: {"input": 3.0, "output": 15.0, "cached_input": None}}, [],
                                 {CHEAP: {"input": 1.0, "output": 1.0, "cached_input": None},
                                  CAP: {"input": 1.0, "output": 1.0, "cached_input": None}})
    assert cells[("S030", "D")]["study_cost"] == pytest.approx(hand, abs=1e-12)
    assert info["multi_hop_calls_corrected"] == 1
    # The A side and every single-hop call are untouched.
    assert rep_["gates"]["c_A_usd"] == single["gates"]["c_A_usd"]
    assert single["pricing"]["multi_hop_calls_corrected"] == 0


def test_multi_hop_correction_prefers_the_snapshot_live_price(tmp_path):
    rows, recs = scen("d_win")
    o = _two_hop(recs)
    # Metered at the fixture snapshot's prices: qwen $0.2/$0.8, inkling $1/$4.
    o["cost_usd"] = round((40_000 * 0.2 + 500 * 0.8) / 1e6
                          + (o["prompt_tokens"] * 1.0 + o["completion_tokens"] * 4.0) / 1e6, 6)
    # A bogus --live-price would make the residual negative (a refusal) if it were used.
    code, rep_ = full(tmp_path, rows, recs, *FAST, "--study-price", f"{CHEAP}=0.2,0.8",
                      "--study-price", f"{CAP}=3,15", "--live-price", f"{CAP}=100,100")
    assert code == 0
    p = rep_["pricing"]
    assert p["multi_hop_calls_corrected"] == 1
    assert p["live_prices_used"][CAP] == {"input": 1.0, "output": 4.0, "cached_input": None,
                                          "source": "--config-snapshot"}
    assert p["earlier_hop_cost_usd_kept_recorded"] == pytest.approx(8_400 / 1e6, abs=1e-6)


def test_multi_hop_without_a_live_price_refuses(tmp_path, capsys):
    rows, recs = scen("d_win")
    _two_hop(recs)
    code, _ = _no_snapshot(tmp_path, rows, recs, *LAB_STUDY)
    err = capsys.readouterr().err
    assert code == 2 and "--live-price" in err and CAP in err and "S030" not in err


def test_multi_hop_refuses_when_an_earlier_hop_is_priced_differently(tmp_path, capsys):
    rows, recs = scen("d_win")
    o = _two_hop(recs)
    code, _ = _no_snapshot(tmp_path, rows, recs, "--study-price", f"{CHEAP}=2,1",
                           "--study-price", f"{CAP}=3,15", *LAB_LIVE)
    err = capsys.readouterr().err
    assert code == 2 and "differs from the live price" in err and CHEAP in err.split("price:")[1]
    for leak in ("S030", "'D'", o["request_id"], o["session"]):
        assert leak not in err


def test_failed_hops_are_not_earlier_hops():
    o = {"chosen": CAP, "attempts": [CHEAP, CAP],
         "backend_errors": [{"model": CHEAP, "kind": "timeout"}]}
    assert ba.earlier_served_hops(o) == []
    assert ba.earlier_served_hops({"chosen": CAP, "attempts": [CHEAP, CAP]}) == [CHEAP]
    # B81 effort re-send: the served model twice, the failed re-send in backend_errors.
    assert ba.earlier_served_hops({"chosen": CAP, "attempts": [CAP, CAP],
                                   "backend_errors": [{"model": CAP, "effort_escalation": True}]}) == []
    assert ba.earlier_served_hops({"chosen": CAP, "attempts": [CAP]}) == []
