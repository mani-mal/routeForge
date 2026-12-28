"""B72 step 6 (offline): the switch-cost replay (`app/eval/switch_cost.py`).

Replay only. These tests pin the arithmetic and the invariants of the two
strategies over recorded eligible sets; nothing here touches live routing.
"""
from __future__ import annotations

import copy

import pytest

from app.eval.switch_cost import (
    DEFAULT_SWITCH_LAMBDA, group_sequences, pickable, prefix_for, price_book,
    replay_sequence, switch_cost_report, switch_price,
)
from tests.eval.sim_fixtures import make_snapshot, onboarded_row

KA, KB = "a" * 32, "b" * 32
W = {"quality": 1.0, "cost": 0.6, "latency": 0.3, "availability": 0.2}


def _snap():
    return make_snapshot(onboarded=[
        onboarded_row("ep-a", "cheap", price_input=1.0, price_cached_input=0.1),
        onboarded_row("ep-b", "cheap", price_input=0.95, price_cached_input=0.095),
        onboarded_row("ep-nc", "cheap", price_input=0.9),          # no cached price
        onboarded_row("ep-mid", "mid", price_input=2.0, price_cached_input=0.2),
        onboarded_row("ep-low", "cheap", price_input=0.1, price_cached_input=0.01)])


def _row(rid, ts, prompt, scores, *, chosen=None, tier="cheap", **over):
    cands = sorted(({"name": n, "score": s,
                     "cost": {"est_usd": prompt / 1e6, "norm": 1.0, "cached": "priced"}}
                    for n, s in scores.items()),
                   key=lambda c: (-c["score"], c["name"]))
    chosen = chosen or cands[0]["name"]
    row = {"request_id": rid, "application_id": "app", "status": "ok",
           "ts": f"2026-12-27T10:00:{ts:02d}+00:00", "prompt_tokens": prompt,
           "completion_tokens": 10, "cache_hit": False, "chosen": chosen,
           "attempts": [chosen], "eligible": list(scores), "tier_target": tier,
           "rejected": [{"name": c["name"], "code": None} for c in cands[1:]],
           "scoring": {"weights": W, "candidates": cands},
           "route_reason": "length_tier", "trajectory_key": KA, "session": None,
           "cached_prompt_tokens": None, "backend_errors": None}
    row.update(over)
    return row


def _alternating(n=4, start=10000):
    """Per-call top alternates ep-a, ep-b with a small margin."""
    rows = []
    for i in range(n):
        top = "ep-a" if i % 2 == 0 else "ep-b"
        other = "ep-b" if top == "ep-a" else "ep-a"
        rows.append(_row(f"r{i}", i, start + 2000 * i, {top: 0.52, other: 0.50}))
    return rows


# ---------------------------------------------------------------- grouping

def test_groups_by_trajectory_key_else_session_ordered_by_ts():
    rows = [_row("t2", 5, 200, {"ep-a": 1}, trajectory_key=KA),
            _row("t1", 1, 100, {"ep-a": 1}, trajectory_key=KA),
            _row("s1", 2, 100, {"ep-a": 1}, trajectory_key=None, session="sess"),
            _row("s2", 3, 100, {"ep-a": 1}, trajectory_key=None, session="sess"),
            _row("o1", 4, 100, {"ep-a": 1}, trajectory_key=KB, application_id="other"),
            _row("n1", 4, 100, {"ep-a": 1}, trajectory_key=None, session=None)]
    seqs, counts = group_sequences(rows)
    got = sorted([r["request_id"] for r in s["calls"]] for s in seqs)
    assert got == [["o1"], ["s1", "s2"], ["t1", "t2"]]
    assert counts["no_sequence_key"] == 1


def test_same_key_in_two_applications_is_two_sequences():
    rows = [_row("a1", 1, 100, {"ep-a": 1}), _row("b1", 2, 100, {"ep-a": 1},
                                                    application_id="other")]
    seqs, _ = group_sequences(rows)
    assert len(seqs) == 2


def test_only_served_model_calls_are_in_the_sequence():
    rows = [_row("ok", 1, 100, {"ep-a": 1}),
            _row("hit", 2, 100, {"ep-a": 1}, cache_hit=True),
            _row("fail", 3, 100, {"ep-a": 1}, status="backend_failed")]
    seqs, counts = group_sequences(rows)
    assert [r["request_id"] for r in seqs[0]["calls"]] == ["ok"]
    assert counts["not_a_model_call"] == 2


