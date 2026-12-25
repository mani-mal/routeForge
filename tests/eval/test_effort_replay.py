"""B81 step 2a, Task 7: the policy simulator replays the router's effort choice
and estimates its cost.

- Replay recomputes the effort through the real `Router.select` (with the
  row's recorded client cap as `output_capped`) and compares it with the
  recorded `reasoning_effort_sent` -- the baseline's effort agreement, which
  the `--min-agreement` gate also reads.
- An effort change never moves a route (design §10.12).
- A row whose replayed effort differs from the recorded one is priced at the
  observed p50 completion tokens of (model, effort) when at least
  `EFFORT_MIN_SAMPLES` rows recorded that pair (`effort_estimated`), else at
  its own recorded tokens (`effort_unpriced`).
- A window with no effort evidence replays, and serialises, exactly as before.
"""
from __future__ import annotations

import asyncio
import copy
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from app.eval.proposal import ProposalError, apply_proposal
from app.eval.scenario import build_scenario, close_scenario
from app.eval.simulate import (EFFORT_MIN_SAMPLES, baseline_check, gate_agreement,
                               observed_effort_tokens, recorded_failures, simulate,
                               summarize)
from tests.eval.sim_fixtures import (BASE_SETTINGS, app_entry, make_row, make_snapshot,
                                     onboarded_row)

P = "routeforge.policy-proposal/v1"
ROOT = Path(__file__).resolve().parents[2]
LEVELS = ["low", "medium", "high"]


def _effort_block(mode="enforce", default="low", **over) -> dict:
    block = {"mode": mode, "levels": {"min": "low", "max": "high"}, "default": default,
             "workloads": {}, "escalate_effort_first": False}
    block.update(over)
    return block


def _snap(*, ceiling: dict | None = None, app_mode: str | None = "enforce",
          extra_apps: list | None = None) -> dict:
    policy = {} if app_mode is None else {"reasoning_effort_routing": app_mode}
    snap = make_snapshot(
        onboarded=[onboarded_row("local-cheap", "cheap", reasoning_efforts=LEVELS),
                   onboarded_row("local-mid", "mid", reasoning_efforts=LEVELS),
                   onboarded_row("local-big", "frontier", reasoning_efforts=LEVELS)],
        apps=[app_entry("app-a", **policy), *(extra_apps or [])])
    if ceiling is not None:
        snap["settings"]["routing"]["reasoning_effort_routing"] = ceiling
    return snap


def _row(i: int, **over) -> dict:
    row = make_row(f"r{i:03d}", "app-a", ts=f"2026-09-20T12:{i // 60:02d}:{i % 60:02d}+00:00",
                   max_tokens=400)
    row.update(over)
    return row


def _router_row(i: int, **over) -> dict:
    """A row recorded under an enforce app: the router sent `low`."""
    return _row(i, reasoning_effort_sent="low", reasoning_effort_source="router",
                reasoning_effort_reason="default", reasoning_effort_shadow="low",
                reasoning_effort_arm="treatment", **over)


def _run(records, snap, prop):
    results, excluded = asyncio.run(simulate(records, snap, prop, base=BASE_SETTINGS))
    return results, excluded, summarize(results, excluded, inputs={}, edits={})


_NOOP = {"schema": P}


# --- the choice replays exactly ---------------------------------------------

def test_choice_replays_exactly():
    snap = _snap(ceiling=_effort_block())
    rows = [_router_row(i) for i in range(8)]
    results, _exc, sim = _run(rows, snap, _NOOP)
    assert all(r.current.effort_sent == "low" and r.current.effort_source == "router"
               for r in results)
    assert sim["baseline"]["effort_agreement"] == 1.0
    assert sim["baseline"]["effort_rows_compared"] == 8
    assert gate_agreement(sim["baseline"]) == 1.0

    tampered = copy.deepcopy(rows)
    tampered[0]["reasoning_effort_sent"] = "high"
    _r, _e, sim2 = _run(tampered, snap, _NOOP)
    b = sim2["baseline"]
    assert b["effort_rows_compared"] == 8
    assert b["effort_agreement"] == pytest.approx(7 / 8)
    assert b["agreement"] == 1.0 and b["outcome_agreement"] == 1.0
    assert gate_agreement(b) == pytest.approx(7 / 8)


