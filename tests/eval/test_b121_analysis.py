"""B121 analysis script (`scripts/b121_analysis.py`) on synthetic fixtures.

Protocol: docs/research/switchyard-vs-cheap-protocol.md (§4 gates, §5 cost views, §6.2
trial stop rules, §6.7 + §5a failure classes, §7 validity, §9 item 3a isolation).
"""
from __future__ import annotations

import copy
import importlib.util
import json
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


def full(tmp_path, rows, recs, *extra, **kw):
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
    assert set(views) == {"warm_prefix", "cold_on_switch", "s5e_gateway_infra_as_failure"}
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


def _failed():
    return {"validation_attempt1": "failed", "scripted_check": "failed"}


def test_amendment_budget_no_eligible_is_agent():
    budget = {"status": "no_eligible", "rejected": [{"name": "glm-5.3-flash", "code": None}]}
    assert ba.is_budget_no_eligible(budget)
    assert ba.mechanical_class(_failed(), [budget]) == ("agent", "outcome:no_eligible_budget")


@pytest.mark.parametrize("rejected", [[{"name": "x", "code": "residency"}],
                                      [{"name": "x", "code": None}, {"name": "y", "code": "region_not_allowed"}],
                                      []])
def test_other_no_eligible_stays_infra(rejected):
    o = {"status": "no_eligible", "rejected": rejected}
    assert not ba.is_budget_no_eligible(o)
    assert ba.mechanical_class(_failed(), [o]) == ("infra", "outcome:no_eligible")


def test_backend_failed_on_a_successful_task_is_not_infra():
    ok = {"validation_attempt1": "passed", "scripted_check": "passed"}
    assert ba.mechanical_class(ok, [{"status": "backend_failed"}]) == (None, None)
    assert ba.mechanical_class(_failed(), [{"status": "backend_failed"}])[0] == "infra"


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

@pytest.mark.parametrize("value", ["none", "subprocess", ""])
def test_rows_not_under_full_isolation_are_excluded_and_counted(tmp_path, value):
    rows, recs = scen("d_win")
    row(rows, "S010", "B")["scripted_check_isolation"] = value
    _, rep = full(tmp_path, rows, recs, *FAST)
    assert rep["isolation_excluded_specs"] == ["S010"]
    assert rep["excluded_specs"]["S010"] == ["B:not_isolated"]
    assert rep["included_specs"] == 39


def test_missing_isolation_column_refuses(tmp_path, capsys):
    rows, recs = scen("d_win")
    cols = [c for c in build.COLUMNS if c != "scripted_check_isolation"]
    code, out = run(tmp_path, "full", rows, recs, *FAST, columns=cols)
    assert code == 2
    assert "scripted_check_isolation" in capsys.readouterr().err
    assert not (out / "report.json").exists()


def test_missing_isolation_column_with_flag_is_stamped(tmp_path):
    rows, recs = scen("d_win")
    cols = [c for c in build.COLUMNS if c != "scripted_check_isolation"]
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
    assert rep["excluded_specs"]["S004"] == ["B:credential_cap_429"]


# ------------------------------------------------------------------ sealing

def _flip(rows, arms=("D", "B")):
    rows = copy.deepcopy(rows)
    for r in rows:
        if r["arm"] in arms:
            if r["validation_attempt1"] == "passed":
                fail_row(r, "validation_failure", "hidden tests failed")
            else:
                r.update(validation_attempt1="passed", scripted_check="passed", failure_class="none",
                         failure_class_platform="none", failure_category="none", failure_reason="",
                         final_state="awaiting_review", failure_evidence="validation=passed")
    return rows


def test_trial_mode_never_reveals_d_or_b_success(tmp_path, capsys):
    rows, recs = trial_inputs()
    code1, out1 = run(tmp_path, "trial", rows, recs, name="orig")
    stdout1 = capsys.readouterr().out
    code2, out2 = run(tmp_path, "trial", _flip(rows), recs, name="flip")
    stdout2 = capsys.readouterr().out
    # Every output is invariant to D's and B's verdicts: nothing can be derived from them.
    assert code1 == code2 == 0
    assert stdout1 == stdout2
    assert sorted(p.name for p in out1.iterdir()) == ["trial.json"]
    files1 = (out1 / "trial.json").read_text()
    assert files1 == (out2 / "trial.json").read_text()
    # And the sealed values themselves (D 9/10, B 8/10) appear nowhere.
    for text in (stdout1, files1):
        for sealed in ("9/10", "8/10", "s_D", "D_success", "B_success", "success_rate"):
            assert sealed not in text
        assert "gate" not in text.lower()
    # Sanity: flipping A does change the output (the test can see a leak).
    run(tmp_path, "trial", _flip(rows, arms=("A",)), recs, name="flipA")
    assert capsys.readouterr().out != stdout1
