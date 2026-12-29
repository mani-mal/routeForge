# Routing observability (`0.11.0`, extended through `0.18.0`)

Two shipped, operator-facing capabilities, first landed in `0.11.0` and since
extended (through the seven-feature program deployed at `0.18.0` — a third
always-on trace attribute `sp.prompt_version` joined the metadata set, noted
inline below). Both are pure Serving-Plane changes — neither deploys inference,
neither touches the Improvement Plane, neither weakens a privacy invariant.

1. **Prometheus `/metrics`** — a scrape surface for routing behaviour.
2. **Always-on candidate snapshot + routing-policy-version** — extra Langfuse
   trace metadata, emitted regardless of `capture_io`.

3. **Per-hop scoring record** (P2a, 2026-09-19) — `sp.scoring`: each eligible
   candidate's scoring terms and, per term, where the value came from.
4. **The observation log** (signal hardening, 2026-09-21) — `endpoint_observations`:
   the per-attempt log every measured signal is drawn from, and what boot seeding now
   replays instead of aggregating `usage_records`.
5. **The step-7 circuit breaker** (2026-09-23, B45) — takes an endpoint that keeps failing
   out of rotation for a cooldown; visible as the `circuit_open` rejection code, the
   `circuit_bypass` flag, a fifth metric family and a `circuit` object on the admin models
   list (§5).
6. **The quality-floor record** (B80) — §6.
7. **The Switchyard advisor record** (B104/B105, 2026-11-12) — `sp.switchyard.*` and the
   `switchyard*` Langfuse trace tags, recorded only (§7).
8. **Detector queue/run timings** (B119 step 1, 2026-11-15) — `sp.detector_*` on the
   root span, a `detector_timing` log line and two histogram families (§8).
9. **The answer confidence** (B67 item 1, 2026-12-25) — `sp.answer_confidence` and
   `sp.answer_confidence_source` on each router hop, recorded only (§9).
10. **The router-chosen reasoning effort** (B81 step 2a, 2026-12-25) —
    `sp.reasoning_effort_{source,sent,reason,shadow,arm}` on each router hop (§9).

> **Superseded 2026-09-17:** this page also documented `routing.stage_signals`, a
> flag-gated raise-only tier bias derived from the internal agent loop's state.
> The internal NAT agent and the multi-step path were removed, so the signal had
> no hop to observe; `config/routing.yaml`'s `stage_signals` block and the old
> `app/routing/signals.py` are gone. Agent loops are client-driven — the
> equivalent bias would have to be derived per conversation, which is not built.
> The removed code is recoverable from git history.
>
> **Name reused 2026-09-19.** `app/routing/signals.py` exists again and is a
> *different* thing: P2a's per-model measured latency/availability store (§3
> below). It observes completed calls; it derives nothing from an agent hop, and
> it can only reorder an eligible set, never bias a tier.

This is what shipped and is verified live — code, not intent. The design record
is the routing-observability-and-signals design spec;
where the two disagree, this page is right.

---

## 1. Prometheus `/metrics`

`GET /metrics` on the API app returns Prometheus text exposition
(`text/plain`; the exact `version=` parameter tracks whatever `prometheus_client`
version is installed — `pyproject.toml` pins `prometheus-client>=0.20` with no
upper bound). It is an **in-process exporter** — counters live
in the API pod's memory and are incremented inline as requests flow. RouteForge
bundles **no** Prometheus server; point your own monitoring at this endpoint.
Metrics reset to zero on every API-pod restart (persistence is the scraper's
job).

- **Open, unauthenticated** — same posture as `/health`. Auth is a noted
  production concern, not solved here. Don't expose it to untrusted networks.
- **Opt-in dependency.** `prometheus_client` ships in the `observability` extra
  (`uv sync --extra observability`, same extra as the Langfuse exporter — pure
  Python, air-gap safe). Without it the app still boots and serves, every
  `observe_*` call is a no-op, and `/metrics` returns **503**
  (`metrics unavailable: install the observability extra`).

### The twelve metric families

Source of truth: `app/obs/metrics.py`.

| Metric | Type | Labels |
|---|---|---|
| `routeforge_requests_total` | Counter | `model`, `status` |
| `routeforge_routing_decisions_total` | Counter | `tier`, `escalated` |
| `routeforge_routing_overhead_seconds` | Histogram | *(none)* |
| `routeforge_tokens_total` | Counter | `model`, `direction` (`in`\|`out`) |
| `routeforge_breaker_transitions_total` | Counter | `to_state` (`open`\|`half_open`\|`closed`) |
| `routeforge_detector_queue_seconds` | Histogram | `hop`, `outcome` (§8) |
| `routeforge_detector_run_seconds` | Histogram | `hop`, `outcome` (§8) |
| `routeforge_detector_rejections_total` | Counter | `hop` (`gate`\|`warmup`), `reason` (`overloaded`\|`build_failed`) (§8) |
| `routeforge_content_guard_circuit_transitions_total` | Counter | `to_state` (`open`\|`half_open`\|`closed`) |
| `routeforge_content_guard_total` | Counter | `layer` (`deterministic`\|`classifier`\|`judge`), `outcome` (`allow`\|`block`\|`error`\|`oversize`), `mode` (`monitor`\|`enforce`) |
| `routeforge_admission_rejected_total` | Counter | `limit` (`rpm`\|`tpm`\|`concurrency`\|`unavailable`) -- B59 admission refusals; never the tenant |
| `routeforge_model_liveness_models` | Gauge | `state` (`up`\|`down`\|`unknown`) -- B156: enabled onboarded models by this replica's last liveness check; no `model` label |

- `status` values you'll see: `ok`, `unauthorized`, `rate_limited`,
  `budget_exceeded`, `unknown_model_alias`, `rejected`, `forbidden`, `error`. For pre-routing rejects `model` is `-`.
  `forbidden` means a scoped token's workload or alias scope refused the request (B143).
- `routeforge_content_guard_total` counts one per content-guard layer result (step 2's
  per-app input blocker). No `model`, rule or category label: which rule or category
  fired is on the request's trace and certificate, never in label cardinality.
- `escalated="true"` marks a routing decision that was a second (or later)
  attempt — i.e. a fallback/escalation, not the first-choice candidate.
- `routeforge_routing_overhead_seconds` times `Router.select()` only — router
  wall-time, not end-to-end latency.
