"""B67 item 5, branch 2 (design §3.5-§3.7, §4 tests 2, 3, 8): `--from-run DIR`
offline replay of a recorded live run, and the `--escalation-sweep` table.

No test makes a network call. A "recorded live run" is the runner's live path
with `make_backend` replaced by the recorded backend of
`tests/eval/test_escalation_run.py` (simulated answers stamped with fixed
confidences). Every replay here runs with `make_backend` replaced by a
function that FAILS the test if it is called, so a replay can never reach a
real or simulated backend.
"""
from __future__ import annotations

import dataclasses
import json
import shutil
from pathlib import Path

import pytest

from app.eval import replay as replay_mod
from app.eval import runner, strategies
from app.eval.candidate import NEEDS_ESCALATION, CandidateError, load_candidate
from app.eval.escalation_sweep import (
    DEFAULT_GRID,
    SWEEP_DESCRIPTIVE,
    SWEEP_NOT_HELD_OUT,
    Answer,
    SweepError,
    operating_point,
    parse_sweep,
)
from app.eval.replay import ReplayCallError, TripwireBackend
from app.eval.strategies import Hop
from app.eval.version_check import CheckPlan
from tests.eval.test_escalation_run import (
    ALL_HIGH,
    LOW_CHEAP,
    ROUTER_ARMS,
    THRESHOLD,
    _candidate,
    _live,
)
from tests.eval.test_runner import (
    DEFAULT_ENDPOINTS,
    _cli,
    _endpoint,
    _jsonl,
    _run,
    _write_inputs,
)

#: local-b fails on cases 1-2, so the recorded matrix has error rows (and the
#: router fails over on them).
OUTAGE_ENDPOINTS = [DEFAULT_ENDPOINTS[0],
                    _endpoint("local-b", tier="mid", price=0.5, quality=0.95, latency=500,
                              outages=[{"from": 1, "to": 2}]),
                    DEFAULT_ENDPOINTS[2]]
SWEEP_ARMS = ("router_cold", "router_online", "router_online:breaker_off",
              "router_warm_prior")


#: The real code-version function, before the autouse fixture patches it.
REAL_GIT_SHA = runner._git_sha
FIXED_SHA = "a" * 40


@pytest.fixture(autouse=True)
def fixed_code_version(monkeypatch):
    """Fix round 3: every test here sees one fixed code version, so the
    choices.jsonl guard behaves the same in a git checkout, a `git archive`
    copy with no .git (the DGX test pod) and a dirty tree. A test that wants
    another version patches it again."""
    monkeypatch.setattr(runner, "_git_sha", lambda: FIXED_SHA)


@pytest.fixture
def no_backend(monkeypatch):
    """Fail the test if anything builds a model backend."""
    def forbidden(*args, **kwargs):
        raise AssertionError("a replay must never build a model backend")

    def install():
        monkeypatch.setattr(runner, "make_backend", forbidden)
        monkeypatch.setattr(runner, "SimulatedBackend", forbidden)
    return install


def _record(tmp_path, monkeypatch, confs=LOW_CHEAP, endpoints=None, **kwargs):
    """A recorded live run: `(suite, endpoints_file, run_dir)`."""
    suite, eps = _live(tmp_path, monkeypatch, confs, endpoints=endpoints)
    rec = tmp_path / "recorded"
    result = _run(suite, eps, rec, live=True, **kwargs)
    assert result.exit_code in (0, 3, 4), result.exit_code
    return suite, eps, rec


# --------------------------------------------------------------------------
# §3.6 replay fidelity
# --------------------------------------------------------------------------

@pytest.mark.parametrize("escalation", [False, True])
def test_a_replay_reproduces_the_recorded_run_byte_for_byte(tmp_path, monkeypatch,
                                                            no_backend, escalation):
    flags = {"escalation": True} if escalation else {}
    suite, eps, rec = _record(tmp_path, monkeypatch, endpoints=OUTAGE_ENDPOINTS, **flags)
    assert any(r["error"] for r in _jsonl(rec / "matrix.jsonl")), "need error rows"
    no_backend()
    out = tmp_path / "replay"
    result = _run(suite, eps, out, from_run=str(rec), **flags)
    assert result.exit_code == 0
    for name in ("metrics.json", "choices.jsonl", "matrix.jsonl", "confidences.jsonl"):
        assert (out / name).read_bytes() == (rec / name).read_bytes(), name
    run = json.loads((out / "run.json").read_text())
    recorded = json.loads((rec / "run.json").read_text())
    assert run["mode"] == "live" and run["confidence"] == recorded["confidence"]
    assert run["replay"]["model_calls"] == 0
    assert run["replay"]["config_matches_recorded"] is True
    assert run["replay"]["recorded"]["started_at"] == recorded["started_at"]
    assert run["args"]["from_run"] == str(rec)
    assert "**replayed from**" in (out / "report.md").read_text()


def test_a_replayed_check_reproduces_the_recorded_check(tmp_path, monkeypatch, no_backend):
    cand = {"confidence_escalation_threshold": 0.2}
    plan = CheckPlan(tolerances={"pass_rate": 0.5})
    suite, eps, rec = _record(tmp_path, monkeypatch, escalation=True,
                              candidate_path=_candidate(tmp_path, cand), check_plan=plan)
    no_backend()
    out = tmp_path / "replay"
    result = _run(suite, eps, out, from_run=str(rec), escalation=True,
                  candidate_path=_candidate(tmp_path, cand), check_plan=plan)
    for name in ("metrics.json", "choices.jsonl", "check.json"):
        assert (out / name).read_bytes() == (rec / name).read_bytes(), name
    assert result.check["verdict"] == json.loads((rec / "check.json").read_text())["verdict"]


def test_a_replay_can_escalate_a_run_recorded_without_the_flag(tmp_path, monkeypatch,
                                                                no_backend):
    """The point of branch 2: one plain live run, any number of offline
    escalation checks -- the same figures as escalating in the live run."""
    suite, eps, rec = _record(tmp_path, monkeypatch)
    live_esc = _run(suite, eps, tmp_path / "live-esc", live=True, escalation=True)
    no_backend()
    out = tmp_path / "replay"
    result = _run(suite, eps, out, from_run=str(rec), escalation=True)
    assert result.exit_code == 0
    assert (out / "metrics.json").read_bytes() == \
        (tmp_path / "live-esc" / "metrics.json").read_bytes()
    assert result.metrics["escalation"]["arms"]["router_cold"]["escalations"] > 0


