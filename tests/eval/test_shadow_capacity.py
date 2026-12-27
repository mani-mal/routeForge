"""B66 item 4: the load each shadow-price relaxation puts on the endpoints
(design §3.3, validation §3.4).

Synthetic rows only. The world: four applications on three on-prem endpoints.

- `app-a` is pinned to `local-mid` (`allowed_models`); relaxing it moves its
  cheap rows onto `local-cheap` -- an operational relaxation that loads an
  endpoint other applications share;
- `app-b` runs on `local-cheap`;
- `app-c` sends high-risk rows, floored to `local-big`; relaxing the risk
  floor (a protection) moves them onto `local-cheap` -- the case owner
  decision D4 keeps out of the load table;
- `app-d` is pinned to the frontier tier (`allowed_tiers`); relaxing it moves
  its rows from `local-big` onto `local-cheap`.
"""
from __future__ import annotations

import asyncio
import json
import random
from datetime import timedelta

import pytest

from app.eval.capacity import (NO_RANGE_NOTE, NO_REMEDY_NOTE, PROPOSAL_SOURCE_NOTE,
                               SOURCE_PROPOSAL, CapacityPlan, LoadCache, LoadCacheMismatch,
                               arm_load, capacity_block, caveat_lines, demand_differs,
                               shadow_plan, window_lines)
from app.eval.outcomes import _round6
from app.eval.shadow import (LOAD_CAVEAT_ABOVE, LOAD_TABLE_NOTE, PROTECTION_LOAD_NOTE,
                             REPLAY_CAUTION, render_shadow_section, shadow_prices)
from app.eval.simulate import RowResult, simulate
from app.eval.uncertainty import UncertaintyPlan
from app.policy.core import SECURITY_IDS
from tests.eval.sim_fixtures import (
    BASE_SETTINGS,
    app_entry,
    make_snapshot,
    onboarded_row,
)
from tests.eval.test_capacity import CAPACITY_BANNED, T0, keys_of, traffic
from tests.eval.test_capacity_report import unpaired_peaks

P = "routeforge.policy-proposal/v1"
#: A stated limit on every endpoint, so isolation can be checked on each.
LIMITS = {"local-cheap": {"max_concurrency": 2.0},
          "local-mid": {"requests_per_minute": 10.0},
          "local-big": {"tokens_per_minute": 1_000_000.0}}


def world() -> dict:
    return make_snapshot(
        onboarded=[onboarded_row("local-cheap", "cheap"), onboarded_row("local-mid", "mid"),
                   onboarded_row("local-big", "frontier")],
        apps=[app_entry("app-a", allowed_models=["local-mid"]), app_entry("app-b"),
              app_entry("app-c"), app_entry("app-d", allowed_tiers=["frontier"])])


def rows() -> list[dict]:
    """12 minutes, two requests a minute per application. `app-b` takes
    6 s on `local-cheap`; the others are recorded on their baseline endpoints."""
    pattern = [2] * 12
    return (traffic(pattern, app="app-a", latency_ms=2000.0, attempts=["local-mid"],
                    chosen="local-mid")
            + traffic(pattern, app="app-b", latency_ms=6000.0)
            + traffic(pattern, app="app-c", latency_ms=9000.0, attempts=["local-big"],
                      chosen="local-big", detected_entity_types=["US_SSN"], risk_class="high")
            + traffic(pattern, app="app-d", latency_ms=9000.0, attempts=["local-big"],
                      chosen="local-big"))


def run(records, snapshot, **kw) -> dict:
    return asyncio.run(shadow_prices(records, snapshot, base=BASE_SETTINGS, **kw))


def entry(block, requirement, app):
    found = [c for c in block["constraints"]
             if c["requirement"] == requirement and c["scope"] == {"app": app}]
    assert len(found) == 1, (requirement, app, [c["requirement"] for c in block["constraints"]])
    return found[0]


def without_capacity(block: dict) -> dict:
    block = json.loads(json.dumps(block))
    block.pop("capacity", None)
    for c in block["constraints"]:
        c.pop("capacity", None)
    return block


