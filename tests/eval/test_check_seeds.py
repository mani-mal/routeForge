"""B67 item 3: `--check-seeds A-B` -- the router-version check at every
simulation seed in a range, and the spread of its verdicts.

One seed is one draw of the simulated outcomes: the same candidate read
`pass` at eight seeds and `inconclusive` at two (research §22.5.3). Ruling
(recorded in the report): when the seeds disagree the verdict is
`inconclusive` (exit 4) -- never a pass; any seed's hard failure is a hard
failure (exit 2); when every seed agrees the verdict is theirs. Each seed's
run is exactly the single run at that seed.

Plus B67 item 4 at the CLI: the count line beside the verdict, and
`--check-holm`.
"""
from __future__ import annotations

import json

import pytest

from app.eval.version_check import parse_seed_range, seed_spread
from tests.eval.test_runner import _cli, _write_inputs
from tests.eval.test_version_check_run import ALL_FRONTIER, SAME, _candidate


# --- pure ---------------------------------------------------------------------------

@pytest.mark.parametrize("text, seeds", [
    ("0-9", list(range(10))), ("3", [3]), ("4-4", [4]), (" 2 - 5 ", [2, 3, 4, 5])])
def test_parse_seed_range(text, seeds):
    assert parse_seed_range(text) == seeds


@pytest.mark.parametrize("text", ["9-0", "-1-3", "a-b", "", "1-2-3", "0-1000"])
def test_parse_seed_range_refuses(text):
    with pytest.raises(ValueError):
        parse_seed_range(text)


def _doc(verdict, exit_code, figures=3):
    return {"verdict": verdict, "exit_code": exit_code,
            "judged": {"figures": figures}, "regressed": [], "inconclusive": []}


def test_agreeing_seeds_keep_their_verdict():
    doc = seed_spread([(0, _doc("pass", 0)), (1, _doc("pass", 0))])
    assert (doc["verdict"], doc["exit_code"], doc["agree"]) == ("pass", 0, True)
    assert doc["spread"] == {"pass": 2}


def test_disagreeing_seeds_are_inconclusive_never_a_pass():
    doc = seed_spread([(s, _doc("pass", 0)) for s in range(8)]
                      + [(8, _doc("inconclusive", 4)), (9, _doc("inconclusive", 4))])
    assert (doc["verdict"], doc["exit_code"], doc["agree"]) == ("inconclusive", 4, False)
    assert doc["spread"] == {"inconclusive": 2, "pass": 8}
    assert [r["seed"] for r in doc["per_seed"]] == list(range(10))


def test_disagreeing_between_regressed_and_pass_is_inconclusive():
    doc = seed_spread([(0, _doc("regressed", 3)), (1, _doc("pass", 0))])
    assert (doc["verdict"], doc["exit_code"]) == ("inconclusive", 4)


def test_one_hard_failure_is_a_hard_failure():
    doc = seed_spread([(0, _doc("pass", 0)), (1, _doc("hard_fail", 2))])
    assert (doc["verdict"], doc["exit_code"]) == ("hard_fail", 2)


# --- CLI ----------------------------------------------------------------------------------

def test_cli_check_seeds_runs_every_seed_and_matches_the_single_runs(tmp_path):
    suite, eps = _write_inputs(tmp_path)
    cand = _candidate(tmp_path, SAME)
    out = tmp_path / "seeds"
    proc = _cli("--suite", suite, "--endpoints", eps, "--out", str(out),
                "--candidate", cand, "--tolerance", "pass_rate=0",
                "--check-replicates", "50", "--check-seeds", "1-2")
    assert proc.returncode == 0, proc.stderr
    assert "router-version check over seeds 1-2: pass (seeds agree" in proc.stdout
    doc = json.loads((out / "seeds.json").read_text())
    assert [r["seed"] for r in doc["per_seed"]] == [1, 2]
    assert (out / "seeds.md").exists()
    # Deterministic per seed: seed 2's check is the single run's at --seed 2.
    single = tmp_path / "single"
    proc2 = _cli("--suite", suite, "--endpoints", eps, "--out", str(single),
                 "--candidate", cand, "--tolerance", "pass_rate=0",
                 "--check-replicates", "50", "--seed", "2")
    assert proc2.returncode == 0, proc2.stderr
    assert ((out / "seed-2" / "check.json").read_bytes()
            == (single / "check.json").read_bytes())