def test_a_replay_of_a_replay_is_still_exact(tmp_path, monkeypatch, no_backend):
    suite, eps, rec = _record(tmp_path, monkeypatch)
    no_backend()
    _run(suite, eps, tmp_path / "r1", from_run=str(rec))
    result = _run(suite, eps, tmp_path / "r2", from_run=str(tmp_path / "r1"))
    assert result.exit_code == 0
    assert (tmp_path / "r2" / "metrics.json").read_bytes() == \
        (rec / "metrics.json").read_bytes()


def test_a_kept_text_run_replays_without_its_text(tmp_path, monkeypatch, no_backend):
    suite, eps, rec = _record(tmp_path, monkeypatch, keep_text=True)
    assert all("text" in r for r in _jsonl(rec / "matrix.jsonl"))
    no_backend()
    out = tmp_path / "replay"
    assert _run(suite, eps, out, from_run=str(rec)).exit_code == 0
    assert all("text" not in r for r in _jsonl(out / "matrix.jsonl"))
    assert (out / "metrics.json").read_bytes() == (rec / "metrics.json").read_bytes()


def test_a_replay_reads_the_recorded_temperature(tmp_path, monkeypatch, no_backend):
    """The confidences were recorded at run.json's temperature; a replay
    remaps from THAT, not from the config loaded now."""
    suite, eps, rec = _record(tmp_path, monkeypatch)
    doc = json.loads((rec / "run.json").read_text())
    doc["confidence"]["temperature"] = 2.0
    (rec / "run.json").write_text(json.dumps(doc))
    no_backend()
    result = _run(suite, eps, tmp_path / "replay", from_run=str(rec), escalation=True)
    params = result.metrics["escalation"]["params"]["router_cold"]
    assert params["recorded_temperature"] == 2.0
    assert params["confidence_logprob_temperature"] == 4.0


# --------------------------------------------------------------------------
# §4 test 3: no model call in a replay
# --------------------------------------------------------------------------

def test_the_tripwire_raises_and_counts():
    import asyncio
    trip = TripwireBackend()
    with pytest.raises(ReplayCallError, match="no model call"):
        asyncio.run(trip.generate("m", []))
    with pytest.raises(ReplayCallError):
        trip.generate_stream("m", [])
    assert trip.calls == 2


def test_a_replay_that_reaches_the_backend_is_an_integrity_error(tmp_path, monkeypatch,
                                                                  no_backend, capsys):
    """Turn the capture off so the replayed request goes through the real
    gateway: it reaches the tripwire, which raises, and the run exits 2."""
    suite, eps, rec = _record(tmp_path, monkeypatch)
    no_backend()
    calls = []
    real = TripwireBackend.generate

    async def counted(self, model, *args, **kwargs):
        calls.append(model)
        return await real(self, model, *args, **kwargs)

    monkeypatch.setattr(TripwireBackend, "generate", counted)
    monkeypatch.setattr(replay_mod.CaptureGateway, "run",
                        lambda self, ctx, messages, tokens, *a, **k:
                        self._inner.run(ctx, messages, tokens, *a, **k))
    result = _run(suite, eps, tmp_path / "replay", from_run=str(rec))
    assert result.exit_code == 2 and calls
    assert "integrity error: tripwire" in capsys.readouterr().err


def test_an_ordinary_replay_never_calls_generate(tmp_path, monkeypatch, no_backend):
    suite, eps, rec = _record(tmp_path, monkeypatch)
    no_backend()
    calls = []

    async def fail(self, model, *args, **kwargs):
        calls.append(model)
        raise AssertionError("generate called in a replay")

    monkeypatch.setattr(TripwireBackend, "generate", fail)
    assert _run(suite, eps, tmp_path / "replay", from_run=str(rec),
                escalation=True).exit_code == 0
    assert calls == []


# --------------------------------------------------------------------------
# §4 test 8: refusals
# --------------------------------------------------------------------------

def _refused(capsys, result, *fragments):
    err = capsys.readouterr().err
    assert result.exit_code == 1, err
    for fragment in fragments:
        assert fragment in err, (fragment, err)


@pytest.mark.parametrize("missing", ["confidences.jsonl", "matrix.jsonl", "run.json",
                                     "metrics.json"])
def test_a_run_dir_missing_a_file_is_refused(tmp_path, monkeypatch, capsys, missing):
    suite, eps, rec = _record(tmp_path, monkeypatch)
    (rec / missing).unlink()
    out = tmp_path / "replay"
    _refused(capsys, _run(suite, eps, out, from_run=str(rec)), f"no {missing}")
    assert not out.exists()


def test_a_missing_dir_is_refused(tmp_path, monkeypatch, capsys):
    suite, eps = _live(tmp_path, monkeypatch, LOW_CHEAP)
    _refused(capsys, _run(suite, eps, tmp_path / "o", from_run=str(tmp_path / "nope")),
             "not a directory")


def test_a_simulated_run_is_refused(tmp_path, monkeypatch, capsys):
    suite, eps, rec = _record(tmp_path, monkeypatch)
    sim = tmp_path / "sim"
    # `_live` left the simulated twin of the endpoint file beside the suite.
    assert _run(suite, str(tmp_path / "endpoints.yaml"), sim).exit_code == 0
    shutil.copy(rec / "confidences.jsonl", sim / "confidences.jsonl")
    _refused(capsys, _run(suite, eps, tmp_path / "o", from_run=str(sim)),
             "a simulated run")


def _edit_run(rec, **changes):
    doc = json.loads((rec / "run.json").read_text())
    doc.update(changes)
    (rec / "run.json").write_text(json.dumps(doc))


@pytest.mark.parametrize("key, value, fragment", [
    ("suite_hash", "0" * 64, "suite_hash"),
    ("endpoints_hash", "0" * 64, "endpoints_hash"),
    ("seconds_per_case", 7.0, "--seconds-per-case"),
    ("confidence", None, "`confidence` block"),
])
def test_a_run_stamp_that_does_not_match_is_refused(tmp_path, monkeypatch, capsys, key,
                                                    value, fragment):
    suite, eps, rec = _record(tmp_path, monkeypatch)
    _edit_run(rec, **{key: value})
    out = tmp_path / "o"
    _refused(capsys, _run(suite, eps, out, from_run=str(rec)), fragment)
    assert not out.exists()


