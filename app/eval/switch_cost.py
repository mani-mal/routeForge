"""B72 step 6, offline only: a switch-cost term in the policy simulator's replay.

Research note `docs/research/trajectory-feasible-routing.md` §3 writes the
sequential objective as `Σ_t cost_t(e_t) + λ_S · switch_t(e_{t−1}, e_t)`:
leaving an endpoint forfeits the prefix it had cached, and the new endpoint
processes it again. RouteForge's router prices every call as if it were the
first. This module asks, over RECORDED sequences only: how many switches and
how much re-processed prefix did today's per-call ranking cause, and what
would a switch-aware pick among the same recorded eligible candidates have
done?

**Replay only.** It reads an outcomes export and a config snapshot. It never
calls the router, changes no routing, scoring or serving code, and says
nothing about what live routing would do (owner decision: the live and
shadow versions are parked). Both strategies read each row's recorded
`scoring` record -- the same record `sp.scoring` carries -- so a strategy can
only reorder the candidates the router actually scored.

**Content-free.** Application ids, request ids, ordinals, enums, token counts
and USD. No trajectory key, no session label, no text.

Sequences are keyed exactly as B72 step 4 and B82 key a predecessor
(`app/apps/store.py::_previous_cache_row`): the same application and
`trajectory_key` when the row has one, else the same `session` label. The
anonymous key `-` (the `sticky` envelope every id-less call shares) mixes
unrelated calls, so a "switch" there forfeits no prefix: those rows are
counted and not evaluated.
"""
from __future__ import annotations

import datetime as dt
import math
from collections import Counter

from app.eval.outcomes import _round6

ANONYMOUS_KEY = "-"  # == app.policy.trajectory.ANONYMOUS_KEY; app/eval stays file-based

#: λ_S. The switch is put on the cost term's own scale (see `_switch_term`),
#: so 1.0 weighs one dollar of re-processed prefix exactly like one dollar of
#: the call's own estimated cost.
DEFAULT_SWITCH_LAMBDA = 1.0

#: Exit code of `policy_simulate.py --switch-cost` when nothing is evaluable.
EXIT_NOT_EVALUABLE = 5

#: Where a pair's re-processed prefix came from.
PREFIX_SOURCES: tuple[str, ...] = ("measured", "estimated_from_growth", "unknown")

#: Why a call keeps its recorded `chosen` under both strategies.
#: The floor a call's candidates must clear is read from everything the row
#: records; when it cannot be read with certainty the call is HELD, never
#: replayed:
#:   escalation      -- more than one served hop: a `route_reason` of
#:                      `escalation`, or an attempt that neither failed nor
#:                      served (an escalation hidden under `failover`);
#:   quality_floor   -- an enforced B80 floor decided the pick;
#:   no_floor        -- no tier target in the canonical tiers;
#:   floor_uncertain -- the served model is not in the scored set, its tier is
#:                      unknown or differs from the recorded floor tier, or a
#:                      `failover` row has no `backend_errors` (failed hops and
#:                      escalation hops cannot be told apart).
FIXED_REASONS: tuple[str, ...] = (
    "one_eligible_candidate", "no_scoring", "escalation", "quality_floor", "no_floor",
    "floor_uncertain", "nothing_pickable")

SWITCH_COST_CAVEAT = (
    "Replay only. Both strategies pick among each recorded call's recorded, scored "
    "eligible candidates, using the recorded scores; nothing here says what live "
    "routing does or would do. The switch-aware pick is greedy (one call ahead), the "
    "prefix is the recorded client prompt size (measured from the endpoint's cache "
    "report where it gave one, else an upper-bound estimate from prompt growth), and "
    "the quality, latency and failures of a different pick are not modelled. "
    "Per-call agreement with the recorded choice is expected by construction (the "
    "router serves its first-ranked candidate); it checks the replay's filtering and "
    "ordering, not an independent model.")


# ------------------------------------------------------------------ inputs

def _ts(value) -> dt.datetime:
    if isinstance(value, dt.datetime):
        t = value
    else:
        t = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return t if t.tzinfo is not None else t.replace(tzinfo=dt.timezone.utc)


