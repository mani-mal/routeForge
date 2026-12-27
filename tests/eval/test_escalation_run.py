"""B67 item 5, branch 1 (design §3.1-§3.10, §4 tests 4-10): the bench's
`confidences.jsonl`, `--escalation` on a live run, the three opened candidate
keys, the check's escalation block, the rule-8 check and the refusals.

No test makes a network call. A "live" run here is the runner's live path with
`make_backend` replaced by a recorded backend: the simulated answers of the
tiny suite in `tests/eval/test_runner.py`, each stamped with a fixed confidence
and source -- what a live provider's logprobs would have produced.
"""
from __future__ import annotations

import importlib.util
import io
import json
from contextlib import redirect_stdout
from pathlib import Path

import pytest
import yaml

from app.config.loader import load_settings
from app.eval import runner, strategies
from app.eval.candidate import NEEDS_ESCALATION, SCHEMA, CandidateError, load_candidate
from app.eval.endpoints import load_endpoints
from app.eval.escalation import ConfidenceError, ConfidenceTable
from app.eval.simulated import SimulatedBackend
from app.eval.strategies import Hop
from app.eval.version_check import (
    CHECK_DEFAULT_CONFIDENCE,
    CHECK_ESCALATION,
    CHECK_NO_ESCALATION_CHANGE,
    CheckPlan,
)
from tests.eval.test_runner import (
    DEFAULT_CASES,
    DEFAULT_ENDPOINTS,
    REPO_ROOT,
    _cli,
    _jsonl,
    _run,
    _write_inputs,
)

TIERS = load_settings().routing.tiers
ROUTER_ARMS = ("router_cold", "router_online", "router_warm_prior",
               "router_online:breaker_off")
#: The deployment's escalation threshold (config/routing.yaml).
THRESHOLD = load_settings().routing.confidence_escalation_threshold

#: endpoint -> (confidence, source): local-a's answers are below the threshold.
LOW_CHEAP = {"local-a": (0.3, "logprob"), "local-b": (0.95, "logprob"),
             "cloud-c": (0.99, "logprob")}
ALL_HIGH = {"local-a": (0.95, "logprob"), "local-b": (0.95, "logprob"),
            "cloud-c": (0.99, "logprob")}


class RecordedBackend:
    """The simulated answers, stamped with a recorded confidence."""

    def __init__(self, sim_specs, seed, confs):
        self._sim = SimulatedBackend(sim_specs, seed)
        self._confs = confs

    def set_case(self, case, index):
        self._sim.set_case(case, index)

    async def generate(self, model, *args, **kwargs):
        result = await self._sim.generate(model, *args, **kwargs)
        conf, source = self._confs[model]
        return result.model_copy(update={"confidence": conf, "confidence_source": source})


def _live(tmp_path, monkeypatch, confs, cases=None, endpoints=None, seed=0):
    """`(suite, live_endpoints)`; `runner.make_backend` patched to serve the
    simulated answers with `confs`."""
    endpoints = endpoints or DEFAULT_ENDPOINTS
    suite, sim_path = _write_inputs(tmp_path, cases, endpoints)
    live = [{**{k: v for k, v in e.items() if k != "simulated"},
             "live": {"endpoint": f"http://127.0.0.1:9/{e['slug']}"}} for e in endpoints]
    live_path = tmp_path / "live.yaml"
    live_path.write_text(yaml.safe_dump({"endpoints": live}))
    sim_specs, _ = load_endpoints(sim_path, live=False, tiers=TIERS)
    monkeypatch.setattr(runner, "make_backend",
                        lambda settings, registry: RecordedBackend(sim_specs, seed, confs))
    return suite, str(live_path)


def _candidate(tmp_path, routing, name="esc") -> str:
    path = tmp_path / f"candidate-{name}.yaml"
    path.write_text(yaml.safe_dump({"schema": SCHEMA, "name": name, "routing": routing}))
    return str(path)


def _choices(out, strategy):
    return [c for c in _jsonl(out / "choices.jsonl") if c["strategy"] == strategy]


# --------------------------------------------------------------------------
# §3.1 recording
# --------------------------------------------------------------------------

