"""B66 item 2: without `--capacity-ranges`, every output is byte-identical
to what origin/main wrote before item 2 -- including a run with both a
stated capacity and `--uncertainty`, whose capacity section still prints
`NO_RANGE_NOTE`.

The expected files (`fixtures/capacity_pre_item2/`) were written by the
CLI of origin/main 73adfb2 (a `git archive` of it, run by `generate`), from
the `routes` golden inputs and the capacity file beside them. Never
regenerate them from a tree with item 2 in it: they would then only say the
tree agrees with itself. `GENERATED_FROM` records each file's sha256.

    uv run python -m tests.eval.test_capacity_item2_regression <archived tree> <dest>
"""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

from tests.eval.test_uncertainty_golden import ROOT, load_cli

HERE = Path(__file__).parent / "fixtures" / "capacity_pre_item2"
INPUTS = Path(__file__).parent / "fixtures" / "uncertainty_golden" / "inputs"
FAST = ("--uncertainty", "--bootstrap", "40")

#: case -> (mode flags, extra flags, the two files it writes)
CASES = {
    "proposal_capacity": (["--proposal", "{inputs}/proposal.json"], [], "simulation.json"),
    "proposal_capacity_uncertainty": (["--proposal", "{inputs}/proposal.json"], list(FAST),
                                      "simulation.json"),
    "proposal_shadow_capacity_uncertainty": (
        ["--proposal", "{inputs}/proposal.json", "--shadow-prices"], list(FAST),
        "simulation.json"),
    "shadow_capacity_uncertainty": (["--shadow-prices"], list(FAST), "simulation.json"),
    "scenarios_capacity_uncertainty": (["--scenarios", "{inputs}/scenarios.json"], list(FAST),
                                       "comparison.json"),
}


def _argv(case: str, out: Path, config: Path) -> list[str]:
    mode, extra, _doc = CASES[case]
    return ["--export", str(INPUTS / "export.ndjson"), "--snapshot", str(INPUTS / "snapshot.json"),
            "--out", str(out), "--config-dir", str(config),
            *[flag.format(inputs=INPUTS) for flag in mode],
            "--capacity", str(HERE / "capacity.json"), *extra]


def generate(tree: Path, dest: Path) -> None:
    """Write every case's outputs with `tree`'s own CLI (run from `tree`, so
    it imports `tree`'s code)."""
    for case in CASES:
        out = dest / case
        subprocess.run([sys.executable, str(tree / "scripts" / "policy_simulate.py"),
                        *_argv(case, out, tree / "config")], cwd=tree, check=True)


def _sums() -> dict[str, str]:
    lines = (HERE / "GENERATED_FROM").read_text().splitlines()
    return {line.split()[1]: line.split()[0] for line in lines if line[:64].isalnum()
            and len(line.split()) == 2 and len(line.split()[0]) == 64}


#: Fix round 1 (review I-2): the one sentence that changed on purpose. The
#: old one said block resampling "is not built", false once it is.
OLD_SENTENCE = b"Resampling whole blocks of time is not built."
NEW_SENTENCE = b"Ranges from resampling whole blocks of time are opt-in: `--capacity-ranges`."


def _expected(case: str, name: str) -> bytes:
    """73adfb2's bytes (checksum asserted) with exactly `OLD_SENTENCE`
    replaced -- every other byte must match."""
    raw = (HERE / case / name).read_bytes()
    assert hashlib.sha256(raw).hexdigest() == _sums()[f"{case}/{name}"]
    return raw.replace(OLD_SENTENCE, NEW_SENTENCE)


@pytest.mark.parametrize("case", sorted(CASES))
def test_without_the_option_every_output_is_unchanged(case, tmp_path):
    """Byte-identical to 73adfb2 except `OLD_SENTENCE` -> `NEW_SENTENCE`
    (the sentence itself may wrap across a line in `report.md`; it does not
    here, which the count below pins)."""
    out = tmp_path / "out"
    assert load_cli().main(_argv(case, out, ROOT / "config")) == 0
    for name in (CASES[case][2], "report.md"):
        raw = (HERE / case / name).read_bytes()
        expected = _expected(case, name)
        if name == "report.md":
            assert raw.count(OLD_SENTENCE) == (case.count("uncertainty")
                                               + case.startswith("proposal_shadow"))
        else:
            assert OLD_SENTENCE not in raw
        assert (out / name).read_bytes() == expected, f"{case}/{name}"