def test_anonymous_key_is_counted_and_not_evaluated():
    rows = [_row("x1", 1, 100, {"ep-a": 1}, trajectory_key="-"),
            _row("x2", 2, 100, {"ep-a": 1}, trajectory_key="-")]
    seqs, counts = group_sequences(rows)
    assert seqs == [] and counts["anonymous_key"] == 2


def test_since_excludes_and_counts():
    rows = _alternating(3)
    seqs, counts = group_sequences(rows, since=_iso_dt("2026-12-27T10:00:01+00:00"))
    assert [r["request_id"] for r in seqs[0]["calls"]] == ["r1", "r2"]
    assert counts["before_since"] == 1


def _iso_dt(s):
    import datetime as dt
    return dt.datetime.fromisoformat(s)


# ---------------------------------------------------------------- prefix

def test_prefix_measured_when_stayed_and_reported():
    prev = _row("p", 1, 10000, {"ep-a": 1})
    cur = _row("c", 2, 12000, {"ep-a": 1}, cached_prompt_tokens=9000)
    assert prefix_for(prev, cur) == (9000, "measured")


def test_measured_prefix_is_clamped_to_previous_prompt():
    prev = _row("p", 1, 10000, {"ep-a": 1})
    cur = _row("c", 2, 12000, {"ep-a": 1}, cached_prompt_tokens=11000)
    assert prefix_for(prev, cur) == (10000, "measured")


def test_prefix_from_growth_when_no_report_or_switched():
    prev = _row("p", 1, 10000, {"ep-a": 1})
    cur = _row("c", 2, 12000, {"ep-b": 1})
    assert prefix_for(prev, cur) == (10000, "estimated_from_growth")
    # A cache report from a DIFFERENT endpoint does not measure the prefix.
    cur2 = _row("c", 2, 12000, {"ep-b": 1}, cached_prompt_tokens=0)
    assert prefix_for(prev, cur2) == (10000, "estimated_from_growth")


def test_prefix_unknown_when_prompt_shrank():
    prev = _row("p", 1, 10000, {"ep-a": 1})
    cur = _row("c", 2, 4000, {"ep-a": 1})
    assert prefix_for(prev, cur) == (None, "unknown")


# ---------------------------------------------------------------- price

def test_switch_price_is_uncached_minus_cached_on_new_endpoint():
    book = price_book(_snap())
    usd, flag = switch_price(10000, "ep-a", book)
    assert usd == pytest.approx(10000 * (1.0 - 0.1) / 1e6) and flag is None


def test_no_cached_price_is_zero_discount_and_flagged():
    book = price_book(_snap())
    assert switch_price(10000, "ep-nc", book) == (0.0, "no_cached_price")


def test_unknown_prefix_or_endpoint_is_not_priced():
    book = price_book(_snap())
    assert switch_price(None, "ep-a", book) == (0.0, "unknown_prefix")
    assert switch_price(1000, "nope", book) == (0.0, "unpriced_endpoint")


def test_cloud_prices_come_from_pricing_models():
    book = price_book(_snap())
    assert book["bedrock-frontier"]["cached_input"] == 0.3
    assert book["bedrock-frontier"]["tier"] == "frontier"


# ---------------------------------------------------------------- strategies

def test_per_call_alternates_and_switch_aware_stays():
    rep = replay_sequence(_alternating(4), price_book(_snap()), lam=DEFAULT_SWITCH_LAMBDA,
                          tiers=["cheap", "mid", "frontier"])
    assert rep["a"]["picks"] == ["ep-a", "ep-b", "ep-a", "ep-b"]
    assert rep["a"]["switches"] == 3
    assert rep["b"]["picks"] == ["ep-a"] * 4
    assert rep["b"]["switches"] == 0
    assert rep["a"]["switch_cost_usd"] > 0 and rep["b"]["switch_cost_usd"] == 0
    assert rep["changed"] == ["r1", "r3"]


def test_lambda_zero_is_per_call():
    rep = replay_sequence(_alternating(4), price_book(_snap()), lam=0.0,
                          tiers=["cheap", "mid", "frontier"])
    assert rep["a"]["picks"] == rep["b"]["picks"] and rep["changed"] == []


