"""B67 item 6: the baseline overlay (`--baseline-candidate FILE`).

Without the flag the check's baseline is the routing config as loaded. With
it, the baseline is the loaded config with a candidate file laid over it in a
SCRATCH config directory -- written, loaded and boot-linted exactly like a
deployment's config, then deleted -- so two candidates can be compared with
each other. The real config is never written. Every run here is simulated,
over the tiny suite of `tests/eval/test_runner.py` (three endpoints, one per
tier).
"""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
from pathlib import Path

import pytest
import yaml

from app.config.loader import load_settings
from app.eval import baseline_overlay as overlay_module
from app.eval.baseline_overlay import baseline_overlay_settings
from app.eval.candidate import SCHEMA, CandidateError, load_candidate
from tests.eval.test_runner import REPO_ROOT, _cli, _jsonl, _run, _write_inputs

ALL_FRONTIER = {"complexity_thresholds": {"cheap_max": 0.0, "mid_max": 0.0}}
SAME = {"weights": dict(load_settings().routing.weights)}
BASE_ARM, CAND_ARM = "router_online", "router_online:candidate"


def _candidate(tmp_path, routing, name="t", file="candidate.yaml") -> str:
    path = tmp_path / file
    path.write_text(yaml.safe_dump({"schema": SCHEMA, "name": name, "routing": routing}))
    return str(path)


def _config_digest() -> str:
    h = hashlib.sha256()
    for path in sorted((REPO_ROOT / "config").rglob("*")):
        if path.is_file():
            h.update(str(path.relative_to(REPO_ROOT)).encode())
            h.update(path.read_bytes())
    return h.hexdigest()


@pytest.fixture
def scratch_root(tmp_path, monkeypatch):
    """Every temporary directory this process makes goes here, so a test can
    see whether the scratch config directory was left behind."""
    root = tmp_path / "tmproot"
    root.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(root))
    return root


# --- the scratch config directory ------------------------------------------------

def test_the_overlay_is_loaded_from_a_scratch_directory_and_removed(tmp_path, scratch_root):
    before = _config_digest()
    cand = load_candidate(_candidate(tmp_path, {"weights": {"latency": 0.77}}))
    settings = baseline_overlay_settings(cand)
    loaded = load_settings()
    assert settings.routing.weights["latency"] == 0.77
    # One level deep: the other weights are the loaded config's.
    for key, value in loaded.routing.weights.items():
        if key != "latency":
            assert settings.routing.weights[key] == value
    # It is a different routing config, hashed like any other boot's ...
    assert settings.routing_policy_version != loaded.routing_policy_version
    # ... and nothing but routing moved.
    assert settings.policy == loaded.policy
    assert settings.pricing == loaded.pricing
    assert list(scratch_root.iterdir()) == []
    assert _config_digest() == before


def test_restating_the_loaded_config_hashes_the_same(tmp_path, scratch_root):
    cand = load_candidate(_candidate(tmp_path, SAME))
    assert (baseline_overlay_settings(cand).routing_policy_version
            == load_settings().routing_policy_version)


def test_a_boot_lint_violation_is_refused_by_name_and_cleaned_up(tmp_path, scratch_root):
    before = _config_digest()
    cand = load_candidate(_candidate(tmp_path, {"risk_floors": {"high": "strong"}}))
    with pytest.raises(CandidateError, match="RISK_FLOOR_TIER_UNKNOWN"):
        baseline_overlay_settings(cand)
    assert list(scratch_root.iterdir()) == []
    assert _config_digest() == before


def test_a_non_mapping_candidate_block_is_refused_by_name(tmp_path, scratch_root):
    """Every key a candidate may state is a mapping in routing.yaml, so a
    non-mapping value is refused by the merge, by name, before any load."""
    cand = load_candidate(_candidate(tmp_path, {"breaker": "off"}))
    with pytest.raises(CandidateError, match=r"routing\.breaker: must be a mapping"):
        baseline_overlay_settings(cand)
    assert list(scratch_root.iterdir()) == []


def test_a_non_mapping_block_in_the_loaded_config_is_refused_by_name(
        tmp_path, scratch_root, monkeypatch):
    """A block the loader reads with `.get` that is not a mapping (here a
    deployment overlay setting serving.yaml `policy: off`) raises
    AttributeError inside `load_settings`; it is refused with the named
    CandidateError, never a raw traceback, and the scratch directory goes."""
    overlay = tmp_path / "overlay"
    overlay.mkdir()
    (overlay / "serving.yaml").write_text(yaml.safe_dump({"policy": "off"}))
    monkeypatch.setenv("SP_CONFIG_OVERLAY_DIR", str(overlay))
    cand = load_candidate(_candidate(tmp_path, SAME))
    with pytest.raises(CandidateError, match="the scratch config does not load"):
        baseline_overlay_settings(cand)
    assert list(scratch_root.iterdir()) == []
    assert os.environ["SP_CONFIG_OVERLAY_DIR"] == str(overlay)


