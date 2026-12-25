"""B84: the offline model-roster advisor. It recommends; it never acts.

Reads files an operator already exported -- the routing-outcome NDJSON
(`GET /admin/outcomes/export`), optionally a dump of the endpoint-observation
log, the config snapshot (`GET /admin/config-snapshot`) and an optional
operator-written candidates file -- and reports three things:

1. **Dominated endpoints**, within each eligibility class and workload.
2. **Drift**: price staleness, realised-cost, latency and error-rate drift.
3. **Shadow-trial candidates** from the operator's own candidates file.

**It changes nothing.** No DB, no network, no admin call, no serving import
(`tests/eval/test_roster_advice.py` asserts the imports). Onboarding stays the
only way a model enters the pool; disabling or removing an endpoint is the
operator's act. Every item is phrased as a recommendation and carries its
evidence. Output is content-free: endpoint slugs, workload labels and numbers
only; an input's free text is never copied through.

How each decision is made (the rulings are in `docs/reference/roster-advisor.md`):

- A **comparison** is for one workload, between two endpoints with the same
  eligibility class (placement, region, prompt retention, raw-sensitive
  declaration), and only when the would-be dominator was in the recorded
  `eligible` set of at least `ELIGIBLE_COVERAGE` of the other's served rows.
- **Dominance** needs `min_samples` rows on both sides and holds only at the
  interval: cost no higher; p50 and p95 latency with the dominator's upper
  bound below the other's lower bound; error rate not clearly worse (Wilson);
  quality not clearly worse where both are calibrated. A point-estimate win
  with overlapping intervals is not flagged.
- **Drift** compares the first and last third of the window.

Deterministic: bootstrap draws are seeded from the endpoint, workload and
statistic; nothing reads a clock or the global random state.
"""
from __future__ import annotations

import datetime as dt
import json
import math
import random
import re
from collections import defaultdict
from dataclasses import dataclass

SCHEMA = "routeforge.roster-advice/v1"
CANDIDATES_SCHEMA = "routeforge.roster-candidates/v1"

UNTAGGED = "(untagged)"
BOOTSTRAP_REPLICATES = 1000
P95_MIN_SAMPLES = 200         # below this p95 is not used in a dominance claim
ERROR_POINT_MARGIN = 0.02     # A's error rate may exceed B's by at most this
Z95 = 1.959964
ELIGIBLE_COVERAGE = 0.95
_SLUG = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/\-]{0,99}$")
_TOKEN = re.compile(r"^[a-z0-9][a-z0-9._\-]{0,31}$")

LIMITS = (
    "Fixed-feature replay: every figure describes requests the router already sent where it "
    "sent them. It says nothing about how an endpoint would have done on traffic it did not "
    "serve, and the router's own choices confound the comparison.",
    "No counterfactual quality: quality is compared only where both endpoints carry a "
    "calibrated score for the workload; otherwise it is listed under measures_not_compared "
    "and a dominance finding is about cost, latency and errors only.",
    "Latency is the request's recorded wall time, which includes any earlier failed hop; "
    "error rate counts failed-over attempts. Neither separates the endpoint from its network.",
    "Cost is list price at the workload's observed prompt/completion mix, not billed spend.",
    "Declarations (region, retention) are what an operator recorded; RouteForge cannot verify them.",
    "An endpoint may be kept for failover, a risk floor, or another application's policy "
    "that this export does not show; a recommendation is a prompt to check, not a verdict.",
)


class AdvisorError(ValueError):
    """An input failed to load or validate. Names the file or field."""


@dataclass(frozen=True)
class AdviceConfig:
    min_samples: int = 50
    min_saving: float = 0.30            # a shadow candidate must undercut the reference by this
    latency_drift_ratio: float = 1.20   # last/first p50
    price_drift_ratio: float = 0.10     # |last/first - 1|
    error_rise: float = 0.05            # absolute rise in error rate
    seed: int = 0
    replicates: int = BOOTSTRAP_REPLICATES


# --------------------------------------------------------------------------- loading

def _read_text(path: str) -> str:
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except OSError as exc:
        raise AdvisorError(f"{path}: cannot read ({exc})") from exc


def _parse_ts_strict(v) -> bool:
    return _parse_ts(v) is not None


def _check(cond: bool, where: str, field: str, what: str) -> None:
    if not cond:
        raise AdvisorError(f"{where}: `{field}` {what}")


def _opt(v, kind) -> bool:
    if v is None:
        return True
    if kind == "int":
        return isinstance(v, int) and not isinstance(v, bool)
    if kind == "num":
        return _num(v)
    if kind == "str":
        return isinstance(v, str)
    if kind == "strlist":
        return isinstance(v, list) and all(isinstance(x, str) for x in v)
    if kind == "bool":
        return isinstance(v, bool)
    return False


_OUTCOME_FIELDS = (("status", "str"), ("chosen", "str"), ("workload", "str"), ("prompt_tokens", "int"),
                   ("completion_tokens", "int"), ("cost_usd", "num"), ("latency_ms", "num"),
                   ("eligible", "strlist"), ("attempts", "strlist"), ("cache_hit", "bool"))


def validate_outcome(rec, where: str) -> None:
    _check(isinstance(rec, dict), where, "outcome", "must be an object")
    _check(_parse_ts_strict(rec.get("ts")) and isinstance(rec.get("ts"), str), where, "ts",
           "is missing or not an ISO timestamp")
    for key, kind in _OUTCOME_FIELDS:
        _check(_opt(rec.get(key), kind), where, key, f"has the wrong type (expected {kind})")