def test_a_different_endpoint_file_is_refused(tmp_path, monkeypatch, capsys):
    suite, eps, rec = _record(tmp_path, monkeypatch)
    Path(eps).write_text(Path(eps).read_text() + "\n# edited\n")
    _refused(capsys, _run(suite, eps, tmp_path / "o", from_run=str(rec)), "endpoints_hash")


def test_a_different_seconds_per_case_is_refused(tmp_path, monkeypatch, capsys):
    suite, eps, rec = _record(tmp_path, monkeypatch)
    _refused(capsys, _run(suite, eps, tmp_path / "o", from_run=str(rec),
                          seconds_per_case=45.0), "--seconds-per-case 45.0")


def _rewrite_jsonl(path, edit):
    lines = [edit(dict(x)) for x in _jsonl(path)]
    path.write_text("".join(json.dumps(x, sort_keys=True) + "\n" for x in lines if x))


def test_a_missing_matrix_row_is_an_eligible_set_mismatch(tmp_path, monkeypatch, capsys):
    suite, eps, rec = _record(tmp_path, monkeypatch)
    target = _jsonl(rec / "matrix.jsonl")[0]
    key = (target["case_id"], target["endpoint"])
    _rewrite_jsonl(rec / "matrix.jsonl",
                   lambda x: None if (x["case_id"], x["endpoint"]) == key else x)
    _rewrite_jsonl(rec / "confidences.jsonl",
                   lambda x: None if (x["case_id"], x["endpoint"]) == key else x)
    _refused(capsys, _run(suite, eps, tmp_path / "o", from_run=str(rec)),
             f"case {key[0]!r} was swept over")


def test_a_gate_that_now_disagrees_is_an_eligible_set_mismatch(tmp_path, monkeypatch,
                                                                capsys):
    """Rows and metrics.json agree with each other, but the replayed gate
    derives a different eligible set (here: one endpoint is now gone)."""
    suite, eps, rec = _record(tmp_path, monkeypatch)
    real = runner.feasible_set

    def narrower(settings, registry, ctx, **kwargs):
        out = real(settings, registry, ctx, **kwargs)
        return dataclasses.replace(out, eligible=tuple(c for c in out.eligible
                                                       if c.name != "local-b"))

    monkeypatch.setattr(runner, "feasible_set", narrower)
    out = tmp_path / "o"
    _refused(capsys, _run(suite, eps, out, from_run=str(rec)), "the recorded run swept")
    assert not out.exists()


def test_a_confidence_for_an_error_row_or_a_missing_one_is_refused(tmp_path, monkeypatch,
                                                                    capsys):
    suite, eps, rec = _record(tmp_path, monkeypatch)
    first = _jsonl(rec / "confidences.jsonl")[0]
    _rewrite_jsonl(rec / "confidences.jsonl",
                   lambda x: None if x == first else x)
    _refused(capsys, _run(suite, eps, tmp_path / "o", from_run=str(rec)),
             "succeeded but has no recorded confidence")


@pytest.mark.parametrize("conf, source", [(None, "none"), (0.5, "none"), (1.5, "logprob"),
                                          (True, "logprob")])
def test_an_unusable_confidence_is_refused_at_load(tmp_path, monkeypatch, capsys, conf,
                                                   source):
    suite, eps, rec = _record(tmp_path, monkeypatch)
    first = _jsonl(rec / "confidences.jsonl")[0]
    _rewrite_jsonl(rec / "confidences.jsonl", lambda x: {
        **x, "answer_confidence": conf, "answer_confidence_source": source}
        if x == first else x)
    out = tmp_path / "o"
    _refused(capsys, _run(suite, eps, out, from_run=str(rec)), "never guesses one")
    assert not out.exists()


def test_confidence_counts_that_disagree_with_run_json_are_refused(tmp_path, monkeypatch,
                                                                    capsys):
    suite, eps, rec = _record(tmp_path, monkeypatch)
    doc = json.loads((rec / "run.json").read_text())
    doc["confidence"]["rows"] += 1
    (rec / "run.json").write_text(json.dumps(doc))
    _refused(capsys, _run(suite, eps, tmp_path / "o", from_run=str(rec)),
             "disagree with run.json")


def test_an_efforts_row_in_the_matrix_is_refused(tmp_path, monkeypatch, capsys):
    suite, eps, rec = _record(tmp_path, monkeypatch)
    _rewrite_jsonl(rec / "matrix.jsonl", lambda x: {**x, "effort": "low"})
    _refused(capsys, _run(suite, eps, tmp_path / "o", from_run=str(rec)), "--efforts row")


def test_the_run_dir_is_never_the_output_dir(tmp_path, monkeypatch, capsys):
    suite, eps, rec = _record(tmp_path, monkeypatch)
    before = {p.name: p.read_bytes() for p in rec.iterdir()}
    _refused(capsys, _run(suite, eps, rec, from_run=str(rec)), "would overwrite")
    assert {p.name: p.read_bytes() for p in rec.iterdir()} == before


@pytest.mark.parametrize("kwargs, flag", [({"live": True}, "--live"),
                                          ({"efforts": ("low",)}, "--efforts"),
                                          ({"keep_text": True}, "--keep-text"),
                                          ({"seed": 3}, "--seed")])
def test_run_bench_refuses_from_run_with_call_making_flags(tmp_path, monkeypatch, capsys,
                                                           kwargs, flag):
    suite, eps, rec = _record(tmp_path, monkeypatch)
    _refused(capsys, _run(suite, eps, tmp_path / "o", from_run=str(rec), **kwargs), flag)


def test_cli_refuses_from_run_with_call_making_flags(tmp_path, monkeypatch):
    suite, eps, rec = _record(tmp_path, monkeypatch)
    for extra in (["--live"], ["--seed", "1"], ["--efforts", "low"], ["--keep-text"]):
        proc = _cli("--suite", suite, "--endpoints", eps, "--out", str(tmp_path / "o"),
                    "--from-run", str(rec), *extra)
        assert proc.returncode == 1, (extra, proc.stderr)
        assert f"cannot be used with {extra[0]}" in proc.stderr
    assert not (tmp_path / "o").exists()