def test_effort_agreement_skips_null_source_rows_and_model_disagreements():
    snap = _snap(ceiling=_effort_block())
    rows = [_router_row(0), _row(1),                         # NULL source: not compared
            _router_row(2, attempts=["local-mid"], chosen="local-mid")]   # model disagrees
    _r, _e, sim = _run(rows, snap, _NOOP)
    assert sim["baseline"]["effort_rows_compared"] == 1
    assert sim["baseline"]["effort_agreement"] == 1.0


def test_baseline_check_carries_effort_agreement():
    snap = _snap(ceiling=_effort_block())
    rows = [_router_row(i) for i in range(3)]
    rows[0]["reasoning_effort_sent"] = "medium"
    b = asyncio.run(baseline_check(rows, snap, base=BASE_SETTINGS))
    assert b["effort_rows_compared"] == 3
    assert gate_agreement(b) == pytest.approx(2 / 3)


# --- output_capped from the recorded client cap (carried from Task 4) -------

def test_recorded_cap_replays_capped_and_no_cap_replays_uncapped():
    snap = _snap(ceiling=_effort_block(default="high"))
    capped = _row(0, max_tokens=400)
    uncapped = _row(1, max_tokens=None)
    results, _e, _s = _run([capped, uncapped], snap, _NOOP)
    by_id = {r.row["request_id"]: r.current for r in results}
    assert by_id["r000"].effort_sent == "high"
    # No client cap: the upper bound is `medium` (D-10).
    assert by_id["r001"].effort_sent == "medium"


# --- an effort-only proposal never changes a route --------------------------

def test_effort_only_proposal_never_changes_route():
    snap = _snap(ceiling=None, app_mode=None)
    rows = [_row(i, complexity=c, attempts=[m], chosen=m)
            for i, (c, m) in enumerate([(0.1, "local-cheap"), (0.5, "local-mid"),
                                        (0.95, "local-big")] * 3)]
    prop = {"schema": P, "routing": {"reasoning_effort_routing": {"mode": "enforce",
                                                                  "default": "low"}}}
    _r, _e, sim = _run(rows, snap, prop)
    assert sim["totals"]["route_changed"] == 0
    for bucket in (*sim["by_app"].values(), *sim["by_workload"].values()):
        assert bucket["route_changed"] == 0
    assert sim["moves"] == []


# --- the estimated cost -----------------------------------------------------

def _priced_window(n_low: int) -> list[dict]:
    """`n_low` rows of an app already on `enforce` (recorded `low`, 100
    completion tokens) and 25 NULL-recorded rows of `app-a` (400 tokens)."""
    low = [_router_row(i, completion_tokens=100, application_id="app-b")
           for i in range(n_low)]
    null = [_row(100 + i, completion_tokens=400) for i in range(25)]
    return low + null


def _priced_snap() -> dict:
    # The ceiling is on; app-a inherits it capped at shadow (sends nothing),
    # app-b is on enforce, as it was when its rows were recorded.
    return _snap(ceiling=_effort_block(), app_mode=None,
                 extra_apps=[app_entry("app-b", reasoning_effort_routing="enforce")])


_TURN_ON = {"schema": P, "apps": {"app-a": {"reasoning_effort_routing": "enforce"}}}


def test_observed_effort_tokens():
    rows = _priced_window(25)
    assert EFFORT_MIN_SAMPLES == 20
    tokens = observed_effort_tokens(rows)
    assert tokens == {("local-cheap", "low"): 100, ("local-cheap", None): 400}
    assert observed_effort_tokens(_priced_window(5)) == {("local-cheap", None): 400}
    assert observed_effort_tokens(rows, min_samples=26) == {}


def test_observed_effort_tokens_keys_a_client_level_and_skips_multi_attempt_rows():
    client = [_row(i, completion_tokens=50, reasoning_effort="high",
                   reasoning_effort_source="none") for i in range(20)]
    escalated = [_row(100 + i, completion_tokens=999, attempts=["local-cheap", "local-mid"],
                      chosen="local-mid") for i in range(20)]
    assert observed_effort_tokens(client + escalated) == {("local-cheap", "high"): 50}