- `routeforge_model_liveness_models` (B156) is set after each liveness sweep
  ([onboarding-models §(c1)](../guides/onboarding-models.md#c1-liveness-vs-probe_status-b156)).
  It is a count by state, not a per-model series, so a removed model leaves no stale
  series; which model is down is on `GET /admin/infra/models` (`liveness`).
- `routeforge_breaker_transitions_total` counts step-7 circuit-breaker transitions by the
  state entered (§5). It deliberately has **no `model` label**: which model is open is on
  the admin models list and in the transition log line, not in label cardinality.

**Privacy rule (load-bearing).** Labels are bounded-cardinality enums or model
ids only. There is **no `tenant`/`application_id` label and no prompt text** —
per-tenant spend and cost-vs-baseline rollups live in RouteForge's own DB store
and the console, never in Prometheus label cardinality. Do not add tenant labels
here.

### Scraping it

Nothing scrapes `/metrics` by default. On a Prometheus-Operator cluster, a
`ServiceMonitor` in the API's namespace targeting the API service's HTTP port
with `path: /metrics` picks it up. (On the DGX lab specifically, the existing
`kube-prometheus-stack` Prometheus watches all namespaces but only selects
monitors labeled `release: kube-prometheus-stack` — add that label and its
Grafana graphs it, no new workload.) A quick manual check:

```bash
curl -s http://<api-host>:<port>/metrics | grep '^routeforge_'
```

---

## 2. Always-on candidate snapshot + routing-policy-version

Every trace now carries three extra attributes, emitted **regardless of
`capture_io`** — they are decision metadata (enums, model ids, fixed reason
strings, content hashes), not request I/O, and are still run through
`redact_value` defensively. Source of truth: `app/obs/export.py`.

### `sp.candidates` — per decision step

The full eligible/rejected candidate set for that routing decision:

```json
[
  {"model": "onprem-7b", "tier": "cheap", "provider": "onprem",  "eligible": true,  "reason": "...", "code": null},
  {"model": "gpt-4o",   "tier": "frontier", "provider": "bedrock", "eligible": false, "reason": "excluded · residency", "code": null},
  {"model": "eu-32b", "tier": "mid", "provider": "onprem", "eligible": false,
   "reason": "excluded · region · endpoint declares 'eu', application allows 'us'",
   "code": "region_not_allowed"}
]
```

The chosen candidate is `eligible: true`; each rejected candidate is
`eligible: false` with its rejection reason. This is the RLHF/eval substrate
(see the RLHF-readiness note) — it records *what else could have been chosen and
why it wasn't*, without building any feedback API (that stays out of scope).

**`code` — the three endpoint data-handling exclusions.** A rejection caused by an
endpoint's declared data handling carries a stable code alongside the operator-facing
`reason`, so a consumer can branch on *which rule fired* without parsing prose:

| `code` | Fired because |
|---|---|
| `region_not_allowed` | the app set `allowed_regions` and the endpoint's declared region is not in it |
| `prompt_retention_not_allowed` | the app set `require_no_retention` and the endpoint's declared retention is not `none` |
| `raw_sensitive_not_accepted` | the request sends raw sensitive content and the endpoint declares `accepts_raw_sensitive: false` |

**`circuit_open` — excluded because the step-7 breaker holds the model open** (§5). Its
reason is `"excluded · circuit open"`. It is the last eligibility stage, so it only ever
labels a candidate that every policy stage admitted; a model that is both out of policy and
open reads the policy reason.

Every rejection from the eligibility seam (`app/policy/feasible.py`) carries its stage
code: `residency`, `prior_failure`, `app_scope`, `not_requested`, `model_scope`, the three
data-handling codes above, and `circuit_open`. The rejections the router adds after
eligibility — below/above target tier, over budget — have `code: null`. The codes are never
fabricated: a rejection with no code of its own gets `null`, not a guess. See `docs/reference/per-app-config.md` for the rules themselves.

### `sp.endpoint_registry_version` — on the root span

A short content hash (first 12 hex of sha256) over the **effective endpoint pool** — each
candidate's `name` / `provider` / `tier` plus its three resolved data-handling
declarations (`region`, `prompt_retention`, `accepts_raw_sensitive`), sorted for
stability. Computed by `ModelRegistry.registry_version()` and stamped on every trace's
root span beside `sp.app_policy_version` and `sp.routing_policy_version`, so a decision
names the registry it was made against and an operator editing a declaration becomes
visible in the trace instead of silent.

- Deliberately narrow: `quality`, `display_name` and price are **not** in it, because
  they never gate eligibility — a cosmetic rename or a price edit must not churn a
  version a replay consumer keys on. Price changes already move
  `sp.routing_policy_version`.
- Onboarding, disabling or re-declaring any endpoint changes it.
- The response `policy` block additionally carries `endpoint_data_handling`: the three
  declarations of the endpoint that **served** the request, plus the provenance of each
  (`model` / `provider_default` / `unknown`). These are operator declarations RouteForge
  enforces against, never facts it verified.

### `sp.routing_policy_version` — on the root span

A short content hash (first 12 hex of sha256) over the canonicalized
`routing.yaml` + `pricing.yaml` — the scoring weights, thresholds, tiers, model
pool, and prices that determine a routing decision. Computed once at load
(`app/config/loader.py`, stored on `Settings.routing_policy_version`) and stamped
on every trace's root span.

- Automatic, no manual semver. Editing a scoring weight or a price changes the
  hash; identical config across two deploys yields the same hash.
- Edits to `serving.yaml`/`policy.yaml` do **not** change it — only the two files
  that govern routing/pricing do.
- Lets a later eval pipeline group decisions by the exact policy that produced
  them.
- It does **not** cover the DB-sourced quality snapshot (`model_quality`
  customer/calibrated rows, P2b-3): two decisions with the same hash can score
  quality differently. The scoring record's quality term's `set` field identifies
  the calibrated input (see `docs/reference/quality-calibration.md` §7).

### `sp.prompt_version` — on the root span

A content hash over the active managed-prompt texts (`Settings.prompt_version`),
added by feature 4 (DSPy prompt-optimization). Stamped on every trace's root
span **when non-empty**, mirroring `sp.routing_policy_version` exactly — so a
later eval pipeline can also group decisions by the exact managed-prompt set in
effect. Source: `app/obs/export.py` (docstring lines 112-114, `set_attribute` at
line 196).

---

## 3. The scoring record — `sp.scoring` (P2a)

Before P2a the router presented a four-term score of which three terms did not
measure what their names claimed: latency was a per-tier constant, `capacity`
added the *same* constant to every candidate (so it never changed an ordering at
all), and quality's provenance ladder existed but was invisible outside the
chosen candidate. P2a replaces the first two with measured signals and makes all
four report **where their value came from**. Source of truth:
`app/routing/strategy.py` (`RankResult.to_record`), `app/obs/export.py`,
`app/pipeline.py` (`_chosen_scoring`).

### Where it appears

| Surface | Carries | Why |
|---|---|---|
| **Trace** — `sp.scoring`, on each router hop's own span, beside `sp.candidates` | **every eligible candidate**, plus `weights`, `signals_enabled`, `latency_scale_ms`, `max_latency_norm` | the audit and replay surface |
| **HTTP response** — `policy.scoring` in the decision certificate | the **chosen candidate only**, plus `weights`, `signals_enabled`, `latency_scale_ms`, `max_latency_norm` | the response is on *every* chat completion and has to stay small |

**Per router hop, never collapsed.** A failover or confidence escalation
produces a second hop with a different eligible set and different signal state;
each hop emits its own record. A hop whose backend call *failed* also carries
one (its `chosen` is `null`, because nothing was served; the model the gateway
actually tried is on the record as `attempted`. Before B80 it was recoverable as
`scoring.candidates[0].name`, because the router always took the top-scored candidate.
Under an enforced quality floor the tried model is the cheapest qualifier, which need not
be the top-scored one, so read `attempted` and fall back to `candidates[0]` only for a
record written before the field existed). Without that, a failed
candidate's pre-failure provenance would be lost permanently, and failover is
exactly where availability matters.

**Rejected candidates get no entry.** They were never scored — inventing terms
for them would be the overstatement this record exists to remove. What they
were rejected *for* is already in `sp.candidates`.

**Emitted regardless of `capture_io`**, like `sp.candidates`, and for the same
reason: it is ids, enums and numbers only, never free text, and it still runs
through `redact_value` defensively at emit time.

### Shape (trace form)

```json
{"weights": {"quality": 1.0, "cost": 0.6, "latency": 0.3, "availability": 0.2},
 "signals_enabled": true,
 "latency_scale_ms": 1000.0,
 "max_latency_norm": 3.0,
 "candidates": [
   {"name": "qwen3-8b", "score": 0.71,
    "quality":      {"v": 0.5,    "src": "tier_default"},
    "latency":      {"ms": 342.0, "src": "measured", "n": 128},
    "availability": {"v": 0.99,   "src": "measured", "n": 128},
    "cost":         {"est_usd": 0.00012, "norm": 0.4, "cached": "unpriced"}}]}
```

The score is

```
score = w.quality      · quality
      − w.cost         · cost.norm
      − w.latency      · min(latency.ms / latency_scale_ms, max_latency_norm)
      + w.availability · availability
```

so the trace record is **sufficient to recompute the hop's ranking offline** —
no signal store, no live config. That is pinned by
`tests/routing/test_scoring_record_replay.py`, which replays the record after a
`json.dumps`/`json.loads` round-trip.

**The response form now carries `latency_scale_ms`/`max_latency_norm` too**
(added alongside `weights`/`signals_enabled`), so a client can recompute the
*chosen* candidate's score from the response alone. Be precise about what that
does and does not buy: the response still carries **one** candidate, never the
full eligible set, so it can verify that one score but can never reproduce the
*ordering* among candidates it was never shown — only the trace form, with
every eligible candidate, can do that. Full replay (the ranking, not just one
candidate's score) stays a trace-only property.

### The five provenance values

`src` on `latency` and `availability`:

| `src` | Means |
|---|---|
| `measured` | an EWMA over at least `signals.min_samples` observed calls, not stale. `n` is the observation count. |
| `peer_prior` | **latency only.** No usable measurement of this model (as for `tier_default`), but at least one other *eligible* candidate in the **same tier** is `measured`. The value is the median of those peers' measured latencies. `n` still reports this model's own true count. (B51) |
| `tier_default` | **latency only.** No usable measurement — fewer than `min_samples` observations, or the newest one is older than `signals.staleness_s` — **and** no measured same-tier peer in the eligible set. The value is `signals.tier_latency_ms[tier]`. `n` still reports the true count, which may be non-zero. |
| `neutral` | **availability only.** Fewer than `min_samples` observations; the value is `1.0`, which is exactly the pre-P2a hardcoded constant. |
| `disabled` | `signals.enabled: false`. Tier default / `1.0`; `n` still reports the true observation count (informational — it is what flipping `signals.enabled` back on would recover). |

A stale latency falls back to the peer prior or the tier default **outright** rather than drifting
toward it: a drifted number would be neither measured nor default and could not
be labelled honestly.

**Why `peer_prior` exists (B51).** The tier defaults are optimistic (200 ms for
`cheap`), while real on-prem reasoning models measure several seconds. Scoring
an unmeasured model at the default made it look up to ~80× faster than its
measured tier-mates, so after every restart, onboarding or idle hour the router
sent each unmeasured model `min_samples` requests on missing data alone,
regardless of whether it could do the task. The peer prior assumes a new model is
*typical* for its tier instead. It is computed from the eligible set the hop
scored, and the value used is the `ms` in the record, so a hop remains
recomputable offline from the record alone. With no measured peer — including an
empty store — the tier default stands, so the identity property is unchanged.

`quality.src` is the existing four-rung ladder (`app/routing/quality.py`:
`customer` / `calibrated` / `published` / `tier_default`), now reported for
every eligible candidate rather than only the chosen one. `cost.cached` is
`priced` when the operator declared a `price_cached_input` for that endpoint and
`unpriced` otherwise — see `docs/guides/onboarding-models.md`.

### The identity property

With `signals.enabled: true` and an empty store, the defaults
(`tier_latency_ms` 200/500/1000 against `latency_scale_ms` 1000) make the
normalized latency term `0.2 / 0.5 / 1.0` and availability `1.0` — **numerically
identical** to the pre-P2a constants. Turning measurement on changes no score
until a measurement actually exists. `signals.enabled: false` is the operator's
escape hatch and restores the same numbers with `src: "disabled"`.

### Caveats an operator should know

- **A dead endpoint is penalized, not removed — and the penalty is small.**
  Availability is an additive term in `[0, w.availability]`, so swinging a model
  from perfectly healthy to completely dead changes its score by **at most
  `weights.availability`** — `0.2` with the shipped weights, against `0.6` for
  cost and `1.0` for quality. **A dead endpoint can and does still rank first**
  when it is enough cheaper, or scores enough higher on quality, than a healthy
  peer. Availability is a ranking preference, **not a circuit breaker and not a
  health gate**; it can never make a candidate ineligible. Taking a failing
  endpoint out of rotation is the step-7 circuit breaker's job (§5), which
  excludes it after `breaker.failure_threshold` consecutive endpoint failures;
  to take one out permanently, disable it (`PUT /admin/infra/models/{slug}`
  with `enabled: false`). Do not expect the signal to do either. Raising
  `weights.availability` is not advised: it trades against cost and quality on
  every request, not only on requests involving a sick endpoint, and B45's
  measurement found no weight that kept a dead, cheaper endpoint out without
  doing that (`docs/research/feasible-route-bench.md` §9, §11).
- **Per-replica drift is real.** The signal store is per-process: each API
  replica learns from its own traffic, so two replicas can hold different
  latency estimates for the same model and rank the same eligible set
  differently. This is acceptable because a signal is a *ranking preference*
  only — it reaches the strategy, which can reorder the eligible set but can
  never add to or remove from it, so drift cannot affect eligibility, residency,
  or cost caps. Boot seeding replays the shared `endpoint_observations` log
  (last `signals.seed_window_hours`; see §4 below) — a state no single
  replica held live — which bounds the divergence without unifying it.
  Cross-replica sharing of the *live* store is deliberately not built.
- **Streaming feeds availability and TTFT, never latency (signal hardening,
  2026-09-21; was B41).** `Gateway.run_stream` now observes a stream's
  terminal chunk as an availability-only success (`observe_stream_success`) and
  logs time-to-first-token — but never touches the latency EWMA, because a
  stream's timing is a different quantity from a non-streaming call's backend
  latency. An endpoint error before or during a stream also counts (subject to
  the same `counts_as_endpoint_unhealth` classifier as non-streaming calls); a
  client disconnect or a stream that ends with no terminal chunk records
  nothing — neither is attributable to the endpoint. **Correction to an earlier
  version of this page and of B41 itself:** it is not true that streaming
  clients contribute nothing. Every Qwen Code / `kit-gtm` request carries
  `tools`, which raises `StreamFallback` before `run_stream` is reached, so
  those requests are served (and observed) by `Gateway.run()` already — live:
  `availability n=98 measured`. What was blind, and is now fixed, is
  plain-chat streaming with no tools, not `onprem_only`, not
  `require_verification`, `stream_mode` in `stream_unverified |
  incremental_verify`.
- **Seeded availability now reflects real failures (signal hardening,
  2026-09-21; was B38).** Boot seeding replays `endpoint_observations`, and a
  failed request now writes an `error` row (`usage_records.status = "error"`)
  and one `error` observation per failed attempt that
  `counts_as_endpoint_unhealth`; a request-shaped 4xx is metered as an `error`
  row but is not observed — see §4 below and `usage_summary.error_count`.
- **`n` on the `disabled` path is the true observation count (fixed
  2026-11-11; was B42).** It used to be a hardcoded `0`; it now matches
  `tier_default`/`neutral`. The count is informational — the value used is
  still the default, so the recompute-from-record property is unchanged.
- **A semantic-cache hit still never pollutes latency, by construction rather
  than by luck.** A cache hit never calls a backend, so `SignalStore`'s
  observation methods are never invoked for it and no `endpoint_observations`
  row is written — the mechanism that could have leaked the ~3 ms cache lookup
  into a model's latency EWMA (old B39, boot-seeding from `usage_records`) no
  longer exists, because seeding no longer reads `usage_records` at all (see
  §4). The whole-trace-latency blending B39 originally described is resolved
  the same way: the seed now replays `endpoint_observations`, which records
  only `Gateway.run`'s own backend-only latency per hop, never a
  pipeline-wide sum.
- **Cached-token capture depends on the provider.** A provider that does not
  report `usage.prompt_tokens_details.cached_tokens` yields `0`, which is
  indistinguishable from a genuine cache miss.
- **None of this claims routing got better.** The record says what was decided
  and what it rested on. Whether the ranking is *right* is not measured here.

### Configuration

All of it lives in `config/routing.yaml` under `signals` — see that file and
`app/config/schema.py::SignalsCfg` for the current defaults
(`min_samples`, `half_life_s`, `staleness_s`, `seed_window_hours`,
`latency_scale_ms`, `max_latency_norm`, `tier_latency_ms`). These are **chosen
defaults, not values tuned against production traffic.** The config lint fails
the boot if `tier_latency_ms` does not cover every canonical tier with a
positive value, or if `weights` names neither `availability` nor its deprecated
alias `capacity`.

---

## 4. The observation log — `endpoint_observations` (signal hardening, 2026-09-21)

Every observation `SignalStore` applies — success, stream success, error — is also
handed to a small `ObservationSink` (`app/routing/observations.py`) and, from there,
persisted to a new table, `endpoint_observations`. It is the source boot seeding now
replays, replacing the old `usage_records`-aggregation seed. Source of truth:
`app/routing/observations.py`, `app/apps/models.py::EndpointObservation`,
`app/apps/store.py` (`write_observations`, `load_seed_observations`,
`prune_observations`), `app/main.py` (the lifespan wiring).

### Columns

| Column | Type | Meaning |
|---|---|---|
| `id` | int, PK, autoincrement | |
| `ts` | timestamptz, indexed | wall-clock UTC of the observation |
| `model` | str(100), indexed | model slug attempted |
| `outcome` | str(8) | `ok` \| `error` |
| `latency_ms` | float, nullable | backend-only latency; set only for a **non-streamed** `ok` |
| `streamed` | bool | whether the attempt was a stream |
| `ttft_ms` | float, nullable | time to first token; set only for a **streamed** `ok`; logged, never scored |
| `completion_tokens` | int, nullable | completion tokens of the attempt; set only for a **non-streamed** `ok` (streams stay NULL); logged, never scored, ignored by replay |

### What it never holds

**No application id, request id, tenant, or content.** It records endpoint health
only — the same bounded-label stance as `GET /metrics`. It carries no PII, so it needs
no redaction and no residency treatment. A cache hit never calls a backend, so it never
writes a row here — the reason a semantic-cache hit can no longer pollute a latency
estimate (see the caveat above).

### The writer: one sink, a background flusher

`SignalStore` calls `sink.put(...)` exactly once per observation it applies, so the log
can never disagree with the live signal — there is no second place deciding what counts.
`ObservationSink.put` is on the serving path: it appends to a bounded in-memory
`deque(maxlen=signals.max_buffer)`, never blocks, never raises, and does no I/O. On
overflow the oldest entry is dropped and a counter increments, logged at the next flush.

A background task started in the app's lifespan (`app/main.py`, not `create_app`'s
throwaway loop) drains the sink into the table every `signals.flush_interval_s` seconds
(default `5.0`) in one transaction; a DB failure is logged at warning and the batch is
dropped, never raised into serving. It also prunes rows older than
`signals.seed_window_hours` — first shortly after boot (on its first iteration), then
hourly (loop time); a prune failure is logged and never stops the flusher. A flusher that
dies is logged when it dies.

**A graceful shutdown flushes everything buffered.** Shutdown never cancels the flusher
mid-flush: it asks the loop to stop, waits for an in-flight write to commit (up to
`flush_interval_s + 5` s, cancelling only as a last resort), then runs one final flush.
**Only a crash loses observations — up to `flush_interval_s` of buffered ones** —
they were applied to the live signal (so the in-memory ranking already reflects them)
but never reached the table, so a subsequent boot's replay won't see them either. Small
and bounded, not zero.

### Replay seeding

At boot, `load_seed_observations` loads, per model, the most recent
`signals.max_seed_obs_per_model` rows (default `200`) within `signals.seed_window_hours`
(default `24`), concatenates across models, and orders the combined set ascending by
`(ts, id)`. `SignalStore.replay` then re-applies each row through the store's own
`observe_success` / `observe_stream_success` / `observe_error` methods, with the sink
detached (replay must not re-log what it read), at a monotonic time that preserves each
row's **true age** relative to boot (`mono_i = row.ts_wall - wall_offset`). That is what
closes the older stale-as-fresh defect — the previous seed stamped every row "now",
so a 23-hour-old average looked fresh and seeded availability had experienced zero
decay; replay ages every row correctly, so the staleness cliff and availability decay
apply to seeded state exactly as they do to live state. A seed failure is fail-soft: it
logs a warning, leaves the store empty, and never blocks serving.

Because the log holds the union of every replica's own observations (each replica writes
to the same table), the *seed* a replica boots with is a reconstruction of a state no
single replica held live — the live store stays per-replica (unchanged), but the seed is
cross-replica.

### First-boot behaviour

The table is new; `create_all` creates it, no `ALTER`. **First boot after this deploy
seeds nothing** — the log is empty. Every model reports `tier_default` (latency) /
`neutral` (availability) until it accumulates `signals.min_samples` (default `5`) live
observations, which is a numerically identical ranking to the pre-signals formula in the
meantime (the identity property, §3 above). This is expected, not a regression — see
`deploy/spark/README.md` §7.

### `usage_records` also gains error rows

Independent of the observation log, a failed request that previously wrote **no**
`usage_records` row at all now writes exactly one row with `status = "error"`: model =
the last attempted candidate, tier/provider resolved from the registry, all tokens and
cost zero, `latency_ms` = wall time to failure. `usage_summary` and
`usage_by_application` both gain `error_count`; every other figure (spend, tokens,
latency percentiles, budgets) is still computed over `status == "ok"` rows only, asserted
by test rather than assumed. No `error` row is written for a context-window overflow
(400 — the client's request, not an outage), `NoEligibleCandidate` (a policy/routing
outcome), or a client disconnect (already `cancelled`).

**The error row's `sensitivity` is only reliable on one of its three write paths.** A
non-streamed request's 502 and a keepalive stream's SSE error frame both write
`sensitivity: "-"` (the route has no gate context in scope at that failure point); only a
real-token stream's mid-generation failure records the request's true sensitivity. Don't
build a per-sensitivity error breakdown from these rows without accounting for that gap.

---

## 5. The step-7 circuit breaker (2026-09-23, B45)

`weights.availability` can only lower a failing endpoint's score by its weight, so a dead
endpoint that is cheaper than its peer keeps winning, and every request pays a wasted
attempt plus the failure latency before failover serves it. B45 measured this (research doc
§9, §11). The breaker takes such an endpoint out of rotation instead. Source of truth:
`app/gateway/breaker.py`; design:
the endpoint-circuit-breaker design spec.

### States

```
closed    --failure_threshold consecutive endpoint failures--> open       (cooldown_s)
open      --cooldown elapsed-------------------------------------> half_open
half_open --first reported success-------------------------------> closed
half_open --first reported failure-------------------------------> open       (cooldown doubled, up to max_cooldown_s)
```

- **What counts as a failure:** only what `counts_as_endpoint_unhealth` counts — transport
  errors with no status, 5xx and 429, and any timeout or connection error whatever status it
  carries (B145: litellm's `Timeout` reports 408, and used to read as a request error, so a
  dead endpoint whose inner litellm timeout surfaced never opened its circuit). So
  `failure_threshold` consecutive requests large enough to hit litellm's own timeout can
  open the shared circuit, the same exposure plain timeouts already had. A 4xx
  (including a context-window overflow, and a plain 408 an endpoint returns) is the
  request's fault and never trips a circuit. Nor does a local programming error raised on
  RouteForge's side of the wire (`TypeError`, `AttributeError`, `NameError`, `KeyError`,
  `IndexError`, `AssertionError`, `NotImplementedError`, `ValueError` — which includes a
  `JSONDecodeError`): a bug of ours must not open a circuit every tenant shares. The
  accepted cost is that an endpoint returning malformed JSON no longer counts against it.
  The same rule feeds the availability signal (§3). Any success while closed resets the
  count.