def price_book(snapshot: dict) -> dict[str, dict]:
    """`{endpoint: {"tier", "input", "cached_input"}}` from the snapshot:
    `settings.pricing.models` and `routing.model_pool` for the cloud pool,
    onboarded rows' `price_input` / `price_cached_input` for on-prem. USD per
    1M tokens. `cached_input` is None where the operator declared none."""
    book: dict[str, dict] = {}
    settings = snapshot.get("settings") or {}
    pool_tiers = {m.get("name"): m.get("tier")
                  for m in ((settings.get("routing") or {}).get("model_pool") or [])}
    for name, p in ((settings.get("pricing") or {}).get("models") or {}).items():
        book[name] = {"tier": p.get("tier") or pool_tiers.get(name),
                      "provider": p.get("provider"),
                      "input": p.get("input"), "cached_input": p.get("cached_input")}
    for name, tier in pool_tiers.items():
        book.setdefault(name, {"tier": tier, "provider": None, "input": None,
                               "cached_input": None})
    for o in snapshot.get("onboarded") or []:
        book[o["slug"]] = {"tier": o.get("tier"), "provider": o.get("provider"),
                           "input": o.get("price_input"),
                           "cached_input": o.get("price_cached_input")}
    return book


def _tiers(snapshot: dict) -> list[str]:
    return list(((snapshot.get("settings") or {}).get("routing") or {}).get("tiers")
                or ["cheap", "mid", "frontier"])


# ------------------------------------------------------------------ grouping

def _is_model_call(r: dict) -> bool:
    """B72 step 4's `calls`: served, reached a model (not a semantic-cache hit)."""
    return r.get("status") == "ok" and not r.get("cache_hit") and bool(r.get("chosen"))


def group_sequences(records: list[dict], *, since: dt.datetime | None = None
                    ) -> tuple[list[dict], Counter]:
    """`(sequences, counts)`. Each sequence is `{"app", "kind", "calls"}`,
    calls ordered by `(ts, request_id)`; sequences ordered deterministically
    by (app, kind, first call's ts, first request id). The key itself is not
    kept. `counts`: `rows`, `before_since`, `not_a_model_call`,
    `no_sequence_key`, `anonymous_key` (rows)."""
    counts: Counter = Counter()
    groups: dict[tuple, list[dict]] = {}
    for r in records:
        counts["rows"] += 1
        if since is not None and r.get("ts") is not None and _ts(r["ts"]) < since:
            counts["before_since"] += 1
            continue
        if not _is_model_call(r):
            counts["not_a_model_call"] += 1
            continue
        if r.get("trajectory_key"):
            if r["trajectory_key"] == ANONYMOUS_KEY:
                counts["anonymous_key"] += 1
                continue
            key = (r.get("application_id"), "trajectory", r["trajectory_key"])
        elif r.get("session"):
            key = (r.get("application_id"), "session", r["session"])
        else:
            counts["no_sequence_key"] += 1
            continue
        groups.setdefault(key, []).append(r)
    seqs = []
    for (app, kind, _key), rows in groups.items():
        rows = sorted(rows, key=lambda r: (_ts(r["ts"]), str(r.get("request_id"))))
        seqs.append({"app": app, "kind": kind, "calls": rows})
    seqs.sort(key=lambda s: (str(s["app"]), s["kind"], _ts(s["calls"][0]["ts"]),
                             str(s["calls"][0].get("request_id"))))
    return seqs, counts


# ------------------------------------------------------------------ prefix and price

def prefix_for(prev: dict, cur: dict) -> tuple[int | None, str]:
    """The prompt tokens a switch between `prev` and `cur` would make the new
    endpoint process again, and where the figure came from.

    - `measured`: `cur` stayed on `prev`'s endpoint and that endpoint reported
      `cached_prompt_tokens` (clamped to `prev`'s prompt). A report from a
      different endpoint measures that endpoint, not the prefix.
    - `estimated_from_growth`: the prompt did not shrink, so read it as
      extending `prev` (research note §2.2): `prev`'s whole prompt. An upper
      bound; the content-free rows cannot prove it.
    - `unknown`: the prompt shrank (history rewritten) or a size is missing.
    """
    p_prev = int(prev.get("prompt_tokens") or 0)
    p_cur = int(cur.get("prompt_tokens") or 0)
    cached = cur.get("cached_prompt_tokens")
    if cached is not None and cur.get("chosen") == prev.get("chosen"):
        return max(0, min(int(cached), p_prev)), "measured"
    if p_prev > 0 and p_cur >= p_prev:
        return p_prev, "estimated_from_growth"
    return None, "unknown"