def test_switch_aware_only_reorders_inside_recorded_eligible():
    rows = _alternating(6)
    for lam in (0.0, 0.5, 1.0, 10.0, 1e6):
        rep = replay_sequence(copy.deepcopy(rows), price_book(_snap()), lam=lam,
                              tiers=["cheap", "mid", "frontier"])
        for row, pick in zip(rows, rep["b"]["picks"]):
            assert pick in row["eligible"]


def test_one_eligible_candidate_is_never_changed():
    rows = _alternating(3)
    rows[1] = _row("r1", 1, 12000, {"ep-b": 0.5}, chosen="ep-b")
    rep = replay_sequence(rows, price_book(_snap()), lam=1e6,
                          tiers=["cheap", "mid", "frontier"])
    assert rep["b"]["picks"][1] == "ep-b" and rep["a"]["picks"][1] == "ep-b"
    assert "r1" not in rep["changed"]


def test_never_picks_a_rejected_candidate():
    rows = _alternating(2)
    # The previous endpoint ep-a is in eligible but the row rejects it with a code.
    rows[1]["rejected"] = [{"name": "ep-a", "code": "circuit_open"}]
    rep = replay_sequence(rows, price_book(_snap()), lam=1e6,
                          tiers=["cheap", "mid", "frontier"])
    assert rep["b"]["picks"][1] == "ep-b"


def test_never_picks_a_candidate_that_failed_on_the_call():
    rows = _alternating(2)
    rows[1]["backend_errors"] = [{"model": "ep-a", "type": "Timeout", "kind": "timeout"}]
    rep = replay_sequence(rows, price_book(_snap()), lam=1e6,
                          tiers=["cheap", "mid", "frontier"])
    assert rep["b"]["picks"][1] == "ep-b"
    # A failover row without backend_errors: non-served attempts failed.
    rows = _alternating(2)
    rows[1].update(route_reason="failover", attempts=["ep-a", "ep-b"], chosen="ep-b",
                   backend_errors=None)
    rep = replay_sequence(rows, price_book(_snap()), lam=1e6,
                          tiers=["cheap", "mid", "frontier"])
    assert rep["b"]["picks"][1] == "ep-b"


def test_never_picks_below_the_recorded_floor():
    """Rule 8: a candidate whose tier is below the recorded floor is not
    pickable, even when it is in the recorded eligible set."""
    rows = [_row("r0", 0, 10000, {"ep-low": 0.6, "ep-mid": 0.5}, tier="mid",
                 chosen="ep-mid"),
            _row("r1", 1, 12000, {"ep-mid": 0.6, "ep-low": 0.5}, tier="mid")]
    rep = replay_sequence(rows, price_book(_snap()), lam=1e6,
                          tiers=["cheap", "mid", "frontier"])
    assert rep["a"]["picks"] == ["ep-mid", "ep-mid"]
    assert rep["b"]["picks"] == ["ep-mid", "ep-mid"]


def test_tier_downgrade_sets_the_floor():
    rows = [_row("r0", 0, 10000, {"ep-a": 0.6, "ep-b": 0.5}, tier="mid")]
    rows[0]["scoring"]["tier_downgrade"] = {"from": "mid", "to": "cheap",
                                            "cause": "circuit_open"}
    c, reason = pickable(rows[0], price_book(_snap()), ["cheap", "mid", "frontier"])
    assert reason is None and {x["name"] for x in c} == {"ep-a", "ep-b"}


def test_unknown_tier_is_not_pickable():
    row = _row("r0", 0, 10000, {"ghost": 0.9, "ep-a": 0.5}, chosen="ep-a")
    c, _ = pickable(row, price_book(_snap()), ["cheap", "mid", "frontier"])
    assert [x["name"] for x in c] == ["ep-a"]


@pytest.mark.parametrize("over,reason", [
    ({"scoring": None}, "no_scoring"),
    ({"tier_target": None}, "no_floor"),
    ({"route_reason": "escalation"}, "escalation"),
])
def test_unreplayable_calls_keep_the_recorded_choice(over, reason):
    rows = _alternating(2)
    rows[1].update(over)
    rep = replay_sequence(rows, price_book(_snap()), lam=1e6,
                          tiers=["cheap", "mid", "frontier"])
    assert rep["a"]["picks"][1] == rows[1]["chosen"] == rep["b"]["picks"][1]
    assert rep["fixed"][reason] == 1


