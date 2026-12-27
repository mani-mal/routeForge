"""B66 item 6, approach A: output tokens spread over the generation.

Against a stated `output_tokens_per_minute` a row's completion tokens are
spread evenly over its service interval `[arrival, arrival + S)`, in whole
tokens (largest remainder over the milliseconds of overlap, ties to the
earlier bucket), so an endpoint's output tokens are conserved exactly.
Requests and `tokens_per_minute` (a quota counted at admission) stay in the
arrival bucket, and so does everything when no output limit is stated.

Rows are built by hand (`RowResult`s): synthetic streams whose spread is
known -- 120 s generations in 60 s buckets, 0.5 s requests, boundaries.
"""
from __future__ import annotations

import json
import random
from datetime import timedelta

import pytest

from app.eval import capacity
from app.eval.capacity import (
    OUTPUT_TOKENS,
    REQUESTS,
    TOKENS,
    CapacityPlan,
    arm_load,
    capacity_block,
    demand_differs,
    render_capacity_section,
    spread_segments,
)
from app.eval.simulate import ArmResult, RowResult
from tests.eval.sim_fixtures import make_row
from tests.eval.test_capacity import CAPACITY_BANNED, T0, keys_of

#: T0 is the start of a 60 s bucket (epoch-aligned).
assert (T0.timestamp() * 1000) % 60_000 == 0


def _arm(model: str, completion: int, *, latency: float | None = None,
         source: str = "observed") -> ArmResult:
    return ArmResult("routed", model, "onprem", "cheap", (model,), (), 0.0, latency, source,
                     None, None, prompt_tokens=900, completion_tokens=completion)


def _row(i: int, *, at_ms: int, service_ms: int, c: int, slug: str = "e",
         app: str = "app-a", proposed: ArmResult | None = None) -> RowResult:
    """A call served alone by `slug`, starting `at_ms` after T0 and served
    in exactly `service_ms` (`backend_ms`), producing `c` tokens."""
    begin = T0 + timedelta(milliseconds=at_ms)
    written = begin + timedelta(milliseconds=service_ms)
    row = make_row(f"{slug}-{app}-{i:05d}", app, ts=written.isoformat(),
                   latency_ms=float(service_ms), completion_tokens=c, attempts=[slug],
                   chosen=slug, backend_ms=service_ms, request_started_at=begin.isoformat(),
                   verify_mode="verified")
    return RowResult(row, _arm(slug, c), proposed or _arm(slug, c))


def _plan(**limits) -> CapacityPlan:
    return CapacityPlan(min_buckets=1, limits=limits)


def _spread(load, offset: int = 0) -> dict[int, int]:
    """Bucket (relative to T0's) -> spread output tokens, all applications."""
    base = int(T0.timestamp()) // 60 if offset == 0 else offset
    out: dict[int, int] = {}
    for bucket, per_app in load.output_spread.items():
        out[bucket - base] = out.get(bucket - base, 0) + sum(per_app.values())
    return dict(sorted(out.items()))


# --- the apportionment --------------------------------------------------------------

def test_a_120s_generation_from_a_bucket_start_splits_in_half():
    load = arm_load([_row(0, at_ms=0, service_ms=120_000, c=1000)], "current",
                    bucket_seconds=60)["e"]
    assert _spread(load) == {0: 500, 1: 500}
    assert load.moved_output == {"app-a": 500}


def test_a_120s_generation_from_mid_bucket_spans_three():
    load = arm_load([_row(0, at_ms=30_000, service_ms=120_000, c=1000)], "current",
                    bucket_seconds=60)["e"]
    assert _spread(load) == {0: 250, 1: 500, 2: 250}
    assert load.moved_output == {"app-a": 750}


def _expand(segments) -> dict[int, int]:
    out: dict[int, int] = {}
    for b, n, v in segments:
        for k in range(b, b + n):
            out[k] = out.get(k, 0) + v
    return out


def test_largest_remainder_ties_go_to_the_earlier_bucket():
    # 10 tokens over three equal thirds: 3.33 each -> 4, 3, 3.
    assert _expand(spread_segments(10, 0, 180_000, 60_000)) == {0: 4, 1: 3, 2: 3}
    # 2 tokens over 30 / 60 / 30 s: quotas 0.5, 1, 0.5 -> 1, 1, 0.
    assert spread_segments(2, 30_000, 120_000, 60_000) == [(0, 1, 1), (1, 1, 1)]
    # The largest remainder wins over an earlier bucket: 1 token over 20 / 40 s.
    assert spread_segments(1, 40_000, 60_000, 60_000) == [(1, 1, 1)]


