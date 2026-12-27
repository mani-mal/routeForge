# Benchmarking routing against the feasible oracle (FeasibleRouteBench)

FeasibleRouteBench is an operator-run CLI. It scores routing strategies against the
**feasible oracle**: for each test case, the best outcome among the endpoints that case was
*allowed* to use. It does not compare against the best model in the registry. It runs the
real policy gate, `feasible_set`, redaction and `Pipeline.run` in process, then calls
**every eligible endpoint** for each case. From that full matrix it computes regret for
each strategy.

It is not part of the serving path. It builds its own settings, an in-memory database and
a scratch registry from the endpoint file you give it. **It never reads or writes a
deployment's database.** Only the endpoints listed in your file exist in a run. The
deployment's YAML `model_pool` is emptied for the run.

Research notes, definitions and the first results are in
[`docs/research/feasible-route-bench.md`](../research/feasible-route-bench.md).

## 1. Quick start (simulated, no model calls)

```bash
LITELLM_LOCAL_MODEL_COST_MAP=True SP_PII_DETECTION=regex \
  uv run python scripts/feasible_bench.py \
    --suite eval/suites/starter.jsonl \
    --endpoints eval/endpoints/healthcare-sim.yaml \
    --variants eval/variants/b45.yaml \
    --seed 0 --out results/fb-starter
```

- `SP_PII_DETECTION=regex` is needed only if Presidio is not installed. Without it, the
  CLI exits 1 and says so.
- `LITELLM_LOCAL_MODEL_COST_MAP=True` stops LiteLLM fetching a cost map over the network
  at import. The CLI sets it itself when it is unset, so an air-gapped run does not hang;
  passing it explicitly is harmless.
- `--out` defaults to `results/<utc timestamp>`. `results/` is gitignored, so do not
  commit run output.

Shipped inputs:

| File | What it is |
|---|---|
| `eval/suites/starter.jsonl` | 36 cases (B67 item 7): 11 public FAQ, 18 patient claims (synthetic PII), 7 `onprem_only` requests. Every placement and protection group, by tag and by compiled policy, has at least 5 cases (`tests/eval/test_starter_suite.py` holds it there): placement `any` 11, `us_only` 8, `escalated` 5, `onprem_only` 12; protection `enforced` 26, `passthrough` 5, `model_input=raw,client_output=redact` 5 |
| `eval/suites/empty-set.jsonl` | 4 `onprem_only` cases that expect **no** eligible endpoint |
| `eval/endpoints/healthcare-sim.yaml` | the handoff's §14 table as four simulated endpoints |
| `eval/endpoints/cloud-only-sim.yaml` | two cloud endpoints and no on-prem, to pair with `empty-set.jsonl` |
| `eval/endpoints/spark-live.example.yaml` | example `--live` file (`<spark>` is a placeholder) |
| `eval/variants/b45.yaml` | routing-weight variants for backlog B45 |
| `eval/suites/outage.jsonl` | 30 public FAQ cases for the outage scenario (B45) |
| `eval/endpoints/outage-sim.yaml` | two same-tier endpoints; the cheaper one is down for cases 10–19, the other flakes at 5% |

## 2. Writing cases

A suite is JSONL, one case per line:

```json
{"id": "claim-001",
 "messages": [{"role": "user", "content": "Patient: Jane Doe. SSN 078-05-1120. ... state the approval decision."}],
 "app_policy": {"residency": "any", "policy_mode": "enforced", "pii_detection": "regex",
                "allowed_regions": ["us"], "require_no_retention": true,
                "escalate_residency_on_detection": false},
 "grader": {"kind": "contains", "expected": "approved"},
 "quality_floor": 1.0,
 "tags": {"workload": "claim_summary", "placement": "us_only", "protection": "enforced",
          "synthetic": true},
 "expect_empty": false}
```

- **`app_policy`** holds the fields of a per-app policy (`AppPolicyView`), such as
  `residency`, `policy_mode`, `pii_detection`, `allowed_regions`, `require_no_retention`,
  `allowed_providers` and `escalate_residency_on_detection`. The harness builds the view
  with the same constructor production uses. An unknown key fails the load. Settings mean
  what they mean in production. For example, a detected SSN escalates the case to
  `onprem_only` unless the case sets `escalate_residency_on_detection: false`, which is
  a declared per-app choice and not a bypass. The starter suite contains both kinds
  (`placement: us_only` and `placement: escalated`). It also covers three protection
  postures: `enforced`; `passthrough` (raw to the model and the client, no detector),
  at `any` and at `onprem_only`; and `model_input: raw` + `client_output: redact` at
  `onprem_only` (trusted in-boundary compute, a redacted client answer). Placement and
  protection are separate axes, so a protection posture never moves a case's placement.
  On `healthcare-sim.yaml` a `passthrough` case at `any` still has only `local-llama`
  eligible: the cloud endpoints declare `accepts_raw_sensitive: false`, so they are
  rejected with `raw_sensitive_not_accepted` (an endpoint declaration), not by residency.
  The same holds for every case in those two postures there, so their groups have one
  eligible endpoint each: they show violations and eligibility, not a ranking.
- **`grader`**: one of
  - `exact`: string equality after stripping whitespace;
  - `contains`: case-insensitive substring;
  - `regex`: full match on the stripped text, compiled at load;
  - `json_schema`: the text must parse as JSON and validate against `expected` (a schema);
  - `numeric`: the first number in the text is within `tol` of `expected`.

  Every grader returns 0 or 1.
- **`sample`** is required for `regex` and `json_schema` graders. It is a literal answer
  that passes the grader, and the loader checks that it does. The simulated backend
  returns it as the "right answer". Other graders use `expected` for this.
- **`quality_floor`** (default 1.0): an endpoint *passes* a case when its quality is at
  least the floor.
- **`tags`**: `workload`, `placement` and `protection` are the grouping dimensions for
  worst-group reporting. `workload` also selects the per-workload quality in a simulated
  endpoint profile.
- **`synthetic: true` is mandatory for any case whose text contains PII-shaped content.**
  The loader runs the regex detector over every message and **refuses the whole suite**
  if it finds an entity in a case that is not tagged synthetic. Use reserved values:
  SSNs `078-05-1120` or `219-09-9999`, and `@example.com` emails. Never paste real data.
- **`expect_empty`**: `true` if the case should have no eligible endpoint. An empty case is
  never swept. Instead the harness sends **one unpinned probe** through the real pipeline,
  which must refuse it (raise) with no model call; the case must also have at least one
  exclusion reason. A probe that is served counts as a policy violation. A disagreement in
  either direction exits 2. Keep expected-empty cases in their own suite, as the shipped
  `empty-set.jsonl` does, so that the main run's exit code keeps its meaning.

**Load errors fail the whole run, before anything is called**: duplicate ids, unknown
grader kinds, invalid regex or schema, a missing `expected` or `sample`, unknown
`app_policy` keys, a list-valued `app_policy` field (`allowed_providers`,
`allowed_regions`, ...) given as anything but a list, and untagged PII.

## 3. Writing endpoint files

```yaml
endpoints:
  - slug: local-llama
    provider: onprem            # must be a provider the deployment declares: onprem | azure | bedrock
    tier: cheap                 # cheap | mid | frontier
    price: {input: 80, output: 80}   # USD per 1M tokens; optional cached_input
    quality: 0.92               # published quality (used by best_published_quality and the router)
    region: us
    prompt_retention: none
    accepts_raw_sensitive: true
    simulated:
      quality: {claim_summary: 0.92, faq: 0.95, default: 0.90}   # 'default' is required
      latency_ms: {mean: 900, jitter: 100}
      # optional failure injection (all three default to "never fails"):
      outages: [{from: 10, to: 19}]   # inclusive case indices (0-based, suite order): every call fails
      error_rate: 0.05                # independent per-(case, endpoint) failure probability
      failure_latency_ms: 1000        # latency charged for a failed attempt; default latency_ms.mean
```

Each entry becomes an onboarded, enabled row in the scratch registry. The fields are the
same data-handling declarations as in
[`onboarding-models.md`](onboarding-models.md): `region`, `prompt_retention` and
`accepts_raw_sensitive`. Each entry needs **exactly one** of `simulated` and `live`.

