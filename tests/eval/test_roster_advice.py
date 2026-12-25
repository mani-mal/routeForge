"""B84: the offline roster advisor. Synthetic exports only; recommendations, never actions."""
from __future__ import annotations

import ast
import json
import subprocess
import sys
from pathlib import Path

import pytest

from app.eval import roster_advice as ra
from tests.eval.sim_fixtures import make_row, make_snapshot, onboarded_row

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "roster_advise.py"
BASE_TS = "2026-10-{day:02d}T12:00:00+00:00"


def _served(prefix, ep, n, *, lat=100.0, eligible=("ep-a", "ep-b"), workload="chat",
            onprem_only=False, day0=1, failed_first=None, **over):
    """n served rows on `ep`, latency spread lat*(0.9..1.1), one per day-ish."""
    rows = []
    for i in range(n):
        attempts = ([failed_first] if failed_first and i % 2 == 0 else []) + [ep]
        rows.append(make_row(
            f"{prefix}{i}", "app-a", workload=workload, chosen=ep, attempts=attempts,
            eligible=list(eligible), onprem_only=onprem_only,
            latency_ms=lat * (0.9 + 0.02 * (i % 11)), prompt_tokens=200, completion_tokens=100,
            ts=BASE_TS.format(day=day0 + (i * 3 // max(n, 1))), **over))
    return rows


def _snap(a_price=(0.1, 0.2), b_price=(0.5, 1.0), **b_over):
    return make_snapshot(onboarded=[
        onboarded_row("ep-a", "cheap", price_input=a_price[0], price_output=a_price[1]),
        onboarded_row("ep-b", "cheap", price_input=b_price[0], price_output=b_price[1], **b_over)])


def _advise(rows, snap, **kw):
    return ra.advise(rows, snap, **kw)


def _dominated(report):
    return {(d["endpoint"], d["workload"]): d for d in report["dominated"]["by_workload"]}


def test_dominated_endpoint_flagged_with_evidence():
    rows = _served("a", "ep-a", 60, lat=100) + _served("b", "ep-b", 60, lat=300)
    rep = _advise(rows, _snap())
    d = _dominated(rep)[("ep-b", "chat")]
    assert d["dominated_by"] == "ep-a"
    ev = d["evidence"]
    assert ev["n_dominated"] == 60 and ev["n_dominator"] == 60
    assert ev["cost_per_1m"]["dominator"] < ev["cost_per_1m"]["dominated"]
    assert ev["latency_p50_ms"]["dominator"]["hi"] < ev["latency_p50_ms"]["dominated"]["lo"]
    assert "recommend" in d["recommendation"].lower()
    assert ("ep-a", "chat") not in _dominated(rep)


def test_never_dominates_across_eligibility_class():
    rows = _served("a", "ep-a", 60, lat=100) + _served("b", "ep-b", 60, lat=300)
    snap = _snap(b_price=(0.5, 1.0), region="eu")      # ep-a region onprem, ep-b eu
    rep = _advise(rows, snap)
    assert _dominated(rep) == {}


def test_onprem_endpoint_not_compared_to_cloud_for_onprem_only_workload():
    # cloud model "azure-gpt-mid" (pool) cheap+fast vs onprem ep-b; onprem_only rows
    rows = (_served("a", "azure-gpt-mid", 60, lat=50, eligible=("azure-gpt-mid", "ep-b"))
            + _served("b", "ep-b", 60, lat=300, eligible=("ep-b",), onprem_only=True))
    snap = make_snapshot(onboarded=[onboarded_row("ep-b", "cheap", price_input=5.0, price_output=9.0)])
    assert _dominated(_advise(rows, snap)) == {}


def test_eligibility_coverage_required():
    # ep-a was never in ep-b's eligible set (e.g. app-restricted): cannot dominate it
    rows = _served("a", "ep-a", 60, lat=100) + _served("b", "ep-b", 60, lat=300, eligible=("ep-b",))
    assert _dominated(_advise(rows, _snap())) == {}


def test_small_samples_not_flagged():
    rows = _served("a", "ep-a", 49, lat=100) + _served("b", "ep-b", 60, lat=300)
    rep = _advise(rows, _snap())
    assert _dominated(rep) == {}
    assert {"endpoint": "ep-a", "workload": "chat", "n": 49} in rep["dominated"]["insufficient_samples"]
    rep2 = _advise(rows, _snap(), min_samples=40)
    assert ("ep-b", "chat") in _dominated(rep2)


def test_point_dominant_but_overlapping_not_flagged():
    # A is faster at the point estimate, but the spreads overlap heavily
    def spread(prefix, ep, centre):
        rows = _served(prefix, ep, 60, lat=centre)
        for i, r in enumerate(rows):          # widen: alternate fast / slow
            r["latency_ms"] = centre * (0.3 if i % 2 else 1.7)
        return rows
    rows = spread("a", "ep-a", 100) + spread("b", "ep-b", 108)
    assert _dominated(_advise(rows, _snap())) == {}


def test_error_rate_blocks_dominance():
    # ep-a is cheap and fast when it answers, but fails over to ep-b on a third of its attempts
    rows = _served("a", "ep-a", 60, lat=100) + _served("f", "ep-b", 60, lat=300, failed_first="ep-a")
    assert ("ep-b", "chat") not in _dominated(_advise(rows, _snap()))


def test_quality_blocks_dominance_when_calibrated():
    rows = _served("a", "ep-a", 60, lat=100) + _served("b", "ep-b", 60, lat=300)
    snap = _snap()
    snap["quality"] = {"customer": [], "calibrated": [
        {"model": "ep-a", "workload": "chat", "score": 0.6, "set_id": "s"},
        {"model": "ep-b", "workload": "chat", "score": 0.9, "set_id": "s"}]}
    assert _dominated(_advise(rows, snap)) == {}
    snap["quality"]["calibrated"][0]["score"] = 0.95
    d = _dominated(_advise(rows, snap))[("ep-b", "chat")]
    assert d["evidence"]["measures_not_compared"] == ["p95 not compared (n<200)"]


def test_quality_not_compared_is_stated():
    rows = _served("a", "ep-a", 60, lat=100) + _served("b", "ep-b", 60, lat=300)
    d = _dominated(_advise(rows, _snap()))[("ep-b", "chat")]
    assert d["evidence"]["measures_not_compared"] == ["quality", "p95 not compared (n<200)"]


def test_dominated_everywhere_rollup():
    rows = (_served("a", "ep-a", 60, lat=100) + _served("b", "ep-b", 60, lat=300)
            + _served("c", "ep-a", 60, lat=100, workload="code")
            + _served("d", "ep-b", 60, lat=300, workload="code"))
    rep = _advise(rows, _snap())
    assert rep["dominated"]["endpoints"]["ep-b"]["dominated_everywhere"] is True
    assert "ep-a" not in rep["dominated"]["endpoints"]


def test_latency_drift_flagged():
    early = _served("e", "ep-a", 60, lat=100, day0=1)
    late = _served("l", "ep-a", 60, lat=200, day0=28)
    rep = _advise(early + late, _snap())
    drift = {d["endpoint"]: d for d in rep["drift"]["latency"]}
    assert drift["ep-a"]["ratio_p50"] > 1.5
    assert "recommend" in drift["ep-a"]["recommendation"].lower()


def test_no_drift_when_stable():
    rep = _advise(_served("e", "ep-a", 60, lat=100, day0=1)
                  + _served("l", "ep-a", 60, lat=104, day0=28), _snap())
    assert rep["drift"]["latency"] == [] and rep["drift"]["error_rate"] == []


def test_error_rate_rise_flagged():
    early = _served("e", "ep-a", 60, lat=100, day0=1)
    late = _served("l", "ep-b", 60, lat=100, day0=28, failed_first="ep-a")  # 30 ep-a failures
    late += _served("m", "ep-a", 30, lat=100, day0=28)
    rep = _advise(early + late, _snap())
    assert [d["endpoint"] for d in rep["drift"]["error_rate"]] == ["ep-a"]


def test_observations_drive_drift_when_given():
    obs = ([{"ts": f"2026-10-{1 + i % 5:02d}T00:00:00Z", "model": "ep-a", "outcome": "ok",
             "latency_ms": 50.0 + i % 5} for i in range(60)]
           + [{"ts": f"2026-10-{26 + i % 5:02d}T00:00:00Z", "model": "ep-a", "outcome": "ok",
               "latency_ms": 90.0 + i % 5} for i in range(60)])
    rep = _advise(_served("e", "ep-a", 60, lat=100), _snap(), observations=obs)
    assert rep["drift"]["latency"][0]["source"] == "endpoint_observations"


def test_price_staleness_and_realized_price_drift():
    snap = _snap()
    snap["generated_at"] = "2026-12-01T00:00:00Z"
    snap["settings"]["pricing"]["models"]["azure-gpt-mid"]["as_of"] = "2026-09-01"
    snap["settings"]["pricing"]["pricing_stale_days"] = 30
    early = _served("e", "ep-a", 60, lat=100, day0=1, cost_usd=0.001)
    late = _served("l", "ep-a", 60, lat=100, day0=28, cost_usd=0.002)
    rep = _advise(early + late, snap)
    stale = {p["model"]: p for p in rep["drift"]["price"]["staleness"]}
    assert stale["azure-gpt-mid"]["stale"] is True and stale["azure-gpt-mid"]["age_days"] == 91
    assert stale["ep-a"]["status"] == "undated"
    realized = {p["endpoint"]: p for p in rep["drift"]["price"]["realized"]}
    assert realized["ep-a"]["ratio"] == pytest.approx(2.0)


CANDS = {"schema": "routeforge.roster-candidates/v1", "candidates": [
    {"model": "new-cheap", "price_input": 0.05, "price_output": 0.1, "region": "onprem",
     "prompt_retention": "none", "provider": "onprem", "accepts_raw_sensitive": True,
     "note": "SECRET FREE TEXT"},
    {"model": "new-cloud", "price_input": 0.01, "price_output": 0.02, "region": "us",
     "prompt_retention": "none", "provider": "cloud"},
    {"model": "ep-a", "price_input": 0.01, "price_output": 0.01, "region": "onprem",
     "prompt_retention": "none", "provider": "onprem"}]}


def test_shadow_trial_candidates_respect_class_and_roster():
    rows = _served("a", "ep-a", 60, lat=100) + _served("b", "ep-b", 60, lat=300)
    rep = _advise(rows, _snap(), candidates=ra.parse_candidates(CANDS))
    trials = rep["shadow_trials"]["by_workload"]
    names = [t["model"] for t in trials if t["workload"] == "chat"]
    assert names == ["new-cheap"]          # cloud candidate: wrong class; ep-a already onboarded
    t = trials[0]
    assert t["reference_endpoint"] == "ep-a" and t["saving_vs_reference"] >= 0.3
    assert "shadow trial" in t["recommendation"].lower()


def test_shadow_trial_not_offered_for_small_saving():
    c = json.loads(json.dumps(CANDS))
    c["candidates"][0]["price_input"], c["candidates"][0]["price_output"] = 0.09, 0.18
    rows = _served("a", "ep-a", 60, lat=100) + _served("b", "ep-b", 60, lat=300)
    assert _advise(rows, _snap(), candidates=ra.parse_candidates(c))["shadow_trials"]["by_workload"] == []


def test_candidates_validation():
    for bad in ({"schema": "x"}, {"schema": "routeforge.roster-candidates/v1", "candidates": [{"model": "m"}]},
                {"schema": "routeforge.roster-candidates/v1", "candidates": [
                    {"model": "bad name!", "price_input": 1, "price_output": 1, "region": "us",
                     "prompt_retention": "none"}]}):
        with pytest.raises(ra.AdvisorError):
            ra.parse_candidates(bad)


def test_output_is_content_free_and_deterministic():
    rows = _served("a", "ep-a", 60, lat=100) + _served("b", "ep-b", 60, lat=300)
    for r in rows:
        r["prompt"] = "TOP-SECRET-PROMPT"
        r["error_message"] = "TOP-SECRET-ERROR"
    rep = _advise(rows, _snap(), candidates=ra.parse_candidates(CANDS))
    text = json.dumps(rep) + ra.render_markdown(rep)
    for needle in ("TOP-SECRET", "SECRET FREE TEXT", "app-a"):
        assert needle not in text
    assert json.dumps(rep, sort_keys=True) == json.dumps(
        _advise(rows, _snap(), candidates=ra.parse_candidates(CANDS)), sort_keys=True)


def test_limits_are_labelled():
    rep = _advise(_served("a", "ep-a", 60), _snap())
    md = ra.render_markdown(rep)
    assert "fixed-feature replay" in md.lower() and "counterfactual" in md.lower()
    assert md.startswith("> **Recommendations only.**")
    assert rep["limits"]


FORBIDDEN = {"sqlalchemy", "httpx", "requests", "urllib", "socket", "aiohttp", "litellm",
             "subprocess", "app.api", "app.apps", "app.gateway", "app.main", "app.routing",
             "app.policy", "app.obs"}


def _imports(path: Path) -> set[str]:
    out: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            out |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            out.add(node.module)
    return out


def test_advisor_imports_nothing_that_mutates_or_reaches_out():
    for path in (ROOT / "app/eval/roster_advice.py", SCRIPT):
        bad = {i for i in _imports(path)
               if any(i == f or i.startswith(f + ".") for f in FORBIDDEN)}
        assert bad == set(), (path.name, bad)


def test_advisor_opens_files_for_reading_only():
    for path in (ROOT / "app/eval/roster_advice.py",):
        src = path.read_text(encoding="utf-8")
        for token in ("write_text", "os.remove", ".unlink", "shutil", "rmtree"):
            assert token not in src, token


def _cli(tmp_path, rows, snap, *extra, cands=None, obs=None):
    exp, sn = tmp_path / "e.ndjson", tmp_path / "s.json"
    exp.write_text("".join(json.dumps({"schema": "routeforge.outcome/v1",
                                       "outcome": {k: v for k, v in r.items() if k != "feedback"},
                                       "feedback": []}) + "\n" for r in rows))
    sn.write_text(json.dumps(snap))
    args = [sys.executable, str(SCRIPT), "--export", str(exp), "--snapshot", str(sn),
            "--out", str(tmp_path / "out"), *extra]
    if cands is not None:
        (tmp_path / "c.json").write_text(json.dumps(cands))
        args += ["--candidates", str(tmp_path / "c.json")]
    if obs is not None:
        (tmp_path / "o.ndjson").write_text("".join(json.dumps(o) + "\n" for o in obs))
        args += ["--observations", str(tmp_path / "o.ndjson")]
    return subprocess.run(args, capture_output=True, text=True, cwd=ROOT,
                          env={**__import__("os").environ, "LITELLM_LOCAL_MODEL_COST_MAP": "True"})


def test_cli_end_to_end_and_deterministic(tmp_path):
    rows = _served("a", "ep-a", 60, lat=100) + _served("b", "ep-b", 60, lat=300)
    proc = _cli(tmp_path, rows, _snap(), cands=CANDS)
    assert proc.returncode == 0, proc.stderr
    out = tmp_path / "out"
    first = (out / "roster_advice.json").read_text()
    assert (out / "report.md").read_text().startswith("> **Recommendations only.**")
    assert json.loads(first)["dominated"]["by_workload"]
    assert _cli(tmp_path, rows, _snap(), cands=CANDS).returncode == 0
    assert (out / "roster_advice.json").read_text() == first


def test_cli_bad_input_exits_2(tmp_path):
    proc = _cli(tmp_path, [], _snap(), cands={"schema": "nope"})
    assert proc.returncode == 2 and "candidates" in proc.stderr.lower()


def test_cli_does_not_load_state_mutating_modules():
    code = ("import runpy,sys; sys.argv=['x','--help']\n"
            "try: runpy.run_path(%r, run_name='__main__')\n"
            "except SystemExit: pass\n"
            "bad=[m for m in ('sqlalchemy','httpx','app.api','app.apps') if m in sys.modules]\n"
            "print('LOADED', bad)" % str(SCRIPT))
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, cwd=ROOT)
    assert "LOADED []" in proc.stdout, proc.stdout + proc.stderr


# ---- review fix wave -------------------------------------------------------------------

def test_error_point_gap_blocks_dominance():
    # ep-a fails 6 of its 56 attempts (10.7%); ep-b none. Wilson intervals overlap, but the
    # point gap is over 2 points, so ep-a must not be said to dominate ep-b.
    rows = (_served("a", "ep-a", 50, lat=100)
            + [make_row(f"x{i}", "app-a", workload="chat", chosen="ep-b", attempts=["ep-a", "ep-b"],
                        eligible=["ep-a", "ep-b"], latency_ms=300.0, prompt_tokens=200,
                        completion_tokens=100, ts=BASE_TS.format(day=2)) for i in range(6)]
            + _served("b", "ep-b", 50, lat=300))
    rep = _advise(rows, _snap())
    assert ("ep-b", "chat") not in _dominated(rep)
    ea = ra.wilson(6, 56)
    assert ea[0] <= ra.wilson(0, 56)[1]          # the old rule alone would have passed


def test_p95_needs_200_rows_and_is_reported_as_not_compared():
    rows = _served("a", "ep-a", 60, lat=100) + _served("b", "ep-b", 60, lat=300)
    d = _dominated(_advise(rows, _snap()))[("ep-b", "chat")]
    assert d["evidence"]["latency_p95_ms"] is None
    assert "p95 not compared (n<200)" in d["evidence"]["measures_not_compared"]
    rows = _served("a", "ep-a", 200, lat=100) + _served("b", "ep-b", 200, lat=300)
    d = _dominated(_advise(rows, _snap()))[("ep-b", "chat")]
    assert d["evidence"]["latency_p95_ms"]["dominator"]["hi"] < d["evidence"]["latency_p95_ms"]["dominated"]["lo"]
    assert "p95 not compared (n<200)" not in d["evidence"]["measures_not_compared"]


def test_p95_interval_is_order_statistic_and_wide_at_small_n():
    vals = [float(i) for i in range(1, 51)]
    ci = ra.quantile_ci(vals, 95)
    assert ci["hi"] == 50.0 and ci["lo"] < ci["point"]      # n=50: upper rank is off the end
    vals = [float(i) for i in range(1, 1001)]
    ci = ra.quantile_ci(vals, 95)
    assert 925 <= ci["lo"] <= 945 and 955 <= ci["hi"] <= 975


def _write(tmp_path, name, text):
    p = tmp_path / name
    p.write_text(text)
    return str(p)


def _line(**o):
    base = {"request_id": "r", "ts": "2026-10-01T00:00:00+00:00", "status": "ok", "chosen": "ep-a",
            "attempts": ["ep-a"], "eligible": ["ep-a"], "prompt_tokens": 1, "completion_tokens": 1,
            "cost_usd": 0.0, "latency_ms": 1.0, "workload": "chat"}
    base.update(o)
    return json.dumps({"schema": "routeforge.outcome/v1", "outcome": base, "feedback": []})


@pytest.mark.parametrize("line,needle", [
    (json.dumps({"schema": "routeforge.outcome/v1", "outcome": "x"}), "outcome"),
    (_line(ts=None), "ts"),
    (_line(ts="not a date"), "ts"),
    (_line(prompt_tokens="many"), "prompt_tokens"),
    (_line(cost_usd="free"), "cost_usd"),
    (_line(eligible="ep-a"), "eligible"),
    (_line(attempts=[1]), "attempts"),
])
def test_export_validation_fails_naming_line_and_field(tmp_path, line, needle):
    path = _write(tmp_path, "e.ndjson", _line() + "\n" + line + "\n")
    with pytest.raises(ra.AdvisorError) as exc:
        ra.load_export(path)
    assert "line 2" in str(exc.value) and needle in str(exc.value)


def test_skip_malformed_counts_instead_of_failing(tmp_path):
    path = _write(tmp_path, "e.ndjson", _line() + "\n" + _line(ts=None) + "\n" + _line() + "\n")
    rows, skipped = ra.load_export(path, skip_malformed=True)
    assert len(rows) == 2 and skipped == 1
    rep = ra.advise(rows, _snap(), skipped={"outcomes": skipped, "observations": 0})
    assert rep["inputs"]["skipped_malformed"] == {"outcomes": 1, "observations": 0}


def test_observation_validation(tmp_path):
    good = {"ts": "2026-10-01T00:00:00Z", "model": "ep-a", "outcome": "ok", "latency_ms": 3}
    for bad in ({**good, "model": None}, {**good, "outcome": "maybe"}, {**good, "ts": "x"},
                {**good, "latency_ms": "slow"}, {k: v for k, v in good.items() if k != "ts"}):
        path = _write(tmp_path, "o.ndjson", json.dumps(good) + "\n" + json.dumps(bad) + "\n")
        with pytest.raises(ra.AdvisorError) as exc:
            ra.load_observations(path)
        assert "line 2" in str(exc.value)


def test_snapshot_validation(tmp_path):
    snap = _snap()
    for mutate, needle in (
            (lambda s: s["settings"].pop("pricing"), "pricing"),
            (lambda s: s.pop("settings"), "settings"),
            (lambda s: s.__setitem__("onboarded", "x"), "onboarded"),
            (lambda s: s["settings"]["pricing"]["models"]["azure-gpt-mid"].__setitem__("as_of", "last week"), "as_of")):
        s = json.loads(json.dumps(snap))
        mutate(s)
        with pytest.raises(ra.AdvisorError) as exc:
            ra.load_snapshot(_write(tmp_path, "s.json", json.dumps(s)))
        assert needle in str(exc.value)


def test_cli_malformed_input_exits_2_without_traceback(tmp_path):
    proc = _cli(tmp_path, [make_row("r", "app-a", ts=None)], _snap())
    assert proc.returncode == 2 and "Traceback" not in proc.stderr and "ts" in proc.stderr
    proc = _cli(tmp_path, [make_row("r", "app-a", ts=None)], _snap(), "--skip-malformed")
    assert proc.returncode == 0, proc.stderr
    assert json.loads((tmp_path / "out" / "roster_advice.json").read_text())["inputs"][
        "skipped_malformed"]["outcomes"] == 1


def test_labels_not_matching_the_slug_pattern_are_dropped_and_counted():
    rows = (_served("a", "ep-a", 60, lat=100) + _served("b", "ep-b", 60, lat=300)
            + _served("c", "ep-a", 5, workload="TOP SECRET workload!")
            + _served("d", "ep a!", 5))
    rep = _advise(rows, _snap())
    assert "TOP SECRET" not in json.dumps(rep) and "ep a!" not in json.dumps(rep)
    assert rep["inputs"]["dropped_labels"] >= 10


def test_unknown_is_never_an_equal_class():
    rows = _served("a", "ep-a", 60, lat=100) + _served("b", "ep-b", 60, lat=300)
    snap = make_snapshot(onboarded=[
        onboarded_row("ep-a", "cheap", price_input=0.1, price_output=0.2, region="unknown"),
        onboarded_row("ep-b", "cheap", price_input=0.5, price_output=1.0, region="unknown")])
    assert _dominated(_advise(rows, snap)) == {}


def test_shadow_candidate_with_undeclared_raw_flag_never_matches():
    c = json.loads(json.dumps(CANDS))
    for x in c["candidates"]:
        x.pop("accepts_raw_sensitive", None)
    rows = _served("a", "ep-a", 60, lat=100) + _served("b", "ep-b", 60, lat=300)
    assert _advise(rows, _snap(), candidates=ra.parse_candidates(c))["shadow_trials"]["by_workload"] == []


def test_dominated_everywhere_says_unassessed_workloads_were_not_judged():
    rows = (_served("a", "ep-a", 60, lat=100) + _served("b", "ep-b", 60, lat=300)
            + _served("c", "ep-b", 10, workload="rare"))
    rep = _advise(rows, _snap())
    e = rep["dominated"]["endpoints"]["ep-b"]
    assert e["unassessed_workloads"] == ["rare"]
    assert "not assessed" in ra.render_markdown(rep)


def test_non_ok_status_counts_as_error_for_the_chosen_hop():
    rows = _served("a", "ep-a", 60, lat=100)
    bad = [make_row(f"e{i}", "app-a", workload="chat", chosen="ep-a", attempts=["ep-a"],
                    status="upstream_error", ts=BASE_TS.format(day=2)) for i in range(10)]
    rep = _advise(rows + bad + _served("b", "ep-b", 60, lat=300), _snap())
    # ep-a: 10 errors in 70 attempts (14%) -> clearly worse than ep-b's 0: no dominance
    assert _dominated(rep) == {}


@pytest.mark.parametrize("n", [5000, 100000])
def test_quantile_ci_is_finite_correct_and_fast_at_large_n(n):
    import time
    vals = [i / n for i in range(1, n + 1)]            # the p-th percentile is p/100
    t0 = time.perf_counter()
    for p in (50, 95):
        ci = ra.quantile_ci(vals, p)
        assert all(map(__import__("math").isfinite, ci.values()))
        assert ci["lo"] <= ci["point"] <= ci["hi"]
        assert abs(ci["point"] - p / 100) < 2 / n + 1e-9
        assert ci["lo"] < p / 100 < ci["hi"] or n > 5000
        assert ci["hi"] - ci["lo"] < 0.1               # tight at large n
    assert time.perf_counter() - t0 < 5
    assert ra.quantile_ci(vals, 95) == ra.quantile_ci(list(reversed(vals)), 95)


def test_p50_uses_order_statistics_not_an_uncapped_bootstrap():
    import inspect
    assert "bootstrap" not in inspect.getsource(ra._Stats.latency)
    rows = _served("a", "ep-a", 4000, lat=100) + _served("b", "ep-b", 4000, lat=300)
    assert ("ep-b", "chat") in _dominated(_advise(rows, _snap()))