@pytest.fixture(scope="module")
def blocks():
    plain = run(rows(), world())
    loaded = run(rows(), world(), capacity=CapacityPlan(limits=LIMITS))
    return plain, loaded


# --- the world binds the relaxations the tests rely on -------------------------------

def test_the_world_has_binding_relaxations_of_both_kinds(blocks):
    _, loaded = blocks
    a = entry(loaded, "allowed_models", "app-a")
    c = entry(loaded, "risk_floor", "app-c")
    d = entry(loaded, "allowed_tiers", "app-d")
    assert not a["security"] and not d["security"] and c["security"]
    assert a["moves"] == [{"from": "local-mid", "to": "local-cheap", "count": 24}]
    assert c["moves"][0]["to"] == "local-cheap" and d["moves"][0]["to"] == "local-cheap"


# --- order invariance and byte identity (§3.4) ------------------------------------------

def test_capacity_changes_no_price_no_count_and_no_order(blocks):
    plain, loaded = blocks
    assert without_capacity(loaded) == plain
    assert [(c["requirement"], c["scope"]) for c in loaded["constraints"]] == [
        (c["requirement"], c["scope"]) for c in plain["constraints"]]
    assert set(loaded) - set(plain) == {"capacity"}


def test_without_capacity_the_block_and_the_section_are_what_they_were(blocks):
    plain, _ = blocks
    assert "capacity" not in plain and not any("capacity" in c for c in plain["constraints"])
    text = render_shadow_section(plain)
    assert "Load under each relaxation" not in text
    assert render_shadow_section(plain, capacity_caveat=False) == text


# --- what is computed ------------------------------------------------------------------

def test_hand_computed_load_of_an_operational_relaxation(blocks):
    """Baseline `local-cheap`: `app-b`'s 24 rows x 6 s over a 12-bucket
    window = 0.2 in flight on average, 0.1 of a stated 2. Relaxing `app-a`'s
    `allowed_models` adds its 24 rows there, each at `local-cheap`'s mean
    (6 s, from `app-b`'s rows): 0.4 in flight, 0.2 of 2. Each busy minute
    holds two rows of each application, so every bucket is at its mean."""
    _, loaded = blocks
    head = loaded["capacity"]
    assert head["window"]["buckets"] == 12 and head["window_too_short"] is False
    load = entry(loaded, "allowed_models", "app-a")["capacity"]
    cheap = load["endpoints"]["local-cheap"]["max_concurrency"]
    assert cheap["baseline"] == {"peak": 0.1, "p95": 0.1, "mean_window": 0.1,
                                 "buckets_over_share": 0.0}
    assert cheap["variant"] == {"peak": 0.2, "p95": 0.2, "mean_window": 0.2,
                                "buckets_over_share": 0.0}
    # `local-mid` loses app-a's two requests a minute: 20% of 10 a minute -> 0.
    mid = load["endpoints"]["local-mid"]["requests_per_minute"]
    assert mid["baseline"]["mean_window"] == 0.2 and mid["variant"]["mean_window"] == 0.0
    assert head["baseline"]["endpoint"] == "local-mid"
    assert load["variant"]["endpoint"] == "local-cheap" and load["variant"]["utilisation"] == 0.2


def test_isolation_an_untouched_endpoint_is_not_listed_and_its_load_is_equal(blocks):
    _, loaded = blocks
    load = entry(loaded, "allowed_models", "app-a")["capacity"]
    assert set(load["endpoints"]) == {"local-cheap", "local-mid"}      # never local-big
    # And directly, on the exact integer cells: local-big is the same in both arms.
    plan = CapacityPlan(limits=LIMITS)
    results = asyncio.run(simulate(rows(), world(),
                                   {"schema": P, "apps": {"app-a": {"allowed_models": None}}},
                                   base=BASE_SETTINGS))[0]
    loads = {arm: arm_load(results, arm, bucket_seconds=plan.bucket_seconds)
             for arm in ("current", "proposed")}
    assert not demand_differs(loads["current"].get("local-big"), loads["proposed"].get("local-big"))
    assert demand_differs(loads["current"].get("local-cheap"),
                          loads["proposed"].get("local-cheap"))


