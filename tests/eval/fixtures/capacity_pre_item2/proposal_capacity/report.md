> **Simulation only.** Nothing in this report has been applied. It predicts the first routing
> decision of recorded requests under the proposal, plus deterministic context-window overflow
> re-selection predicted from each endpoint's declared context window, using the real
> eligibility and routing code and a frozen snapshot of signals. Each row's recorded open
> circuits and recorded failed attempts are replayed as recorded, in both arms. It does not
> model other failover, escalation, breaker state or caching.

Baseline agreement: model 13.5% over 111 compared rows; outcome 100.0% over 111 simulated rows.

Cost of the simulated rows: recorded $0.000000, replayed (current arm) $0.056764. Per app (recorded / replayed): big $0.000000 / $0.018128 · few $0.000000 / $0.001691 · safe $0.000000 / $0.036945.

> **Warning:** baseline agreement is only 13.5% across 111 compared rows (below the 90% threshold). Treat the headline diff as noisier than usual -- see spec §7 for causes.

## Headline

requests: 111 &middot; route_changed: 30 &middot; newly_rejected: 0 &middot; newly_served: 0

| metric | current | proposed | delta |
|---|---|---|---|
| cost_usd | 0.056764 | 0.027814 | -0.02895 |
| cost_usd (both routed) | 0.056764 | 0.027814 | -0.02895 |
| latency_ms p50 | 500 | 500 | 0 |
| latency_ms p95 | 500 | 500 | 0 |
| quality_mean | 0.716216 | 0.648649 | -0.067568 |
| onprem_share | 0.405405 | 0.405405 | n/a |
| overflow_hops | 0 | 0 | 0 |

## New rejections

None.

## Moves

| from | to | count |
|---|---|---|
| local-mid | local-cheap | 30 |

## By app

### big

requests: 60 &middot; route_changed: 0 &middot; newly_rejected: 0 &middot; newly_served: 0

| metric | current | proposed | delta |
|---|---|---|---|
| cost_usd | 0.018128 | 0.018128 | 0 |
| cost_usd (both routed) | 0.018128 | 0.018128 | 0 |
| latency_ms p50 | 500 | 500 | 0 |
| latency_ms p95 | 500 | 500 | 0 |
| quality_mean | 0.75 | 0.75 | 0 |
| onprem_share | 0 | 0 | n/a |
| overflow_hops | 0 | 0 | 0 |

### few

requests: 6 &middot; route_changed: 0 &middot; newly_rejected: 0 &middot; newly_served: 0

| metric | current | proposed | delta |
|---|---|---|---|
| cost_usd | 0.001691 | 0.001691 | 0 |
| cost_usd (both routed) | 0.001691 | 0.001691 | 0 |
| latency_ms p50 | 500 | 500 | 0 |
| latency_ms p95 | 500 | 500 | 0 |
| quality_mean | 0.75 | 0.75 | 0 |
| onprem_share | 0 | 0 | n/a |
| overflow_hops | 0 | 0 | 0 |

### safe

requests: 45 &middot; route_changed: 30 &middot; newly_rejected: 0 &middot; newly_served: 0

| metric | current | proposed | delta |
|---|---|---|---|
| cost_usd | 0.036945 | 0.007995 | -0.02895 |
| cost_usd (both routed) | 0.036945 | 0.007995 | -0.02895 |
| latency_ms p50 | 500 | 120 | -380 |
| latency_ms p95 | 500 | 120 | -380 |
| quality_mean | 0.666667 | 0.5 | -0.166667 |
| onprem_share | 1 | 1 | n/a |
| overflow_hops | 0 | 0 | 0 |

## By workload

### (untagged)

requests: 111 &middot; route_changed: 30 &middot; newly_rejected: 0 &middot; newly_served: 0

| metric | current | proposed | delta |
|---|---|---|---|
| cost_usd | 0.056764 | 0.027814 | -0.02895 |
| cost_usd (both routed) | 0.056764 | 0.027814 | -0.02895 |
| latency_ms p50 | 500 | 500 | 0 |
| latency_ms p95 | 500 | 500 | 0 |
| quality_mean | 0.716216 | 0.648649 | -0.067568 |
| onprem_share | 0.405405 | 0.405405 | n/a |
| overflow_hops | 0 | 0 | 0 |

## Latency and quality sources

