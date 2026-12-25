# Roster advisor (B84)

An offline report on the model roster. It **recommends and changes nothing**: it never
onboards, disables, promotes or edits an endpoint. Onboarding stays the only way a model
enters the pool, and removing one is the operator's act. It reads files only (no DB, no
network, no admin call, no serving import; `tests/eval/test_roster_advice.py` checks the
imports), and its output is content-free: endpoint slugs, workload labels and numbers.

```
uv run python scripts/roster_advise.py --export outcomes.ndjson --snapshot snapshot.json \
    --out results/roster [--observations observations.ndjson] [--candidates candidates.json] \
    [--min-samples 50] [--now YYYY-MM-DD] [--seed 0]
```

Writes `roster_advice.json` (schema `routeforge.roster-advice/v1`) and `report.md`. Same
inputs give byte-identical output. Exit 2 means an input failed to load or validate.

## Inputs

| Input | Source | Used for |
|---|---|---|
| `--export` | `GET /admin/outcomes/export` | served rows per (endpoint, workload): latency, tokens, cost, `eligible`, attempts |
| `--snapshot` | `GET /admin/config-snapshot` | prices, eligibility class (placement, region, retention, raw-sensitive), calibrated quality, `pricing.yaml` dates |
| `--observations` (optional) | a dump of the `endpoint_observations` table, NDJSON or a JSON array of `{ts, model, outcome, latency_ms}` | latency and error drift (there is no export endpoint for it; dump the table) |
| `--candidates` (optional) | operator-written | shadow-trial candidates |

Candidates file (`routeforge.roster-candidates/v1`): `candidates: [{model, price_input,
price_output, region, prompt_retention, provider: onprem|cloud (default cloud),
accepts_raw_sensitive (optional)}]`. Other keys, including free text, are dropped.
RouteForge never fetches anything about a candidate.

## What it reports

**Dominated endpoints.** Endpoint B is flagged for a workload when endpoint A:
- is in the **same eligibility class** (placement `onprem`/`cloud`, region, prompt
  retention, raw-sensitive declaration), so an on-prem endpoint is never compared with a
  cloud one;