def test_a_deployment_overlay_dir_is_kept_and_the_candidate_wins(tmp_path, scratch_root,
                                                                  monkeypatch):
    """`SP_CONFIG_OVERLAY_DIR` is part of the config as loaded: it is in the
    scratch directory too, and the candidate's keys are laid over it."""
    overlay = tmp_path / "overlay"
    overlay.mkdir()
    (overlay / "routing.yaml").write_text(
        yaml.safe_dump({"weights": {"cost": 0.31, "latency": 0.41}}))
    monkeypatch.setenv("SP_CONFIG_OVERLAY_DIR", str(overlay))
    cand = load_candidate(_candidate(tmp_path, {"weights": {"latency": 0.77}}))
    settings = baseline_overlay_settings(cand)
    assert settings.routing.weights["cost"] == 0.31
    assert settings.routing.weights["latency"] == 0.77
    assert os.environ["SP_CONFIG_OVERLAY_DIR"] == str(overlay)


def test_the_only_writes_are_inside_the_scratch_directory():
    """The check applies nothing (E11): this module imports no serving
    surface, and every file it writes is a child of the directory its own
    `tempfile.TemporaryDirectory` made, which is gone when it returns."""
    import ast
    source = Path(overlay_module.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            imported.add(node.module or "")
    assert imported - {"__future__", "contextlib", "os", "tempfile", "pathlib"} == {
        "yaml", "app.config.lint", "app.config.loader", "app.config.schema",
        "app.eval.candidate", "app.eval.strategies"}
    writes = {"write_text", "write_bytes", "unlink", "mkdir", "rename", "open",
              "post", "put", "patch", "delete", "request", "commit", "execute"}
    scratch_withs = [
        node for node in ast.walk(tree) if isinstance(node, ast.With)
        and any(isinstance(item.context_expr, ast.Call)
                and ast.unparse(item.context_expr.func) == "tempfile.TemporaryDirectory"
                for item in node.items)]
    assert len(scratch_withs) == 1
    scratch = scratch_withs[0].items[0].optional_vars.id
    inside = {id(n) for n in ast.walk(scratch_withs[0])}
    found = []
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr in writes):
            found.append(node)
            assert id(node) in inside, ast.unparse(node)
            target = node.func.value
            assert (isinstance(target, ast.Call) and ast.unparse(target.func) == "Path"
                    and ast.unparse(target.args[0]) == scratch), ast.unparse(node)
    assert len(found) == 1


# --- the run -----------------------------------------------------------------------

def test_two_candidates_compared_with_each_other(tmp_path):
    """Run A scores ALL_FRONTIER against the loaded config. Run B scores the
    loaded config restated (SAME) against ALL_FRONTIER as the baseline. Same
    sweep, so B is A with the arms swapped, chain for chain."""
    suite, eps = _write_inputs(tmp_path)
    frontier = _candidate(tmp_path, ALL_FRONTIER, name="all-frontier", file="a.yaml")
    same = _candidate(tmp_path, SAME, name="same", file="b.yaml")
    a = _run(suite, eps, tmp_path / "a", candidate_path=frontier)
    b = _run(suite, eps, tmp_path / "b", candidate_path=same,
             baseline_candidate_path=frontier)
    assert a.exit_code == 0 and b.exit_code == 0
    # The sweep does not depend on the baseline.
    assert (tmp_path / "a" / "matrix.jsonl").read_bytes() == \
        (tmp_path / "b" / "matrix.jsonl").read_bytes()

    def chains(out, arm):
        return [(c["case_id"], c["attempts"]) for c in _jsonl(out / "choices.jsonl")
                if c["strategy"] == arm]

    assert chains(tmp_path / "b", BASE_ARM) == chains(tmp_path / "a", CAND_ARM)
    assert chains(tmp_path / "b", CAND_ARM) == chains(tmp_path / "a", BASE_ARM)
    assert b.check["changed"] == a.check["changed"]
    for metric, fig in b.check["overall"].items():
        assert fig["baseline"] == a.check["overall"][metric]["candidate"], metric
        assert fig["candidate"] == a.check["overall"][metric]["baseline"], metric

    # Both sides are named, so an overlay is never mistaken for production.
    base_doc = b.check["baseline"]
    assert base_doc["source"] == "candidate_overlay"
    assert base_doc["name"] == "all-frontier"
    assert base_doc["routing"] == ALL_FRONTIER
    assert base_doc["id"] == load_candidate(frontier).id
    assert base_doc["routing_policy_version"] != load_settings().routing_policy_version
    assert b.check["candidate"]["name"] == "same"
    md = (tmp_path / "b" / "check.md").read_text()
    assert "baseline: candidate `all-frontier` (overlay)" in md
    assert "not the routing config as loaded" in md
    assert "Note: The baseline here is a candidate overlay" in md
    stamp = json.loads((tmp_path / "b" / "run.json").read_text())
    assert stamp["baseline"]["source"] == "candidate_overlay"
    assert stamp["baseline"]["name"] == "all-frontier"
    assert stamp["args"]["baseline_candidate"] == frontier
    report = (tmp_path / "b" / "report.md").read_text()
    assert "- **baseline**: candidate `all-frontier` (overlay)" in report


