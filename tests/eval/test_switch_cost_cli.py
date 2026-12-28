"""B72 step 6 (offline): `policy_simulate.py --switch-cost` end to end.

The fixture `fixtures/switch_cost/` is synthetic: two trajectories, a
session-labelled sequence, two unkeyed rows and an anonymous-key pair, with
two eligible on-prem endpoints whose per-call top alternates.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "policy_simulate.py"
FIX = Path(__file__).parent / "fixtures" / "switch_cost"
PRE = Path(__file__).parent / "fixtures" / "switch_cost_pre_step6"


def _run(*args):
    return subprocess.run([sys.executable, str(SCRIPT), *map(str, args)],
                          capture_output=True, text=True, cwd=ROOT,
                          env={**os.environ, "LITELLM_LOCAL_MODEL_COST_MAP": "True"})


def _base(out):
    return ("--export", FIX / "outcomes.ndjson", "--snapshot", FIX / "snapshot.json",
            "--out", out)


def test_without_flag_output_is_byte_identical(tmp_path):
    """Pinned against the outputs origin/main wrote before step 6 existed."""
    out = tmp_path / "out"
    proc = _run(*_base(out), "--proposal", FIX / "proposal.json")
    assert proc.returncode == 0, proc.stderr
    for name in ("simulation.json", "report.md"):
        assert (out / name).read_bytes() == (PRE / name).read_bytes(), name
    assert not (out / "switch_cost.json").exists()


def test_without_flag_shadow_prices_output_is_byte_identical(tmp_path):
    """Review M6: a second mode whose mode-required condition the flag touched."""
    out = tmp_path / "out"
    proc = _run(*_base(out), "--shadow-prices")
    assert proc.returncode == 0, proc.stderr
    for name in ("simulation.json", "report.md"):
        assert (out / name).read_bytes() == (PRE / "shadow_prices" / name).read_bytes(), name


def test_switch_cost_on_the_synthetic_fixture(tmp_path):
    out = tmp_path / "out"
    proc = _run(*_base(out), "--switch-cost")
    assert proc.returncode == 0, proc.stderr
    doc = json.loads((out / "switch_cost.json").read_text())
    assert doc["evaluable"] is True
    assert doc["sequences"]["evaluated"] == 3
    assert doc["sequences"]["by_kind"] == {"session": 1, "trajectory": 2}
    a, b = doc["strategies"]["per_call"], doc["strategies"]["switch_aware"]
    # T1 alternates a,b,a,b per call (3 switches); T2 a,a,b (1); S1 a,a,b (1).
    assert a["switches"] == 5 and b["switches"] == 0
    assert a["switch_cost_usd"] > b["switch_cost_usd"] == 0
    assert doc["decisions_changed"]["count"] == 4
    assert doc["pair_sources"] == {"measured": 1, "estimated_from_growth": 6, "unknown": 0}
    assert doc["not_evaluable_reasons"]["no_sequence_key"] == 2
    assert doc["not_evaluable_reasons"]["anonymous_key"] == 2
    assert doc["fixed_calls"]["one_eligible_candidate"] == 1
    assert doc["per_call_agrees_with_record"] == {"calls": 10, "of": 10}
    text = (out / "switch_cost.json").read_text() + (out / "switch_cost.md").read_text()
    assert "sess-1" not in text and "a" * 32 not in text
    assert (out / "switch_cost.md").read_text().startswith("> **Replay only.")
    # Deterministic.
    first = (out / "switch_cost.json").read_bytes()
    assert _run(*_base(out), "--switch-cost").returncode == 0
    assert (out / "switch_cost.json").read_bytes() == first


def test_lambda_zero_changes_nothing(tmp_path):
    out = tmp_path / "out"
    proc = _run(*_base(out), "--switch-cost", "--switch-lambda", "0")
    assert proc.returncode == 0, proc.stderr
    doc = json.loads((out / "switch_cost.json").read_text())
    assert doc["decisions_changed"]["count"] == 0
    assert doc["inputs"]["switch_lambda"] == 0.0


def test_not_evaluable_exits_5_and_writes_nothing(tmp_path):
    lines = [json.loads(x) for x in (FIX / "outcomes.ndjson").read_text().splitlines()]
    for line in lines:
        line["outcome"]["trajectory_key"] = None
        line["outcome"]["session"] = None
    exp = tmp_path / "e.ndjson"
    exp.write_text("".join(json.dumps(x) + "\n" for x in lines))
    out = tmp_path / "out"
    proc = _run("--export", exp, "--snapshot", FIX / "snapshot.json", "--out", out,
                "--switch-cost")
    assert proc.returncode == 5, proc.stderr
    assert proc.stdout.startswith("not evaluable")
    assert "no_sequence_key: 14" in proc.stdout
    assert not out.exists()


def test_flag_combinations_are_refused(tmp_path):
    out = tmp_path / "out"
    for extra in (("--proposal", FIX / "proposal.json"), ("--shadow-prices",),
                  ("--uncertainty",), ("--min-agreement", "0.5"),
                  ("--max-relaxations", "5"), ("--bootstrap", "10"), ("--seed", "1")):
        proc = _run(*_base(out), "--switch-cost", *extra)
        assert proc.returncode == 2, extra
    proc = _run(*_base(out), "--proposal", FIX / "proposal.json", "--switch-lambda", "1")
    assert proc.returncode == 2 and "--switch-lambda needs --switch-cost" in proc.stderr
    for bad in ("-1", "inf", "nan"):
        proc = _run(*_base(out), "--switch-cost", "--switch-lambda", bad)
        assert proc.returncode == 2 and ">= 0" in proc.stderr, bad
    assert not out.exists()