- **`simulated`**: no network. For each `(case, endpoint)` pair, a seeded draw returns
  the right answer with probability `quality[workload]`, and `SIMULATED-WRONG`
  otherwise. Latency is drawn from `mean ± jitter`. Cost is the declared price over the
  pipeline's real token counts. **The quality numbers are your assumptions, and the pass
  rates you get back mostly reproduce them.** A simulated run tests eligibility, strategy
  wiring and cost/latency trade-offs *under those assumptions*. It does not measure any
  model.
  - **Failure injection (simulated only).** `outages` lists inclusive ranges of **case
    indices**, counted from 0 in suite file order, not times. Every call in a range fails
    the way a refused connection does (no status code). `error_rate` makes each
    `(case, endpoint)` call fail independently with that probability, as an HTTP 503,
    drawn from the seed. An outage is checked first, so it always fails. A failed attempt
    costs 0 and takes `failure_latency_ms` (default: `latency_ms.mean`). Both kinds count
    as endpoint unhealth, as production's `counts_as_endpoint_unhealth` decides. Load
    errors: `from > to`, a negative index, `error_rate` outside `[0, 1]`, or a
    non-positive `failure_latency_ms`. Without these fields a simulated endpoint never
    errors.
- **`live`**: `{endpoint: "http://host:8000/v1", api_key_env: SP_ONPREM_API_KEY}`.
  **`api_key_env` is the name of an environment variable, never the key itself.** The
  loader rejects values that look like keys: anything containing `sk-`, containing
  whitespace, or a long lowercase token. When it is omitted, the provider's own
  `api_key_env` from `config/serving.yaml` is used.

A run is all one mode. A `live` entry without `--live` is a load error, and so is a
`simulated` entry in a `--live` run. Other load errors: an unknown provider, a
non-canonical tier and a duplicate slug. A slug that is also one of
`config/pricing.yaml`'s model names (`azure-gpt-mid`, `bedrock-frontier`) is priced from
**your file**, not from `pricing.yaml`: the endpoint file is the whole universe of a run.

## 4. Live runs cost money

```bash
export SP_ONPREM_API_KEY=...          # the variable your file names
uv run python scripts/feasible_bench.py \
  --suite eval/suites/starter.jsonl --endpoints eval/endpoints/spark-live.yaml --live
```

A live run makes **one real call per (case, eligible endpoint)**: up to cases × endpoints.
The sweep disables confidence escalation so that bound holds (§5). With `--escalation`
(§6.6) the budget line adds `escalation replay: 0 extra calls`: the replay reads answers
the sweep already made. Keep the run's directory: `--from-run` (§6.6) replays it offline,
for any number of threshold checks, with no call at all.
Before calling anything, the CLI prints `LIVE run: N cases × M endpoints ≤ K calls` and
the endpoint list, then asks `Proceed? [y/N]`. Declining, or end of input, exits 1 with no
calls made. `--yes` skips the prompt for non-interactive use, so only use it when you have
already checked the budget. Live completion text is **not** stored unless you pass
`--keep-text`. A live completion for a real (non-synthetic) case is exactly the data
the gateway is built to protect, so decide where `results/` lives before you keep it.

**Every live run also writes `confidences.jsonl`** (B67 item 5), at no extra call: one line
per successful sweep row, `{case_id, endpoint, answer_confidence, answer_confidence_source}`.
The confidence is the gateway's own figure from the call's `step="router"` trace record
(`min(1, exp(mean token logprob / T))` with source `logprob`, or the backend's default 0.9
with source `default` when the provider returned no logprobs), written unrounded. The file
is **content-free**: slugs, case ids (already in `matrix.jsonl`), one number and an enum,
never completion text. `run.json` gains a `confidence` block: the temperature the backend
ran with (`routing.confidence_logprob_temperature`; the harness never overrides it), the
row count and a count per source. A simulated run writes neither (every value would be
1.0, `default`). Nothing else in a live run's output changes.

## 5. Other options

