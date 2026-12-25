> **Simulation only.** Nothing in this report has been applied. It predicts the first routing
> decision of recorded requests under the proposal, plus deterministic context-window overflow
> re-selection predicted from each endpoint's declared context window, using the real
> eligibility and routing code and a frozen snapshot of signals. Each row's recorded open
> circuits and recorded failed attempts are replayed as recorded, in both arms. It does not
> model other failover, escalation, breaker state or caching.

Baseline agreement: model 25.0% over 8 compared rows; outcome 100.0% over 8 simulated rows.

Cost of the simulated rows: recorded $0.000000, replayed (current arm) $0.001390. Per app (recorded / replayed): app-a $0.000000 / $0.001390.

> **Warning:** baseline agreement is only 25.0% across 8 compared rows (below the 90% threshold). Treat the headline diff as noisier than usual -- see spec §7 for causes.

## Headline

requests: 8 &middot; route_changed: 2 &middot; newly_rejected: 0 &middot; newly_served: 0

| metric | current | proposed | delta |
|---|---|---|---|
| cost_usd | 0.00139 | 0.00156 | 0.00017 |
| cost_usd (both routed) | 0.00139 | 0.00156 | 0.00017 |
| latency_ms p50 | 500 | 500 | 0 |
| latency_ms p95 | 500 | 500 | 0 |
| quality_mean | 0.6875 | 0.75 | 0.0625 |
| onprem_share | 0.25 | 0 | n/a |
| overflow_hops | 0 | 0 | 0 |

## New rejections

None.

## Moves

| from | to | count |
|---|---|---|
| local-cheap | azure-gpt-mid | 2 |

## By app

### app-a

requests: 8 &middot; route_changed: 2 &middot; newly_rejected: 0 &middot; newly_served: 0

| metric | current | proposed | delta |
|---|---|---|---|
| cost_usd | 0.00139 | 0.00156 | 0.00017 |
| cost_usd (both routed) | 0.00139 | 0.00156 | 0.00017 |
| latency_ms p50 | 500 | 500 | 0 |
| latency_ms p95 | 500 | 500 | 0 |
| quality_mean | 0.6875 | 0.75 | 0.0625 |
| onprem_share | 0.25 | 0 | n/a |
| overflow_hops | 0 | 0 | 0 |

## By workload

### (untagged)

requests: 8 &middot; route_changed: 2 &middot; newly_rejected: 0 &middot; newly_served: 0

| metric | current | proposed | delta |
|---|---|---|---|
| cost_usd | 0.00139 | 0.00156 | 0.00017 |
| cost_usd (both routed) | 0.00139 | 0.00156 | 0.00017 |
| latency_ms p50 | 500 | 500 | 0 |
| latency_ms p95 | 500 | 500 | 0 |
| quality_mean | 0.6875 | 0.75 | 0.0625 |
| onprem_share | 0.25 | 0 | n/a |
| overflow_hops | 0 | 0 | 0 |

## Latency and quality sources

### current
- latency: {'observed': 2, 'tier_default': 6}
- quality: {'tier_default': 8}
### proposed
- latency: {'tier_default': 8}
- quality: {'tier_default': 8}

## Excluded rows

| reason | count |
|---|---|
| before_since | 0 |
| cache_hit | 0 |
| missing_features | 0 |
| missing_routing_tokens | 0 |
| unknown_app | 0 |
| unknown_status | 0 |