def validate_observation(rec, where: str) -> None:
    _check(isinstance(rec, dict), where, "observation", "must be an object")
    _check(_parse_ts_strict(rec.get("ts")), where, "ts", "is missing or not a timestamp")
    _check(isinstance(rec.get("model"), str) and rec["model"], where, "model", "is missing or not a string")
    _check(rec.get("outcome") in ("ok", "error"), where, "outcome", "must be 'ok' or 'error'")
    _check(_opt(rec.get("latency_ms"), "num"), where, "latency_ms", "must be a number")


def load_export(path: str, *, skip_malformed: bool = False) -> tuple[list[dict], int]:
    """Outcome records from the NDJSON export, and the count of malformed lines
    skipped. A malformed record fails with its line and field unless
    `skip_malformed` is set."""
    out: list[dict] = []
    skipped = 0
    for n, line in enumerate(_read_text(path).splitlines(), 1):
        if not line.strip():
            continue
        where = f"{path}: line {n}"
        try:
            try:
                obj = json.loads(line)
            except json.JSONDecodeError as exc:
                raise AdvisorError(f"{where}: invalid JSON ({exc})") from exc
            schema = obj.get("schema") if isinstance(obj, dict) else None
            if not isinstance(schema, str) or not schema.startswith("routeforge.outcome/v1"):
                raise AdvisorError(f"{where}: unrecognized schema {schema!r}")
            validate_outcome(obj.get("outcome"), where)
        except AdvisorError:
            if not skip_malformed:
                raise
            skipped += 1
            continue
        out.append(obj["outcome"])
    return out, skipped


def validate_snapshot(snap, where: str = "snapshot") -> None:
    _check(isinstance(snap, dict) and snap.get("schema") == "routeforge.config-snapshot/v1",
           where, "schema", "must be routeforge.config-snapshot/v1")
    st = snap.get("settings")
    _check(isinstance(st, dict), where, "settings", "is missing or not an object")
    for key in ("pricing", "routing"):
        _check(isinstance(st.get(key), dict), where, f"settings.{key}", "is missing or not an object")
    _check(isinstance(st["pricing"].get("models"), dict), where, "settings.pricing.models",
           "is missing or not an object")
    _check(isinstance(st["routing"].get("model_pool", []), list), where, "settings.routing.model_pool",
           "must be a list")
    _check(isinstance(st.get("providers", {}), dict), where, "settings.providers", "must be an object")
    _check(isinstance(snap.get("onboarded"), list) and all(
        isinstance(r, dict) and isinstance(r.get("slug"), str) for r in snap["onboarded"]),
        where, "onboarded", "must be a list of objects with a slug")
    _check(isinstance(snap.get("quality", {}), dict), where, "quality", "must be an object")
    for name, m in st["pricing"]["models"].items():
        _check(isinstance(m, dict), where, f"settings.pricing.models.{name}", "must be an object")
        _valid_date(m.get("as_of"), where, f"settings.pricing.models.{name}.as_of")
    _valid_date(st["pricing"].get("baseline_as_of"), where, "settings.pricing.baseline_as_of")
    days = st["pricing"].get("pricing_stale_days", 30)
    _check(isinstance(days, int) and not isinstance(days, bool) and days >= 1, where,
           "settings.pricing.pricing_stale_days", "must be an integer >= 1")
    _check(snap.get("generated_at") is None or _parse_ts(snap["generated_at"]) is not None,
           where, "generated_at", "is not a timestamp")


def _valid_date(v, where: str, field: str) -> None:
    if v is None:
        return
    try:
        dt.date.fromisoformat(str(v))
    except ValueError:
        raise AdvisorError(f"{where}: `{field}` is not an ISO date ({str(v)[:40]!r})") from None


def load_snapshot(path: str) -> dict:
    try:
        snap = json.loads(_read_text(path))
    except json.JSONDecodeError as exc:
        raise AdvisorError(f"{path}: invalid JSON ({exc})") from exc
    validate_snapshot(snap, path)
    return snap


def load_observations(path: str, *, skip_malformed: bool = False) -> tuple[list[dict], int]:
    """Endpoint observations: a JSON array or NDJSON of `{ts, model, outcome,
    latency_ms}` (a dump of the `endpoint_observations` table). Only those four
    fields are read."""
    text = _read_text(path).strip()
    raw: list[tuple[int, object]] = []
    try:
        if text.startswith("["):
            raw = list(enumerate(json.loads(text), 1))
        else:
            raw = [(n, json.loads(ln)) for n, ln in enumerate(text.splitlines(), 1) if ln.strip()]
    except json.JSONDecodeError as exc:
        raise AdvisorError(f"{path}: invalid JSON ({exc})") from exc
    out, skipped = [], 0
    for n, rec in raw:
        try:
            validate_observation(rec, f"{path}: line {n}")
        except AdvisorError:
            if not skip_malformed:
                raise
            skipped += 1
            continue
        out.append(rec)
    return out, skipped


def load_candidates(path: str) -> list[dict]:
    try:
        doc = json.loads(_read_text(path))
    except json.JSONDecodeError as exc:
        raise AdvisorError(f"{path}: invalid JSON ({exc})") from exc
    return parse_candidates(doc, source=path)