- was in the recorded `eligible` set of at least 95% of B's served rows for that workload
  (so policy, residency and per-app restrictions would have let A serve B's traffic);
- has at least `--min-samples` served rows, as does B;
- costs no more per 1M tokens (list price at the workload's pooled prompt/completion mix);
- has p50 latency whose 95% order-statistic (distribution-free) interval upper bound is
  below B's lower bound (a point-estimate win with overlapping intervals is not flagged),
  and, when both have at least 200 rows, the same for p95. The ranks are exact binomial up
  to 1,000 rows and a normal approximation above, so cost is one sort.
  Below 200 rows p95 is not used and the evidence says `p95 not compared (n<200)`;
- has an error rate that is not clearly worse (Wilson 95%: A's lower bound is not above B's
  upper bound) **and** at most 2 points above B's at the point estimate; and
- where both carry a calibrated quality for the workload, A's lower bound is at least B's
  score. Otherwise `quality` is listed under `measures_not_compared`.

`dominated.endpoints` rolls up which endpoints are dominated in every workload they have
enough samples for. Workloads with too few samples were not assessed and are named under
`unassessed_workloads`.

`unknown` is never an equal class: an endpoint (or candidate) whose region, retention or
raw-sensitive declaration is unknown is not compared with anything.

**Validation.** A malformed export or observation record (non-object outcome, missing or
bad `ts`/`model`/`outcome`, wrong-typed `prompt_tokens`, `cost_usd`, `eligible`, ...) or
snapshot section (missing keys, invalid `as_of`) fails with the line and field, exit 2.
`--skip-malformed` skips and counts bad records instead (`inputs.skipped_malformed`).
Endpoint and workload labels that are not plain slugs are dropped and counted
(`inputs.dropped_labels`). A row whose status is not `ok` counts as an error for its
chosen hop. Workload/endpoint pairs below the minimum are listed under
`insufficient_samples`.

**Drift** (first third of the window vs the last third, by time):
- price staleness: `as_of` older than `pricing_stale_days`, or undated (onboarded rows
  carry no price date);
- realised cost: recorded cost per 1M tokens moved by 10% or more (can be a price change or
  a change of token mix; the text says so);
- latency: p50 up by 20% or more with the intervals separated;
- error rate: up by 5 points or more with the Wilson intervals separated.
Latency and error drift use the observations dump when given, else the outcome rows.
Segments need at least `max(5, min_samples/2)` rows, else they go under `not_assessed`.

**Shadow-trial candidates.** For a workload, a candidate not already onboarded is listed
when its declared class matches the class of the reference endpoint (the cheapest
non-dominated endpoint in that class with enough samples) and it undercuts that reference
by 30% or more at the workload's mix; or when most of the workload's traffic is on a
dominated endpoint and the candidate costs no more than the reference. Quality is unknown by
construction; a trial establishes it.

## Rulings (and what each costs if wrong)

| Ruling | Why | Cost if wrong |
|---|---|---|
| Minimum 50 served rows per (endpoint, workload), `--min-samples` to change | Enough for a p50 interval; thinner than that the interval says little | Too low: noisy flags. Too high: real dominance goes unreported on thin workloads. Both are visible under `insufficient_samples`. |
| p95 joins a dominance claim only with 200+ rows each, using an order-statistic interval | At n=50 the p95 is the 3rd-largest value and a bootstrap of it would be anti-conservative; the order-statistic interval widens to the sample maximum instead | Dominance on thin workloads rests on p50 alone (stated as `p95 not compared (n<200)`), so a tail-latency regression can be missed |
| Dominance holds at the interval for latency (A's upper < B's lower) | The brief: not at the point | Misses real but small latency gaps |
| Error rate: not clearly worse (Wilson) AND at most 2 points above B at the point estimate | A 0-error endpoint can never be robustly better than another at n=50, so separation would make every healthy roster undominatable; the point margin stops a visibly worse endpoint passing on wide intervals | May miss a dominance where A is slightly less reliable but far cheaper and faster |
| Malformed input fails (exit 2); `--skip-malformed` opts in to counting | A silently skipped record biases every figure | With the flag, skipped records are only counted, not re-examined |
| `unknown` never equals `unknown` for a class | An undeclared value proves nothing about eligibility | Endpoints that never declared region/retention are never compared or recommended against |
| Same class means all four declared fields equal | Safest reading of "same eligibility class" | Misses a cross-class dominance where a stricter-class endpoint is cheaper than a looser one. A lost recommendation, never a privacy breach. |
| Cost is list price at the workload's pooled token mix | Deterministic, comparable across endpoints, no sampling noise | Ignores cached-input discounts and billed-vs-list differences |
| Quality compared only when both endpoints are calibrated for the workload | No counterfactual quality otherwise | A dominated-looking endpoint may be better on quality; the report says quality was not compared |
| Latency is the request's recorded wall time | The export has no per-hop latency | Failover time inflates the endpoint that was tried second |
| Error = a recorded attempt that was not the served hop | Attempts are in the export; backend error text is not read | Counts a retry as an error |
| Drift segments are the first and last third of the data window | Simple, and the middle third is a buffer against a gradual change | A change in the middle third only is missed |
| Shadow saving threshold 30% | A smaller saving rarely repays a trial | Too high: misses modest wins. Too low: trial spam |
| Reference date is the snapshot's `generated_at` (override `--now`) | Output stays deterministic; no clock read | A stale snapshot understates price age |

## Limits (printed in every report)

Fixed-feature replay only: the figures describe traffic the router already routed, and the
router's own choices confound the comparison. No counterfactual quality unless calibrated.
Declarations are an operator's record; RouteForge cannot verify them. An endpoint may be
kept for failover, a risk floor or another application's policy that the export does not
show. Treat every item as a prompt to check, not a verdict.