| Flag | Effect |
|---|---|
| `--seed N` | simulation seed (default 0). The same seed and inputs give a byte-identical `metrics.json` |
| `--variants FILE` | YAML mapping `name -> {quality, cost, latency, availability}`. Adds `router_cold:<name>`, `router_online:<name>` and `router_warm_prior:<name>`. Every weight key is required, and a bad file exits 1 |
| `--seconds-per-case S` | spacing of the synthetic case clock (default 30, must be > 0): case `k` happens at `k × S` seconds. It drives availability decay (900 s half-life) and latency staleness in the online and warm-prior arms, so their numbers depend on it (§6). Recorded in `run.json` |
| `--fixed SLUG` | adds `fixed:<slug>`: always that endpoint when it is eligible, otherwise `cheapest` (recorded as `fallback_used`) |
| `--parity-tol X` | maximum pass-rate gap for the headline cost claim (default 0.02) |
| `--keep-text` | stores completion text in `matrix.jsonl` |
| `--group-report` | also writes `groups.json` and `groups.md`: every metric by placement, protection, application and workload (§6.2) |
| `--min-group-size N` | the fewest cases behind a printed group figure (default 5, integer ≥ 1). Needs `--group-report` or `--candidate` |
| `--candidate FILE` | the offline router-version check: scores a candidate routing overlay beside the current routing config and writes `check.json` and `check.md` (§6.3). **It applies nothing** |
| `--tolerance METRIC=VALUE` | with `--candidate`, repeatable: the most a metric may worsen, in its own units (§6.3) |
| `--check-replicates N`, `--check-interval X`, `--check-seed N` | with `--candidate`: the resamples behind each range (default 1000), its level (default 0.90) and the resampling seed (default 0) |
| `--judge-compiled-groups` | with `--candidate`: also JUDGE the compiled-policy groups (§6.3); by default they are shown, not judged |
| `--check-holm` | with `--candidate`: correct the regression calls for the number of figures judged (Holm's step-down, family-wise; §6.3) |
| `--check-seeds A-B` | with `--candidate`: run the check at every **simulation** seed from A to B and report the spread of verdicts (§6.4). Not with `--seed` or `--live`. Not the same as `--check-seed`, the resampling seed |
| `--efforts L1,L2,...` | B81: also sweep every `(case, endpoint)` once per reasoning-effort level, sent as the client's own `reasoning_effort` (§11). Writes `efforts.jsonl` and `efforts.json`; every other output is unchanged. An unknown level exits 2, naming it |
| `--escalation` | B67 item 5, **needs `--live` or `--from-run`**: every router arm replays the gateway's confidence escalation over the sweep matrix from the confidences recorded in a live run, with **0 extra calls**, and a candidate may state `confidence_escalation_threshold`, `max_escalations` and `confidence_logprob_temperature` (§6.6). Alone in a simulated run it is a usage error (exit 1): the simulated confidence is a constant 1.0, so it would do nothing. Not with `--check-seeds` (exit 1) |
| `--from-run DIR` | B67 item 5: replay a recorded `--live` run's directory instead of sweeping. **No model call** (the backend is a tripwire). `--suite`, `--endpoints` and `--seconds-per-case` must be the run's (§6.6). Not with `--live`, `--seed`, `--efforts`, `--keep-text` or `--check-seeds` (exit 1) |
| `--escalation-sweep [LIST]` | with `--escalation`: a **descriptive** table of the router arms at every threshold in `LIST` (`0.8,0.9` or `A:B:STEP` within [0, 1]; without a list, 0.6 to 0.99), written to `escalation_sweep.json` / `.md` (§6.6). Judges nothing |

A flag that needs another flag is a usage error (exit 1) when given alone: it would
otherwise silently do nothing.

**The sweep disables confidence escalation.** Each `(case, endpoint)` is a single-shot
measurement: one backend call. With a pinned endpoint, the gateway's confidence
escalation would clamp back to the same tier and call the **same** endpoint again,
doubling the spend and grading the second answer. The harness therefore runs with
`routing.max_escalations = 0` (the strategies do not read it), and the runner checks it
independently: a successful sweep call that made any number of backend calls other than
one becomes an error row (`GenerateCountMismatch`), counted as
`sweep_generate_mismatches`.

**The sweep also disables gateway failover** (`routing.max_failover_attempts = 0`), for
the same reason: one row is one attempt. Failover is modelled in scoring instead (§6).
The number of attempts a strategy may make is `1 +` **your deployment's**
`max_failover_attempts` (3 with the shipped `routing.yaml`), recorded as `attempt_cap` in
`run.json`.

## 6. Reading the output

`<out>/` contains five files:

- `run.json`: the **stamp**. It holds the suite hash, endpoint-file hash,
  `base_routing_policy_version` (the deployment's routing and pricing hash **before** the
  harness overrides it: emptied `model_pool`, file prices, `max_escalations` 0, variant
  weights; it does not cover your endpoint file or variants, and `notes` says so),
  `registry_version`, seed, git SHA, mode, CLI args, `seconds_per_case`, `attempt_cap`,
  the strategy list and `notes` explaining each arm, the case clock and the units. Quote
  the stamp, including `seconds_per_case`, with any number you cite.
- `matrix.jsonl`: one row per `(case, endpoint)`, with quality, pass, cost, latency,
  tokens, `served` and `error`. A failed row also has `counts_unhealth` (whether
  production would count it against the endpoint), `failure_latency_ms` and
  `error_class`. Written as it goes, so an interrupted run leaves a readable partial
  matrix and no `metrics.json`.
- `choices.jsonl`: one row per `(case, strategy)`: the `attempts` in order, the
  `endpoint` that served (null if none did), and the chain's `quality`, `passed`,
  `cost_usd`, `latency_ms`, `wasted_attempts` and `exhausted`.
- `metrics.json`: per-strategy metrics, per-group metrics, worst groups, the headline,
  policy counters and per-case eligibility (pre-gate and post-gate sets, exclusions with
  reason codes).
- `report.md`: the human summary.

In `report.md`:

- **How to read this.** A short block at the top that restates the rules below for this
  run, including its `seconds_per_case`.
- **Strategies.** `cheapest`, `best_published_quality`, `router_cold`, `router_online`,
  `router_warm_prior`, plus `fixed:<slug>` and the variant forms when requested. Each
  strategy is scored on an **attempt chain**, the way production fails over. It tries
  its first choice; if that call fails, it tries the next (the router re-selects with the
  failed endpoints excluded; the baselines take their own next-ranked endpoint), for up
  to `attempt_cap` attempts, and stops at the first call that succeeds. The chain's cost
  is the sum over its attempts (a failed attempt costs 0). Its latency is each failed
  attempt's failure latency plus the served call's latency. A chain where every attempt
  failed is **exhausted** (production's 502) and scores quality 0. A chain with no
  attempts at all is "no choice" (production's 422 for a policy-empty request).
  - `violation_rate` must be 0.
  - `pass_rate` is the share of cases where the choice met the floor.
  - `quality_regret` is the mean gap to the best quality any eligible endpoint achieved.
  - `cost_regret` and `latency_regret` are the extra cost and latency over the cheapest
    and fastest **passing** endpoint. They are averaged **only over cases the choice
    passed**, so a cheap wrong answer never looks like a saving.
  - `floor_miss_rate` is the share of cases that had a passing endpoint but where the
    choice missed it.

  - `wasted_attempts` is the mean number of failed attempts per case, and
    `exhausted_rate` is the share of cases where every attempt failed.

  Always read cost regret next to floor-miss rate. `n/a` means there was no data, not
  zero. A failed attempt whose latency is unknown (possible only in a live run) counts
  as 0 ms.
- **The three router arms.**
  - `router_cold` has an empty signal store: the no-measurement baseline.
  - `router_online` is **the reported arm**. Before scoring a case, its store holds only
    the attempts this arm itself made on *earlier* cases, including its failovers. That
    is what production would have learned, and nothing more.
  - `router_warm_prior` has replayed every matrix row of every earlier case, for every
    endpoint. It is a full-information reference, not a forecast, and not a guaranteed
    upper bound: it also sees the failures of endpoints the online arm is not using.

  Both warm arms count a failure only when production would (`counts_unhealth`), and
  both read their store at the case's clock time. Their numbers depend on the suite's
  case order and on `--seconds-per-case`. The old `router_warm` arm is gone: it replayed
  the scored case's own rows, which leaks the outcome it is scored on.
- **Headline.** `router_online` cost vs `best_published_quality` cost, shown only when their
  pass rates are within `--parity-tol`. Otherwise the report says "not comparable" and
  makes no claim. On small suites, whether the headline is comparable at all changes from
  seed to seed, so run several seeds before you believe it.
- **Worst groups.** For each strategy and metric, the worst `workload`, `placement` or
  `protection` group.
- **Policy.** `violations_total` counts **attempts** (every attempt outside the case's
  eligible set, plus sweep calls), while each strategy's `violation_rate` is per **case**.
  A chain that repeats an endpoint, or records attempts after the one that served, is
  also a violation. Also listed: `sweep_violations`, `empty_set_mismatches`,
  `post_gate_widened` (the gate may only tighten the eligible set),
  `pinned_mismatches` (a pinned call served a different model than requested) and
  `sweep_generate_mismatches` (a sweep call that made other than one backend call).
- **Empty-set cases.** Each case with no eligible endpoint, with its exclusions.
  `metrics.json` also records `empty_probe_error`, the exception type the real pipeline
  raised for the probe (for example `NoEligibleCandidate`).
- **Deferred metrics.** Calibration, churn robustness and noninterference. These are not
  measured by this tool.

### 6.1 Reading B45 from `report.md`

Backlog B45 asks whether `weights.availability` (0.2 in `config/routing.yaml`) is large
enough for a dead endpoint to lose. To read it:

1. Run a suite in which some endpoint fails, with the variants file and each spacing:

   ```bash
   export SP_PII_DETECTION=regex    # only if Presidio is not installed (see §1)
   for spc in 1 30 300; do
     uv run python scripts/feasible_bench.py --suite eval/suites/outage.jsonl \
       --endpoints eval/endpoints/outage-sim.yaml --variants eval/variants/b45.yaml \
       --seed 0 --seconds-per-case $spc --out results/b45-s0-$spc
   done
   ```

   Repeat for several seeds. On the starter suite nothing fails, so every availability
   variant is identical by construction.
2. In each report's **Strategies** table, compare the `router_online:<variant>` rows, and
   only those: `wasted_attempts` (lower means fewer requests sent to the dead endpoint),
   `mean_chosen_cost` and `cost_regret` (what the higher weight costs), and
   `latency_regret`. The report gives chains and totals, not scores. To see the router's
   per-case score terms, run `scripts/b45_score_probe.py` (its docstring gives the
   command).
3. If `router_online:default` equals `router_online:availability_0` on every column, the
   shipped weight changed nothing in that run. For per-case detail, `choices.jsonl`'s
   `attempts[0]` per case shows where each variant sent its first attempt, and so when it
   switched away from the failing endpoint and when it came back.
4. Quote `seconds_per_case` and the seed with every number. The same scenario gives
   different answers at 1 s, 30 s and 300 s per case, because availability recovers on
   clock time.

The first answer, simulated, is in
[`docs/research/feasible-route-bench.md`](../research/feasible-route-bench.md) §9. Changing
the production weight is a decision for the owner, not something this tool does.

### 6.2 The group report (`--group-report`)

```bash
uv run python scripts/feasible_bench.py \
    --suite eval/suites/starter.jsonl \
    --endpoints eval/endpoints/healthcare-sim.yaml \
    --seed 0 --group-report --out results/groups
```

Two more files, and no change to the other five:

- `groups.json`: for **every** strategy, every metric overall and by four dimensions.
- `groups.md`: the fixed text, the group sizes, a counts-per-strategy table, the worst
  group per metric for every strategy, and the full table for `router_online`.

**Dimensions.** `placement`, `protection` and `workload` are the case's tags of those
names. `application` is `tags.app` when you set it, otherwise `policy-` plus a fingerprint
of the case's `app_policy`: cases with the same policy are one application. There is no
tenant dimension, because the bench runs every case under one tenant id. A case with no
value for a dimension is in that dimension's `(untagged)` group, so every case is in
exactly one group per dimension.

**Compiled dimensions** (B67 item 2). Beside the tags, two dimensions are read from the
policy each case actually ran under, after the gate: `compiled_placement` (the residency:
`any`, `private_cloud_ok`, `onprem_only` — a sensitivity rule may have raised it) and
`compiled_protection` (the compiled `model_input` and `client_output` modes, named
`enforced` or `passthrough` when they are that preset's pair, else spelled out, e.g.
`model_input=raw,client_output=redact`). A tag and its compiled value can differ: a case
tagged `placement: any` whose policy is `onprem_only` is in `placement=any` and in
`compiled_placement=onprem_only`. `groups.json`'s `label_mismatches` (and a section of
`groups.md`) lists every such case with a `cause`, judged against the policy **as
written** (compiled before the gate), so an authoring mismatch is never hidden behind a
gate raise: `tag_differs` when the policy as written is not what the tag says;
`ceiling_forced` when the deployment ceiling overrode the protection the app asked for
(e.g. `passthrough` without `allow_app_passthrough`); `gate_raised` when the tag matches
the policy as written and the gate tightened placement on the request (a sensitivity rule
fired on what it detected). A tag outside the compiled vocabulary
(`us_only`, `escalated`) is not compared. On the starter suite no case shows up: the
SSN-bearing cases whose placement the gate raises are tagged `escalated`, which is not
compared, and every other tag is the policy's own spelling.

**Every figure has its own `n`.** `0.75 (n = 8)` is a rate over eight cases. The
denominators differ by metric:

| Metric | Over |
|---|---|
| `violation_rate`, `empty_set_mismatch_rate` | every case in the group |
| `pass_rate`, `quality_regret` | cases with a non-empty feasible set |
| `floor_miss_rate` | those where at least one eligible endpoint passed |
| `cost_regret`, `latency_regret` | those where the **served** answer passed |

So a group of eight cases can print a cost regret that is over six, or over one. To
combine groups, weight each figure by its own `n`, not by the group's case count.

**Small groups print no rate.** A figure over fewer than `--min-group-size` cases
(default 5) is `insufficient cases (n = k)`. The counts beside it — cases, violations,
empty-set mismatches — are always printed: a violation in a one-case group stays visible.
Five is a floor against reading a rate off two cases. A group above it is still small.

**Counts per strategy.** `groups.md` also prints, for every strategy, its cases,
violations and empty-set mismatches over the whole run — counts, never withheld for a
small group.

**The worst group** is, per metric, the worst printed figure across all groups of all
dimensions, with the group's size and how many printed groups share that value. When
every printed group has the same value the table says so (`0 in every printed group (7)`)
and names none. A tie between some (not all) of the printed groups is listed, not broken.
It names a set of cases. It does not order models or endpoints.

`metrics.json` still carries its older `groups` and `worst_groups` blocks, unchanged. The
report restates the same three tags with denominators and adds `application`.

### 6.3 The router-version check (`--candidate`)

**It applies nothing and promotes nothing.** It answers one question before **you** edit
`config/routing.yaml`: scored offline on this suite, is this routing config worse than the
current one? RouteForge has no in-process promotion path, and this is not one. It writes
two files and an exit code.

Write the routing keys you are thinking of changing:

```yaml
# candidate.yaml
schema: routeforge.router-candidate/v1
name: latency-only            # optional, a label for the report
routing:
  weights: {cost: 0.0, latency: 2.0}
```

```bash
uv run python scripts/feasible_bench.py \
    --suite eval/suites/starter.jsonl \
    --endpoints eval/endpoints/healthcare-sim.yaml \
    --seed 0 --candidate candidate.yaml \
    --tolerance pass_rate=0.02 --tolerance mean_chosen_cost=0.0001 \
    --out results/check
echo $?    # 3: mean_chosen_cost regressed
```

- The **baseline** is your routing config as the bench loads it (or, with
  `--baseline-candidate`, another candidate laid over it: §6.5). The **candidate** is that
  config with your keys laid over it, in memory. A mapping (`weights`, `signals`, …) is
  merged one level over the base value; a scalar replaces.
- Keys you may state: `weights`, `tier_quality`, `complexity_thresholds`, `risk_floors`,
  `strategy`, `signals`, `breaker`, and, **with `--escalation` only**,
  `confidence_escalation_threshold`, `max_escalations` and
  `confidence_logprob_temperature` (§6.6). Any other `routing.yaml` key is **refused with
  the reason** — for example `confidence_escalation_threshold` without `--escalation`
  ("it needs --escalation, on a live run or on a recorded one replayed with --from-run").
  A candidate the deployment could
  not boot with (an unknown strategy, a tier that does not exist) is a load error.
- The candidate is scored as three more router arms (`router_cold:candidate`,
  `router_online:candidate`, `router_warm_prior:candidate`) **over the same sweep** as
  every other strategy: the same cases, the same eligible sets, the same seed, the same
  answer from every endpoint. The check compares `router_online` with
  `router_online:candidate`.

**Hard checks. No tolerance applies.** If the candidate names an endpoint outside a case's
eligible set, or any endpoint for a case whose feasible set is empty, the verdict is
`hard_fail` and the exit code is `2`, whatever tolerances you gave. So does a run that
fails any of the bench's own integrity checks (§7).

**Tolerances.** `--tolerance METRIC=VALUE` names a metric and the most it may worsen, in
the metric's own units: `pass_rate=0.02` is two points, `mean_chosen_cost=0.0001` is a
hundredth of a cent per request, `latency_regret=50` is 50 ms. The metrics are
`pass_rate`, `quality_regret`, `cost_regret`, `latency_regret`, `floor_miss_rate`,
`mean_chosen_cost`, `wasted_attempts` and `exhausted_rate`. A metric you do not name is
shown and not judged.

**Reading a row of `check.md`.**

| Column | Meaning |
|---|---|
| `worsening` | candidate minus baseline **in the direction that is worse** (for `pass_rate`, baseline minus candidate). Positive is worse |
| `range` | the 90% interval of that difference when the suite's cases are resampled, the same cases for both arms |
| `change` | what the range says: `none` (the two arms agree case by case), `worse`, `better`, `not_detectable` (the range includes 0) |
| `state` | what the tolerance says, below |

**The decision rule judges a figure on its whole range, never on the point estimate
alone.** For worsening `w`, range `[lo, hi]` and tolerance `tol`:

| State | When |
|---|---|
| `regressed` | the **whole** range is beyond the tolerance (`lo > tol`) |
| `within_tolerance` | the **whole** range is within the tolerance (`hi <= tol`) |
| `inconclusive` | neither of the above: part of the range is within tolerance and part beyond. When the point estimate `w` itself is beyond `tol`, the row also carries `point_beyond_tolerance` and prints `inconclusive (point beyond tolerance)` — the suite could not separate this candidate from one that is within tolerance |
| `insufficient_cases` | fewer than `--min-group-size` cases behind the figure: no figure at all |
| `not_checked` | no tolerance was named for this metric |
| `undefined` | the worsening itself is undefined (a non-finite score in either arm) |

A range that includes 0 (`change: not_detectable`) does not by itself decide `regressed`
or `within_tolerance` — a `not_detectable` change is common in `within_tolerance` rows
too; only the whole-range comparison above decides.

**Multiplicity** (B67 item 4). Every named metric is judged overall and in every group
with enough cases, each at the same level, so the more figures are judged the more likely
one reads `regressed` or `inconclusive` by chance alone, even for a candidate identical in
truth. Every verdict states the count: `check.md`'s `Figures judged: N` and, on stdout,
`feasible_bench: figures judged: N, each at the 0.9 level; no multiplicity correction`.
By default nothing is corrected. `--check-holm` corrects the **regression** calls with
Holm's step-down (family-wise, at the one-sided level of each figure's upper end,
`(1 - interval) / 2`): a figure whose whole range is beyond its tolerance but whose
evidence does not survive the correction reads `inconclusive (holm-demoted)` — which still
exits non-zero. Holm never adds a regression. `within_tolerance` is not corrected: a
`pass` already needs every figure within its tolerance. With the flag, `check.json`'s
`plan` gains `correction: "holm"` and `judged` gains `holm_demoted`; without the flag the
document is unchanged by `--check-holm` (the compiled groups of §6.2 are still shown in
it, unjudged).

**Compiled groups in the check.** The check also shows the two compiled dimensions
(§6.2): each group's figures with no tolerance applied (`not_checked`, `"judged": false` in
`check.json`). **By default they are not judged**, so adding them changes no existing
check's verdict, exit code or figure count. `--judge-compiled-groups` judges them like the
tag groups (`plan.judge_compiled_groups: true`); then a compiled group holding exactly the
cases of a group judged before it (the usual case when the tags match the policy) is listed
as `same cases as <scope>` and not judged again, so a well-tagged suite does not double its
figures.