# ---------------------------------------------------------------- report

def test_report_is_content_free_and_counts_sources():
    rows = _alternating(4)
    rows += [_row("s0", 30, 100, {"ep-a": 0.5, "ep-b": 0.4}, trajectory_key=None,
                  session="secret-session-label"),
             _row("s1", 31, 120, {"ep-a": 0.5, "ep-b": 0.4}, trajectory_key=None,
                  session="secret-session-label", cached_prompt_tokens=90)]
    doc = switch_cost_report(rows, _snap(), lam=1.0, inputs={})
    assert doc["evaluable"] is True
    assert doc["sequences"]["evaluated"] == 2
    assert doc["pair_sources"] == {"measured": 1, "estimated_from_growth": 3, "unknown": 0}
    assert doc["strategies"]["per_call"]["switches"] == 3
    assert doc["strategies"]["switch_aware"]["switches"] == 0
    assert doc["decisions_changed"]["count"] == 2
    text = repr(doc)
    assert "secret-session-label" not in text and KA not in text


def test_not_evaluable_reasons():
    rows = [_row("n1", 1, 100, {"ep-a": 1}, trajectory_key=None),
            _row("t1", 2, 100, {"ep-a": 1}), _row("t2", 3, 120, {"ep-a": 1})]
    doc = switch_cost_report(rows, _snap(), lam=1.0, inputs={})
    assert doc["evaluable"] is False
    r = doc["not_evaluable_reasons"]
    assert r["no_sequence_key"] == 1
    assert r["one_eligible_candidate"] == 3
    assert r["no_cache_report"] == 3


def test_negative_lambda_is_refused():
    with pytest.raises(ValueError):
        switch_cost_report([], _snap(), lam=-1.0, inputs={})


# ---------------------------------------------------------------- fix round 1 (review I1, M1-M5)

TIERS = ["cheap", "mid", "frontier"]


def test_escalated_then_failed_over_never_picks_below_the_escalated_tier():
    """Review I1: the first hop served cheap ep-b with low confidence, the
    request escalated to mid, mid endpoint X timed out and ep-mid served. The
    row is labelled `failover` and its eligible/scoring/tier_target describe
    the FIRST (cheap) decision. Neither strategy may pick a cheap endpoint."""
    rows = _alternating(2)
    rows[1].update(route_reason="failover", attempts=["ep-b", "X", "ep-mid"],
                   chosen="ep-mid",
                   backend_errors=[{"model": "X", "type": "Timeout", "kind": "timeout"}])
    for lam in (0.0, 1.0, 1e6):
        rep = replay_sequence(copy.deepcopy(rows), price_book(_snap()), lam=lam, tiers=TIERS)
        assert rep["a"]["picks"][1] == "ep-mid" == rep["b"]["picks"][1]
        assert rep["fixed"]["escalation"] == 1


def test_served_model_above_the_recorded_floor_is_held():
    """An escalation that left no extra attempt (e.g. a re-select to the same
    name is impossible, but the served tier still differs): the served tier is
    not the recorded floor tier, so the floor is uncertain -- held."""
    rows = _alternating(2)
    rows[1].update(chosen="ep-mid", attempts=["ep-mid"])
    rows[1]["scoring"]["candidates"].append(
        {"name": "ep-mid", "score": 0.1, "cost": {"est_usd": 0.1}})
    rep = replay_sequence(rows, price_book(_snap()), lam=1e6, tiers=TIERS)
    assert rep["b"]["picks"][1] == "ep-mid" and rep["fixed"]["floor_uncertain"] == 1


