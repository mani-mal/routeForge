"""Synthetic B121 fixtures (content-free; no lab data).

`python tests/eval/fixtures/b121/build.py` regenerates the committed trial slice in
`trial/`. Tests import `scenario()` and `write()` to build variants in tmp_path.

Every spec x arm attempt has one session (`att-<spec>-<arm>`) with three served calls
whose prompts grow (100k, 150k, 200k tokens). Arm D serves its first call on cheap and
the next two on mid (one switch). Column names follow the INPUT SCHEMA block of
`scripts/b121_analysis.py`.
"""
from __future__ import annotations

import csv
import io
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
BASE = datetime(2027, 1, 10, 8, 0, tzinfo=timezone.utc)
CHEAP, CAPABLE = "qwen38-cheap-b109", "glm-5.3-flash"
# Synthetic live prices, deliberately unlike the lab's (qwen $1/$1, glm $10/$10) so that
# recorded cost and the pinned study prices differ in the fixtures.
PRICE = {CHEAP: (0.2, 0.8), CAPABLE: (1.0, 4.0)}  # USD per 1M input, output
APP = {"A": "b121-a-cheap", "D": "b121-d-switchyard", "B": "b121-b-capable"}
SEED = "12345"
PLAN = "ab" * 32
# DevFoundry's stated column order (devfoundry-export-schema.md, with Update 2's three
# columns after plan_sha256).
COLUMNS = ["spec_id", "kind", "arm", "project", "status", "attempt_ids", "diagnosis_attempt_ids",
           "repair_attempt_ids", "attempt1_id", "attempt_count", "validation_attempt1", "final_state",
           "scripted_check", "started_at", "ended_at", "failure_reason", "failure_category",
           "failure_class", "failure_evidence", "failure_class_platform", "study", "run_label", "seed",
           "plan_sha256", "scripted_check_isolation", "manual_review", "manual_verdict"]

SNAPSHOT = {"settings": {"routing": {"tiers": ["cheap", "mid", "frontier"]}},
            "onboarded": [
                {"slug": CHEAP, "tier": "cheap", "provider": "onprem",
                 "price_input": PRICE[CHEAP][0], "price_output": PRICE[CHEAP][1],
                 "price_cached_input": None},
                {"slug": CAPABLE, "tier": "mid", "provider": "onprem",
                 "price_input": PRICE[CAPABLE][0], "price_output": PRICE[CAPABLE][1],
                 "price_cached_input": None}]}


def spec_id(i: int) -> str:
    return f"S{i:03d}"


def _cost(model: str, p: int, c: int) -> float:
    return round(p * PRICE[model][0] / 1e6 + c * PRICE[model][1] / 1e6, 6)