- **"Consecutive" means consecutive reported results, across all concurrent requests on
  this replica** — not per request or per tenant. One success from any request resets the
  count, so an endpoint failing roughly half its calls under load may never open.
- **The cross-tenant lever that remains.** The breaker is shared by every tenant. A 5xx
  counts whoever caused it, so a tenant whose prompts make an endpoint return 5xx (a
  crash on a particular input, say) can open that endpoint's circuit for everyone until
  the cooldown ends. The within-tier bypass (below) keeps the tier reachable, and a
  failure-tolerant client sees failover, but the other tenants lose that endpoint's
  preference for a cooldown. Only 4xx and local errors are filtered out.
- **Open:** the model is excluded from every routing decision until the cooldown ends.
  Results reported during the cooldown change nothing, including a success from a bypass
  (below).
- **Half-open:** once the cooldown has elapsed the model is admitted to **every** request
  again. There is no single-trial lease. The first result reported after that decides: a
  success closes the circuit and resets the cooldown; a failure reopens it with the cooldown
  doubled. **Cost to know about:** several requests in flight during the half-open window may
  each spend one attempt on an endpoint that is still dead; failover serves them, a streamed
  request fails that one call.
- **Where it acts:** after the tier is chosen. The router picks the target tier —
  complexity, risk floor, escalation, the clamp to the best allowed tier, and the budget
  fallback — and the **hard floor** (`max(risk floor, escalation min_tier)`, clamped the
  same way) from the **policy**-eligible set, with open circuits and this request's prior
  failures still in it. Only then are open circuits dropped, and only among that tier's
  final candidates, labelled by the last stage of the one eligibility seam (`feasible_set`
  stage 7, code `circuit_open`, reason "excluded · circuit open", §2). **The breaker may
  lower a complexity-raised tier, never the hard floor** (2026-11-11, B71 item 1): an open
  frontier model never moves a high-risk request to mid (CLAUDE.md rule 8), but a low-risk
  request that only its length sent to frontier is served on the highest lower tier at or
  above its hard floor that has a closed, in-budget candidate, and the decision records
  `tier_downgrade` (below). It can only remove a candidate policy admitted; it cannot widen
  placement.