def test_the_same_candidate_on_both_sides_changes_nothing(tmp_path):
    suite, eps = _write_inputs(tmp_path)
    frontier = _candidate(tmp_path, ALL_FRONTIER)
    result = _run(suite, eps, tmp_path / "out", candidate_path=frontier,
                  baseline_candidate_path=frontier)
    assert result.exit_code == 0
    assert result.check["changed"]["choice_changed"] == 0


def test_without_the_flag_no_baseline_is_named(tmp_path):
    suite, eps = _write_inputs(tmp_path)
    out = tmp_path / "out"
    result = _run(suite, eps, out, candidate_path=_candidate(tmp_path, ALL_FRONTIER))
    assert "baseline" not in result.check
    stamp = json.loads((out / "run.json").read_text())
    assert "baseline" not in stamp and "baseline_candidate" not in stamp["args"]
    assert "(the routing config as loaded)" in (out / "check.md").read_text()
    assert "- **baseline**:" not in (out / "report.md").read_text()


@pytest.mark.parametrize("routing, message", [
    ({"risk_floors": {"high": "strong"}}, "RISK_FLOOR_TIER_UNKNOWN"),
    ({"max_escalations": 2}, "routing.max_escalations: cannot be evaluated"),
    ({"strategy": "no-such-strategy"}, "routing.strategy"),
])
def test_an_invalid_baseline_candidate_is_refused_before_any_output(
        tmp_path, scratch_root, capsys, routing, message):
    suite, eps = _write_inputs(tmp_path)
    out = tmp_path / "out"
    before = _config_digest()
    result = _run(suite, eps, out, candidate_path=_candidate(tmp_path, SAME),
                  baseline_candidate_path=_candidate(tmp_path, routing, file="base.yaml"))
    assert result.exit_code == 1 and not out.exists()
    err = capsys.readouterr().err
    assert "baseline candidate" in err and message in err
    assert list(scratch_root.iterdir()) == []
    assert _config_digest() == before


def test_a_baseline_without_a_candidate_is_a_load_error(tmp_path, capsys):
    suite, eps = _write_inputs(tmp_path)
    out = tmp_path / "out"
    result = _run(suite, eps, out,
                  baseline_candidate_path=_candidate(tmp_path, ALL_FRONTIER))
    assert result.exit_code == 1 and not out.exists()
    assert "baseline candidate" in capsys.readouterr().err


# --- CLI ---------------------------------------------------------------------------

def test_cli_names_the_overlay_baseline(tmp_path):
    suite, eps = _write_inputs(tmp_path)
    out = tmp_path / "cli-out"
    proc = _cli("--suite", suite, "--endpoints", eps, "--out", str(out),
                "--candidate", _candidate(tmp_path, SAME, name="same", file="b.yaml"),
                "--baseline-candidate",
                _candidate(tmp_path, ALL_FRONTIER, name="all-frontier", file="a.yaml"))
    assert proc.returncode == 0, proc.stderr
    assert ("feasible_bench: baseline: candidate `all-frontier` (overlay), "
            "candidate: `same`") in proc.stdout
    assert json.loads((out / "check.json").read_text())["baseline"]["name"] == "all-frontier"


def test_cli_a_baseline_without_a_candidate_is_refused(tmp_path):
    suite, eps = _write_inputs(tmp_path)
    out = tmp_path / "o"
    proc = _cli("--suite", suite, "--endpoints", eps, "--out", str(out),
                "--baseline-candidate", _candidate(tmp_path, ALL_FRONTIER))
    assert proc.returncode == 1 and "--baseline-candidate needs --candidate" in proc.stderr
    assert not out.exists()


def test_cli_check_seeds_carries_the_baseline(tmp_path):
    suite, eps = _write_inputs(tmp_path)
    out = tmp_path / "seeds"
    proc = _cli("--suite", suite, "--endpoints", eps, "--out", str(out),
                "--candidate", _candidate(tmp_path, SAME, file="b.yaml"),
                "--baseline-candidate",
                _candidate(tmp_path, ALL_FRONTIER, name="all-frontier", file="a.yaml"),
                "--check-seeds", "0-1")
    assert proc.returncode in (0, 4), proc.stderr
    doc = json.loads((out / "seeds.json").read_text())
    assert doc["baseline"]["name"] == "all-frontier"
    for seed in (0, 1):
        check = json.loads((out / f"seed-{seed}" / "check.json").read_text())
        assert check["baseline"]["name"] == "all-frontier"
    assert "baseline: candidate `all-frontier` (overlay)" in (out / "seeds.md").read_text()