def switch_price(prefix: int | None, endpoint: str, book: dict) -> tuple[float, str | None]:
    """USD of re-processing `prefix` tokens on `endpoint` instead of reading
    them from a cache: `prefix × (input − cached_input) / 1e6`.

    No declared `cached_input` is the pricing code's own rule
    (`app/routing/pricing.py::price_call`): cached tokens bill at the full
    input rate, so the discount is zero and so is the USD, flagged
    `no_cached_price`. No discount is invented. `unknown_prefix` and
    `unpriced_endpoint` are not priced either."""
    if prefix is None:
        return 0.0, "unknown_prefix"
    p = book.get(endpoint)
    if p is None or p.get("input") is None:
        return 0.0, "unpriced_endpoint"
    if p.get("cached_input") is None:
        return 0.0, "no_cached_price"
    return prefix * max(0.0, float(p["input"]) - float(p["cached_input"])) / 1e6, None


# ------------------------------------------------------------------ strategies

def _floor_tier(row: dict) -> str | None:
    down = (row.get("scoring") or {}).get("tier_downgrade")
    if isinstance(down, dict) and down.get("to"):
        return down["to"]
    return row.get("tier_target")


def _failed_here(row: dict) -> set[str]:
    """Endpoints that failed on this call. Never the served one: a failed
    B81 effort-first re-send is recorded under the model that then served."""
    errs = row.get("backend_errors")
    if isinstance(errs, list) and errs:
        failed = {e.get("model") for e in errs if isinstance(e, dict)}
    elif row.get("route_reason") == "failover":
        failed = set(row.get("attempts") or [])
    else:
        failed = set()
    return failed - {row.get("chosen")}


def _quality_floor_enforced(row: dict) -> bool:
    if row.get("route_reason") == "quality_floor":
        return True
    qf = (row.get("scoring") or {}).get("quality_floor")
    # Any recorded floor that is not explicitly shadow is read as enforced.
    return qf is not None and not (isinstance(qf, dict) and qf.get("mode") == "shadow")


def _governance_max_tier(row: dict) -> str | None:
    for n in row.get("governance_narrowing") or []:
        if isinstance(n, str) and n.startswith("max_tier="):
            return n.split("=", 1)[1]
    return None


def _onprem_only(row: dict) -> bool:
    return bool(row.get("onprem_only")) or \
        "placement=onprem_only" in (row.get("governance_narrowing") or [])


def hold_reason(row: dict, book: dict, tiers: list[str]) -> str | None:
    """Why `row` keeps its recorded `chosen` under both strategies, or None
    when its floor is certain and it may be replayed. See `FIXED_REASONS`."""
    if len(row.get("eligible") or []) < 2:
        return "one_eligible_candidate"
    scoring = row.get("scoring")
    if not isinstance(scoring, dict) or not scoring.get("candidates"):
        return "no_scoring"
    chosen = row.get("chosen")
    failed = _failed_here(row)
    extra_served = set(row.get("attempts") or []) - failed - {chosen}
    if row.get("route_reason") == "escalation" or extra_served:
        return "escalation"
    if _quality_floor_enforced(row):
        return "quality_floor"
    floor = _floor_tier(row)
    if floor not in tiers:
        return "no_floor"
    if row.get("route_reason") == "failover" and not row.get("backend_errors"):
        return "floor_uncertain"
    if chosen not in {c.get("name") for c in scoring["candidates"]}:
        return "floor_uncertain"
    if (book.get(chosen) or {}).get("tier") != floor:
        return "floor_uncertain"
    return None


