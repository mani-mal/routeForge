"""B66 item 8: the difference-array accumulation of service time.

`arm_load` used to spread a row's service time by stepping through every
bucket it ran through -- O(service time / bucket length) per row. It now adds
the two partial buckets exactly and records the run of FULL buckets between
them as a `+1` / `-1` pair, taken as a running sum once per endpoint and
application. These tests hold it to the old stepping: the same cells, the
same milliseconds after the window, for random rows (conservation C3 and
row-order independence C2 included), and that one long request no longer
costs a step per bucket.
"""
from __future__ import annotations

import random
from datetime import timedelta

import pytest

from app.eval import capacity
from app.eval.capacity import (REQUESTS, SERVICE_MS, OUTPUT_TOKENS, TOKENS, EndpointLoad,
                               arm_load, arrival_ms, endpoint_means, service_time)
from app.eval.simulate import replay_tokens
from tests.eval.sim_fixtures import make_row
from tests.eval.test_capacity import T0, arm_on
from app.eval.simulate import RowResult


def stepping_arm_load(results, arm, *, bucket_seconds, last_bucket=None, means=None):
    """The accumulation as it was before B66 item 8, verbatim: a step per
    bucket a request runs through. The reference the new one must equal."""
    means = endpoint_means(results) if means is None else means
    bucket_ms = bucket_seconds * 1000
    loads: dict[str, EndpointLoad] = {}
    for r in results:
        result = getattr(r, arm)
        if result.outcome != "routed":
            continue
        start = arrival_ms(r.row)
        if start is None:
            continue
        app_id = r.row["application_id"]
        load = loads.setdefault(result.model, EndpointLoad())
        service, source = service_time(r, arm, means)
        load.rows += 1
        load.sources[source] += 1
        load.service_ms += service
        load.service_max_ms = max(load.service_max_ms, service)
        if source == "replay":
            load.replay_ms += service
            load.replay_sources.add(result.latency_source or "unknown")
        if replay_tokens(r.row)[2]:
            load.estimated_token_rows += 1
        completion = result.completion_tokens or 0
        bucket = start // bucket_ms
        arrived = load.cell(bucket, app_id)
        arrived[REQUESTS] += 1
        arrived[TOKENS] += (result.prompt_tokens or 0) + completion
        arrived[OUTPUT_TOKENS] += completion
        end = start + service
        while bucket * bucket_ms < end:
            overlap = min(end, (bucket + 1) * bucket_ms) - max(start, bucket * bucket_ms)
            if last_bucket is not None and bucket > last_bucket:
                load.after_window[app_id] = load.after_window.get(app_id, 0) + overlap
            else:
                load.cell(bucket, app_id)[SERVICE_MS] += overlap
            bucket += 1
    return loads


def _comparable(loads: dict[str, EndpointLoad]) -> dict:
    """Everything an `EndpointLoad` holds, in a form `==` compares exactly:
    cells as sorted (bucket, app, the four integers) -- the integers only, so
    a cell layout with extra slots compares on the four that existed."""
    out = {}
    for slug, load in loads.items():
        cells = sorted((b, app, tuple(cell[:4])) for b, per_app in load.cells.items()
                       for app, cell in per_app.items())
        out[slug] = {"cells": cells, "after": dict(sorted(load.after_window.items())),
                     "rows": load.rows, "sources": dict(load.sources),
                     "service_ms": load.service_ms, "max": load.service_max_ms,
                     "replay_ms": load.replay_ms, "replay": sorted(load.replay_sources)}
    return out


def _random_rows(rng: random.Random, n: int) -> list[RowResult]:
    """`n` rows on two endpoints and three apps, arrivals over two hours to the
    millisecond, service times from 0 ms to several hours (most short, some
    landing exactly on a bucket boundary), a few with an unusable latency."""
    arms = {"e": arm_on("e", 6000.0, "observed"), "f": arm_on("f", 2500.0, "observed")}
    out = []
    for i in range(n):
        arrival = rng.randrange(0, 2 * 3600 * 1000)
        kind = rng.random()
        if kind < 0.05:
            service = 0
        elif kind < 0.15:
            service = rng.choice((1, 999, 1000, 1001, 60_000, 120_000))
        elif kind < 0.25:
            service = rng.randrange(0, 4 * 3600 * 1000)
        else:
            service = rng.randrange(0, 90_000)
        latency: float | None = float(service)
        if rng.random() < 0.03:
            latency = -5.0
        slug = rng.choice("ef")
        chosen = rng.choice((slug, slug, "other"))
        written = T0 + timedelta(milliseconds=arrival + service)
        row = make_row(f"r{i}", rng.choice(("app-a", "app-b", "app-c")),
                       ts=written.isoformat(), latency_ms=latency,
                       attempts=[chosen], chosen=chosen)
        out.append(RowResult(row, arms[slug], arms["f" if slug == "e" else "e"]))
    return out


@pytest.mark.parametrize("seed", range(12))
@pytest.mark.parametrize("bucket_seconds", [1, 7, 60, 3600])
def test_the_difference_array_equals_the_old_stepping(seed, bucket_seconds):
    rng = random.Random(seed)
    results = _random_rows(rng, 120)
    for arm in ("current", "proposed"):
        for last in (None, (T0.timestamp() * 1000 + 3600 * 1000) // (bucket_seconds * 1000)):
            last = None if last is None else int(last)
            assert _comparable(arm_load(results, arm, bucket_seconds=bucket_seconds,
                                        last_bucket=last)) == \
                _comparable(stepping_arm_load(results, arm, bucket_seconds=bucket_seconds,
                                              last_bucket=last))


@pytest.mark.parametrize("seed", range(5))
def test_c3_c2_conserved_and_independent_of_row_order(seed):
    rng = random.Random(1000 + seed)
    results = _random_rows(rng, 200)
    loads = arm_load(results, "current", bucket_seconds=60)
    for load in loads.values():
        placed = sum(c[SERVICE_MS] for per in load.cells.values() for c in per.values())
        assert placed + sum(load.after_window.values()) == load.service_ms      # C3
    shuffled = results[:]
    rng.shuffle(shuffled)
    assert _comparable(arm_load(shuffled, "current", bucket_seconds=60)) == _comparable(loads)


def test_one_long_request_is_not_a_step_per_bucket(monkeypatch):
    """A day of service time in 1 s buckets: 86,400 buckets in service. The
    cell for every one is still written (each is a bucket of the window), but
    per ROW the work is O(1): the row adds its two partial buckets and one
    run; no loop over buckets runs per row."""
    row = make_row("long", "app-a", ts=(T0 + timedelta(days=1, milliseconds=250)).isoformat(),
                   latency_ms=86_400_000.0, attempts=["e"], chosen="e")
    arm = arm_on("e", 6000.0, "observed")
    results = [RowResult(row, arm, arm)] * 50
    calls = {"n": 0}
    real = capacity._place

    def counting(*args, **kw):
        calls["n"] += 1
        return real(*args, **kw)

    monkeypatch.setattr(capacity, "_place", counting)
    load = arm_load(results, "current", bucket_seconds=1)["e"]
    # Two partial buckets per row, never one call per bucket.
    assert calls["n"] <= 2 * len(results)
    assert len(load.cells) == 86_401
    assert sum(c[SERVICE_MS] for per in load.cells.values() for c in per.values()) \
        == 50 * 86_400_000