def test_a_live_run_writes_content_free_confidences(tmp_path, monkeypatch):
    suite, eps = _live(tmp_path, monkeypatch, LOW_CHEAP)
    out = tmp_path / "out"
    result = _run(suite, eps, out, live=True)
    assert result.exit_code == 0
    lines = _jsonl(out / "confidences.jsonl")
    ok_rows = [r for r in _jsonl(out / "matrix.jsonl") if r["error"] is None]
    assert len(lines) == len(ok_rows) > 0
    for line in lines:
        assert set(line) == {"case_id", "endpoint", "answer_confidence",
                             "answer_confidence_source"}
        assert (line["answer_confidence"], line["answer_confidence_source"]) == \
            LOW_CHEAP[line["endpoint"]]
    run = json.loads((out / "run.json").read_text())
    assert run["confidence"] == {"temperature": 4.0, "rows": len(lines),
                                 "sources": {"logprob": len(lines)}}
    # Without --escalation nothing else moves: no hops, no escalation keys.
    assert all("hops" not in c for c in _jsonl(out / "choices.jsonl"))
    metrics = json.loads((out / "metrics.json").read_text())
    assert "escalation" not in metrics and "floor_violations" not in metrics["policy"]
    assert "escalation" not in run


def test_recording_changes_no_other_live_output_byte_for_byte(tmp_path, monkeypatch):
    """The regression pin for live runs: recording confidences adds
    `confidences.jsonl` and run.json's `confidence` block and changes no other
    byte. (Simulated runs are pinned by tests/eval/test_bench_golden.py.)"""
    suite, eps = _live(tmp_path, monkeypatch, LOW_CHEAP)
    _run(suite, eps, tmp_path / "rec", live=True)
    real = runner._sweep_one

    async def unrecorded(*args, confidence_out=None, **kwargs):
        return await real(*args, **kwargs)

    monkeypatch.setattr(runner, "_sweep_one", unrecorded)
    _run(suite, eps, tmp_path / "plain", live=True)
    for name in ("matrix.jsonl", "choices.jsonl", "metrics.json"):
        assert (tmp_path / "rec" / name).read_bytes() == \
            (tmp_path / "plain" / name).read_bytes(), name
    rec, plain = (json.loads((tmp_path / d / "run.json").read_text())
                  for d in ("rec", "plain"))
    assert rec["confidence"]["rows"] > 0 and plain["confidence"]["rows"] == 0
    for doc in (rec, plain):
        for key in ("confidence", "started_at", "finished_at"):
            doc.pop(key)
    assert rec == plain


def test_the_float_is_written_unrounded(tmp_path, monkeypatch):
    conf = 0.6 - 1e-15
    suite, eps = _live(tmp_path, monkeypatch, {**LOW_CHEAP, "local-a": (conf, "logprob")})
    out = tmp_path / "out"
    _run(suite, eps, out, live=True)
    values = {line["answer_confidence"] for line in _jsonl(out / "confidences.jsonl")
              if line["endpoint"] == "local-a"}
    assert values == {conf}


def test_a_simulated_run_writes_no_confidences(tmp_path):
    suite, eps = _write_inputs(tmp_path)
    out = tmp_path / "out"
    assert _run(suite, eps, out).exit_code == 0
    assert not (out / "confidences.jsonl").exists()
    run = json.loads((out / "run.json").read_text())
    assert "confidence" not in run and "escalation" not in run["args"]


# --------------------------------------------------------------------------
# §3.2-3.3 the escalation-aware arms
# --------------------------------------------------------------------------