def pickable(row: dict, book: dict, tiers: list[str]) -> tuple[list[dict], str | None]:
    """The candidates either strategy may pick for `row`, and the reason the
    row is fixed to its recorded `chosen` instead (None when replayable).

    Replayed only when `hold_reason` finds the floor certain: the served
    model was scored, sits exactly at the recorded floor tier
    (`scoring.tier_downgrade.to`, else `tier_target`), and no escalation,
    enforced quality floor or unattributable failover is recorded. Pickable =
    recorded `eligible` ∩ the scoring record's candidates, minus any the row
    rejects with a code, any that failed on this call, any whose tier is
    unknown or below the floor (rule 8) or above a recorded governance
    `max_tier`, and any non-`onprem` endpoint on an `onprem_only` row."""
    reason = hold_reason(row, book, tiers)
    if reason is not None:
        return [], reason
    eligible = list(row.get("eligible") or [])
    scoring = row["scoring"]
    floor = _floor_tier(row)
    rank = {t: i for i, t in enumerate(tiers)}
    ceiling = _governance_max_tier(row)
    onprem = _onprem_only(row)
    rejected = {x.get("name") for x in (row.get("rejected") or [])
                if isinstance(x, dict) and x.get("code")}
    failed = _failed_here(row)
    out = []
    for c in scoring["candidates"]:
        name = c.get("name")
        tier = (book.get(name) or {}).get("tier")
        if (name not in eligible or name in rejected or name in failed
                or tier not in rank or rank[tier] < rank[floor]
                or (ceiling in rank and rank[tier] > rank[ceiling])
                or (onprem and (book.get(name) or {}).get("provider") != "onprem")
                or c.get("score") is None):
            continue
        out.append(c)
    if not out:
        return [], "nothing_pickable"
    return out, None


def _est(c: dict) -> float:
    return float(((c.get("cost") or {}).get("est_usd")) or 0.0)


def _switch_term(row: dict, usd: float, lam: float) -> float:
    """λ_S × switch USD on the score's cost scale: the router's cost term is
    `w_cost × est_usd / max_est_usd` with the max over the WHOLE scored set,
    so the same divisor and weight apply."""
    scoring = row.get("scoring") or {}
    w_cost = float((scoring.get("weights") or {}).get("cost") or 0.0)
    max_est = max((_est(c) for c in scoring.get("candidates") or []), default=0.0)
    if usd <= 0 or lam <= 0 or w_cost <= 0 or max_est <= 0:
        return 0.0
    return w_cost * lam * usd / max_est


def _best(cands: list[dict], adjust) -> dict:
    """Highest adjusted score, then lower `est_usd`, then the recorded order
    (the router's sort is stable over its recorded best-first list)."""
    order = {id(c): i for i, c in enumerate(cands)}
    return min(cands, key=lambda c: (-(float(c["score"]) - adjust(c)), _est(c),
                                     order[id(c)]))


def replay_sequence(calls: list[dict], book: dict, *, lam: float,
                    tiers: list[str]) -> dict:
    """Replay one sequence under (a) per-call and (b) switch-aware ranking."""
    prefixes = [None] + [prefix_for(p, c) for p, c in zip(calls, calls[1:])]
    out = {"a": {"picks": []}, "b": {"picks": []}, "changed": [],
           "fixed": Counter(), "agree_with_record": 0}
    for i, row in enumerate(calls):
        cands, reason = pickable(row, book, tiers)
        if reason is not None:
            out["fixed"][reason] += 1
            pa = pb = row["chosen"]
        else:
            pa = _best(cands, lambda c: 0.0)["name"]
            if i == 0:
                pb = pa
            else:
                prev_b = out["b"]["picks"][-1]
                tokens = prefixes[i][0]

                def adjust(c, prev_b=prev_b, tokens=tokens):
                    if c["name"] == prev_b:
                        return 0.0
                    usd, _ = switch_price(tokens, c["name"], book)
                    return _switch_term(row, usd, lam)
                pb = _best(cands, adjust)["name"]
        out["agree_with_record"] += int(pa == row["chosen"])
        out["a"]["picks"].append(pa)
        out["b"]["picks"].append(pb)
        if pa != pb:
            out["changed"].append(row.get("request_id"))
    for arm in ("a", "b"):
        _tally(out[arm], calls, prefixes, book)
    return out


