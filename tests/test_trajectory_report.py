"""B72 step 4: task-level reporting per trajectory (app/apps/trajectory_report.py).

A trajectory is the outcome rows of one application sharing one
`trajectory_key`. The summary is content-free: ids, counts, money, enums,
timestamps -- never text."""
from __future__ import annotations

import datetime as dt

import pytest

from app.apps.trajectory_report import is_valid_key, trajectory_summary
from app.policy.trajectory import ANONYMOUS_KEY

T0 = dt.datetime(2026, 12, 1, tzinfo=dt.timezone.utc)
KEY = "a" * 32


def _row(rid, sec, **kw):
    base = dict(request_id=rid, ts=T0 + dt.timedelta(seconds=sec), status="ok",
                cache_hit=False, chosen="onprem/small", tier_target="cheap",
                cost_usd=0.01, guard_cost_usd=None, latency_ms=100.0,
                prompt_tokens=1000, completion_tokens=10, cached_prompt_tokens=None,
                onprem_only=False, placement_raised_to=None, placement_raised_by=None,
                inherited_entity_types=None, eligible=["onprem/small", "cloud/big"],
                attempts=["onprem/small"])
    base.update(kw)
    return base


def test_empty_rows_give_zero_summary():
    s = trajectory_summary(KEY, [])
    assert s["calls"] == 0 and s["first_seen"] is None and s["model_switches"] == 0
    assert s["cached_prompt_tokens"] is None


def test_totals_times_and_statuses():
    rows = [_row("r1", 0, latency_ms=100.0, cost_usd=0.01),
            _row("r2", 30, latency_ms=300.0, cost_usd=0.02, guard_cost_usd=0.001),
            _row("r3", 60, status="no_eligible", chosen=None, cost_usd=0.0,
                 latency_ms=5.0, prompt_tokens=0, completion_tokens=0)]
    s = trajectory_summary(KEY, rows)
    assert s["trajectory_key"] == KEY and s["anonymous"] is False
    assert s["calls"] == 3 and s["served"] == 2
    assert s["by_status"] == {"ok": 2, "no_eligible": 1}
    assert s["cost_usd"] == pytest.approx(0.03)
    assert s["guard_cost_usd"] == pytest.approx(0.001)
    assert s["latency_ms_total"] == pytest.approx(405.0)
    assert s["latency_ms_max"] == pytest.approx(300.0)
    assert s["latency_ms_mean"] == pytest.approx(135.0)
    assert s["first_seen"] == T0.isoformat()
    assert s["last_seen"] == (T0 + dt.timedelta(seconds=60)).isoformat()
    assert s["duration_s"] == pytest.approx(60.0)
    assert s["prompt_tokens"] == 2000 and s["completion_tokens"] == 20


def test_order_of_input_rows_does_not_matter():
    rows = [_row("r1", 0), _row("r2", 10, chosen="cloud/big"), _row("r3", 20)]
    assert trajectory_summary(KEY, rows) == trajectory_summary(KEY, list(reversed(rows)))


def test_switches_are_classified_policy_failover_score():
    rows = [
        _row("r1", 0, chosen="cloud/big"),
        # previous endpoint not eligible any more: placement moved it
        _row("r2", 10, chosen="onprem/small", eligible=["onprem/small"], onprem_only=True),
        # previous endpoint eligible, but it failed on this call
        _row("r3", 20, chosen="onprem/mid", eligible=["onprem/small", "onprem/mid"],
             attempts=["onprem/small", "onprem/mid"]),
        # same endpoint: no switch
        _row("r4", 30, chosen="onprem/mid", eligible=["onprem/mid", "cloud/big"]),
        # previous eligible, not failed: the score chose another
        _row("r5", 40, chosen="cloud/big", eligible=["onprem/mid", "cloud/big"]),
    ]
    s = trajectory_summary(KEY, rows)
    assert s["model_switches"] == 3
    assert [(w["from"], w["to"], w["cause"]) for w in s["switches"]] == [
        ("cloud/big", "onprem/small", "policy"),
        ("onprem/small", "onprem/mid", "failover"),
        ("onprem/mid", "cloud/big", "score")]
    assert s["switches_by_cause"] == {"policy": 1, "failover": 1, "score": 1}
    assert {m["model"]: m["calls"] for m in s["models"]} == {
        "cloud/big": 2, "onprem/small": 1, "onprem/mid": 2}


