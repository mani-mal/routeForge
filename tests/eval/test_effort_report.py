"""B81 step 2a, Task 8: the treatment-vs-control reasoning-effort report
(`app/eval/effort_report.py`, design §9.2).

Every export here is synthetic: rows built in memory with the
`routing_outcomes` column names the export carries. Hand-computed figures
are asserted exactly; the quality verdicts are asserted on cases far from
the decision boundary, so the bootstrap draw cannot flip them."""
from __future__ import annotations

import ast
import json
import subprocess
import sys
from pathlib import Path

from app.eval.effort_report import (
    QUALITY_METRICS,
    render_effort_report,
    summarize_effort,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
DAY0 = "2026-12-01T00:00:00+00:00"
DAY2 = "2026-12-03T00:00:00+00:00"


def _row(i: int, arm: str | None, *, app="app-a", workload="summarize", chosen="local-a",
         shadow="low", cost=0.001, completion=100, reasoning=10, latency=100.0,
         finish="stop", has_text=True, tool_calls=0, verify_performed=True,
         verify_passed=True, route_reason="length_tier", confidence=None,
         confidence_source=None, ts=DAY0, quality=1.0, status="ok") -> dict:
    return {
        "request_id": f"{arm}-{app}-{workload}-{i}", "application_id": app,
        "workload": workload, "chosen": chosen, "status": status, "ts": ts,
        "cost_usd": cost, "completion_tokens": completion, "reasoning_tokens": reasoning,
        "latency_ms": latency, "finish_reason": finish, "reply_has_text": has_text,
        "reply_tool_calls": tool_calls, "verify_performed": verify_performed,
        "verify_passed": verify_passed, "route_reason": route_reason,
        "answer_confidence": confidence, "answer_confidence_source": confidence_source,
        "reasoning_effort_sent": shadow if arm == "treatment" else None,
        "reasoning_effort_source": "router" if arm == "treatment" else
        ("none" if arm == "control" else None),
        "reasoning_effort_reason": ("workload_table" if arm == "treatment" else
                                    "sample_out" if arm == "control" else None),
        "reasoning_effort_shadow": shadow if arm is not None else None,
        "reasoning_effort_arm": arm,
        "feedback": ([] if quality is None else
                     [{"score_name": "quality", "value": quality, "source": "app",
                       "ts": ts}]),
    }


def _arm(arm: str, n: int, **kw) -> list[dict]:
    return [_row(i, arm, **kw) for i in range(n)]


def _only_group(summary: dict) -> dict:
    assert len(summary["groups"]) == 1
    return summary["groups"][0]


def test_cost_and_latency_per_arm():
    # Treatment: 40 rows at $0.001, latencies 10..400 ms; control: 40 rows at
    # $0.003, latency 500 ms. The last control row sits on day 2, so the
    # window is exactly 2 days.
    treat = [_row(i, "treatment", cost=0.001, completion=100 + i, reasoning=20,
                  latency=10.0 * (i + 1)) for i in range(40)]
    ctrl = [_row(i, "control", cost=0.003, completion=300, reasoning=60, latency=500.0)
            for i in range(40)]
    ctrl[-1]["ts"] = DAY2
    summary = summarize_effort(treat + ctrl, resamples=200)
    group = _only_group(summary)
    assert (group["application_id"], group["workload"]) == ("app-a", "summarize")
    assert "chosen" not in group and "level" not in group
    t, c = group["arms"]["treatment"], group["arms"]["control"]
    assert t["n"] == 40 and c["n"] == 40
    assert t["cost_mean_usd"] == 0.001 and c["cost_mean_usd"] == 0.003
    assert t["completion_tokens_mean"] == sum(100 + i for i in range(40)) / 40
    assert c["completion_tokens_mean"] == 300
    assert t["reasoning_tokens_mean"] == 20 and c["reasoning_tokens_mean"] == 60
    # Nearest rank: p50 = the 20th of 40, p95 = the 38th.
    assert t["latency_p50_ms"] == 200.0 and t["latency_p95_ms"] == 380.0
    assert c["latency_p50_ms"] == 500.0 and c["latency_p95_ms"] == 500.0
    saving = group["saving"]
    assert saving["span_days"] == 2.0
    assert saving["per_request_usd"] == 0.002
    # 80 served requests over 2 days = 1200 a month (30 days) -> 1200 x $0.002.
    assert saving["monthly_requests"] == 1200.0
    assert saving["projected_monthly_usd"] == 2.4
    assert saving["estimate"] is True


def test_quality_verdicts_separate():
    treat = (_arm("treatment", 20, finish="length")
             + [_row(100 + i, "treatment") for i in range(30)])
    ctrl = [_row(i, "control", finish="length" if i == 0 else "stop") for i in range(50)]
    summary = summarize_effort(treat + ctrl, resamples=500)
    group = _only_group(summary)
    quality = group["quality"]
    assert set(quality) == set(QUALITY_METRICS) == {
        "feedback", "verify_passed", "escalation", "length_rate", "empty_reply_rate"}
    for name, fig in quality.items():
        assert fig["verdict"] in ("no_loss_detected", "loss_detected", "insufficient_data")
        # Each metric carries its own counts and its own arm values: nothing
        # is pooled into a combined score.
        assert set(fig["support"]) == {"treatment", "control"}, name
        assert "treatment" in fig and "control" in fig, name
    assert quality["length_rate"]["treatment"] == 0.4
    assert quality["length_rate"]["control"] == 0.02
    assert quality["length_rate"]["verdict"] == "loss_detected"
    for name in ("feedback", "verify_passed", "escalation", "empty_reply_rate"):
        assert quality[name]["verdict"] == "no_loss_detected", name
    assert not any(k in group for k in ("quality_score", "combined", "overall"))
    assert group["holm"]["family"] == 5


def test_insufficient_below_minimum():
    rows = _arm("treatment", 10) + _arm("control", 10)
    summary = summarize_effort(rows, resamples=200)
    group = _only_group(summary)
    assert group["sufficient"] is False
    for fig in group["quality"].values():
        assert fig["verdict"] == "insufficient_data"
        assert fig["support"] == {"treatment": 10, "control": 10}
    report = render_effort_report(summary)
    assert "insufficient_data" in report
    assert "treatment n = 10" in report and "control n = 10" in report
    assert "need 30 per arm" in report
    assert summary["warnings"], "too few rows per arm must be warned about"


def _verdict_table_follows(lines: list[str], i: int) -> bool:
    """True when the first non-blank content after line `i` is the verdict
    table, with exactly one row per quality metric in order."""
    j = i + 1
    while j < len(lines) and not lines[j].strip():
        j += 1
    if not lines[j].startswith("| metric |") or not lines[j + 1].startswith("|---"):
        return False
    rows = []
    for line in lines[j + 2:]:
        if not line.startswith("|"):
            break
        rows.append(line.split("|")[1].strip())
    return rows == list(QUALITY_METRICS)


def test_saving_never_printed_alone():
    good = _arm("treatment", 40, cost=0.001) + _arm("control", 40, cost=0.002)
    good[-1]["ts"] = DAY2
    small = (_arm("treatment", 5, workload="classify", cost=0.001)
             + _arm("control", 5, workload="classify", cost=0.002))
    report = render_effort_report(summarize_effort(good + small, resamples=200))
    lines = report.splitlines()
    saving_lines = [i for i, line in enumerate(lines) if "Projected monthly saving" in line]
    assert len(saving_lines) == 1     # the small group's saving is withheld
    assert _verdict_table_follows(lines, saving_lines[0])
    assert "Saving withheld" in report
    # Every "$" saving figure sits on a saving line that the verdicts follow.
    dollar_savings = [i for i, line in enumerate(lines)
                      if "saving" in line.lower() and "$" in line]
    assert dollar_savings == saving_lines


def test_answer_confidence_logprob_only():
    treat = (_arm("treatment", 30, confidence=0.4, confidence_source="logprob")
             + [_row(100 + i, "treatment", confidence=1.0, confidence_source="default")
                for i in range(10)])
    ctrl = _arm("control", 30, confidence=0.6, confidence_source="logprob")
    summary = summarize_effort(treat + ctrl, resamples=200)
    conf = _only_group(summary)["answer_confidence"]
    assert conf["treatment"]["n"] == 30 and conf["treatment"]["mean"] == 0.4
    assert conf["control"]["n"] == 30 and conf["control"]["mean"] == 0.6
    assert conf["excluded_not_logprob"] == {"treatment": 10, "control": 0}
    assert conf["descriptive"] is True
    assert "answer_confidence" not in _only_group(summary)["quality"]
    report = render_effort_report(summary)
    assert "descriptive" in report.lower()


def test_pre_2a_rows_excluded_and_counted():
    rows = (_arm("treatment", 30) + _arm("control", 30)
            + [_row(i, None) for i in range(7)])
    summary = summarize_effort(rows, resamples=100)
    assert summary["n_records"] == 67
    assert summary["excluded"] == {"no_arm": 7}
    assert summary["n_armed"] == 60
    assert "7 row(s) with no reasoning_effort_arm" in render_effort_report(summary)


def test_escalated_treatment_rows_stay_in_their_group():
    # 15 treatment rows escalated to another model. They stay in the
    # (app, workload) group; the served model is only a descriptive outcome.
    treat = (_arm("treatment", 35)
             + [_row(100 + i, "treatment", chosen="local-b", route_reason="escalation")
                for i in range(15)])
    ctrl = _arm("control", 50)
    summary = summarize_effort(treat + ctrl, resamples=500)
    group = _only_group(summary)
    assert group["arms"]["treatment"]["n"] == 50
    esc = group["quality"]["escalation"]
    assert esc["support"] == {"treatment": 50, "control": 50}
    assert esc["treatment"] == 0.3 and esc["control"] == 0.0
    out = group["outcomes"]
    assert out["label"] == "outcome, not a stratum" and out["descriptive"] is True
    assert out["by_served_model"]["local-b"]["treatment"]["n"] == 15
    assert out["by_served_model"]["local-b"]["control"]["n"] == 0
    assert "verdict" not in json.dumps(out)
    assert "outcome, not a stratum" in render_effort_report(summary)


def test_loss_the_served_model_key_would_hide_is_detected():
    # Under a key with the served model in it, the escalated rows would form
    # a treatment-only group (insufficient) and the rest would show no
    # escalation at all: the loss would vanish. Grouped pre-treatment, it is
    # detected.
    treat = (_arm("treatment", 35)
             + [_row(100 + i, "treatment", chosen="local-b", route_reason="escalation")
                for i in range(15)])
    ctrl = _arm("control", 50)
    group = _only_group(summarize_effort(treat + ctrl, resamples=500))
    assert group["quality"]["escalation"]["verdict"] == "loss_detected"
    stayers = [r for r in treat if r["chosen"] == "local-a"]
    old_key_view = _only_group(summarize_effort(stayers + ctrl, resamples=500))
    assert old_key_view["quality"]["escalation"]["verdict"] == "no_loss_detected"


def test_lower_is_worse_metric_detects_a_loss():
    treat = _arm("treatment", 40, quality=0.2)
    ctrl = _arm("control", 40, quality=1.0)
    q = _only_group(summarize_effort(treat + ctrl, resamples=500))["quality"]
    assert q["feedback"]["lower_is_worse"] is True
    assert q["feedback"]["worsening"] == 0.8
    assert q["feedback"]["verdict"] == "loss_detected"
    assert q["verify_passed"]["verdict"] == "no_loss_detected"


def test_low_support_metric_is_insufficient_others_judged():
    treat = ([_row(i, "treatment") for i in range(10)]
             + [_row(100 + i, "treatment", verify_performed=False) for i in range(30)])
    ctrl = ([_row(i, "control") for i in range(10)]
            + [_row(100 + i, "control", verify_performed=False) for i in range(30)])
    group = _only_group(summarize_effort(treat + ctrl, resamples=200))
    assert group["sufficient"] is True
    q = group["quality"]
    assert q["verify_passed"]["verdict"] == "insufficient_data"
    assert q["verify_passed"]["support"] == {"treatment": 10, "control": 10}
    for name in ("feedback", "escalation", "length_rate", "empty_reply_rate"):
        assert q[name]["verdict"] == "no_loss_detected", name
    assert group["holm"]["family"] == 4


def test_metric_without_a_range_still_counts_in_holm_m(monkeypatch):
    import app.eval.effort_report as er
    seen = {}
    real = er.holm_regressions

    def spy(samples, tolerances, *, interval):
        seen.update(samples)
        return real(samples, tolerances, interval=interval)

    monkeypatch.setattr(er, "holm_regressions", spy)
    # Only 2 of 40 rows per arm ran verification, so with min_per_arm=2 the
    # metric is judged, but some resample draws neither: no range.
    treat = ([_row(i, "treatment") for i in range(2)]
             + [_row(100 + i, "treatment", verify_performed=False) for i in range(38)])
    ctrl = ([_row(i, "control") for i in range(2)]
            + [_row(100 + i, "control", verify_performed=False) for i in range(38)])
    group = _only_group(summarize_effort(treat + ctrl, min_per_arm=2, resamples=200))
    assert len(seen) == 5
    assert seen[("app-a|summarize", "verify_passed")] is None
    assert group["holm"]["family"] == 5
    assert group["quality"]["verify_passed"]["verdict"] == "insufficient_data"


def test_projection_uses_each_groups_own_span():
    a = _arm("treatment", 30, workload="a") + _arm("control", 30, workload="a")
    a[-1]["ts"] = DAY2                                   # group a: 2 days
    b = ([_row(i, "treatment", workload="b", ts=DAY2) for i in range(30)]
         + [_row(i, "control", workload="b", ts=DAY2) for i in range(30)])
    b[-1]["ts"] = "2026-12-07T00:00:00+00:00"            # group b: starts day 2, 4 days
    b[0]["status"] = "backend_failed"                    # not served: not volume
    groups = {g["workload"]: g for g in summarize_effort(a + b, resamples=100)["groups"]}
    assert groups["a"]["saving"]["span_days"] == 2.0
    assert groups["a"]["saving"]["monthly_requests"] == 60 / 2 * 30
    assert groups["b"]["saving"]["span_days"] == 4.0
    assert groups["b"]["saving"]["served_requests"] == 59
    assert groups["b"]["saving"]["monthly_requests"] == 59 / 4 * 30


def test_projection_withheld_on_a_short_span():
    rows = _arm("treatment", 30) + _arm("control", 30)
    rows[-1]["ts"] = "2026-12-01T06:00:00+00:00"          # a quarter of a day
    saving = _only_group(summarize_effort(rows, resamples=100))["saving"]
    assert saving["projected_monthly_usd"] is None and saving["monthly_requests"] is None
    assert "under 1 day" in saving["projection_withheld"]
    same = _only_group(summarize_effort(_arm("treatment", 30) + _arm("control", 30),
                                        resamples=100))["saving"]
    assert same["projection_withheld"] is not None    # one timestamp: span 0
    nots = _arm("treatment", 30, ts=None) + _arm("control", 30, ts=None)
    none = _only_group(summarize_effort(nots, resamples=100))["saving"]
    assert "fewer than 2 timestamps" in none["projection_withheld"]
    report = render_effort_report(summarize_effort(rows, resamples=100))
    assert "projection withheld" in report


def test_verdict_line_states_the_holm_family_and_group_count():
    rows = (_arm("treatment", 30) + _arm("control", 30)
            + _arm("treatment", 30, workload="b") + _arm("control", 30, workload="b"))
    report = render_effort_report(summarize_effort(rows, resamples=100))
    assert ("The Holm family is the 5 quality metrics within one group, with no "
            "correction across the 2 group(s).") in report


def test_arms_are_never_compared_across_groups():
    rows = (_arm("treatment", 30, workload="a") + _arm("control", 30, workload="b"))
    summary = summarize_effort(rows, resamples=100)
    assert len(summary["groups"]) == 2
    for group in summary["groups"]:
        assert group["sufficient"] is False
        assert group["saving"] is None


def test_deterministic():
    rows = _arm("treatment", 35, finish="length") + _arm("control", 35)
    a = summarize_effort(rows, resamples=300, seed=7)
    b = summarize_effort(list(reversed(rows)), resamples=300, seed=7)
    assert json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)