def test_two_code_paths_agree_for_an_app_local_edit(blocks):
    """The shadow `variant` is the `proposed` peak of a `--proposal` run of
    the same edit. (Not for `risk_floor` or `raw_sensitive`: their global
    edit is priced on one application's rows here, and a proposal
    re-simulates every row.)"""
    _, loaded = blocks
    plan = CapacityPlan(limits=LIMITS)
    for requirement, app, edit in (("allowed_models", "app-a", {"allowed_models": None}),
                                   ("allowed_tiers", "app-d", {"allowed_tiers": None})):
        body = {"schema": P, "apps": {app: edit}}
        results, excluded = asyncio.run(simulate(rows(), world(), body, base=BASE_SETTINGS))
        block = _round6(capacity_block(results, plan, body, excluded=excluded))
        load = entry(loaded, requirement, app)["capacity"]
        assert load["variant"] == block["peak"]["proposed"]
        assert loaded["capacity"]["baseline"] == block["peak"]["current"]
        for slug, limits in load["endpoints"].items():
            for limit, pair in limits.items():
                for arm, side in (("current", "baseline"), ("proposed", "variant")):
                    figures = block["endpoints"][slug][arm]["limits"][limit]
                    assert pair[side] == {key: figures[key] for key in pair[side]}


def test_two_code_paths_agree_for_an_endpoint_allowlist_and_a_cost_cap():
    """Review M4. `endpoint_app_allowlist` re-simulates every row and its edit
    is the endpoint's, so a proposal of the same edit agrees exactly; so
    does an app-local `max_cost_usd_per_request`. Not covered, by
    construction: `requested_model` (a row transform no proposal can
    express), and `risk_floor` / `raw_sensitive` (security: no load, and a
    global edit priced on one application's rows)."""
    snapshot = make_snapshot(
        onboarded=[onboarded_row("local-cheap", "cheap", allowed_app_ids=["app-b"]),
                   onboarded_row("local-mid", "mid"), onboarded_row("local-big", "frontier")],
        apps=[app_entry("app-a"), app_entry("app-b"),
              app_entry("app-e", max_cost_usd_per_request=1e-9)])
    records = (traffic([2] * 12, app="app-a", latency_ms=2000.0, attempts=["local-mid"],
                       chosen="local-mid")
               + traffic([2] * 12, app="app-b", latency_ms=6000.0)
               + traffic([1] * 12, app="app-e", latency_ms=3000.0, attempts=["local-mid"],
                         chosen="local-mid"))
    plan = CapacityPlan(limits=LIMITS)
    block = run(records, snapshot, capacity=plan)
    cases = [
        ([c for c in block["constraints"] if c["requirement"] == "endpoint_app_allowlist"
          and c["scope"] == {"endpoint": "local-cheap"}],
         {"endpoints": {"update": {"local-cheap": {"allowed_app_ids": None}}}}),
        ([c for c in block["constraints"] if c["requirement"] == "max_cost_usd_per_request"
          and c["scope"] == {"app": "app-e"}],
         {"apps": {"app-e": {"max_cost_usd_per_request": 1e12}}}),
    ]
    for found, edit in cases:
        assert len(found) == 1, (edit, [(c["requirement"], c["scope"])
                                        for c in block["constraints"]])
        body = {"schema": P, **edit}
        results, excluded = asyncio.run(simulate(records, snapshot, body, base=BASE_SETTINGS))
        expected = _round6(capacity_block(results, plan, body, excluded=excluded))
        load = found[0]["capacity"]
        assert load["endpoints"], edit
        assert load["variant"] == expected["peak"]["proposed"]
        for slug, limits in load["endpoints"].items():
            for limit, pair in limits.items():
                figures = expected["endpoints"][slug]["proposed"]["limits"][limit]
                assert pair["variant"] == {key: figures[key] for key in pair["variant"]}