- **Cloud models are covered too.** The breaker keys on model name, so the YAML cloud pool
  (`azure-*`, `bedrock-*`) is excluded when open exactly like an onboarded model. Cloud
  models just have no `circuit` row in the admin view, which lists onboarded models only. `Gateway.run` and `Gateway.run_stream` pass the
  current open set to every `Router.select`, including failover and escalation re-selects.
  A streamed request has no failover, so the up-front exclusion is the only protection it
  gets.

### `tier_downgrade` and `circuit_bypass`

If every final candidate in the chosen tier is open, the router does not reject the
request. Two cases:

- **The tier is above the hard floor** (complexity raised it there) **and a lower tier at
  or above the hard floor has a closed, in-budget, non-excluded candidate.** The router
  steps down one tier at a time, highest first, and serves from the first such tier. The
  decision carries `tier_downgrade: {"from": <tier>, "to": <tier>, "cause":
  "circuit_open"}` -- on the `DecisionRecord`, inside its scoring record (`sp.scoring`),
  as its own span attribute `sp.tier_downgrade` (JSON; tier names and a fixed cause enum,
  content-free) and in the outcome row's `scoring.tier_downgrade` -- and the reason gains
  `"; tier downgrade from <tier>: circuit open"`. This is B71 item 1: an endpoint alone
  in its tier and down no longer costs every request a wasted attempt.