@pytest.mark.parametrize("flags, message", [
    (["--check-seeds", "0-1"], "--check-seeds needs --candidate"),
    (["--check-holm"], "--check-holm needs --candidate"),
])
def test_cli_seed_and_holm_flags_need_a_candidate(tmp_path, flags, message):
    suite, eps = _write_inputs(tmp_path)
    proc = _cli("--suite", suite, "--endpoints", eps, "--out", str(tmp_path / "o"), *flags)
    assert proc.returncode == 1 and message in proc.stderr


def test_cli_check_seeds_refuses_seed_and_live(tmp_path):
    suite, eps = _write_inputs(tmp_path)
    cand = _candidate(tmp_path, SAME)
    base = ["--suite", suite, "--endpoints", eps, "--out", str(tmp_path / "o"),
            "--candidate", cand, "--check-seeds", "0-1"]
    proc = _cli(*base, "--seed", "3")
    assert proc.returncode == 1 and "--check-seeds and --seed" in proc.stderr
    proc = _cli(*base, "--live", "--yes")
    assert proc.returncode == 1 and "--check-seeds" in proc.stderr and "--live" in proc.stderr
    proc = _cli(*base[:-1], "9-0")
    assert proc.returncode == 1 and "seed range" in proc.stderr


def test_cli_prints_the_count_line_beside_the_verdict(tmp_path):
    suite, eps = _write_inputs(tmp_path)
    proc = _cli("--suite", suite, "--endpoints", eps, "--out", str(tmp_path / "o"),
                "--candidate", _candidate(tmp_path, SAME), "--tolerance", "pass_rate=0")
    assert proc.returncode == 0, proc.stderr
    doc = json.loads((tmp_path / "o" / "check.json").read_text())
    n = doc["judged"]["figures"]
    assert (f"feasible_bench: figures judged: {n}, each at the 0.9 level; "
            "no multiplicity correction") in proc.stdout


def test_cli_check_holm_records_the_correction(tmp_path):
    suite, eps = _write_inputs(tmp_path)
    out = tmp_path / "o"
    proc = _cli("--suite", suite, "--endpoints", eps, "--out", str(out),
                "--candidate", _candidate(tmp_path, ALL_FRONTIER),
                "--tolerance", "mean_chosen_cost=0.000001", "--check-holm")
    assert proc.returncode in (3, 4), proc.stderr
    doc = json.loads((out / "check.json").read_text())
    assert doc["plan"]["correction"] == "holm"
    assert "Holm family-wise correction" in proc.stdout


def test_cli_judge_compiled_groups_is_recorded_and_needs_a_candidate(tmp_path):
    suite, eps = _write_inputs(tmp_path)
    proc = _cli("--suite", suite, "--endpoints", eps, "--out", str(tmp_path / "x"),
                "--judge-compiled-groups")
    assert proc.returncode == 1 and "--judge-compiled-groups needs --candidate" in proc.stderr
    out = tmp_path / "o"
    proc = _cli("--suite", suite, "--endpoints", eps, "--out", str(out),
                "--candidate", _candidate(tmp_path, SAME), "--tolerance", "pass_rate=0",
                "--judge-compiled-groups")
    assert proc.returncode in (0, 4), proc.stderr
    assert json.loads((out / "check.json").read_text())["plan"]["judge_compiled_groups"]


def test_the_seed_cap_boundary():
    assert parse_seed_range("0-99") == list(range(100))      # exactly MAX_SEEDS
    with pytest.raises(ValueError, match="at most 100"):
        parse_seed_range("0-100")                             # one more