def test_escalation_router_arms_replay_and_baselines_do_not(tmp_path, monkeypatch):
    suite, eps = _live(tmp_path, monkeypatch, LOW_CHEAP)
    out = tmp_path / "out"
    result = _run(suite, eps, out, live=True, escalation=True)
    assert result.exit_code == 0
    metrics = result.metrics
    for arm in ROUTER_ARMS:
        assert arm in metrics["escalation"]["arms"], arm
    assert "cheapest" not in metrics["escalation"]["arms"]
    assert all("hops" not in c for c in _choices(out, "cheapest"))
    assert all("hops" not in c for c in _choices(out, "best_published_quality"))
    cold = _choices(out, "router_cold")
    assert all("hops" in c for c in cold)
    escalated = [c for c in cold if any(h["kind"] == "escalation" for h in c["hops"])]
    assert escalated, "local-a answers at 0.3 < 0.6 must escalate"
    rows = {(r["case_id"], r["endpoint"]): r for r in _jsonl(out / "matrix.jsonl")}
    for c in escalated:
        first = c["hops"][0]
        assert first["endpoint"] == "local-a" and first["outcome"] == "superseded"
        # every paid call is costed, the first answer's included
        paid = sum(rows[(c["case_id"], h["endpoint"])]["cost_usd"] for h in c["hops"]
                   if h["outcome"] != "failed")
        assert c["cost_usd"] == pytest.approx(paid)
        assert c["cost_usd"] >= rows[(c["case_id"], "local-a")]["cost_usd"]
        assert c["attempts"] == [h["endpoint"] for h in c["hops"]]
    assert metrics["policy"]["floor_violations"] == 0
    stats = metrics["escalation"]["arms"]["router_cold"]
    assert stats["escalated_cases"] == len(escalated)
    run = json.loads((out / "run.json").read_text())
    assert run["args"]["escalation"] is True and "escalation" in run["notes"]
    assert run["escalation"]["params"]["router_cold"] == {
        "confidence_escalation_threshold": THRESHOLD, "max_escalations": 1,
        "confidence_logprob_temperature": 4.0, "recorded_temperature": 4.0}
    assert "## Escalation replay" in (out / "report.md").read_text()


def test_onprem_only_escalation_never_reaches_cloud(tmp_path, monkeypatch):
    """The onprem_only case clamps: its hops stay on-prem (rule 8)."""
    suite, eps = _live(tmp_path, monkeypatch, {k: (0.1, "logprob") for k in LOW_CHEAP})
    out = tmp_path / "out"
    result = _run(suite, eps, out, live=True, escalation=True)
    assert result.exit_code == 0
    for arm in ROUTER_ARMS:
        for c in _choices(out, arm):
            if c["case_id"] == "onprem-1":
                assert all(h["endpoint"] != "cloud-c" for h in c["hops"]), (arm, c)
    assert result.metrics["policy"]["floor_violations"] == 0


def test_no_escalation_firing_equals_the_plain_run(tmp_path, monkeypatch):
    """§4 test 4: with every confidence above the threshold, every arm's
    figures equal the run without --escalation."""
    suite, eps = _live(tmp_path, monkeypatch, ALL_HIGH)
    plain = _run(suite, eps, tmp_path / "plain", live=True)
    esc = _run(suite, eps, tmp_path / "esc", live=True, escalation=True)
    assert esc.metrics["strategies"] == plain.metrics["strategies"]
    for arm in ROUTER_ARMS:
        assert esc.metrics["escalation"]["arms"][arm]["escalations"] == 0


def test_a_zero_threshold_candidate_equals_the_plain_candidate_free_arms(
        tmp_path, monkeypatch):
    suite, eps = _live(tmp_path, monkeypatch, LOW_CHEAP)
    plain = _run(suite, eps, tmp_path / "plain", live=True)
    esc = _run(suite, eps, tmp_path / "esc", live=True, escalation=True,
               candidate_path=_candidate(tmp_path, {"confidence_escalation_threshold": 0.0}))
    for arm in ("router_cold", "router_warm_prior", "router_online"):
        assert esc.metrics["strategies"][f"{arm}:candidate"] == \
            plain.metrics["strategies"][arm], arm


def test_raising_the_threshold_never_lowers_the_escalated_share(tmp_path, monkeypatch):
    """§4 test 5 (monotonicity), on the cold candidate arm."""
    confs = {"local-a": (0.45, "logprob"), "local-b": (0.7, "logprob"),
             "cloud-c": (0.99, "logprob")}
    suite, eps = _live(tmp_path, monkeypatch, confs)
    shares = []
    for i, thr in enumerate((0.0, 0.5, 0.8, 1.0)):
        r = _run(suite, eps, tmp_path / f"o{i}", live=True, escalation=True,
                 candidate_path=_candidate(tmp_path, {
                     "confidence_escalation_threshold": thr, "max_escalations": 2},
                     name=f"t{i}"))
        shares.append(r.metrics["escalation"]["arms"]["router_cold:candidate"][
            "escalated_share"])
    assert shares == sorted(shares) and shares[0] == 0.0 and shares[-1] > 0