- **Otherwise** -- the tier IS the hard floor, or no lower qualifying tier has a closed
  candidate -- it bypasses the breaker **within that tier**: it ranks all of the tier's
  candidates, open ones included, sets `circuit_bypass: true` on the router's
  `DecisionRecord`, and appends `"; circuit bypass: every candidate in the target tier is
  open"` to the decision's reason (so the Langfuse span's `sp.reason` shows it). Trying an
  endpoint that may have recovered is what the request would have done with no breaker.

The same hard-floor rule governs **failover** (2026-11-11, B70 items 1-3): a model that
failed on this request is excluded from the re-select, but the target tier and the hard
floor are still computed from the policy-eligible set, so the failure cannot clamp them
down. A same-tier peer serves first, then the next tier up; failing both, only a tier
that complexity alone raised the target over may step down (to the highest surviving tier
at or above the hard floor; `tier_downgrade` with cause `prior_failure`). If nothing
survives at or above the hard floor the request fails with the exhausted `502`, whose
message names the floor. When exactly one distinct endpoint was attempted and, after it
failed, the router had no candidate left at or above the floor (including because the
others were over budget), the 502 says "no failover candidate" and the outcome row reads
`route_reason: no_failover`; the attempt cap ending the loop (e.g.
`max_failover_attempts: 0`) does not set it (`docs/reference/routing-outcomes.md`).
Upward failover comes first: a failed tier's request moves to the next tier UP before any
step down, since going up never undercuts a floor. The bypass only restores candidates policy
already admitted: an `onprem_only` request whose on-prem models are all open still never
reaches cloud. If the set is empty for a policy reason, the request is rejected as before.

