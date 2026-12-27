"""B66 item 3: the service time of a row that moves, and item 6's disclosure.

A row an arm moves to another endpoint (or a row recorded as failed that an
arm routes) used to get that endpoint's MEAN recorded service time, whatever
its size. Where the destination's own served calls support it, it now gets
their straight line of `backend_ms` on completion tokens (`endpoint_fit`),
gated, clamped into the fitted range, computed exactly.

Rows here are built by hand (`RowResult`s), not replayed: these tests are
about the arithmetic on streams whose true service time is known.
"""
from __future__ import annotations

import dataclasses
import math
import random
from datetime import timedelta
from fractions import Fraction

import pytest

from app.eval import capacity
from app.eval.capacity import (
    FIT_MIN_ROWS,
    CapacityPlan,
    ServiceFit,
    arm_load,
    capacity_block,
    endpoint_fits,
    fit_sets,
    render_capacity_section,
    service_time,
)
from app.eval.simulate import ArmResult, RowResult
from tests.eval.sim_fixtures import make_row
from tests.eval.test_capacity import CAPACITY_BANNED, T0, keys_of

GATE_MS = 40          # RouteForge's own time around the backend call


def _arm(model: str, completion: int, *, latency: float = 500.0,
         source: str = "observed") -> ArmResult:
    return ArmResult("routed", model, "onprem", "cheap", (model,), (), 0.0, latency, source,
                     None, None, prompt_tokens=900, completion_tokens=completion)


def _call(i: int, slug: str, *, at_ms: int, c: int, backend: int, app: str = "app-a",
          moved_to: str | None = None, **over) -> RowResult:
    """A call served alone by `slug`: it started `at_ms` after T0, spent
    `backend` ms in the backend and `GATE_MS` in RouteForge, and produced `c`
    completion tokens. The proposed arm serves it on `moved_to` (default:
    where it was)."""
    begin = T0 + timedelta(milliseconds=at_ms)
    written = begin + timedelta(milliseconds=backend + GATE_MS)
    fields = {"attempts": [slug], "chosen": slug, "backend_ms": backend,
              "request_started_at": begin.isoformat(), "verify_mode": "verified", **over}
    row = make_row(f"{slug}-{app}-{i:05d}", app, ts=written.isoformat(),
                   latency_ms=float(backend + GATE_MS), completion_tokens=c, **fields)
    return RowResult(row, _arm(slug, c), _arm(moved_to or slug, c))


def _linear(n: int, slug: str = "e", *, a: int = 100, b: int = 5, start_ms: int = 0,
            step_ms: int = 20_000, cs=None, **over) -> list[RowResult]:
    """`n` calls on `slug` with backend time exactly `a + b*c`. By default
    completions 10..199, with both ends in the earlier half (the time-split
    check clamps into that half's range)."""
    cs = cs or [{0: 10, 1: 199}.get(i % 20, 10 + (7 * i) % 190) for i in range(n)]
    return [_call(i, slug, at_ms=start_ms + step_ms * i, c=c, backend=a + b * c, **over)
            for i, c in enumerate(cs)]


def _plan(**limits) -> CapacityPlan:
    return CapacityPlan(min_buckets=1, limits=limits)


# --- the fit and its gates ---------------------------------------------------------

def test_an_exact_line_is_recovered_exactly():
    fit = endpoint_fits(_linear(40))["e"]
    assert fit.used and fit.rejected is None
    assert (fit.intercept, fit.slope) == (Fraction(100), Fraction(5))
    assert (fit.c_min, fit.c_max, fit.n) == (10, 199, 40)
    assert fit.mae_fit == 0 and fit.mae_mean > 0
    assert fit.to_block() == {
        "basis": "backend_ms", "n": 40, "used": True, "rejected": None, "intercept_ms": 100.0,
        "ms_per_completion_token": 5.0, "completion_range": [10, 199],
        "fit_check": {"mae_mean_ms": fit.to_block()["fit_check"]["mae_mean_ms"],
                      "mae_fit_ms": 0}}


def test_too_few_rows():
    assert FIT_MIN_ROWS == 30
    assert endpoint_fits(_linear(29))["e"].rejected == "too_few_rows"
    assert endpoint_fits(_linear(30))["e"].used