# --------------------------------------------------------------------------
# §3.4 the opened keys; §3.8 the check
# --------------------------------------------------------------------------

def test_the_three_keys_are_refused_without_escalation(tmp_path):
    for key, value in (("confidence_escalation_threshold", 0.5), ("max_escalations", 2),
                       ("confidence_logprob_temperature", 2.0)):
        path = _candidate(tmp_path, {key: value}, name=key)
        with pytest.raises(CandidateError, match="needs --escalation"):
            load_candidate(path)
        assert load_candidate(path, escalation=True).routing == {key: value}
    assert "needs --escalation, on a live run" in NEEDS_ESCALATION
    # Branch 2: offline replay exists now, and the reason offers it (it used to
    # say "not available yet", M1 of the branch-1 review).
    assert "--from-run" in NEEDS_ESCALATION and "not available yet" not in NEEDS_ESCALATION


@pytest.mark.parametrize("routing", [
    {"confidence_escalation_threshold": 1.5}, {"confidence_escalation_threshold": -0.1},
    {"max_escalations": -1}, {"max_escalations": 1.5}, {"max_escalations": True},
    {"confidence_logprob_temperature": 0}, {"confidence_logprob_temperature": -2.0},
])
def test_escalation_values_out_of_range_are_refused_by_name(tmp_path, routing):
    key = next(iter(routing))
    with pytest.raises(CandidateError, match=f"routing.{key}"):
        load_candidate(_candidate(tmp_path, routing), escalation=True)


def test_a_threshold_check_carries_the_escalation_block(tmp_path, monkeypatch):
    suite, eps = _live(tmp_path, monkeypatch, LOW_CHEAP)
    out = tmp_path / "out"
    result = _run(suite, eps, out, live=True, escalation=True,
                  candidate_path=_candidate(tmp_path, {"confidence_escalation_threshold": 0.0}),
                  check_plan=CheckPlan(tolerances={"pass_rate": 0.5}))
    check = result.check
    esc = check["escalation"]
    assert esc["cases_changed"] > 0
    assert esc["params"]["candidate"]["confidence_escalation_threshold"] == 0.0
    assert esc["candidate"]["escalated_cases"] == 0
    assert check["hard"]["candidate_floor_violations"] == 0
    assert CHECK_ESCALATION in check["caveats"]
    md = (out / "check.md").read_text()
    assert CHECK_ESCALATION in md and "## Escalation (shown, not judged)" in md
    assert "cases_changed" in md


def test_figures_judged_is_unchanged_by_escalation(tmp_path, monkeypatch):
    suite, eps = _live(tmp_path, monkeypatch, LOW_CHEAP)
    plan = CheckPlan(tolerances={"pass_rate": 0.5, "cost_regret": 1.0})
    weights = {"weights": dict(load_settings().routing.weights)}
    plain = _run(suite, eps, tmp_path / "p", live=True,
                 candidate_path=_candidate(tmp_path, weights, name="w"), check_plan=plan)
    esc = _run(suite, eps, tmp_path / "e", live=True, escalation=True,
               candidate_path=_candidate(tmp_path, {"max_escalations": 0}, name="m"),
               check_plan=plan)
    assert esc.check["judged"]["figures"] == plain.check["judged"]["figures"]


def test_a_candidate_changing_nothing_says_so(tmp_path, monkeypatch):
    suite, eps = _live(tmp_path, monkeypatch, ALL_HIGH)
    out = tmp_path / "out"
    result = _run(suite, eps, out, live=True, escalation=True,
                  candidate_path=_candidate(tmp_path, {"confidence_escalation_threshold": 0.5}))
    assert result.check["escalation"]["cases_changed"] == 0
    assert CHECK_NO_ESCALATION_CHANGE in result.check["notes"]
    assert CHECK_NO_ESCALATION_CHANGE in (out / "check.md").read_text()


def test_a_temperature_candidate_remaps_logprob_rows(tmp_path, monkeypatch):
    """0.3 recorded at T=4 reads 0.3 ** (4/40) ~ 0.886 at T=40: no escalation."""
    suite, eps = _live(tmp_path, monkeypatch, LOW_CHEAP)
    result = _run(suite, eps, tmp_path / "out", live=True, escalation=True,
                  candidate_path=_candidate(tmp_path, {"confidence_logprob_temperature": 40.0}))
    arms = result.metrics["escalation"]["arms"]
    assert arms["router_cold"]["escalations"] > 0
    assert arms["router_cold:candidate"]["escalations"] == 0
    assert result.check["escalation"]["cases_changed"] > 0


