"""B66 item 2: ranges for the capacity figures from a time-block bootstrap.

Rows are synthetic (`app/eval/capacity_coverage.py::stream`), built by hand
with known service times; nothing is replayed. The coverage harness itself
is exercised in `test_capacity_ranges_coverage.py`.
"""
from __future__ import annotations

import dataclasses
import json
import random

import pytest

from app.eval import capacity_ranges
from app.eval.capacity import (NO_RANGE_NOTE, CapacityPlan, LoadCache, capacity_block,
                               render_capacity_section)
from app.eval.capacity_coverage import ENDPOINT, Process, stream
from app.eval.capacity_ranges import (MIN_BLOCKS, PEAK_NO_RANGE_NOTE, P95_TOO_FEW_ABOVE,
                                      Series, block_length, block_starts, bucket_rates,
                                      p95_has_range, range_lines, range_meaning,
                                      ranges_block)
from app.eval.outcomes import _round6
from app.eval.simulate import RowResult
from app.eval.uncertainty import UncertaintyPlan, ZERO_RANGE_NOTE
from tests.eval.test_capacity import CAPACITY_BANNED, keys_of

LIMITS = {"max_concurrency": 0.5, "requests_per_minute": 4,
          "output_tokens_per_minute": 2000}
UPLAN = UncertaintyPlan(replicates=60, seed=7)


def _rows(hours: float = 6.0, kind: str = "mmpp", seed: int = 1) -> list[RowResult]:
    return stream(Process(kind=kind, hours=hours), seed)


def _run(rows, *, plan=None, proposal=None, uplan=UPLAN, **kw):
    plan = plan or CapacityPlan(min_buckets=1, limits={ENDPOINT: dict(LIMITS)})
    cache = LoadCache()
    block = _round6(capacity_block(rows, plan, proposal, reuse=cache))
    return block, ranges_block(rows, plan, proposal, block, cache, uplan, **kw)


# --- the block-length rule and the minimum --------------------------------------------

@pytest.mark.parametrize("n, t, s99, expected, terms", [
    (17, 60, 1_500, 5, (3, 2, 5, 0)),          # design §4.3: 17 buckets -> 5, 3 blocks
    (90, 10, 1_500, 30, (5, 2, 30, 0)),        # 15 minutes at 10 s: the five-minute floor
    (2166, 60, 26_963, 13, (13, 2, 5, 0)),     # the day-long export's shape
    (1000, 60, 0, 10, (10, 1, 5, 0)),          # exact cube root
    (1001, 60, 0, 11, (11, 1, 5, 0)),
    (1440, 60, 125_000, 12, (12, 4, 5, 0)),    # a 125 s service span: 4 buckets
    (100, 60, 1_000_000, 18, (5, 18, 5, 0)),   # a very long request sets it
])
def test_block_length_rule(n, t, s99, expected, terms):
    rule = block_length(n, t, s99)
    assert rule.buckets == expected
    assert (rule.cube_root, rule.service_span, rule.five_minutes, rule.requested) == terms


def test_capacity_block_lengthens_never_shortens():
    assert block_length(1440, 60, 0, requested_seconds=1800).buckets == 30
    assert block_length(1440, 60, 0, requested_seconds=60).buckets == 12
    assert block_length(1440, 60, 0, requested_seconds=61).requested == 2


def test_minimums_are_unchanged():
    assert MIN_BLOCKS == 20 and capacity_ranges.MIN_BLOCK_SECONDS == 300


def test_below_the_minimum_says_insufficient():
    block, head = _run(_rows(hours=1.5))          # ~91 buckets / 5 -> 18 blocks
    assert head["insufficient"] is True
    assert head["blocks"] < MIN_BLOCKS and head["blocks_needed"] == 20
    assert head["seed"] == 7 and head["replicates"] == 60
    assert "endpoints" not in head and "peak" not in head
    block["uncertainty"] = head
    text = render_capacity_section(block, ranged=True)
    assert NO_RANGE_NOTE not in text
    assert (f"Capacity figures are points: the window holds {head['blocks']} blocks of "
            f"{head['block_buckets']} buckets, and a range needs 20.") in text
    assert "[" not in text.split("Peak load:")[1].split("\n")[0]