def test_cli_replays_with_no_prompt_and_zero_calls(tmp_path, monkeypatch):
    """The CLI end to end (a subprocess, so no patched backend: a call would
    hit the tripwire and exit 2)."""
    suite, eps, rec = _record(tmp_path, monkeypatch)
    out = tmp_path / "cli"
    proc = _cli("--suite", suite, "--endpoints", eps, "--out", str(out),
                "--from-run", str(rec), "--escalation", "--escalation-sweep", "0.2,0.5")
    assert proc.returncode == 0, proc.stderr
    assert "0 model calls" in proc.stdout and "Proceed?" not in proc.stdout
    assert (out / "escalation_sweep.md").is_file()


def test_escalation_with_from_run_is_allowed_and_without_either_refused(tmp_path):
    suite, eps = _write_inputs(tmp_path)
    proc = _cli("--suite", suite, "--endpoints", eps, "--out", str(tmp_path / "o"),
                "--escalation")
    assert proc.returncode == 1 and "--escalation needs --live or --from-run" in proc.stderr


def test_the_refusal_reason_now_offers_from_run(tmp_path):
    assert "--from-run" in NEEDS_ESCALATION and "not available" not in NEEDS_ESCALATION
    path = _candidate(tmp_path, {"max_escalations": 2})
    with pytest.raises(CandidateError, match="--from-run"):
        load_candidate(path)


# --------------------------------------------------------------------------
# §3.7 the threshold sweep
# --------------------------------------------------------------------------

def test_parse_sweep():
    assert parse_sweep(None) == DEFAULT_GRID == parse_sweep("")
    assert parse_sweep("0.6,0.4,0.5,0.5") == (0.4, 0.5, 0.6)
    assert parse_sweep("0.8:0.9:0.05") == (0.8, 0.85, 0.9)
    assert parse_sweep("0.3:0.9:0.05")[-1] == 0.9 and len(parse_sweep("0.3:0.9:0.05")) == 13
    assert DEFAULT_GRID[0] <= 0.8 and DEFAULT_GRID[-1] >= 0.99
    for bad in ("1.2", "-0.1", "0.5:0.4:0.1", "0.1:0.9:0", "a,b", "0.1:0.2", "nan",
                "0:1:0.001"):
        with pytest.raises(SweepError):
            parse_sweep(bad)


def test_operating_point_definitions():
    a = [Answer(0.2, "logprob", False, "cheap", {}), Answer(0.3, "logprob", True, "cheap", {}),
         Answer(0.8, "logprob", True, "mid", {}), Answer(0.9, "default", False, "mid", {})]
    op = operating_point(a, 0.5)
    assert op == {"n": 3, "catch_rate": 1.0, "needless_rate": 0.5,
                  "escalated_share": 2 / 3, "failing_among_escalated": 0.5}
    assert operating_point(a, 0.3)["escalated_share"] == 1 / 3   # strict <
    assert operating_point([], 0.5)["catch_rate"] is None


def _sweep(tmp_path, monkeypatch, no_backend, thresholds, confs=LOW_CHEAP, **kwargs):
    suite, eps, rec = _record(tmp_path, monkeypatch, confs=confs)
    no_backend()
    out = tmp_path / "sweep"
    result = _run(suite, eps, out, from_run=str(rec), escalation=True,
                  escalation_sweep=thresholds, **kwargs)
    return result, out, (suite, eps, rec)


def test_the_sweep_is_a_table_with_no_verdict(tmp_path, monkeypatch, no_backend):
    result, out, (suite, eps, rec) = _sweep(tmp_path, monkeypatch, no_backend,
                                            (0.2, THRESHOLD, 0.99))
    assert result.exit_code == 0
    doc = json.loads((out / "escalation_sweep.json").read_text())
    assert doc["descriptive"] is True and doc["thresholds_judged"] == 0
    assert doc["thresholds_shown"] == 3 and doc["thresholds"] == [0.2, THRESHOLD, 0.99]
    assert "verdict" not in doc and not any("verdict" in row for row in doc["rows"])
    assert "correction" not in doc and "tolerances" not in doc
    assert set(doc["rows"][0]["arms"]) == set(SWEEP_ARMS)
    md = (out / "escalation_sweep.md").read_text()
    assert "3 thresholds shown, none judged" in md
    assert SWEEP_DESCRIPTIVE in md and SWEEP_NOT_HELD_OUT in md
    assert "default (0.9, no logprobs) confidence share" in md
    # The sweep changes no other output: metrics.json and choices.jsonl are
    # the replay's without it.
    plain = tmp_path / "plain"
    _run(suite, eps, plain, from_run=str(rec), escalation=True)
    for name in ("metrics.json", "choices.jsonl"):
        assert (out / name).read_bytes() == (plain / name).read_bytes(), name
    assert result.check is None and not (out / "check.json").exists()


def test_the_sweep_at_the_deployment_threshold_equals_the_run(tmp_path, monkeypatch,
                                                              no_backend):
    """Each swept point re-scores the arms exactly as the run loop does: at the
    deployment's own threshold it reproduces the run's figures."""
    result, out, _rec = _sweep(tmp_path, monkeypatch, no_backend, (THRESHOLD,))
    doc = json.loads((out / "escalation_sweep.json").read_text())
    for arm in SWEEP_ARMS:
        point = doc["rows"][0]["arms"][arm]
        main = result.metrics["strategies"][arm]
        esc = result.metrics["escalation"]["arms"][arm]
        for key in ("pass_rate", "quality_regret", "cost_regret", "mean_chosen_cost",
                    "latency_regret", "exhausted_rate"):
            assert point[key] == main[key], (arm, key)
        for key in ("escalated_share", "repeat_calls", "escalation_skipped",
                    "exhausted_after_paid", "floor_violations"):
            assert point[key] == esc[key], (arm, key)