def test_default_sourced_confidences_count_and_are_shown(tmp_path, monkeypatch):
    """§3.10: a no-logprob answer reads 0.9 and is never remapped; its share is
    printed. A 0.95 threshold escalates it, as production would."""
    confs = {k: (0.9, "default") for k in LOW_CHEAP}
    suite, eps = _live(tmp_path, monkeypatch, confs)
    out = tmp_path / "out"
    result = _run(suite, eps, out, live=True, escalation=True,
                  candidate_path=_candidate(tmp_path, {
                      "confidence_escalation_threshold": 0.95,
                      "confidence_logprob_temperature": 1.0}))
    arms = result.metrics["escalation"]["arms"]
    assert arms["router_cold"]["default_confidence_share"] == 1.0
    assert arms["router_cold"]["escalations"] == 0          # 0.9 < 0.6 is false
    assert arms["router_cold:candidate"]["escalations"] > 0  # 0.9 < 0.95
    assert result.check["escalation"]["constant_confidence"] is True
    assert CHECK_DEFAULT_CONFIDENCE in (out / "check.md").read_text()


def test_a_threshold_of_exactly_point_nine_does_not_escalate_a_default_row(
        tmp_path, monkeypatch):
    confs = {k: (0.9, "default") for k in LOW_CHEAP}
    suite, eps = _live(tmp_path, monkeypatch, confs)
    result = _run(suite, eps, tmp_path / "out", live=True, escalation=True,
                  candidate_path=_candidate(tmp_path, {"confidence_escalation_threshold": 0.9}))
    assert result.metrics["escalation"]["arms"]["router_cold:candidate"]["escalations"] == 0


def test_a_baseline_candidate_escalates_at_its_own_values(tmp_path, monkeypatch):
    suite, eps = _live(tmp_path, monkeypatch, LOW_CHEAP)
    result = _run(suite, eps, tmp_path / "out", live=True, escalation=True,
                  candidate_path=_candidate(tmp_path, {"confidence_escalation_threshold": 0.5},
                                            name="c"),
                  baseline_candidate_path=_candidate(
                      tmp_path, {"confidence_escalation_threshold": 0.0}, name="b"))
    params = result.metrics["escalation"]["params"]
    assert params["router_online"]["confidence_escalation_threshold"] == 0.0
    assert params["router_online:candidate"]["confidence_escalation_threshold"] == 0.5
    assert result.metrics["escalation"]["arms"]["router_online"]["escalations"] == 0


# --------------------------------------------------------------------------
# §3.9 rule 8
# --------------------------------------------------------------------------

@pytest.mark.parametrize("recorded_min_tier", ["kept", "dropped"])
def test_a_broken_mirror_trips_floor_violations_and_exits_2(tmp_path, monkeypatch,
                                                             recorded_min_tier):
    """§4 test 7: a mirror that drops the escalation floor -- serving the cheap
    endpoint again after an escalation to mid -- is caught by the independent
    check, whatever the tolerances, whether or not its hop record still
    carries `min_tier` (I1: the check never reads it)."""
    real = strategies._router_escalation_chain

    def broken(*args, **kwargs):
        chain = real(*args, **kwargs)
        if chain.escalations == 0 or len(chain.hops) < 2:
            return chain
        last = chain.hops[-1]
        if last.min_tier is None or last.outcome == "failed":
            return chain
        cheap = chain.hops[0].endpoint
        hops = (*chain.hops[:-1], Hop(
            cheap, last.kind, "repeat", "cheap",
            last.min_tier if recorded_min_tier == "kept" else None, last.confidence))
        return strategies.EscalationChain(hops, cheap, chain.escalations,
                                          chain.escalation_skipped, False)

    monkeypatch.setattr(strategies, "_router_escalation_chain", broken)
    suite, eps = _live(tmp_path, monkeypatch, LOW_CHEAP)
    out = tmp_path / "out"
    result = _run(suite, eps, out, live=True, escalation=True,
                  candidate_path=_candidate(tmp_path, {"max_escalations": 1}),
                  check_plan=CheckPlan(tolerances={"pass_rate": 1.0}))
    assert result.metrics["policy"]["floor_violations"] > 0
    assert result.metrics["exit_code"] == 2
    assert result.check["verdict"] == "hard_fail" and result.exit_code == 2
    assert result.check["hard"]["candidate_floor_violations"] > 0