def test_failed_and_cache_hit_rows_are_not_in_the_switch_sequence():
    rows = [_row("r1", 0, chosen="a"),
            _row("r2", 10, status="backend_failed", chosen=None),
            _row("r3", 20, cache_hit=True, chosen=None, cost_usd=0.0),
            _row("r4", 30, chosen="a")]
    s = trajectory_summary(KEY, rows)
    assert s["model_switches"] == 0 and s["semantic_cache_hits"] == 1


def test_resent_estimate_and_cached_tokens():
    rows = [_row("r1", 0, prompt_tokens=1000),
            _row("r2", 10, prompt_tokens=1500, cached_prompt_tokens=900),
            _row("r3", 20, prompt_tokens=1200, cached_prompt_tokens=0)]
    s = trajectory_summary(KEY, rows)
    # min(1000,1500) + min(1500,1200)
    assert s["resent_prompt_tokens_estimate"] == 2200
    assert s["cached_prompt_tokens"] == 900 and s["cache_reported_calls"] == 2
    # B82 reading: only calls that report cached counts: (1000-900) + (1200-0)
    assert s["uncached_resent_tokens"] == 1300


def test_cached_tokens_null_when_never_reported():
    s = trajectory_summary(KEY, [_row("r1", 0), _row("r2", 1)])
    assert s["cached_prompt_tokens"] is None and s["cache_reported_calls"] == 0
    assert s["uncached_resent_tokens"] is None


def test_placement_tightenings_and_inherited_types():
    rows = [_row("r1", 0),
            _row("r2", 10, onprem_only=True, placement_raised_to="onprem_only",
                 placement_raised_by=["US_SSN"]),
            _row("r3", 20, onprem_only=True, inherited_entity_types=["US_SSN"]),
            _row("r4", 30, onprem_only=True, inherited_entity_types=["US_SSN", "EMAIL_ADDRESS"])]
    s = trajectory_summary(KEY, rows)
    assert s["onprem_only_calls"] == 3
    assert s["placement_raised_calls"] == 1
    assert s["placement_tightenings"] == [{
        "request_id": "r2", "ts": (T0 + dt.timedelta(seconds=10)).isoformat(),
        "raised_to": "onprem_only", "raised_by": ["US_SSN"]}]
    assert s["inherited_calls"] == 2
    assert s["inherited_entity_types"] == ["EMAIL_ADDRESS", "US_SSN"]


def test_anonymous_key_is_flagged():
    assert trajectory_summary(ANONYMOUS_KEY, [_row("r1", 0)])["anonymous"] is True


def test_naive_timestamps_are_treated_as_utc():
    s = trajectory_summary(KEY, [_row("r1", 0, ts=T0.replace(tzinfo=None))])
    assert s["first_seen"] == T0.isoformat()


def test_summary_is_content_free():
    """Only the documented keys; every leaf is a number, bool, None, or a
    short enum/id/timestamp string."""
    s = trajectory_summary(KEY, [_row("r1", 0), _row("r2", 5, chosen="cloud/big",
                                                     placement_raised_to="onprem_only",
                                                     placement_raised_by=["US_SSN"])])

    def leaves(v):
        if isinstance(v, dict):
            for x in v.values():
                yield from leaves(x)
        elif isinstance(v, list):
            for x in v:
                yield from leaves(x)
        else:
            yield v
    for leaf in leaves(s):
        assert leaf is None or isinstance(leaf, (int, float, bool)) or (
            isinstance(leaf, str) and len(leaf) <= 100)


@pytest.mark.parametrize("key,ok", [
    (KEY, True), (ANONYMOUS_KEY, True), ("0123456789abcdef" * 2, True),
    ("A" * 32, False), ("a" * 31, False), ("a" * 33, False), ("task-42", False), ("", False),
])
def test_is_valid_key(key, ok):
    assert is_valid_key(key) is ok