def _num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def parse_candidates(doc: dict, *, source: str = "candidates") -> list[dict]:
    """Validate and whitelist an operator-supplied candidates file. Free-text
    fields are dropped, never copied through."""
    if not isinstance(doc, dict) or doc.get("schema") != CANDIDATES_SCHEMA:
        raise AdvisorError(f"{source}: schema must be {CANDIDATES_SCHEMA!r}")
    items = doc.get("candidates")
    if not isinstance(items, list):
        raise AdvisorError(f"{source}: `candidates` must be a list")
    out = []
    for i, c in enumerate(items):
        where = f"{source}: candidates[{i}]"
        if not isinstance(c, dict):
            raise AdvisorError(f"{where}: must be an object")
        model = c.get("model")
        if not isinstance(model, str) or not _SLUG.match(model):
            raise AdvisorError(f"{where}: `model` must be a slug")
        for k in ("price_input", "price_output"):
            if not _num(c.get(k)) or c[k] < 0:
                raise AdvisorError(f"{where}: `{k}` must be a number >= 0")
        for k in ("region", "prompt_retention"):
            if not isinstance(c.get(k), str) or not _TOKEN.match(c[k]):
                raise AdvisorError(f"{where}: `{k}` must be a lowercase token")
        provider = c.get("provider", "cloud")
        if provider not in ("onprem", "cloud"):
            raise AdvisorError(f"{where}: `provider` must be onprem or cloud")
        raw = c.get("accepts_raw_sensitive")
        out.append({"model": model, "price_input": float(c["price_input"]),
                    "price_output": float(c["price_output"]), "region": c["region"],
                    "prompt_retention": c["prompt_retention"], "placement": provider,
                    "accepts_raw_sensitive": _norm_flag(raw) if raw is not None else None})
    return out


# --------------------------------------------------------------------------- helpers

def _norm_flag(v) -> str:
    if v is True or (isinstance(v, str) and v.lower() == "true"):
        return "true"
    if v is False or (isinstance(v, str) and v.lower() == "false"):
        return "false"
    return "unknown"


def _parse_ts(v) -> dt.datetime | None:
    try:
        if _num(v):
            return dt.datetime.fromtimestamp(float(v), dt.timezone.utc)
        if isinstance(v, str):
            t = dt.datetime.fromisoformat(v)
            return t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)
    except (ValueError, OverflowError, OSError):
        return None
    return None