def test_report_module_imports_no_serving_module():
    src = (REPO_ROOT / "app" / "eval" / "effort_report.py").read_text(encoding="utf-8")
    banned = ("app.api", "app.pipeline", "app.gateway", "app.apps", "app.routing",
              "app.policy", "app.obs")
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.ImportFrom) and node.module:
            assert not node.module.startswith(banned), node.module
        elif isinstance(node, ast.Import):
            for a in node.names:
                assert not a.name.startswith(banned), a.name


def test_cli_writes_summary_and_report(tmp_path):
    rows = _arm("treatment", 30) + _arm("control", 30)
    export = tmp_path / "export.ndjson"
    with export.open("w", encoding="utf-8") as f:
        for r in rows:
            fb = r.pop("feedback")
            f.write(json.dumps({"schema": "routeforge.outcome/v1", "outcome": r,
                                "feedback": fb}) + "\n")
    out = tmp_path / "out"
    proc = subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts" / "effort_report.py"),
         "--export", str(export), "--out", str(out), "--resamples", "100"],
        capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, proc.stderr
    summary = json.loads((out / "summary.json").read_text())
    assert summary["n_armed"] == 60
    assert (out / "report.md").read_text().startswith("> ")
    bad = subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts" / "effort_report.py"),
         "--export", str(tmp_path / "missing.ndjson"), "--out", str(out)],
        capture_output=True, text=True, timeout=60)
    assert bad.returncode == 1
