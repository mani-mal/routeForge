"""P3c-4: a capacity model for the policy simulator (offline, operator-run).

The simulator predicts routes, cost, latency and rejections under a policy
change. This module adds the question it could not answer: can the endpoints
that traffic lands on carry it?

**Stated capacity against replayed demand.** Nothing here is measured, and
nothing here manages capacity -- RouteForge deploys, scales and load-balances
no inference. An operator STATES limits for an endpoint (a `--capacity` file
for the deployment as it is, a proposal's `capacity` key for what a change
would make it), exactly as they state `workload.token_scale` or an
endpoint's `latency_ms`. Demand is computed from the rows replay already
routed: per arm, per endpoint, per time bucket.

    requests/min   = requests ARRIVING in the bucket, per minute
    tokens/min     = prompt + completion tokens of those requests, per minute
    out tokens/min = completion tokens of those requests, per minute
    concurrency    = milliseconds of service time that fall IN the bucket,
                     over the bucket's length: the mean number of requests
                     in flight during it

A request is in service from its estimated arrival for its service time
(`service_time`: its own recorded latency where replay serves it on the
endpoint that served it), and that time is spread over every bucket it runs
through. So one request is never more than one request of concurrency.

**What "in flight" means depends on the service time.** A RECORDED latency
is what RouteForge recorded for the whole request: it includes RouteForge's
own time around the backend call and any time the request waited in the
endpoint's queue. Concurrency built from recorded rows is therefore the
number in flight at RouteForge AS RECORDED, waiting included -- not the
number an idle endpoint would have had in service. A row that records
`backend_ms` and `request_started_at` (B66 item 9) is placed by them
instead: its arrival is recorded, and its service time is the served
backend call's own duration (still including the endpoint's own queue).
Rows written before those columns are placed exactly as before. Only an asserted
latency is a service time free of waiting, and only if the operator's
figure is. A tier default is neither: it is a routing constant, and no
concurrency figure is computed from it (`TIER_DEFAULT_SERVICE_TIME`).

Utilisation is demand divided by the stated limit. A peak is a maximum over
buckets and is never reported alone: beside it are the mean over the whole
window (`mean_window`, the time-average), the share of the window's buckets
above the limit (`buckets_over_share`) and the mean over the endpoint's
active buckets (`mean_active`). The window ends where the last recorded
request ended; service time an arm places after it is in no bucket and is
reported as a share (`service_after_window_share`). There is no queueing
model, no predicted rejection and no predicted delay: RouteForge does not
know what an endpoint does above a stated limit (`CAPACITY_CAVEAT`).

Everything that decides a figure is exact integer arithmetic on
milliseconds, requests and tokens; a volume scale multiplies the exact
integer total of the applications that share it, once. The block does not
depend on the order rows come in, and a uniform scale moves no peak to
another bucket.

Never ranks a scenario and never proposes a remedy. Never imported by
serving code (`tests/eval/test_isolation.py`).
"""
from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from fractions import Fraction

from app.eval.proposal import (CAPACITY_LIMITS, MAX_VOLUME_SCALE, ProposalError, _check_keys,
                               _finite_number, _finite_positive, _opt_dict, validate_capacity_limits,
                               volume_scale_block)
from app.eval.scenario import ALL_APPS
from app.eval.simulate import RowResult, _parse_ts, _utc, replay_tokens

SCHEMA = "routeforge.capacity-assumptions/v1"
_SCHEMA_PREFIX = "routeforge.capacity-assumptions/"
_SCHEMA_MAJOR = "v1"
#: The model's id. NOT the first model's ("bucketed_offered_load"), which
#: counted a request's whole service time in the bucket it arrived in: a
#: block written by that model must never be read as one of this.
METHOD = "spread_offered_load"

DEFAULT_BUCKET_SECONDS = 60
MAX_BUCKET_SECONDS = 86_400
DEFAULT_MIN_BUCKETS = 10

ARMS = ("current", "proposed")
#: stated limit -> the demand it is compared with.
DEMAND_FOR = {"max_concurrency": "concurrency",
              "requests_per_minute": "requests_per_minute",
              "tokens_per_minute": "tokens_per_minute",
              "output_tokens_per_minute": "output_tokens_per_minute"}
DEMANDS = tuple(DEMAND_FOR[limit] for limit in CAPACITY_LIMITS)

#: What a capacity figure does NOT model, as stable ids for `capacity.not_modelled`.
#: `moved_request_latency`: a request replay moves to an endpoint it never ran
#: on gets a MODEL of its service time there -- the endpoint's fitted line on
#: completion tokens (B66 item 3) or its mean -- not one of its own.
NOT_MODELLED = ("queueing", "batching", "autoscaling", "engine_concurrency", "external_load",
                "sub_bucket_bursts", "failover_load", "moved_request_latency",
                "overload_behaviour")

_TOP_KEYS = frozenset({"schema", "title", "endpoints", "workload"})
_WORKLOAD_KEYS = frozenset({"volume_scale", "apps"})
_WORKLOAD_APP_KEYS = frozenset({"volume_scale"})

#: Why a `max_concurrency` entry carries no figure (`limits.<limit>.not_computed`):
#: the only service time replay has for the endpoint in that arm is the tier
#: default of `config/routing.yaml`, a routing-score constant.
TIER_DEFAULT_SERVICE_TIME = "tier_default_service_time"

# A bucket is "over" a limit only when demand exceeds it by more than float
# noise: demand of exactly the limit is 100%, which is not above 100%.
_OVER = 1e-9


class CapacityError(ValueError):
    """A `--capacity` file load/validate error, or a capacity flag out of
    range. Always names the offending location, like `ProposalError`."""

    def __init__(self, where: str, message: str) -> None:
        self.where = where
        self.message = message
        super().__init__(f"{where}: {message}")


@dataclass(frozen=True)
class CapacityPlan:
    """Everything the capacity model was told, apart from what a proposal
    adds: the bucket length, the shortest window it will report on, and the
    BASE assumptions of a `--capacity` file -- limits and a volume scale
    that hold in BOTH arms. All empty without a file."""

    bucket_seconds: int = DEFAULT_BUCKET_SECONDS
    min_buckets: int = DEFAULT_MIN_BUCKETS
    limits: dict[str, dict[str, float]] = field(default_factory=dict)
    volume: dict[str, float] = field(default_factory=dict)
    file_sha256: str | None = None
    #: endpoint -> where its limits came from: `capacity_file` or
    #: `snapshot_declaration` (B66). Empty when nothing is stated.
    sources: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for flag, value, top in (("--capacity-bucket", self.bucket_seconds, MAX_BUCKET_SECONDS),
                                 ("--capacity-min-buckets", self.min_buckets, None)):
            if (not isinstance(value, int) or isinstance(value, bool) or value < 1
                    or (top is not None and value > top)):
                raise CapacityError(
                    flag, "must be an integer >= 1" + (f" and <= {top}" if top else ""))


def load_capacity(path: str) -> tuple[dict, str]:
    """Read a `--capacity` JSON file. Returns `(doc, sha256 hex)` -- the hash
    is over the raw file bytes. Shape only: the schema, the closed key sets
    and every value's range. `build_plan` checks it against a snapshot."""
    with open(path, "rb") as f:
        raw = f.read()
    digest = hashlib.sha256(raw).hexdigest()
    try:
        doc = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise CapacityError("file", f"invalid JSON: {exc}") from exc
    try:
        _validate_file(doc)
    except ProposalError as exc:
        raise CapacityError(exc.where, exc.message) from exc
    return doc, digest


def _validate_file(doc) -> None:
    schema = doc.get("schema") if isinstance(doc, dict) else None
    if not isinstance(schema, str) or not schema.startswith(_SCHEMA_PREFIX):
        raise CapacityError("schema", f"must start with {_SCHEMA_PREFIX!r}; got {schema!r}")
    major = schema[len(_SCHEMA_PREFIX):].split(".", 1)[0]
    if major != _SCHEMA_MAJOR:
        raise CapacityError("schema", f"major version must be {_SCHEMA_MAJOR!r}; got {major!r}")
    _check_keys(doc, _TOP_KEYS, "")
    if doc.get("title") is not None and not isinstance(doc["title"], str):
        raise CapacityError("title", "must be a string")
    for slug, limits in _opt_dict(doc, "endpoints", "endpoints").items():
        validate_capacity_limits(f"endpoints.{slug}", limits)
    workload = _opt_dict(doc, "workload", "workload")
    _check_keys(workload, _WORKLOAD_KEYS, "workload")
    _validate_volume("workload", workload)
    for app_id, fields in _opt_dict(workload, "apps", "workload.apps").items():
        _check_keys(fields, _WORKLOAD_APP_KEYS, f"workload.apps.{app_id}")
        _validate_volume(f"workload.apps.{app_id}", fields)


def _validate_volume(loc: str, fields: dict) -> None:
    if "volume_scale" in fields:
        value = fields["volume_scale"]
        if not (_finite_number(value) and 0 < value <= MAX_VOLUME_SCALE):
            raise CapacityError(f"{loc}.volume_scale",
                                f"must be a finite number > 0 and <= {MAX_VOLUME_SCALE}")


SOURCE_FILE = "capacity_file"
SOURCE_DECLARATION = "snapshot_declaration"
#: onboarded-row key -> the `CAPACITY_LIMITS` key it declares. `max_concurrent`
#: is B82's ENFORCED admission limit, read here as `max_concurrency` (one
#: owner, no second column); the other three are declaration-only.
DECLARED_KEYS = {"max_concurrent": "max_concurrency",
                 "declared_requests_per_minute": "requests_per_minute",
                 "declared_tokens_per_minute": "tokens_per_minute",
                 "declared_output_tokens_per_minute": "output_tokens_per_minute"}


def declared_limits(snapshot: dict) -> dict[str, dict[str, float]]:
    """`{slug: {limit: value}}` the snapshot's onboarded rows declare, in
    `CAPACITY_LIMITS` keys. A missing or null key is "not declared" (a
    snapshot exported before B66 carries none and declares nothing); a value
    that is not a finite number > 0 raises `CapacityError`."""
    out: dict[str, dict[str, float]] = {}
    for row in snapshot.get("onboarded") or []:
        stated: dict[str, float] = {}
        for key, limit in DECLARED_KEYS.items():
            value = row.get(key)
            if value is None:
                continue
            if not _finite_positive(value):
                raise CapacityError(f"onboarded.{row['slug']}.{key}",
                                    "must be a finite number > 0 (or null for \"not declared\")")
            stated[limit] = float(value)
        if stated:
            out[row["slug"]] = {limit: stated[limit] for limit in CAPACITY_LIMITS
                                if limit in stated}
    return out


def build_plan(doc: dict | None, sha256: str | None, snapshot: dict, *,
               bucket_seconds: int = DEFAULT_BUCKET_SECONDS,
               min_buckets: int = DEFAULT_MIN_BUCKETS) -> CapacityPlan:
    """The plan for one run. `doc` is a loaded `--capacity` file or None.
    Every endpoint it names must be in `snapshot` -- an onboarded row
    (enabled or not) or a priced YAML pool model -- and every application
    too: a typo must never read as "no limit stated"."""
    declared = declared_limits(snapshot)
    if doc is None:
        return CapacityPlan(bucket_seconds=bucket_seconds, min_buckets=min_buckets,
                            limits=declared,
                            sources={slug: SOURCE_DECLARATION for slug in declared})
    pricing = snapshot["settings"].get("pricing")
    priced = pricing.get("models") if isinstance(pricing, dict) else None
    known = ({row["slug"] for row in snapshot["onboarded"]}
             | (set(priced) if isinstance(priced, dict) else set()))
    limits: dict[str, dict[str, float]] = dict(declared)
    sources = {slug: SOURCE_DECLARATION for slug in declared}
    for slug, stated in sorted((doc.get("endpoints") or {}).items()):
        if slug not in known:
            raise CapacityError(f"endpoints.{slug}",
                                "not an onboarded endpoint or a priced model in the snapshot")
        # The file wins per endpoint: what it states for a slug replaces
        # that slug's declaration whole, so a report never mixes the file and
        # the declaration for one endpoint. (Only a proposal's `capacity` key
        # overrides limit by limit; `shadow_plan` labels that `proposal`.)
        limits[slug] = {key: float(stated[key]) for key in CAPACITY_LIMITS if key in stated}
        sources[slug] = SOURCE_FILE
    app_ids = {entry["application_id"] for entry in snapshot["apps"]}
    workload = doc.get("workload") or {}
    for app_id in workload.get("apps") or {}:
        if app_id == ALL_APPS:
            raise CapacityError(f"workload.apps.{app_id}",
                                "application id '*' is reserved for the global value")
        if app_id not in app_ids:
            raise CapacityError(f"workload.apps.{app_id}", "unknown application")
    return CapacityPlan(bucket_seconds=bucket_seconds, min_buckets=min_buckets, limits=limits,
                        volume=volume_scale_block(workload), file_sha256=sha256,
                        sources=sources)