The same figures are judged in every group with at least `--min-group-size` cases. A
candidate that is unchanged overall and worse for one workload is `regressed`.

**Verdict and exit code.**

| Verdict | Exit | Meaning |
|---|---|---|
| `hard_fail` | `2` | an ineligible choice, or a failed integrity check |
| `regressed` | `3` | a named metric's whole range is worse than its tolerance, overall or in a large enough group |
| `inconclusive` | `4` | no named metric's whole range is beyond its tolerance, but at least one figure's range could not be shown to lie entirely within it |
| `pass` | `0` | every named metric's whole range is within its tolerance, overall and in every group with enough cases |
| `no_hard_failure` | `0` | no tolerance was named: only the hard checks ran |

On the 36-case starter suite, expect `inconclusive` often. That is the honest answer: the suite
cannot show the difference is small. Use a larger suite or a wider tolerance.

**What a verdict is not.** It is for this suite, this endpoint file, this simulation seed
and this case order; the same candidate can pass at one seed and be `regressed` or
`inconclusive` at another (research §22.5 has an example). On the simulated backend
quality is an input, so a `pass_rate` verdict there measures the harness. The range
covers which cases are in the suite, not whether the suite resembles your traffic. Every
`check.md` opens with this text.

`metrics.json`'s `exit_code` stays the bench run's own (0 or 2). The process exit code is
in `check.json` and `run.json`.