def test_estimated_cost():
    snap, prop = _priced_snap(), _TURN_ON
    rows = _priced_window(25)
    results, _e, sim = _run(rows, snap, prop)
    null_rows = [r for r in results if r.row.get("reasoning_effort_source") is None]
    assert len(null_rows) == 25
    for r in null_rows:
        assert r.current.effort_sent is None and not r.current.effort_estimated
        assert r.current.effort_source == "none"
        assert r.proposed.effort_sent == "low" and r.proposed.effort_estimated
        assert r.proposed.completion_tokens == 100
        assert r.current.completion_tokens == 400
        assert r.proposed.cost_usd < r.current.cost_usd
    assert sim["rows"]["effort_changed"] == 25
    assert sim["rows"]["effort_estimated"] == {"current": 0, "proposed": 25}
    assert sim["rows"]["effort_unpriced"] == {"current": 0, "proposed": 0}
    # The recorded-low rows replay exactly in both arms: not re-priced.
    assert all(not (r.current.effort_estimated or r.proposed.effort_estimated)
               for r in results if r.row["application_id"] == "app-b")
    assert sim["baseline"]["effort_agreement"] == 1.0

    # Too few (model, low) rows: the recorded tokens stand, and the row says so.
    results, _e, sim = _run(_priced_window(5), snap, prop)
    null_rows = [r for r in results if r.row.get("reasoning_effort_source") is None]
    for r in null_rows:
        assert r.proposed.effort_unpriced and not r.proposed.effort_estimated
        assert r.proposed.completion_tokens == 400
        assert r.proposed.cost_usd == r.current.cost_usd
    assert sim["rows"]["effort_changed"] == 25
    assert sim["rows"]["effort_unpriced"] == {"current": 0, "proposed": 25}
    assert sim["rows"]["effort_estimated"] == {"current": 0, "proposed": 0}


def test_report_prints_both_effort_counts():
    from app.eval.simulate import render_report
    _r, _e, sim = _run(_priced_window(25), _priced_snap(), _TURN_ON)
    report = render_report(sim)
    assert "25 row(s) had their reasoning effort changed" in report
    assert "an estimate, not a bill): current 0, proposed 25." in report
    assert "recorded tokens stand: current 0, proposed 0." in report
    assert "quality is not simulated" in report


# --- pre-2a / NULL rows replay exactly as before ----------------------------

def test_pre_change_rows_are_unchanged():
    snap = _snap(ceiling=None, app_mode=None)
    rows = [_row(i) for i in range(5)]
    results, _e, sim = _run(rows, snap, _NOOP)
    for r in results:
        assert r.current.effort_source == "none" and r.current.effort_sent is None
        assert not (r.current.effort_estimated or r.current.effort_unpriced)
    # No effort evidence: none of the four new keys is written.
    assert sim["baseline"].get("effort_rows_compared", 0) == 0
    for key in ("effort_agreement", "effort_rows_compared"):
        assert key not in sim["baseline"]
    for key in ("effort_changed", "effort_estimated", "effort_unpriced"):
        assert key not in sim["rows"]


def test_pre_change_golden_replays_byte_identical():
    """The B97 golden (pre-2a rows, a snapshot with no effort block) is pinned
    byte for byte by tests/eval/test_narrowing_cli.py; this run checks the same
    file pair through the CLI, so an effort change to replay cannot hide."""
    gold = ROOT / "tests" / "eval" / "fixtures" / "b97_unhinted"
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        r = subprocess.run([sys.executable, str(ROOT / "scripts" / "policy_simulate.py"),
                            "--export", str(gold / "export.ndjson"),
                            "--snapshot", str(gold / "snapshot.json"),
                            "--proposal", str(gold / "proposal.json"), "--out", td],
                           capture_output=True, text=True, cwd=ROOT,
                           env={**os.environ, "LITELLM_LOCAL_MODEL_COST_MAP": "True"})
        assert r.returncode == 0, r.stderr
        got = json.loads((Path(td) / "simulation.json").read_text())
    want = json.loads((gold / "simulation.json").read_text())
    assert got == want