def test_design_example_text():
    head = {"insufficient": True, "buckets": 17, "block_buckets": 5, "blocks": 3,
            "blocks_needed": 20}
    assert range_lines(head) == ["Capacity figures are points: the window holds 3 blocks of 5 "
                                 "buckets, and a range needs 20.", ""]


def test_window_too_short_is_insufficient():
    plan = CapacityPlan(min_buckets=10_000, limits={ENDPOINT: dict(LIMITS)})
    _block, head = _run(_rows(), plan=plan)
    assert head["insufficient"] is True


# --- the draw and determinism ----------------------------------------------------------

def test_block_starts_are_a_function_of_their_arguments():
    a = block_starts(3, 5, 1440, 12)
    assert a == block_starts(3, 5, 1440, 12) and len(a) == 120
    assert a != block_starts(4, 5, 1440, 12) and a != block_starts(3, 6, 1440, 12)
    assert all(0 <= s < 1440 for s in a)
    assert len(block_starts(0, 0, 100, 7)) == 15


def test_deterministic_for_a_seed_and_seed_recorded():
    rows = _rows()
    one, two = _run(rows)[1], _run(rows)[1]
    assert one == two and one["seed"] == 7
    other = _run(rows, uplan=dataclasses.replace(UPLAN, seed=8))[1]
    assert other["seed"] == 8 and other["endpoints"] != one["endpoints"]


def test_independent_of_row_order():                                             # C2
    rows = _rows()
    shuffled = rows[:]
    random.Random(5).shuffle(shuffled)
    assert _run(rows) == _run(shuffled)


def test_points_are_unchanged():                                                 # C2, C3
    rows = _rows()
    plan = CapacityPlan(min_buckets=1, limits={ENDPOINT: dict(LIMITS)})
    plain = _round6(capacity_block(rows, plan, None))
    block, _head = _run(rows, plan=plan)
    assert block == plain


# --- the reducers ----------------------------------------------------------------------

def _identity(monkeypatch):
    """Every replicate draws the window itself: blocks at 0, L, 2L, ..."""
    monkeypatch.setattr(capacity_ranges, "block_starts",
                        lambda seed, replicate, n, block: list(range(0, n, block)))


@pytest.mark.parametrize("volume", [{}, {"*": 2.5}])
def test_the_window_itself_reproduces_every_point(monkeypatch, volume):
    """The reducers compute `_arm_block`'s figures: drawing the window
    itself gives every point back (to the 6 dp every leaf is rounded to),
    spread output tokens and a volume scale included."""
    _identity(monkeypatch)
    plan = CapacityPlan(min_buckets=1, limits={ENDPOINT: dict(LIMITS)}, volume=volume)
    _block, head = _run(_rows(hours=24), plan=plan, uplan=UncertaintyPlan(replicates=3),
                        screen=False)
    assert not head["insufficient"]
    for limit, node in head["endpoints"][ENDPOINT]["current"].items():
        for name in ("mean_window", "buckets_over_share", "requests_over_share", "p95"):
            leaf = node[name]
            assert abs(leaf["lo"] - leaf["point"]) <= 2e-6, (limit, name, leaf)
            assert leaf["lo"] == leaf["hi"]


def test_block_length_one_is_the_iid_bucket_bootstrap():
    """With `L = 1` the draw is `n` single buckets with replacement; a direct
    implementation of that, on the same draw, gives the same leaves."""
    rows = _rows(hours=4)
    uplan = UncertaintyPlan(replicates=40, seed=2)
    block, head = _run(rows, uplan=uplan, block_buckets=1, screen=False)
    plan = CapacityPlan(min_buckets=1, limits={ENDPOINT: dict(LIMITS)})
    cache = LoadCache()
    capacity_block(rows, plan, None, reuse=cache)
    rates, _requests = bucket_rates(cache.current[ENDPOINT], lambda app: 1.0, 60, True)
    first = min(rates)
    n = block["window"]["buckets"]
    values = [rates.get(first + i, {}).get("concurrency", 0.0) for i in range(n)]
    cap = LIMITS["max_concurrency"]
    means, overs = [], []
    for replicate in range(40):
        rng = random.Random(f"2:{replicate}:capacity-blocks:{n}:1")
        picks = [rng.randrange(n) for _ in range(n)]
        means.append(sum(values[i] for i in picks) / n / cap)
        overs.append(sum(1 for i in picks if values[i] > cap * (1 + 1e-9)) / n)
    from app.eval.uncertainty import leaf
    node = head["endpoints"][ENDPOINT]["current"]["max_concurrency"]
    expected_mean = leaf(node["mean_window"]["point"], means, uplan)
    assert abs(expected_mean["lo"] - node["mean_window"]["lo"]) <= 1e-6
    assert abs(expected_mean["hi"] - node["mean_window"]["hi"]) <= 1e-6
    assert leaf(node["buckets_over_share"]["point"], overs, uplan) == node["buckets_over_share"]
    assert head["block_forced"] is True and head["block_buckets"] == 1