def test_the_sweep_is_monotone_and_the_operating_point_is_logprob_only(
        tmp_path, monkeypatch, no_backend):
    confs = {"local-a": (0.45, "logprob"), "local-b": (0.7, "logprob"),
             "cloud-c": (0.9, "default")}
    grid = (0.0, 0.3, 0.5, 0.8, 0.9, 0.95, 1.0)
    result, out, _ = _sweep(tmp_path, monkeypatch, no_backend, grid, confs=confs)
    doc = json.loads((out / "escalation_sweep.json").read_text())
    shares = [row["arms"]["router_cold"]["escalated_share"] for row in doc["rows"]]
    assert shares == sorted(shares) and shares[0] == 0.0 and shares[-1] > 0
    every = [row["operating_point"]["every_eligible"] for row in doc["rows"]]
    assert all(op["n"] == doc["answers"]["logprob"] for op in every)
    assert doc["answers"]["default"] > 0 and 0 < doc["default_confidence_share"] < 1
    assert doc["default_flip_threshold"] == 0.95
    assert "escalates from threshold 0.95 on" in (out / "escalation_sweep.md").read_text()
    for row in doc["rows"]:
        for pop in ("every_eligible", "as_routed"):
            groups = row["groups"][pop]
            assert "tier" in groups and "endpoint" not in groups and "model" not in groups
            for dim in groups.values():
                for g in dim.values():
                    assert g.get("insufficient_cases") or "catch_rate" in g
    assert result.exit_code == 0


def test_small_groups_show_counts_only(tmp_path, monkeypatch, no_backend):
    _result, out, _ = _sweep(tmp_path, monkeypatch, no_backend, (0.5,),
                             min_group_size=50, group_report=True)
    doc = json.loads((out / "escalation_sweep.json").read_text())
    for dim in doc["rows"][0]["groups"]["as_routed"].values():
        assert all(g == {"n": g["n"], "insufficient_cases": True} for g in dim.values())


def test_a_floor_violation_at_any_swept_threshold_exits_2(tmp_path, monkeypatch, no_backend):
    """Rule 8 at every sweep point: a mirror that serves cheap again after an
    escalation trips the independent check -- only in the swept rows here,
    because the run itself uses the deployment's threshold, below which this
    fixture never escalates."""
    confs = {"local-a": (0.7, "logprob"), "local-b": (0.95, "logprob"),
             "cloud-c": (0.99, "logprob")}
    suite, eps, rec = _record(tmp_path, monkeypatch, confs=confs)
    real = strategies._router_escalation_chain

    def broken(*args, **kwargs):
        chain = real(*args, **kwargs)
        if chain.escalations == 0 or len(chain.hops) < 2 or chain.hops[-1].outcome == "failed":
            return chain
        last, cheap = chain.hops[-1], chain.hops[0].endpoint
        hops = (*chain.hops[:-1], Hop(cheap, last.kind, "repeat", "cheap", None,
                                      last.confidence))
        return strategies.EscalationChain(hops, cheap, chain.escalations,
                                          chain.escalation_skipped, False)

    monkeypatch.setattr(strategies, "_router_escalation_chain", broken)
    no_backend()
    out = tmp_path / "sweep"
    result = _run(suite, eps, out, from_run=str(rec), escalation=True,
                  escalation_sweep=(0.9,))
    assert result.metrics["policy"]["floor_violations"] == 0
    assert result.metrics["exit_code"] == 0
    doc = json.loads((out / "escalation_sweep.json").read_text())
    assert doc["floor_violations"] > 0
    assert result.exit_code == 2
    assert json.loads((out / "run.json").read_text())["exit_code"] == 2


def test_the_sweep_on_a_live_run(tmp_path, monkeypatch):
    suite, eps = _live(tmp_path, monkeypatch, ALL_HIGH)
    out = tmp_path / "out"
    result = _run(suite, eps, out, live=True, escalation=True, escalation_sweep=(0.5, 0.99))
    assert result.exit_code == 0
    doc = json.loads((out / "escalation_sweep.json").read_text())
    assert doc["source"] == "live" and [r["threshold"] for r in doc["rows"]] == [0.5, 0.99]
    assert doc["rows"][0]["arms"]["router_cold"]["escalated_share"] == 0.0
    assert doc["rows"][1]["arms"]["router_cold"]["escalated_share"] > 0.0


def test_the_sweep_needs_escalation(tmp_path, monkeypatch, capsys):
    suite, eps, rec = _record(tmp_path, monkeypatch)
    _refused(capsys, _run(suite, eps, tmp_path / "o", from_run=str(rec),
                          escalation_sweep=(0.5,)), "--escalation-sweep needs --escalation")
    _refused(capsys, _run(suite, eps, tmp_path / "o", from_run=str(rec), escalation=True,
                          escalation_sweep=(1.5,)), "outside [0, 1]")
    proc = _cli("--suite", suite, "--endpoints", eps, "--out", str(tmp_path / "o"),
                "--from-run", str(rec), "--escalation-sweep", "0.5")
    assert proc.returncode == 1 and "--escalation-sweep needs --escalation" in proc.stderr
    proc = _cli("--suite", suite, "--endpoints", eps, "--out", str(tmp_path / "o"),
                "--from-run", str(rec), "--escalation", "--escalation-sweep", "0.9:0.1:0.1")
    assert proc.returncode == 1 and "B must be >= A" in proc.stderr


def test_without_the_new_flags_no_output_changes(tmp_path, monkeypatch):
    """A live run without --from-run / --escalation-sweep writes the same files
    with the same keys it wrote before branch 2."""
    suite, eps = _live(tmp_path, monkeypatch, LOW_CHEAP)
    out = tmp_path / "out"
    _run(suite, eps, out, live=True, escalation=True)
    run = json.loads((out / "run.json").read_text())
    assert "replay" not in run and "escalation_sweep" not in run
    assert "from_run" not in run["args"] and "escalation_sweep" not in run["args"]
    assert sorted(p.name for p in out.iterdir()) == [
        "choices.jsonl", "confidences.jsonl", "matrix.jsonl", "metrics.json", "report.md",
        "run.json"]
    for arm in ROUTER_ARMS:
        assert arm in json.loads((out / "metrics.json").read_text())["escalation"]["arms"]


# --------------------------------------------------------------------------
# fix round 1 (branch-2 review): I1 the detector stamp and the choices guard;
# M2, M3, M5
# --------------------------------------------------------------------------