# --- a failed effort-first re-send is not a recorded failure (carried, Task 6)

def test_failed_effort_resend_is_not_a_recorded_failure():
    # Served by local-cheap, then the effort re-send to local-cheap failed and
    # the first answer was kept: `backend_errors` marks that entry.
    row = _router_row(0, attempts=["local-cheap", "local-cheap"], chosen="local-cheap",
                      backend_errors=[{"model": "local-cheap", "type": "RuntimeError",
                                       "http_status": None, "kind": "other",
                                       "effort_escalation": True}])
    assert recorded_failures(row) == frozenset()
    snap = _snap(ceiling=_effort_block())
    results, _e, sim = _run([row], snap, _NOOP)
    assert results[0].current.model == "local-cheap"
    assert results[0].current.failed == ()
    assert sim["baseline"]["agreement"] == 1.0
    # A real failover row is unchanged: the failed model is not the served one.
    failover = _row(1, attempts=["local-cheap", "local-mid"], chosen="local-mid",
                    backend_errors=[{"model": "local-cheap", "type": "RuntimeError",
                                     "http_status": None, "kind": "other"}])
    assert recorded_failures(failover) == frozenset({"local-cheap"})


# --- proposal validation ----------------------------------------------------

@pytest.mark.parametrize("edit", [{"mode": "on"}, {"default": "huge"},
                                  {"levels": {"min": "high", "max": "low"}},
                                  {"workloads": {"claims": "huge"}}, {"bogus": 1}])
def test_proposal_validation_routing(edit):
    with pytest.raises(ProposalError) as exc:
        apply_proposal(_snap(), {"schema": P, "routing": {"reasoning_effort_routing": edit}},
                       base=BASE_SETTINGS)
    assert exc.value.where.startswith("routing.reasoning_effort_routing")


@pytest.mark.parametrize("edit", [
    {"reasoning_effort_workloads": {"claims": "huge"}},
    {"reasoning_effort_workloads": ["claims"]},
    {"reasoning_effort_routing": "on"},
    {"reasoning_effort_sample_rate": True},
    {"reasoning_effort_sample_rate": "0.5"}])
def test_proposal_validation_app(edit):
    with pytest.raises(ProposalError) as exc:
        apply_proposal(_snap(), {"schema": P, "apps": {"app-a": edit}}, base=BASE_SETTINGS)
    assert exc.value.where == "apps.app-a"


def test_proposal_app_workloads_checked_against_proposed_levels():
    prop = {"schema": P,
            "routing": {"reasoning_effort_routing": {"levels": {"min": "low", "max": "max"}}},
            "apps": {"app-a": {"reasoning_effort_workloads": {"claims": "max"}}}}
    out = apply_proposal(_snap(), prop, base=BASE_SETTINGS)
    assert out["apps"][0]["policy"]["reasoning_effort_workloads"] == {"claims": "max"}
    assert out["settings"]["routing"]["reasoning_effort_routing"]["levels"]["max"] == "max"


def test_proposal_applies_and_merges_effort_edits():
    snap = _snap(ceiling=_effort_block(mode="shadow", workloads={"claims": "medium"}))
    prop = {"schema": P,
            "routing": {"reasoning_effort_routing": {"mode": "enforce"}},
            "apps": {"app-a": {"reasoning_effort_sample_rate": 0.8,
                               "reasoning_effort_workloads": {"claims": "high"}}}}
    out = apply_proposal(snap, prop, base=BASE_SETTINGS)
    block = out["settings"]["routing"]["reasoning_effort_routing"]
    assert block["mode"] == "enforce" and block["workloads"] == {"claims": "medium"}
    assert block["default"] == "low"
    policy = out["apps"][0]["policy"]
    assert policy["reasoning_effort_sample_rate"] == 0.8
    assert policy["reasoning_effort_workloads"] == {"claims": "high"}
    assert snap["settings"]["routing"]["reasoning_effort_routing"]["mode"] == "shadow"


# --- the snapshot round trip ------------------------------------------------