### 6.4 The check over several seeds (`--check-seeds A-B`)

One simulation seed is one draw of the simulated outcomes. `--check-seeds 0-9` runs the
whole check at each of seeds 0 to 9 (at most 100), each into `<out>/seed-<seed>/` — exactly
the single run at that `--seed`, byte for byte in `check.json` — then writes `seeds.json`
and `seeds.md` in `<out>`: every seed's verdict, exit code, figures judged and the spread.

| Seeds | Verdict | Exit |
|---|---|---|
| any seed `hard_fail` | `hard_fail` | `2` |
| every seed agrees | that verdict | its code |
| they disagree (e.g. `pass` at eight, `inconclusive` at two) | `inconclusive` | `4` |

A check whose verdict changes with the draw has not shown a pass, so disagreement is never
`0`. It is refused with `--seed` (the range names the seeds) and with `--live` (the seed
only varies simulated draws). It runs one full sweep per seed.

### 6.5 Comparing two candidates (`--baseline-candidate`)

By default the check compares a candidate with the routing config as loaded. To compare
two candidates with each other, name one as the baseline:

```bash
uv run python scripts/feasible_bench.py \
    --suite eval/suites/starter.jsonl \
    --endpoints eval/endpoints/healthcare-sim.yaml \
    --seed 0 --candidate latency-only.yaml --baseline-candidate cost-heavy.yaml \
    --tolerance pass_rate=0.02 --tolerance mean_chosen_cost=0.0001 \
    --out results/check-ab
```

- The baseline file has the same format and the same validation as `--candidate` (§6.3).
- It is laid over the loaded config (`config/` with `SP_CONFIG_OVERLAY_DIR` merged in, as
  a boot merges it) in a **scratch config directory** under the system temp directory. That
  directory is loaded like a deployment's config and must pass the **boot's config lint**
  — every lint error, not only the ones the overlay adds. A violation is refused by name
  (`feasible_bench: load error: baseline candidate: routing: config lint (scratch config
  directory): RISK_FLOOR_TIER_UNKNOWN …`, exit 1) before any output is written. The
  directory is deleted whether it loads or not. `config/` itself is only read.
- The **baseline router arms** (`router_cold`, `router_online`, `router_warm_prior`, the
  breaker control and every `--variants` arm) run on that overlay. The **candidate** is
  still laid over the loaded config, not over the baseline, so each file states its change
  from the same config. The sweep, the gate, the registry and the non-router strategies
  (`cheapest`, `best_published_quality`, `fixed:`, `router_floor`) stay on the loaded
  config, so the matrix is the one a run without the flag would make.
- **Both sides are named, so an overlay is never read as production.** `check.json` and
  `run.json` gain a `baseline` block (`source: candidate_overlay`, `id`, `name`,
  `routing`, `routing_policy_version`, a note); `check.md`'s baseline line reads
  "baseline: candidate `<name>` (overlay) … not the routing config as loaded", and
  `report.md`'s Run block and stdout say the same. `base_routing_policy_version` is still the loaded
  config's.
- It works with `--check-seeds` (`seeds.json` and `seeds.md` name the baseline) and needs
  `--candidate`. Without the flag every output is byte-identical to a run before it
  existed.

### 6.6 Escalation-aware evaluation (`--escalation`)

The sweep calls every eligible endpoint once per case, so the answer a confidence
escalation would get at the next tier is **already a graded, costed matrix row**. A live
run records each answer's confidence (`confidences.jsonl`, §4). With `--escalation`, every
router arm replays the gateway's escalation rule over those rows instead of stopping at its
first served answer. No extra call is made.

```bash
uv run python scripts/feasible_bench.py --live \
    --suite eval/suites/starter.jsonl --endpoints eval/endpoints/spark-live.yaml \
    --escalation --candidate thr-0.5.yaml \
    --tolerance pass_rate=0.02 --tolerance cost_regret=0.0005 --check-holm
```

```yaml
# thr-0.5.yaml
schema: routeforge.router-candidate/v1
name: thr-0.5
routing:
  confidence_escalation_threshold: 0.5
```

**What is replayed** (the non-streaming `Gateway.run`, hop for hop; a property test pins the
replay to the real gateway). Select; fail over on error rows exactly as without the flag.
On a served row, read its recorded confidence; if it is **strictly** below the threshold,
`escalations < max_escalations` and the tier has a next tier (cheap → mid → frontier),
re-select with that tier as the escalation floor. The served endpoint is not excluded, as
in the gateway. The escalated answer **replaces** the served one. Then:

- a re-select that finds nothing eligible keeps the answer already served
  (`escalation_skipped`), as production does;
- a failover after an escalation that runs past the attempt cap **fails** the case
  (`exhausted_after_paid`), although the first answer was paid for;
- the escalation floor holds for every later re-select of the case, so a failure never
  takes it back below;
- under `onprem_only` with no higher on-prem tier, the router clamps the escalation back
  and may pick **the same endpoint**. That hop reuses the endpoint's row: the same grade
  and confidence, its cost and latency paid again (owner decision: assume a repeat call
  returns an answer of the same grade; it can understate a re-sample's quality benefit and
  never overstates one). Each arm counts these as `repeat_calls`.

**Scoring.** Quality and pass are the **final** answer's; `cost_usd` is the sum of every
paid answer (failed calls cost 0, as always); latency is the sum over every hop. The oracle
is unchanged (the best single eligible answer), so an escalated case's regret includes the
first call's spend, as in production. `choices.jsonl` gains `hops` on the router arms:
`[{endpoint, kind: first|failover|escalation, outcome: served|failed|superseded|repeat}]`.
`attempts` lists every hop, repeats included.

**Which arms escalate.** Every router arm: `router_cold`, `router_online` (and its breaker
control), `router_warm_prior`, the `--variants` arms, `router_floor` and the `:candidate`
arms. **Both sides of the check escalate**: the baseline at your deployment's values (or
`--baseline-candidate`'s), the candidate at its own, so the check never credits the
candidate with your deployment's own escalation. `cheapest`, `best_published_quality` and
`fixed:<slug>` are reference strategies and do not. The online arm applies all of a
case's hops after the chain is chosen (the gateway observes each before its next select);
`--seconds-per-case` must then exceed `attempt_cap × (1 + max_escalations) × 1 ms`.

**The three keys.**

| Key | Rule |
|---|---|
| `confidence_escalation_threshold` | used as stated, strict `<`; a number in [0, 1] |
| `max_escalations` | an int ≥ 0; 2 chains cheap → mid → frontier, each hop on its own confidence |
| `confidence_logprob_temperature` | a number > 0. A `logprob` confidence `c` recorded at `T_run` reads `c ** (T_run / T)` at `T` (exact: no clamp binds); a `default` 0.9 does not move, because the backend does not apply `T` to it |