def test_the_option_only_adds(tmp_path):
    """With `--capacity-ranges` the document gains `capacity.uncertainty` and
    `inputs.capacity.ranges` (so a new id), and the report changes only in
    the capacity section; nothing else moves."""
    case = "proposal_capacity_uncertainty"
    out = tmp_path / "out"
    assert load_cli().main([*_argv(case, out, ROOT / "config"), "--capacity-ranges"]) == 0
    doc = json.loads((out / "simulation.json").read_text())
    before = json.loads((HERE / case / "simulation.json").read_text())
    ranges = doc["capacity"].pop("uncertainty")
    assert doc["inputs"]["capacity"].pop("ranges") == {"block_seconds": None}
    assert doc.pop("simulation_id") != before.pop("simulation_id")
    assert doc == before
    assert ranges["seed"] == 0 and ranges["replicates"] == 40
    text = (out / "report.md").read_text()
    old = _expected(case, "report.md").decode()
    head, _sep, _rest = old.partition("## Capacity")
    assert text.startswith(head)
    tail = old[old.index("## Uncertainty ranges"):]
    assert text.endswith(tail)
    assert "is not built" not in text
    assert NEW_SENTENCE.decode() not in text     # replaced by the ranges' own lines


def test_with_ranges_the_shadow_load_table_says_where_ranges_are(tmp_path):
    """Review I-2/M-1: under `--capacity-ranges` the shadow load table still
    has no range; its note says ranges are on the proposal's capacity
    section only, and the old note is not printed anywhere."""
    from app.eval.capacity import NO_RANGE_NOTE
    from app.eval.shadow import LOAD_TABLE_RANGES_NOTE
    case = "proposal_shadow_capacity_uncertainty"
    out = tmp_path / "out"
    assert load_cli().main([*_argv(case, out, ROOT / "config"), "--capacity-ranges"]) == 0
    text = (out / "report.md").read_text()
    assert text.count(LOAD_TABLE_RANGES_NOTE) == 1
    assert NO_RANGE_NOTE not in text and "is not built" not in text
    assert text.index("## Capacity") < text.index(LOAD_TABLE_RANGES_NOTE)


def _without(argv: list[str], *flags: str) -> list[str]:
    out, skip = [], False
    for item in argv:
        if skip:
            skip = False
            continue
        if item in flags:
            skip = item != "--uncertainty"
            continue
        out.append(item)
    return out


@pytest.mark.parametrize("case, change, needle", [
    ("proposal_capacity", [], "--capacity-ranges needs --uncertainty"),
    ("proposal_capacity_uncertainty", ["--capacity-block", "0"], "--capacity-block must be"),
    ("scenarios_capacity_uncertainty", [], "--capacity-ranges needs --proposal"),
    ("shadow_capacity_uncertainty", [], "--capacity-ranges needs --proposal"),
])
def test_capacity_ranges_refuses_what_it_cannot_do(case, change, needle, tmp_path, capsys):
    out = tmp_path / "out"
    code = load_cli().main([*_argv(case, out, ROOT / "config"), "--capacity-ranges", *change])
    err = capsys.readouterr().err
    assert code == 2 and needle in err and "Traceback" not in err, err
    assert not out.exists()


def test_capacity_ranges_needs_a_stated_capacity(tmp_path, capsys):
    out = tmp_path / "out"
    argv = _without(_argv("proposal_capacity_uncertainty", out, ROOT / "config"), "--capacity")
    assert load_cli().main([*argv, "--capacity-ranges"]) == 2
    assert "--capacity-ranges needs a stated capacity" in capsys.readouterr().err
    assert not out.exists()


def test_capacity_block_needs_capacity_ranges(tmp_path, capsys):
    out = tmp_path / "out"
    argv = _argv("proposal_capacity_uncertainty", out, ROOT / "config")
    assert load_cli().main([*argv, "--capacity-block", "600"]) == 2
    assert "--capacity-block given without --capacity-ranges" in capsys.readouterr().err
    assert not out.exists()


def test_capacity_block_is_recorded_and_lengthens(tmp_path):
    out = tmp_path / "out"
    argv = _argv("proposal_capacity_uncertainty", out, ROOT / "config")
    assert load_cli().main([*argv, "--capacity-ranges", "--capacity-block", "3600"]) == 0
    doc = json.loads((out / "simulation.json").read_text())
    assert doc["inputs"]["capacity"]["ranges"] == {"block_seconds": 3600}
    ranges = doc["capacity"]["uncertainty"]
    assert ranges["block_rule"]["terms"]["requested"] == 60 and ranges["block_buckets"] >= 60


if __name__ == "__main__":
    generate(Path(sys.argv[1]), Path(sys.argv[2]))