def test_a_replicate_peak_never_exceeds_the_observed_peak():
    """Why a peak carries no range: every resample is made of the window's
    own buckets."""
    for seed in range(5):
        values = [random.Random(f"{seed}:{i}").expovariate(1.0) for i in range(300)]
        series = Series(values, [1.0] * 300, 1.0, 7)
        for replicate in range(50):
            starts = block_starts(seed, replicate, 300, 7)
            resampled = []
            for start in starts:
                resampled.extend((values + values[:7])[start:start + 7])
            assert max(resampled[:300]) <= max(values)
            assert series.figures(starts, p95=True)["p95"] <= max(values)


def test_no_op_proposal_gives_zero_delta_ranges():
    _block, head = _run(_rows())
    for node in head["endpoints"][ENDPOINT]["delta"].values():
        for name in ("mean_window", "buckets_over_share"):
            assert (node[name]["point"], node[name]["lo"], node[name]["hi"]) == (0, 0, 0)


def test_volume_scale_with_limits_scaled_alike_changes_nothing():
    rows = _rows()
    doubled = {k: v * 2 for k, v in LIMITS.items()}
    _b1, one = _run(rows)
    _b2, two = _run(rows, plan=CapacityPlan(min_buckets=1, limits={ENDPOINT: doubled},
                                            volume={"*": 2.0}))
    assert one["endpoints"] == two["endpoints"]


def test_volume_scale_multiplies_mean_bounds():
    rows = _rows()
    _b1, one = _run(rows)
    _b2, two = _run(rows, plan=CapacityPlan(min_buckets=1, limits={ENDPOINT: dict(LIMITS)},
                                            volume={"*": 2.0}))
    for limit in LIMITS:
        a = one["endpoints"][ENDPOINT]["current"][limit]["mean_window"]
        b = two["endpoints"][ENDPOINT]["current"][limit]["mean_window"]
        for key in ("point", "lo", "hi"):
            assert abs(b[key] - 2 * a[key]) <= 2e-6


def _moved(rows: list[RowResult]) -> list[RowResult]:
    """Every other row moved to endpoint `f` in the proposed arm."""
    out = []
    for i, r in enumerate(rows):
        if i % 2:
            out.append(RowResult(r.row, r.current, dataclasses.replace(r.proposed, model="f")))
        else:
            out.append(r)
    return out


def test_deltas_are_paired_differences():
    rows = _moved(_rows())
    plan = CapacityPlan(min_buckets=1, limits={ENDPOINT: dict(LIMITS), "f": dict(LIMITS)})
    block, head = _run(rows, plan=plan)
    node = head["endpoints"][ENDPOINT]["delta"]["max_concurrency"]["mean_window"]
    cur = head["endpoints"][ENDPOINT]["current"]["max_concurrency"]["mean_window"]
    prop = head["endpoints"][ENDPOINT]["proposed"]["max_concurrency"]["mean_window"]
    assert node["point"] < 0 and node["hi"] < 0
    # Paired: much narrower than the two arms' ranges combined.
    assert node["hi"] - node["lo"] < (cur["hi"] - cur["lo"]) + (prop["hi"] - prop["lo"])
    idle = head["endpoints"]["f"]["current"]["max_concurrency"]["mean_window"]
    assert (idle["point"], idle["lo"], idle["hi"]) == (0, 0, 0)
    assert head["peak"]["current"]["endpoint"] == block["peak"]["current"]["endpoint"]


