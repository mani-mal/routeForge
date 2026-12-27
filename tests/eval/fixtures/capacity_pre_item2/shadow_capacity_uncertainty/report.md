> **Simulation only.** Nothing in this report has been applied. It predicts the first routing
> decision of recorded requests under the proposal, plus deterministic context-window overflow
> re-selection predicted from each endpoint's declared context window, using the real
> eligibility and routing code and a frozen snapshot of signals. Each row's recorded open
> circuits and recorded failed attempts are replayed as recorded, in both arms. It does not
> model other failover, escalation, breaker state or caching.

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

## Shadow prices

> **What each constraint costs.** Each row relaxes ONE constraint for one app (or endpoint) and
> replays the same recorded traffic. Nothing is applied. Security constraints are shown as the
> cost of a protection — they are never a recommendation to relax them.

### Operational constraints

| requirement | scope | rows | route changed | rejections avoided | newly rejected | cost saved/day (or Δcost both-routed) | Δquality | Δp50 ms | on-prem share (baseline→relaxed) |
|---|---|---|---|---|---|---|---|---|---|
| allowed_tiers | app:big | 60 | 20 | 0 | 0 | 0.00056/day | -0.083333 | 0 | 0→0.333333 |
| allowed_tiers | app:few | 6 | 2 | 0 | 0 | 4.9e-05/day | -0.083333 | 0 | 0→0.333333 |

### Cost of protection

| requirement | scope | rows | route changed | rejections avoided | newly rejected | cost saved/day (or Δcost both-routed) | Δquality | Δp50 ms | on-prem share (baseline→relaxed) | label |
|---|---|---|---|---|---|---|---|---|---|---|
| residency | app:safe | 45 | 30 | 0 | 0 | 0.01197/day | 0 | 0 | 1→0.333333 | price of a protection — not a recommendation |

Relaxing a constraint can newly reject a row: a wider allowed set can lift the target to the risk floor, and the budget fallback never goes below the floor.

### Ranges

`[lo, hi]` is the 90% range of the figure before it: sampling variability only (see "Uncertainty ranges").

| requirement | scope | rows | cost saved/day (or Δcost both-routed) | rejections avoided | newly rejected | route changed | label |
|---|---|---|---|---|---|---|---|
| residency | app:safe | 45 | 0.01197/day [0.009599, 0.014631] | 0 [0, 0] | 0 [0, 0] | 30 [25, 33] | price of a protection — not a recommendation |
| allowed_tiers | app:big | 60 | 0.00056/day [0.000421, 0.000722] | 0 [0, 0] | 0 [0, 0] | 20 [15, 26] |  |
| allowed_tiers | app:few | 6 | insufficient data (n = 6) |  |  |  |  |

A count that is the same in every resample shows one value as its range (`[0, 0]` for a count of 0) at any sample size; that is not certainty, and a count of 0 is not zero risk.

A relaxation scoped to one application is resampled as that application's rows; an endpoint-scoped one over every row, with small applications resampled together (`totals_strata` on each entry of `shadow_prices.uncertainty.constraints`). Resampling within strata leaves a total about the `variance_factor` share of its variance (analytic, equal variance assumed, not measured); ranges are not corrected for it.

### Load under each relaxation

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

| requirement | scope | load (baseline in brackets) |
|---|---|---|
| allowed_tiers | app:big | peak 3.3% / avg 0.0% / p95 0.0%, over 100% in 0.0% of 2940 buckets (local-mid, requests_per_minute, 60 s buckets); concurrency not computed for local-mid; demand differs from baseline on local-cheap (baseline: peak 3.3% / avg 0.0% / p95 0.0%, over 100% in 0.0% of 2940 buckets (local-mid, requests_per_minute, 60 s buckets); concurrency not computed for local-mid) |
| allowed_tiers | app:few | peak 3.3% / avg 0.0% / p95 0.0%, over 100% in 0.0% of 2940 buckets (local-mid, requests_per_minute, 60 s buckets); concurrency not computed for local-mid; demand differs from baseline on local-cheap (baseline: peak 3.3% / avg 0.0% / p95 0.0%, over 100% in 0.0% of 2940 buckets (local-mid, requests_per_minute, 60 s buckets); concurrency not computed for local-mid) |
| residency | app:safe | not shown (price of a protection) |

This table shows the load each relaxation would put on endpoints with a stated capacity. It does not change any price and does not change the order of the table above. RouteForge does not know what an endpoint does above a stated limit, so a saving that needs more room than an endpoint was stated to have is shown here as load, not as a lost saving.

Load is not shown for a protection: a protection is never presented as a way to change how loaded an endpoint is (spec §9.4).

Capacity figures are points and carry no range. `--uncertainty` resamples rows as if their order did not matter; capacity depends on when requests arrive, so a resample of rows says nothing about it. Resampling whole blocks of time is not built.

Non-binding: 3 · skipped by cap: 0

## Excluded rows

simulated: 111 &middot; estimated_tokens: 0

| reason | count |
|---|---|
| before_since | 0 |
| cache_hit | 0 |
| missing_features | 0 |
| missing_routing_tokens | 0 |
| unknown_app | 0 |
| unknown_status | 0 |