def test_snapshot_round_trip_with_effort_block(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from app.main import create_app
    from tests.test_admin_api import _login
    (tmp_path / "routing.yaml").write_text(
        'reasoning_effort_routing:\n  mode: "enforce"\n  levels: {min: low, max: high}\n'
        '  default: medium\n  workloads: {claims: high}\n  escalate_effort_first: true\n')
    monkeypatch.setenv("SP_CONFIG_OVERLAY_DIR", str(tmp_path))
    with TestClient(create_app()) as c:
        _login(c)
        doc = c.get("/admin/config-snapshot").json()
        base = c.app.state.settings
    live = base.routing.reasoning_effort_routing
    assert live.mode == "enforce"

    async def go():
        scn = await build_scenario(doc, base=base)
        try:
            return scn.settings.routing.reasoning_effort_routing
        finally:
            await close_scenario(scn)
    assert asyncio.run(go()) == live


def test_agreement_line_names_the_effort_agreement():
    from app.eval.simulate import render_report
    _r, _e, sim = _run([_router_row(i) for i in range(4)], _snap(ceiling=_effort_block()), _NOOP)
    assert "Reasoning effort 100.0% over 4 rows that record one." in render_report(sim)
    _r, _e, plain = _run([_row(i) for i in range(4)], _snap(ceiling=None, app_mode=None), _NOOP)
    assert "Reasoning effort" not in render_report(plain)


# --- review round 1 ---------------------------------------------------------

def _same_model_failure(**marker) -> dict:
    return {"model": "local-cheap", "type": "RuntimeError", "http_status": None,
            "kind": "other", **marker}


def test_unmarked_same_model_failure_is_kept_marked_one_is_excluded():
    """The re-send is identified by its explicit `effort_escalation` marker,
    never inferred from `model == chosen`: an unmarked failure on the served
    model (a pre-2a row, or any future path) is honoured as recorded."""
    unmarked = _row(0, attempts=["local-cheap", "local-cheap"], chosen="local-cheap",
                    backend_errors=[_same_model_failure()])
    assert recorded_failures(unmarked) == frozenset({"local-cheap"})
    marked = _row(1, attempts=["local-cheap", "local-cheap"], chosen="local-cheap",
                  backend_errors=[_same_model_failure(effort_escalation=True)])
    assert recorded_failures(marked) == frozenset()
    results, _e, _s = _run([unmarked, marked], _snap(ceiling=_effort_block()), _NOOP)
    by_id = {r.row["request_id"]: r.current for r in results}
    assert by_id["r000"].failed == ("local-cheap",)
    assert by_id["r001"].failed == () and by_id["r001"].model == "local-cheap"


def test_backend_errors_marks_the_effort_resend():
    from app.apps.outcomes import backend_errors
    err = {"type": "RuntimeError", "http_status": None, "kind": "other"}
    trace = [{"step": "router", "chosen": "m", "hop_index": 0},
             {"step": "gateway", "chosen": None, "attempted": "m", "hop_index": 1,
              "reasoning_effort_reason": "escalated", "backend_error": err},
             {"step": "gateway", "chosen": None, "attempted": "n", "hop_index": 2,
              "reasoning_effort_reason": "default", "backend_error": err}]
    entries = backend_errors(trace)
    assert entries[0]["effort_escalation"] is True
    assert "effort_escalation" not in entries[1]


def test_a_row_changed_in_both_arms_counts_once():
    """Drift: the current arm (app-a inherits shadow) sends nothing where the
    record says `low`; the proposal sends `high`. One changed row, priced per
    arm: current estimated from (model, None), proposed unpriced."""
    defaults = [_row(100 + i, application_id="app-b", completion_tokens=400)
                for i in range(EFFORT_MIN_SAMPLES)]
    target = _router_row(0, completion_tokens=100)
    snap = _snap(ceiling=_effort_block(), app_mode=None, extra_apps=[app_entry("app-b")])
    prop = {"schema": P, "routing": {"reasoning_effort_routing": {"default": "high"}},
            "apps": {"app-a": {"reasoning_effort_routing": "enforce"}}}
    results, _e, sim = _run([target, *defaults], snap, prop)
    r = next(x for x in results if x.row["request_id"] == "r000")
    assert r.current.effort_sent is None and r.current.effort_estimated
    assert r.proposed.effort_sent == "high" and r.proposed.effort_unpriced
    rows = sim["rows"]
    assert rows["effort_changed"] == 1
    assert rows["effort_estimated"] == {"current": 1, "proposed": 0}
    assert rows["effort_unpriced"] == {"current": 0, "proposed": 1}
    from app.eval.simulate import render_report
    assert "1 row(s) had their reasoning effort changed" in render_report(sim)


_HIGH_RULE = {"entities": ["US_SSN"], "sensitivity": "restricted", "risk_class": "high",
              "residency": "any", "require_verification": False}


def test_high_risk_entity_row_abstains_with_risk_floor():
    snap = _snap(ceiling=_effort_block())
    snap["apps"][0]["sensitivity_rules"] = [_HIGH_RULE]
    row = _row(0, detected_entity_types=["US_SSN"], attempts=["local-big"],
               chosen="local-big")
    results, _e, _s = _run([row], snap, _NOOP)
    arm = results[0].current
    assert arm.outcome == "routed"
    assert arm.effort_sent is None and arm.effort_source == "none"
    assert arm.effort_reason == "risk_floor"


def test_governance_require_verification_row_abstains_with_risk_floor():
    """Governance has no `min_tier` narrowing (`NARROWINGS`); the escalation
    floor `min_tier` is never applied by replay. The governance path to the
    hard abstain is `require_verification`."""
    row = _row(0, governance_state="degraded", governance_narrowing=["require_verification"])
    results, _e, _s = _run([row], _snap(ceiling=_effort_block()), _NOOP)
    arm = results[0].current
    assert arm.effort_sent is None and arm.effort_reason == "risk_floor"


# --- Task 8 carried item: the other replay callers price effort too ---------

def _drift_snap() -> dict:
    # app-a's NULL-recorded rows replay under enforce: the current arm sends
    # `low`, which differs from the record (model default).
    return _snap(ceiling=_effort_block(), app_mode="enforce",
                 extra_apps=[app_entry("app-b", reasoning_effort_routing="enforce")])


def test_narrowing_forecast_prices_effort_and_says_so():
    from app.eval.narrowing import forecast, forecast_doc, parse_scenario, render_forecast
    scn = parse_scenario({"schema": "routeforge.narrowing-scenario/v1",
                          "match": {"app": "app-a"}, "narrowing": ["max_tier=cheap"]})
    results, excluded, matched = asyncio.run(
        forecast(_priced_window(25), _drift_snap(), scn, base=BASE_SETTINGS))
    null_rows = [r for r in results if r.row.get("reasoning_effort_source") is None]
    assert null_rows and all(r.current.effort_estimated for r in null_rows)
    assert all(r.current.completion_tokens == 100 for r in null_rows)
    doc = forecast_doc(results, excluded, matched, scn, inputs={})
    assert doc["rows"]["effort_estimated"]["current"] == 25
    assert "25 row(s) had their reasoning effort changed" in render_forecast(doc)


def test_advisor_report_prices_effort_and_says_so():
    from app.eval.advisor_report import advisor_report, render_advisor_report
    doc = asyncio.run(advisor_report(_priced_window(25), _drift_snap(),
                                     base=BASE_SETTINGS, inputs={}))
    assert doc["rows"]["effort_changed"] == 25
    assert doc["rows"]["effort_estimated"]["current"] == 25
    report = render_advisor_report(doc)
    assert "25 row(s) had their reasoning effort changed" in report
    assert "baseline 25" in report


def test_shadow_prices_price_effort_and_say_so():
    from app.eval.shadow import render_shadow_section, shadow_prices
    block = asyncio.run(shadow_prices(_priced_window(25), _drift_snap(),
                                      base=BASE_SETTINGS))
    assert block["effort"]["estimated"] >= 25
    assert "Reasoning effort:" in render_shadow_section(block)
    # A window where no effort changes carries no `effort` key at all.
    quiet = asyncio.run(shadow_prices([_row(i) for i in range(5)],
                                      _snap(ceiling=None, app_mode=None),
                                      base=BASE_SETTINGS))
    assert "effort" not in quiet