def test_a_request_inside_one_bucket_is_not_spread():
    assert spread_segments(100, 1_000, 500, 60_000) == [(0, 1, 100)]
    # Ending exactly on the boundary is still inside the bucket: [59.5 s, 60 s).
    assert spread_segments(100, 59_500, 500, 60_000) == [(0, 1, 100)]
    # One millisecond past it is not: 1002 tokens over 500 + 1 ms.
    assert spread_segments(1002, 59_500, 501, 60_000) == [(0, 1, 1000), (1, 1, 2)]
    # A bucket whose share rounds to nothing gets no segment: 100 over 500 + 1 ms.
    assert spread_segments(100, 59_500, 501, 60_000) == [(0, 1, 100)]
    assert spread_segments(0, 0, 120_000, 60_000) == []


def test_a_long_generation_over_many_full_buckets_is_o1_segments():
    # 10 tokens over 1 s + 98 full minutes + 59 s, 60 s buckets: a run of
    # equal full buckets, extras on its earliest buckets.
    segments = spread_segments(10_000, 59_000, 1_000 + 98 * 60_000 + 59_000, 60_000)
    assert len(segments) <= 5
    assert sum(n * v for _, n, v in segments) == 10_000


def _brute(c: int, start: int, service: int, bucket_ms: int) -> dict[int, int]:
    """The definition, bucket by bucket: overlap, quota, largest remainder."""
    if service <= 0 or c == 0:
        return {start // bucket_ms: c} if c else {}
    overlaps, bucket = {}, start // bucket_ms
    end = start + service
    while bucket * bucket_ms < end:
        overlaps[bucket] = min(end, (bucket + 1) * bucket_ms) - max(start, bucket * bucket_ms)
        bucket += 1
    shares = {b: c * o // service for b, o in overlaps.items()}
    left = c - sum(shares.values())
    for b in sorted(overlaps, key=lambda b: (-(c * overlaps[b] % service), b))[:left]:
        shares[b] += 1
    return {b: v for b, v in shares.items() if v}


@pytest.mark.parametrize("seed", range(5))
def test_segments_equal_the_bucket_by_bucket_definition(seed):
    rng = random.Random(seed)
    for _ in range(400):
        bucket_ms = rng.choice((1_000, 10_000, 60_000))
        start = rng.randrange(0, 10 * bucket_ms)
        service = rng.choice((1, bucket_ms - 1, bucket_ms, bucket_ms + 1,
                              rng.randrange(1, 40 * bucket_ms)))
        c = rng.choice((0, 1, 2, 7, rng.randrange(0, 30_000)))
        got = _expand(spread_segments(c, start, service, bucket_ms))
        assert got == _brute(c, start, service, bucket_ms), (c, start, service, bucket_ms)


# --- conservation, order, what stays in the arrival bucket ---------------------------

def _random_world(seed: int, n: int = 300) -> list[RowResult]:
    rng = random.Random(seed)
    out = []
    for i in range(n):
        service = rng.choice((0, 1, 500, 59_999, 60_000, 60_001, 120_000,
                              rng.randrange(0, 900_000)))
        out.append(_row(i, at_ms=rng.randrange(0, 3_600_000), service_ms=service,
                        c=rng.randrange(0, 5_000), slug=rng.choice("ef"),
                        app=rng.choice(("app-a", "app-b"))))
    return out


@pytest.mark.parametrize("bucket_seconds", [1, 10, 60])
@pytest.mark.parametrize("cut", [None, "early"])
def test_tokens_are_conserved_exactly(bucket_seconds, cut):              # C3
    rows = _random_world(7)
    last = None if cut is None else (int(T0.timestamp()) + 1800) // bucket_seconds
    loads = arm_load(rows, "current", bucket_seconds=bucket_seconds, last_bucket=last)
    for slug, load in loads.items():
        arrived = sum(cell[OUTPUT_TOKENS] for per in load.cells.values() for cell in per.values())
        spread = sum(v for per in load.output_spread.values() for v in per.values())
        after = sum(load.output_after_window.values())
        assert spread + after == arrived, slug
        if cut is None:
            assert after == 0
        # Every spread bucket is a bucket the endpoint already has a cell in.
        assert set(load.output_spread) <= set(load.cells)


def test_spread_does_not_depend_on_row_order():                         # C2
    rows = _random_world(3)
    shuffled = rows[:]
    random.Random(1).shuffle(shuffled)
    a = arm_load(rows, "current", bucket_seconds=60)
    b = arm_load(shuffled, "current", bucket_seconds=60)
    for slug in a:
        assert (a[slug].output_spread, a[slug].output_after_window, a[slug].moved_output) == (
            b[slug].output_spread, b[slug].output_after_window, b[slug].moved_output)


def test_requests_and_admission_tokens_stay_in_the_arrival_bucket():
    load = arm_load([_row(0, at_ms=30_000, service_ms=120_000, c=1000)], "current",
                    bucket_seconds=60)["e"]
    first = int(T0.timestamp()) // 60
    assert load.cells[first]["app-a"][REQUESTS] == 1
    assert load.cells[first]["app-a"][TOKENS] == 1900
    assert load.cells[first]["app-a"][OUTPUT_TOKENS] == 1000
    for bucket in (first + 1, first + 2):
        assert load.cells[bucket]["app-a"][:3] == [0, 0, 0]


def test_a_tier_default_service_time_is_not_spread():
    tier = _arm("new", 1000, latency=120_000.0, source="tier_default")
    row = _row(0, at_ms=30_000, service_ms=1_000, c=1000, proposed=tier)
    load = arm_load([row], "proposed", bucket_seconds=60)["new"]
    assert _spread(load) == {0: 1000} and load.moved_output == {}


# --- the block --------------------------------------------------------------------

def _burst(n: int = 10, c: int = 1200) -> list[RowResult]:
    """`n` 120 s generations all arriving at the start of bucket 0, then one
    short call two minutes later to give the window a later arrival."""
    rows = [_row(i, at_ms=0, service_ms=120_000, c=c) for i in range(n)]
    return rows + [_row(n, at_ms=180_000, service_ms=500, c=0)]


def test_the_peak_output_rate_halves_for_a_burst_of_two_minute_generations():
    block = capacity_block(_burst(), _plan(e={"output_tokens_per_minute": 6000.0}))
    figures = block["endpoints"]["e"]["current"]
    assert figures["demand"]["output_tokens_per_minute"]["peak"] == 6000.0   # was 12000
    assert figures["limits"]["output_tokens_per_minute"]["peak"] == 1.0
    assert figures["output_tokens_moved_share"] == 0.5
    assert figures["output_tokens_spanning_share"] == 1.0
    assert figures["output_tokens_after_window"] == 0
    # Requests and admission tokens are where they were.
    assert figures["demand"]["requests_per_minute"]["peak"] == 10.0
    assert figures["demand"]["tokens_per_minute"]["peak"] == 10 * (900 + 1200)


def test_without_an_output_limit_nothing_is_spread():
    plain = capacity_block(_burst(), _plan(e={"max_concurrency": 20.0}))
    figures = plain["endpoints"]["e"]["current"]
    assert figures["demand"]["output_tokens_per_minute"]["peak"] == 12000.0
    for key in ("output_tokens_spanning_share", "output_tokens_moved_share",
                "output_tokens_after_window", "output_tokens_after_window_share"):
        assert key not in figures
    assert capacity.SPREAD_NOTE not in render_capacity_section(plain)


def test_only_output_token_figures_change_when_the_limit_is_stated():
    rows = _random_world(11)
    stated = capacity_block(rows, _plan(e={"max_concurrency": 4.0,
                                           "output_tokens_per_minute": 1000.0}))
    plain = capacity_block(rows, _plan(e={"max_concurrency": 4.0}))
    for arm in ("current", "proposed"):
        a, b = stated["endpoints"]["e"][arm], plain["endpoints"]["e"][arm]
        for key in ("output_tokens_spanning_share", "output_tokens_moved_share",
                    "output_tokens_after_window", "output_tokens_after_window_share"):
            a.pop(key)
        a["limits"].pop("output_tokens_per_minute")
        a["demand"].pop("output_tokens_per_minute")
        b["demand"].pop("output_tokens_per_minute")
        assert a == b
    # The other endpoint states nothing about output: identical, demand included.
    assert stated["endpoints"]["f"] == plain["endpoints"]["f"]


def test_120s_generations_in_60s_buckets_and_half_second_requests():
    """One call a minute at a different second of its minute."""
    def stream(service):
        return [_row(i, at_ms=60_000 * i + (7919 * i) % 60_000, service_ms=service, c=100)
                for i in range(600)]
    long = capacity_block(stream(120_000), _plan(e={"output_tokens_per_minute": 1000.0}))
    short = capacity_block(stream(500), _plan(e={"output_tokens_per_minute": 1000.0}))
    lf, sf = long["endpoints"]["e"]["current"], short["endpoints"]["e"]["current"]
    assert lf["output_tokens_spanning_share"] == 1.0
    assert 0.70 <= lf["output_tokens_moved_share"] <= 0.80        # (60 + offset) / 120, mean 0.75
    assert 0.005 <= sf["output_tokens_spanning_share"] <= 0.015
    assert 0 < sf["output_tokens_moved_share"] < sf["output_tokens_spanning_share"]
    # A steady stream: spreading leaves the mean rate where it was.
    assert (lf["demand"]["output_tokens_per_minute"]["mean_window"]
            == pytest.approx(sf["demand"]["output_tokens_per_minute"]["mean_window"], rel=0.01))


def test_tokens_spread_past_the_window_are_counted_and_stated():
    asserted = _arm("e", 600, latency=600_000.0, source="proposal")
    rows = [_row(0, at_ms=0, service_ms=60_000, c=600, proposed=asserted),
            _row(1, at_ms=120_000, service_ms=1_000, c=10)]
    block = capacity_block(rows, _plan(e={"output_tokens_per_minute": 1000.0}))
    window = block["window"]["buckets"]
    assert window == 3
    proposed = block["endpoints"]["e"]["proposed"]
    # 600 tokens over 10 minutes: 60 a minute; 3 buckets in the window.
    assert proposed["output_tokens_after_window"] == 420
    assert proposed["output_tokens_after_window_share"] == pytest.approx(420 / 610)
    assert proposed["demand"]["output_tokens_per_minute"]["mean_window"] == pytest.approx(
        (180 + 10) / 3)
    text = render_capacity_section(block)
    assert ("of the proposed arm's output tokens on this endpoint (420 tokens) are spread past "
            "the window's last bucket") in text
    assert block["endpoints"]["e"]["current"]["output_tokens_after_window"] == 0


def test_volume_scale_scales_the_spread_like_every_token_figure():
    rows = _burst()
    plain = capacity_block(rows, _plan(e={"output_tokens_per_minute": 6000.0}))
    scaled = capacity_block(rows, _plan(e={"output_tokens_per_minute": 6000.0}),
                            {"workload": {"volume_scale": 2}})
    assert scaled["endpoints"]["e"]["proposed"]["demand"]["output_tokens_per_minute"]["peak"] \
        == 2 * plain["endpoints"]["e"]["current"]["demand"]["output_tokens_per_minute"]["peak"]
    assert scaled["endpoints"]["e"]["proposed"]["output_tokens_moved_share"] == 0.5


def test_demand_differs_sees_the_spread_only_when_asked():
    """Two loads with equal arrival and service cells but tokens on
    different rows: their spread differs, nothing else does."""
    a = [_row(0, at_ms=50_000, service_ms=70_000, c=700),
         _row(1, at_ms=50_000, service_ms=10_000, c=0)]
    b = [_row(0, at_ms=50_000, service_ms=70_000, c=0),
         _row(1, at_ms=50_000, service_ms=10_000, c=700)]
    la = arm_load(a, "current", bucket_seconds=60)["e"]
    lb = arm_load(b, "current", bucket_seconds=60)["e"]
    assert not demand_differs(la, lb)
    assert demand_differs(la, lb, spread=True)


# --- report text --------------------------------------------------------------------

def test_the_spread_note_and_the_endpoint_note():
    block = capacity_block(_burst(), _plan(e={"output_tokens_per_minute": 6000.0}))
    text = render_capacity_section(block)
    assert text.count(capacity.SPREAD_NOTE) == 1
    assert ("**Note:** 100.0% of this endpoint's output tokens in the current arm are from "
            "requests that run past the bucket they arrived in; 50.0% were spread out of the "
            "bucket they arrived in into the buckets after it.") in text
    assert "counted in their arrival bucket" not in text


def test_no_endpoint_note_under_a_tenth():
    rows = [_row(i, at_ms=60_000 * i + (7919 * i) % 60_000, service_ms=500, c=100)
            for i in range(600)]
    text = render_capacity_section(capacity_block(rows, _plan(e={"output_tokens_per_minute": 1e4})))
    assert "run past the bucket they arrived in" not in text
    assert capacity.SPREAD_NOTE in text


def test_no_new_key_or_sentence_uses_a_banned_word():
    asserted = _arm("e", 600, latency=600_000.0, source="proposal")
    rows = _burst() + [_row(99, at_ms=0, service_ms=60_000, c=600, proposed=asserted)]
    block = capacity_block(rows, _plan(e={"output_tokens_per_minute": 6000.0}))
    assert not [w for w in keys_of(block) if any(b in w.lower() for b in CAPACITY_BANNED)]
    text = "\n".join([capacity.SPREAD_NOTE, capacity.CAPACITY_CAVEAT,
                      *capacity._arm_notes("current", block["endpoints"]["e"]["current"]),
                      *capacity._arm_notes("proposed", block["endpoints"]["e"]["proposed"])])
    assert "spread past the window" in text
    assert not [b for b in CAPACITY_BANNED if b in text.lower()]


def test_the_block_is_content_free():
    block = capacity_block(_burst(), _plan(e={"output_tokens_per_minute": 6000.0}))
    dumped = json.dumps(block)
    assert "e-app-a-00000" not in dumped and "request_id" not in dumped


# --- item 4's shadow load table: the same engine ------------------------------------

def test_the_shadow_load_table_uses_the_spread_and_says_so():
    import asyncio

    from app.eval.shadow import render_shadow_section, shadow_prices
    from tests.eval.sim_fixtures import BASE_SETTINGS
    from tests.eval.test_shadow_capacity import LIMITS as SHADOW_LIMITS
    from tests.eval.test_shadow_capacity import entry, rows, world

    limits = {**SHADOW_LIMITS,
              "local-cheap": {**SHADOW_LIMITS["local-cheap"], "output_tokens_per_minute": 500.0}}
    plan = CapacityPlan(limits=limits)
    block = asyncio.run(shadow_prices(rows(), world(), base=BASE_SETTINGS, capacity=plan))
    assert block["capacity"]["output_tokens_spread"] is True
    load = entry(block, "allowed_models", "app-a")["capacity"]
    assert "output_tokens_per_minute" in load["endpoints"]["local-cheap"]
    text = render_shadow_section(block)
    assert text.count(capacity.SPREAD_NOTE) == 1
    plain = asyncio.run(shadow_prices(rows(), world(), base=BASE_SETTINGS,
                                      capacity=CapacityPlan(limits=SHADOW_LIMITS)))
    assert "output_tokens_spread" not in plain["capacity"]
    assert capacity.SPREAD_NOTE not in render_shadow_section(plain)


# --- one basis for both arms (review I1) and the comparison note (M1) -------------

def test_a_limit_stated_only_in_the_proposal_spreads_both_arms():
    """A no-op routing proposal that states an output limit only for its
    proposed arm: both arms' output-token demand is on the spread basis, so
    the two demand rows are equal and nothing reads as a change."""
    body = {"capacity": {"e": {"output_tokens_per_minute": 6000.0}}}
    block = capacity_block(_burst(), _plan(e={"max_concurrency": 20.0}), body)
    current, proposed = (block["endpoints"]["e"][arm] for arm in ("current", "proposed"))
    assert current["demand"]["output_tokens_per_minute"] == \
        proposed["demand"]["output_tokens_per_minute"]
    assert current["demand"]["output_tokens_per_minute"]["peak"] == 6000.0
    assert "output_tokens_per_minute" not in current["limits"]
    assert current["output_tokens_moved_share"] == proposed["output_tokens_moved_share"] == 0.5
    text = render_capacity_section(block)
    assert "| output_tokens_per_minute | current | 6000 |" in text
    assert "| output_tokens_per_minute | proposed | 6000 |" in text
    assert text.count(capacity.SPREAD_NOTE) == 1
    # Another endpoint that states nothing keeps the arrival basis.
    assert capacity.endpoint_spreads(block, "e") and not capacity.endpoint_spreads(block, "f")


def test_a_comparison_prints_the_spread_note_when_a_later_scenario_spreads():
    from app.eval.capacity import intro_lines
    plain = capacity_block(_burst(), _plan(e={"max_concurrency": 20.0}))
    later = capacity_block(_burst(), _plan(e={"max_concurrency": 20.0}),
                           {"capacity": {"e": {"output_tokens_per_minute": 6000.0}}})
    assert capacity.SPREAD_NOTE not in intro_lines(plain, ranged=False)
    assert capacity.SPREAD_NOTE in intro_lines(
        plain, ranged=False, spread=any(map(capacity.spreads_output, (plain, later))))