### Per-replica state

The breaker is per process and in memory, like the signal store. Each API replica trips on
its own failures, so with N replicas an outage can cost up to N × `failure_threshold`
wasted attempts before every replica has excluded the endpoint, and replicas can disagree
about a model's state. A restart starts every circuit closed; nothing is replayed from
`endpoint_observations`.

### Admin view: the `circuit` field

`GET /admin/infra/models` adds a `circuit` object to each onboarded model. The console
Infrastructure table shows a badge next to the health badge when the state is not
`closed` ("circuit open", or "half-open" while half-open). Cloud (YAML pool) models are
also covered by the breaker but have no `circuit` row here:

```json
"circuit": {"state": "open", "consecutive_failures": 3, "open_until_s": 24.7}
```

- `state` — `closed`, `open` or `half_open`.
- `consecutive_failures` — the current count. While open it stays at the count that tripped
  the circuit.
- `open_until_s` — seconds until the cooldown ends, **only** while `state` is `open`;
  `null` otherwise.

It is **this replica's view**. Behind a load balancer, two reads can come from two replicas
and disagree.

### Metrics and logs

Each transition increments `routeforge_breaker_transitions_total{to_state}` (§1) and logs one
structured line on the `serving.breaker` logger:
`circuit transition model=<model> from=<state> to=<state> cooldown_s=<n|->` (the cooldown
just set when opening, `-` otherwise). `half_open` is counted once per open period.

### Configuration

`config/routing.yaml`, owned there only and checked by the config lint (a positive
threshold and cooldown, `max_cooldown_s ≥ cooldown_s`):

```yaml
breaker:
  enabled: true
  failure_threshold: 3     # consecutive endpoint failures that open the circuit
  cooldown_s: 30           # first open period; doubles on each failed half-open result
  max_cooldown_s: 300
```

**`enabled: false` is the pre-breaker behaviour exactly:** the open set is always empty and
nothing is recorded. Because `routing.yaml` is hashed into `sp.routing_policy_version`,
turning the breaker on or off changes that version on every trace.

**What it costs.** Simulated (research doc §12): on the §9 outage scenario it removed 7 of
10 wasted first attempts when requests were 1 s apart and 4 of 10 at 30 s apart, and it kept
the recovered, cheaper endpoint out for the rest of its cooldown afterwards (+51% and +39%
mean chosen cost in that scenario). An operator trades outage-time latency against
post-recovery cost through `cooldown_s` and `max_cooldown_s`.

---

## 6. The quality-floor record (B80)

Present only when a request decided under a quality floor in mode `shadow` or `enforce`
(see [`per-app-config.md`](./per-app-config.md) `quality_floors`). With the mode `off`, no
workload or no floor, decisions are identical and none of the record below is emitted; two keys are additive: the response `policy` block always carries `"quality_floor": null`, and every DecisionRecord gains an `attempted` key (null except on failed gateway hops). The record
is ids, numbers and enums only, so like `sp.scoring` it is emitted regardless of
`capture_io`.

| Surface | Carries |
|---|---|
| **Trace** — `sp.scoring.quality_floor`, on each router hop's span, beside the ranking | the full record below, including every eligible candidate's bound |
| **Trace** — `sp.quality_floor_status` | the hop's `status` alone, a fixed enum, so a trace search can filter without parsing `sp.scoring` |
| **HTTP response** — `policy.quality_floor` | the served hop's full record; `null` when no router ran (a semantic-cache hit) or that hop decided under no floor |
| **Outcome row** — `route_reason` | `quality_floor` when an enforced floor was met (see [`routing-outcomes.md`](./routing-outcomes.md)) |

```json
{"floor": 0.8, "mode": "enforce", "workload": "claims", "status": "met",
 "chosen_lower": 0.84, "chosen_lower_source": "calibrated",
 "bounds": {"qwen3-8b": [0.84, "calibrated"], "local-mid": [null, null]},
 "shadow_choice": null, "shadow_est_cost_usd": null}
```

- `floor` is the effective floor (the larger of the deployment and app values), `mode` the
  effective mode.
- `status` is one of `met`, `unmet_no_qualifier`, `unmet_context`, `unmet_budget`, or the
  same four prefixed `shadow_` (`shadow_met`, ...). See
  [`routing-tier-selection.md`](../architecture/routing-tier-selection.md).
- `chosen_lower` and `chosen_lower_source` are the served model's lower bound and where
  it came from. The source is `calibrated`, or `null` with a `null` bound when the model
  has none (possible on an `unmet_*` fallback).
- `bounds` maps **every eligible candidate** to `[lower, source]`, `[null, null]` when it
  has no calibrated bound. A model absent from it was not eligible.
- `shadow_choice` and `shadow_est_cost_usd` are filled only in `shadow` mode, when a
  qualifier existed: the model the floor would have chosen and its estimated cost. The
  request was routed by the tiered path regardless.

`sp.scoring` itself is unchanged: it stays ordered by score and remains sufficient to
recompute the ranking offline. Under an enforced floor the served model is chosen by cost
among the qualifiers, so it is **not necessarily `candidates[0]`**. Read the decision's
chosen model, not the first scoring entry. The decision reason names the floor, for
example `quality floor 0.80 (workload claims): cheapest qualifying, lower bound 0.84
(calibrated)`, or `quality floor 0.80 unmet (no qualifying model): ...` on a fallback.
Rejected candidates carry the reasons listed in the architecture note.

Prometheus is unchanged: the decision counter still carries only `tier` and `escalated`.

## 7. The Switchyard advisor record (B104/B105)