#: Two on-prem endpoints only, so a medium-risk case's `private_cloud_ok`
#: residency narrows nothing: a detector swap changes its risk class (and so
#: its floor, cheap vs mid) but NOT its eligible set.
ONPREM_ENDPOINTS = DEFAULT_ENDPOINTS[:2]
#: No per-app `pii_detection`: the DEPLOYMENT detector decides. regex finds the
#: email (risk medium -> floor mid); a null detector finds nothing (low -> cheap).
DETECTOR_CASES = [
    {"id": "email-1", "messages": [{"role": "user", "content":
        "Reply to jane.doe@example.com: what is the capital of France?"}],
     "app_policy": {"residency": "any", "policy_mode": "enforced"},
     "grader": {"kind": "contains", "expected": "paris"},
     "tags": {"workload": "faq", "placement": "any", "protection": "enforced",
              "synthetic": True},
     "expect_empty": False},
    {"id": "faq-1", "messages": [{"role": "user", "content":
        "What is the capital of France?"}],
     "app_policy": {"residency": "any", "policy_mode": "enforced"},
     "grader": {"kind": "contains", "expected": "paris"},
     "tags": {"workload": "faq", "placement": "any", "protection": "enforced"},
     "expect_empty": False},
]


def _detector_run(tmp_path, monkeypatch):
    suite, eps = _live(tmp_path, monkeypatch, ALL_HIGH, cases=DETECTOR_CASES,
                       endpoints=ONPREM_ENDPOINTS)
    rec = tmp_path / "recorded"
    assert _run(suite, eps, rec, live=True).exit_code == 0
    return suite, eps, rec


def test_a_live_run_stamps_its_detector(tmp_path, monkeypatch):
    _suite, _eps, rec = _detector_run(tmp_path, monkeypatch)
    serving = json.loads((rec / "run.json").read_text())["serving"]
    assert serving["pii_detection"] == "regex" and len(serving["pre_gateway_digest"]) == 16
    cold = {c["case_id"]: c["endpoint"] for c in _jsonl(rec / "choices.jsonl")
            if c["strategy"] == "router_cold"}
    assert cold == {"email-1": "local-b", "faq-1": "local-a"}   # the email floors to mid


def test_a_replay_under_another_detector_is_refused(tmp_path, monkeypatch, no_backend,
                                                    capsys):
    suite, eps, rec = _detector_run(tmp_path, monkeypatch)
    no_backend()
    monkeypatch.setenv("SP_PII_DETECTION", "off")
    out = tmp_path / "o"
    _refused(capsys, _run(suite, eps, out, from_run=str(rec)),
             "serving.pii_detection is 'off' now", "'regex'")
    assert not out.exists()


def test_a_replay_under_another_context_optimization_is_refused(tmp_path, monkeypatch,
                                                                no_backend, capsys):
    suite, eps, rec = _detector_run(tmp_path, monkeypatch)
    no_backend()
    real = runner.load_settings

    def compressed(*args, **kwargs):
        s = real(*args, **kwargs)
        s.serving.context_optimization.enabled = not s.serving.context_optimization.enabled
        return s

    monkeypatch.setattr(runner, "load_settings", compressed)
    _refused(capsys, _run(suite, eps, tmp_path / "o", from_run=str(rec)),
             "serving.pre_gateway_digest")


def _strip_stamp(rec):
    doc = json.loads((rec / "run.json").read_text())
    del doc["serving"]
    (rec / "run.json").write_text(json.dumps(doc))


def test_an_unstamped_run_replayed_under_a_swapped_detector_is_caught_by_choices(
        tmp_path, monkeypatch, no_backend, capsys):
    """The reviewer's scenario: a run that predates the stamp (like the
    2026-12-26 lab run), replayed with a detector that changes the email
    case's risk class but not its eligible set. The eligible-set pre-pass
    passes; the choices.jsonl guard refuses."""
    suite, eps, rec = _detector_run(tmp_path, monkeypatch)
    _strip_stamp(rec)
    no_backend()
    real = runner.make_detector
    monkeypatch.setattr(runner, "make_detector", lambda mode: real("off"))
    # the pipeline composes the detector for the gate too
    from app.policy import detectors
    monkeypatch.setattr(detectors.RegexDetector, "detect",
                        lambda self, *a, **k: [], raising=False)
    out = tmp_path / "o"
    _refused(capsys, _run(suite, eps, out, from_run=str(rec)),
             "choices.jsonl differs from the recorded one")
    assert not (out / "metrics.json").exists() and not (out / "choices.jsonl").exists()


def test_an_unstamped_run_with_the_same_detector_replays_and_says_so(
        tmp_path, monkeypatch, no_backend, capsys):
    suite, eps, rec = _detector_run(tmp_path, monkeypatch)
    _strip_stamp(rec)
    no_backend()
    out = tmp_path / "o"
    assert _run(suite, eps, out, from_run=str(rec)).exit_code == 0
    err = capsys.readouterr().err
    assert "detector_recorded: false" in err and "choices.jsonl matched" in err
    run = json.loads((out / "run.json").read_text())
    assert run["replay"]["detector_recorded"] is False
    assert run["replay"]["choices_checked"] is True
    # N2: the detector was never recorded, so the replay does not stamp one.
    assert "serving" not in run
    # Different flags: nothing to compare against, and the run says so.
    out2 = tmp_path / "o2"
    assert _run(suite, eps, out2, from_run=str(rec), escalation=True).exit_code == 0
    assert json.loads((out2 / "run.json").read_text())["replay"]["choices_checked"] is False


def test_m3_a_config_mismatch_shows_in_report_and_check(tmp_path, monkeypatch, no_backend):
    suite, eps, rec = _record(tmp_path, monkeypatch)
    _edit_run(rec, base_routing_policy_version="000000000000")
    no_backend()
    out = tmp_path / "o"
    _run(suite, eps, out, from_run=str(rec), escalation=True,
         candidate_path=_candidate(tmp_path, {"confidence_escalation_threshold": 0.2}),
         check_plan=CheckPlan(tolerances={"pass_rate": 0.5}))
    assert "config_matches_recorded: no" in (out / "report.md").read_text()
    assert "Replay warning" in (out / "check.md").read_text()
    assert json.loads((out / "check.json").read_text())[
        "replay_config_matches_recorded"] is False