def _tally(arm: dict, calls: list[dict], prefixes: list, book: dict) -> None:
    picks = arm["picks"]
    arm.update(switches=0, switch_tokens=0, switch_cost_usd=0.0, call_cost_est_usd=0.0,
               switch_sources=Counter(), unpriced=Counter())
    for i, (row, pick) in enumerate(zip(calls, picks)):
        est = next((_est(c) for c in ((row.get("scoring") or {}).get("candidates") or [])
                    if c.get("name") == pick), None)
        arm["call_cost_est_usd"] += est if est is not None else float(row.get("cost_usd") or 0.0)
        if i == 0 or pick == picks[i - 1]:
            continue
        tokens, source = prefixes[i]
        arm["switches"] += 1
        arm["switch_sources"][source] += 1
        arm["switch_tokens"] += tokens or 0
        usd, flag = switch_price(tokens, pick, book)
        arm["switch_cost_usd"] += usd
        if flag:
            arm["unpriced"][flag] += 1


# ------------------------------------------------------------------ report

def switch_cost_report(records: list[dict], snapshot: dict, *, lam: float = DEFAULT_SWITCH_LAMBDA,
                       since: dt.datetime | None = None, inputs: dict) -> dict:
    """The deterministic `switch_cost.json` document (content-free)."""
    if not (math.isfinite(lam) and lam >= 0.0):  # refuses NaN and inf
        raise ValueError("--switch-lambda must be a finite number >= 0")
    book, tiers = price_book(snapshot), _tiers(snapshot)
    seqs, counts = group_sequences(records, since=since)

    calls_all = [r for r in records if _is_model_call(r)
                 and not (since is not None and r.get("ts") is not None
                          and _ts(r["ts"]) < since)]
    reasons = {
        "no_sequence_key": counts["no_sequence_key"],
        "anonymous_key": counts["anonymous_key"],
        "single_call_sequences": sum(1 for s in seqs if len(s["calls"]) < 2),
        "one_eligible_candidate": sum(1 for r in calls_all
                                      if len(r.get("eligible") or []) < 2),
        "no_cache_report": sum(1 for r in calls_all
                               if r.get("cached_prompt_tokens") is None),
    }
    evaluable = [s for s in seqs if len(s["calls"]) >= 2
                 and any(len(r.get("eligible") or []) >= 2 for r in s["calls"][1:])]
    reasons["sequences_without_a_choice"] = sum(
        1 for s in seqs if len(s["calls"]) >= 2) - len(evaluable)

    doc = {"schema": "routeforge.switch-cost/v1", "caveat": SWITCH_COST_CAVEAT,
           "inputs": {**inputs, "switch_lambda": lam},
           "rows": {"total": counts["rows"], "before_since": counts["before_since"],
                    "not_a_model_call": counts["not_a_model_call"],
                    "model_calls": len(calls_all)},
           "sequences": {"keyed": len(seqs), "evaluated": len(evaluable),
                         "by_kind": dict(Counter(s["kind"] for s in evaluable))},
           "not_evaluable_reasons": reasons, "evaluable": bool(evaluable)}
    if not evaluable:
        return _round6(doc)

    pair_sources: Counter = Counter({s: 0 for s in PREFIX_SOURCES})
    fixed: Counter = Counter({r: 0 for r in FIXED_REASONS})
    arms = {"a": _empty_arm(), "b": _empty_arm()}
    changed, per_seq, agree, n_calls = [], [], 0, 0
    for idx, s in enumerate(evaluable):
        calls = s["calls"]
        for p, c in zip(calls, calls[1:]):
            pair_sources[prefix_for(p, c)[1]] += 1
        rep = replay_sequence(calls, book, lam=lam, tiers=tiers)
        fixed.update(rep["fixed"])
        agree += rep["agree_with_record"]
        n_calls += len(calls)
        for k in arms:
            _add(arms[k], rep[k])
        changed += [{"sequence": idx, "application_id": s["app"], "request_id": rid}
                    for rid in rep["changed"]]
        per_seq.append({"sequence": idx, "application_id": s["app"], "kind": s["kind"],
                        "calls": len(calls),
                        "switches": {"per_call": rep["a"]["switches"],
                                     "switch_aware": rep["b"]["switches"]},
                        "switch_cost_usd": {"per_call": rep["a"]["switch_cost_usd"],
                                            "switch_aware": rep["b"]["switch_cost_usd"]},
                        "decisions_changed": len(rep["changed"])})
    n = len(evaluable)
    for arm in arms.values():
        arm["switches_per_sequence"] = arm["switches"] / n
        arm["switch_sources"] = {s: arm["switch_sources"].get(s, 0) for s in PREFIX_SOURCES}
        arm["unpriced_switches"] = dict(sorted(arm["unpriced"].items()))
        del arm["unpriced"]
    doc.update({
        "calls_in_evaluated_sequences": n_calls,
        "fixed_calls": dict(fixed),
        "per_call_agrees_with_record": {"calls": agree, "of": n_calls},
        "pair_sources": dict(pair_sources),
        "strategies": {"per_call": arms["a"], "switch_aware": arms["b"]},
        "decisions_changed": {"count": len(changed), "calls": changed},
        "per_sequence": per_seq,
    })
    return _round6(doc)