def test_a_cache_reused_across_different_inputs_raises():
    """Review M6: the cache's precondition is checked, not assumed."""
    plan = CapacityPlan(limits=LIMITS)
    body = {"schema": P, "apps": {"app-a": {"allowed_models": None}}}
    results, excluded = asyncio.run(simulate(rows(), world(), body, base=BASE_SETTINGS))
    cache = LoadCache()
    capacity_block(results, plan, None, excluded=excluded, reuse=cache)
    with pytest.raises(LoadCacheMismatch):
        capacity_block(results[1:], plan, None, excluded=excluded, reuse=cache)
    other = [RowResult(r.row, r.proposed, r.proposed) for r in results]
    with pytest.raises(LoadCacheMismatch):
        capacity_block(other, plan, None, excluded=excluded, reuse=cache)
    # Same rows, the same current arm objects, any proposed arm: allowed.
    again = [RowResult(r.row, r.current, r.current) for r in results]
    capacity_block(again, plan, None, excluded=excluded, reuse=cache)


def test_the_proposal_source_is_defined_where_it_is_printed():
    """Review M2: `proposal` is per endpoint, the merge per limit; one
    sentence says so wherever the label appears, and never elsewhere."""
    head = {"window": {"buckets": 1, "first_bucket": "a", "last_bucket": "b",
                       "arrival_buckets": 1},
            "rows": {"simulated": 1, "without_ts": 0, "unusable_latency": 0,
                     "excluded_not_counted": 0},
            "bucket_seconds": 60, "volume_scale": {"base": {}, "proposal": {}}}
    with_proposal = window_lines({**head, "limit_sources": {"local-cheap": SOURCE_PROPOSAL}})
    assert with_proposal.count(PROPOSAL_SOURCE_NOTE) == 1
    without = window_lines({**head, "limit_sources": {"local-cheap": "capacity_file"}})
    assert PROPOSAL_SOURCE_NOTE not in without


def test_a_security_entry_never_carries_a_load(blocks):
    _, loaded = blocks
    security = [c for c in loaded["constraints"] if c["security"]]
    assert security and all("capacity" not in c for c in security)
    assert all("capacity" in c for c in loaded["constraints"] if not c["security"])
    assert all(c["requirement"] in SECURITY_IDS for c in security)


def test_the_cache_gives_the_uncached_block():
    plan = CapacityPlan(limits=LIMITS)
    body = {"schema": P, "apps": {"app-a": {"allowed_models": None}}}
    results, excluded = asyncio.run(simulate(rows(), world(), body, base=BASE_SETTINGS))
    cache = LoadCache()
    first = capacity_block(results, plan, None, excluded=excluded, reuse=cache)
    again = capacity_block(results, plan, None, excluded=excluded, reuse=cache)
    assert first == again == capacity_block(results, plan, None, excluded=excluded)


def test_the_load_does_not_depend_on_row_order():
    plan = CapacityPlan(limits=LIMITS)
    shuffled = rows()
    random.Random(7).shuffle(shuffled)
    assert run(shuffled, world(), capacity=plan) == run(rows(), world(), capacity=plan)


# --- the plan over a proposal ----------------------------------------------------------

def test_shadow_plan_is_the_proposals_proposed_arm_in_both():
    plan = CapacityPlan(limits={"local-cheap": {"max_concurrency": 2.0}},
                        volume={"*": 2.0, "app-a": 3.0}, sources={"local-cheap": "capacity_file"})
    proposal = {"capacity": {"local-cheap": {"requests_per_minute": 9},
                             "local-mid": {"max_concurrency": 1}},
                "workload": {"volume_scale": 5, "apps": {"app-b": {"volume_scale": 7}}}}
    merged = shadow_plan(plan, proposal)
    assert merged.limits == {"local-cheap": {"max_concurrency": 2.0, "requests_per_minute": 9.0},
                             "local-mid": {"max_concurrency": 1.0}}
    assert merged.volume == {"*": 10.0, "app-a": 15.0, "app-b": 14.0}
    assert merged.sources == {"local-cheap": SOURCE_PROPOSAL, "local-mid": SOURCE_PROPOSAL}
    assert shadow_plan(plan, None) is plan
    # The product is the one `capacity_block` takes for its proposed arm.
    from app.eval.capacity import volume_for
    for app_id in ("app-a", "app-b", "app-z"):
        assert volume_for(merged.volume, app_id) == volume_for(plan.volume, app_id) * volume_for(
            {"*": 5.0, "app-b": 7.0}, app_id)