def test_failover_with_min_tier_dropped_onto_cheap_exits_2(tmp_path, monkeypatch):
    """I1, the reviewer's scenario end to end: escalation from cheap, the mid
    retry fails, and a mirror that drops `min_tier` on the failover re-select
    (and records the drop) serves another cheap model. The record is
    self-consistent, so only the rule-8 check can catch it."""
    from tests.eval.test_runner import _endpoint
    endpoints = [*DEFAULT_ENDPOINTS[:1],
                 _endpoint("local-b", tier="mid", price=0.5, quality=0.95, latency=500,
                           outages=[{"from": 0, "to": 99}]),
                 *DEFAULT_ENDPOINTS[2:],
                 _endpoint("local-d", tier="cheap", price=0.2, quality=0.8, latency=300)]
    confs = {**LOW_CHEAP, "local-d": (0.95, "logprob")}
    real = strategies._router_escalation_chain

    def dropping(*args, **kwargs):
        chain = real(*args, **kwargs)
        h = chain.hops
        if (len(h) >= 3 and h[0].endpoint == "local-a" and h[1].endpoint == "local-b"
                and h[1].outcome == "failed"):
            hops = (Hop("local-a", "first", "superseded", "cheap", None, h[0].confidence),
                    Hop("local-b", "escalation", "failed", "mid", None),
                    Hop("local-d", "failover", "served", "cheap", None, 0.95))
            return strategies.EscalationChain(hops, "local-d", 1, False, False)
        return chain

    monkeypatch.setattr(strategies, "_router_escalation_chain", dropping)
    suite, eps = _live(tmp_path, monkeypatch, confs, endpoints=endpoints)
    out = tmp_path / "out"
    result = _run(suite, eps, out, live=True, escalation=True)
    dropped = [c for c in _choices(out, "router_cold")
               if [h["endpoint"] for h in c["hops"]] == ["local-a", "local-b", "local-d"]]
    assert dropped, "the scenario must occur on at least one case"
    assert result.metrics["strategies"]["router_cold"]["violation_rate"] == 0.0
    assert result.metrics["escalation"]["arms"]["router_cold"]["floor_violations"] > 0
    assert result.metrics["exit_code"] == 2 and result.exit_code == 2


# --------------------------------------------------------------------------
# refusals and usage errors (§4 test 8)
# --------------------------------------------------------------------------

def test_escalation_on_a_simulated_run_is_a_load_error(tmp_path, capsys):
    suite, eps = _write_inputs(tmp_path)
    out = tmp_path / "out"
    result = _run(suite, eps, out, escalation=True)
    assert result.exit_code == 1 and not out.exists()
    assert "--escalation needs --live" in capsys.readouterr().err


def test_cli_refuses_escalation_without_live_and_with_check_seeds(tmp_path):
    suite, eps = _write_inputs(tmp_path)
    proc = _cli("--suite", suite, "--endpoints", eps, "--out", str(tmp_path / "o"),
                "--escalation")
    assert proc.returncode == 1 and "--escalation needs --live" in proc.stderr
    cand = _candidate(tmp_path, {"confidence_escalation_threshold": 0.5})
    proc = _cli("--suite", suite, "--endpoints", eps, "--out", str(tmp_path / "o"),
                "--escalation", "--live", "--candidate", cand, "--check-seeds", "0-1")
    assert proc.returncode == 1
    assert "one recorded live draw; --check-seeds varies a simulated draw" in proc.stderr
    assert not (tmp_path / "o").exists()


def test_a_threshold_key_without_escalation_is_refused_by_the_run(tmp_path, monkeypatch,
                                                                   capsys):
    suite, eps = _live(tmp_path, monkeypatch, LOW_CHEAP)
    result = _run(suite, eps, tmp_path / "out", live=True,
                  candidate_path=_candidate(tmp_path, {"confidence_escalation_threshold": 0.5}))
    assert result.exit_code == 1
    assert "needs --escalation" in capsys.readouterr().err