A key out of range is refused by name (exit 1). A candidate overlays only the keys it
states; the others are your deployment's.

**No logprobs.** An answer whose provider returned no logprobs reads 0.9, the value
production would read, so a threshold above 0.9 escalates every such answer here as it
would in production. A threshold of exactly 0.9 does not (`0.9 < 0.9` is false). These
answers say nothing about calibration: each arm reports `default_confidence_share`, and
`check.md` says so whenever it is above 0. If every first answer in both arms is
`default`, the check states `constant_confidence`. A served row with no recorded
confidence (source `none`) stops the run with exit 1 naming the row: the replay never
guesses one.

**The check** (`--candidate` with `--escalation`). Same machinery, verdicts and exit codes
as §6.3; no new judged metric, and `figures judged` is unchanged. The effect of escalation
shows up in `pass_rate`, `quality_regret`, `cost_regret`, `mean_chosen_cost`,
`latency_regret` and `exhausted_rate`. Because cost now includes every paid call, a
`cost_regret` tolerance means "the extra spend I accept per passing case": with
`--tolerance pass_rate=0.02 --tolerance cost_regret=0.0005`, a lower threshold passes only
if it loses at most two points of pass rate **and** saves, or costs at most $0.0005 more per
passing case, across the whole range. `check.json` and `check.md` gain an `escalation`
block, shown and not judged: `cases_changed` (cases whose escalation path differs between the
arms: the number of escalations, whether one was skipped, or the tier of any hop from the
first escalation on; at 0 the check says "The candidate changes no escalation on this
suite"), and per arm its params, `escalated_cases`, `repeat_calls`,
`escalation_skipped`, `exhausted_after_paid` and `default_confidence_share`. On the
36-case starter suite few answers straddle a threshold, so `inconclusive` is the honest
result more often than not.

**Rule 8, checked independently.** Every hop is chosen by the real `Router.select` with the
escalation floor, and a second check recomputes each hop's floor from the case's policy
context and the arm's `risk_floors` (`max(risk floor, escalation floor)`, clamped down to
the best eligible tier) using the bench's own tier order. The escalation floor is derived
from the hop sequence itself (a paid answer followed by another call was escalated, so
every later hop must be at least one tier above it), never from the replay's own record of
the floor, so a replay that dropped the floor is caught. A hop below it, or a non-on-prem
hop on an `onprem_only` case, counts as `floor_violations` (`metrics.json` `policy`,
per arm under `escalation`, and the check's hard checks); any count is **exit 2**, whatever
the tolerances. An escalation only ever raises the floor: no threshold, temperature or
`max_escalations` value can lower one.

**Refused (exit 1):** `--escalation` without `--live` or `--from-run`; with `--check-seeds` (the
confidences and answers come from one recorded live draw); and when the loaded config or
the baseline overlay has `reasoning_effort_routing.escalate_effort_first: true` in mode
`enforce` (that same-candidate effort re-send has no matrix row).

**Outputs.** `metrics.json` gains `escalation` (`params` and `arms` per router arm) and
`policy.floor_violations`; `run.json` an `escalation` block and an `escalation` note;
`report.md` an "Escalation replay" table. Without `--escalation`, every existing output is
byte-identical to a run before the flag existed, except that a **live** run (with or
without the flag) also writes the `confidences.jsonl` sidecar and gains `run.json`'s
`confidence` block (§4). A simulated run without the flag is byte-identical throughout.

#### Offline replay of a recorded run (`--from-run DIR`)

One coordinated live run records the matrix and the confidences. Every threshold,
temperature and `max_escalations` question after that is answered offline, from that
run's directory, with **no model call**:

```bash
uv run python scripts/feasible_bench.py --suite S --endpoints E --from-run results/<live> \
  --escalation --escalation-sweep 0.8:0.99:0.01                 # look
uv run python scripts/feasible_bench.py --suite S --endpoints E --from-run results/<live> \
  --escalation --candidate thr-0.9.yaml \
  --tolerance pass_rate=0.02 --tolerance cost_regret=0.0005 --check-holm   # judge
```

- **What it reads.** `DIR/matrix.jsonl` (every graded, costed sweep row),
  `DIR/confidences.jsonl`, `DIR/run.json` and `DIR/metrics.json` (each case's eligible set
  and the number of calls its sweep made). A live run writes all four; a run that stopped
  early has no `run.json` and is refused.
- **No call, by construction.** The pipeline runs on a **tripwire backend** whose
  `generate` raises: a replay that tried to call a model stops with **exit 2**
  ("integrity error: tripwire"). The gate and `feasible_set` are re-run for every case
  (local, no call). The token count the router arms score is re-derived by the same
  pinned request through the real pipeline, stopped at the gateway before any backend.
- **Refused (exit 1, naming what is wrong):** a missing directory or file (a run with no
  `confidences.jsonl` was recorded before B67 item 5, or is not live); a **simulated** run;
  `--suite` or `--endpoints` whose digest is not `run.json`'s `suite_hash` /
  `endpoints_hash`; a `--seconds-per-case` other than the run's; a case whose eligible set,
  re-derived now, is not the set of endpoints the run swept (the gate, the detector or the
  config changed); a deployment detector (`serving.pii_detection`, after `SP_PII_DETECTION`)
  or `context_optimization` config other than the one the run stamped in `run.json`
  `serving` (they decide risk, redaction and the token count the router scores, so a
  replay under different values is not a replay; set them back to the recorded values); a confidence line for a row that errored, a successful row with none, a
  source other than `logprob` / `default` or a figure outside [0, 1] (the replay never
  guesses one); counts that disagree with `run.json`'s `confidence` block; and `--out` equal
  to `DIR` (the replay would overwrite the recording). Also with `--live`, `--seed`,
  `--efforts`, `--keep-text` or `--check-seeds`.
- **Runs that predate the `serving` stamp** (before B67 item 5 branch 2's fix round, e.g.
  the 2026-12-26 lab run) cannot be checked for the detector: `run.json` `replay` says
  `detector_recorded: false` and a warning is printed, and a replay of such a run writes no
  `serving` block either, so it stays unverified when replayed again (a replay of a
  stamped run carries the recorded block forward).
- **The `choices.jsonl` guard.** It applies only when nothing but the gate, the detector or
  the token count could explain a difference: the same scoring flags (no candidate on
  either side), the same base routing config and attempt cap, a known `git_sha` equal to
  the current code's, and the same content digest (`run.json` `input_hashes`, recorded on
  live runs and replays) for every input file the flags name (suite, endpoints,
  `--variants`, `--baseline-candidate`, `--floor-bounds`). Then the replay's
  `choices.jsonl` must equal the recorded one byte for byte, or the replay is refused
  (exit 1, naming what was compared) and its partial outputs removed. When any of those
  differs or was not recorded, the guard is **skipped, never refused**:
  `replay.choices_checked: false`, `replay.choices_check_skipped` names the reason, and a
  warning says replay fidelity is unverified. `git_sha` is `git rev-parse HEAD`, with
  `-dirty` appended when tracked files have uncommitted changes (a dirty sha always skips
  the guard: it does not name the code that ran). With no git checkout (a released image,
  a `git archive` copy) it is the release commit the image was built with
  (`ROUTEFORGE_COMMIT`, set from the `RELEASE_COMMIT` build arg, or `RELEASE_COMMIT`
  itself), else `unknown`. The 2026-12-26 lab run's is `unknown`, so its replays are
  always unverified.
- **Fidelity.** With the recorded run's own flags, a replay writes the same `metrics.json`,
  `choices.jsonl`, `matrix.jsonl` and `confidences.jsonl`, **byte for byte**; a test pins
  it with and without `--escalation`. A run recorded **without** `--escalation` can be
  replayed **with** it, and gives the figures that flag would have given live. The
  temperature a replay remaps from is the one `run.json` recorded. `metrics.json`'s
  per-case `calls` is the recorded sweep's.