def plan_inputs(plan: CapacityPlan) -> dict:
    """What goes into a document's `inputs.capacity`, and so into its id."""
    return {"file_sha256": plan.file_sha256, "bucket_seconds": plan.bucket_seconds,
            "min_buckets": plan.min_buckets}


def states_capacity(proposal: dict | None) -> bool:
    """True when the proposal states a limit for at least one endpoint."""
    return any(((proposal or {}).get("capacity") or {}).values())


def sets_volume(proposal: dict | None) -> bool:
    """True when the proposal sets `workload.volume_scale` anywhere."""
    return bool(volume_scale_block((proposal or {}).get("workload")))


#: B66 item 4: an endpoint whose limits a proposal's `capacity` key overrides,
#: in a plan built for shadow prices over that proposal (`shadow_plan`).
SOURCE_PROPOSAL = "proposal"
#: Defines `SOURCE_PROPOSAL` wherever it is printed (`window_lines`).
PROPOSAL_SOURCE_NOTE = (
    "`proposal` means the proposal's `capacity` key, laid over that endpoint's base limits "
    "limit by limit: a limit the proposal does not state keeps its value from the "
    "`--capacity` file or the snapshot's declaration."
)


def shadow_plan(plan: CapacityPlan, proposal: dict | None) -> CapacityPlan:
    """B66 item 4: the plan shadow prices measure BOTH arms against when the
    baseline is the snapshot with `proposal` applied -- the proposal's
    proposed-arm limits and volume, exactly as `capacity_block` builds them
    (base limits overridden limit by limit; base volume times the
    proposal's), as the plan's base. A relaxation changes policy, not
    capacity, so the baseline and every relaxation share them. With no
    proposal, `plan` itself."""
    if proposal is None:
        return plan
    stated = proposal.get("capacity") or {}
    limits = {slug: {**plan.limits.get(slug, {}),
                     **{key: float(value) for key, value in stated.get(slug, {}).items()}}
              for slug in sorted({*plan.limits, *stated})}
    proposal_volume = volume_scale_block(proposal.get("workload"))
    volume: dict[str, float] = {}
    if ALL_APPS in plan.volume or ALL_APPS in proposal_volume:
        volume[ALL_APPS] = volume_for(plan.volume, ALL_APPS) * volume_for(proposal_volume, ALL_APPS)
    for app_id in sorted({*plan.volume, *proposal_volume} - {ALL_APPS}):
        # The product `capacity_block` takes for the proposed arm, in the same order.
        volume[app_id] = volume_for(plan.volume, app_id) * volume_for(proposal_volume, app_id)
    sources = {**plan.sources, **{slug: SOURCE_PROPOSAL for slug in stated if stated[slug]}}
    return CapacityPlan(bucket_seconds=plan.bucket_seconds, min_buckets=plan.min_buckets,
                        limits=limits, volume=volume, file_sha256=plan.file_sha256,
                        sources=dict(sorted(sources.items())))


# --- placement (spec §5.2) ----------------------------------------------------------

_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_MILLISECOND = timedelta(milliseconds=1)
#: The longest service time the model will place: 24 hours. A recorded
#: latency above it is unusable (like a negative or non-finite one); an
#: asserted or replayed one above it is refused.
MAX_SERVICE_MS = 86_400_000


def written_ms(row: dict) -> int | None:
    """When the outcome row was written, in whole milliseconds since the
    Unix epoch (floor, exact integer arithmetic), or None with no `ts`."""
    ts = row.get("ts")
    if not ts:
        return None
    return (_utc(_parse_ts(ts)) - _EPOCH) // _MILLISECOND


def recorded_ms(row: dict) -> int | None:
    """The row's recorded `latency_ms` in whole milliseconds (nearest), or
    None when it is unusable: missing, not a number, negative, non-finite
    or above `MAX_SERVICE_MS`."""
    latency = row.get("latency_ms")
    if not _finite_number(latency) or latency < 0 or latency > MAX_SERVICE_MS:
        return None
    return round(latency)


def started_ms(row: dict) -> int | None:
    """B66 item 9: the row's RECORDED start (`request_started_at`, when the
    request entered RouteForge) in whole milliseconds since the epoch (floor),
    or None when it is unusable: missing (every row written before the
    column), not an ISO-8601 string, or after the row was written."""
    value = row.get("request_started_at")
    if not isinstance(value, str):
        return None
    try:
        started = (_utc(_parse_ts(value)) - _EPOCH) // _MILLISECOND
    except ValueError:
        return None
    written = written_ms(row)
    return None if written is None or started > written else started


def backend_ms(row: dict) -> int | None:
    """B66 item 9: the row's `backend_ms` -- the served backend call's own
    duration -- or None when it is unusable: missing (every row written
    before the column), not a number, a bool, negative, non-finite or above
    `MAX_SERVICE_MS`."""
    value = row.get("backend_ms")
    if isinstance(value, bool) or not _finite_number(value) or not 0 <= value <= MAX_SERVICE_MS:
        return None
    return round(value)


def service_ms_recorded(row: dict) -> int | None:
    """The row's own recorded service time in whole milliseconds: its usable
    `backend_ms` (`backend_ms`), else its recorded `latency_ms`
    (`recorded_ms`) -- RouteForge's figure for the whole request."""
    backend = backend_ms(row)
    return backend if backend is not None else recorded_ms(row)


def arrival_ms(row: dict) -> int | None:
    """The row's ARRIVAL in milliseconds since the epoch, or None with no
    `ts`. Recorded when the row carries a usable `request_started_at`
    (`started_ms`, B66 item 9). Otherwise ESTIMATED: `ts` is when the outcome
    row was written -- the END of the request
    (`docs/reference/routing-outcomes.md` §3.2) -- so arrival is `ts` minus
    the row's recorded latency; an unusable latency subtracts nothing. It is
    a property of the recorded request: the same in both arms, whichever
    service time an arm gives the row."""
    written = written_ms(row)
    if written is None:
        return None
    started = started_ms(row)
    return started if started is not None else written - (recorded_ms(row) or 0)


def arrival_bucket(row: dict, bucket_seconds: int) -> int | None:
    """The index of the bucket `row` ARRIVED in, or None when it has no
    `ts`. Buckets are aligned to the Unix epoch, so a row's bucket does not
    depend on which other rows the export holds. Integer milliseconds
    throughout: no float decides a boundary."""
    arrival = arrival_ms(row)
    return None if arrival is None else arrival // (bucket_seconds * 1000)


def _last_recorded_bucket(row: dict, bucket_seconds: int) -> int | None:
    """The last bucket the RECORDED request was in service in: the bucket
    of its last millisecond, `[arrival, written)`; its arrival bucket when
    it has no usable latency."""
    written = written_ms(row)
    if written is None:
        return None
    return (written - (1 if written > arrival_ms(row) else 0)) // (bucket_seconds * 1000)


def bucket_start(index: int, bucket_seconds: int) -> str:
    """A bucket's start as an ISO-8601 UTC timestamp."""
    return (_EPOCH + timedelta(seconds=index * bucket_seconds)).isoformat()


def volume_for(volume: dict[str, float], app_id: str) -> float:
    """The app's own `volume_scale`, else the global one, else 1.0."""
    return volume.get(app_id, volume.get(ALL_APPS, 1.0))


# --- service time (spec §5.4) -------------------------------------------------------

#: Where a row's service time came from. `asserted` is tried first and
#: replaces the rest; then `recorded`, `endpoint_fit` (B66 item 3),
#: `endpoint_mean` and `replay`, in that order.
SERVICE_TIME_SOURCES = ("recorded", "endpoint_fit", "endpoint_mean", "replay", "asserted")


def served_alone_by(row: dict) -> str | None:
    """The endpoint whose service time the row records: the one that served
    it (`status == "ok"`) on a single attempt, when its latency is usable.
    None otherwise -- a row that failed over carries the failed attempts'
    time too, and it cannot be divided between them.

    B66 item 9: a row with a usable `backend_ms` records the SERVED call's
    own duration and nothing else, so it is served by `chosen` whatever came
    before it -- a failover or an escalation."""
    if row.get("status") != "ok":
        return None
    if backend_ms(row) is not None:
        return row.get("chosen") or None
    attempts = row.get("attempts") or []
    if len(attempts) != 1 or row.get("chosen") != attempts[0]:
        return None
    return attempts[0] if recorded_ms(row) is not None else None