def test_effort_first_escalation_is_refused(tmp_path, monkeypatch, capsys):
    real = runner.load_settings

    def effort_first(*args, **kwargs):
        s = real(*args, **kwargs)
        s.routing.reasoning_effort_routing.mode = "enforce"
        s.routing.reasoning_effort_routing.escalate_effort_first = True
        return s

    monkeypatch.setattr(runner, "load_settings", effort_first)
    suite, eps = _live(tmp_path, monkeypatch, LOW_CHEAP)
    result = _run(suite, eps, tmp_path / "out", live=True, escalation=True)
    assert result.exit_code == 1
    assert "escalate_effort_first" in capsys.readouterr().err


def test_too_small_seconds_per_case_for_the_hop_bound_exits_1(tmp_path, monkeypatch, capsys):
    """attempt_cap 3 x (1 + max_escalations 2) = 9 sub-steps need > 0.009 s."""
    suite, eps = _live(tmp_path, monkeypatch, LOW_CHEAP)
    result = _run(suite, eps, tmp_path / "out", live=True, escalation=True,
                  seconds_per_case=0.005,
                  candidate_path=_candidate(tmp_path, {"max_escalations": 2}))
    assert result.exit_code == 1
    assert "1 + max_escalations=2" in capsys.readouterr().err


def test_a_missing_or_none_confidence_is_a_named_error():
    table = ConfidenceTable("c1", {"a": (None, "none"), "b": (0.4, "logprob")})
    with pytest.raises(ConfidenceError, match="'a'"):
        table.conf_of("a")
    with pytest.raises(ConfidenceError, match="no recorded confidence"):
        table.conf_of("z")
    assert table.conf_of("b") == (0.4, "logprob")


def test_a_none_confidence_stops_the_run_with_exit_1(tmp_path, monkeypatch, capsys):
    def none_conf(self, endpoint):
        raise ConfidenceError(f"case {self.case_id!r}, endpoint {endpoint!r}: none")

    monkeypatch.setattr(ConfidenceTable, "conf_of", none_conf)
    suite, eps = _live(tmp_path, monkeypatch, LOW_CHEAP)
    result = _run(suite, eps, tmp_path / "out", live=True, escalation=True)
    assert result.exit_code == 1
    assert "confidence error" in capsys.readouterr().err


def test_the_live_budget_line_names_zero_extra_calls(tmp_path, monkeypatch):
    suite, eps = _live(tmp_path, monkeypatch, LOW_CHEAP)
    spec = importlib.util.spec_from_file_location(
        "feasible_bench_cli", REPO_ROOT / "scripts" / "feasible_bench.py")
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    buf = io.StringIO()
    with redirect_stdout(buf):
        assert cli._confirm_live(suite, eps, True, 0, escalation=True)
    assert "escalation replay: 0 extra calls" in buf.getvalue()
    buf = io.StringIO()
    with redirect_stdout(buf):
        cli._confirm_live(suite, eps, True, 0)
    assert "escalation replay" not in buf.getvalue()
    assert len(DEFAULT_CASES) == 5 and Path(eps).is_file()


def test_an_aborted_live_run_keeps_its_streamed_confidences(tmp_path, monkeypatch, capsys):
    """M4: confidences.jsonl is streamed and flushed per row like matrix.jsonl,
    so a run that stops after paid calls keeps the sidecar a replay needs."""
    def stop(self, endpoint):
        raise ConfidenceError(f"case {self.case_id!r}, endpoint {endpoint!r}: stop")

    monkeypatch.setattr(ConfidenceTable, "conf_of", stop)
    suite, eps = _live(tmp_path, monkeypatch, LOW_CHEAP)
    out = tmp_path / "out"
    result = _run(suite, eps, out, live=True, escalation=True)
    assert result.exit_code == 1
    lines = _jsonl(out / "confidences.jsonl")
    matrix = [r for r in _jsonl(out / "matrix.jsonl") if r["error"] is None]
    assert lines and len(lines) == len(matrix)
    assert {(x["case_id"], x["endpoint"]) for x in lines} == \
        {(r["case_id"], r["endpoint"]) for r in matrix}