Present only when the app's **effective** advisor mode (min of `routing.switchyard.mode`
and the app's `adaptive_routing`, an app with no setting capped at `shadow`; B108) is
`shadow` or `enforce` and the advisor ran for the request (never on a semantic-cache hit or
a request rejected before routing). With the mode `off`, nothing below is emitted and every
surface is byte-for-byte as before. In `shadow` the proposal is **recorded only**: the
served model, response, metering and cost are identical to `off`. In `enforce` (B108) the
proposal's tier replaces the length-derived tier target when `applied` is true (see
[`switchyard-integration.md`](./switchyard-integration.md#enforce-mode-b108)). Ids, enums, numbers and bools only, so
like `sp.candidates` it is emitted regardless of `capture_io`.

| Surface | Carries |
|---|---|
| **Trace, root span** — `sp.switchyard.{mode, role, tier, confidence, agreed, fallback_cause, latency_ms, version, algorithm, applied}` | the advisor's record; a key whose value is null is omitted (a fallback has no `role`/`tier`/`confidence`/`agreed`) |
| **Trace, root span** — `langfuse.trace.tags` | `switchyard`, `switchyard:{shadow\|enforce}`, `switchyard:{agreed\|overridden\|fallback}`: a fixed vocabulary (`SWITCHYARD_TAGS` in `app/obs/export.py`), never free text. The first tags RouteForge sets |
| **DecisionRecord** — `advisor` on the served router hop (console snapshot, decision stream; never the client response) | the same record plus the allowlisted `evidence`; absent from every other hop |
| **Outcome row** — `switchyard_*` columns | mode, role, tier, confidence, agreed, fallback cause, applied (see [`routing-outcomes.md`](./routing-outcomes.md)) |

`agreed` means the proposal's tier equals the served hop's `chosen_tier`; `overridden` is
the opposite (for example a high-risk request floored above an `efficient` proposal), and
`fallback` means the advisor made no proposal. See
[`switchyard-integration.md`](./switchyard-integration.md).

## 8. Detector queue/run timings (B119 step 1, 2026-11-15)

Step 1 was measurement only. These numbers say, per request, how much of the
gateway's overhead was **waiting** for a detector executor and how much was
**running** detector work. The B119 fix (0.50.0, below) changed where and when
that work runs; the timings measure it the same way.

### Where detector work runs (B119, 0.50.0)

`app/policy/detector_pool.py`. Presidio work never runs on the event loop
(B118); regex/off work runs inline.

- **One executor per engine.** Each detector *engine* (the base detector under
  an app's denylist/threshold/recognizer layers: the global one, and one per
  per-app `pii_detection` mode) has its own single-worker FIFO executor, its
  *lane*. An app's engine never waits behind the global one; one engine is
  still used by one thread at a time. A cache-miss engine build runs on a
  separate default lane. `PresidioDetector`'s defence-in-depth lock is FIFO.
- **Bounded admission.** A request's *entry hop* — the gate, and the build of
  its per-app engine just before it — is refused when its lane already has
  `detector_executor.max_queued` jobs **waiting** (queued, not running;
  `config/serving.yaml`, default **64**, range 1–4096, env
  `SP_DETECTOR_MAX_QUEUED`). The refusal is `DetectorOverloaded`, a gate
  failure, so it fails closed exactly like one: nothing past the gate runs,
  the client gets a **503** with code `detector_overloaded`, the request is
  counted `routeforge_requests_total{status="rejected"}` with a `detector_timing`
  log line (`outcome: rejected`) and no usage or outcome row (as for any gate
  error), and `routeforge_detector_rejections_total{hop="gate",reason="overloaded"}`
  counts it. The bound is always on; there is no unbounded setting. Later hops
  of an admitted request (tool view, verify, egress, export, stream deltas) are
  never refused — that would waste the gate pass or a backend call already
  paid for — so a lane can briefly hold more than the bound, by at most one job
  per admitted in-flight request.
  *Why 64:* a lab gate pass runs ~3 s at 40–60k tokens (B120 profile) and
  ~16 s at 56k worst case, and lab peak concurrency was about 4 Presidio
  sessions. 64 waiting jobs is 16× that peak, so normal traffic never meets
  it; a request that would wait behind 64 passes (minutes) has outlived any
  client timeout, so queueing it only burns detector time for nobody.
- **Cancelled work.** A queued job whose request was cancelled never runs and
  frees its slot at once. A running job cannot be interrupted (it ends
  `orphaned`).
- **Stream lane (opt-in).** By default (`detector_executor.stream_lane:
  false`) an `incremental_verify` delta's `feed` (and the final `flush`)
  shares the engine's one worker, as before B119, so a delta can wait behind
  another request's gate pass. Set `stream_lane: true` to run them on the
  engine's *stream lane* when the engine supports one (Presidio does). The
  lane uses its own Presidio engine replica — the same default construction,
  so identical results — built and warmed the first time a stream needs it.
  **Cost:** about 0.5–1 GB more memory per Presidio engine (a second spaCy
  model), and the first delta that needs the replica stalls for its
  multi-second build. A replica build that fails is remembered for 30 s: in
  that window each delta fails closed at once (`StreamReplicaUnavailable`; the
  delta is not released, and the stream ends with an OpenAI error frame +
  `[DONE]`) instead of retrying the build; afterwards the next delta retries.
  With `stream_lane: false` no replica is ever built.
- **Failed per-app builds** are remembered for 30 s: a request for that mode
  fails closed (503 `policy_unavailable`) at once, without another multi-second
  spaCy load. Both the failure itself and every refusal in the window count
  `routeforge_detector_rejections_total{hop="warmup",reason="build_failed"}`.
  The first request after the window retries the build.
- **No hop without detector work.** A hop is decided by whether real detector
  work will happen, not by the detector's type: the `model_input: raw` tool
  view (B120), egress tool-call redaction when the completion has no
  `tool_calls`, step-9 verify / cache re-verify over an empty completion (the
  per-app layers still run inline on it; only the engine's pass over nothing
  is skipped), the export under a resolved `capture_io: full` whose per-app
  tracer builds (B118's downgrade to `redacted` still runs on the executor),
  and a redacted export/display whose values are all empty or already
  redacted by the gate. Output is identical in every case.

**How it is measured.** The chat route installs a per-request accumulator in a
`ContextVar` before the pipeline task is created (a task copies the context)
and before any streaming response is returned (its generator runs in a task
that inherits it), so every detector hop of the request lands in it, stream
`feed`/`flush` included.
For each executor job, *queue* is submission (on the loop) to the worker
starting it, *run* is start to finish on the worker (`time.perf_counter`),
and *depth* is the number of jobs already queued or running on the same lane at
submission.
The worker only stamps two floats on a per-job clock; the accumulator is
mutated on the loop thread when the awaiting coroutine resumes. Inline work
(exact `RegexDetector`/`NullDetector`) is counted as *inline*: the wall time
of the whole inline call, no queue. A hop with no detector at all records
nothing. **Cancelled work still counts** — the worst waits are the ones a
client gave up on. A job cancelled while still queued counts its wait up to
the cancel (no run); one whose awaiter was cancelled mid-run (*orphaned*: it
keeps running on the worker) counts its wait plus its run so far. Both are
also counted in `sp.detector_jobs_cancelled`. With no accumulator (boot
warm-up, offline scripts, the eval runner) nothing per-request is recorded.
Every timing step is guarded: a failure is logged and never reaches the
caller, masks `fn`'s exception, or skips an export.

**Hop labels** (fixed, bounded): `gate`, `warmup` (a Presidio cache-miss
build), `tool_view` (the per-message redacted view, `model_input: redact`
only — the raw view is built inline with no hop, B120), `verify` (step 9),
`cache_verify` (a semantic-cache hit's re-verify), `egress_redact` (tool-call
argument redaction; no hop when there are no tool calls), `stream_feed`/`stream_flush` (`incremental_verify`; on the stream lane when it is on),
`export` (the trace export), `display` (the console's redacted copy).

**On the trace** — root span `serving.request`, emitted regardless of
`capture_io` (timings, like `sp.candidates`; no content):

| Attribute | Value |
|---|---|
| `sp.detector_queue_ms` | total executor queue wait, ms (int) |
| `sp.detector_run_ms` | total executor run time, ms (int) |
| `sp.detector_inline_ms` | total inline detector time, ms (int) |
| `sp.detector_jobs` | executor jobs (including cancelled ones) |
| `sp.detector_jobs_cancelled` | executor jobs whose awaiter was cancelled (queued or mid-run) |
| `sp.detector_queue_depth_max` | max jobs in flight on the same lane ahead of one of this request's jobs |
| `sp.detector_by_hop` | JSON `{"<hop>": [jobs, queue_ms, run_ms, inline_ms]}` |

The attributes are a snapshot taken just before the export hop is submitted,
so **the `export` hop's own timing — and the `display` hop after it — are not
on the request's own trace.** Both are on the log line.

The same attributes are on the B78 failure/cancel trace (`sp.status`
`cancelled` or `error`), so a convoy wait that ended in a client timeout is
on a trace too.

**On the log** — one `serving.api` INFO line per request that did detector
work, with an `outcome`: `ok` (written at the end of `_finalize` with the
final totals, export and display included), `cancelled` and `error` (from
the B78 failure-trace helper), or the rejection's outcome status
(`no_eligible`, …, else `rejected`):

```json
{"event": "detector_timing", "request_id": "req-…", "outcome": "ok",
 "detector_jobs": 4, "detector_jobs_cancelled": 0,
 "detector_queue_ms": 9120, "detector_run_ms": 3310, "detector_inline_ms": 0,
 "detector_queue_depth_max": 3,
 "detector_by_hop": {"gate": [1, 6800, 2900, 0], "verify": [1, 2100, 240, 0], …}}
```

**Metrics** — `routeforge_detector_queue_seconds{hop,outcome}` and
`routeforge_detector_run_seconds{hop,outcome}`, observed from each executor
job's done callback, once its clock is final. `outcome` is bounded:
`done` (ran to completion, result or exception), `cancelled_queued` (cancelled
before the worker ran it: a queue observation of submission → cancel, and
no run observation) or `orphaned` (its awaiter was cancelled mid-run: the full
queue and run, observed when the job ends). Inline work is not observed.
Buckets run to 80 s, since a queued 56k-token pass waits ~16 s per job ahead
of it. Every executor job is observed, whether or not it ran inside a
request.

## 9. The answer confidence (B67 item 1, 2026-12-25)

The gateway escalates one tier when a served answer's confidence is below
`routing.confidence_escalation_threshold`. That figure is the backend's:
`min(1, exp(mean token logprob / confidence_logprob_temperature))` when the provider
returned logprobs, else a fixed stand-in (`DEFAULT_CONFIDENCE = 0.9`). It used to be read
once and dropped, so the threshold could not be calibrated on recorded traffic and a real
0.9 could not be told from the default. It is now recorded, and only recorded: nothing
reads it back into routing, and the escalation rule is unchanged.

| Where | Field | Value |
|---|---|---|
| `step="router"` `DecisionRecord` | `answer_confidence`, `answer_confidence_source` | the figure THIS hop's answer carried, and `logprob` / `default` / `none` |
| Trace, each router hop's span | `sp.answer_confidence` (float; absent when there is no figure), `sp.answer_confidence_source` | the same two, emitted regardless of `capture_io` |
| Trace, each router hop's span and each failed gateway hop's span, only when the hop carries the fields (never under an `off` ceiling, so a non-opted app's spans gain no attribute) | `sp.reasoning_effort_source` (`router` / `client` / `none`), `sp.reasoning_effort_sent` (`unset` when nothing was sent), `sp.reasoning_effort_reason`, `sp.reasoning_effort_shadow`, `sp.reasoning_effort_arm` (only when set) | B81 step 2a, closed enums, emitted regardless of `capture_io` |
| `routing_outcomes` row and the export | `answer_confidence`, `answer_confidence_source` | the FIRST answering router hop's two -- the figure the threshold was compared with (`docs/reference/routing-outcomes.md` §3.2) |

`logprob` is a measurement. `default` is a fixed stand-in, not a measurement: the provider
sent no logprobs, the bench's simulated backend (always `1.0`), or a backend that did not
label its figure (never credited as measured). `none` means there is no figure: a streamed
answer carries no logprobs, so its router hop records `none` with no value. A non-router
record carries neither field, and serializes as before.

After a confidence escalation the trace holds both answers' figures, one per router hop;
the outcome row holds the first one's -- the figure that triggered the escalation (with no
escalation, the served answer's).

## Quick verification checklist

```bash
# ① metrics render with the twelve families
curl -s http://<api>/metrics | grep -E '^# TYPE routeforge_'

# ② open any Langfuse trace: root span has sp.routing_policy_version and
#    sp.endpoint_registry_version; each decision step has sp.candidates
#    (chosen + rejected, each rejection carrying its `code` or null).

# ③ the same trace: each ROUTER-hop span also has sp.scoring, whose
#    `candidates` list covers every ELIGIBLE candidate from that hop's
#    sp.candidates (and none of the rejected ones). Spot-check one entry:
#    every term carries a `src`, and `latency.src` is `measured` only where
#    `n` >= signals.min_samples.

# ④ the response body: policy.scoring carries exactly ONE candidate, whose
#    `name` equals the top-level `model`, and no `candidates` list.
curl -s -X POST http://<api>/v1/chat/completions \
  -H 'Authorization: Bearer <app-token>' -H 'content-type: application/json' \
  -d '{"messages":[{"role":"user","content":"hi"}]}' \
  | python3 -c 'import json,sys; d=json.load(sys.stdin); s=d["policy"]["scoring"]; \
print(d["model"], s["name"], s["latency"]["src"], s["availability"]["src"])'
```

## Related

- `docs/guides/onboarding-models.md` — the model pool `sp.candidates` is drawn from.
- the RLHF-readiness note — what the candidate snapshot + policy version feed.
- `docs/architecture/routing-tier-selection.md` — the `cheap|mid|frontier` ladder
  (length-based complexity, no modality/capability axis).
- Design record: the routing-observability-and-signals design spec.

## Failure and cancel traces (B78)

A request that ends `error` (502 after every attempt failed) or `cancelled` (499, the
client disconnected) never reaches the normal trace export, so it also gets one minimal
root span, `serving.request`, from `app/obs/export.py::export_failure_trace`. It is
content-free by construction: `sp.request_id`, `sp.application_id`, `sp.status`,
`sp.latency_ms`, `sp.attempts` (model names only, redacted) and `langfuse.session.id` when
the call had one. It takes no prompt or completion, and stamps `sp.capture_io=off`, so it is
safe in every capture mode. Levels: `error` is a span ERROR and Langfuse level `ERROR`;
`cancelled` is Langfuse level `WARNING` (the client left, nothing broke). It goes to the same
Langfuse project the request's normal trace would use: the app's own project when it has one,
else the shared project. Export is best effort and never changes the HTTP response.
