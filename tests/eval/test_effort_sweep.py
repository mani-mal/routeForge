"""B81 step 2a, Task 8: the FeasibleRouteBench `--efforts` sweep (design §9.3).

Simulated runs only, through the real gate, pipeline and gateway. The
existing single-shot sweep is unchanged; `efforts` adds one pinned call per
(case, endpoint, level), sent as the CLIENT's `reasoning_effort`, on its own
pipeline so it cannot move the strategies' numbers."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from app.eval.simulated import SimulatedBackend
from tests.eval.test_runner import DEFAULT_CASES, _jsonl, _run, _write_inputs

REPO_ROOT = Path(__file__).resolve().parents[2]


def _record_params(monkeypatch) -> list[tuple[str, dict | None]]:
    seen: list[tuple[str, dict | None]] = []
    original = SimulatedBackend.generate

    async def spy(self, model, messages, price, tier, hint, tools=None,
                  tool_choice=None, params=None):
        seen.append((model, dict(params) if params else None))
        return await original(self, model, messages, price, tier, hint, tools=tools,
                              tool_choice=tool_choice, params=params)

    monkeypatch.setattr(SimulatedBackend, "generate", spy)
    return seen


def test_efforts_multiplies_the_sweep(tmp_path, monkeypatch):
    seen = _record_params(monkeypatch)
    suite, eps = _write_inputs(tmp_path)
    plain = _run(suite, eps, tmp_path / "plain")
    seen.clear()
    result = _run(suite, eps, tmp_path / "out", efforts=("low", "high"))
    assert result.exit_code == 0

    base_rows = _jsonl(tmp_path / "out" / "matrix.jsonl")
    assert base_rows == _jsonl(tmp_path / "plain" / "matrix.jsonl")
    assert result.metrics == plain.metrics      # strategies untouched

    rows = result.effort_rows
    pairs = {(r["case_id"], r["endpoint"]) for r in base_rows}
    assert pairs
    for case_id, endpoint in pairs:
        efforts = sorted(r.effort for r in rows
                         if r.case_id == case_id and r.endpoint == endpoint)
        assert efforts == ["high", "low"], (case_id, endpoint)
    assert len(rows) == 2 * len(pairs)
    assert all(r.error is None for r in rows), [r.error for r in rows if r.error]

    # Each effort call carried the level as the client's own value.
    effort_params = [p for _m, p in seen if p and "reasoning_effort" in p]
    assert sorted(p["reasoning_effort"] for p in effort_params) == sorted(
        r.effort for r in rows)
    lines = _jsonl(tmp_path / "out" / "efforts.jsonl")
    assert len(lines) == len(rows)
    assert all("GenerateCountMismatch" not in (line["error"] or "") for line in lines)

    doc = json.loads((tmp_path / "out" / "efforts.json").read_text())
    keys = {(e["endpoint"], e["effort"]) for e in doc["by_endpoint_effort"]}
    assert keys == {(ep, lvl) for _c, ep in pairs for lvl in ("low", "high")}
    assert doc["mode"] == "simulated" and "no effort model" in doc["note"]
    run = json.loads((tmp_path / "out" / "run.json").read_text())
    assert run["args"]["efforts"] == ["low", "high"]


def test_no_efforts_is_unchanged(tmp_path):
    suite, eps = _write_inputs(tmp_path)
    result = _run(suite, eps, tmp_path / "out")
    assert result.effort_rows == []
    assert not (tmp_path / "out" / "efforts.jsonl").exists()
    assert not (tmp_path / "out" / "efforts.json").exists()
    run = json.loads((tmp_path / "out" / "run.json").read_text())
    assert "efforts" not in run["args"]
    assert len(DEFAULT_CASES) == 5


def test_unknown_effort_level_exits_2(tmp_path):
    suite, eps = _write_inputs(tmp_path)
    proc = subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts" / "feasible_bench.py"),
         "--suite", suite, "--endpoints", eps, "--out", str(tmp_path / "o"),
         "--efforts", "low,turbo"],
        capture_output=True, text=True, timeout=120)
    assert proc.returncode == 2
    assert "unknown reasoning effort level 'turbo'" in proc.stderr
    assert not (tmp_path / "o").exists()


def test_cli_efforts_writes_the_effort_files(tmp_path):
    suite, eps = _write_inputs(tmp_path)
    out = tmp_path / "o"
    proc = subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts" / "feasible_bench.py"),
         "--suite", suite, "--endpoints", eps, "--out", str(out), "--efforts", "medium"],
        capture_output=True, text=True, timeout=180)
    assert proc.returncode == 0, proc.stderr
    doc = json.loads((out / "efforts.json").read_text())
    assert doc["efforts"] == ["medium"]
    assert {e["effort"] for e in doc["by_endpoint_effort"]} == {"medium"}