def test_m2_a_sweep_violation_shows_in_report(tmp_path, monkeypatch, no_backend):
    confs = {"local-a": (0.7, "logprob"), "local-b": (0.95, "logprob"),
             "cloud-c": (0.99, "logprob")}
    suite, eps, rec = _record(tmp_path, monkeypatch, confs=confs)
    real = strategies._router_escalation_chain

    def broken(*args, **kwargs):
        chain = real(*args, **kwargs)
        if chain.escalations == 0 or len(chain.hops) < 2 or chain.hops[-1].outcome == "failed":
            return chain
        last, cheap = chain.hops[-1], chain.hops[0].endpoint
        return strategies.EscalationChain(
            (*chain.hops[:-1], Hop(cheap, last.kind, "repeat", "cheap", None,
                                   last.confidence)),
            cheap, chain.escalations, chain.escalation_skipped, False)

    monkeypatch.setattr(strategies, "_router_escalation_chain", broken)
    no_backend()
    out = tmp_path / "o"
    assert _run(suite, eps, out, from_run=str(rec), escalation=True,
                escalation_sweep=(0.9,)).exit_code == 2
    report = (out / "report.md").read_text()
    assert "- **exit code**: 0" in report and "**process exit code**: 2" in report
    assert "floor_violations " in report.split("**escalation sweep**")[1].splitlines()[0]


def test_m5_run_bench_refuses_an_explicit_seed_zero(tmp_path, monkeypatch, capsys):
    suite, eps, rec = _record(tmp_path, monkeypatch)
    _refused(capsys, _run(suite, eps, tmp_path / "o", from_run=str(rec), seed=0), "--seed")


# --------------------------------------------------------------------------
# fix round 2 (re-review): N1 the guard never refuses for anything but the
# gate, the detector or the token count; N2 an unverified run stays unverified
# --------------------------------------------------------------------------

def _swap_detector_off(monkeypatch):
    """A deployment detector that finds nothing (the email case drops from
    medium to low risk) while the settings still say `regex`."""
    real = runner.make_detector
    monkeypatch.setattr(runner, "make_detector", lambda mode: real("off"))
    from app.policy import detectors
    monkeypatch.setattr(detectors.RegexDetector, "detect",
                        lambda self, *a, **k: [], raising=False)


def test_a_live_run_records_its_input_hashes(tmp_path, monkeypatch):
    _suite, _eps, rec = _detector_run(tmp_path, monkeypatch)
    run = json.loads((rec / "run.json").read_text())
    assert run["input_hashes"] == {"suite": run["suite_hash"],
                                   "endpoints": run["endpoints_hash"], "variants": None,
                                   "baseline_candidate": None, "floor_bounds": None}


def test_a_detector_only_difference_is_still_refused(tmp_path, monkeypatch, no_backend,
                                                     capsys):
    suite, eps, rec = _detector_run(tmp_path, monkeypatch)
    _strip_stamp(rec)
    no_backend()
    _swap_detector_off(monkeypatch)
    _refused(capsys, _run(suite, eps, tmp_path / "o", from_run=str(rec)),
             "scoring code git_sha", "what is left is the gate, the detector or the token "
             "count")


def test_a_code_sha_difference_skips_the_guard_with_a_reason(tmp_path, monkeypatch,
                                                              no_backend, capsys):
    """The same detector swap, but the scoring code is not the recorded run's:
    a difference could be the code's, so the guard is skipped (fidelity
    unverified), never refused."""
    suite, eps, rec = _detector_run(tmp_path, monkeypatch)
    _strip_stamp(rec)
    no_backend()
    _swap_detector_off(monkeypatch)
    monkeypatch.setattr(runner, "_git_sha", lambda: "f" * 40)
    out = tmp_path / "o"
    assert _run(suite, eps, out, from_run=str(rec)).exit_code == 0
    err = capsys.readouterr().err
    assert "replay fidelity is unverified" in err
    replay = json.loads((out / "run.json").read_text())["replay"]
    assert replay["choices_checked"] is False
    assert "scoring code differs" in replay["choices_check_skipped"]
    assert "f" * 40 in replay["choices_check_skipped"]


def test_an_unknown_recorded_sha_skips_the_guard(tmp_path, monkeypatch, no_backend, capsys):
    suite, eps, rec = _detector_run(tmp_path, monkeypatch)
    _edit_run(rec, git_sha="unknown")
    no_backend()
    out = tmp_path / "o"
    assert _run(suite, eps, out, from_run=str(rec)).exit_code == 0
    replay = json.loads((out / "run.json").read_text())["replay"]
    assert replay["choices_checked"] is False
    assert "cannot be compared" in replay["choices_check_skipped"]


def test_an_edited_variants_file_skips_the_guard_with_a_reason(tmp_path, monkeypatch,
                                                                no_backend, capsys):
    import yaml
    variants = tmp_path / "variants.yaml"
    variants.write_text(yaml.safe_dump({"latency": {
        "quality": 0.1, "cost": 0.1, "latency": 0.7, "availability": 0.1}}))
    suite, eps, rec = _record(tmp_path, monkeypatch, variants_path=str(variants))
    assert json.loads((rec / "run.json").read_text())["input_hashes"]["variants"]
    variants.write_text(yaml.safe_dump({"latency": {
        "quality": 0.7, "cost": 0.1, "latency": 0.1, "availability": 0.1}}))
    no_backend()
    out = tmp_path / "o"
    result = _run(suite, eps, out, from_run=str(rec), variants_path=str(variants))
    assert result.exit_code == 0, capsys.readouterr().err
    replay = json.loads((out / "run.json").read_text())["replay"]
    assert replay["choices_checked"] is False
    assert replay["choices_check_skipped"] == \
        "the variants file's content differs from the recorded run's"
    assert "replay fidelity is unverified" in capsys.readouterr().err


def test_an_unchanged_variants_file_keeps_the_guard(tmp_path, monkeypatch, no_backend):
    import yaml
    variants = tmp_path / "variants.yaml"
    variants.write_text(yaml.safe_dump({"latency": {
        "quality": 0.1, "cost": 0.1, "latency": 0.7, "availability": 0.1}}))
    suite, eps, rec = _record(tmp_path, monkeypatch, variants_path=str(variants))
    no_backend()
    out = tmp_path / "o"
    assert _run(suite, eps, out, from_run=str(rec),
                variants_path=str(variants)).exit_code == 0
    replay = json.loads((out / "run.json").read_text())["replay"]
    assert replay["choices_checked"] is True and "choices_check_skipped" not in replay