# --- too little data --------------------------------------------------------------------

def test_a_short_window_says_so_once_and_has_no_table():
    block = run(rows(), world(), capacity=CapacityPlan(limits=LIMITS, min_buckets=50))
    head = block["capacity"]
    assert head["window_too_short"] is True and head["baseline"] is None
    assert not any("capacity" in c for c in block["constraints"])
    text = render_shadow_section(block)
    assert "No load figure: window too short (12 of the 50 buckets needed)." in text
    assert "| requirement | scope | load" not in text and LOAD_TABLE_NOTE not in text


# --- the report ----------------------------------------------------------------------------

def _load_section(text: str) -> str:
    return text.split("### Load under each relaxation\n", 1)[1].split("\nNon-binding:", 1)[0]


def test_the_load_table_keeps_the_price_tables_rows_in_their_order(blocks):
    _, loaded = blocks
    text = render_shadow_section(loaded)
    price_rows = [line.split(" | ")[:2] for line in text.split("### Load under")[0].split("\n")
                  if line.startswith("| ") and not line.startswith("| requirement")]
    load_rows = [line.split(" | ")[:2] for line in _load_section(text).split("\n")
                 if line.startswith("| ") and not line.startswith("| requirement")]
    assert load_rows == price_rows and len(load_rows) == len(loaded["constraints"])


def test_the_load_table_text(blocks):
    _, loaded = blocks
    text = render_shadow_section(loaded)
    section = _load_section(text)
    assert section.split("\n")[1:1 + len(caveat_lines())] == caveat_lines()
    assert NO_REMEDY_NOTE in section
    assert section.count(LOAD_TABLE_NOTE) == 1
    assert section.count(PROTECTION_LOAD_NOTE) == 1
    assert ("| risk_floor | app:app-c | not shown (price of a protection) |") in section
    line = next(row for row in section.split("\n") if row.startswith("| allowed_models |"))
    assert line == (
        "| allowed_models | app:app-a | peak 20.0% / avg 20.0% / p95 20.0%, over 100% in 0.0% "
        "of 12 buckets (local-cheap, max_concurrency, 60 s buckets); demand differs from "
        "baseline on local-cheap, local-mid (baseline: peak 20.0% / avg 20.0% / p95 20.0%, "
        "over 100% in 0.0% of 12 buckets (local-mid, requests_per_minute, 60 s buckets)) |")
    assert unpaired_peaks(text) == []
    assert NO_RANGE_NOTE not in section
    # Inside a report whose Capacity section already has the caveat: not again.
    below = _load_section(render_shadow_section(loaded, capacity_caveat=False))
    assert caveat_lines()[0] not in below and LOAD_TABLE_NOTE in below


def test_the_pinned_sentences():
    assert LOAD_TABLE_NOTE == (
        "This table shows the load each relaxation would put on endpoints with a stated "
        "capacity. It does not change any price and does not change the order of the table "
        "above. RouteForge does not know what an endpoint does above a stated limit, so a "
        "saving that needs more room than an endpoint was stated to have is shown here as "
        "load, not as a lost saving.")
    assert PROTECTION_LOAD_NOTE == (
        "Load is not shown for a protection: a protection is never presented as a way to "
        "change how loaded an endpoint is (spec §9.4).")