### current
- latency: {'tier_default': 96, 'observed': 15}
- quality: {'tier_default': 111}
### proposed
- latency: {'tier_default': 66, 'observed': 45}
- quality: {'tier_default': 111}

## Excluded rows

| reason | count |
|---|---|
| before_since | 0 |
| cache_hit | 0 |
| missing_features | 0 |
| missing_routing_tokens | 0 |
| unknown_app | 0 |
| unknown_status | 0 |

## Capacity

> **Stated capacity against replayed demand.** Every limit below is a figure the operator
> stated; RouteForge has not measured it and does not manage capacity. Demand is the replayed
> route of each recorded request. A request arrives at its estimated arrival time (the time the
> record was written minus its recorded latency) and is in service from then for its service
> time: requests and tokens are counted in the bucket of arrival, service time in every bucket
> it runs through, and output tokens checked against a stated output-token limit are spread
> evenly over the service time (an assumed constant rate, not a measured one). Service time is
> the request's own recorded latency where replay serves it on the endpoint that served it
> alone; otherwise, where the endpoint's own served calls support it, a straight-line fit of
> their backend time on completion tokens, else that endpoint's mean recorded latency; otherwise
> replay's latency for the endpoint, unless that is only a tier default, which is not a service
> time: no concurrency figure is then computed. A latency the proposal asserts replaces all
> three. A recorded latency is what RouteForge recorded for the whole request, not the backend's
> own time: it includes the time RouteForge spent before and after the backend call and any time
> the request waited in the endpoint's own queue, and for a request that failed over it cannot
> be attributed to one endpoint, so it is not used. So concurrency from recorded requests is the
> number in flight as recorded, waiting included, not the number an idle endpoint would have had
> in service. The window ends when the last recorded request ended; service time that runs past
> it is in no bucket and is reported as a share. A peak is a maximum over buckets: it grows with
> a longer window and with a shorter bucket even for a steady stream, so every peak is printed
> with the average over the whole window and the share of buckets above the limit. Nothing here
> models queueing, batching, autoscaling, the serving engine's real concurrency behaviour, load
> that reaches an endpoint without passing through RouteForge, bursts shorter than a bucket, or
> the load of failover attempts. RouteForge does not know what an endpoint does above a stated
> limit (queue, shed or slow down), so no rejection and no delay is predicted. An export of a
> few buckets says little.

This section reports load against stated limits and proposes no remedy: not more capacity, and not a change to any policy or protection.

Buckets of 60 s. The window is 2940 bucket(s), from the first estimated arrival to the end of the last recorded request (2026-09-20T11:59:00+00:00 to 2026-09-22T12:58:00+00:00); a request arrived in 60 of them; 111 simulated row(s).

`avg (window)` is over every bucket of the window, empty ones included: the time-average. `avg (active)` is over the buckets in which the endpoint had an arrival or a request in service; that count is printed with it.

`p95` is the smallest bucket value that at least 19 in 20 of the window's buckets are at or under (the value at position ceil(0.95 x buckets) of the window's buckets in ascending order, empty ones counted as 0): a value some bucket had, never an interpolation. It sits beside the peak and is not an expected peak.

Where each endpoint's stated limits came from (an explicit `--capacity` file wins per endpoint over the snapshot's declarations): local-cheap: capacity_file, local-mid: capacity_file.

Peak load: current peak 3.3% / avg 0.0% / p95 0.0%, over 100% in 0.0% of 2940 buckets (local-mid, requests_per_minute, 60 s buckets); concurrency not computed for local-mid; proposed peak 6.6% / avg 0.1% / p95 0.0%, over 100% in 0.0% of 2940 buckets (local-cheap, tokens_per_minute, 60 s buckets).

### azure-gpt-mid

Requests: current 66, proposed 66. Active buckets (an arrival or a request in service): current 60 of 2940, proposed 60 of 2940.

Service time: current mean 500 ms, longest 500 ms over 66 row(s) (66 replay); proposed mean 500 ms, longest 500 ms over 66 row(s) (66 replay).

**Note:** the current arm's service time on this endpoint is a tier default: no simulated row was served by it alone and the snapshot has no latency signal for it. A tier default is a routing constant, not a service time, so no concurrency figure is computed for this endpoint in this arm. Requests and tokens are counted as usual.

**Note:** the proposed arm's service time on this endpoint is a tier default: no simulated row was served by it alone and the snapshot has no latency signal for it. A tier default is a routing constant, not a service time, so no concurrency figure is computed for this endpoint in this arm. Requests and tokens are counted as usual.