def test_a_replay_of_an_unstamped_run_stays_unverified(tmp_path, monkeypatch, no_backend,
                                                       capsys):
    """N2: replaying an unstamped run with other flags (guard skipped) must not
    write today's detector as if it were checked; replaying THAT replay still
    warns."""
    suite, eps, rec = _detector_run(tmp_path, monkeypatch)
    _strip_stamp(rec)
    no_backend()
    r1 = tmp_path / "r1"
    assert _run(suite, eps, r1, from_run=str(rec), escalation=True).exit_code == 0
    first = json.loads((r1 / "run.json").read_text())
    assert "serving" not in first and first["replay"]["detector_recorded"] is False
    capsys.readouterr()
    r2 = tmp_path / "r2"
    assert _run(suite, eps, r2, from_run=str(r1), escalation=True).exit_code == 0
    assert "detector_recorded: false" in capsys.readouterr().err
    second = json.loads((r2 / "run.json").read_text())
    assert "serving" not in second and second["replay"]["detector_recorded"] is False


def test_a_replay_of_a_stamped_run_carries_the_recorded_stamp(tmp_path, monkeypatch,
                                                              no_backend):
    suite, eps, rec = _detector_run(tmp_path, monkeypatch)
    no_backend()
    out = tmp_path / "o"
    assert _run(suite, eps, out, from_run=str(rec)).exit_code == 0
    assert json.loads((out / "run.json").read_text())["serving"] == \
        json.loads((rec / "run.json").read_text())["serving"]



# --------------------------------------------------------------------------
# fix round 3: the code version without git, and a dirty tree
# --------------------------------------------------------------------------

class _Proc:
    def __init__(self, returncode, stdout=""):
        self.returncode, self.stdout = returncode, stdout


def _fake_git(monkeypatch, *, head: str | None, dirty: bool = False,
              toplevel: str | None = None, diff_error: Exception | None = None,
              diff_code: int | None = None):
    """`subprocess.run` as seen by `runner._git_sha`: `head=None` is no git
    checkout at all (git fails)."""
    def run(cmd, *args, **kwargs):
        if head is None:
            raise FileNotFoundError("git")
        if cmd[:3] == ["git", "rev-parse", "--show-toplevel"]:
            return _Proc(0, (toplevel or str(runner.Path(runner.__file__).resolve().parents[2])) + "\n")
        if cmd[:2] == ["git", "rev-parse"]:
            return _Proc(0, head + "\n")
        if cmd[:2] == ["git", "diff"]:
            if diff_error is not None:
                raise diff_error
            return _Proc(diff_code if diff_code is not None else (1 if dirty else 0))
        raise AssertionError(cmd)
    monkeypatch.setattr(runner.subprocess, "run", run)


def test_git_sha_without_git_falls_back_to_the_release_commit(monkeypatch):
    for var in runner.COMMIT_ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    _fake_git(monkeypatch, head=None)
    assert REAL_GIT_SHA() == "unknown"
    monkeypatch.setenv("RELEASE_COMMIT", "b" * 40)
    assert REAL_GIT_SHA() == "b" * 40
    # The released image's runtime name (Dockerfile: ENV ROUTEFORGE_COMMIT) wins.
    monkeypatch.setenv("ROUTEFORGE_COMMIT", "c" * 40)
    assert REAL_GIT_SHA() == "c" * 40
    monkeypatch.setenv("ROUTEFORGE_COMMIT", "  ")
    assert REAL_GIT_SHA() == "b" * 40


def test_git_sha_marks_a_dirty_tree(monkeypatch):
    monkeypatch.setenv("ROUTEFORGE_COMMIT", "c" * 40)   # ignored when git works
    _fake_git(monkeypatch, head="d" * 40)
    assert REAL_GIT_SHA() == "d" * 40
    _fake_git(monkeypatch, head="d" * 40, dirty=True)
    assert REAL_GIT_SHA() == "d" * 40 + "-dirty"


def test_git_sha_ignores_an_enclosing_repository(monkeypatch, tmp_path):
    """R2: a copy unpacked inside another repo must not read that repo's HEAD."""
    for var in runner.COMMIT_ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    _fake_git(monkeypatch, head="e" * 40, toplevel=str(tmp_path))
    assert REAL_GIT_SHA() == "unknown"
    monkeypatch.setenv("ROUTEFORGE_COMMIT", "c" * 40)
    assert REAL_GIT_SHA() == "c" * 40


def test_git_sha_treats_a_failed_dirty_probe_as_dirty(monkeypatch):
    """R3: a probe that times out or errors is not evidence of a clean tree."""
    import subprocess as sp
    for err in (sp.TimeoutExpired("git", 5), OSError("boom")):
        _fake_git(monkeypatch, head="d" * 40, diff_error=err)
        assert REAL_GIT_SHA() == "d" * 40 + "-dirty"
    _fake_git(monkeypatch, head="d" * 40, diff_code=128)
    assert REAL_GIT_SHA() == "d" * 40 + "-dirty"


def test_the_dockerfile_exposes_the_commit_the_fallback_reads():
    from tests.eval.test_runner import REPO_ROOT
    text = (REPO_ROOT / "Dockerfile").read_text()
    assert "ROUTEFORGE_COMMIT=${RELEASE_COMMIT}" in text
    assert "ROUTEFORGE_COMMIT" in runner.COMMIT_ENV_VARS


def test_a_dirty_tree_skips_the_guard_with_a_reason(tmp_path, monkeypatch, no_backend,
                                                    capsys):
    """The same detector swap the guard refuses on a clean tree is skipped,
    not refused, when the code that ran is a dirty tree."""
    monkeypatch.setattr(runner, "_git_sha", lambda: FIXED_SHA + "-dirty")
    suite, eps, rec = _detector_run(tmp_path, monkeypatch)
    _strip_stamp(rec)
    no_backend()
    _swap_detector_off(monkeypatch)
    out = tmp_path / "o"
    assert _run(suite, eps, out, from_run=str(rec)).exit_code == 0
    replay = json.loads((out / "run.json").read_text())["replay"]
    assert replay["choices_checked"] is False
    assert "uncommitted changes" in replay["choices_check_skipped"]
    assert "replay fidelity is unverified" in capsys.readouterr().err