def test_p95_needs_ten_buckets_above_it():
    assert not p95_has_range(199) and p95_has_range(200)
    _block, head = _run(_rows(hours=2.5), block_buckets=5)      # ~151 buckets
    node = head["endpoints"][ENDPOINT]["current"]["max_concurrency"]
    assert "p95" not in node and node["p95_range"] == P95_TOO_FEW_ABOVE
    _block, head = _run(_rows(hours=6))
    assert "p95" in head["endpoints"][ENDPOINT]["current"]["max_concurrency"]


def test_peak_and_mean_active_never_carry_a_range():
    _block, head = _run(_rows())
    names = set(keys_of(head["endpoints"])) | set(keys_of(head["peak"]))
    assert not names & {"peak", "peak_bucket", "mean_active", "utilisation"}


# --- the report ------------------------------------------------------------------------

def _rendered(rows=None, **kw) -> tuple[dict, str]:
    block, head = _run(rows or _rows(), **kw)
    block["uncertainty"] = head
    return block, render_capacity_section(block, ranged=True)


def test_report_brackets_every_figure_but_the_peak():
    block, text = _rendered()
    headline = text.split("Peak load: current ")[1].split(";")[0]
    peak = block["uncertainty"]["peak"]["current"]
    assert headline.startswith("peak ") and headline.split(" / ")[0].count("[") == 0
    assert headline.count("[") == 3
    assert f"/ avg {block['peak']['current']['mean_window'] * 100:.1f}% [" in headline
    assert peak["limit"] in headline
    assert NO_RANGE_NOTE not in text
    assert text.count(PEAK_NO_RANGE_NOTE) == 1
    head = block["uncertainty"]
    assert range_meaning(head["block_buckets"], 60) in text
    assert f"(seed {head['seed']})" in text
    assert "Change, proposed minus current, on max_concurrency" in text


def test_a_share_zero_everywhere_prints_the_zero_note():
    plan = CapacityPlan(min_buckets=1, limits={ENDPOINT: {"max_concurrency": 1000}})
    _block, text = _rendered(plan=plan)
    assert "0.0% [0.0%, 0.0%]" in text and ZERO_RANGE_NOTE in text


def test_without_ranges_the_section_is_unchanged():
    block, _head = _run(_rows())
    plain = render_capacity_section(block, ranged=True)
    assert NO_RANGE_NOTE in plain and "[" not in plain.split("Peak load:")[1].split("\n")[0]


def test_banned_words_and_content_free():
    block, _text = _rendered()
    head = block["uncertainty"]
    words = [*keys_of(head), *head["not_covered"], PEAK_NO_RANGE_NOTE,
             range_meaning(13, 60), capacity_ranges.method_text(head),
             capacity_ranges.insufficient_text({"blocks": 3, "block_buckets": 5,
                                                "blocks_needed": 20})]
    from app.eval.capacity_coverage import DIURNAL_NOTE
    words.append(DIURNAL_NOTE)
    bad = [w for w in words for b in CAPACITY_BANNED if b in w.lower()]
    assert not bad
    dumped = json.dumps(head)
    assert "r0000" not in dumped and "app" not in json.dumps(keys_of(head))


def test_pinned_sentences():
    from tests.eval.test_uncertainty_golden import ROOT
    assert PEAK_NO_RANGE_NOTE == (
        "A peak carries no range: every resample is built from the window's own buckets, so "
        "none can exceed the busiest of them; a range would only ever point downward.")
    assert range_meaning(13, 60).startswith(
        "Each capacity range is a percentile interval from resampling the window in blocks of "
        "13 consecutive buckets (780 seconds). It is the variability of these figures if the "
        "window's traffic were one stretch of a steady process with memory no longer than a "
        "block.")
    assert range_meaning(13, 60).endswith(
        "A window with a daily pattern gets a wider range than a steady one, because the "
        "pattern is treated as chance.")
    reference = " ".join((ROOT / "docs" / "reference" / "policy-simulator.md").read_text().split())
    assert PEAK_NO_RANGE_NOTE in reference
    assert capacity_ranges.NOT_COVERED == ("other_periods", "service_time_model",
                                           "traffic_shift", "non_stationarity")