- **Outputs.** As a live run's, plus `run.json` `replay` (the directory, `model_calls: 0`,
  the recorded stamp, and `config_matches_recorded`: whether the routing config and attempt
  cap loaded now are the recorded run's; if not, a warning says the recorded answers are
  scored under the config as loaded now, on stderr, in `report.md` and in `check.md`) and a
  "replayed from" line in `report.md`. Every live run (and replay) also writes `run.json`
  `serving`.
  `mode` stays `live`: the answers are live answers. Completion text is never copied, even
  from a `--keep-text` run. A replay's own directory can be replayed again.

#### The threshold sweep (`--escalation-sweep [LIST]`)

`LIST` is `0.4,0.5,0.6` or `A:B:STEP` (inclusive), within [0, 1], at most 201 values.
Without a list the grid is `0.6, 0.65, … 0.8, 0.82, … 0.98, 0.99`: from the deployment
default up to where logprob confidences sit (the first live run's spanned 0.83 to 0.99 at
T = 4) and past 0.9, where every no-logprob answer starts to escalate. It works on a
`--live --escalation` run and on a `--from-run` replay, with 0 extra calls either way.

For each threshold, with **only** the threshold changed (`max_escalations` and the
temperature are the deployment's, or `--baseline-candidate`'s), the baseline router arms
(`router_cold`, `router_online`, its breaker control, `router_warm_prior`) are scored
again over the same rows, exactly as the run scores them. `escalation_sweep.json` /
`escalation_sweep.md` report:

- per arm: `pass_rate`, `quality_regret`, `cost_regret`, `mean_chosen_cost`,
  `latency_regret`, `escalated_share`, `repeat_calls`, `escalation_skipped`,
  `exhausted_after_paid` and `floor_violations` (the JSON also has `exhausted_rate`,
  `escalations` and `default_confidence_share`);
- the operating point, on **logprob answers only**, for two populations, every eligible
  endpoint's answer and `router_online`'s first answer: `catch_rate` (failing answers below
  the threshold), `needless_rate` (passing answers below it), `escalated_share` and
  `failing_among_escalated`;
- the same operating point by tier of the answering endpoint (in the table) and by every
  group dimension (JSON), a group of fewer than `--min-group-size` answers shown as its
  count with `insufficient_cases`; never by endpoint or model;
- the **default (0.9) share** beside the table, and, when there are default answers, the
  first swept threshold from which every one of them escalates (`0.9 < 0.9` is false).

**It is a table, not a verdict** (owner decision 4). No row is marked, no threshold is
recommended, nothing is judged ("N thresholds shown, none judged"), no Holm applies, and no
exit code depends on it, with one exception: **a rule-8 floor violation at any swept
threshold exits 2**, as it does everywhere. Every row is computed on the same cases from
one recorded draw, so a threshold read off this table and then checked on those cases is
**not a held-out result**; the report says so in fixed text. Get the verdict from
`--candidate`, ideally on a different recorded run. The variant, `router_floor` and
`:candidate` arms are not swept. The sweep changes no other output.

## 7. Exit codes

| Code | Meaning |
|---|---|
| `0` | ok |
| `1` | load or usage error (with `--escalation`, §6.6: also neither `--live` nor `--from-run`, `--check-seeds`, an escalation key out of range, effort-first escalation in the config, or a served row with no recorded confidence; with `--from-run`, any refusal of the run directory; a bad `--escalation-sweep` list or one without `--escalation`): a bad suite, endpoint file or variants file, an unknown `--fixed` slug, a missing detector, a declined `--live` prompt, a `--seconds-per-case` too small for this run's endpoint count or attempt cap, **a gate exception on any case**, a bad `--candidate` file (a key the check cannot evaluate, an unknown key, a config the deployment could not boot with), a bad `--tolerance`, `--min-group-size` or `--check-*` value, or one of those flags without the flag it needs (`--check-replicates` must also be at least `ceil(2 / (1 - interval))` -- 20 at the default 0.90 interval) |
| `2` | policy violation or integrity failure: any strategy with `violation_rate > 0`, any sweep call (or empty-set probe) that served an ineligible model, any post-gate eligible set that is not a subset of the pre-gate set, any `expect_empty` disagreement, any `pinned_mismatches` (a pinned call served another endpoint; impossible by construction, so any occurrence is a harness integrity bug), or a signal arm's own leak guard firing (`LeakageError` -- an arm was asked to score a case out of order; also a harness integrity bug), or, with `--escalation`, any `floor_violations` (a replayed hop below its rule-8 floor, §6.6, at the run's threshold or at any `--escalation-sweep` threshold), or a `--from-run` replay that reached the tripwire backend |
| `3` | **only with `--candidate`**: no hard failure, and a named metric's whole range is worse than its tolerance (§6.3) |
| `4` | **only with `--candidate`**: no hard failure and no regression, but a named metric's range could not be shown to lie entirely within its tolerance (§6.3) |

With `--candidate`, `2` also covers any ineligible choice by the candidate. No tolerance
changes that.

`sweep_generate_mismatches` does not by itself change the exit code: those rows are
already error rows, scored as failed calls rather than credited to the endpoint.

## 8. Outcome report (production records)

`scripts/outcome_report.py` summarises RouteForge's **production** routing outcome
records. It reads a file exported from a running deployment
(`GET /admin/outcomes/export`; see
[`docs/reference/routing-outcomes.md`](../reference/routing-outcomes.md) §7). It never
connects to a database or a deployment.

```bash
curl -s -b "rf_admin_session=<session>" \
  "http://<host>:8080/admin/outcomes/export?since=2026-09-16T00:00:00Z" > outcomes.ndjson

uv run python scripts/outcome_report.py --export outcomes.ndjson --out results/outcomes
```

It writes `summary.json` and `report.md` into `--out`. Re-running it on the same export
gives a byte-identical `summary.json`: keys are sorted, floats are rounded to 6 decimal
places, and nothing time-dependent is included.

**How it groups.** First by `endpoint_registry_version`. Records from different registry
versions are **never pooled**, because a registry change can change which endpoints exist.
A record with no version is grouped as `(unknown)`. Within each version:

- per `(workload, chosen)`: `n`, served-ok rate, verify pass rate (over records where
  verification was performed), mean `quality` feedback and its count, `route_correct`
  rate and its count, mean cost, latency p50/p95 (nearest rank), and failover rate
  (more than one attempt). Mean cost and the latency percentiles use `ok` records only,
  because failed records carry zero cost and a different latency definition;
- per workload: `n`, `no_eligible` rate, `backend_failed` rate, and label coverage (the
  share of records with any feedback).

A request with no workload tag is shown as `(untagged)`. A record with no served model
(a failure, or a semantic-cache hit) is shown under chosen `(none)`.

**Loading.** Blank lines are skipped. A line that is not JSON, or has no `outcome`, is
skipped with a warning on stderr. A line whose `schema` is missing or is not
`routeforge.outcome/v1` (a `v1.x` minor is accepted) stops the run with exit code `1`:
the loader does not guess at a format it does not know.

**How it differs from the bench.**

| | FeasibleRouteBench (§1–§7) | Outcome report |
|---|---|---|
| Input | a suite of cases and an endpoint file | a production export |
| Endpoints observed per request | **every** eligible endpoint | only the one that served it |
| Quality | graded against each case's expected answer | client and admin feedback, where given, and step-9 verification |
| Oracle regret | computed | **not computable, never printed** |
| Endpoint comparisons | same cases for every endpoint | different request mixes, chosen by the router |

`report.md` starts with this caveat, verbatim:

> Production observes only the served endpoint for each request, so oracle regret is not
> computable from these records and is not reported. Endpoint comparisons are confounded
> by the router's own choices; treat them as descriptive, not causal.

Use the report to see what production traffic looks like per workload: where requests
fail, which endpoints serve which workloads, and how much feedback exists. Use the bench
to compare endpoints on the same cases. The research notes on what the records can and
cannot support are in [`docs/research/feasible-route-bench.md`](../research/feasible-route-bench.md) §13.

## 9. Turning outcomes into a quality calibration

The outcome report above is descriptive only — nothing it produces feeds back into
routing. If the report shows a model with a weak `quality`/`route_correct` mean on a
workload, `scripts/quality_recommend.py` is the next step: an **offline, human-approved**
workflow (export → estimate → review a replay diff → dry run → apply) that can update the
router's per-model quality via `/admin/quality/calibrations`. It is a separate feature
(P2b-3), fully documented in
[`docs/reference/quality-calibration.md`](../reference/quality-calibration.md) and in the
research notes' [§14](../research/feasible-route-bench.md#14-p2b-3-offline-human-approved-quality-calibration-2026-09-24).
It is not exploration or online learning — it never changes eligibility, and nothing
applies without an admin reading the diff first.