@pytest.mark.parametrize("cs", [[10, 60, 110, 160] * 10,                 # 4 distinct values
                                [100 + i % 31 for i in range(40)]])    # spread of 30
def test_no_token_spread(cs):
    assert endpoint_fits(_linear(len(cs), cs=cs))["e"].rejected == "no_token_spread"


def test_a_negative_slope_is_not_physical():
    rows = [_call(i, "e", at_ms=20_000 * i, c=c, backend=3000 - 10 * c)
            for i, c in enumerate(10 + (7 * i) % 190 for i in range(40))]
    fit = endpoint_fits(rows)["e"]
    assert fit.rejected == "negative_slope" and fit.slope == -10
    assert fit.to_block()["fit_check"] is None


def test_a_line_below_zero_at_the_start_of_the_range():
    # Convex: c^2 / 10 over 50..250. The straight line through it is
    # negative at c = 50.
    cs = [50 + (13 * i) % 201 for i in range(60)]
    rows = [_call(i, "e", at_ms=20_000 * i, c=c, backend=c * c // 10) for i, c in enumerate(cs)]
    fit = endpoint_fits(rows)["e"]
    assert fit.slope > 0 and fit.intercept + fit.slope * fit.c_min < 0
    assert fit.rejected == "negative_at_range_start"


def test_the_export_vetoes_a_fit_that_does_no_better_than_the_mean_on_its_later_half():
    """The earlier half rises with tokens; the later half is flat at the
    earlier half's mean. The whole-export line still slopes up, but on the
    later half the earlier half's mean predicts perfectly and its line
    does not."""
    cs = [(7 * i) % 181 for i in range(40)]
    first = [_call(i, "e", at_ms=20_000 * i, c=c, backend=100 + 10 * c)
             for i, c in enumerate(cs)]
    mean = round(sum(100 + 10 * c for c in cs) / len(cs))
    second = [_call(100 + i, "e", at_ms=20_000 * (100 + i), c=c, backend=mean)
              for i, c in enumerate(cs)]
    fit = endpoint_fits([*second, *first])["e"]
    assert fit.slope > 0
    assert fit.rejected == "no_better_than_mean"
    assert fit.mae_mean < 1 < fit.mae_fit
    block = fit.to_block()
    assert block["used"] is False and block["fit_check"]["mae_mean_ms"] <= 1


def test_a_check_with_no_evidence_is_not_possible():
    """The review's reproduction (I1): 40 early calls all at `max_tokens` =
    128, then 40 with varied completions. The whole set has spread, but the
    earlier half has one completion count, so its "line" would be its mean
    and the two errors equal by construction. That is no check at all."""
    early = [_call(i, "e", at_ms=20_000 * i, c=128, backend=300 + 5 * 128 + (i % 7) * 10)
             for i in range(40)]
    late = [_call(100 + i, "e", at_ms=20_000 * (100 + i), c=c, backend=300 + 5 * c)
            for i, c in enumerate(10 + (7 * i) % 190 for i in range(40))]
    fit = endpoint_fits([*early, *late])["e"]
    assert fit.rejected == "check_not_possible" and not fit.used
    assert fit.mae_mean is None and fit.to_block()["fit_check"] is None
    text = render_capacity_section(capacity_block([*early, *late], _plan()))
    assert "No service-time fit for e (check_not_possible); moved rows get its mean." in text


def test_a_narrow_earlier_half_is_not_a_check_either():
    """Five distinct counts but a range of 28 in the earlier half."""
    cs = [100 + (i % 5) * 7 for i in range(40)]                  # 100..128
    early = [_call(i, "e", at_ms=20_000 * i, c=c, backend=200 + 5 * c) for i, c in enumerate(cs)]
    late = _linear(40, start_ms=10_000_000)
    assert endpoint_fits([*early, *late])["e"].rejected == "check_not_possible"


def test_a_tie_on_the_check_does_not_pass(monkeypatch):
    rows = _linear(40)
    monkeypatch.setattr(capacity, "_time_split", lambda points: (Fraction(7), Fraction(7)))
    assert endpoint_fits(rows)["e"].rejected == "no_better_than_mean"


def test_rows_without_a_timestamp_never_enter_a_fit():                                  # M4
    rows = _linear(40)
    undated = _linear(10, start_ms=5)
    for r in undated:
        r.row["ts"] = None
    assert len(fit_sets([*rows, *undated])["e"]) == 40


def test_streamed_calls_rows_without_backend_time_and_estimated_tokens_never_enter_a_fit():  # P7
    good = _linear(30)
    streamed = [*_linear(40, "s", verify_mode="waived_stream"),
                *_linear(40, "s", start_ms=1, verify_mode="incremental")]
    old = _linear(40, "o")
    for r in old:
        r.row.pop("backend_ms")
    estimated = _linear(40, "x", prompt_tokens=0, routing_tokens=900)
    sets = fit_sets([*good, *streamed, *old, *estimated])
    assert set(sets) == {"e"}
    # A streamed row still keeps its own recorded service time.
    assert service_time(streamed[0], "current", {}, endpoint_fits(good)) == (150, "recorded")


# --- where the fit applies -------------------------------------------------------------

def _moved_world(n_moved: int = 20, c_moved=None) -> list[RowResult]:
    """`e` serves 40 calls on the line 100 + 5c; app-b's calls on `f` (a
    different endpoint, no backend time) move to `e` in the proposed arm."""
    rows = _linear(40)
    c_moved = c_moved or [150] * n_moved
    for i, c in enumerate(c_moved):
        r = _call(i, "f", at_ms=7_000 + 20_000 * i, c=c, backend=999, app="app-b", moved_to="e")
        r.row.pop("backend_ms")
        rows.append(r)
    return rows


def test_a_moved_row_gets_the_fitted_time_at_its_own_completion_count():
    rows = _moved_world()
    fits = endpoint_fits(rows)
    assert set(fits) == {"e"}                       # never borrowed by `f`
    moved = rows[-1]
    assert service_time(moved, "proposed", {"e": 575}, fits) == (850, "endpoint_fit")
    # Where it was recorded, its own latency (no `backend_ms` on it).
    assert service_time(moved, "current", {}, fits) == (999 + GATE_MS, "recorded")
    block = capacity_block(rows, _plan(e={"max_concurrency": 1.0}))
    e = block["endpoints"]["e"]
    assert e["proposed"]["service_time_sources"] == {
        "recorded": 40, "endpoint_fit": 20, "endpoint_mean": 0, "replay": 0, "asserted": 0}
    assert e["current"]["service_time_sources"]["endpoint_fit"] == 0
    assert e["proposed"]["fit_clamped_rows"] == 0 and e["proposed"]["fit_clamped_share"] == 0
    assert e["current"]["fit_clamped_share"] is None
    assert block["service_fits"]["e"]["used"] is True
    assert "f" not in block["service_fits"]


def test_an_endpoint_without_a_fit_set_keeps_its_mean_and_borrows_no_fit():
    """`g` served calls written before `backend_ms`; `e`'s calls move there.
    `e` has a fit, `g` has none, so the moved rows get `g`'s mean."""
    rows = _linear(40, moved_to="g")
    for i in range(10):
        r = _call(i, "g", at_ms=3_000 + 20_000 * i, c=50, backend=2000, app="app-b")
        r.row.pop("backend_ms")
        rows.append(r)
    block = capacity_block(rows, _plan())
    assert set(block["service_fits"]) == {"e"}
    g = block["endpoints"]["g"]["proposed"]
    assert g["service_time_sources"]["endpoint_mean"] == 40
    assert g["service_time_sources"]["endpoint_fit"] == 0
    assert "No service-time fit" not in "\n".join(capacity.fit_lines("g", block["endpoints"]["g"],
                                                                   block))


def test_a_routed_failure_row_gets_the_fit_in_the_current_arm_too():
    rows = _linear(40)
    failed = _call(0, "e", at_ms=5_000, c=80, backend=0, app="app-b", status="backend_failed",
                   chosen=None)
    failed.row.pop("backend_ms")
    block = capacity_block([*rows, failed], _plan())
    for arm in ("current", "proposed"):
        assert block["endpoints"]["e"][arm]["service_time_sources"]["endpoint_fit"] == 1


def test_a_completion_outside_the_fitted_range_is_clamped_and_counted():
    rows = _moved_world(c_moved=[5000] * 10 + [150] * 10)
    fit = endpoint_fits(rows)["e"]
    assert fit.predict(5000) == fit.predict(199) == 100 + 5 * 199
    assert fit.predict(0) == fit.predict(10) == 150
    e = capacity_block(rows, _plan())["endpoints"]["e"]["proposed"]
    assert e["fit_clamped_rows"] == 10
    assert e["fit_clamped_share"] == pytest.approx(10 * 1095 / (10 * 1095 + 10 * 850))


def test_a_failure_row_is_fitted_at_the_estimate_and_not_counted_as_clamped():         # M3
    """A `backend_failed` row has no completion count: replay costs it at the
    router's output estimate (here 32,000, a `max_tokens`), so the fit clamps it
    to the top of the range. That is not a recorded size understated, so it is
    counted apart and the clamped-share sentence does not claim it."""
    rows = _linear(40)
    failed = _call(0, "e", at_ms=5_000, c=0, backend=0, app="app-b", status="backend_failed",
                   chosen=None, prompt_tokens=0, routing_tokens=900)
    failed.row.pop("backend_ms")
    failed = dataclasses.replace(failed, current=_arm("e", 32_000), proposed=_arm("e", 32_000))
    block = capacity_block([*rows, failed], _plan())
    arm = block["endpoints"]["e"]["current"]
    assert arm["service_time_sources"]["endpoint_fit"] == 1
    assert arm["service_time_ms"]["max"] == 100 + 5 * 199           # the top of the range
    assert arm["fit_estimated_rows"] == 1
    assert arm["fit_clamped_rows"] == 0 and arm["fit_clamped_share"] == 0
    text = render_capacity_section(block)
    assert "They are given the time at the edge of that range" not in text
    assert ("1 row(s) given a fitted service time here in the current arm have no backend "
            "completion count (a request recorded as failed, or one served with no reported usage): each is fitted at RouteForge's "
            "output estimate, often the request's `max_tokens`, so it usually sits at the top "
            "of the fitted range.") in text


def test_service_time_is_conserved_with_fitted_rows():                                # M5 (C3)
    """Every millisecond `arm_load` gives a fitted row lands in a bucket or in
    `after_window`: the placement does not depend on where a time came from."""
    rng = random.Random(9)
    rows = _moved_world(c_moved=[rng.randrange(0, 400) for _ in range(30)])
    for bucket_seconds in (1, 10, 60):
        for arm in ("current", "proposed"):
            for load in arm_load(rows, arm, bucket_seconds=bucket_seconds,
                                 last_bucket=None).values():
                placed = sum(cell[capacity.SERVICE_MS] for per in load.cells.values()
                             for cell in per.values()) + sum(load.after_window.values())
                assert placed == load.service_ms
    load = arm_load(rows, "proposed", bucket_seconds=60)["e"]
    assert load.sources["endpoint_fit"] == 30 and load.fit_ms > 0


def test_p5_a_larger_completion_never_gets_a_shorter_time():                          # P5
    rng = random.Random(5)
    rows = [_call(i, "e", at_ms=20_000 * i, c=c, backend=200 + 4 * c + rng.randrange(-60, 60))
            for i, c in enumerate(rng.randrange(0, 400) for _ in range(80))]
    fit = endpoint_fits(rows)["e"]
    assert fit.used
    times = [fit.predict(c) for c in range(-10, 1000)]
    assert times == sorted(times)


def test_p4_an_asserted_latency_still_wins():                                         # P4
    rows = _moved_world()
    moved = dataclasses.replace(rows[-1], proposed=_arm("e", 150, latency=4321.0,
                                                         source="proposal"))
    assert service_time(moved, "proposed", {}, endpoint_fits(rows)) == (4321, "asserted")


def test_p2_the_fit_preserves_the_mean_when_the_moved_mix_is_the_fitted_mix():        # P2
    """OLS reproduces the fit set's total exactly when the rows given the
    fit have the same completion counts: Fraction equality, no tolerance."""
    rng = random.Random(2)
    cs = [rng.randrange(20, 300) for _ in range(70)]
    rows = [_call(i, "e", at_ms=20_000 * i, c=c, backend=150 + 6 * c + rng.randrange(-80, 80))
            for i, c in enumerate(cs)]
    fit = endpoint_fits(rows)["e"]
    assert fit.used
    assert sum(fit.exact(c) for c in cs) == sum(r.row["backend_ms"] for r in rows)


def test_p1_the_block_does_not_depend_on_row_order():                                 # P1
    rng = random.Random(1)
    rows = [_call(i, "e", at_ms=rng.randrange(0, 3_600_000), c=c,
                  backend=100 + 5 * c + rng.randrange(-50, 50))
            for i, c in enumerate(rng.randrange(0, 300) for _ in range(60))]
    rows += [_call(i, "f", at_ms=rng.randrange(0, 3_600_000), c=rng.randrange(0, 900),
                   backend=700, app="app-b", moved_to="e") for i in range(40)]
    plan = _plan(e={"max_concurrency": 1.0, "output_tokens_per_minute": 100.0})
    first = capacity_block(rows, plan)
    assert first["service_fits"]["e"]["used"]
    for _ in range(60):
        rng.shuffle(rows)
        assert capacity_block(rows, plan) == first


def test_p3_a_no_op_proposal_leaves_both_arms_identical():                            # P3
    rows = [dataclasses.replace(r, proposed=r.current) for r in _moved_world()]
    block = capacity_block(rows, _plan(e={"max_concurrency": 1.0}, f={"max_concurrency": 1.0}))
    for entry in block["endpoints"].values():
        assert entry["current"] == entry["proposed"]


def test_p6_every_fit_rejected_gives_todays_figures(monkeypatch):                     # P6
    """A rejected fit is never used: the endpoint figures are what they are
    with no fit at all, and only the fit's own record is added."""
    rows = _moved_world()
    for r in rows[:40]:
        r.row["backend_ms"] = 3000 - 10 * r.row["completion_tokens"]        # negative slope
    plan = _plan(e={"max_concurrency": 1.0})
    block = capacity_block(rows, plan)
    assert block["service_fits"]["e"]["rejected"] == "negative_slope"
    monkeypatch.setattr(capacity, "endpoint_fits", lambda results: {})
    today = capacity_block(rows, plan)
    assert "service_fits" not in today
    for slug, entry in block["endpoints"].items():
        for arm, figures in entry.items():
            assert figures["service_time_sources"].pop("endpoint_fit") == 0
            assert figures.pop("fit_clamped_rows") == 0
            assert figures.pop("fit_estimated_rows") == 0
            assert figures.pop("fit_clamped_share") is None
            assert figures == today["endpoints"][slug][arm]


# --- synthetic streams with known truth (§2.5) -------------------------------------

FAST, SLOW = (150, 3), (150, 12)      # (intercept ms, ms per completion token)


def _poisson_starts(rng: random.Random, rate: float, hours: float) -> list[int]:
    t, out = 0.0, []
    while True:
        t += rng.expovariate(rate)
        if t >= hours * 3600:
            return out
        out.append(round(t * 1000))


def _truth_world(seed: int, *, long_mu: float = math.log(400), clip: bool = True,
                 congested: bool = False):
    """Two endpoints. App S (short completions, lognormal around 120 tokens)
    is served on `slow`; app L (long, around 400) is served on `fast` and the
    proposed arm moves it to `slow`. Backend time is `a + b*c` with 5% noise.
    Returns `(rows, true service time of every L row on slow)`."""
    rng = random.Random(seed)
    rows, truth = [], {}
    short = []
    for i, at in enumerate(_poisson_starts(rng, 0.05, 4)):
        c = min(max(round(rng.lognormvariate(math.log(120), 0.7)), 8), 1500)
        a, b = SLOW
        if congested and (at // 1_800_000) % 2:          # every other half hour is busy
            b = 20
        backend = max(0, round((a + b * c) * rng.gauss(1, 0.05)))
        short.append(c)
        rows.append(_call(i, "slow", at_ms=at, c=c, backend=backend, app="S"))
    low, high = min(short), max(short)
    for i, at in enumerate(_poisson_starts(rng, 0.1, 4)):
        c = round(rng.lognormvariate(long_mu, 0.3))
        if clip:
            c = min(max(c, low), high)
        backend = max(0, round((FAST[0] + FAST[1] * c) * rng.gauss(1, 0.05)))
        r = _call(i, "fast", at_ms=at, c=c, backend=backend, app="L", moved_to="slow")
        truth[r.row["request_id"]] = SLOW[0] + SLOW[1] * c
        rows.append(r)
    return rows, truth


def _true_mean_window(rows: list[RowResult], truth: dict[str, int], bucket_ms: int = 60_000):
    """The proposed arm's time-average concurrency on `slow`, outside the
    engine: S rows at their recorded backend time, L rows at the time slow
    would take, each clipped to the window (first arrival's bucket to the
    last recorded end's bucket)."""
    starts = {r.row["request_id"]: capacity.started_ms(r.row) for r in rows}
    first = min(starts.values()) // bucket_ms
    last = max((capacity.written_ms(r.row) - 1) // bucket_ms for r in rows)
    lo, hi = first * bucket_ms, (last + 1) * bucket_ms
    busy = 0
    for r in rows:
        rid = r.row["request_id"]
        service = truth.get(rid, r.row["backend_ms"])
        busy += max(0, min(starts[rid] + service, hi) - max(starts[rid], lo))
    return busy / (hi - lo)


def _slow_mean_window(rows) -> tuple[dict, float]:
    block = capacity_block(rows, _plan(slow={"max_concurrency": 4.0}))
    return block, block["endpoints"]["slow"]["proposed"]["demand"]["concurrency"]["mean_window"]


@pytest.mark.parametrize("seed", [11, 12, 13])
def test_a_long_completion_app_moved_to_a_slow_endpoint(seed, monkeypatch):
    """§2.5: the fit's time-average on the destination is within 3% of the
    truth; the endpoint mean's is far low (50-54% low on these seeds)."""
    rows, truth = _truth_world(seed)
    expected = _true_mean_window(rows, truth)
    block, fitted = _slow_mean_window(rows)
    fit = block["service_fits"]["slow"]
    assert fit["used"] and fit["ms_per_completion_token"] == pytest.approx(12, rel=0.05)
    assert block["endpoints"]["slow"]["proposed"]["fit_clamped_rows"] == 0
    assert abs(fitted / expected - 1) < 0.03
    monkeypatch.setattr(capacity, "endpoint_fits", lambda results: {})
    _, with_mean = _slow_mean_window(rows)
    assert with_mean / expected - 1 < -0.30


def test_a_congested_stream_the_fit_absorbs_the_level():
    """A per-token rate that rises with load (12 ms calm, 20 ms busy): the
    fit is one line across both, so it carries a blended rate, not the rate
    the moved rows' extra load would cause. The caveat says recorded time
    includes waiting in the endpoint."""
    rows, _ = _truth_world(21, congested=True)
    block = capacity_block(rows, _plan(slow={"max_concurrency": 4.0}))
    fit = block["service_fits"]["slow"]
    assert fit["used"] and 12 < fit["ms_per_completion_token"] < 20
    assert "any time the request waited in the endpoint's own" in render_capacity_section(block)


def test_outside_the_fitted_range_the_clamp_understates():
    rows, truth = _truth_world(31, long_mu=math.log(4000), clip=False)
    expected = _true_mean_window(rows, truth)
    block, fitted = _slow_mean_window(rows)
    slow = block["endpoints"]["slow"]["proposed"]
    assert slow["fit_clamped_share"] >= 0.9
    assert fitted < expected * 0.9
    text = render_capacity_section(block)
    assert ("of the proposed arm's fitted service time here is from rows with more or fewer "
            "completion tokens than any call this endpoint served. They are given the time at "
            "the edge of that range, so a longer request's service time is understated.") in text


# --- report text ---------------------------------------------------------------------

def test_the_report_states_the_fit_its_check_and_the_assumption_once():
    rows = _moved_world()
    text = render_capacity_section(capacity_block(rows, _plan(e={"max_concurrency": 1.0})))
    assert ("Service time of rows moved here (or recorded as failed) is fitted from this "
            "endpoint's own served calls: 100 ms + 5 ms per completion token (40 calls, "
            "completions 10-199; fitted on the earlier half of the export and checked on the "
            "later half, its mean error was 0 ms; the earlier half's mean's, ") in text
    assert "Rows given it: current 0, proposed 20." in text
    assert text.count(capacity.FIT_ASSUMPTION_NOTE) == 1
    assert ("otherwise, where the endpoint's own served calls support it, a straight-line fit of "
            "their backend time on completion tokens, else that endpoint's mean recorded "
            "latency") in " ".join(capacity.CAPACITY_CAVEAT.split("\n"))


def test_a_rejected_fit_is_named():
    rows = _linear(29)
    text = render_capacity_section(capacity_block(rows, _plan()))
    assert "No service-time fit for e (too_few_rows); moved rows get its mean." in text
    assert capacity.FIT_ASSUMPTION_NOTE not in text


def test_no_new_key_or_sentence_ranks_or_prescribes():
    rows, _ = _truth_world(41, long_mu=math.log(4000), clip=False)
    block = capacity_block(rows, _plan(slow={"max_concurrency": 4.0,
                                             "output_tokens_per_minute": 10.0}))
    words = keys_of(block) + list(capacity.FIT_REJECTIONS)
    assert not [w for w in words if any(b in w.lower() for b in CAPACITY_BANNED)]
    new_text = "\n".join([capacity.FIT_ASSUMPTION_NOTE,
                          *capacity.fit_lines("slow", block["endpoints"]["slow"], block),
                          *capacity._arm_notes("proposed", block["endpoints"]["slow"]["proposed"])])
    assert not [b for b in CAPACITY_BANNED if b in new_text.lower()]


# --- item 6: output tokens that run past their arrival bucket ----------------------

def _generations(service_ms: int, n: int = 600) -> list[RowResult]:
    """One call a minute, each at a different second of its minute."""
    return [_call(i, "e", at_ms=60_000 * i + (7919 * i) % 60_000, c=100, backend=service_ms)
            for i in range(n)]


@pytest.mark.parametrize("service_ms,low,high", [(120_000, 0.99, 1.0), (500, 0.005, 0.015)])
def test_the_spanning_share_of_output_tokens(service_ms, low, high):
    block = capacity_block(_generations(service_ms),
                           _plan(e={"output_tokens_per_minute": 1000.0}))
    share = block["endpoints"]["e"]["current"]["output_tokens_spanning_share"]
    assert low <= share <= high


def test_the_spanning_share_is_only_beside_a_stated_output_limit():
    """Item 6 approach A (`test_capacity_token_spread.py`) spreads the
    output tokens against a stated limit; only output-token figures and the
    spread's own keys differ from a run without that limit."""
    rows = _generations(120_000)
    stated = capacity_block(rows, _plan(e={"max_concurrency": 4.0,
                                           "output_tokens_per_minute": 1000.0}))
    plain = capacity_block(rows, _plan(e={"max_concurrency": 4.0}))
    assert "output_tokens_spanning_share" not in plain["endpoints"]["e"]["current"]
    text = render_capacity_section(stated)
    for arm in ("current", "proposed"):
        figures = stated["endpoints"]["e"][arm]
        assert figures.pop("output_tokens_spanning_share") == 1.0
        for key in ("output_tokens_moved_share", "output_tokens_after_window",
                    "output_tokens_after_window_share"):
            figures.pop(key)
        figures["limits"].pop("output_tokens_per_minute")
        figures["demand"].pop("output_tokens_per_minute")
        plain["endpoints"]["e"][arm]["demand"].pop("output_tokens_per_minute")
        assert figures == plain["endpoints"]["e"][arm]
    assert ("**Note:** 100.0% of this endpoint's output tokens in the current arm are from "
            "requests that run past the bucket they arrived in; ") in text


def test_the_spanning_share_under_a_tenth_prints_nothing():
    text = render_capacity_section(capacity_block(
        _generations(500), _plan(e={"output_tokens_per_minute": 1000.0})))
    assert "run past the bucket they arrived in" not in text


def test_arm_load_defaults_to_the_fits_of_its_own_rows():
    rows = _moved_world()
    load = arm_load(rows, "proposed", bucket_seconds=60)["e"]
    assert load.sources["endpoint_fit"] == 20 and load.fit_ms == 20 * 850
    assert isinstance(endpoint_fits(rows)["e"], ServiceFit)