def _round(v):
    if isinstance(v, bool):
        return v
    if isinstance(v, float):
        r = round(v, 6)
        return 0.0 if r == 0.0 else r
    if isinstance(v, dict):
        return {k: _round(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_round(x) for x in v]
    return v


def _pct(sorted_vals: list[float], p: float) -> float:
    k = max(1, math.ceil(p / 100 * len(sorted_vals)))
    return sorted_vals[k - 1]


def wilson(k: int, n: int) -> tuple[float, float]:
    """95% Wilson score interval for k errors in n attempts."""
    if n == 0:
        return (0.0, 1.0)
    p = k / n
    d = 1 + Z95 ** 2 / n
    c = (p + Z95 ** 2 / (2 * n)) / d
    h = Z95 * math.sqrt(p * (1 - p) / n + Z95 ** 2 / (4 * n * n)) / d
    return (max(0.0, c - h), min(1.0, c + h))


def quantile_ci(values: list[float], p: float) -> dict[str, float]:
    """Point estimate and 95% distribution-free (order-statistic, binomial)
    interval for the p-th percentile. Where n is too small for the rank to
    exist (p95 below n=59) the missing end is the sample extreme, so the
    interval is conservative rather than falsely tight."""
    vals = sorted(values)
    n, q = len(vals), p / 100
    point = _pct(vals, p)
    # cdf[k] = P(Bin(n, q) <= k)
    cdf, acc = [], 0.0
    for k in range(n + 1):
        acc += math.comb(n, k) * q ** k * (1 - q) ** (n - k)
        cdf.append(min(acc, 1.0))
    lo_rank = max([r for r in range(1, n + 1) if cdf[r - 1] <= 0.025], default=1)
    hi_rank = min([r for r in range(1, n + 1) if cdf[r - 1] >= 0.975], default=n)
    return {"point": point, "lo": min(vals[lo_rank - 1], point), "hi": max(vals[hi_rank - 1], point)}


def bootstrap_percentile(values: list[float], p: float, *, seed: str, replicates: int
                         ) -> dict[str, float]:
    """Point estimate and 95% percentile-bootstrap interval of the p-th
    percentile. Deterministic for a given seed string."""
    vals = sorted(values)
    point = _pct(vals, p)
    if len(vals) < 2:
        return {"point": point, "lo": point, "hi": point}
    rng = random.Random(seed)
    n = len(vals)
    stats = sorted(_pct(sorted(rng.choices(vals, k=n)), p) for _ in range(replicates))
    lo = stats[max(0, math.ceil(0.025 * replicates) - 1)]
    hi = stats[min(replicates - 1, math.ceil(0.975 * replicates) - 1)]
    return {"point": point, "lo": min(lo, point), "hi": max(hi, point)}


# --------------------------------------------------------------------------- snapshot view

def _provider_default(snap: dict, provider: str, key: str):
    return (snap.get("settings", {}).get("providers", {}).get(provider) or {}).get(key)


def endpoint_table(snap: dict) -> dict[str, dict]:
    """slug -> price, eligibility class and price date, from the snapshot's
    onboarded rows and its cloud pool. Resolution of region/retention is
    per-model, then provider default, then `unknown`, like the registry."""
    table: dict[str, dict] = {}
    priced = (snap.get("settings", {}).get("pricing") or {}).get("models") or {}

    def klass(provider, region, retention, raw):
        region = region or _provider_default(snap, provider, "region") or "unknown"
        retention = retention or _provider_default(snap, provider, "prompt_retention") or "unknown"
        raw = raw if raw is not None else _provider_default(snap, provider, "accepts_raw_sensitive")
        return {"placement": "onprem" if provider == "onprem" else "cloud",
                "region": str(region), "prompt_retention": str(retention),
                "accepts_raw_sensitive": _norm_flag(raw)}

    for e in (snap.get("settings", {}).get("routing") or {}).get("model_pool") or []:
        name, p = e.get("name"), priced.get(e.get("name")) or {}
        if not isinstance(name, str) or not p:
            continue
        table[name] = {"in": p.get("input"), "out": p.get("output"), "as_of": p.get("as_of"),
                       "source": "pricing.yaml", "tier": e.get("tier"),
                       **klass(e.get("provider"), e.get("region"), e.get("prompt_retention"),
                               e.get("accepts_raw_sensitive"))}
    for name, p in priced.items():          # priced but not pooled: still dated
        table.setdefault(name, {"in": p.get("input"), "out": p.get("output"),
                                "as_of": p.get("as_of"), "source": "pricing.yaml",
                                "tier": p.get("tier"),
                                **klass(p.get("provider"), None, None, None)})
    for r in snap.get("onboarded") or []:
        if not r.get("enabled", True):
            continue
        table[r["slug"]] = {"in": r.get("price_input"), "out": r.get("price_output"),
                            "as_of": None, "source": "onboarded", "tier": r.get("tier"),
                            **klass(r.get("provider"), r.get("region"), r.get("prompt_retention"),
                                    r.get("accepts_raw_sensitive"))}
    return table


def _quality(snap: dict) -> dict[tuple[str, str | None], dict]:
    q = snap.get("quality") or {}
    out: dict[tuple[str, str | None], dict] = {}
    for e in q.get("calibrated") or []:
        out[(e["model"], e.get("workload"))] = {"score": e["score"], "lower": None}
    for e in q.get("bounds") or []:
        k = (e["model"], e.get("workload"))
        if k in out:
            out[k]["lower"] = e["lower"]
    return out


def _quality_for(qmap, model, workload):
    return qmap.get((model, workload)) or qmap.get((model, None))


# --------------------------------------------------------------------------- collection

def _label_ok(v) -> bool:
    return isinstance(v, str) and bool(_SLUG.match(v))


def _collect(records: list[dict]):
    """Per (endpoint, workload): served rows and attempt/error counts; per
    endpoint: a time-stamped history for drift. Labels that are not plain slugs
    are dropped (a row with a bad workload label is dropped whole) and counted."""
    served = defaultdict(list)      # (ep, wl) -> [row dicts]
    attempts = defaultdict(lambda: [0, 0])          # (ep, wl) -> [attempts, errors]
    history = defaultdict(list)     # ep -> [(ts, ok, latency|None, cost, tokens)]
    bad_ts = dropped = 0
    for r in records:
        if r.get("cache_hit") is True:
            continue
        wl = r.get("workload")
        if wl in (None, ""):
            wl = UNTAGGED
        elif not _label_ok(wl):
            dropped += 1
            continue
        chosen = r.get("chosen")
        if chosen is not None and not _label_ok(chosen):
            dropped += 1
            chosen = None
        ok = r.get("status") == "ok" and chosen is not None
        ts = _parse_ts(r.get("ts"))
        if ts is None:
            bad_ts += 1
        tried = []
        for a in r.get("attempts") or []:
            if _label_ok(a):
                tried.append(a)
            else:
                dropped += 1
        # A non-ok row's chosen hop is an error for that hop even when it was not listed.
        if chosen is not None and chosen not in tried and not ok:
            tried.append(chosen)
        seen_chosen = False
        for ep in tried:
            is_success = ok and ep == chosen and not seen_chosen
            seen_chosen = seen_chosen or ep == chosen
            attempts[(ep, wl)][0] += 1
            attempts[(ep, wl)][1] += 0 if is_success else 1
            if ts is not None and not is_success:
                history[ep].append((ts, False, None, 0.0, 0))
        if ok:
            lat = r.get("latency_ms")
            pt, ct = r.get("prompt_tokens") or 0, r.get("completion_tokens") or 0
            cost = r.get("cost_usd") or 0.0
            if _num(lat) and lat >= 0:
                served[(chosen, wl)].append({
                    "lat": float(lat), "pt": int(pt), "ct": int(ct),
                    "elig": frozenset(e for e in (r.get("eligible") or []) if _label_ok(e))})
                if ts is not None:
                    history[chosen].append((ts, True, float(lat), float(cost), int(pt) + int(ct)))
            if chosen not in tried:
                attempts[(chosen, wl)][0] += 1      # served without a recorded attempt
    return served, attempts, history, bad_ts, dropped


# --------------------------------------------------------------------------- dominance

def _cost_per_1m(entry: dict, mix_prompt: float) -> float | None:
    if not (_num(entry.get("in")) and _num(entry.get("out"))):
        return None
    return mix_prompt * entry["in"] + (1 - mix_prompt) * entry["out"]


class _Stats:
    """Lazy per-(endpoint, workload) intervals."""

    def __init__(self, served, attempts, cfg: AdviceConfig):
        self.served, self.attempts, self.cfg = served, attempts, cfg
        self._cache: dict = {}

    def n(self, ep, wl) -> int:
        return len(self.served.get((ep, wl), ()))

    def latency(self, ep, wl, p) -> dict:
        key = (ep, wl, p)
        if key not in self._cache:
            vals = [r["lat"] for r in self.served[(ep, wl)]]
            self._cache[key] = (
                quantile_ci(vals, p) if p >= 90 else bootstrap_percentile(
                    vals, p, seed=f"{self.cfg.seed}:{ep}:{wl}:p{p}", replicates=self.cfg.replicates))
        return self._cache[key]

    def error(self, ep, wl) -> dict:
        n, k = self.attempts.get((ep, wl), (0, 0))
        lo, hi = wilson(k, n)
        return {"point": k / n if n else 0.0, "lo": lo, "hi": hi, "attempts": n, "errors": k}


def _mix(stats: _Stats, wl: str) -> float:
    """The workload's pooled prompt share of tokens, one mix for every endpoint."""
    p = c = 0
    for (ep, w), rows in stats.served.items():
        if w == wl:
            p += sum(r["pt"] for r in rows)
            c += sum(r["ct"] for r in rows)
    return p / (p + c) if p + c else 0.5


def _same_class(a: dict, b: dict) -> bool:
    # `unknown` is never an equal class: an undeclared value says nothing about eligibility.
    return all(a[k] == b[k] != "unknown" for k in ("placement", "region", "prompt_retention",
                                                    "accepts_raw_sensitive"))


def _compare(stats: _Stats, table, qmap, a: str, b: str, wl: str, mix: float) -> dict | None:
    """Does `a` dominate `b` in `wl`? Returns the evidence dict, or None."""
    ca, cb = _cost_per_1m(table[a], mix), _cost_per_1m(table[b], mix)
    if ca is None or cb is None or ca > cb:
        return None
    rows_b = stats.served[(b, wl)]
    coverage = sum(1 for r in rows_b if a in r["elig"]) / len(rows_b)
    if coverage < ELIGIBLE_COVERAGE:
        return None
    lat: dict = {50: None, 95: None}
    use_p95 = stats.n(a, wl) >= P95_MIN_SAMPLES and stats.n(b, wl) >= P95_MIN_SAMPLES
    for p in (50, 95) if use_p95 else (50,):
        la, lb = stats.latency(a, wl, p), stats.latency(b, wl, p)
        if not la["hi"] < lb["lo"]:
            return None
        lat[p] = {"dominator": la, "dominated": lb}
    ea, eb = stats.error(a, wl), stats.error(b, wl)
    # Both: not clearly worse (Wilson) AND no more than 2 points worse at the point estimate.
    if ea["lo"] > eb["hi"] or ea["point"] > eb["point"] + ERROR_POINT_MARGIN:
        return None
    not_compared = ["quality"] + ([] if use_p95 else ["p95 not compared (n<200)"])
    qa, qb = _quality_for(qmap, a, wl), _quality_for(qmap, b, wl)
    quality = None
    if qa and qb:
        a_low = qa["lower"] if qa["lower"] is not None else qa["score"]
        if a_low < qb["score"]:
            return None
        not_compared = [m for m in not_compared if m != "quality"]
        quality = {"dominator": qa["score"], "dominator_lower": a_low, "dominated": qb["score"]}
    return {"n_dominator": stats.n(a, wl), "n_dominated": stats.n(b, wl),
            "cost_per_1m": {"dominator": ca, "dominated": cb},
            "latency_p50_ms": lat[50], "latency_p95_ms": lat[95],
            "error_rate": {"dominator": ea, "dominated": eb},
            "quality": quality, "measures_not_compared": not_compared,
            "eligible_coverage": coverage}


def dominated_endpoints(stats: _Stats, table, qmap) -> dict:
    cfg = stats.cfg
    by_wl: list[dict] = []
    insufficient: list[dict] = []
    workloads = sorted({wl for (_, wl) in stats.served})
    sampled: dict[str, set[str]] = defaultdict(set)     # ep -> workloads with enough rows
    for wl in workloads:
        eps = sorted(ep for (ep, w) in stats.served if w == wl)
        ok_eps = []
        for ep in eps:
            n = stats.n(ep, wl)
            if n < cfg.min_samples:
                insufficient.append({"endpoint": ep, "workload": wl, "n": n})
            elif ep in table:
                ok_eps.append(ep)
                sampled[ep].add(wl)
        mix = _mix(stats, wl)
        for b in ok_eps:
            found = []
            for a in ok_eps:
                if a == b or not _same_class(table[a], table[b]):
                    continue
                ev = _compare(stats, table, qmap, a, b, wl, mix)
                if ev:
                    found.append((ev["cost_per_1m"]["dominator"], a, ev))
            if found:
                _, a, ev = min(found, key=lambda t: (t[0], t[1]))
                by_wl.append({
                    "endpoint": b, "workload": wl, "dominated_by": a,
                    "also_dominated_by": sorted(x[1] for x in found if x[1] != a),
                    "class": {k: table[b][k] for k in ("placement", "region", "prompt_retention",
                                                       "accepts_raw_sensitive")},
                    "evidence": ev,
                    "recommendation": (
                        f"Recommend reviewing whether '{b}' is still needed for workload "
                        f"'{wl}': '{a}' (same eligibility class) was no more expensive and "
                        f"its {'p50 and p95' if ev['latency_p95_ms'] else 'p50'} latency was lower "
                        f"with the 95% intervals separated (n={ev['n_dominator']} vs "
                        f"{ev['n_dominated']}); error rate was not clearly worse and within "
                        f"2 points. RouteForge has changed nothing.")})
    dominated_in = defaultdict(set)
    for d in by_wl:
        dominated_in[d["endpoint"]].add(d["workload"])
    thin = defaultdict(set)
    for d in insufficient:
        thin[d["endpoint"]].add(d["workload"])
    endpoints = {ep: {"dominated_in": sorted(w),
                      "sampled_in": sorted(sampled[ep]),
                      "unassessed_workloads": sorted(thin[ep]),
                      "dominated_everywhere": sampled[ep] == w}
                 for ep, w in sorted(dominated_in.items())}
    by_wl.sort(key=lambda d: (d["endpoint"], d["workload"]))
    return {"by_workload": by_wl, "endpoints": endpoints,
            "insufficient_samples": sorted(insufficient, key=lambda d: (d["endpoint"], d["workload"]))}


# --------------------------------------------------------------------------- drift

def _segments(history, window):
    lo, hi = window
    third = (hi - lo) / 3
    return (lambda t: t < lo + third), (lambda t: t >= hi - third)


def drift(history: dict, observations: list[dict] | None, table, snap, cfg: AdviceConfig,
          ref: dt.date | None) -> dict:
    # 1. price staleness (pricing.yaml dates) -------------------------------------------
    stale_days = ((snap.get("settings", {}).get("pricing") or {}).get("pricing_stale_days") or 30)
    staleness = []
    pricing = (snap.get("settings", {}).get("pricing") or {})
    dated = [(m, e["as_of"], e["source"]) for m, e in table.items()]
    if pricing.get("baseline_model"):
        dated.append((f"baseline:{pricing['baseline_model']}", pricing.get("baseline_as_of"), "pricing.yaml"))
    for model, as_of, source in sorted(dated, key=lambda t: t[0]):
        if as_of is None or ref is None:
            staleness.append({"model": model, "source": source, "status": "undated",
                              "as_of": None, "age_days": None, "stale": False,
                              "recommendation": (f"Recommend dating the price of '{model}' "
                                                 f"({'pricing.yaml as_of' if source == 'pricing.yaml' else 'it is an onboarded row, which carries no price date'}) "
                                                 "so staleness can be checked.")})
            continue
        age = (ref - dt.date.fromisoformat(str(as_of))).days
        item = {"model": model, "source": source, "status": "stale" if age > stale_days else "fresh",
                "as_of": str(as_of), "age_days": age, "stale": age > stale_days,
                "stale_after_days": stale_days}
        if item["stale"]:
            item["recommendation"] = (f"Recommend re-checking the price of '{model}' against the "
                                      f"provider's list: it was last dated {age} days ago "
                                      f"(stale after {stale_days}).")
        staleness.append(item)

    # 2. per-endpoint segments -----------------------------------------------------------
    obs_hist = defaultdict(list)
    for o in observations or []:
        ts, model = _parse_ts(o.get("ts")), o.get("model")
        if ts is None or not _label_ok(model) or o.get("outcome") not in ("ok", "error"):
            continue
        lat = o.get("latency_ms")
        obs_hist[model].append((ts, o["outcome"] == "ok", float(lat) if _num(lat) else None, 0.0, 0))
    use_obs = bool(obs_hist)
    lat_src = obs_hist if use_obs else history
    src_name = "endpoint_observations" if use_obs else "routing_outcomes"
    min_seg = max(5, cfg.min_samples // 2)
    out = {"latency": [], "error_rate": [], "price": {"staleness": staleness, "realized": []},
           "not_assessed": []}

    def window(h):
        ts = [t for rows in h.values() for (t, *_r) in rows]
        return (min(ts), max(ts)) if ts else None

    for source_hist, kind in ((lat_src, "lat"), (history, "price")):
        w = window(source_hist)
        if w is None or w[1] - w[0] < dt.timedelta(minutes=1):
            continue
        first_f, last_f = _segments(source_hist, w)
        for ep in sorted(source_hist):
            rows = source_hist[ep]
            f = [r for r in rows if first_f(r[0])]
            l_ = [r for r in rows if last_f(r[0])]
            if kind == "lat":
                fl = [r[2] for r in f if r[1] and r[2] is not None]
                ll = [r[2] for r in l_ if r[1] and r[2] is not None]
                if len(fl) >= min_seg and len(ll) >= min_seg:
                    b0 = bootstrap_percentile(fl, 50, seed=f"{cfg.seed}:{ep}:first", replicates=cfg.replicates)
                    b1 = bootstrap_percentile(ll, 50, seed=f"{cfg.seed}:{ep}:last", replicates=cfg.replicates)
                    ratio = b1["point"] / b0["point"] if b0["point"] > 0 else None
                    if ratio and ratio >= cfg.latency_drift_ratio and b1["lo"] > b0["hi"]:
                        out["latency"].append({
                            "endpoint": ep, "source": src_name, "ratio_p50": ratio,
                            "first": {**b0, "n": len(fl)}, "last": {**b1, "n": len(ll)},
                            "threshold_ratio": cfg.latency_drift_ratio,
                            "recommendation": (
                                f"Recommend checking '{ep}': p50 latency rose "
                                f"{b0['point']:.0f} ms -> {b1['point']:.0f} ms between the first "
                                f"and last third of the window (intervals do not overlap).")})
                else:
                    out["not_assessed"].append({"endpoint": ep, "measure": "latency",
                                                "n_first": len(fl), "n_last": len(ll)})
                ef = [(0 if r[1] else 1) for r in f]
                el = [(0 if r[1] else 1) for r in l_]
                if len(ef) >= min_seg and len(el) >= min_seg:
                    rf, rl = sum(ef) / len(ef), sum(el) / len(el)
                    wf, wl_ = wilson(sum(ef), len(ef)), wilson(sum(el), len(el))
                    if rl - rf >= cfg.error_rise and wl_[0] > wf[1]:
                        out["error_rate"].append({
                            "endpoint": ep, "source": src_name,
                            "first": {"rate": rf, "lo": wf[0], "hi": wf[1], "n": len(ef)},
                            "last": {"rate": rl, "lo": wl_[0], "hi": wl_[1], "n": len(el)},
                            "threshold_rise": cfg.error_rise,
                            "recommendation": (
                                f"Recommend checking '{ep}': error rate rose from {rf:.1%} to "
                                f"{rl:.1%} between the first and last third of the window.")})
            else:
                tf = sum(r[4] for r in f if r[1])
                tl = sum(r[4] for r in l_ if r[1])
                nf, nl = sum(1 for r in f if r[1]), sum(1 for r in l_ if r[1])
                if nf >= min_seg and nl >= min_seg and tf > 0 and tl > 0:
                    cf = sum(r[3] for r in f if r[1]) / tf * 1e6
                    cl = sum(r[3] for r in l_ if r[1]) / tl * 1e6
                    if cf > 0 and abs(cl / cf - 1) >= cfg.price_drift_ratio:
                        out["price"]["realized"].append({
                            "endpoint": ep, "first_usd_per_1m": cf, "last_usd_per_1m": cl,
                            "ratio": cl / cf, "threshold": cfg.price_drift_ratio,
                            "recommendation": (
                                f"Recommend checking the price and token mix behind '{ep}': "
                                f"recorded cost per 1M tokens moved {cf:.4f} -> {cl:.4f} USD "
                                f"between the first and last third of the window. This can "
                                f"be a price change or a change in prompt/completion mix.")})
    for k in ("latency", "error_rate"):
        out[k].sort(key=lambda d: d["endpoint"])
    out["price"]["realized"].sort(key=lambda d: d["endpoint"])
    out["not_assessed"].sort(key=lambda d: (d["endpoint"], d["measure"]))
    return out


# --------------------------------------------------------------------------- shadow trials

def shadow_trials(stats: _Stats, table, dom: dict, candidates: list[dict], served_class_onprem_only: dict
                  ) -> dict:
    cfg = stats.cfg
    roster = set(table)
    items: list[dict] = []
    skipped = sorted(c["model"] for c in candidates if c["model"] in roster)
    cands = [c for c in candidates if c["model"] not in roster]
    dominated = {(d["endpoint"], d["workload"]): d for d in dom["by_workload"]}
    for wl in sorted({w for (_, w) in stats.served}):
        mix = _mix(stats, wl)
        eps = [ep for (ep, w) in stats.served if w == wl and ep in table
               and stats.n(ep, wl) >= cfg.min_samples]
        total = sum(stats.n(ep, wl) for ep in eps) or 1
        top = max(eps, key=lambda e: (stats.n(e, wl), e), default=None)
        classes = {}
        for ep in eps:
            c = table[ep]
            classes.setdefault((c["placement"], c["region"], c["prompt_retention"],
                                c["accepts_raw_sensitive"]), []).append(ep)
        for ckey, members in sorted(classes.items()):
            if "unknown" in ckey:
                continue
            live = [e for e in members if (e, wl) not in dominated]
            if not live:
                continue
            ref = min(live, key=lambda e: (_cost_per_1m(table[e], mix) or math.inf, e))
            ref_cost = _cost_per_1m(table[ref], mix)
            if ref_cost is None:
                continue
            for c in cands:
                if (c["placement"], c["region"], c["prompt_retention"],
                        c["accepts_raw_sensitive"] or "unknown") != ckey:
                    continue
                cc = mix * c["price_input"] + (1 - mix) * c["price_output"]
                saving = 1 - cc / ref_cost if ref_cost > 0 else 0.0
                reason = None
                if saving >= cfg.min_saving:
                    reason = "undercuts_current_best"
                elif (top in members and (top, wl) in dominated and cc <= ref_cost
                      and stats.n(top, wl) / total > 0.5):
                    reason = "traffic_on_dominated_endpoint"
                if reason is None:
                    continue
                items.append({
                    "model": c["model"], "workload": wl, "reason": reason,
                    "reference_endpoint": ref, "reference_cost_per_1m": ref_cost,
                    "candidate_cost_per_1m": cc, "saving_vs_reference": saving,
                    "class": dict(zip(("placement", "region", "prompt_retention",
                                       "accepts_raw_sensitive"), ckey)),
                    "n_reference": stats.n(ref, wl), "workload_share_on_reference":
                        stats.n(ref, wl) / total,
                    "recommendation": (
                        f"Recommend a shadow trial of '{c['model']}' for workload '{wl}': at "
                        f"the operator-declared price it is {saving:.0%} cheaper than the "
                        f"cheapest non-dominated endpoint in the same eligibility class "
                        f"('{ref}', n={stats.n(ref, wl)}). Its quality here is unknown; a "
                        f"trial has to establish it. Onboarding is the operator's step.")})
    items.sort(key=lambda d: (d["workload"], d["model"], d["reference_endpoint"]))
    return {"by_workload": items, "already_onboarded_skipped": skipped}


# --------------------------------------------------------------------------- entry point

def advise(records: list[dict], snapshot: dict, *, observations: list[dict] | None = None,
           candidates: list[dict] | None = None, min_samples: int | None = None,
           now: dt.date | None = None, config: AdviceConfig | None = None,
           skipped: dict | None = None) -> dict:
    cfg = config or AdviceConfig()
    if min_samples is not None:
        cfg = AdviceConfig(**{**cfg.__dict__, "min_samples": min_samples})
    validate_snapshot(snapshot)
    table = endpoint_table(snapshot)
    qmap = _quality(snapshot)
    served, attempts, history, bad_ts, dropped = _collect(records)
    stats = _Stats(served, attempts, cfg)
    ref = now
    if ref is None:
        g = _parse_ts(snapshot.get("generated_at"))
        ref = g.date() if g else None
    dom = dominated_endpoints(stats, table, qmap)
    drf = drift(history, observations, table, snapshot, cfg, ref)
    trials = shadow_trials(stats, table, dom, candidates or [], {})
    unpriced = sorted({ep for (ep, _) in served if ep not in table or _cost_per_1m(table[ep], .5) is None})
    recs = ([d["recommendation"] for d in dom["by_workload"]]
            + [d["recommendation"] for d in drf["price"]["staleness"] if d.get("stale")]
            + [d["recommendation"] for k in ("latency", "error_rate") for d in drf[k]]
            + [d["recommendation"] for d in drf["price"]["realized"]]
            + [d["recommendation"] for d in trials["by_workload"]])
    report = {
        "schema": SCHEMA,
        "recommendations_only": True,
        "reference_date": ref.isoformat() if ref else None,
        "config": {"min_samples": cfg.min_samples, "min_saving": cfg.min_saving,
                   "latency_drift_ratio": cfg.latency_drift_ratio,
                   "price_drift_ratio": cfg.price_drift_ratio, "error_rise": cfg.error_rise,
                   "interval": "95% (bootstrap for latency percentiles, Wilson for rates)",
                   "bootstrap_replicates": cfg.replicates, "seed": cfg.seed,
                   "eligible_coverage": ELIGIBLE_COVERAGE},
        "inputs": {"outcome_rows": len(records), "served_rows": sum(len(v) for v in served.values()),
                   "observations": len(observations or []), "candidates": len(candidates or []),
                   "rows_with_unparseable_ts": bad_ts, "dropped_labels": dropped,
                   "skipped_malformed": {"outcomes": (skipped or {}).get("outcomes", 0),
                                         "observations": (skipped or {}).get("observations", 0)}, "unpriced_or_unknown_endpoints": unpriced},
        "limits": list(LIMITS),
        "dominated": dom,
        "drift": drf,
        "shadow_trials": trials,
        "recommendations": recs,
    }
    return _round(report)


# --------------------------------------------------------------------------- markdown

def render_markdown(rep: dict) -> str:
    L = ["> **Recommendations only.** This report changes nothing: it does not onboard, "
         "disable, promote or edit any endpoint. Onboarding stays the only way a model enters.", ""]
    L += ["## Limits", ""] + [f"- {x}" for x in rep["limits"]] + [""]
    cfg, inp = rep["config"], rep["inputs"]
    L += ["## Inputs", "",
          f"- {inp['outcome_rows']} outcome rows ({inp['served_rows']} served), "
          f"{inp['observations']} observations, {inp['candidates']} candidates.",
          f"- Minimum {cfg['min_samples']} served rows per (endpoint, workload); "
          f"intervals are {cfg['interval']}; reference date {rep['reference_date']}."]
    if inp["unpriced_or_unknown_endpoints"]:
        L.append("- Not comparable (no price or not in the snapshot): "
                 + ", ".join(f"`{e}`" for e in inp["unpriced_or_unknown_endpoints"]))
    L += ["", "## Dominated endpoints", ""]
    dom = rep["dominated"]
    if not dom["by_workload"]:
        L.append("None flagged.")
    for d in dom["by_workload"]:
        e = d["evidence"]
        L += [f"- {d['recommendation']}",
              f"  - Evidence: cost/1M {e['cost_per_1m']['dominator']:.4f} vs "
              f"{e['cost_per_1m']['dominated']:.4f}; p50 ms "
              f"{e['latency_p50_ms']['dominator']['point']:.0f} "
              f"[{e['latency_p50_ms']['dominator']['lo']:.0f}-{e['latency_p50_ms']['dominator']['hi']:.0f}] vs "
              f"{e['latency_p50_ms']['dominated']['point']:.0f} "
              f"[{e['latency_p50_ms']['dominated']['lo']:.0f}-{e['latency_p50_ms']['dominated']['hi']:.0f}]; "
              f"not compared: {', '.join(e['measures_not_compared']) or 'none'}."]
    for ep, v in dom["endpoints"].items():
        if v["dominated_everywhere"]:
            note = (f"; workloads with too few samples were not assessed "
                    f"({', '.join(v['unassessed_workloads'])})" if v["unassessed_workloads"] else "")
            L.append(f"- `{ep}` is dominated in every workload it has enough samples for "
                     f"({', '.join(v['dominated_in'])}){note}.")
    if dom["insufficient_samples"]:
        L += ["", "Too few samples to judge: " + ", ".join(
            f"`{d['endpoint']}`/{d['workload']} (n={d['n']})" for d in dom["insufficient_samples"])]
    L += ["", "## Drift", ""]
    dr = rep["drift"]
    items = ([x["recommendation"] for x in dr["price"]["staleness"] if x.get("recommendation")]
             + [x["recommendation"] for x in dr["price"]["realized"]]
             + [x["recommendation"] for x in dr["latency"]]
             + [x["recommendation"] for x in dr["error_rate"]])
    L += [f"- {t}" for t in items] or ["None flagged."]
    L += ["", "## Shadow-trial candidates", ""]
    tr = rep["shadow_trials"]["by_workload"]
    L += [f"- {t['recommendation']}" for t in tr] or ["None."]
    if rep["shadow_trials"]["already_onboarded_skipped"]:
        L.append("- Already onboarded, skipped: " + ", ".join(
            f"`{m}`" for m in rep["shadow_trials"]["already_onboarded_skipped"]))
    return "\n".join(L) + "\n"