def endpoint_means(results: list[RowResult]) -> dict[str, int]:
    """Each endpoint's MEAN recorded latency in whole milliseconds, over the
    simulated rows it served alone (`served_alone_by`). The mean, not the
    median replay reports: offered load is rate times MEAN service time."""
    sums: dict[str, list[int]] = {}
    for r in results:
        slug = served_alone_by(r.row)
        if slug is not None:
            pair = sums.setdefault(slug, [0, 0])
            pair[0] += service_ms_recorded(r.row)
            pair[1] += 1
    # Round half up, in integers: independent of the order rows came in.
    return {slug: (2 * total + n) // (2 * n) for slug, (total, n) in sums.items()}


# --- service time of a row that moves (B66 item 3) -----------------------------------

#: The fewest rows a fit is made from: the same floor as `--min-rows`.
FIT_MIN_ROWS = 30
#: The fewest distinct completion counts, and the narrowest range of them, a
#: fit needs: a line through one cluster of sizes says nothing about others.
FIT_MIN_DISTINCT = 5
FIT_MIN_SPREAD = 32
#: `verify_mode`s whose `backend_ms` is the time a stream was OPEN (per-chunk
#: redaction, slow-client backpressure): occupancy, not a function of tokens.
STREAMED_VERIFY_MODES = frozenset({"waived_stream", "incremental"})
#: Why an endpoint's fit is not used, in the order the gates are checked.
FIT_REJECTIONS = ("too_few_rows", "no_token_spread", "negative_slope",
                  "negative_at_range_start", "check_not_possible", "no_better_than_mean")
#: A share of an arm's fitted service time on an endpoint from clamped rows
#: that gets a sentence.
MATERIAL_CLAMPED_SHARE = 0.1


def fit_completion_tokens(row: dict) -> int | None:
    """The row's BACKEND-reported completion count, or None when it has none:
    not an integer >= 0, or the row's token counts are RouteForge's own
    estimate (`replay_tokens`: a served call that reported no usage)."""
    value = row.get("completion_tokens")
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return None if replay_tokens(row)[2] else value


def _ols(points: list[tuple[int, int]]) -> tuple[Fraction, Fraction] | None:
    """`(intercept, slope)` of the least-squares line of `S` on `c` over
    `(c, S)` integer pairs, as exact `Fraction`s, or None when every `c` is
    the same. Integer sums, so the result does not depend on their order."""
    n = len(points)
    sc = sum(c for c, _ in points)
    ss = sum(s for _, s in points)
    scc = sum(c * c for c, _ in points)
    scs = sum(c * s for c, s in points)
    denominator = n * scc - sc * sc
    if not denominator:
        return None
    slope = Fraction(n * scs - sc * ss, denominator)
    return Fraction(ss) / n - slope * Fraction(sc, n), slope


def _half_up(value: Fraction) -> int:
    """`value` rounded half up to an integer, exactly."""
    return math.floor(value + Fraction(1, 2))


@dataclass(frozen=True)
class ServiceFit:
    """One endpoint's straight line of `backend_ms` on completion tokens over
    the calls it served alone (`endpoint_fits`), and whether it passed every
    gate. Every number is an exact `Fraction`: no float decides a gate."""

    n: int
    c_min: int
    c_max: int
    intercept: Fraction | None = None
    slope: Fraction | None = None
    rejected: str | None = None
    mae_mean: Fraction | None = None     # the first half's mean, on the second half
    mae_fit: Fraction | None = None      # the first half's fit, on the second half

    @property
    def used(self) -> bool:
        return self.rejected is None

    def clamp(self, completion: int) -> int:
        """`completion` moved into the fitted range `[c_min, c_max]` (owner
        decision D2): never a prediction past the endpoint's own evidence."""
        return min(max(completion, self.c_min), self.c_max)

    def exact(self, completion: int) -> Fraction:
        """The unrounded fitted service time at `completion`, clamped."""
        return self.intercept + self.slope * self.clamp(completion)

    def predict(self, completion: int) -> int:
        """The fitted service time in whole milliseconds (half up), clamped."""
        return _half_up(self.exact(completion))

    def to_block(self) -> dict:
        def num(value: Fraction | None) -> float | None:
            return None if value is None else float(value)

        checked = self.mae_mean is not None
        return {"basis": "backend_ms", "n": self.n, "used": self.used,
                "rejected": self.rejected,
                "intercept_ms": num(self.intercept),
                "ms_per_completion_token": num(self.slope),
                "completion_range": [self.c_min, self.c_max],
                "fit_check": ({"mae_mean_ms": _half_up(self.mae_mean),
                               "mae_fit_ms": _half_up(self.mae_fit)} if checked else None)}


def fit_sets(results: list[RowResult]) -> dict[str, list[tuple[int, str, int, int]]]:
    """Per endpoint, the calls a fit is made from: `(written ms, request_id,
    completion tokens, backend_ms)` for every simulated row the endpoint served
    alone (`served_alone_by`) with a usable `backend_ms`, a backend-reported
    completion count, and no streamed `verify_mode` (owner decision D1: rows
    without `backend_ms` -- every row written before the column -- never enter
    a fit) and a `ts`. Sorted by time, then request id."""
    sets: dict[str, list[tuple[int, str, int, int]]] = {}
    for r in results:
        slug = served_alone_by(r.row)
        backend = backend_ms(r.row)
        completion = fit_completion_tokens(r.row)
        written = written_ms(r.row)
        # A row with no `ts` has no place in the time split (and none in a bucket).
        if (slug is None or backend is None or completion is None or written is None
                or r.row.get("verify_mode") in STREAMED_VERIFY_MODES):
            continue
        sets.setdefault(slug, []).append(
            (written, str(r.row.get("request_id")), completion, backend))
    return {slug: sorted(points) for slug, points in sorted(sets.items())}


def _has_spread(counts: list[int]) -> bool:
    """Gate 2's rule: enough distinct completion counts over a wide enough range."""
    return (len(set(counts)) >= FIT_MIN_DISTINCT
            and max(counts) - min(counts) >= FIT_MIN_SPREAD)


def _time_split(points: list[tuple[int, str, int, int]]) -> tuple[Fraction, Fraction] | None:
    """`(mae_mean, mae_fit)`: fit on the earlier half of the (time-sorted)
    fit set and predict the later half, against the earlier half's mean. The
    earlier half's line is clamped into its own range. None when the earlier
    half does not meet gate 2's spread rule itself: its "line" would then be
    its mean, the two errors equal by construction, and the check would test
    nothing."""
    half = len(points) // 2
    first = [(c, s) for _, _, c, s in points[:half]]
    second = [(c, s) for _, _, c, s in points[half:]]
    if not _has_spread([c for c, _ in first]):
        return None
    mean = Fraction(sum(s for _, s in first), len(first))
    line = _ols(first)
    low, high = min(c for c, _ in first), max(c for c, _ in first)

    def mae(predict: Callable[[int], Fraction]) -> Fraction:
        return Fraction(sum(abs(s - predict(c)) for c, s in second)) / len(second)

    return mae(lambda c: mean), mae(lambda c: line[0] + line[1] * min(max(c, low), high))


def fit_endpoint(points: list[tuple[int, str, int, int]]) -> ServiceFit:
    """The fit for one endpoint's fit set (`fit_sets`), gated: the first gate
    that fails names the reason, and a rejected fit is never used."""
    pairs = [(c, s) for _, _, c, s in points]
    counts = [c for c, _ in pairs]
    n, c_min, c_max = len(pairs), min(counts), max(counts)
    if n < FIT_MIN_ROWS:
        return ServiceFit(n, c_min, c_max, rejected="too_few_rows")
    if not _has_spread(counts):
        return ServiceFit(n, c_min, c_max, rejected="no_token_spread")
    intercept, slope = _ols(pairs)
    if slope < 0:
        return ServiceFit(n, c_min, c_max, intercept, slope, rejected="negative_slope")
    if intercept + slope * c_min < 0:
        return ServiceFit(n, c_min, c_max, intercept, slope, rejected="negative_at_range_start")
    check = _time_split(points)
    if check is None:
        return ServiceFit(n, c_min, c_max, intercept, slope, rejected="check_not_possible")
    mae_mean, mae_fit = check
    # Strict: a tie is no evidence that the line beats the mean.
    return ServiceFit(n, c_min, c_max, intercept, slope,
                      rejected=None if mae_fit < mae_mean else "no_better_than_mean",
                      mae_mean=mae_mean, mae_fit=mae_fit)


def endpoint_fits(results: list[RowResult]) -> dict[str, ServiceFit]:
    """`{endpoint: ServiceFit}` for every endpoint with a non-empty fit set
    (`fit_sets`), used or rejected. Empty on an export without `backend_ms`.
    A fit is never borrowed from another endpoint, even one with the same
    model behind it."""
    return {slug: fit_endpoint(points) for slug, points in fit_sets(results).items()}


#: Where replay's own latency for an endpoint came from, by
#: `ArmResult.latency_source`: `(the location to name, what to call it)`.
#: Nobody wrote `endpoints.<slug>.latency_ms` for these.
_REPLAY_LATENCY = {
    "signal": ("snapshot.signals.{slug}.latency_ms", "the snapshot's latency signal"),
    "observed": ("export.latency_ms (rows served by {slug})", "the median recorded latency"),
    "tier_default": ("snapshot.settings.routing.signals.tier_latency_ms",
                     "the tier default latency"),
}


def _placeable_ms(latency: float | None, slug: str, source: str | None) -> int:
    """`latency` in whole milliseconds, or a `CapacityError` naming where
    the value came from when it cannot be placed: the proposal's key for an
    asserted latency (`source == "proposal"`), else replay's real source."""
    if _finite_number(latency) and 0 <= latency <= MAX_SERVICE_MS:
        return round(latency)
    if source == "proposal":
        where, what = f"endpoints.{slug}.latency_ms", "the asserted latency"
    else:
        where, what = _REPLAY_LATENCY.get(
            source, ("replay latency for {slug}", "replay's latency for the endpoint"))
        where = where.format(slug=slug)
    raise CapacityError(
        where, f"{what} for {slug}, {latency!r} ms, cannot be placed: a service time is a "
               f"finite number of milliseconds from 0 to {MAX_SERVICE_MS} (24 hours)")


def service_time(r: RowResult, arm: str, means: dict[str, int],
                 fits: dict[str, ServiceFit] | None = None) -> tuple[int, str]:
    """`(milliseconds, source)` for a row `arm` routed (spec §5.4):

    - `asserted`: the proposal asserts a latency for the arm's endpoint. It
      is the operator's claim about the endpoint under that scenario, so it
      replaces every other source;
    - `recorded`: the arm serves the row on the endpoint that served it
      alone, so the row's own recorded latency is its service time there;
    - `endpoint_fit` (B66 item 3): the endpoint has a fit that passed every
      gate (`fits`, `endpoint_fits`): its straight line of `backend_ms` on
      completion tokens at the arm's completion count, clamped into the
      fitted range. It applies to every row that would otherwise get the
      mean: a row the arm moves, and a row recorded as failed that it routes;
    - `endpoint_mean`: the endpoint's mean recorded latency (`means`);
    - `replay`: no simulated row was served alone by the endpoint, so the
      one latency replay has for it -- the snapshot's signal, else the tier
      default (`ArmResult.latency_source` says which). A tier default is
      placed like any other, so service time stays conserved, but it is not
      a service time: `_arm_block` computes no concurrency figure from it."""
    result = getattr(r, arm)
    if result.latency_source == "proposal":
        return _placeable_ms(result.latency_ms, result.model, "proposal"), "asserted"
    if served_alone_by(r.row) == result.model:
        return service_ms_recorded(r.row), "recorded"
    fit = (fits or {}).get(result.model)
    if fit is not None and fit.used:
        return fit.predict(result.completion_tokens or 0), "endpoint_fit"
    if result.model in means:
        return means[result.model], "endpoint_mean"
    return _placeable_ms(result.latency_ms, result.model, result.latency_source), "replay"


# --- demand (spec §5) ---------------------------------------------------------------

#: Indices into one application's exact integer load in one bucket:
#: `[requests, tokens, output_tokens, service_ms]`.
REQUESTS, TOKENS, OUTPUT_TOKENS, SERVICE_MS = range(4)


@dataclass
class EndpointLoad:
    """One endpoint's load in one arm, as EXACT integers per (bucket,
    application): no volume scale is applied here, and no float is summed,
    so the figures cannot depend on the order rows came in.

    A row's requests and tokens are in the bucket it ARRIVED in (a rate
    limit counts admissions); its output tokens are ALSO kept spread over
    its service interval (`output_spread`, B66 item 6), which is what a
    stated `output_tokens_per_minute` is checked against. Its service time
    is in every bucket its service interval `[arrival, arrival + service
    time)` overlaps, by the milliseconds of overlap -- so one request is
    never more than one request's worth of concurrency in any bucket."""

    cells: dict[int, dict[str, list[int]]] = field(default_factory=dict)
    # Service milliseconds past the window's last bucket, per application:
    # in no bucket, and reported so service time is conserved.
    after_window: dict[str, int] = field(default_factory=dict)
    rows: int = 0
    sources: dict[str, int] = field(
        default_factory=lambda: {source: 0 for source in SERVICE_TIME_SOURCES})
    service_ms: int = 0              # every row's service time, unscaled
    service_max_ms: int = 0
    replay_ms: int = 0               # the part of `service_ms` from source "replay"
    replay_sources: set[str] = field(default_factory=set)
    estimated_token_rows: int = 0
    #: B66 item 10: per bucket, the part of `SERVICE_MS` (all applications)
    #: placed from a TIER DEFAULT. Not a service time, so a bucket it alone
    #: reaches is not active when concurrency is withheld (`_arm_block`).
    default_ms: dict[int, int] = field(default_factory=dict)
    #: B66 item 3: the part of `service_ms` from source `endpoint_fit`, and
    #: the rows (and their milliseconds) whose completion count was clamped
    #: into the fitted range.
    fit_ms: int = 0
    fit_clamped_rows: int = 0
    fit_clamped_ms: int = 0
    #: Fitted rows whose completion count is RouteForge's output estimate
    #: (no backend count: a failure row): not counted as clamped.
    fit_estimated_rows: int = 0
    #: B66 item 6: per application, the completion tokens of rows whose
    #: service interval ends after their arrival bucket (a disclosure: the
    #: rows the spread below can move, all their tokens counted).
    spanning_output: dict[str, int] = field(default_factory=dict)
    #: B66 item 6 (approach A): per bucket and application, the completion
    #: tokens SPREAD evenly over each row's service interval, in whole tokens
    #: (`spread_segments`). What a stated `output_tokens_per_minute` is
    #: checked against; `cells[...][OUTPUT_TOKENS]` keeps the arrival count.
    #: A row whose service time is a tier default, or zero, is not spread.
    output_spread: dict[int, dict[str, int]] = field(default_factory=dict)
    #: Spread tokens past the window's last bucket, per application: in no
    #: bucket, and reported so output tokens are conserved.
    output_after_window: dict[str, int] = field(default_factory=dict)
    #: Per application, the tokens the spread put outside the arrival bucket.
    moved_output: dict[str, int] = field(default_factory=dict)

    def cell(self, bucket: int, app_id: str) -> list[int]:
        return self.cells.setdefault(bucket, {}).setdefault(app_id, [0, 0, 0, 0])


def spread_segments(completion: int, start: int, service: int,
                    bucket_ms: int) -> list[tuple[int, int, int]]:
    """B66 item 6: `completion` tokens spread evenly over the service
    interval `[start, start + service)` (milliseconds), as `(first bucket,
    buckets, tokens in each)` runs in bucket order, zero runs left out.

    A bucket's share is `completion * overlap / service`, its milliseconds
    of overlap with the interval. Each bucket gets the whole part of its
    share; the tokens left over (fewer than the buckets) go one each to the
    buckets with the largest remainder, the earlier bucket first on a tie.
    So the shares add up to `completion` exactly, in integers. Every full
    bucket has the same share, so a run of them is one or two runs here,
    however long the interval: at most five runs for any row."""
    first = start // bucket_ms
    if completion <= 0:
        return []
    end = start + service
    last = (end - 1) // bucket_ms if service > 0 else first
    if last == first:
        return [(first, 1, completion)]
    # (first bucket, buckets, milliseconds of overlap in each)
    pieces = [(first, 1, (first + 1) * bucket_ms - start)]
    if last - first > 1:
        pieces.append((first + 1, last - first - 1, bucket_ms))
    pieces.append((last, 1, end - last * bucket_ms))
    shares = [(bucket, n, completion * ms // service, completion * ms % service)
              for bucket, n, ms in pieces]
    left = completion - sum(n * whole for _, n, whole, _ in shares)
    runs = []
    for bucket, n, whole, _ in sorted(shares, key=lambda s: (-s[3], s[0])):
        extra = min(left, n)
        left -= extra
        if extra:
            runs.append((bucket, extra, whole + 1))
        if n > extra and whole:
            runs.append((bucket + extra, n - extra, whole))
    return sorted(runs)


def arm_load(results: list[RowResult], arm: str, *, bucket_seconds: int,
             last_bucket: int | None = None,
             means: dict[str, int] | None = None,
             fits: dict[str, ServiceFit] | None = None) -> dict[str, EndpointLoad]:
    """`{endpoint: EndpointLoad}` for one arm: every row the arm ROUTED, on
    the endpoint replay served it from. A rejected row adds nothing; a row
    with no `ts` cannot be placed and adds nothing (the block counts those).
    Tokens are the counts the arm priced the call at (`ArmResult`).

    Service time past `last_bucket` (the window's last) goes to
    `after_window` instead of a bucket; with `last_bucket=None` nothing is
    cut off. `means` defaults to `endpoint_means(results)`, `fits` to
    `endpoint_fits(results)`."""
    means = endpoint_means(results) if means is None else means
    fits = endpoint_fits(results) if fits is None else fits
    bucket_ms = bucket_seconds * 1000
    loads: dict[str, EndpointLoad] = {}
    # B66 item 8: per (endpoint, application), the runs of FULL buckets a
    # request is in service through, as a difference array: +1 at the run's
    # first bucket, -1 after its last. Taken as one running sum per endpoint
    # and application once every row is in, so a row costs O(1), not a step
    # per bucket. The two partial buckets at either end are placed exactly.
    # Keyed by (application, tier default?) so the tier-default share of each
    # bucket stays known (`EndpointLoad.default_ms`).
    runs: dict[str, dict[tuple[str, bool], dict[int, int]]] = {}
    # B66 item 6: the same for spread output tokens, per (endpoint,
    # application): +tokens at a run's first bucket, -tokens after its last.
    token_runs: dict[str, dict[str, dict[int, int]]] = {}
    for r in results:
        result = getattr(r, arm)
        if result.outcome != "routed":
            continue
        start = arrival_ms(r.row)
        if start is None:
            continue
        app_id = r.row["application_id"]
        load = loads.setdefault(result.model, EndpointLoad())
        service, source = service_time(r, arm, means, fits)
        load.rows += 1
        load.sources[source] += 1
        load.service_ms += service
        load.service_max_ms = max(load.service_max_ms, service)
        default = source == "replay" and result.latency_source == "tier_default"
        if source == "replay":
            load.replay_ms += service
            load.replay_sources.add(result.latency_source or "unknown")
        estimated = replay_tokens(r.row)[2]
        if estimated:
            load.estimated_token_rows += 1
        completion = result.completion_tokens or 0
        if source == "endpoint_fit":
            load.fit_ms += service
            if estimated:
                # Fitted at the router's output estimate (often `max_tokens`):
                # not a recorded size, so not a recorded size clamped.
                load.fit_estimated_rows += 1
            elif fits[result.model].clamp(completion) != completion:
                load.fit_clamped_rows += 1
                load.fit_clamped_ms += service
        bucket = start // bucket_ms
        arrived = load.cell(bucket, app_id)
        arrived[REQUESTS] += 1
        arrived[TOKENS] += (result.prompt_tokens or 0) + completion
        arrived[OUTPUT_TOKENS] += completion
        # B66 item 6: a tier default is not a service time, so nothing is
        # spread over it; a zero service time has nothing to spread over.
        for first, n, tokens in spread_segments(completion, start,
                                                0 if default else service, bucket_ms):
            if first != bucket:
                load.moved_output[app_id] = load.moved_output.get(app_id, 0) + n * tokens
            if n == 1:
                _place_tokens(load, first, app_id, tokens, last_bucket)
            else:
                diff = token_runs.setdefault(result.model, {}).setdefault(app_id, {})
                diff[first] = diff.get(first, 0) + tokens
                diff[first + n] = diff.get(first + n, 0) - tokens
        if service <= 0:
            continue
        end = start + service
        last = (end - 1) // bucket_ms          # the bucket of the last millisecond
        if last == bucket:
            _place(load, bucket, app_id, service, last_bucket, default)
            continue
        load.spanning_output[app_id] = load.spanning_output.get(app_id, 0) + completion
        _place(load, bucket, app_id, (bucket + 1) * bucket_ms - start, last_bucket, default)
        _place(load, last, app_id, end - last * bucket_ms, last_bucket, default)
        if last - bucket > 1:                  # full buckets bucket+1 .. last-1
            diff = runs.setdefault(result.model, {}).setdefault((app_id, default), {})
            diff[bucket + 1] = diff.get(bucket + 1, 0) + 1
            diff[last] = diff.get(last, 0) - 1
    for slug, per_key in runs.items():
        load = loads[slug]
        for (app_id, default), diff in per_key.items():
            _sweep(load, app_id, diff, bucket_ms, last_bucket, default)
    for slug, per_app in token_runs.items():
        for app_id, diff in per_app.items():
            _sweep_tokens(loads[slug], app_id, diff, last_bucket)
    return loads


def _place_tokens(load: EndpointLoad, bucket: int, app_id: str, tokens: int,
                  last_bucket: int | None) -> None:
    """B66 item 6: `tokens` spread output tokens in `bucket`, or -- past the
    window's last bucket -- in `output_after_window`."""
    if last_bucket is not None and bucket > last_bucket:
        load.output_after_window[app_id] = load.output_after_window.get(app_id, 0) + tokens
    else:
        per_app = load.output_spread.setdefault(bucket, {})
        per_app[app_id] = per_app.get(app_id, 0) + tokens


def _sweep_tokens(load: EndpointLoad, app_id: str, diff: dict[int, int],
                  last_bucket: int | None) -> None:
    """The running sum of one application's spread-token difference array
    (`_sweep`'s, for tokens): each bucket between two change points holds
    `running` tokens; a run past the window's last bucket goes to
    `output_after_window` in one multiplication."""
    running = 0
    points = sorted(diff)
    for here, after in zip(points, points[1:]):
        running += diff[here]
        if not running:
            continue
        inside_end = after if last_bucket is None else min(after, last_bucket + 1)
        for bucket in range(here, inside_end):
            _place_tokens(load, bucket, app_id, running, None)
        outside = after - max(here, inside_end)
        if outside > 0:
            load.output_after_window[app_id] = (load.output_after_window.get(app_id, 0)
                                                + outside * running)


def _place(load: EndpointLoad, bucket: int, app_id: str, ms: int,
           last_bucket: int | None, default: bool = False) -> None:
    """`ms` of one application's service time in `bucket`: into the bucket's
    cell, or -- past the window's last bucket -- into `after_window`.
    `default`: the milliseconds come from a tier default (`default_ms`)."""
    if last_bucket is not None and bucket > last_bucket:
        load.after_window[app_id] = load.after_window.get(app_id, 0) + ms
    else:
        load.cell(bucket, app_id)[SERVICE_MS] += ms
        if default:
            load.default_ms[bucket] = load.default_ms.get(bucket, 0) + ms


def _sweep(load: EndpointLoad, app_id: str, diff: dict[int, int], bucket_ms: int,
           last_bucket: int | None, default: bool = False) -> None:
    """The running sum of one application's difference array: each bucket
    between two change points holds `running * bucket_ms` of full-bucket
    service. A run past the window's last bucket is added to `after_window`
    in one multiplication, never bucket by bucket. Exact integers, and the
    result does not depend on the order the runs were recorded in."""
    running = 0
    points = sorted(diff)
    for here, after in zip(points, points[1:]):
        running += diff[here]
        if not running:
            continue
        inside_end = after if last_bucket is None else min(after, last_bucket + 1)
        for bucket in range(here, inside_end):
            load.cell(bucket, app_id)[SERVICE_MS] += running * bucket_ms
            if default:
                load.default_ms[bucket] = load.default_ms.get(bucket, 0) + running * bucket_ms
        outside = after - max(here, inside_end)
        if outside > 0:
            load.after_window[app_id] = (load.after_window.get(app_id, 0)
                                         + outside * running * bucket_ms)


def _scaled_sum(per_app: dict[str, int], volume: Callable[[str], float]) -> float:
    """Per-application exact integers as one volume-scaled float. The
    integers of applications that share a volume factor are added FIRST, as
    integers, and each distinct factor multiplies once; the products are
    summed with `math.fsum`. So a uniform scale is one multiplication of an
    exact total -- `0.7 * (a + b + c)`, never `0.7 * a + 0.7 * b + 0.7 * c`,
    which differs in the last place and could move a peak to another bucket."""
    by_factor: dict[float, int] = {}
    for app_id, value in per_app.items():
        factor = volume(app_id)
        by_factor[factor] = by_factor.get(factor, 0) + value
    return math.fsum(factor * by_factor[factor] for factor in sorted(by_factor))


def _scaled(per_app: dict[str, list[int]], volume: Callable[[str], float]) -> list[float]:
    """One bucket's (or one total's) per-application integers as four
    volume-scaled floats (`_scaled_sum`, once per figure)."""
    return [_scaled_sum({app_id: cell[i] for app_id, cell in per_app.items()}, volume)
            for i in range(4)]


def _rates(scaled: list[float], bucket_seconds: int) -> dict[str, float]:
    """A scaled load over ONE bucket as the four demands, each in its
    limit's unit."""
    return {"concurrency": scaled[SERVICE_MS] / (bucket_seconds * 1000),
            "requests_per_minute": scaled[REQUESTS] * 60 / bucket_seconds,
            "tokens_per_minute": scaled[TOKENS] * 60 / bucket_seconds,
            "output_tokens_per_minute": scaled[OUTPUT_TOKENS] * 60 / bucket_seconds}


#: The quantile reported beside every peak (B66 item 7), as a percentage.
P95 = 95


def window_p95(values: list[float], window_buckets: int) -> float:
    """The 95th percentile of the window's bucket averages, by the NEAREST
    RANK rule: of the window's `window_buckets` values in ascending order,
    the one at rank `ceil(0.95 * window_buckets)` (1-based, integer
    arithmetic) -- always a value some bucket had, never an interpolation.
    `values` holds the buckets that had any demand; the window's other
    buckets are empty and count as 0, as they do in `mean_window`. Zero when
    the window has no bucket."""
    if window_buckets <= 0:
        return 0.0
    rank = (P95 * window_buckets + 99) // 100
    zeros = window_buckets - len(values)
    if rank <= zeros:
        return 0.0
    return sorted(values)[rank - zeros - 1]


def _arm_block(load: EndpointLoad | None, limits: dict[str, float],
               volume: Callable[[str], float], *, window_buckets: int,
               bucket_seconds: int, fitted: bool = False,
               spread: bool | None = None) -> dict:
    """One endpoint in one arm: demand per dimension, and utilisation of
    each STATED limit. Three figures per demand, never a peak alone:

    - `peak`: the largest bucket;
    - `mean_window`: the total over EVERY bucket of the window, empty ones
      included (`window.buckets`) -- the time-average;
    - `mean_active`: the total over the endpoint's own `active_buckets`,
      those in which it had an arrival or a request in service.

    **No service time, no concurrency.** When the arm's service time on the
    endpoint is replay's TIER DEFAULT -- no simulated row was served by it
    alone, the snapshot has no latency signal for it and the proposal
    asserts none -- there is nothing to compute a concurrency from: the
    default is a routing-score constant (200 / 500 / 1000 ms by tier), and
    placing real requests at it reads as a load cut that never happened. So
    `demand.concurrency` is all null and a stated `max_concurrency` carries
    `not_computed` and null figures. Requests and tokens are unaffected.

    `fitted` (B66 item 3): some endpoint of the block has a fit set, so the
    arm reports `endpoint_fit` among its sources and its clamped rows. Without
    one the keys are exactly what they were before the fit existed.
    `spread` (B66 item 6): the output-token figures are the spread tokens,
    and the spread's keys are reported. `capacity_block` decides it per
    endpoint from BOTH arms' limits, so the two arms share one basis; by
    default, whether this arm states `output_tokens_per_minute`."""
    load = load or EndpointLoad()
    no_service_time = "tier_default" in load.replay_sources
    if spread is None:
        spread = "output_tokens_per_minute" in limits
    scaled = {index: _scaled(per_app, volume) for index, per_app in sorted(load.cells.items())}
    # Totals from exact per-application integers, scaled once.
    totals: dict[str, list[int]] = {}
    for per_app in load.cells.values():
        for app_id, cell in per_app.items():
            total = totals.setdefault(app_id, [0, 0, 0, 0])
            for i in range(4):
                total[i] += cell[i]
    whole = _scaled(totals, volume)
    arrived_output = whole[OUTPUT_TOKENS]
    if spread:
        # B66 item 6: against a stated output-token limit, output tokens are
        # the SPREAD ones (`EndpointLoad.output_spread`), every bucket of
        # which already has a cell. Requests and admission tokens are not.
        for index, values in scaled.items():
            values[OUTPUT_TOKENS] = _scaled_sum(load.output_spread.get(index, {}), volume)
        spread_totals: dict[str, int] = {}
        for per_app in load.output_spread.values():
            for app_id, tokens in per_app.items():
                spread_totals[app_id] = spread_totals.get(app_id, 0) + tokens
        whole[OUTPUT_TOKENS] = _scaled_sum(spread_totals, volume)
    rates = {index: _rates(values, bucket_seconds) for index, values in scaled.items()}
    whole_rates = _rates(whole, bucket_seconds)
    if no_service_time:
        # B66 item 10: a tier default is not a service time, so a bucket that
        # only it reaches had no arrival and no request in service.
        active = sum(1 for index, per_app in load.cells.items()
                     if any(cell[REQUESTS] for cell in per_app.values())
                     or sum(cell[SERVICE_MS] for cell in per_app.values())
                     > load.default_ms.get(index, 0))
    else:
        active = len(load.cells)
    demand, peak_at = {}, {}
    for name in DEMANDS:
        if name == "concurrency" and no_service_time:
            peak_at[name] = None
            demand[name] = {"peak": None, "p95": None, "mean_window": None,
                            "mean_active": None}
            continue
        peak, at = 0.0, None
        for index, rate in rates.items():           # ascending: the earliest peak wins
            if rate[name] > peak:
                peak, at = rate[name], index
        peak_at[name] = at
        demand[name] = {"peak": peak,
                        "p95": window_p95([rate[name] for rate in rates.values()],
                                          window_buckets),
                        "mean_window": whole_rates[name] / window_buckets,
                        "mean_active": whole_rates[name] / active if active else 0.0}
    stated = {}
    for limit in CAPACITY_LIMITS:
        if limit not in limits:
            continue
        cap, name = limits[limit], DEMAND_FOR[limit]
        if demand[name]["peak"] is None:
            # A state, not a number -- like `window_too_short`.
            stated[limit] = {
                "limit": cap, "not_computed": TIER_DEFAULT_SERVICE_TIME, "peak": None,
                "p95": None, "peak_bucket": None, "mean_window": None, "mean_active": None,
                "buckets_over": None, "buckets_over_share": None, "requests_over_share": None}
            continue
        over = [index for index, rate in rates.items() if rate[name] > cap * (1 + _OVER)]
        stated[limit] = {
            "limit": cap,
            "not_computed": None,
            "peak": demand[name]["peak"] / cap,
            "p95": demand[name]["p95"] / cap,
            "peak_bucket": (None if peak_at[name] is None
                            else bucket_start(peak_at[name], bucket_seconds)),
            "mean_window": demand[name]["mean_window"] / cap,
            "mean_active": demand[name]["mean_active"] / cap,
            "buckets_over": len(over),
            "buckets_over_share": len(over) / window_buckets,
            "requests_over_share": (
                math.fsum(scaled[index][REQUESTS] for index in over) / whole[REQUESTS]
                if whole[REQUESTS] else None),
        }
    # Service time past the window's last bucket is in no bucket (`arm_load`).
    # As a share of everything the arm placed, it is how much of this
    # endpoint's concurrency the window does not show.
    after = _scaled_sum(load.after_window, volume)
    placed = whole[SERVICE_MS] + after
    sources = {source: n for source, n in load.sources.items()
               if fitted or source != "endpoint_fit"}
    figures = {
        "requests": whole[REQUESTS],
        "active_buckets": active,
        "service_time_sources": sources,
        "service_time_ms": {"mean": load.service_ms / load.rows if load.rows else None,
                            "max": load.service_max_ms if load.rows else None},
        "replay_share": load.replay_ms / load.service_ms if load.service_ms else None,
        "replay_source": min(load.replay_sources) if load.replay_sources else None,
        "service_ms_after_window": after,
        "service_after_window_share": (None if no_service_time or not placed
                                       else after / placed),
        "estimated_token_rows": load.estimated_token_rows,
        "demand": demand,
        "limits": stated,
    }
    if fitted:
        figures["fit_estimated_rows"] = load.fit_estimated_rows
        figures["fit_clamped_rows"] = load.fit_clamped_rows
        figures["fit_clamped_share"] = (load.fit_clamped_ms / load.fit_ms if load.fit_ms
                                        else None)
    if spread:
        # B66 item 6: how much of the endpoint's output tokens are from rows
        # that run past their arrival bucket, how much the spread moved out of
        # it, and how much it put past the window's last bucket -- each over
        # every output token the arm routed there (conserved: spread in the
        # window + after it).
        after_tokens = _scaled_sum(load.output_after_window, volume)
        figures["output_tokens_spanning_share"] = (
            None if no_service_time or not arrived_output
            else _scaled_sum(load.spanning_output, volume) / arrived_output)
        figures["output_tokens_moved_share"] = (
            _scaled_sum(load.moved_output, volume) / arrived_output if arrived_output else None)
        figures["output_tokens_after_window"] = after_tokens
        figures["output_tokens_after_window_share"] = (
            after_tokens / arrived_output if arrived_output else None)
    return figures


def _peak(endpoints: dict, arm: str, *, bucket_seconds: int, window_buckets: int) -> dict | None:
    """The most loaded STATED limit of `arm`: the largest peak utilisation,
    the first in (endpoint, `CAPACITY_LIMITS`) order on a tie. A limit whose
    utilisation is `not_computed` is never it (`_not_computed` lists those).
    None when the arm has no stated limit with a figure. It carries its own
    context -- the time-average and the share of the window over the limit,
    the bucket length and count they were computed over, and the share of
    that endpoint's service time the window cut off -- because a peak is a
    maximum over buckets and means little without them."""
    top = None
    for slug in sorted(endpoints):
        for limit, entry in endpoints[slug][arm]["limits"].items():
            if entry["not_computed"]:
                continue
            if top is None or entry["peak"] > top["utilisation"]:
                top = {"endpoint": slug, "limit": limit, "utilisation": entry["peak"],
                       "bucket": entry["peak_bucket"], "p95": entry["p95"],
                       "mean_window": entry["mean_window"],
                       "buckets_over_share": entry["buckets_over_share"],
                       "bucket_seconds": bucket_seconds, "buckets": window_buckets,
                       "service_after_window_share": (
                           endpoints[slug][arm]["service_after_window_share"])}
    return top


def _not_computed(endpoints: dict, arm: str) -> list[str]:
    """The endpoints whose stated `max_concurrency` has no figure in `arm`,
    sorted: what the arm's headline peak was chosen WITHOUT."""
    return [slug for slug in sorted(endpoints)
            if (endpoints[slug][arm]["limits"].get("max_concurrency") or {}).get("not_computed")]


def _recorded_counts(results: list[RowResult], stamped: list[int | None]) -> dict[str, int]:
    """`{"backend_ms": n, "request_started_at": m}` over the rows with a `ts`
    -- each key only when its count is above zero (B66 item 9)."""
    counts = {"backend_ms": sum(1 for r, index in zip(results, stamped)
                                if index is not None and backend_ms(r.row) is not None),
              "request_started_at": sum(1 for r, index in zip(results, stamped)
                                        if index is not None and started_ms(r.row) is not None)}
    return {key: n for key, n in counts.items() if n}


@dataclass
class LoadCache:
    """B66 item 4: what `capacity_block` may compute once and reuse across
    calls whose `results` hold the SAME rows with the SAME `current` arms
    -- shadow prices, where the baseline is every call's `current` arm and
    only the `proposed` (relaxed) arm changes. Means and fits come from the
    recorded rows alone, so they are shared too. `proposed` is the last
    call's proposed-arm load, for the caller to compare (`demand_differs`).
    The caller owns the precondition; the block is the one an uncached call
    would give."""

    means: dict[str, int] | None = None
    fits: dict[str, ServiceFit] | None = None
    current: dict[str, EndpointLoad] | None = None
    proposed: dict[str, EndpointLoad] | None = None
    #: What the cache was filled from: every row's request id and the
    #: identity of its `current` arm, in order (`check`).
    key: tuple | None = None

    def check(self, results: list[RowResult]) -> None:
        """Fill the key on first use; on reuse, raise `LoadCacheMismatch`
        unless `results` hold the same rows, in the same order, with the
        very same `current` arm objects. O(rows), no float."""
        key = tuple((r.row.get("request_id"), id(r.current)) for r in results)
        if self.key is None:
            self.key = key
        elif key != self.key:
            raise LoadCacheMismatch(
                "LoadCache reused across different rows or current arms; its baseline "
                "load, means and fits would be stale")


class LoadCacheMismatch(RuntimeError):
    """A `LoadCache` reused outside its precondition: an internal bug, never
    a reportable result."""


def demand_differs(a: EndpointLoad | None, b: EndpointLoad | None, *,
                   spread: bool = False) -> bool:
    """True when two loads of one endpoint differ in any exact integer cell
    (requests, tokens, output tokens, service milliseconds, per bucket and
    application) or in the service time past the window. `spread` (B66
    item 6, for an endpoint with a stated `output_tokens_per_minute`): also
    in the spread output tokens, in the window or past it. No float is
    compared."""
    a, b = a or EndpointLoad(), b or EndpointLoad()
    if (a.cells, a.after_window) != (b.cells, b.after_window):
        return True
    return spread and (a.output_spread, a.output_after_window) != (b.output_spread,
                                                                   b.output_after_window)


#: Excluded rows that load no endpoint inside the window, so are not "missing demand".
_NOT_DEMAND = ("cache_hit", "before_since")


def capacity_block(results: list[RowResult], plan: CapacityPlan, proposal: dict | None = None,
                   *, excluded: dict[str, int] | None = None,
                   reuse: LoadCache | None = None) -> dict:
    """The `capacity` block for one proposal (spec §7).

    The `current` arm is measured against the plan's base limits at the
    base volume. The `proposed` arm is measured against the base limits
    overridden, limit by limit, by the proposal's `capacity`, at the base
    volume TIMES the proposal's `workload.volume_scale`.

    The WINDOW runs from the bucket of the first estimated arrival to the
    last bucket a recorded request was still in service in. It comes from
    the recorded rows alone, so it is the same for both arms, every
    endpoint and every scenario.

    With fewer than `plan.min_buckets` buckets holding an ARRIVAL the block
    says `window_too_short` and carries no endpoint figure at all.

    `reuse` (B66 item 4): a `LoadCache` to read and fill -- see its
    precondition. Without one, everything is computed here."""
    proposal = proposal or {}
    bucket_seconds = plan.bucket_seconds
    proposal_volume = volume_scale_block(proposal.get("workload"))
    stamped = [arrival_bucket(r.row, bucket_seconds) for r in results]
    arrivals = sorted({index for index in stamped if index is not None})
    ends = [index for index in (_last_recorded_bucket(r.row, bucket_seconds) for r in results)
            if index is not None]
    first, last = (arrivals[0], max(ends)) if arrivals else (None, None)
    window_buckets = last - first + 1 if arrivals else 0
    too_short = len(arrivals) < plan.min_buckets
    block = {
        "method": METHOD,
        "bucket_seconds": bucket_seconds,
        "min_buckets": plan.min_buckets,
        "window": {
            "first_bucket": bucket_start(first, bucket_seconds) if arrivals else None,
            "last_bucket": bucket_start(last, bucket_seconds) if arrivals else None,
            "buckets": window_buckets,
            "arrival_buckets": len(arrivals)},
        "rows": {
            "simulated": len(results),
            "without_ts": stamped.count(None),
            # Rows with a `ts` but no usable `latency_ms` and no usable recorded
            # start: their arrival falls back to `ts`. (Their service time may
            # still be their own `backend_ms`; that is not checked here.)
            "unusable_latency": sum(1 for r, index in zip(results, stamped)
                                    if index is not None and recorded_ms(r.row) is None
                                    and started_ms(r.row) is None),
            "excluded_not_counted": sum(n for reason, n in (excluded or {}).items()
                                        if reason not in _NOT_DEMAND),
            # B66 item 9: how many placed rows record the served call's own
            # duration, and their start. Present only when some row does, so
            # a block over rows written before the columns is what it was.
            **_recorded_counts(results, stamped)},
        "volume_scale": {"base": dict(plan.volume), "proposal": proposal_volume},
        "limit_sources": dict(plan.sources),
        "not_modelled": list(NOT_MODELLED),
        "window_too_short": too_short,
        "endpoints": {},
        "peak": {arm: None for arm in ARMS},
        "concurrency_not_computed": {arm: [] for arm in ARMS},
    }
    if too_short:
        return block

    stated = proposal.get("capacity") or {}
    limits = {"current": plan.limits,
              "proposed": {slug: {**plan.limits.get(slug, {}),
                                  **{key: float(value)
                                     for key, value in stated.get(slug, {}).items()}}
                           for slug in sorted({*plan.limits, *stated})}}
    volumes = {"current": lambda app_id: volume_for(plan.volume, app_id),
               "proposed": lambda app_id: (volume_for(plan.volume, app_id)
                                           * volume_for(proposal_volume, app_id))}
    cache = reuse if reuse is not None else LoadCache()
    cache.check(results)
    if cache.means is None:
        cache.means = endpoint_means(results)
    means = cache.means
    # B66 item 3: from the recorded rows alone, so the same for both arms and
    # every scenario. Empty -- and the block exactly what it was -- on an
    # export without `backend_ms`.
    if cache.fits is None:
        cache.fits = endpoint_fits(results)
    fits = cache.fits
    if cache.current is None:
        cache.current = arm_load(results, "current", bucket_seconds=bucket_seconds,
                                 last_bucket=last, means=means, fits=fits)
    cache.proposed = arm_load(results, "proposed", bucket_seconds=bucket_seconds,
                              last_bucket=last, means=means, fits=fits)
    loads = {"current": cache.current, "proposed": cache.proposed}
    slugs = sorted({slug for arm in ARMS for slug in (*loads[arm], *limits[arm])})
    # B66 item 6: one basis for both arms of an endpoint -- spread when either
    # arm states `output_tokens_per_minute` (a proposal's `capacity` states
    # limits for the proposed arm only).
    spreads = {slug: any("output_tokens_per_minute" in limits[arm].get(slug, {})
                         for arm in ARMS) for slug in slugs}
    block["endpoints"] = {
        slug: {arm: _arm_block(loads[arm].get(slug), limits[arm].get(slug, {}), volumes[arm],
                               window_buckets=window_buckets, bucket_seconds=bucket_seconds,
                               fitted=bool(fits), spread=spreads[slug])
               for arm in ARMS}
        for slug in slugs}
    block["peak"] = {arm: _peak(block["endpoints"], arm, bucket_seconds=bucket_seconds,
                                window_buckets=window_buckets)
                     for arm in ARMS}
    block["concurrency_not_computed"] = {arm: _not_computed(block["endpoints"], arm)
                                         for arm in ARMS}
    if fits:
        block["service_fits"] = {slug: fit.to_block() for slug, fit in sorted(fits.items())}
    return block


# --- report text (spec §8, §9) ----------------------------------------------------

#: Opens every capacity section, verbatim (spec §9.1, invariant C12), one
#: string per source line without the leading "> ".
CAPACITY_CAVEAT = (
    "**Stated capacity against replayed demand.** Every limit below is a figure the operator\n"
    "stated; RouteForge has not measured it and does not manage capacity. Demand is the replayed\n"
    "route of each recorded request. A request arrives at its estimated arrival time (the time the\n"
    "record was written minus its recorded latency) and is in service from then for its service\n"
    "time: requests and tokens are counted in the bucket of arrival, service time in every bucket\n"
    "it runs through, and output tokens checked against a stated output-token limit are spread\n"
    "evenly over the service time (an assumed constant rate, not a measured one). Service time is\n"
    "the request's own recorded latency where replay serves it on the endpoint that served it\n"
    "alone; otherwise, where the endpoint's own served calls support it, a straight-line fit of\n"
    "their backend time on completion tokens, else that endpoint's mean recorded latency; otherwise\n"
    "replay's latency for the endpoint, unless that is only a tier default, which is not a service\n"
    "time: no concurrency figure is then computed. A latency the proposal asserts replaces all\n"
    "three. A recorded latency is what RouteForge recorded for the whole request, not the backend's\n"
    "own time: it includes the time RouteForge spent before and after the backend call and any time\n"
    "the request waited in the endpoint's own queue, and for a request that failed over it cannot\n"
    "be attributed to one endpoint, so it is not used. So concurrency from recorded requests is the\n"
    "number in flight as recorded, waiting included, not the number an idle endpoint would have had\n"
    "in service. The window ends when the last recorded request ended; service time that runs past\n"
    "it is in no bucket and is reported as a share. A peak is a maximum over buckets: it grows with\n"
    "a longer window and with a shorter bucket even for a steady stream, so every peak is printed\n"
    "with the average over the whole window and the share of buckets above the limit. Nothing here\n"
    "models queueing, batching, autoscaling, the serving engine's real concurrency behaviour, load\n"
    "that reaches an endpoint without passing through RouteForge, bursts shorter than a bucket, or\n"
    "the load of failover attempts. RouteForge does not know what an endpoint does above a stated\n"
    "limit (queue, shed or slow down), so no rejection and no delay is predicted. An export of a\n"
    "few buckets says little."
)

#: Printed under the caveat, verbatim (spec §9.4, invariant C10).
NO_REMEDY_NOTE = (
    "This section reports load against stated limits and proposes no remedy: not more "
    "capacity, and not a change to any policy or protection."
)

#: Printed when the same run also has `--uncertainty` (spec §9.3, invariant C9).
NO_RANGE_NOTE = (
    "Capacity figures are points and carry no range. `--uncertainty` resamples rows as if "
    "their order did not matter; capacity depends on when requests arrive, so a resample of "
    "rows says nothing about it. Ranges from resampling whole blocks of time are opt-in: "
    "`--capacity-ranges`."
)

#: Printed under the comparison table when it has the peak-load column.
PEAK_COLUMN_NOTE = (
    "Peak load is the proposed arm's most loaded stated limit and the endpoint it is on: its "
    "largest bucket, then its average over the whole window, then the share of the window's "
    "buckets in which it is above 100%. A peak is a maximum over buckets, endpoints and "
    "limits, so read it with the average and the share. It is listed in file order like "
    "every other column: a lower figure does not make a scenario the one to choose."
)

#: Printed once in a capacity section whenever any volume scale is not 1.
VOLUME_NOTE = (
    "A volume scale counts each recorded request that many times, at its recorded time; it "
    "does not model how more traffic would arrive."
)

#: Says which bucket set each of the two averages is over (spec §6.2).
AVERAGES_NOTE = (
    "`avg (window)` is over every bucket of the window, empty ones included: the "
    "time-average. `avg (active)` is over the buckets in which the endpoint had an arrival "
    "or a request in service; that count is printed with it."
)

#: Says what `p95` is (B66): printed once, after the averages note.
P95_NOTE = (
    "`p95` is the smallest bucket value that at least 19 in 20 of the window's buckets are at or "
    "under (the value at position ceil(0.95 x buckets) of the window's buckets in ascending "
    "order, empty ones counted as 0): a value some bucket had, never an interpolation. It sits "
    "beside the peak and is not an expected peak."
)

#: Printed once in a capacity section when some endpoint's service-time fit
#: is used (B66 item 3): the assumption the fit adds, which cost already makes.
FIT_ASSUMPTION_NOTE = (
    "Where a service time is fitted on completion tokens, a request moved to another endpoint "
    "is assumed to generate as many tokens there as it was recorded generating, or as it was "
    "estimated to generate. Its cost assumes the same."
)

#: A share of an endpoint's output tokens from requests that run past their
#: arrival bucket that gets a sentence (B66 item 6), like the other shares.
MATERIAL_SPANNING_SHARE = 0.1

#: Printed once in a capacity section when an output-token limit is stated
#: (B66 item 6): how output tokens are placed against it, and the assumption.
SPREAD_NOTE = (
    "Against a stated `output_tokens_per_minute`, a request's output tokens are spread evenly "
    "over its service time, from its arrival, in whole tokens (each bucket gets its share of "
    "the milliseconds; the tokens left over go to the buckets with the largest remainder), so "
    "every token is counted once. That assumes the endpoint produces tokens at a constant "
    "rate from the start of the request, with no time to the first token; it is an "
    "assumption, not a measurement. Requests and `tokens_per_minute`, a quota counted when a "
    "request is admitted, stay in the bucket of arrival."
)

#: A share of an endpoint's service time from replay's latency for the
#: endpoint, rather than from recorded requests, that gets a sentence.
MATERIAL_REPLAY_SHARE = 0.1
#: A share of an arm's service time on an endpoint falling after the window
#: that is said in the headline, not only in the endpoint's own note.
MATERIAL_AFTER_WINDOW_SHARE = 0.1


def caveat_lines() -> list[str]:
    return ["> " + line for line in CAPACITY_CAVEAT.split("\n")]


def _pct(value: float | None) -> str:
    return "n/a" if value is None else f"{value * 100:.1f}%"


def _num(value: float | None) -> str:
    """Six significant figures, and never an exponent: `8.64e+07 ms` is not
    something to read off a report."""
    if value is None:
        return "n/a"
    text = f"{value:.6g}"
    if "e" not in text:
        return text
    if abs(value) >= 1:
        return f"{value:,.0f}"
    fixed = f"{value:.12f}".rstrip("0")
    if fixed.rstrip(".") not in ("0", "-0"):
        return fixed
    # B66 item 10: below 5e-13 twelve places round to `0.`, which reads as
    # zero. Write the six significant figures out in full instead.
    return format(Decimal(text), "f")


def _share(value: float) -> str:
    """A share that is known to be above zero: never printed as `0.0%`."""
    return "less than 0.1%" if value < 0.0005 else _pct(value)


def _seconds(milliseconds: float) -> str:
    """Milliseconds as seconds, for a sentence: `17,760 s`, `0.4 s`. Never an
    exponent, however long. A non-zero time under 50 ms, which one decimal
    place would print as `0 s`, is `less than 0.1 s` (B66 item 10)."""
    if 0 < milliseconds < 50:
        return "less than 0.1 s"
    return f"{milliseconds / 1000:,.1f}".removesuffix(".0") + " s"


def after_window_shares(endpoints: dict, arm: str) -> dict[str, float]:
    """`{endpoint: share of its service time after the window}` in `arm`, for
    every endpoint whose stated `max_concurrency` has a figure there and
    whose share is known, sorted by endpoint. What a headline names when the
    share is material (`headline_text`)."""
    shares = {}
    for slug in sorted(endpoints):
        figures = endpoints[slug][arm]
        stated = figures["limits"].get("max_concurrency")
        share = figures["service_after_window_share"]
        if stated is not None and not stated["not_computed"] and share is not None:
            shares[slug] = share
    return shares


def _after_window(endpoints: dict, arm: str) -> list[tuple[str, float]]:
    """`(endpoint, share)` for every endpoint whose stated `max_concurrency`
    is understated in `arm` by a material share of service time falling
    after the window, sorted by endpoint."""
    return [(slug, share) for slug, share in after_window_shares(endpoints, arm).items()
            if share >= MATERIAL_AFTER_WINDOW_SHARE]


def _service_text(arm: dict) -> str:
    """`mean 6000 ms, longest 6000 ms over 160 row(s) (160 recorded)`."""
    sources = arm["service_time_sources"]
    rows = sum(sources.values())
    if not rows:
        return "none (no row routed there)"
    used = ", ".join(f"{sources[source]} {source}" for source in SERVICE_TIME_SOURCES
                     if sources.get(source))
    return (f"mean {_num(arm['service_time_ms']['mean'])} ms, longest "
            f"{_num(arm['service_time_ms']['max'])} ms over {rows} row(s) ({used})")


def too_short_text(block: dict) -> str:
    """The explicit state a short export gets instead of a utilisation."""
    window = block["window"]
    return (f"window too short ({window['arrival_buckets']} of the {block['min_buckets']} "
            f"buckets needed)")


def peak_text(block: dict, arm: str) -> str:
    """One arm's most loaded stated limit, for a table cell or a line:
    `peak 355.2% / avg 59.3%, over 100% in 17.6% of 10081 buckets (local-llama,
    max_concurrency, 60 s buckets)`, `not stated`, or the window-too-short
    state. Never a peak without the average over the window AND the share of
    the window's buckets above the limit beside it (invariant C20): peak and
    average alone cannot tell a limit exceeded in 1% of the buckets from one
    exceeded in 18% of them.

    The headline is a maximum over endpoints and limits, and a figure that
    is missing from a maximum, or understated in it, must not leave it
    silently. So two things are named after it, whichever limit it is on:

    - `...; 16.4% of service time on e falls after the window` for an
      endpoint whose stated `max_concurrency` is understated by a material
      share of service time the window cut off;
    - `...; concurrency not computed for new` for an endpoint whose stated
      `max_concurrency` could not be computed. With nothing else stated the
      cell is `n/a; ...`."""
    if block["window_too_short"]:
        return too_short_text(block)
    return headline_text(block["peak"][arm], not_computed=block["concurrency_not_computed"][arm],
                         after_window=after_window_shares(block["endpoints"], arm),
                         ranges=_ranges(block).get("peak", {}).get(arm))


def _ranges(block: dict) -> dict:
    """B66 item 2: the block's capacity ranges (`capacity_ranges`), or `{}`
    when it has none -- every block without `--capacity-ranges`, and every
    block whose window is too short for a range."""
    ranges = block.get("uncertainty") or {}
    return {} if ranges.get("insufficient", True) else ranges


def headline_text(peak: dict | None, *, not_computed: list[str],
                  after_window: dict[str, float], ranges: dict | None = None) -> str:
    """`peak_text` from its parts (B66 item 4, which keeps them per
    relaxation): an arm's `peak` object, the endpoints whose concurrency it
    was chosen without, and `after_window_shares` (only a material share is
    named). `ranges` (B66 item 2): the headline's capacity ranges, bracketed
    after the average, the p95 and the share over -- never after the peak."""
    left_out = "".join(f"; concurrency not computed for {slug}" for slug in not_computed)
    if peak is None:
        return "n/a" + left_out if left_out else "not stated"
    cut_off = "".join(f"; {_pct(share)} of service time on {slug} falls after the window"
                      for slug, share in sorted(after_window.items())
                      if share >= MATERIAL_AFTER_WINDOW_SHARE)
    if ranges:
        from app.eval.capacity_ranges import bracket, p95_bracket
        avg, p95, over = (bracket(ranges["mean_window"]), p95_bracket(ranges),
                          bracket(ranges["buckets_over_share"]))
    else:
        avg = p95 = over = ""
    return (f"peak {_pct(peak['utilisation'])} / avg {_pct(peak['mean_window'])}{avg} / "
            f"p95 {_pct(peak['p95'])}{p95}, over 100% "
            f"in {_pct(peak['buckets_over_share'])}{over} of {peak['buckets']} buckets "
            f"({peak['endpoint']}, {peak['limit']}, {peak['bucket_seconds']} s buckets)"
            + cut_off + left_out)


def _scale_text(scale: dict[str, float]) -> str:
    return ", ".join(f"{name}={_num(value)}" for name, value in sorted(scale.items())) or "none"


def spreads_output(block: dict) -> bool:
    """B66 item 6: True when the block spread some endpoint's output tokens
    (a stated `output_tokens_per_minute`): a capacity block's endpoint
    carries the spread's figures, a shadow-price head says so
    (`output_tokens_spread`)."""
    return bool(block.get("output_tokens_spread")) or any(
        "output_tokens_moved_share" in figures
        for entry in (block.get("endpoints") or {}).values() for figures in entry.values())


def endpoint_spreads(block: dict, slug: str) -> bool:
    """B66 item 6: True when `capacity_block` spread `slug`'s output tokens
    (either arm states `output_tokens_per_minute`): the one basis both of
    its arms, and the shadow load table's comparison, use."""
    entry = (block.get("endpoints") or {}).get(slug) or {}
    return any("output_tokens_moved_share" in figures for figures in entry.values())


def window_lines(block: dict, *, spread: bool | None = None) -> list[str]:
    """What every scenario of one run shares: the buckets, the window and
    the rows that could not be counted."""
    window, rows = block["window"], block["rows"]
    lines = [f"Buckets of {block['bucket_seconds']} s. The window is {window['buckets']} "
             "bucket(s), from the first estimated arrival to the end of the last recorded "
             "request" + (f" ({window['first_bucket']} to {window['last_bucket']})"
                          if window["buckets"] else "")
             + f"; a request arrived in {window['arrival_buckets']} of them; "
             f"{rows['simulated']} simulated row(s).", "", AVERAGES_NOTE, "", P95_NOTE, ""]
    if block["volume_scale"]["base"]:
        lines += ["Volume scale stated for both arms: "
                  f"{_scale_text(block['volume_scale']['base'])}.", ""]
    if block.get("limit_sources"):
        lines += ["Where each endpoint's stated limits came from (an explicit `--capacity` "
                  "file wins per endpoint over the snapshot's declarations): "
                  + ", ".join(f"{slug}: {source}"
                              for slug, source in sorted(block["limit_sources"].items()))
                  + ".", ""]
        if SOURCE_PROPOSAL in block["limit_sources"].values():
            # B66 item 4 (shadow prices over a proposal) only: never in a
            # proposal's own capacity section, whose sources are the base's.
            lines += [PROPOSAL_SOURCE_NOTE, ""]
    if rows["without_ts"]:
        lines += [f"**Note:** {rows['without_ts']} simulated row(s) have no timestamp and are "
                  "in no bucket: demand is understated by them.", ""]
    if rows.get("backend_ms"):
        lines += [f"**Note:** {rows['backend_ms']} simulated row(s) record the served backend "
                  "call's own duration (`backend_ms`). Where replay serves such a row on the "
                  "endpoint that answered it, that duration is its service time, not the "
                  "latency RouteForge recorded for the whole request, and a failover before it "
                  "no longer stops it being used. It still includes any time the request "
                  "waited in the endpoint's own queue.", ""]
    if any(fit["used"] for fit in (block.get("service_fits") or {}).values()):
        lines += [FIT_ASSUMPTION_NOTE, ""]
    if spreads_output(block) if spread is None else spread:
        lines += [SPREAD_NOTE, ""]
    if rows.get("request_started_at"):
        lines += [f"**Note:** {rows['request_started_at']} simulated row(s) record when the "
                  "request started (`request_started_at`): each arrives then, not at the "
                  "estimate of the time written minus its recorded latency.", ""]
    if rows["unusable_latency"]:
        lines += [f"**Note:** {rows['unusable_latency']} simulated row(s) have no usable "
                  "recorded latency (missing, negative, or above 24 hours): each is placed at "
                  "the time it was written, and its service time is not its own.", ""]
    if rows["excluded_not_counted"]:
        lines += [f"**Note:** {rows['excluded_not_counted']} excluded row(s) (see \"Excluded "
                  "rows\") may have loaded an endpoint and are not in the demand.", ""]
    return lines


def _no_service_time_text(slug: str, arm: str) -> str:
    """What a `max_concurrency` row prints instead of a utilisation when the
    arm has no service time for the endpoint: the INPUT that is missing. A
    proposal's `latency_ms` is the proposed arm's, so the current arm's row
    names what the record lacks and no key."""
    if arm == "proposed":
        return (f"n/a (no service time: state endpoints.update.{slug}.latency_ms, or "
                "latency_ms on its endpoints.add entry)")
    return f"n/a (no service time: no recorded request or latency signal for {slug})"


def _limit_rows(slug: str, entry: dict, window_buckets: int,
                ranges: dict | None = None) -> list[str]:
    """One table row per stated limit per arm. `ranges` (B66 item 2): the
    endpoint's capacity ranges, bracketed after the figures that have one."""
    rows = []
    for limit in CAPACITY_LIMITS:
        for arm in ARMS:
            stated = entry[arm]["limits"].get(limit)
            node = ((ranges or {}).get(arm) or {}).get(limit)
            if stated is None:
                if limit in entry["current"]["limits"] or limit in entry["proposed"]["limits"]:
                    rows.append(f"| {limit} | {arm} | not stated | n/a | n/a | n/a | n/a | n/a "
                                "| n/a | n/a |")
                continue
            if stated["not_computed"]:
                rows.append(f"| {limit} | {arm} | {_num(stated['limit'])} | "
                            f"{_no_service_time_text(slug, arm)} | n/a | n/a | n/a | n/a | n/a | n/a |")
                continue
            if node is not None:
                from app.eval.capacity_ranges import bracket, p95_bracket
                avg, p95 = bracket(node["mean_window"]), p95_bracket(node)
                over = (f", {_pct(stated['buckets_over_share'])}"
                        f"{bracket(node['buckets_over_share'])}")
                requests = bracket(node["requests_over_share"])
            else:
                avg = p95 = over = requests = ""
            rows.append(
                f"| {limit} | {arm} | {_num(stated['limit'])} | {_pct(stated['peak'])} | "
                f"{_pct(stated['mean_window'])}{avg} | {_pct(stated['mean_active'])} | "
                f"{stated['buckets_over']} of {window_buckets}{over} | "
                f"{_pct(stated['requests_over_share'])}{requests} | "
                f"{stated['peak_bucket'] or 'n/a'} | {_pct(stated['p95'])}{p95} |")
    return rows


def _delta_lines(ranges: dict | None) -> list[str]:
    """B66 item 2: the paired proposed-minus-current change of each stated
    limit's average and share over, with its range, in percentage points."""
    lines = []
    for limit, node in sorted(((ranges or {}).get("delta") or {}).items()):
        lines.append(
            f"Change, proposed minus current, on {limit}: avg (window) "
            f"{_points(node['mean_window'])}; share of buckets over 100% "
            f"{_points(node['buckets_over_share'])}.")
    return lines + [""] if lines else []


def _points(node: dict) -> str:
    """A delta leaf in percentage points: `+1.2 pp [0.4, 2.0]`."""
    def pp(value: float) -> str:
        return f"{value * 100:+.1f}"
    if node["lo"] is None:
        return f"{pp(node['point'])} pp [n/a]"
    mark = "*" if node.get("point_outside") else ""
    return f"{pp(node['point'])} pp [{pp(node['lo'])}, {pp(node['hi'])}]{mark}"


def _arm_notes(arm: str, figures: dict) -> list[str]:
    """The sentences one arm of one endpoint gets only when they apply."""
    lines = []
    share = figures["replay_share"]
    no_service_time = figures["demand"]["concurrency"]["peak"] is None
    if no_service_time:
        # At any share: one row placed at a tier default is enough.
        lines += [f"**Note:** the {arm} arm's service time on this endpoint is a tier default: "
                  "no simulated row was served by it alone and the snapshot has no latency "
                  "signal for it. A tier default is a routing constant, not a service time, so "
                  "no concurrency figure is computed for this endpoint in this arm. Requests "
                  "and tokens are counted as usual.", ""]
    elif share is not None and share >= MATERIAL_REPLAY_SHARE:
        lines += [f"**Note:** {_pct(share)} of the {arm} arm's service time on this endpoint is "
                  f"replay's latency for the endpoint ({figures['replay_source']}), not a "
                  "recorded request's: no simulated row was served by it alone.", ""]
    if figures["service_ms_after_window"] and not no_service_time:
        lines += [f"**Note:** {_share(figures['service_after_window_share'])} of the {arm} "
                  "arm's service time on this endpoint "
                  f"({_seconds(figures['service_ms_after_window'])}) falls after the window's "
                  "last bucket and is in no bucket, so this arm's average on this endpoint is "
                  "understated and its peak may be.", ""]
    clamped = figures.get("fit_clamped_share")
    if clamped is not None and clamped >= MATERIAL_CLAMPED_SHARE:
        lines += [f"**Note:** {_share(clamped)} of the {arm} arm's fitted service time here is "
                  "from rows with more or fewer completion tokens than any call this endpoint "
                  "served. They are given the time at the edge of that range, so a longer "
                  "request's service time is understated.", ""]
    if figures.get("fit_estimated_rows"):
        lines += [f"**Note:** {figures['fit_estimated_rows']} row(s) given a fitted service time "
                  f"here in the {arm} arm have no backend completion count (a request recorded "
                  "as failed, or one served with no reported usage): each is fitted at RouteForge's output estimate, often the "
                  "request's `max_tokens`, so it usually sits at the top of the fitted range. "
                  "That time is an estimate of an estimate, in either direction.", ""]
    spanning = figures.get("output_tokens_spanning_share")
    if spanning is not None and spanning >= MATERIAL_SPANNING_SHARE:
        moved = figures["output_tokens_moved_share"]
        lines += [f"**Note:** {_share(spanning)} of this endpoint's output tokens in the {arm} "
                  "arm are from requests that run past the bucket they arrived in; "
                  f"{_share(moved) if moved else _pct(moved)} were spread out of the bucket "
                  "they arrived in into the buckets after it.", ""]
    if figures.get("output_tokens_after_window"):
        lines += [f"**Note:** {_share(figures['output_tokens_after_window_share'])} of the "
                  f"{arm} arm's output tokens on this endpoint "
                  f"({_num(figures['output_tokens_after_window'])} tokens) are spread past the "
                  "window's last bucket and are in no bucket, so this arm's output-token "
                  "average on this endpoint is understated.", ""]
    if figures["estimated_token_rows"]:
        lines += [f"**Note:** {figures['estimated_token_rows']} row(s) routed here in the {arm} "
                  "arm have no backend token count; their token demand is RouteForge's own "
                  "estimate.", ""]
    return lines


def fit_lines(slug: str, entry: dict, block: dict) -> list[str]:
    """B66 item 3: what the endpoint's service-time fit is, or why it has
    none. Nothing for an endpoint with no fit set (every endpoint of an
    export without `backend_ms`)."""
    fit = (block.get("service_fits") or {}).get(slug)
    if fit is None:
        return []
    if not fit["used"]:
        return [f"No service-time fit for {slug} ({fit['rejected']}); moved rows get its mean.",
                ""]
    counts = {arm: entry[arm]["service_time_sources"].get("endpoint_fit", 0) for arm in ARMS}
    check = fit["fit_check"]
    low, high = fit["completion_range"]
    return [f"Service time of rows moved here (or recorded as failed) is fitted from this "
            f"endpoint's own served calls: {_num(round(fit['intercept_ms'], 1))} ms + "
            f"{_num(round(fit['ms_per_completion_token'], 2))} ms per completion token "
            f"({fit['n']} calls, completions {low}-{high}; fitted on the earlier half of the "
            f"export and checked on the later half, its mean error was {check['mae_fit_ms']} "
            f"ms; the earlier half's mean's, {check['mae_mean_ms']} ms). Rows given it: "
            f"current {counts['current']}, proposed {counts['proposed']}.", ""]


def endpoint_lines(slug: str, entry: dict, block: dict, *, depth: int) -> list[str]:
    """One endpoint: requests, active buckets and service time per arm,
    utilisation of each stated limit, then the demand itself (stated limit
    or not). Every peak has both averages in the same row."""
    current, proposed = entry["current"], entry["proposed"]
    window_buckets = block["window"]["buckets"]
    lines = [f"{'#' * depth} {slug}", "",
             f"Requests: current {_num(current['requests'])}, proposed "
             f"{_num(proposed['requests'])}. Active buckets (an arrival or a request in "
             f"service): current {current['active_buckets']} of {window_buckets}, proposed "
             f"{proposed['active_buckets']} of {window_buckets}.", "",
             f"Service time: current {_service_text(current)}; proposed "
             f"{_service_text(proposed)}.", "",
             *fit_lines(slug, entry, block)]
    for arm in ARMS:
        lines += _arm_notes(arm, entry[arm])
    ranges = (_ranges(block).get("endpoints") or {}).get(slug)
    limit_rows = _limit_rows(slug, entry, window_buckets, ranges)
    if limit_rows:
        lines += ["| limit | arm | stated | peak | avg (window) | avg (active) | "
                  "buckets over 100% | requests arriving in those buckets | peak bucket | p95 |",
                  "|---|---|---|---|---|---|---|---|---|---|", *limit_rows, "",
                  *_delta_lines(ranges)]
    else:
        lines += ["No limit is stated for this endpoint; demand only.", ""]
    lines += ["| demand | arm | peak | avg (window) | avg (active) |", "|---|---|---|---|---|"]
    for name in DEMANDS:
        for arm in ARMS:
            demand = entry[arm]["demand"][name]
            lines.append(f"| {name} | {arm} | {_num(demand['peak'])} | "
                         f"{_num(demand['mean_window'])} | {_num(demand['mean_active'])} |")
    lines.append("")
    return lines


def scenario_lines(block: dict, *, depth: int) -> list[str]:
    """One proposal's (or one scenario's) capacity figures: its own volume
    scale, each arm's peak load, then every endpoint -- or the
    window-too-short state and nothing else."""
    lines = []
    if block["volume_scale"]["proposal"]:
        lines += [f"Volume scale assumed by the proposal (proposed arm only, multiplying any "
                  f"stated for both arms): {_scale_text(block['volume_scale']['proposal'])}.", ""]
    if block["window_too_short"]:
        return lines + [f"No utilisation figure: {too_short_text(block)}. A bucket counts "
                        "when a request arrived in it; `--capacity-min-buckets` sets the "
                        "number needed.", ""]
    lines += [f"Peak load: current {peak_text(block, 'current')}; proposed "
              f"{peak_text(block, 'proposed')}.", ""]
    for slug in sorted(block["endpoints"]):
        lines += endpoint_lines(slug, block["endpoints"][slug], block, depth=depth)
    return lines


def scales_volume(block: dict) -> bool:
    """True when the block was computed at any volume scale other than 1."""
    scale = block["volume_scale"]
    return any(value != 1 for stated in (scale["base"], scale["proposal"])
               for value in stated.values())


def intro_lines(block: dict, *, ranged: bool, volume: bool | None = None,
                spread: bool | None = None) -> list[str]:
    """The top of a capacity section: the caveat, the no-remedy sentence,
    the shared window, what a volume scale is when one is in use, and --
    with `--uncertainty` -- why there is no range. `volume` says whether any
    block the section covers scales volume, `spread` whether any spreads
    output tokens (B66 item 6); by default, whether `block` does (a
    comparison passes both for all its scenarios)."""
    lines = [*caveat_lines(), "", NO_REMEDY_NOTE, "", *window_lines(block, spread=spread)]
    if scales_volume(block) if volume is None else volume:
        lines += [VOLUME_NOTE, ""]
    if ranged and "uncertainty" in block:
        # B66 item 2 (`--capacity-ranges`): how the ranges were made and what
        # they mean, or why there are none, in place of `NO_RANGE_NOTE`.
        from app.eval.capacity_ranges import range_lines
        lines += range_lines(block["uncertainty"])
    elif ranged:
        lines += [NO_RANGE_NOTE, ""]
    return lines


def render_capacity_section(block: dict, *, ranged: bool = False) -> str:
    """The `## Capacity` section of a single-proposal report. `ranged` is
    True when the same report also carries `--uncertainty` ranges. Ends with
    exactly one newline."""
    lines = ["## Capacity", "", *intro_lines(block, ranged=ranged),
             *scenario_lines(block, depth=3)]
    return "\n".join(lines).rstrip("\n") + "\n"