def scenario(n: int, a_pass: set[int], d_pass: set[int], b_pass: set[int], *,
             trial: int = 10, arm_minutes: int = 5) -> tuple[list[dict], list[dict]]:
    """`(devfoundry_rows, outcome_records)` for specs 0..n-1. The first `trial` specs
    carry the trial label `t1`, the rest the full-run label `r1`."""
    rows, recs = [], []
    passes = {"A": a_pass, "D": d_pass, "B": b_pass}
    rid = 0
    for i in range(n):
        spec_start = BASE + timedelta(minutes=i * 3 * arm_minutes)
        for j, arm in enumerate(("A", "D", "B")):
            start = spec_start + timedelta(minutes=j * arm_minutes)
            end = start + timedelta(minutes=arm_minutes)
            ok = i in passes[arm]
            sess = f"att-{spec_id(i)}-{arm}"
            rows.append({
                "spec_id": spec_id(i), "arm": arm, "project": APP[arm], "status": "done",
                "attempt_ids": sess, "diagnosis_attempt_ids": "", "repair_attempt_ids": "",
                "attempt1_id": sess, "attempt_count": "1",
                "validation_attempt1": "passed" if ok else "failed",
                "scripted_check": "passed" if ok else "failed",
                "failure_class": "none" if ok else "agent",
                "failure_class_platform": "none" if ok else "agent",
                # A pass carries no failure category: the natural export encoding (review C1).
                "failure_category": "" if ok else "validation_failure",
                "failure_reason": "" if ok else "hidden tests failed",
                "failure_evidence": "" if ok else "validation=failed",
                "final_state": "awaiting_review" if ok else "failed",
                "kind": "issue-resolver" if i % 2 == 0 else "ci-repair",
                "started_at": start.isoformat(), "ended_at": end.isoformat(),
                "run_label": "t1" if i < trial else "r1",
                "seed": SEED, "plan_sha256": PLAN, "study": "b121",
                "scripted_check_isolation": "bwrap", "manual_review": "", "manual_verdict": ""})
            for k, prompt in enumerate((100_000, 150_000, 200_000)):
                model = {"A": CHEAP, "B": CAPABLE, "D": CHEAP if k == 0 else CAPABLE}[arm]
                rid += 1
                recs.append({
                    "request_id": f"req-{rid:032x}", "application_id": APP[arm], "session": sess,
                    "ts": (start + timedelta(seconds=30 * (k + 1))).isoformat(),
                    "status": "ok", "chosen": model, "attempts": [model],
                    "eligible": [CHEAP, CAPABLE] if arm == "D" else [model],
                    "rejected": [], "tier_target": "cheap" if model == CHEAP else "mid",
                    "risk_class": "low", "floor_risk_class": "low", "onprem_only": True,
                    "detected_entity_types": ["PERSON"] if k == 1 else [],
                    "cost_usd": _cost(model, prompt, 1000), "latency_ms": 4000.0,
                    "prompt_tokens": prompt, "completion_tokens": 1000,
                    "cached_prompt_tokens": None, "cache_hit": False,
                    "switchyard_role": ("efficient" if model == CHEAP else "capable") if arm == "D" else None,
                    "switchyard_fallback_cause": None, "route_reason": None})
    # Cross-traffic: two opencode calls inside the window, one of them >= 50k tokens. opencode
    # runs on inkling-2-mini (not a study model); §5g counts non-study calls whatever the model.
    for k, p in enumerate((60_000, 2_000)):
        recs.append({"request_id": f"req-x{k:031x}", "application_id": "opencode", "session": None,
                     "ts": (BASE + timedelta(minutes=2 + k)).isoformat(), "status": "ok",
                     "chosen": "inkling-2-mini", "cost_usd": 0.0, "latency_ms": 60000.0,
                     "prompt_tokens": p, "completion_tokens": 10, "onprem_only": True})
    return rows, recs


def write(dirpath: Path, rows: list[dict], recs: list[dict], *, columns: list[str] | None = None
          ) -> dict[str, Path]:
    dirpath.mkdir(parents=True, exist_ok=True)
    cols = columns or COLUMNS
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=cols, extrasaction="ignore", lineterminator="\n")
    w.writeheader()
    for r in rows:
        w.writerow({**r, "attempt_ids": ";".join(r["attempt_ids"]) if isinstance(r["attempt_ids"], list)
                    else r["attempt_ids"]})
    paths = {"devfoundry": dirpath / "devfoundry.csv", "outcomes": dirpath / "outcomes.ndjson",
             "snapshot": dirpath / "snapshot.json"}
    paths["devfoundry"].write_text(buf.getvalue())
    paths["outcomes"].write_text("".join(
        json.dumps({"schema": "routeforge.outcome/v1", "outcome": o, "feedback": []}, sort_keys=True) + "\n"
        for o in recs))
    paths["snapshot"].write_text(json.dumps(SNAPSHOT, indent=1, sort_keys=True) + "\n")
    return paths


# The committed scenarios (40 specs each).
N = 40
SCENARIOS = {
    # A 24/40 (60%); D keeps every A pass and fixes 12 of A's 16 failures: +30 pp.
    "d_win": (set(range(24)), set(range(36)), set(range(32))),
    # A 24/40; D identical but for two discordant specs each way: 0 pp.
    "null": (set(range(24)), (set(range(22)) | {30, 31}), set(range(28))),
    # A 36/40 (90%): outside the 45-75% band.
    "a_saturated": (set(range(36)), set(range(39)), set(range(38))),
}


# The committed trial slice (10 specs, all `t1`): A 6/10 (60%), inside the band;
# D 9/10 and B 8/10 are the sealed values a trial run must never reveal.
TRIAL = ({0, 2, 3, 5, 7, 8}, {0, 1, 2, 3, 4, 5, 6, 7, 8}, {0, 1, 2, 3, 5, 6, 7, 8})


def main() -> None:
    """Write the committed trial slice. The 40-spec SCENARIOS are built in tmp_path by
    the tests (a few hundred KB each, so not committed)."""
    rows, recs = scenario(10, *TRIAL, trial=10)
    write(HERE / "trial", rows, recs)


if __name__ == "__main__":
    main()