No limit is stated for this endpoint; demand only.

| demand | arm | peak | avg (window) | avg (active) |
|---|---|---|---|---|
| concurrency | current | n/a | n/a | n/a |
| concurrency | proposed | n/a | n/a | n/a |
| requests_per_minute | current | 2 | 0.022449 | 1.1 |
| requests_per_minute | proposed | 2 | 0.022449 | 1.1 |
| tokens_per_minute | current | 6250 | 38.2058 | 1872.08 |
| tokens_per_minute | proposed | 6250 | 38.2058 | 1872.08 |
| output_tokens_per_minute | current | 200 | 2.2449 | 110 |
| output_tokens_per_minute | proposed | 200 | 2.2449 | 110 |

### local-cheap

Requests: current 15, proposed 45. Active buckets (an arrival or a request in service): current 15 of 2940, proposed 45 of 2940.

Service time: current mean 120 ms, longest 120 ms over 15 row(s) (15 recorded); proposed mean 120 ms, longest 120 ms over 45 row(s) (45 recorded).

| limit | arm | stated | peak | avg (window) | avg (active) | buckets over 100% | requests arriving in those buckets | peak bucket | p95 |
|---|---|---|---|---|---|---|---|---|---|
| tokens_per_minute | current | 50000 | 1.0% | 0.0% | 0.8% | 0 of 2940 | 0.0% | 2026-09-20T12:41:00+00:00 | 0.0% |
| tokens_per_minute | proposed | 50000 | 6.6% | 0.1% | 3.4% | 0 of 2940 | 0.0% | 2026-09-22T12:43:00+00:00 | 0.0% |

| demand | arm | peak | avg (window) | avg (active) |
|---|---|---|---|---|
| concurrency | current | 0.002 | 0.00001 | 0.002 |
| concurrency | proposed | 0.002 | 0.000031 | 0.002 |
| requests_per_minute | current | 1 | 0.005102 | 1 |
| requests_per_minute | proposed | 1 | 0.015306 | 1 |
| tokens_per_minute | current | 510 | 2.06633 | 405 |
| tokens_per_minute | proposed | 3320 | 25.6633 | 1676.67 |
| output_tokens_per_minute | current | 100 | 0.510204 | 100 |
| output_tokens_per_minute | proposed | 100 | 1.53061 | 100 |

### local-mid

Requests: current 30, proposed 0. Active buckets (an arrival or a request in service): current 30 of 2940, proposed 0 of 2940.

Service time: current mean 500 ms, longest 500 ms over 30 row(s) (30 replay); proposed none (no row routed there).

**Note:** the current arm's service time on this endpoint is a tier default: no simulated row was served by it alone and the snapshot has no latency signal for it. A tier default is a routing constant, not a service time, so no concurrency figure is computed for this endpoint in this arm. Requests and tokens are counted as usual.

| limit | arm | stated | peak | avg (window) | avg (active) | buckets over 100% | requests arriving in those buckets | peak bucket | p95 |
|---|---|---|---|---|---|---|---|---|---|
| max_concurrency | current | 2 | n/a (no service time: no recorded request or latency signal for local-mid) | n/a | n/a | n/a | n/a | n/a | n/a |
| max_concurrency | proposed | 2 | 0.0% | 0.0% | 0.0% | 0 of 2940 | n/a | n/a | 0.0% |
| requests_per_minute | current | 30 | 3.3% | 0.0% | 3.3% | 0 of 2940 | 0.0% | 2026-09-21T12:00:00+00:00 | 0.0% |
| requests_per_minute | proposed | 30 | 0.0% | 0.0% | 0.0% | 0 of 2940 | n/a | n/a | 0.0% |

| demand | arm | peak | avg (window) | avg (active) |
|---|---|---|---|---|
| concurrency | current | n/a | n/a | n/a |
| concurrency | proposed | 0 | 0 | 0 |
| requests_per_minute | current | 1 | 0.010204 | 1 |
| requests_per_minute | proposed | 0 | 0 | 0 |
| tokens_per_minute | current | 3320 | 23.5969 | 2312.5 |
| tokens_per_minute | proposed | 0 | 0 | 0 |
| output_tokens_per_minute | current | 100 | 1.02041 | 100 |
| output_tokens_per_minute | proposed | 0 | 0 | 0 |