def test_no_new_key_or_sentence_uses_a_banned_word(blocks):
    _, loaded = blocks
    words = keys_of(loaded["capacity"]) + [k for c in loaded["constraints"]
                                           for k in keys_of(c.get("capacity", {}))]
    assert words and not [w for w in words if any(b in w.lower() for b in CAPACITY_BANNED)]
    section = _load_section(render_shadow_section(loaded))
    # The heading and the pinned note use the section's own word, "relaxation"
    # (design §3.3, verbatim); everything else is scanned.
    scanned = section.replace(LOAD_TABLE_NOTE, "")
    assert not [b for b in CAPACITY_BANNED if b in scanned.lower()]
    # Review M5: the proposal-mode pointer and the too-short sentence too.
    above = _load_section(render_shadow_section(loaded, capacity_caveat=False))
    assert LOAD_CAVEAT_ABOVE in above
    short = render_shadow_section(run(rows(), world(),
                                      capacity=CapacityPlan(limits=LIMITS, min_buckets=50)))
    for text in (above.replace(LOAD_TABLE_NOTE, ""), _load_section(short),
                 LOAD_CAVEAT_ABOVE, PROPOSAL_SOURCE_NOTE, REPLAY_CAUTION):
        assert not [b for b in CAPACITY_BANNED if b in text.lower()], text[:60]


def test_ranges_keep_capacity_a_point(blocks):
    _, loaded = blocks
    ranged = run(rows(), world(), capacity=CapacityPlan(limits=LIMITS),
                 uncertainty=UncertaintyPlan(replicates=20))
    assert ranged["capacity"] == loaded["capacity"]
    assert [c.get("capacity") for c in ranged["constraints"]] == [
        c.get("capacity") for c in loaded["constraints"]]
    assert _load_section(render_shadow_section(ranged)).count(NO_RANGE_NOTE) == 1


def test_since_cuts_the_load_with_the_rows():
    since = T0 + timedelta(minutes=6)
    block = run(rows(), world(), capacity=CapacityPlan(limits=LIMITS, min_buckets=3), since=since)
    head = block["capacity"]
    assert head["window"]["first_bucket"] == since.isoformat()
    assert head["window"]["buckets"] == 6


def test_a_load_resting_on_replays_latency_says_so():
    """A relaxation that moves rows onto an endpoint no row was served by
    alone gives them replay's latency for it (here the snapshot's signal),
    not a recorded one; the cell says how much of that endpoint's service
    time that is."""
    signal = {"local-cheap": {"latency_ms": 300.0, "latency_n": 1000, "availability": 1.0,
                              "availability_n": 1000}}
    snapshot = make_snapshot(onboarded=[onboarded_row("local-cheap", "cheap"),
                                        onboarded_row("local-big", "frontier")],
                             apps=[app_entry("app-x", allowed_models=["local-big"])],
                             signals=signal)
    records = traffic([2] * 12, app="app-x", latency_ms=9000.0, attempts=["local-big"],
                      chosen="local-big")
    block = run(records, snapshot,
                capacity=CapacityPlan(limits={"local-cheap": {"max_concurrency": 2.0}}))
    load = entry(block, "allowed_models", "app-x")["capacity"]
    assert load["replay_service_time"] == {
        "variant": {"local-cheap": {"share": 1.0, "source": "signal"}}}
    # 24 rows x 300 ms over 12 buckets: 0.01 in flight, 0.5% of 2.
    assert load["endpoints"]["local-cheap"]["max_concurrency"]["variant"]["mean_window"] == 0.005
    cell = next(line for line in _load_section(render_shadow_section(block)).split("\n")
                if line.startswith("| allowed_models |"))
    assert ("; 100.0% of the service time on local-cheap is replay's latency for it (signal), "
            "not a recorded request's; a signal may come from other traffic, so this "
            "concurrency may be far from these requests' (baseline: ") in cell
    assert REPLAY_CAUTION == ("a signal may come from other traffic, so this concurrency may "
                              "be far from these requests'")
    assert not [b for b in CAPACITY_BANNED if b in REPLAY_CAUTION.lower()]