def _empty_arm() -> dict:
    return {"switches": 0, "switch_tokens": 0, "switch_cost_usd": 0.0,
            "call_cost_est_usd": 0.0, "switch_sources": Counter(), "unpriced": Counter()}


def _add(total: dict, arm: dict) -> None:
    for k in ("switches", "switch_tokens", "switch_cost_usd", "call_cost_est_usd"):
        total[k] += arm[k]
    total["switch_sources"].update(arm["switch_sources"])
    total["unpriced"].update(arm["unpriced"])


def render_refusal(doc: dict) -> str:
    r = doc["not_evaluable_reasons"]
    lines = ["not evaluable: no sequence has two or more model calls with two or more "
             "eligible candidates on a later call",
             f"  model calls: {doc['rows']['model_calls']} of {doc['rows']['total']} rows; "
             f"keyed sequences: {doc['sequences']['keyed']}"]
    lines += [f"  {k}: {r[k]}" for k in sorted(r)]
    return "\n".join(lines) + "\n"


def render_switch_cost(doc: dict) -> str:
    a, b = doc["strategies"]["per_call"], doc["strategies"]["switch_aware"]
    agree = doc["per_call_agrees_with_record"]
    out = [f"> **{doc['caveat']}**", "",
           "# Switch cost (B72 step 6, offline)", "",
           f"λ_S = {doc['inputs']['switch_lambda']:g}. Sequences evaluated: "
           f"{doc['sequences']['evaluated']} of {doc['sequences']['keyed']} keyed "
           f"({doc['calls_in_evaluated_sequences']} model calls). Per-call replay agrees "
           f"with the recorded choice on {agree['calls']} of {agree['of']} calls.", "",
           "| | per-call (a) | switch-aware (b) |", "|---|---|---|"]
    for label, key in (("switches", "switches"),
                       ("switches per sequence", "switches_per_sequence"),
                       ("prefix tokens re-processed", "switch_tokens"),
                       ("switch cost USD", "switch_cost_usd"),
                       ("estimated call cost USD", "call_cost_est_usd")):
        out.append(f"| {label} | {a[key]:g} | {b[key]:g} |")
    out.append(f"| call + switch USD | {a['call_cost_est_usd'] + a['switch_cost_usd']:g} | "
               f"{b['call_cost_est_usd'] + b['switch_cost_usd']:g} |")
    out += ["", f"Decisions changed by (b): {doc['decisions_changed']['count']}.", "",
            "Prefix source, every consecutive pair: " + ", ".join(
                f"{k} {v}" for k, v in doc["pair_sources"].items()) + ".",
            "Switches by prefix source, (a): " + ", ".join(
                f"{k} {v}" for k, v in a["switch_sources"].items())
            + "; (b): " + ", ".join(f"{k} {v}" for k, v in b["switch_sources"].items()) + "."]
    for label, arm in (("(a)", a), ("(b)", b)):
        if arm["unpriced_switches"]:
            out.append(f"Switches not priced {label}: " + ", ".join(
                f"{k} {v}" for k, v in arm["unpriced_switches"].items())
                + " (`no_cached_price`: no cached-input price declared, so no discount "
                  "and USD 0; tokens are still counted).")
    out += ["", "Calls kept at the recorded choice under both strategies: " + ", ".join(
        f"{k} {v}" for k, v in doc["fixed_calls"].items()) + ".", "",
        "Reason counts (rows or model calls over the whole export): " + ", ".join(
            f"{k} {v}" for k, v in sorted(doc["not_evaluable_reasons"].items())) + ".", ""]
    return "\n".join(out)