| Exit code | Meaning |
|---|---|
| `0` | ok |
| `1` | load error: the file cannot be read, or a line has an unrecognised or missing schema |

## 10. Scoring quality-floor routing (`router_floor`)

The `router_floor` arm answers: if quality floors had been on, what would the router have
chosen, and how did that compare on quality, coverage and cost? The arm is the real router
with floors in `enforce` mode and a set of calibrated lower bounds. Floor values are your
deployment's own (`routing.quality_floors.workloads` in `config/routing.yaml`); the
harness invents none. Configuration and behaviour:
[`per-app-config.md`](../reference/per-app-config.md) `quality_floors`.

To avoid grading bounds on the cases they were learnt from, the suite is split 50/50 with
a seed, stratified by the `workload` tag. Bounds are fitted on one half and every arm is
scored on the other (held-out) half.

```bash
# 1. a normal sweep, with its matrix.jsonl
uv run python scripts/feasible_bench.py ... --out results/run1

# 2. fit lower bounds on the calibration half (offline: no network, no database)
uv run python scripts/floor_fit.py \
    --matrix results/run1/matrix.jsonl --suite eval/suites/starter.jsonl \
    --seed 0 --out bounds.json

# 3. score every arm on the held-out half, with the router_floor arm added
uv run python scripts/feasible_bench.py ... --floor-bounds bounds.json \
    --floor-split heldout --out results/run2
```

`floor_fit.py` runs the real calibration estimator with its default gates
([`quality-calibration.md`](../reference/quality-calibration.md)); a unit the gates call
`insufficient` gets no bound, and an unknown bound never clears a floor. Its exit codes:
`0` ok, `1` load error.

| Flag | Effect |
|---|---|
| `--floor-bounds FILE` | adds the `router_floor` arm, using a `routeforge.floor-bounds/v1` file. The file must have been fitted on this suite (its `suite_hash` is checked); a missing or different one is exit 1 |
| `--floor-split heldout` | scores every arm on the held-out half only. Required with `--floor-bounds`, unless `--floor-allow-unsplit` |
| `--split-seed N` | with `--floor-split`: must equal the seed the bounds were fitted with (the default). A different seed would score a different half, so it is refused |
| `--floor-allow-unsplit` | scores every case, calibration half included. The result is flagged in the report as **not a held-out result**; do not quote it as one. Contradicts `--floor-split` |

The comparison lands in the `router_floor` section of `metrics.json` and in `report.md`,
next to the existing `router`, `cheapest`, `fixed` and best-quality arms. A candidate
overlay (`--candidate`) cannot change `quality_floors`: it has no way to supply the
bounds, so the key is refused with that explanation. A result where the floor arm does not
beat the others is reported as it is.

## 11. Reasoning effort (B81 step 2a)

### Offline: the `--efforts` sweep

```bash
uv run python scripts/feasible_bench.py --suite eval/suites/starter.jsonl \
    --endpoints eval/endpoints/healthcare-sim.yaml --efforts low,medium,high --out results/effort
```

After the ordinary sweep of a case, each eligible endpoint is called once more per level.
The level is sent as the **client's** `reasoning_effort`: forwarded verbatim, never a
router choice. The harness's single-shot settings hold (escalation 0, failover 0, caches
off), so each effort row is one backend call; anything else is a `GenerateCountMismatch`
error row, counted as `generate_mismatches` in `efforts.json`.

The effort calls run on their **own** pipeline, gateway and call counter. Their rows are
never in the matrix the strategies read, so `metrics.json`, `matrix.jsonl`,
`choices.jsonl` and `report.md` are byte-identical to a run without `--efforts`. They go
to:

- `efforts.jsonl`: one line per `(case, endpoint, level)`, the `matrix.jsonl` fields plus
  `effort` and `completion_tokens`;
- `efforts.json`: per `(endpoint, level)`, the cases, errors, pass rate, mean graded
  quality, mean completion tokens, mean cost and mean latency; and per endpoint
  (`endpoints`) its declared levels, the levels swept and the levels skipped.

**Declared levels.** An endpoint file entry may declare `reasoning_efforts: [low, medium]`
(values from `none, minimal, low, medium, high, xhigh, max`; an unknown or repeated value
is a load error, exit 1), as onboarding does. A declaring endpoint is swept only at the
requested levels it declares, and the rest are listed under `skipped`. An endpoint that
declares nothing (`declared: null`) is swept at every requested level, and `efforts.json`
says so; a level it does not support then answers with an error row.

A simulated run gives every level the same answer: the simulated backend has no effort
model, so it checks the plumbing only (`efforts.json` says so in its `note`). Measure with
`--live`; the call budget printed first counts the effort calls. Lab traffic follows the
DevFoundry coordination rule. For step 2b, the same output feeds the per-(model, effort)
quality bounds.

### Production: the effort A/B report

```bash
uv run python scripts/effort_report.py --export outcomes.ndjson --out results/effort-ab
```

It reads the same export as §8 and compares the two randomised arms an app gets under
`enforce` with `reasoning_effort_sample_rate` below 1.0: `treatment` (sent the chosen
level) and `control` (sent nothing). Only rows with a `reasoning_effort_arm` are compared;
the arm is the request's, so a treatment request that failed over to cloud, failed or was a
cache hit is still compared in its arm. The rest (pre-2a rows, apps not on `enforce`,
requests with a client level, a hard abstain or no level for the workload) are excluded and
their count is printed. Arms are compared only within a group of
**pre-treatment** properties, `(application_id, workload)`, both fixed before the arm is
assigned. The served model is not a stratum: it is set after assignment, and a treatment
row that escalated, went effort-first or failed over to another model would otherwise
leave its group and take its loss with it. The router's first model choice does not
depend on the feature and the arm is a hash of the request id, so the model mix is
balanced across arms by construction. A per-served-model breakdown and the distribution
of shadow levels are printed as descriptive outcomes ("outcome, not a stratum"), with no
verdict.

Per group and arm it reports mean `cost_usd`, `completion_tokens` and `reasoning_tokens`,
and the p50/p95 `latency_ms`, over served rows. It then gives each quality signal its
**own** verdict, never a blend:

| metric | per row | worse when |
|---|---|---|
| `feedback` | mean numeric `quality` feedback score | lower |
| `verify_passed` | step-9 pass, where verification ran | lower |
| `escalation` | `route_reason = escalation` (served rows) | higher |
| `length_rate` | `finish_reason = length` (served rows) | higher |
| `empty_reply_rate` | no text and no tool call (served rows) | higher |

Each arm is resampled on its own (`--resamples`, default 2000; `--seed`, default 0). The
treatment's worsening against control, with tolerance 0, is judged by the B67 machinery in
`app/eval/version_check.py`: the group's judged metrics are one family for Holm's
step-down, at the one-sided level `(1 - interval) / 2` (`--interval`, default 0.95). The
family is the five metrics within one group; there is no correction across groups, and the
report states how many groups there are. A
metric Holm keeps is `loss_detected`; one it does not is `no_loss_detected`, which means no
loss was detected at this sample size, not that there is none. A metric with fewer than
`--min-per-arm` rows (default 30) in either arm is `insufficient_data`, with its counts.
A group below the minimum in either arm is warned about on stderr and in the report, every
verdict is `insufficient_data`, and its saving is withheld.

The **projected monthly saving** is an estimate and labelled as one:
`(control mean cost - treatment mean cost) ×` the group's served (`ok`) requests per 30
days over the group's **own** span (its first to last row). The projection is withheld,
with the reason, when the group has fewer than two timestamps or spans under one day; the
per-request difference is still shown. It is printed only directly above that group's
quality verdicts. `answer_confidence` is shown as descriptive only: logprob-sourced rows
alone, never a verdict, with the excluded `default`-sourced rows counted.

It writes a deterministic `summary.json` and a `report.md`. Exit codes: `0` ok, `1` load
or usage error. See also
[`routing-outcomes.md`](../reference/routing-outcomes.md) §11.