@pytest.mark.parametrize("mutate", [
    # Served model not in the scored set (it came from a later decision).
    lambda r: r.update(chosen="ep-nc", attempts=["ep-nc"]),
    # Served model's tier unknown to the snapshot.
    lambda r: (r.update(chosen="ghost", attempts=["ghost"]),
               r["scoring"]["candidates"].append({"name": "ghost", "score": 0.0})),
    # A pre-B117 failover row: failed hops and escalation hops look alike.
    lambda r: r.update(route_reason="failover", attempts=["ep-a", "ep-b"],
                       chosen="ep-b", backend_errors=None),
    # Budget fallback: served below tier_target with no recorded downgrade.
    lambda r: r.update(tier_target="mid"),
])
def test_ambiguous_floor_is_held_not_replayed(mutate):
    rows = _alternating(2)
    mutate(rows[1])
    rep = replay_sequence(rows, price_book(_snap()), lam=1e6, tiers=TIERS)
    assert rep["a"]["picks"][1] == rows[1]["chosen"] == rep["b"]["picks"][1]
    assert rep["fixed"]["floor_uncertain"] == 1
    assert rep["changed"] == []


def test_enforced_quality_floor_is_held_shadow_is_not():
    rows = _alternating(2)
    rows[1]["scoring"]["quality_floor"] = {"floor": 0.8, "mode": "enforce", "status": "met"}
    rep = replay_sequence(copy.deepcopy(rows), price_book(_snap()), lam=1e6, tiers=TIERS)
    assert rep["fixed"]["quality_floor"] == 1 and rep["changed"] == []
    rows[1]["scoring"]["quality_floor"]["mode"] = "shadow"
    rep = replay_sequence(rows, price_book(_snap()), lam=1e6, tiers=TIERS)
    assert rep["fixed"]["quality_floor"] == 0 and rep["changed"] == ["r1"]
    rows[1]["route_reason"] = "quality_floor"
    rep = replay_sequence(rows, price_book(_snap()), lam=1e6, tiers=TIERS)
    assert rep["fixed"]["quality_floor"] == 1


def test_governance_ceiling_and_onprem_only_filter_candidates():
    snap = _snap()
    book = price_book(snap)
    row = _row("r0", 0, 1000, {"ep-mid": 0.6, "ep-a": 0.5}, chosen="ep-a",
               governance_narrowing=["max_tier=cheap"])
    book["ep-a"]["tier"] = "cheap"
    c, _ = pickable(row, book, TIERS)
    assert [x["name"] for x in c] == ["ep-a"]
    row = _row("r0", 0, 1000, {"ep-a": 0.5, "azure-gpt-mid": 0.6}, chosen="ep-a",
               onprem_only=True)
    book["azure-gpt-mid"]["tier"] = "cheap"   # same tier, so only placement excludes it
    c, _ = pickable(row, book, TIERS)
    assert [x["name"] for x in c] == ["ep-a"]


def test_effort_resend_failure_does_not_make_the_served_model_unpickable():
    """Review M1: a failed B81 effort-first re-send is recorded in
    `backend_errors` under the model that served."""
    rows = _alternating(2)
    rows[1]["backend_errors"] = [{"model": "ep-b", "type": "Timeout", "kind": "timeout"}]
    rows[1]["attempts"] = ["ep-b", "ep-b"]
    rep = replay_sequence(rows, price_book(_snap()), lam=0.0, tiers=TIERS)
    assert rep["a"]["picks"][1] == "ep-b"


def test_exact_tie_follows_recorded_order():
    """Review M2: on an exact (score, est) tie the recorded best-first order wins."""
    row = _row("r0", 0, 1000, {"ep-b": 0.5, "ep-a": 0.5}, chosen="ep-b")
    row["scoring"]["candidates"] = sorted(row["scoring"]["candidates"],
                                          key=lambda c: c["name"] != "ep-b")
    rep = replay_sequence([row], price_book(_snap()), lam=1.0, tiers=TIERS)
    assert rep["a"]["picks"] == ["ep-b"]


def test_switch_term_normalises_over_the_whole_scored_set():
    """Review M3: a failed candidate leaves the pickable set but stays in the
    router's cost normaliser."""
    from app.eval.switch_cost import _switch_term
    row = _row("r0", 0, 1000, {"ep-a": 0.5, "ep-b": 0.4})
    row["scoring"]["candidates"].append({"name": "dear", "score": 0.1,
                                         "cost": {"est_usd": 1.0}})
    assert _switch_term(row, 0.5, 1.0) == pytest.approx(0.6 * 0.5 / 1.0)


@pytest.mark.parametrize("lam", [float("inf"), float("nan")])
def test_non_finite_lambda_is_refused(lam):
    with pytest.raises(ValueError):
        switch_cost_report([], _snap(), lam=lam, inputs={})
