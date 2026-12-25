"""B97: the CLI form of the narrowing forecast."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from tests.eval.sim_fixtures import app_entry, make_row, make_snapshot, onboarded_row

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "policy_simulate.py"


def _snap():
    return make_snapshot(
        onboarded=[onboarded_row("local-cheap", "cheap"),
                   onboarded_row("local-mid", "mid", price_input=5.0, price_output=9.0)],
        apps=[app_entry("app-a", max_cost_usd_per_request=100.0)],
        providers={"azure": {"enabled": True}})


def _rows(n=6, **over):
    return [{"schema": "routeforge.outcome/v1",
             "outcome": {k: v for k, v in make_row(f"r{i}", "app-a", complexity=0.6,
                                                   prompt_tokens=900, **over).items()
                         if k != "feedback"},
             "feedback": []} for i in range(n)]


def _run(tmp_path, *flags, lines=None, snap=None):
    exp, sn = tmp_path / "e.ndjson", tmp_path / "s.json"
    exp.write_text("".join(json.dumps(x) + "\n" for x in (lines if lines is not None else _rows())))
    sn.write_text(json.dumps(snap or _snap()))
    out = tmp_path / "out"
    proc = subprocess.run([sys.executable, str(SCRIPT), "--export", str(exp), "--snapshot", str(sn),
                           "--out", str(out), *flags], capture_output=True, text=True, cwd=ROOT,
                          env={**os.environ, "LITELLM_LOCAL_MODEL_COST_MAP": "True"})
    return proc, out


def test_inline_flags_write_forecast_and_report(tmp_path):
    proc, out = _run(tmp_path, "--match-app", "app-a", "--narrow", "placement=onprem_only")
    assert proc.returncode == 0, proc.stderr
    doc = json.loads((out / "narrowing.json").read_text())
    assert doc["schema"] == "routeforge.narrowing-forecast/v1" and doc["label"] == "fixed-feature replay"
    assert doc["matched"]["rows"] == 6 and doc["routes_moved"]["count"] == 6
    assert "fixed-feature replay" in (out / "report.md").read_text().lower()
    first = (out / "narrowing.json").read_text()
    proc2, _ = _run(tmp_path, "--match-app", "app-a", "--narrow", "placement=onprem_only")
    assert proc2.returncode == 0 and (out / "narrowing.json").read_text() == first


def test_scenario_file_form(tmp_path):
    f = tmp_path / "n.json"
    f.write_text(json.dumps({"schema": "routeforge.narrowing-scenario/v1",
                             "match": {"app": "app-a", "share": 0.5},
                             "narrowing": ["max_tier=cheap"]}))
    proc, out = _run(tmp_path, "--narrowing-scenario", str(f))
    assert proc.returncode == 0, proc.stderr
    doc = json.loads((out / "narrowing.json").read_text())
    assert doc["scenario"]["match"]["share"] == 0.5 and 0 < doc["matched"]["rows"] < 6


def test_state_match_uses_recorded_state(tmp_path):
    lines = _rows(3, governance_state="degraded", governance_narrowing=[])
    proc, out = _run(tmp_path, "--match-state", "deg*", "--narrow", "placement=onprem_only",
                     lines=lines)
    assert proc.returncode == 0, proc.stderr
    assert json.loads((out / "narrowing.json").read_text())["matched"]["rows"] == 3


def test_unknown_narrowing_is_exit_2(tmp_path):
    proc, out = _run(tmp_path, "--match-app", "app-a", "--narrow", "hold")
    assert proc.returncode == 2 and not out.exists()
    proc, _ = _run(tmp_path, "--match-app", "app-a", "--narrow", "max_tier=gold")
    assert proc.returncode == 2


def test_flags_that_do_not_combine_are_refused(tmp_path):
    f = tmp_path / "n.json"
    f.write_text(json.dumps({"schema": "routeforge.narrowing-scenario/v1",
                             "match": {"app": "app-a"}, "narrowing": ["no_cache"]}))
    for extra in (["--narrow", "no_cache"], ["--shadow-prices"], ["--proposal", str(f)],
                  ["--scenarios", str(f)], ["--switchyard-report"], ["--capacity", str(f)]):
        proc, _ = _run(tmp_path, "--narrowing-scenario", str(f), *extra)
        assert proc.returncode == 2, (extra, proc.stderr)
    # match flags with no narrowing, and narrowing with no match
    assert _run(tmp_path, "--match-app", "app-a")[0].returncode == 2
    assert _run(tmp_path, "--narrow", "no_cache")[0].returncode == 2


def test_fail_on_new_rejections_exit_3(tmp_path):
    snap = make_snapshot(onboarded=[], apps=[app_entry("app-a", max_cost_usd_per_request=100.0)],
                         providers={"azure": {"enabled": True}})
    proc, _ = _run(tmp_path, "--match-app", "app-a", "--narrow", "placement=onprem_only",
                   "--fail-on-new-rejections", snap=snap)
    assert proc.returncode == 3


def test_uncertainty_ranges_are_added(tmp_path):
    proc, out = _run(tmp_path, "--match-app", "app-a", "--narrow", "placement=onprem_only",
                     "--uncertainty", "--bootstrap", "50", "--min-rows", "2")
    assert proc.returncode == 0, proc.stderr
    assert "uncertainty" in json.loads((out / "narrowing.json").read_text())
    assert "range" in (out / "report.md").read_text().lower()


def test_unhinted_export_proposal_output_is_byte_identical_to_pre_b97():
    """Golden: the committed outputs were produced by the code at the B97 base
    (662aa51) from these exact inputs. An export that records no hints must
    replay exactly as before the hint fold existed."""
    gold = ROOT / "tests" / "eval" / "fixtures" / "b97_unhinted"
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        r = subprocess.run([sys.executable, str(SCRIPT), "--export", str(gold / "export.ndjson"),
                            "--snapshot", str(gold / "snapshot.json"),
                            "--proposal", str(gold / "proposal.json"), "--out", td],
                           capture_output=True, text=True, cwd=ROOT,
                           env={**os.environ, "LITELLM_LOCAL_MODEL_COST_MAP": "True"})
        assert r.returncode == 0, r.stderr
        assert (Path(td) / "simulation.json").read_text() == (gold / "simulation.json").read_text()
        assert (Path(td) / "report.md").read_text() == (gold / "report.md").read_text()
