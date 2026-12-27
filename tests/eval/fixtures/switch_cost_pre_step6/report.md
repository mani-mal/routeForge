> **Simulation only.** Nothing in this report has been applied. It predicts the first routing
> decision of recorded requests under the proposal, plus deterministic context-window overflow
> re-selection predicted from each endpoint's declared context window, using the real
> eligibility and routing code and a frozen snapshot of signals. Each row's recorded open
> circuits and recorded failed attempts are replayed as recorded, in both arms. It does not
> model other failover, escalation, breaker state or caching.

Baseline agreement: model 42.9% over 14 compared rows; outcome 100.0% over 14 simulated rows.

Cost of the simulated rows: recorded $0.115625, replayed (current arm) $0.112430. Per app (recorded / replayed): agent-app $0.115625 / $0.112430.

Guard spend unknown for 14 row(s) (the export carries no `guard_cost_usd` for them); nothing was subtracted, so any guard spend inside their recorded cost still shows as a cost delta.

> **Warning:** baseline agreement is only 42.9% across 14 compared rows (below the 90% threshold). Treat the headline diff as noisier than usual -- see spec §7 for causes.

## Headline

requests: 14 &middot; route_changed: 0 &middot; newly_rejected: 0 &middot; newly_served: 0

| metric | current | proposed | delta |
|---|---|---|---|
| cost_usd | 0.11243 | 0.11243 | 0 |
| cost_usd (both routed) | 0.11243 | 0.11243 | 0 |
| latency_ms p50 | 120 | 120 | 0 |
| latency_ms p95 | 120 | 120 | 0 |
| quality_mean | 0.5 | 0.5 | 0 |
| onprem_share | 1 | 1 | n/a |
| overflow_hops | 0 | 0 | 0 |

## New rejections

None.

## Moves

None.

## By app

### agent-app

requests: 14 &middot; route_changed: 0 &middot; newly_rejected: 0 &middot; newly_served: 0

| metric | current | proposed | delta |
|---|---|---|---|
| cost_usd | 0.11243 | 0.11243 | 0 |
| cost_usd (both routed) | 0.11243 | 0.11243 | 0 |
| latency_ms p50 | 120 | 120 | 0 |
| latency_ms p95 | 120 | 120 | 0 |
| quality_mean | 0.5 | 0.5 | 0 |
| onprem_share | 1 | 1 | n/a |
| overflow_hops | 0 | 0 | 0 |

## By workload

### (untagged)

requests: 14 &middot; route_changed: 0 &middot; newly_rejected: 0 &middot; newly_served: 0

| metric | current | proposed | delta |
|---|---|---|---|
| cost_usd | 0.11243 | 0.11243 | 0 |
| cost_usd (both routed) | 0.11243 | 0.11243 | 0 |
| latency_ms p50 | 120 | 120 | 0 |
| latency_ms p95 | 120 | 120 | 0 |
| quality_mean | 0.5 | 0.5 | 0 |
| onprem_share | 1 | 1 | n/a |
| overflow_hops | 0 | 0 | 0 |

## Latency and quality sources

### current
- latency: {'observed': 14}
- quality: {'tier_default': 14}
### proposed
- latency: {'observed': 14}
- quality: {'tier_default': 14}

## Excluded rows

| reason | count |
|---|---|
| before_since | 0 |
| cache_hit | 0 |
| missing_features | 0 |
| missing_routing_tokens | 0 |
| unknown_app | 0 |
| unknown_status | 0 |
