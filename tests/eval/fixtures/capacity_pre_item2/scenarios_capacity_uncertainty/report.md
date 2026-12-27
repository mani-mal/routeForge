> **Simulation only.** Nothing in this report has been applied. It predicts the first routing
> decision of recorded requests under the proposal, plus deterministic context-window overflow
> re-selection predicted from each endpoint's declared context window, using the real
> eligibility and routing code and a frozen snapshot of signals. Each row's recorded open
> circuits and recorded failed attempts are replayed as recorded, in both arms. It does not
> model other failover, escalation, breaker state or caching.

# Scenario comparison: Golden options

111 rows simulated, 3 scenario(s), one shared current arm.

## Baseline agreement

**Baseline agreement: 13.5%** over 111 compared rows.

⚠ **Warning:** below the 90% threshold. Every scenario row below rests on a replay that disagrees with the record this often.

Per app: big 0.0% ⚠ · few 0.0% ⚠ · safe 33.3% ⚠

**Outcome agreement: 100.0%** over 111 simulated rows (routed or rejected, against each row's recorded status).

Per app (outcome): big 100.0% · few 100.0% · safe 100.0%

Cost of the simulated rows: recorded $0.000000, replayed (current arm) $0.056764. Per app (recorded / replayed): big $0.000000 / $0.018128 · few $0.000000 / $0.001691 · safe $0.000000 / $0.036945.

## Comparison

| scenario | Δcost/day USD | Δcost USD | route changed | newly rejected | newly served | Δp50 ms | Δp95 ms | Δquality | on-prem share (current→proposed) | overflow hops | affected apps | peak / avg load (proposed) |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| no-change | 0 [0, 0] | 0 [0, 0] | 0 [0, 0] | 0 [0, 0] | 0 [0, 0] | 0 [0, 0] | 0 [0, 0] | 0 [0, 0] | 0.405405→0.405405 | 0 | none | peak 3.3% / avg 0.0% / p95 0.0%, over 100% in 0.0% of 2940 buckets (local-mid, requests_per_minute, 60 s buckets); concurrency not computed for local-mid |
| drop-mid | -0.014184 [-0.017258, -0.011441] | -0.02895 [-0.035224, -0.02335] | 30 [25, 33] | 0 [0, 0] | 0 [0, 0] | 0 [0, 0] | 0 [0, 0] | -0.067568 [-0.074324, -0.056306] | 0.405405→0.405405 | 0 | safe | peak 6.6% / avg 0.1% / p95 0.0%, over 100% in 0.0% of 2940 buckets (local-cheap, tokens_per_minute, 60 s buckets) |
| half-tokens | -0.014641 [-0.016011, -0.013075] | -0.029882 [-0.032679, -0.026685] | 15 [10, 20] | 0 [0, 0] | 0 [0, 0] | 0 [0, 0] | 0 [0, 0] | -0.033784 [-0.045045, -0.022523] | 0.405405→0.405405 | 0 | safe | peak 3.3% / avg 0.0% / p95 0.0%, over 100% in 0.0% of 2940 buckets (local-mid, requests_per_minute, 60 s buckets); concurrency not computed for local-mid |

Listed in file order. RouteForge does not rank or recommend scenarios.

Cost columns compare only the rows routed in both arms. A row a scenario newly rejects is counted under "newly rejected", never as a saving.

Peak load is the proposed arm's most loaded stated limit and the endpoint it is on: its largest bucket, then its average over the whole window, then the share of the window's buckets in which it is above 100%. A peak is a maximum over buckets, endpoints and limits, so read it with the average and the share. It is listed in file order like every other column: a lower figure does not make a scenario the one to choose.

A count that is the same in every resample shows one value as its range (`[0, 0]` for a count of 0) at any sample size; that is not certainty, and a count of 0 is not zero risk.

## Uncertainty ranges

> **Ranges show sampling variability only.** Each range is a percentile interval from
> resampling the recorded rows with replacement, within each application (applications with
> fewer than `--min-rows` rows are resampled together for the totals), under this replay
> model. It does not include replay model error (first-decision replay, frozen signals,
> predicted overflow), the error of the admission estimate for rows with no backend token
> count, inputs that were not recorded, or future traffic shift. Replay gives each endpoint
> one latency, so a latency range reflects only which endpoints the resampled rows used. A
> narrow range on a biased replay is still biased.

90% percentile intervals from 40 bootstrap resamples of the simulated rows, drawn with replacement within each application (applications with fewer than 30 rows are resampled together for the totals) (seed 0). Both arms, and every scenario or relaxation, use the same resampled rows. A bucket with fewer than 30 rows gets no range.

0 of 111 simulated rows have no backend token count (`estimated_token_rows`): replay sizes and prices them from RouteForge's own estimate, the same in every resample.

Totals strata: 2 application(s) resampled on their own and 1 with fewer than 30 rows resampled together (6 rows); the smallest stratum has 6 rows. Resampling within strata leaves the totals about 0.972973 of their variance (analytic, equal variance assumed, not measured); ranges are not corrected for it.

In the table above, `[lo, hi]` after a figure is its range. A range is not a ranking: overlapping ranges do not make two scenarios equal, and separate ranges do not make one of them the one to choose.

- **no-change** -- Quality uncertainty covers 0 of 111 routed rows in the current arm and 0 of 111 in the proposed arm; the rest use a point prior.
- **drop-mid** -- Quality uncertainty covers 0 of 111 routed rows in the current arm and 0 of 111 in the proposed arm; the rest use a point prior.
- **half-tokens** -- Quality uncertainty covers 0 of 111 routed rows in the current arm and 0 of 111 in the proposed arm; the rest use a point prior.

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

Capacity figures are points and carry no range. `--uncertainty` resamples rows as if their order did not matter; capacity depends on when requests arrive, so a resample of rows says nothing about it. Resampling whole blocks of time is not built.

Current arm peak load (the same for every scenario): peak 3.3% / avg 0.0% / p95 0.0%, over 100% in 0.0% of 2940 buckets (local-mid, requests_per_minute, 60 s buckets); concurrency not computed for local-mid.

## Assumptions

- **half-tokens** -- token_scale: *=0.5; rows whose saturated complexity was estimated from scaled prompt tokens: 37

## Scenario: no-change

requests: 111 &middot; route_changed: 0 &middot; newly_rejected: 0 &middot; newly_served: 0

| metric | current | proposed | delta |
|---|---|---|---|
| cost_usd | 0.056764 | 0.056764 | 0 |
| cost_usd (both routed) | 0.056764 | 0.056764 | 0 |
| latency_ms p50 | 500 | 500 | 0 |
| latency_ms p95 | 500 | 500 | 0 |
| quality_mean | 0.716216 | 0.716216 | 0 |
| onprem_share | 0.405405 | 0.405405 | n/a |
| overflow_hops | 0 | 0 | 0 |

### Ranges

| figure | point | 90% range |
|---|---|---|
| cost_usd current | 0.056764 | 0.050069 to 0.062829 |
| cost_usd proposed | 0.056764 | 0.050069 to 0.062829 |
| cost_usd delta | 0 | 0 to 0 |
| cost_usd (both routed) current | 0.056764 | 0.050069 to 0.062829 |
| cost_usd (both routed) proposed | 0.056764 | 0.050069 to 0.062829 |
| cost_usd (both routed) delta | 0 | 0 to 0 |
| route_changed | 0 | 0 to 0 |
| route_changed_share | 0 | 0 to 0 |
| newly_rejected | 0 | 0 to 0 |
| newly_rejected_share | 0 | 0 to 0 |
| newly_served | 0 | 0 to 0 |
| newly_served_share | 0 | 0 to 0 |
| latency_ms p50 current | 500 | 500 to 500 |
| latency_ms p50 proposed | 500 | 500 to 500 |
| latency_ms p50 delta | 0 | 0 to 0 |
| latency_ms p95 current | 500 | 500 to 500 |
| latency_ms p95 proposed | 500 | 500 to 500 |
| latency_ms p95 delta | 0 | 0 to 0 |
| quality_mean current | 0.716216 | 0.704955 to 0.722973 |
| quality_mean proposed | 0.716216 | 0.704955 to 0.722973 |
| quality_mean delta | 0 | 0 to 0 |
| onprem_share current | 0.405405 | 0.405405 to 0.405405 |
| onprem_share proposed | 0.405405 | 0.405405 to 0.405405 |

newly_rejected is 0 in all 111 rows. That is not zero risk: at the 90% level these rows are consistent with a replayed newly-rejected rate of up to 2.05% (about 1 request in 49), if the rows are independent draws from the same traffic. The bound is one-sided, and it is a bound of the rate under this replay, not of the live rate. Correlated rows, such as the calls of one agent loop, make the true bound larger.

A share of exactly 0 shows `0 to 0` at any sample size; that is not zero risk: `zero_bound` in the JSON is the one-sided upper limit these rows are consistent with if they are independent draws, and it says nothing about a share a policy fixes by construction.

Per-app ranges are in `comparison.json`. Insufficient data: 1 app(s): few (n = 6).

### Moves

None.

### New rejections

None.

Affected apps: none

### Capacity

Peak load: current peak 3.3% / avg 0.0% / p95 0.0%, over 100% in 0.0% of 2940 buckets (local-mid, requests_per_minute, 60 s buckets); concurrency not computed for local-mid; proposed peak 3.3% / avg 0.0% / p95 0.0%, over 100% in 0.0% of 2940 buckets (local-mid, requests_per_minute, 60 s buckets); concurrency not computed for local-mid.

#### azure-gpt-mid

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

#### local-cheap

Requests: current 15, proposed 15. Active buckets (an arrival or a request in service): current 15 of 2940, proposed 15 of 2940.

Service time: current mean 120 ms, longest 120 ms over 15 row(s) (15 recorded); proposed mean 120 ms, longest 120 ms over 15 row(s) (15 recorded).

| limit | arm | stated | peak | avg (window) | avg (active) | buckets over 100% | requests arriving in those buckets | peak bucket | p95 |
|---|---|---|---|---|---|---|---|---|---|
| tokens_per_minute | current | 50000 | 1.0% | 0.0% | 0.8% | 0 of 2940 | 0.0% | 2026-09-20T12:41:00+00:00 | 0.0% |
| tokens_per_minute | proposed | 50000 | 1.0% | 0.0% | 0.8% | 0 of 2940 | 0.0% | 2026-09-20T12:41:00+00:00 | 0.0% |

| demand | arm | peak | avg (window) | avg (active) |
|---|---|---|---|---|
| concurrency | current | 0.002 | 0.00001 | 0.002 |
| concurrency | proposed | 0.002 | 0.00001 | 0.002 |
| requests_per_minute | current | 1 | 0.005102 | 1 |
| requests_per_minute | proposed | 1 | 0.005102 | 1 |
| tokens_per_minute | current | 510 | 2.06633 | 405 |
| tokens_per_minute | proposed | 510 | 2.06633 | 405 |
| output_tokens_per_minute | current | 100 | 0.510204 | 100 |
| output_tokens_per_minute | proposed | 100 | 0.510204 | 100 |

#### local-mid

Requests: current 30, proposed 30. Active buckets (an arrival or a request in service): current 30 of 2940, proposed 30 of 2940.

Service time: current mean 500 ms, longest 500 ms over 30 row(s) (30 replay); proposed mean 500 ms, longest 500 ms over 30 row(s) (30 replay).

**Note:** the current arm's service time on this endpoint is a tier default: no simulated row was served by it alone and the snapshot has no latency signal for it. A tier default is a routing constant, not a service time, so no concurrency figure is computed for this endpoint in this arm. Requests and tokens are counted as usual.

**Note:** the proposed arm's service time on this endpoint is a tier default: no simulated row was served by it alone and the snapshot has no latency signal for it. A tier default is a routing constant, not a service time, so no concurrency figure is computed for this endpoint in this arm. Requests and tokens are counted as usual.

| limit | arm | stated | peak | avg (window) | avg (active) | buckets over 100% | requests arriving in those buckets | peak bucket | p95 |
|---|---|---|---|---|---|---|---|---|---|
| max_concurrency | current | 2 | n/a (no service time: no recorded request or latency signal for local-mid) | n/a | n/a | n/a | n/a | n/a | n/a |
| max_concurrency | proposed | 2 | n/a (no service time: state endpoints.update.local-mid.latency_ms, or latency_ms on its endpoints.add entry) | n/a | n/a | n/a | n/a | n/a | n/a |
| requests_per_minute | current | 30 | 3.3% | 0.0% | 3.3% | 0 of 2940 | 0.0% | 2026-09-21T12:00:00+00:00 | 0.0% |
| requests_per_minute | proposed | 30 | 3.3% | 0.0% | 3.3% | 0 of 2940 | 0.0% | 2026-09-21T12:00:00+00:00 | 0.0% |

| demand | arm | peak | avg (window) | avg (active) |
|---|---|---|---|---|
| concurrency | current | n/a | n/a | n/a |
| concurrency | proposed | n/a | n/a | n/a |
| requests_per_minute | current | 1 | 0.010204 | 1 |
| requests_per_minute | proposed | 1 | 0.010204 | 1 |
| tokens_per_minute | current | 3320 | 23.5969 | 2312.5 |
| tokens_per_minute | proposed | 3320 | 23.5969 | 2312.5 |
| output_tokens_per_minute | current | 100 | 1.02041 | 100 |
| output_tokens_per_minute | proposed | 100 | 1.02041 | 100 |

## Scenario: drop-mid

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

### Ranges

| figure | point | 90% range |
|---|---|---|
| cost_usd current | 0.056764 | 0.050069 to 0.062829 |
| cost_usd proposed | 0.027814 | 0.025673 to 0.030187 |
| cost_usd delta | -0.02895 | -0.035224 to -0.02335 |
| cost_usd (both routed) current | 0.056764 | 0.050069 to 0.062829 |
| cost_usd (both routed) proposed | 0.027814 | 0.025673 to 0.030187 |
| cost_usd (both routed) delta | -0.02895 | -0.035224 to -0.02335 |
| route_changed | 30 | 25 to 33 |
| route_changed_share | 0.27027 | 0.225225 to 0.297297 |
| newly_rejected | 0 | 0 to 0 |
| newly_rejected_share | 0 | 0 to 0 |
| newly_served | 0 | 0 to 0 |
| newly_served_share | 0 | 0 to 0 |
| latency_ms p50 current | 500 | 500 to 500 |
| latency_ms p50 proposed | 500 | 500 to 500 |
| latency_ms p50 delta | 0 | 0 to 0 |
| latency_ms p95 current | 500 | 500 to 500 |
| latency_ms p95 proposed | 500 | 500 to 500 |
| latency_ms p95 delta | 0 | 0 to 0 |
| quality_mean current | 0.716216 | 0.704955 to 0.722973 |
| quality_mean proposed | 0.648649 | 0.648649 to 0.648649 |
| quality_mean delta | -0.067568 | -0.074324 to -0.056306 |
| onprem_share current | 0.405405 | 0.405405 to 0.405405 |
| onprem_share proposed | 0.405405 | 0.405405 to 0.405405 |

newly_rejected is 0 in all 111 rows. That is not zero risk: at the 90% level these rows are consistent with a replayed newly-rejected rate of up to 2.05% (about 1 request in 49), if the rows are independent draws from the same traffic. The bound is one-sided, and it is a bound of the rate under this replay, not of the live rate. Correlated rows, such as the calls of one agent loop, make the true bound larger.

A share of exactly 0 shows `0 to 0` at any sample size; that is not zero risk: `zero_bound` in the JSON is the one-sided upper limit these rows are consistent with if they are independent draws, and it says nothing about a share a policy fixes by construction.

Per-app ranges are in `comparison.json`. Insufficient data: 1 app(s): few (n = 6).

### Moves

| from | to | count |
|---|---|---|
| local-mid | local-cheap | 30 |

### New rejections

None.

Affected apps: safe

### Capacity

Peak load: current peak 3.3% / avg 0.0% / p95 0.0%, over 100% in 0.0% of 2940 buckets (local-mid, requests_per_minute, 60 s buckets); concurrency not computed for local-mid; proposed peak 6.6% / avg 0.1% / p95 0.0%, over 100% in 0.0% of 2940 buckets (local-cheap, tokens_per_minute, 60 s buckets).

#### azure-gpt-mid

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

#### local-cheap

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

#### local-mid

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

## Scenario: half-tokens

requests: 111 &middot; route_changed: 15 &middot; newly_rejected: 0 &middot; newly_served: 0

| metric | current | proposed | delta |
|---|---|---|---|
| cost_usd | 0.056764 | 0.026882 | -0.029882 |
| cost_usd (both routed) | 0.056764 | 0.026882 | -0.029882 |
| latency_ms p50 | 500 | 500 | 0 |
| latency_ms p95 | 500 | 500 | 0 |
| quality_mean | 0.716216 | 0.682432 | -0.033784 |
| onprem_share | 0.405405 | 0.405405 | n/a |
| overflow_hops | 0 | 0 | 0 |

### Ranges

| figure | point | 90% range |
|---|---|---|
| cost_usd current | 0.056764 | 0.050069 to 0.062829 |
| cost_usd proposed | 0.026882 | 0.022808 to 0.030708 |
| cost_usd delta | -0.029882 | -0.032679 to -0.026685 |
| cost_usd (both routed) current | 0.056764 | 0.050069 to 0.062829 |
| cost_usd (both routed) proposed | 0.026882 | 0.022808 to 0.030708 |
| cost_usd (both routed) delta | -0.029882 | -0.032679 to -0.026685 |
| route_changed | 15 | 10 to 20 |
| route_changed_share | 0.135135 | 0.09009 to 0.18018 |
| newly_rejected | 0 | 0 to 0 |
| newly_rejected_share | 0 | 0 to 0 |
| newly_served | 0 | 0 to 0 |
| newly_served_share | 0 | 0 to 0 |
| latency_ms p50 current | 500 | 500 to 500 |
| latency_ms p50 proposed | 500 | 500 to 500 |
| latency_ms p50 delta | 0 | 0 to 0 |
| latency_ms p95 current | 500 | 500 to 500 |
| latency_ms p95 proposed | 500 | 500 to 500 |
| latency_ms p95 delta | 0 | 0 to 0 |
| quality_mean current | 0.716216 | 0.704955 to 0.722973 |
| quality_mean proposed | 0.682432 | 0.671171 to 0.693694 |
| quality_mean delta | -0.033784 | -0.045045 to -0.022523 |
| onprem_share current | 0.405405 | 0.405405 to 0.405405 |
| onprem_share proposed | 0.405405 | 0.405405 to 0.405405 |

newly_rejected is 0 in all 111 rows. That is not zero risk: at the 90% level these rows are consistent with a replayed newly-rejected rate of up to 2.05% (about 1 request in 49), if the rows are independent draws from the same traffic. The bound is one-sided, and it is a bound of the rate under this replay, not of the live rate. Correlated rows, such as the calls of one agent loop, make the true bound larger.

A share of exactly 0 shows `0 to 0` at any sample size; that is not zero risk: `zero_bound` in the JSON is the one-sided upper limit these rows are consistent with if they are independent draws, and it says nothing about a share a policy fixes by construction.

Per-app ranges are in `comparison.json`. Insufficient data: 1 app(s): few (n = 6).

### Moves

| from | to | count |
|---|---|---|
| local-mid | local-cheap | 15 |

### New rejections

None.

Affected apps: safe

### Capacity

Peak load: current peak 3.3% / avg 0.0% / p95 0.0%, over 100% in 0.0% of 2940 buckets (local-mid, requests_per_minute, 60 s buckets); concurrency not computed for local-mid; proposed peak 3.3% / avg 0.0% / p95 0.0%, over 100% in 0.0% of 2940 buckets (local-mid, requests_per_minute, 60 s buckets); concurrency not computed for local-mid.

#### azure-gpt-mid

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
| tokens_per_minute | proposed | 3224 | 20.2252 | 991.033 |
| output_tokens_per_minute | current | 200 | 2.2449 | 110 |
| output_tokens_per_minute | proposed | 200 | 2.2449 | 110 |

#### local-cheap

Requests: current 15, proposed 30. Active buckets (an arrival or a request in service): current 15 of 2940, proposed 30 of 2940.

Service time: current mean 120 ms, longest 120 ms over 15 row(s) (15 recorded); proposed mean 120 ms, longest 120 ms over 30 row(s) (30 recorded).

| limit | arm | stated | peak | avg (window) | avg (active) | buckets over 100% | requests arriving in those buckets | peak bucket | p95 |
|---|---|---|---|---|---|---|---|---|---|
| tokens_per_minute | current | 50000 | 1.0% | 0.0% | 0.8% | 0 of 2940 | 0.0% | 2026-09-20T12:41:00+00:00 | 0.0% |
| tokens_per_minute | proposed | 50000 | 1.6% | 0.0% | 1.0% | 0 of 2940 | 0.0% | 2026-09-21T12:42:00+00:00 | 0.0% |

| demand | arm | peak | avg (window) | avg (active) |
|---|---|---|---|---|
| concurrency | current | 0.002 | 0.00001 | 0.002 |
| concurrency | proposed | 0.002 | 0.00002 | 0.002 |
| requests_per_minute | current | 1 | 0.005102 | 1 |
| requests_per_minute | proposed | 1 | 0.010204 | 1 |
| tokens_per_minute | current | 510 | 2.06633 | 405 |
| tokens_per_minute | proposed | 808 | 5.14048 | 503.767 |
| output_tokens_per_minute | current | 100 | 0.510204 | 100 |
| output_tokens_per_minute | proposed | 100 | 1.02041 | 100 |

#### local-mid

Requests: current 30, proposed 15. Active buckets (an arrival or a request in service): current 30 of 2940, proposed 15 of 2940.

Service time: current mean 500 ms, longest 500 ms over 30 row(s) (30 replay); proposed mean 500 ms, longest 500 ms over 15 row(s) (15 replay).

**Note:** the current arm's service time on this endpoint is a tier default: no simulated row was served by it alone and the snapshot has no latency signal for it. A tier default is a routing constant, not a service time, so no concurrency figure is computed for this endpoint in this arm. Requests and tokens are counted as usual.

**Note:** the proposed arm's service time on this endpoint is a tier default: no simulated row was served by it alone and the snapshot has no latency signal for it. A tier default is a routing constant, not a service time, so no concurrency figure is computed for this endpoint in this arm. Requests and tokens are counted as usual.

| limit | arm | stated | peak | avg (window) | avg (active) | buckets over 100% | requests arriving in those buckets | peak bucket | p95 |
|---|---|---|---|---|---|---|---|---|---|
| max_concurrency | current | 2 | n/a (no service time: no recorded request or latency signal for local-mid) | n/a | n/a | n/a | n/a | n/a | n/a |
| max_concurrency | proposed | 2 | n/a (no service time: state endpoints.update.local-mid.latency_ms, or latency_ms on its endpoints.add entry) | n/a | n/a | n/a | n/a | n/a | n/a |
| requests_per_minute | current | 30 | 3.3% | 0.0% | 3.3% | 0 of 2940 | 0.0% | 2026-09-21T12:00:00+00:00 | 0.0% |
| requests_per_minute | proposed | 30 | 3.3% | 0.0% | 3.3% | 0 of 2940 | 0.0% | 2026-09-22T12:01:00+00:00 | 0.0% |

| demand | arm | peak | avg (window) | avg (active) |
|---|---|---|---|---|
| concurrency | current | n/a | n/a | n/a |
| concurrency | proposed | n/a | n/a | n/a |
| requests_per_minute | current | 1 | 0.010204 | 1 |
| requests_per_minute | proposed | 1 | 0.005102 | 1 |
| tokens_per_minute | current | 3320 | 23.5969 | 2312.5 |
| tokens_per_minute | proposed | 1710 | 8.45646 | 1657.47 |
| output_tokens_per_minute | current | 100 | 1.02041 | 100 |
| output_tokens_per_minute | proposed | 100 | 0.510204 | 100 |

## Excluded rows

| reason | count |
|---|---|
| before_since | 0 |
| cache_hit | 0 |
| missing_features | 0 |
| missing_routing_tokens | 0 |
| unknown_app | 0 |
| unknown_status | 0 |
