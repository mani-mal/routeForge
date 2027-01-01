# Changelog

Notable changes to RouteForge. Versions follow the serving-plane image tags
(the lab was last deployed at 0.56.0).

## Unreleased - B121 capable model back to GLM

Offline analysis and protocol only; no serving-plane, schema or config change.

### Changed

- **B121's capable model is `glm-5.3-flash` again** (protocol §2.1, amended 2027-01-01;
  the 2026-12-29 `inkling-2-mini` amendment is superseded and kept as history). GLM was
  redeployed on 2026-12-31 (vLLM v0.30.0, FP8, 4x H200, same endpoint, $10/$10 per 1M).
  In `scripts/b121_analysis.py`: arm A = {`qwen38-cheap-b109`}, D = {`qwen38-cheap-b109`,
  `glm-5.3-flash`}, B = {`glm-5.3-flash`}; an `inkling-2-mini` call is now a constraint
  violation (exit 4), as any model outside the arm sets.
- **Pinned study prices:** `glm-5.3-flash` $10/$10 and `qwen38-cheap-b109` $1/$1 per 1M,
  no cached-input price. Both equal the models' recorded lab prices, so the study basis
  reproduces recorded cost and the multi-hop correction is an identity (ratio 1); a test
  pins that. The study-price machinery is unchanged and stays covered with a live != study
  model through an explicit `--live-price` override and a synthetic slug.
- **Constraint-violation check** (`scripts/b121_analysis.py`, review M-3): a model outside
  the arm set that appears only in a call's `backend_errors` (a failed hop) is now a
  violation too, and each distinct out-of-set model counts once per call, however often
  `attempts`, `chosen` and `backend_errors` list it (it was counted once per listing).
- **Protocol:** s0 reruns on D and B with GLM before the trial (the inkling s0 results are
  superseded); the §8 load note says GLM carries only study traffic for now (opencode runs
  on inkling; an occasional owner-approved opencode GLM batch is announced beforehand and
  logged as a load deviation if it overlaps a window); comparability with B109 is "same
  model, different deployment; not assumed identical"; GLM does not report cached tokens
  (`not_reported`), so the GLM cached-token restart item is open again as an owner decision,
  with estimated cached input as the default; the
  agent output cap (`min(32,000, window / 4)`, 32,000 on both models) is recorded.

## 0.59.0 - B156 model liveness

### Added

- **Periodic liveness check of onboarded models** (`app/apps/liveness.py`). Every
  `model_liveness.interval_s` (300 s + jitter) each replica sends each enabled onboarded
  model one `GET {endpoint}/models` with its own key (never inference), bounded by
  `timeout_s` (5 s) and `max_concurrency` (4). The result is in memory per replica:
  `state` (`up | down | unknown`), `last_ok_at`, `last_checked_at`, `consecutive_failures`,
  `last_error_kind` (closed set: `timeout`, `connect`, `http_4xx`, `http_5xx`, `auth`,
  `bad_response`, `model_not_served`). Each check has a hard total deadline of `timeout_s`
  and reads at most 1 MiB of raw body (`Accept-Encoding: identity`; a compressed response is
  `bad_response`, never decoded); the guard `/health/ready` fallback is status-only.
  Observational only: `enabled`, `probe_status`, the circuit breaker and routing are
  untouched.
- `GET /admin/infra/models`: `liveness` on each row (`null` when the check is off); the
  console's Infrastructure page shows a "not answering" badge for a `down` model.
- `/health`: `models_unreachable` (a count, never slugs) and `model_liveness`
  (`pending | ok | degraded | disabled | unavailable`). `status` and the HTTP status are
  unchanged, and a failing liveness read degrades to `null`, never a 500.
- `/metrics`: `routeforge_model_liveness_models{state}` gauge.
- `config/serving.yaml`: `model_liveness: {enabled: true, interval_s: 300, timeout_s: 5,
  max_concurrency: 4}`, linted as `MODEL_LIVENESS_INVALID`; env override
  `SP_MODEL_LIVENESS_ENABLED`. An older `serving.yaml` without the block gets these
  defaults. No schema change.

### Deploy note

- The check is **on by default**: after the roll, every replica sends one `GET /models` per
  enabled onboarded endpoint about every 5 minutes. On a deployment whose endpoints are
  shared with other teams, agree on that traffic first, or set
  `SP_MODEL_LIVENESS_ENABLED=false` until it is agreed.

## 0.59.0 - B121 study prices

Offline analysis only; no serving-plane, schema or config change.

### Changed

- **Capable model is `inkling-2-mini`, tier `mid`** (protocol §2.1 as amended), replacing
  `glm-5.3-flash` with no alias: arm A = {`qwen38-cheap-b109`}, D = {`qwen38-cheap-b109`,
  `inkling-2-mini`}, B = {`inkling-2-mini`}. A glm call is now a constraint violation.
  The `qwen38-cheap-b121` alias is dropped too.

### Added

- **`scripts/b121_analysis.py --study-price MODEL=IN,OUT[,CACHED]`** (repeatable, USD per
  1M tokens) and **`--study-prices prices.json`** (owner decision, 2026-12-29). The capable
  model is now `inkling-2-mini`, whose live lab price equals the cheap model's, so recorded
  cost cannot separate the arms. With study prices given, every per-call cost the cost
  views and the gates use is recomputed from the record's tokens and its `chosen` model,
  with RouteForge's own rule (`app/routing/pricing.py::price_call`: `cached_prompt_tokens`
  at CACHED when declared, otherwise at IN), plus the call's recorded `guard_cost_usd`. A
  call with no chosen model keeps its recorded `cost_usd`.
- **Refusals (exit 2).** A served model with no study price refuses scoring and lists the
  missing slugs, unless `--allow-recorded-price-for MODEL` keeps its recorded cost; a
  study-priced call without `prompt_tokens`/`completion_tokens` refuses, naming no spec,
  arm or request. Malformed or contradictory prices are input errors (exit 1).
- **Reports.** Both modes carry a `pricing` block: the basis used and each served model's
  study and live price, with call counts. In full mode the verdict uses study prices
  (`verdict_cost_basis`); the warm-prefix and cold-on-switch views are recomputed at study
  prices, and the same gates at recorded cost are labelled sensitivity views
  (`recorded_cost`, `recorded_warm_prefix`, `recorded_cold_on_switch`). Without study
  prices nothing changes.
- **Multi-hop calls** (an escalation: `cost_usd` covers every hop, the tokens only the
  served hop) are corrected exactly from the served hop's tokens; guard spend is counted
  once. Live prices come from `--config-snapshot`,
  else the new `--live-price MODEL=IN,OUT[,CACHED]` (required then). Earlier hops are read
  from `attempts`, less failed hops in `backend_errors`.
  `pricing.multi_hop_calls_corrected` counts them.
- **Pinned study prices (protocol §5.1).** `inkling-2-mini` $10/$10 and
  `qwen38-cheap-b109` $1/$1 per 1M, no cached-input price (cached input per §5.2). Full mode
  uses them by default. `--recorded-cost-primary` gives the verdict on recorded cost instead,
  labelled "recorded-cost primary (protocol deviation)". Changing a pinned price, or keeping
  a pinned model at recorded cost, needs `--override-study-prices` and is stamped as a
  protocol deviation (otherwise exit 2).
- **Same-model re-issues** (an escalation clamped to the arm's one model, e.g. inkling then
  inkling in B) no longer refuse. An earlier hop is repriced at its model's uniform
  study/live ratio r: `r × (cost_usd − guard − live(served)) + study(served) + guard`.
  Refused (exit 2, slugs only) only when earlier hops mix models with different ratios, a
  model's study price is not one uniform multiple of its live price, or a live price does
  not reproduce its model's single-hop calls. A served model outside the lab's endpoints is
  kept at recorded cost, so it is reported as a constraint violation (exit 4), not as a
  pricing refusal.
- **Ambiguous hop cancellation is flagged.** A call where a failed hop's model also appears
  as a served hop is counted in `pricing.ambiguous_hop_calls` (a count only, in trial mode
  too). In full mode, V's lower bound is computed again with each such call at its larger
  plausible study cost (`v_lb_ambiguous_upper_cost`), and gate 2 passes only if both bounds
  pass.
- **Trial mode** keeps the projection and every stop rule on recorded cost, labelled so,
  because caps are enforced on recorded cost; study-price cost per arm is reported beside it
  as informational. The seal is unchanged. The §5.1 cross-check still compares recorded
  cost.

## 0.58.0 - B155 token self-read log

**Schema change: a new table.** `token_self_reads` is created by `create_all` at boot
(the app does this itself). No existing table changes, so `scripts/migrate_app_policies.py`
adds nothing for it, but the database user must be able to `CREATE TABLE` when the new
image starts.

### Added

- **Every successful `GET /v1/token` is logged (B155).** One content-free
  `token_self_reads` row per `200`: `token_id`, `application_id`, `at` (UTC), and the
  `User-Agent` and `x-routeforge-session` values cut to 200 characters (`null` when
  absent; any `rf_<env>_…` credential, and the caller's own secret, is stored as
  `[token]`). No IP, never the token or its hash. Refusals write nothing. A failed write
  keeps the same `200` and logs `token_self_read_record_failed` with `token_id`,
  `application_id`, `at`, a `request_id` and the error class (never the token or header
  text). Rows are pruned after `outcomes.retention_days`.
- **`GET /admin/token-self-reads` (admin only).** Lists those rows ordered by `at`, with
  `application_id` (repeated or comma-separated), `since`/`until` (ISO-8601) and `limit`
  (default 10 000; above 100 000 is a `422`). `has_more` flags a truncated page, and
  `next_after_at`/`next_after_id`, passed back as `after_at`/`after_id`, page through
  the rest exactly once. See `docs/reference/api-reference.md`.

## 0.58.0 - B81 hard effort suite

**Offline only.** No change to serving, routing, the schema or the lab; no migration.

### Added

- **`eval/suites/hard_effort.jsonl`, a harder suite for B81 (reasoning effort as a
  routing choice).** The B81 pilot scored 30/30 at effort low, medium and xhigh on
  `extended.jsonl`, so it showed the mechanism works but not whether effort changes
  quality. This suite has 120 cases in six families: word problems with distractors,
  calendar arithmetic, constraint puzzles, multi-hop lookups, short programs and table
  queries. Each family has four difficulty tiers (`d1`..`d4`, tag `difficulty`), with
  5 cases per tier.
  - Written by `eval/suites/build_hard_effort.py` (`--check`, `--seed`, `--per-cell`,
    `--out`). It is seeded, and difficulty is tuned through per-tier parameter tables. No
    case is selected by how a model scores. The generator's own solver computes every
    answer (the code family runs the program text shown in the prompt). A draw is dropped
    only when it is ill-posed, for example a puzzle without exactly one solution.
  - Workload tags reuse `extended.jsonl`'s slugs (`arithmetic`, `classification`,
    `reading`, `code`, `extraction`), so `scripts/effort_report.py` and an app's
    `reasoning_effort_workloads` table apply unchanged.
  - Every case is `onprem_only` with `pii_detection: regex`. Its text has no people's
    names and no SSN-, phone-, card- or account-shaped numbers, and a test checks that the
    regex detector flags nothing.
  - Built, not yet run: running it needs lab time coordinated with DevFoundry, outside the
    B121 windows.
- **Grader kind `final_answer`** (`app/eval/graders.py`). It scores the answer on the
  reply's last `ANSWER:` line (or the line after an empty one), or else on its last
  non-empty line, ignoring closed `<think>` blocks. The comparison ignores case, spacing,
  markdown emphasis, quotes, `\boxed{}`/`\text{}`, a unicode minus and a trailing full
  stop. When the expected answer is a number, the comparison is numeric and accepts
  thousands separators in groups of three and one trailing unit word. A reply that ends
  inside an unclosed `<think>` block always fails (`truncated_reasoning`), so a draft
  answer in cut-off reasoning is never scored. `grade_reply(spec, text, finish_reason)`
  returns the score and that reason, and also fails `finish_reason: "length"`
  (`truncated_output`). It is deterministic, with no model judge. `numeric` reads the *first* number, so it would score a correct
  reply that shows its working as wrong. The simulated backend answers it with
  `expected`, as it does for `exact`, `contains` and `numeric`.
- Tests: `tests/eval/test_hard_effort_suite.py`, `tests/eval/test_final_answer_grader.py`.
  The suite tests recompute every answer key from the prompt text with code separate
  from the generator (word problems, multi-hop, table queries, all calendar tiers,
  constraint puzzles and programs), so a wrong key fails even after regeneration.

## 0.58.0 - B121 analysis script

**Offline only.** No change to serving, routing, the schema or the lab; no migration.

### Added

- **`scripts/b121_analysis.py`, the B121 Switchyard vs cheap-only analysis** (protocol
  `docs/research/switchyard-vs-cheap-protocol.md` §7.1). It is adapted from
  `scripts/b109_pilot_analysis.py`, with three arms (A, D, B) and B109's gates replaced by
  B121's. It reuses `app/eval` for the outcome loader, the percentile interval, the Wilson
  interval and `switch_cost`. It joins DevFoundry's attempt export to
  `/admin/outcomes/export` on `attempt_ids` = `session`.
  - `--mode trial` prints only A's success, each arm's cost and projected cost, and the lab
    time, and checks every §6.2 stop rule (exit 3 if one fires). D's and B's verdicts are
    dropped when the export is loaded.
  - `--mode full` writes the verdict (gates 1 and 2, paired bootstrap, B = 20 000), the
    validity rules, the §5e, warm-prefix and cold-on-switch views, the secondary measures,
    the counterfactual production floors and the §5g cross-traffic summary to
    `report.json` and `report.md`.
  - Failure classes follow §5a with the §6.7 amendments: a budget-only `no_eligible` is
    agent, and a credential-cap 429 is infra and drops the spec from every arm.
    `--mechanical-rule {all-sessions,failed-only}` (default all-sessions; pending the
    owner, protocol §6.8) picks the §5a mechanical-rule variant for the verdict. The other
    variant is a sensitivity view. The trial always uses all-sessions.
  - Rows whose `scripted_check_isolation` (free text) does not start with `bwrap` are
    excluded and counted. An export without the
    `scripted_check_isolation` column is refused unless `--allow-missing-isolation` is
    given, which stamps the report "NOT ISOLATED, not valid for a verdict" (and stops a
    trial).
  - DevFoundry's confirmed `manual_review` (flag reasons) and `manual_verdict` columns,
    scored as DevFoundry's scorer does. A flagged row succeeds only when validation, the
    scripted check and `manual_verdict` all passed. With no verdict, its spec is excluded
    from every arm and counted. Any other verdict value refuses the file. A stray verdict on
    an unflagged row is ignored. Trial output gives exclusions only as an unlabelled total.
  - Full mode requires `--seed`, the pre-registered plan seed. Values outside their
    documented sets, a spec under two labels and a session shared by two attempts fail
    the run (exit 1). A refusal names only the column and the problem, plus the row index
    in full mode. It never names a value, a spec or an arm, so a refused trial file reveals
    nothing sealed.
  - Outcome rows that join no attempt are counted and costed, never dropped. Optional
    `--usage-export` / `--token-spend` run the §5.1 cross-check.
  - Run labels default to the neutral `t1` (trial) and `r1` (full run), and can be changed
    with `--trial-label` / `--run-label`. DevFoundry appends the label to the task title
    the agent sees.
  - Tests: `tests/eval/test_b121_analysis.py`. Trial output is checked byte for byte
    against many encodings of D's and B's verdicts, and the gates against an independent
    paired bootstrap. Fixtures: `tests/eval/fixtures/b121/`.

## 0.57.0 - B154

**Additive endpoint.** No change to the serving path, routing or the schema; no migration.

### Added

- **A token reads its own spend cap: `GET /v1/token` (B154).** Authenticated with the
  same bearer path as `/v1/chat/completions` (revocation, expiry, session binding and
  disabled applications included; every failure is the same `401 invalid_api_key`), it
  returns the calling token only: `token_id`, `application_id`, `name`, `max_spend_usd`, `spent_usd`, `reserved_usd`,
  `remaining_usd` (cap − spent − reserved, floored at 0; `null` with no cap) and `as_of`.
  Spend is the B82 ledger read the admin view shows. An uncapped token gets `null` cap and
  remainder; a service credential gets `403 service_credential_not_a_token`; a ledger error
  for a capped token is `503 admission_unavailable`. It is not a model request: no gate, no
  admission charge, no usage or `routing_outcomes` row. Never the secret, its hash, another
  token or another application, and not the token's B143 scope (an operator label stays
  unreadable to the holder). A 401 logs one content-free line. Not throttled; each call
  reads the database and stamps `last_used_at`. See `docs/reference/api-reference.md` (`GET /v1/token`).

## 0.57.0 - B153

### Fixed

- **`PUT /admin/infra/models/{slug}` no longer drops an env-sourced key when the body omits
  `api_key_env` (B153).** An omitted `api_key_env` now keeps the stored env-var name, as an
  omitted `api_key` already kept the stored encrypted key; only an explicit `null` clears it
  (detected with `model_fields_set`). Before, an edit that copied a `GET` row minus the key
  fields cleared the name, the re-probe got 401 and the model was saved disabled. Switching
  env -> stored and stored -> env, and `api_key: null`, work as before. A preserved env name
  also never follows the endpoint to a new scheme/host/port (`422`), like a stored key. The
  console form always sends `api_key_env` explicitly, so it is unaffected. Tests:
  `tests/test_b153_edit_keeps_key_env.py`.

## 0.57.0 - B72 step 6 (offline)

**Replay only.** No change to live routing, scoring, the serving path or the schema; no
migration. The live and shadow versions are parked.

### Added

- **Switch-cost replay in the policy simulator (B72 step 6, offline).**
  `scripts/policy_simulate.py --switch-cost [--switch-lambda X]` (λ_S, default `1.0`) groups
  the export's served model calls into sequences — same application and `trajectory_key`,
  else `session`, as B72 step 4 keys them; the anonymous key `-` is counted, not evaluated —
  and prices each endpoint switch as the previous call's prompt re-processed on the new
  endpoint at `input − cached_input` (`measured` from `cached_prompt_tokens`, else
  `estimated_from_growth`, else `unknown`; an endpoint with no cached-input price gets no
  invented discount and is flagged `no_cached_price`). It compares per-call ranking (the
  recorded scores, replayed) with a switch-aware pick among each call's recorded eligible
  candidates and writes `switch_cost.json` + `switch_cost.md`: sequences evaluated, switches
  per sequence, switch tokens and USD under both, decisions changed and the prefix-source mix.
  A call is replayed only when its floor is certain from the row — the served model was
  scored and sits exactly at the floor tier (`scoring.tier_downgrade.to`, else `tier_target`),
  with no escalation hop (including one recorded under `failover`), no enforced quality floor
  and no `failover` without `backend_errors`; otherwise it keeps its recorded choice, counted
  by reason (`escalation`, `quality_floor`, `no_floor`, `floor_uncertain`, …). On a replayed
  call neither strategy picks outside the recorded eligible set, below the floor tier, above a
  governance `max_tier`, off-prem on an `onprem_only` row, or a rejected or failed candidate;
  a one-candidate call never changes. **Exit `5`** with `not evaluable` and
  reason counts, nothing written, when no sequence has a choice. A mode of its own (exit `2`
  with any other mode). Without the flag every output is byte-identical. See
  `docs/reference/policy-simulator.md` §14.

## 0.56.0 - B72 step 4

**Migration: one additive index.** Run `scripts/migrate_app_policies.py` before rolling: it
creates `ix_routing_outcomes_app_ts` on `routing_outcomes (application_id, ts,
trajectory_key)` (`CONCURRENTLY IF NOT EXISTS` on Postgres). Until it exists `/health`
`schema_missing` names `routing_outcomes.ix_routing_outcomes_app_ts` (post-release indexes are
now reported there as `table.index_name`), and the trajectory list is slower. No column, no
table; pruning deletes only expired `trajectory_envelopes` rows. No routing, gate, placement
or envelope-semantics change.

### Added

- **Task-level reporting per trajectory (B72 step 4).**
  `GET /admin/applications/{app_id}/trajectories` lists an application's trajectories in a
  window (default 7 days), most recently active first, paged (`limit` ≤ 200, `next_offset`);
  `GET /admin/applications/{app_id}/trajectories/{trajectory_key}` returns the whole
  trajectory's summary — calls by status, cost (and guard cost), latency, first/last seen,
  models, model switches with cause (`policy` | `failover` | `score`), prompt and completion
  tokens, cached prompt tokens where reported (null otherwise), an estimate of re-sent prompt
  tokens and the uncached part of them, placement tightenings and inherited types — plus the
  per-call timeline and the envelope: what a call made now would inherit (`next_call_inherits`,
  read by the gate's own function; app-wide under `sticky`) and the key's own live types. The
  list window is at most 31 days and picks its page from the new index; the detail takes
  `since`/`until`/`offset` and pages from the newest calls. Admin session: any application; a service
  credential only its own (`403` otherwise). Content-free. See
  `docs/reference/routing-outcomes.md` §12.
- **Trajectories tab** on the per-application console page: list with window select, Refresh
  and Load more (no polling), and a detail drawer.

### Changed

- **Pruning of expired trajectory envelopes is bounded and delayed by a grace.** Rows go
  only once `expires_at <= now - SP_TRAJECTORY_PRUNE_GRACE_HOURS` (default 1; a negative or
  unparseable value falls back to it, and below 5 minutes it is raised to 5 minutes), at most 20 batches of 5000 per hourly run, each its own
  transaction, logged as a count. It now runs in its own guarded step instead of inside the
  observation-log prune's transaction, so a failure in one no longer rolls back the other.
  A property test shows pruning cannot change any envelope read at or after the prune time.

## 0.56.0 - B15(c)

No migration (no DB column; the `applications.langfuse_*` columns already exist). Admin API,
config and console only; nothing in the serving path changes.

### Added

- **Per-app Langfuse project provisioning, opt-in (B15(c)).** `config/serving.yaml`
  `observability.langfuse` gains `provision_projects` and `provision_on_create` (both
  `false`) and `org_public_key_env` / `org_secret_key_env` (env-var **names**, default
  `LANGFUSE_ORG_PUBLIC_KEY` / `LANGFUSE_ORG_SECRET_KEY`). New
  `POST /admin/applications/{app_id}/langfuse/provision` creates the app's own Langfuse
  project (named after the app id, metadata `routeforge_app` + `routeforge_app_created_at`)
  and a project key through Langfuse's organization API, and stores it like manual
  credentials (secret encrypted, never returned, never logged). Idempotent: an app with
  credentials gets `created: false` and they are never overwritten; a project left by a
  half-finished attempt for the same app is reused; one tagged for an earlier app with a
  reused id is refused. `409` switches off or partial credentials, `503` org-key env var
  unset (named), `502` Langfuse failure — nothing stored, the app stays on the shared
  project and `capture_io: full` stays refused (rule 2 unchanged). Outbound calls: 5 s
  connect / 10 s per phase / 30 s total, no redirects, 4 MiB body cap; a malformed 2xx body
  is a `502`. Never deletes a Langfuse project or key; retiring one is a documented manual
  step.
- The credential write is one conditional `UPDATE` (all four `langfuse_*` columns still
  empty, exactly one row changed): credentials saved while a provision runs (manual `PUT`,
  or another replica) are kept, and the provision answers `409
  credentials_changed_during_provision` naming the now-unused key id and project. Calls
  for one app are serialised per API process (in-process lock); across replicas a second,
  empty project can be left behind (Langfuse's name check is not a unique index). App ids
  under 3 characters get a `422` (Langfuse names are 3–60). New
  `store.set_langfuse_creds_if_empty`.
- `GET /admin/me` → `deployment.langfuse_provisioning`; the console's Telemetry step shows
  **Create a project for this app** only when it is true and the app has no credentials. A
  create response carries `langfuse_provisioning: {status, detail?}` when
  `provision_on_create` ran.
- Boot lint: `LANGFUSE_PROVISION_ON_CREATE_WITHOUT_PROVISION`,
  `LANGFUSE_PROVISION_WITHOUT_LANGFUSE`, `LANGFUSE_ORG_KEY_ENV_INVALID` (refuses a key pasted
  where an env-var name belongs, without echoing it).
- Helm (both charts): `langfuse.provisionProjects`, `provisionOnCreate`, `orgPublicKeyEnv`,
  `orgSecretKeyEnv`; compose passes `LANGFUSE_ORG_*` from `.env`.

### Changed

- **Behaviour change:** setting `LANGFUSE_ORG_PUBLIC_KEY` / `LANGFUSE_ORG_SECRET_KEY` no
  longer provisions a project on every `POST /admin/applications`. It now needs
  `provision_projects: true` and `provision_on_create: true`. The provisioner reads the key
  pair only from the env vars the config names (no hardcoded fallback).
- `LangfuseProvisioner` raises a content-free `ProvisionError` instead of returning `None`,
  and sends Langfuse's required `retention: 0` on project create (it was omitted).

### Requires

- Self-hosted Langfuse **Enterprise Edition** (`LANGFUSE_EE_LICENSE_KEY`) for the
  organization API; on OSS every call is 403 and the manual `PUT .../langfuse` path remains.

## 0.56.0 - B66 item 2

No migration. Offline policy simulator only (`app/eval/capacity_ranges.py`,
`app/eval/capacity_coverage.py`, `app/eval/capacity.py` report text,
`scripts/policy_simulate.py`, `scripts/capacity_block_coverage.py`); nothing in the serving
path changes, no DB column, no new dependency.

### Added

- **`--capacity-ranges`: a range on the capacity figures from a time-block bootstrap (B66
  item 2).** Opt-in, with `--uncertainty` (it uses `--bootstrap`, `--interval`, `--seed`), a
  stated capacity and `--proposal`. A circular block bootstrap of the window's per-bucket
  demand: each replicate draws `ceil(N / L)` blocks of `L` consecutive buckets (wrapping),
  seeded by `(seed, replicate, N, L)` only, so both arms, every endpoint and every limit share
  the draw and deltas are paired; deterministic, seed recorded. Block length `L = max(ceil(N^(1/3)),
  ceil(S99 / bucket) + 1, five minutes)`, every term printed; `--capacity-block SECONDS`
  lengthens it, never shortens it. Fewer than 20 whole blocks (design D5, unchanged) and the
  section says "Capacity figures are points: the window holds `b` blocks of `L` buckets, and
  a range needs 20." Ranges on `mean_window`, `buckets_over_share`, `requests_over_share`,
  `p95` (only with 10 buckets above its rank) and the paired proposed-minus-current change of
  the first two; **never on a peak** (pinned sentence: a resample cannot exceed the busiest
  bucket). New keys under `capacity.uncertainty` and `inputs.capacity.ranges` only with the
  flag. **Without it every output is byte-identical but for one sentence** (pinned against
  origin/main 73adfb2's CLI output, including capacity + `--uncertainty`, with exactly that
  sentence substituted; see Changed). Points of the capacity block are unchanged
  (conservation and row-order independence hold).
- **A memory check before any capacity range (review C-1).** For each ranged series the
  ratio `R = sqrt(V(M) / V(L))` of the overlapping-block-means variance at the longest block
  that keeps 20 blocks (`M = floor(N / 20)`) to that at the rule's block. Above 1.2 no range
  is printed (`insufficient`, `reason: "memory_longer_than_block"`, one pinned sentence, no
  brackets); otherwise the method line carries the largest `R`. New key
  `capacity.uncertainty.memory_check`, only under `--capacity-ranges`. Calibrated trip rates:
  Poisson 0.02, 10-minute MMPP 0.26, 60-minute MMPP 1.00, export-shaped 0.67–0.81 — a
  screen, not a guarantee (reference §11.10).
- **A coverage harness** (`app/eval/capacity_coverage.py`, `scripts/capacity_block_coverage.py`):
  independent synthetic streams with known truth (steady, bursty two-state, daily, and an
  export's own profiled shape) through the engine and the bootstrap. Steady 0.88–0.90,
  bursty 0.83–0.88 under the rule against 0.57–0.79 for an i.i.d. bucket bootstrap, daily
  over-covers (0.92–0.99), as stated. The bursty pass criterion is relaxed and stated (each
  figure within two Monte Carlo standard errors below 82%); the full harness tests are
  marked `slow` (`--run-slow` or `SP_RUN_SLOW=1`; marker registered in `pyproject.toml`),
  with a fast smoke test in the default run. The script fits the hour-level sojourn to the
  export's variance-time curve, prints the model's curve beside the export's, and exits `3`
  when the export-shaped process is not adequate.
- **On the 2026-12-27 day-long lab export the ranges are not adequate** (harness: 0.63–0.67
  under the rule's 13-minute blocks; 0.79–0.83 at the longest block that keeps 20 blocks):
  its traffic has memory of hours. The memory check now says so in the engine:
  `--capacity-ranges` prints `insufficient` (`R` 1.34 output tokens, 1.28 concurrency).
- **The four committed lab runs** (`docs/research/data/live-dgx-lab-2026-10-0{8,9}*`) are
  pinned `insufficient`: 17 / 17 / 31 / 31 buckets, 3 / 3 / 6 / 6 blocks.

### Changed

- **`NO_RANGE_NOTE`'s last sentence** (capacity with `--uncertainty`, without
  `--capacity-ranges`) now reads "Ranges from resampling whole blocks of time are opt-in:
  `--capacity-ranges`." instead of "Resampling whole blocks of time is not built." It never
  prints beside ranges or an `insufficient` sentence. Under `--capacity-ranges` the shadow
  load table prints "The load table carries no range; `--capacity-ranges` puts ranges on the
  proposal's capacity section only." instead. Reports that pinned the old sentence change in
  that sentence only.

## 0.56.0 - B66 item 6

No migration. Offline policy simulator only (`app/eval/capacity.py`, `app/eval/shadow.py`);
nothing in the serving path changes, and no DB column.

### Changed

- **Output tokens are spread over the generation against a stated
  `output_tokens_per_minute` (B66 item 6, approach A).** A row's completion tokens used to
  be counted in the bucket it arrived in, although the endpoint produces them over the
  whole service time; on the 2026-12-26 lab export 20.7% of `inkling-2-mini`'s output
  tokens came from requests that ran past their arrival bucket, past the design's 10%
  trigger. For an endpoint that states the limit (in either arm: both arms then share the
  spread basis), each row's tokens are now spread evenly
  over `[arrival, arrival + S)`, `S` its service time in that arm exactly as item 3 resolves
  it (recorded, fitted with its clamp, mean, replay, asserted), in whole tokens: each bucket
  gets the whole part of its share of the milliseconds and the leftover tokens go to the
  largest remainders, earlier bucket first on a tie, so an endpoint's output tokens are
  **conserved exactly** and do not depend on row order. A row with no service time, or a
  tier default, is not spread. **`tokens_per_minute` (an admission quota) and request counts
  stay in the arrival bucket.** It applies in both arms, every scenario, and item 4's shadow
  load table (same engine). **Figures change by design wherever an
  `output_tokens_per_minute` is stated, on every export, old ones included:** that limit's
  utilisation (peak, p95, both averages, buckets over and the requests arriving in them),
  `demand.output_tokens_per_minute`, and a headline peak on that limit; on the lab export
  the peak minute fell from 169% to 134% of a stated 20,000 a minute, with the window
  average unchanged. With no `output_tokens_per_minute` stated, every figure is unchanged
  (pinned against blocks written by the code before this change). The spread assumes a
  constant decode rate with no time to the first token: the report says it is an
  assumption, not a measurement.
- **The capacity caveat names the spread** (one clause; the caveat is now 26 lines), and the
  spanning-share note now reads "... run past the bucket they arrived in; `m%` were spread
  out of the bucket they arrived in into the buckets after it."

### Added

- Beside a stated `output_tokens_per_minute`, per endpoint per arm:
  `output_tokens_moved_share` (the tokens the spread put outside their arrival bucket),
  `output_tokens_after_window` and `output_tokens_after_window_share` (tokens spread past
  the window's last bucket: in no bucket, counted so conservation holds, with a note when
  any). `output_tokens_spanning_share` stays. A note says once how tokens are spread and
  what that assumes; the shadow-prices `capacity` head gains `output_tokens_spread: true`
  when the limit is stated. Reference §11.5, §11.8, §11.9, §8.8.

## 0.56.0 - B67 item 5 (branch 2)

No migration. Offline evaluation bench only; nothing in the serving path changes
(`app/gateway`, `app/api`, `app/policy` untouched).

### Added

- **`--from-run DIR`: replay a recorded live bench run offline, with no model call (B67
  item 5).** `scripts/feasible_bench.py --from-run results/<live>` loads the run's
  `matrix.jsonl`, `confidences.jsonl`, `run.json` and `metrics.json` and scores every
  strategy over them instead of sweeping. The pipeline runs on a tripwire backend whose
  `generate` raises (a replay that reaches it exits 2); the gate and `feasible_set` are
  re-run per case and each case's eligible set must equal the endpoints the run swept;
  the post-compression token count the router arms score is re-derived by the real
  pipeline stopped at the gateway. Refused, naming the reason (exit 1): a missing directory
  or file, a simulated run, a suite or endpoint file whose digest is not the run's, a
  different `--seconds-per-case`, an eligible-set mismatch, an inconsistent or unusable
  confidence line, `--out` equal to the run directory, and `--live`, `--seed`,
  `--efforts`, `--keep-text` or `--check-seeds`. With the run's own flags a replay
  reproduces its `metrics.json`, `choices.jsonl`, `matrix.jsonl` and `confidences.jsonl`
  byte for byte (pinned with and without `--escalation`; also checked on the one recorded
  lab run). A run recorded without `--escalation` can be replayed with it. `run.json` gains
  a `replay` block (`model_calls: 0`, the recorded stamp, `config_matches_recorded`,
  `detector_recorded`, `choices_checked`). Every live run now stamps `run.json` `serving`
  (the effective deployment detector and a digest of the pre-gateway serving keys, the
  detector and `context_optimization`); a replay under different values is refused (exit
  1, naming them). For a run that predates the stamp the replay warns and stays unverified
  in its own `run.json`. Live runs and replays also record `input_hashes` (suite,
  endpoints, variants, baseline-candidate, floor-bounds). When the flags, base config,
  `git_sha` and every input digest all equal the recorded run's, a replay whose
  `choices.jsonl` differs from the recorded one is refused. Otherwise the check is
  skipped, `choices_check_skipped` names why, and a warning says fidelity is
  unverified. A run's `git_sha` now carries `-dirty` for uncommitted tracked changes
  (which skips the check) and, with no git checkout, falls back to the image's
  `ROUTEFORGE_COMMIT` / `RELEASE_COMMIT` before `unknown`.
- **`--escalation-sweep [LIST]`: a descriptive threshold table (needs `--escalation`, live
  or replayed).** For every threshold in `LIST` (`0.8,0.9` or `A:B:STEP`; default 0.6 to
  0.99), the baseline router arms are re-scored with only the threshold changed:
  `escalation_sweep.json` / `.md` give each arm's pass rate, regrets, mean cost,
  `escalated_share`, `repeat_calls`, `escalation_skipped`, `exhausted_after_paid` and
  `floor_violations`, plus spec §9.2's operating point (`catch_rate`, `needless_rate`,
  `escalated_share`, `failing_among_escalated`) on logprob answers for every eligible
  endpoint and as routed, by tier and group, with the 0.9-default share beside it. No
  verdict, no Holm, no row marked ("N thresholds shown, none judged"; not a held-out
  result); a rule-8 floor violation at any swept threshold still exits 2. Guide:
  `docs/guides/feasible-route-bench.md` §5, §6.6, §7.

### Changed

- The three escalation keys' refusal reason without `--escalation` now offers both ways:
  "it needs --escalation, on a live run or on a recorded one replayed with --from-run".
  `--escalation` is accepted with `--from-run` as well as `--live`.

## 0.56.0 - B66 item 4

No migration. Offline policy simulator only (`app/eval/shadow.py`, `app/eval/capacity.py`,
`scripts/policy_simulate.py`); nothing in the serving path changes, and no DB column.

### Added

- **The load under each shadow-price relaxation (B66 item 4).** With a stated capacity, the
  shadow-prices section gains a table, "Load under each relaxation": per binding
  **non-security** relaxation, the relaxed arm's most loaded stated limit in the existing
  never-alone form (peak / avg / p95, share of buckets over 100%), the endpoints whose demand
  differs from the baseline, replay's share of a moved endpoint's service time when it is a
  tenth or more (with a fixed caution when it is the snapshot's latency signal), and the baseline's headline in brackets. The load is over every selected
  row (out-of-scope rows keep their baseline arm in both), at the baseline world's limits and
  volume in both arms (with `--proposal`, its proposed arm's). Its rows are the price
  tables' rows in their order, and it **changes no price, no count and no order** (tested,
  with and without capacity). A fixed sentence under it says so. **A security relaxation
  shows no load** — `not shown (price of a protection)`, with one fixed sentence: a
  protection is never presented as a capacity lever (spec §9.4). New keys:
  `shadow_prices.capacity`, and `capacity` on each binding non-security entry. Points only
  with `--uncertainty`. Reference §8.8.

### Changed

- **`--capacity` with `--shadow-prices` alone is accepted** (it was exit 2: "shadow prices
  alone have no proposed arm to measure"). `--capacity` with none of `--proposal`,
  `--scenarios` and `--shadow-prices` is still exit 2; every other refusal is unchanged.
- **A shadow-only run against a snapshot that declares limits** on its onboarded rows now
  gains the load table, the rule proposal runs already follow. With no capacity stated
  anywhere, shadow-prices output is byte-identical (pinned against the golden files).

## 0.56.0 - B67 item 5 (branch 1)

No migration. Offline evaluation bench only; nothing in the serving path changes
(`app/gateway`, `app/api`, `app/policy` untouched).

### Added

- **Every live bench run records its answers' confidences (B67 item 5).**
  `scripts/feasible_bench.py --live` also writes `confidences.jsonl`: per successful sweep
  row, `case_id`, `endpoint`, `answer_confidence` (unrounded) and
  `answer_confidence_source` (`logprob` | `default`), read from the gateway's own
  `step="router"` record. Content-free, no extra call. `run.json` gains a `confidence`
  block (temperature, rows, count per source). A simulated run writes neither.
- **`--escalation`: escalation-aware evaluation in the router-version check (needs
  `--live`).** Every router arm (cold, online and its breaker control, warm-prior,
  variants, `router_floor`, the `:candidate` arms; baseline and candidate alike) replays
  `Gateway.run`'s confidence escalation over the sweep matrix from the recorded
  confidences, **0 extra calls**: each hop's answer is that endpoint's sweep answer. A
  property test pins the replay hop for hop to the real gateway (failover, the onprem
  clamp, escalation skipped, failover past the cap after a paid answer). A repeat call to
  the same endpoint reuses its row and is counted (`repeat_calls`). Cost sums every paid
  answer. A candidate may then state `confidence_escalation_threshold`, `max_escalations`
  and `confidence_logprob_temperature` (a `logprob` confidence is re-mapped exactly,
  `c ** (T_run / T)`; a `default` 0.9 never moves), each range-checked by name.
  `choices.jsonl` gains `hops`; `metrics.json` an `escalation` section and
  `policy.floor_violations`; `check.json`/`check.md` an `escalation` block
  (`cases_changed`, `repeat_calls`, `default_confidence_share`, `constant_confidence`) and
  fixed texts. An independent rule-8 check (each hop's floor recomputed from the policy
  context and the bench's own tier order) makes any hop below its floor, or off-prem on an
  `onprem_only` case, exit 2. Refused (exit 1): without `--live`, with `--check-seeds`,
  with effort-first escalation in enforce mode, and on a served row with no recorded
  confidence. Without the flag every output is byte-identical. Guide:
  `docs/guides/feasible-route-bench.md` §4, §6.3, §6.6.

### Changed

- The three escalation keys' refusal reason without `--escalation` is now "it needs
  --escalation on a live run" (since branch 2: "or on a recorded one replayed with
  --from-run").

## 0.56.0 - B66 item 3

No migration. Offline policy simulator only (`app/eval/capacity.py`); nothing in the serving
path changes.

### Added

- **A moved request's service time is fitted on its completion tokens (B66 item 3).** Where
  an endpoint's own served calls carry `backend_ms`, the capacity model fits a straight
  line of `backend_ms` on completion tokens per endpoint (exact least squares; fit set:
  calls served alone, backend-reported completion count, no streamed `verify_mode`) and
  gives that line, at the row's own completion count, to every row that used to get the
  endpoint's mean: a row an arm moves there, and a row recorded as failed that an arm routes
  there. Five gates (30 rows; 5 distinct counts over at least 32 tokens; slope ≥ 0; line ≥ 0
  at the range start; a time-split check — possible only when the earlier half itself has
  that spread, else `check_not_possible` — that the earlier half's line beats its mean,
  strictly, on the later half) decide whether it is used; a failed gate keeps the mean and is
  named. Completions outside the fitted range are clamped, counted (`fit_clamped_rows`) and
  disclosed (`fit_clamped_share`, a sentence at 10% or more); a failure row, fitted at
  RouteForge's output estimate, is counted apart (`fit_estimated_rows`, with a note). New
  keys: `capacity.service_fits`, `service_time_sources.endpoint_fit`, `fit_estimated_rows`,
  `fit_clamped_rows`, `fit_clamped_share` — present only when some endpoint has a fit set.
  A straight line under-predicts the shortest calls: on the lab's first `backend_ms` export
  the bottom quartile was fitted 33.5% low (top quartile: fit +3.2%, mean −75.8%);
  reference §11.9. **On by default** whenever a fit passes its gates;
  this changes the current arm's figures too on a new export with routed failure rows.
- **A disclosure for output tokens counted in their arrival bucket (B66 item 6, disclosure
  only).** Beside a stated `output_tokens_per_minute`, each arm reports
  `output_tokens_spanning_share`: the share of its output tokens on the endpoint from
  requests that run past their arrival bucket, with a sentence at 10% or more. No figure
  changes; tokens are still not spread. **A run that states `output_tokens_per_minute` gains
  this one key on every export, old ones included.**

### Changed

- **The capacity caveat names the fit.** "otherwise that endpoint's mean recorded latency"
  now reads "otherwise, where the endpoint's own served calls support it, a straight-line
  fit of their backend time on completion tokens, else that endpoint's mean recorded
  latency" (every capacity report's text; reference §11.7 quotes it). An export written
  before `backend_ms` (2026-12-25) has no fit set and its capacity **figures are unchanged**
  (pinned against blocks written by the previous code); the additive exceptions are item 6's
  key beside a stated `output_tokens_per_minute` and this caveat text. Reference:
  `docs/reference/policy-simulator.md` §11.5, §11.7-§11.9.

## 0.55.0 - B152

**Migration: run `ALTER TABLE routing_outcomes ADD COLUMN IF NOT EXISTS guard_block JSON;`
before rolling** (or `scripts/migrate_app_policies.py`). `/health` `schema_missing` lists it
until then.

### Added

- **A refused request now records which guard layer, category and rule refused it (B152).**
  `routing_outcomes.guard_block` (content-free JSON; `content_blocked` and
  `content_guard_unavailable` rows only) feeds a new `guard` field on `GET /admin/rejections`
  items, the outcomes export, and one line per layer under the reason in the console's
  Rejections panel. Docs: `docs/reference/routing-outcomes.md`, `content-guard.md`,
  `api-reference.md`.

## 0.55.0 - B67 items 6-7

No migration. Offline evaluation bench only; nothing in the serving path changes.

### Added

- **A baseline overlay for the router-version check (B67 item 6).**
  `scripts/feasible_bench.py --candidate B.yaml --baseline-candidate A.yaml` compares two
  candidate files with each other. `A.yaml` (same `routeforge.router-candidate/v1` format
  and validation as `--candidate`) is laid over the loaded config in a scratch config
  directory, which is loaded and must pass the boot's config lint, then deleted; the real
  config is never written. A violation is refused by name (exit 1, before any output). The
  baseline router arms run on that overlay; the candidate is laid over the loaded config;
  the sweep, the gate and the non-router strategies stay on the loaded config.
  `check.json`, `run.json` and `seeds.json` gain a `baseline` block (`source:
  candidate_overlay`, id, name, routing, `routing_policy_version`); `check.md`,
  `report.md`, `seeds.md` and stdout say `baseline: candidate <name> (overlay)`. Without
  the flag every output is byte-identical. Guide: `docs/guides/feasible-route-bench.md` §6.5.

### Changed

- **The starter suite is 36 cases (B67 item 7).** 14 synthetic cases appended (the 22
  originals unchanged and first): three more `escalated` claims, one more `onprem_only`
  request, five `passthrough` cases (`any` and `onprem_only`) and five
  `model_input: raw` + `client_output: redact` claims at `onprem_only`. Every placement and
  protection group, by tag and by compiled policy, has at least five cases;
  `tests/eval/test_starter_suite.py` fails if one drops below. Figures from the starter
  suite change with it (research §22.5.1 has the re-run); the bench goldens do not, since
  they run on their own copy of the suite.

## 0.54.0 - B66 part 2

**Migration: apply before rolling this image.** `routing_outcomes` gains two nullable
columns; run `scripts/migrate_app_policies.py`, or the ALTERs, first:

```sql
ALTER TABLE routing_outcomes ADD COLUMN IF NOT EXISTS backend_ms INTEGER;
ALTER TABLE routing_outcomes ADD COLUMN IF NOT EXISTS request_started_at TIMESTAMP WITH TIME ZONE;
```

### Added

- **The outcome row records the served backend call's own duration and the request's
  start (B66 item 9).** `backend_ms` is the served attempt's backend-call time in whole
  milliseconds (rounded down, so never above `latency_ms`): after a failover, the attempt
  that served; after an escalation, the last call. NULL on a semantic-cache hit and on
  rows with no served call. `request_started_at` is when the `/v1/chat/completions` handler
  started (UTC), on every row of the request; the export writes it in ISO-8601 with an
  offset. Both are content-free. Reference: `docs/reference/routing-outcomes.md` §3.2.
- **The capacity model uses them when present (B66 item 9).** A row with
  `request_started_at` arrives then instead of at `ts − latency_ms`; a row with
  `backend_ms` takes it as its service time where it is replayed on the endpoint that
  answered it, also after a failover. `rows.backend_ms` / `rows.request_started_at`
  count such rows, and the report says so in a note. Rows written before the columns
  are placed exactly as before, and the block carries no new key for them.
  Reference: `docs/reference/policy-simulator.md` §11.5.

### Changed

- **Capacity accumulation is a difference array (B66 item 8).** A row's service time is
  placed as its two partial buckets plus one run of full buckets, summed once per endpoint
  and application: O(1) per row instead of a step per bucket. The figures are unchanged
  (exact integer milliseconds; property-tested against the stepping).

### Fixed

- **Capacity report edge cases (B66 item 10).** A non-zero number below 5e-13 is no longer
  printed as `0.`; a time under 50 ms reads `less than 0.1 s`, not `0 s`; where an arm's
  concurrency is withheld (a tier default), `active_buckets` no longer counts buckets that
  only tier-default service time reaches (`mean_active` follows); the missing-service-time
  hint names the literal proposal paths (`endpoints.update.<slug>.latency_ms`, or
  `latency_ms` on its `endpoints.add` entry). The research mutation table
  (§21.5.3) is re-run on this engine.

## 0.54.0 - B151

### Fixed

- **A keepalive-streamed request keeps its usage and outcome row through a second cancel,
  and a task that finished is not recorded `cancelled` (B151).** Every settlement row write
  (the generator's cancelled, served and exception rows, and `settle()`, which now also
  retrieves the cancelled task inside the same detached task) runs as its own shielded
  task, so a second native cancel of the caller (for example a shutdown during a
  client-abort cleanup) can't lose the row. After such a cancel the admission slot can be
  released while the write is still finishing, so a new request may pass admission just
  before this one's cost lands. The disconnect branch records `cancelled` only when the
  task was actually cancelled; one that completed is settled as served, with its real cost.

## 0.53.0 - B81 step 2a

**Ships OFF.** The `reasoning_effort_routing` block in `config/routing.yaml` is shipped
commented out, so the mode is `off`, the shipped `routing_policy_version` is unchanged on
upgrade, and an app that does not opt in is identical to step 1 in its decisions,
response, wire bodies, trace attributes and cache keys. Its outcome rows do gain the five
new columns: `reasoning_effort_arm`, `_shadow` and `_reason` are NULL, and
`reasoning_effort_source` is `client` (with `reasoning_effort_sent` the client's level)
when the client sent a level, else `none`. A client-sent `reasoning_effort` is never
changed, on any path.

### Added

- **The router can choose a reasoning effort for an opted-in app (B81 step 2a).** When a
  client sends no `reasoning_effort`, an app on `enforce` can be sent a level taken from
  an operator table. Reference: `docs/reference/per-app-config.md`.
  - **Ceiling and per-app fields.** The deployment ceiling is
    `routing.yaml` `reasoning_effort_routing.mode` (`off | shadow | enforce`, default
    `off`). Per app: `reasoning_effort_routing` (`off | shadow | enforce`, null inherits
    the ceiling capped at `shadow`), `reasoning_effort_sample_rate` (0-1) and
    `reasoning_effort_workloads` (workload -> level). The effective mode is
    `min(ceiling, app)`. An unparseable stored value denies the app to `off`; the admin
    API refuses it with a 422.
  - **The operator table and level range.** `reasoning_effort_routing.workloads`
    (workload -> level), a `default` level (null = abstain with `no_entry`) and
    `levels: {min, max}` (default `low`..`high`). The router rounds **up** to the
    smallest declared level within range, never down; with no client output cap the
    upper bound is `min(levels.max, medium)` (`uncapped_clamp`).
  - **Chosen after model selection, on declared on-prem endpoints only.** `choose_effort`
    runs at the end of every `Router.select`, so each failover or escalation re-select
    recomputes it. Ranking, candidate names, `sp.scoring`, the conflicting core and
    eligibility are untouched. A router-chosen level is sent only to an `onprem` model
    reached as `openai/<slug>` that has **declared** `reasoning_efforts`; never to a cloud
    candidate (`cloud_candidate`) or an undeclared one (`undeclared`).
  - **Hard abstain.** A high-risk request, `require_verification`, or a set escalation
    floor (`min_tier`) is never sent a router-chosen level (`risk_floor`), with no
    override. The other reasons are closed enums: `no_entry`, `level_not_declared`,
    `quality_floor`, `sample_out`, `workload_table`, `default`, `uncapped_clamp`,
    `escalated`, `mode_off`.
  - **Records and the response stamp.** `DecisionRecord`, `sp.reasoning_effort_*` and
    five `routing_outcomes` columns carry what was sent, its source (`router | client |
    none`), the reason, the shadow choice and the arm. All are content-free closed enums;
    no Prometheus label is added. The response `policy` block names the level
    (`reasoning_effort`, `reasoning_effort_source: router`) only when the router sent it.
  - **Cache keying.** The semantic cache keys on the planned level and stores only when
    the level actually sent matches it (`effort_mismatch` otherwise), so a router-chosen
    answer is never served to a request planned at another level, and the `none`
    partition never meets the absent (model default) one.
  - **The simulator replays the choice.** `scripts/policy_simulate.py` recomputes the
    effort per row, reports an effort agreement (the `--min-agreement` gate takes the
    lowest of model, outcome and effort), and prices a changed level at the observed
    median completion tokens of (model, level) with at least 20 recorded rows. That cost
    is an **estimate**, and the report prints how many rows were estimated and how many
    could not be priced. The shadow-prices section, the narrowing forecast and the
    Switchyard advisor report price a changed level the same way and print the same
    counts.
  - **Sampled arms and the effort report.** Under `enforce`,
    `reasoning_effort_sample_rate` assigns each eligible request by a hash of
    `"effort:" + request_id` (salted, so it is independent of B108's adaptive arm at equal
    rates). The arm belongs to the REQUEST: it is fixed before any candidate is known and
    recorded on every outcome row of the request -- served, failed over to a cloud or
    undeclared model, failed, or a semantic-cache hit -- so treatment's failures stay in
    the comparison. `treatment` is sent the level, `control` is sent nothing and records the shadow
    choice. New `scripts/effort_report.py` (`app/eval/effort_report.py`) reads
    `GET /admin/outcomes/export` and compares the arms per (app, workload), pre-treatment
    strata only (the served model is a descriptive outcome, never a stratum): cost,
    completion and reasoning tokens, p50/p95 latency, a projected monthly saving labelled
    as an estimate over the group's own span (withheld under one day), and a separate verdict per quality signal (`feedback`,
    `verify_passed`, `escalation`, `length_rate`, `empty_reply_rate`): `no_loss_detected |
    loss_detected | insufficient_data`, by bootstrap and Holm's correction (B67), never
    blended. Too few rows per arm (default 30) is warned about and every verdict is
    `insufficient_data`; rows with no arm (pre-2a) are excluded and counted.
  - **`--efforts` bench sweep.** `scripts/feasible_bench.py --efforts low,medium,high`
    also runs each case at each level, sent as the client's value, single-shot
    (escalation 0, caches off), on a separate pipeline; it writes `efforts.jsonl` and
    `efforts.json` and changes no other output. An endpoint file entry may declare
    `reasoning_efforts`: a declaring endpoint is swept only at its declared levels (the
    rest listed as skipped), an undeclared one at every requested level. An unknown level
    exits 2.
  - **Effort-first escalation (off).** With `escalate_effort_first: true`, a low-confidence
    router-sent hop is re-sent once to the same model at the next declared level before
    any tier escalation, only where a tier escalation would run today. It shares
    `max_escalations`, so a request never makes more calls than before. A failed re-send
    keeps the served answer and is marked `effort_escalation` in `backend_errors`.

### Migration

Apply these `ALTER`s **before** rolling the image: the policy row is read on every
request. Then check `/health` `schema_missing`. `scripts/migrate_app_policies.py` adds the
same columns.

```sql
-- app_policies (3)
ALTER TABLE app_policies ADD COLUMN IF NOT EXISTS reasoning_effort_routing VARCHAR(8);
ALTER TABLE app_policies ADD COLUMN IF NOT EXISTS reasoning_effort_sample_rate DOUBLE PRECISION;
ALTER TABLE app_policies ADD COLUMN IF NOT EXISTS reasoning_effort_workloads JSON;
-- routing_outcomes (5)
ALTER TABLE routing_outcomes ADD COLUMN IF NOT EXISTS reasoning_effort_sent VARCHAR(16);
ALTER TABLE routing_outcomes ADD COLUMN IF NOT EXISTS reasoning_effort_source VARCHAR(8);
ALTER TABLE routing_outcomes ADD COLUMN IF NOT EXISTS reasoning_effort_reason VARCHAR(24);
ALTER TABLE routing_outcomes ADD COLUMN IF NOT EXISTS reasoning_effort_shadow VARCHAR(16);
ALTER TABLE routing_outcomes ADD COLUMN IF NOT EXISTS reasoning_effort_arm VARCHAR(10);
```

## 0.52.0 - B149

### Fixed

- **A keepalive stream that is never iterated no longer orphans its pipeline task (B149).**
  A streamed request whose verified answer outlasts `serving.stream_keepalive_s` is
  answered by an SSE keepalive stream. The pipeline task is now settled by the response's
  ASGI call, not only by the body generator: if `http.response.start` fails, a send fails
  mid-body, the body is never iterated, or the ASGI call is cancelled, the still-running
  task is cancelled and metered `cancelled` (usage row and routing outcome) exactly once,
  and the concurrency slot is released only after that. Metering is tracked explicitly,
  not inferred from the task having finished: a task that completed (or raised) while
  the first send was blocked, and whose send then failed, is metered as served (`ok`,
  real cost) or by its exception outcome, never left unrecorded. A stream that
  completes is metered once, as before. No wire-shape change. Tests:
  `tests/test_keepalive_orphan_b149.py`.

## 0.52.0 - B150

### Added

- **`routing_outcomes` records the floor's risk class (B150).** Two nullable, content-free
  columns: `floor_risk_class` (the class the router's tier floor used; equals `risk_class`
  unless the app's `risk_min_score` lowered it) and `risk_ignored_entities`
  (`{TYPE: span count}` the bar set aside; never a value or score). Both are in
  `GET /admin/outcomes/export`. The policy simulator and the shadow-price replay now prefer
  the recorded floor (lower-only; rows without it replay as before), so the forecast for an
  app that opted into `risk_min_score` no longer over-predicts mid-tier traffic. **Release
  note: run the two ALTERs in `docs/reference/routing-outcomes.md` (or
  `scripts/migrate_app_policies.py`) before rolling the image.**

## 0.52.0 - B65 item 3

### Fixed

- **The simulator's pre-run cost line is refitted and prints a range (B65 item 3).** The
  estimate was two unit costs; it is now three (`ROW_SECONDS` 0.2 µs, `STRATUM_SECONDS`
  24 µs, plus `SETUP_ROW_SECONDS` 12 µs once per row) fitted to a 3x3 grid of synthetic
  shapes (rows 1k/10k/50k x applications 1/10/1000), and the line prints
  `about A-B s` -- the estimate divided and multiplied by 1.5 (`RANGE_FACTOR`; the worst
  measured `actual/estimate` was 1.19, the lowest 0.81). On the current code the old figures
  over-predicted by 1.4-2.4x on this grid (the 2.5x under-prediction in the entry did not
  reproduce; the engine was sped up since). Measurement: `scripts/measure_bootstrap_cost.py`.
  Wording otherwise unchanged. B65 is now fixed in full.

## 0.51.0 - B81 step 1

### Fixed

- **`reasoning_effort` now reaches on-prem models (B81).** It was dropped on the floor:
  not forwarded, and litellm's `drop_params` would have removed it anyway for every
  onboarded `openai/<slug>` model. It is now a declared `/v1/chat/completions` field
  (`none | minimal | low | medium | high | xhigh | max`, the pinned openai SDK's enum),
  forwarded verbatim to on-prem OpenAI-compatible models on the plain and streaming paths
  (exempted from `drop_params` there only). Cloud providers get litellm's own mapping
  (e.g. Bedrock thinking), with `drop_params` as before. RouteForge never changes it. Any other value is `422 invalid_request`. A request without
  it is unchanged on the wire.

### Added

- **Per-model `reasoning_efforts` declaration.** Optional on `POST`/`PUT
  /admin/infra/models` (non-empty list; full-replace; new nullable
  `onboarded_models.reasoning_efforts` JSON column via `scripts/migrate_app_policies.py`),
  console checkboxes, folded into `sp.endpoint_registry_version` when declared, exported in
  `GET /admin/config-snapshot`. Undeclared = eligible for every request.
- **Feasible-set stage `reasoning_effort_unsupported`.** A model whose declaration leaves
  out the request's level is ineligible; an empty set is a `422` whose conflicting core
  names the new non-security requirement `reasoning_effort` (source `request`). It runs
  after the endpoint's app allowlist, so another application's endpoint is never described.
  The client's level never lowers the risk/escalation floor: if only sub-floor models
  support it the request is rejected (core `reasoning_effort` + `risk_floor`).
- **Recorded.** `reasoning_effort` on router/gateway `DecisionRecord`s (absent when not
  sent), `sp.reasoning_effort` on router spans (`unset` when not sent), and a nullable
  `routing_outcomes.reasoning_effort` column (run the ALTER in
  `docs/reference/routing-outcomes.md` before rolling), in the export; the policy simulator
  replays it.
- **The semantic cache keys on the requested `reasoning_effort`.** Same prompt at a different
  level is a miss; "absent" is its own key, distinct from `none`. Cache entries made before
  this change are keyed as "absent" (they serve only requests that send no effort).
- Step 2 (routing over (endpoint, model, effort)) stays open.

## 0.51.0 - B67 (part) evaluation follow-ups 1-4

### Added

- **The answer confidence on the record (B67 item 1).** Each `step="router"`
  DecisionRecord carries `answer_confidence` (the figure the escalation rule read) and
  `answer_confidence_source` -- `logprob` (from the provider's token logprobs), `default`
  (a fixed stand-in such as `DEFAULT_CONFIDENCE = 0.9`) or `none` (a streamed answer).
  The hop span carries `sp.answer_confidence` / `sp.answer_confidence_source`, and
  `routing_outcomes` (and `GET /admin/outcomes/export`) the first answer's pair -- the
  figure compared against the escalation threshold. Recording
  only: escalation is unchanged. **Release note: run the two ALTERs in
  `docs/reference/routing-outcomes.md` (or `scripts/migrate_app_policies.py`) before
  rolling the image.**
- **Compiled-policy groups (B67 item 2).** `--group-report` and the router-version check
  also group by `compiled_placement` and `compiled_protection` -- the residency and
  protection each case ran under after the gate -- beside the author tags, and list every
  case whose tag disagrees (`label_mismatches`, cause `tag_differs`, `ceiling_forced` or `gate_raised`, judged against
  the policy as written). The
  check shows the compiled groups but judges them only with `--judge-compiled-groups`, so
  no existing verdict changes; then it skips a compiled group holding the same cases as one
  already judged.
- **`--check-seeds A-B` (B67 item 3).** The check at every simulation seed in the range,
  each seed exactly its single run, with `seeds.json` / `seeds.md`. Seeds that disagree
  are `inconclusive` (exit 4), never a pass; a hard failure at any seed exits 2.
- **Multiplicity (B67 item 4).** The CLI prints the number of figures judged beside the
  verdict (`check.md` already did). `--check-holm` applies Holm's step-down to the
  regression calls; a demoted call reads `inconclusive (holm-demoted)`. The default
  `check.json` is unchanged by `--check-holm`'s addition.

### Changed

- `--seed` now defaults to unset (still 0 when not given) so `--check-seeds` can refuse it.
  A plain run is byte-identical (the bench golden is unchanged).
- `groups.json` / `groups.md` from a run now carry the two compiled dimensions, the
  `label_mismatches` list and one more caveat; `check.json` shows the compiled groups,
  unjudged.

## 0.51.0 - B66 (part)

### Added

- **Capacity declared on the onboarded endpoint (B66 item 1).** `POST`/`PUT
  /admin/infra/models` take optional `declared_requests_per_minute`, `declared_tokens_per_minute` and
  `declared_output_tokens_per_minute` (finite numbers > 0; full-replace; three new nullable
  `onboarded_models` columns, added to `scripts/migrate_app_policies.py`), shown in the
  console's onboard/edit form and exported -- with `max_concurrent` -- on each `onboarded`
  row of `GET /admin/config-snapshot` (same schema version; older snapshots still load).
  **They are declarations: nothing at request time reads them.** `max_concurrent` stays
  B82's one *enforced* limit and is what the simulator reads as `max_concurrency`.
  `scripts/policy_simulate.py` uses the declarations as the base limits of its capacity
  section (when a proposal is given); a `--capacity` file wins per endpoint, and the block's
  new `limit_sources` says which source each endpoint's limits came from.
- **A p95 beside every capacity peak (B66 item 7).** `p95` (nearest rank over the window's
  buckets, empty ones counted as 0) in each limit's and demand's figures, in `peak.<arm>`,
  and in the report's peak line (`peak X / p95 Y / avg Z`). Never alone; no arrival model.
- Remaining B66 items (2-6, 8, 9) stay open.

## 0.51.0 - B122

### Added

- **Per-app risk-floor bar `risk_min_score` (B122).** Presidio's weak matches on source code
  (identifiers, dates, paths, URLs as `PERSON` / `LOCATION` / `DATE_TIME` / …) made code
  traffic `confidential` / risk `medium`, so the medium floor sent it to the mid tier. An app
  may now set `risk_min_score` (0–1, default `0.0`): a span of a `policy.tool_args_bar_types`
  type scoring below it is ignored when the request's **risk floor** (minimum tier) is
  derived — nothing else, and only `medium` → `low` (a `high` floor is never lowered). Placement, detection, redaction, `sensitivity` and
  `require_verification` still see every span; `US_SSN`, regex and custom-recognizer matches
  are never ignored. Capped by the new deployment ceiling `serving.yaml`
  `policy.max_risk_min_score`, **default `0.0` (axis off)**; above it is a 422 naming the
  ceiling. When on, the response `policy` block and trace carry `risk_min_score`,
  `risk_class`, `floor_risk_class` and `risk_ignored_entities` (types + counts). Admin API
  and console Policy editor. **Deploy:** add `app_policies.risk_min_score`
  (`scripts/migrate_app_policies.py`, or `ALTER TABLE app_policies ADD COLUMN
  risk_min_score FLOAT;`) before rolling the image.

## 0.51.0 - B125 negative "Saved" explained

### Added

- **`GET /admin/pricing-warnings?hours=` (admin).** Why the console's Saved figure can be
  negative: each model that served traffic in the window and is priced above the savings baseline's input or output
  (`price_above_baseline`), and each model with no cached-input price that served cached
  tokens in the window while the baseline has one (`no_cached_price`). Computed from the
  registry and `pricing.yaml`; content-free; no table or column. The fleet console shows a
  "Why negative?" note under a negative Saved figure linking to a Pricing warnings panel, and
  Infrastructure → edit model shows the same hint beside the price fields.
- No price and no billing math changed: a model with no cached price still bills cached
  tokens at the full input rate (the truthful default).

## 0.50.0 - B82 credential cap, endpoint concurrency, cache-miss causes

### Added

- **Per-credential spend cap (B82).** `POST /admin/applications/{id}/tokens` (admin or
  service credential; console Access step) takes an optional `max_spend_usd`, fixed at
  issue. Before dispatch a capped request reserves its worst case -- (1 +
  `max_failover_attempts` + `max_escalations`) calls × (prompt estimate × highest reachable
  input price + output cap, else 32 768 tokens, × highest output price) -- and settles to
  the meter on every exit path (a call cancelled in flight or failed after sending keeps
  one full attempt -- prompt + output cap; a call that never connected or was refused keeps
  one prompt; a served row with no tokens keeps the reservation; with both
  `max_tokens` and `max_completion_tokens` sent, the larger bounds the output). Held in the deployment's DB
  (`credential_spend`, `credential_reservations`; B59's lock-row, DB-clock and lease
  machinery), so concurrent requests on one token never overshoot it on any replica.
  Refusal: 429 `insufficient_quota` (`x-should-retry: false` when permanent, else
  `Retry-After: 5`), usage reason `credential_cap`,
  `routeforge_admission_rejected_total{limit="credential_spend"}`; ledger error → 503
  `admission_unavailable`. Tokens show `max_spend_usd` / `spent_usd` / `reserved_usd`.
- **Per-endpoint concurrency admission (B82).** Onboarded endpoints take an optional
  `max_concurrent`, shared by every app and replica (`endpoint_slot_state`,
  `endpoint_slots`). A full endpoint is skipped for the next eligible candidate
  (eligibility, risk floor and `onprem_only` never relaxed); none with capacity → 503
  `endpoint_capacity_exhausted`, `Retry-After: 1`, conflicting core state `at_capacity`,
  outcome status and usage reason `at_capacity`,
  `routeforge_admission_rejected_total{limit="endpoint_capacity"}`. No queue. Slots are
  released on every exit path, failover included.
- **Prompt-cache miss causes (B82).** `routing_outcomes.cache_miss_cause`
  (`endpoint_switch_policy | endpoint_switch_score | prefix_changed | ttl_expired |
  provider_or_config_change | unknown`), classified against the previous served call of the
  same trajectory key or session label; `GET /admin/applications/{id}/cache-report`
  (input, cached, re-sent tokens, realised saving vs. estimated uncached cost, misses by
  cause, provider prompt cache / self-hosted prefix cache / semantic cache kept apart); new
  `cache_counts_stopped` page alert beside the existing `cache_regression` status.

### Changed

- **B59's prompt estimate counts every client field sent upstream.** The `max_tpm`
  admission charge (and B82's worst case, which shares it) now also counts message `name`
  and `tool_call_id`, `tool_choice`, and the serialized `response_format` and `stop`. A
  request carrying a large JSON schema in `response_format` is charged for it.

### Migration

Run `scripts/migrate_app_policies.py`: it adds `app_tokens.max_spend_usd`,
`onboarded_models.max_concurrent` and `routing_outcomes.cache_miss_cause` (all nullable,
no default: every existing token is uncapped, every endpoint unlimited, every row
unclassified). The four ledger tables are new and built by `create_all` at boot. `/health`
lists the columns under `schema_missing` until the script has run.

## 0.50.0 - B84 roster advisor

### Added

- **Offline roster advisor (B84).** `scripts/roster_advise.py` reads an outcome export, a
  config snapshot, and optionally an endpoint-observations dump and an operator-written
  candidates file, and reports endpoints another eligible endpoint beats on cost, p50/p95
  latency and error rate (per workload, within one eligibility class, only when it holds at
  the 95% interval and with at least 50 samples), price and latency drift, error-rate rise,
  and shadow-trial candidates. Recommendations only: it never onboards, disables, promotes
  or edits anything, and reads files only. See `docs/reference/roster-advisor.md`.

## 0.50.0 - B97 narrowing forecast

### Added

- **Narrowing forecast in the policy simulator (B97).** `scripts/policy_simulate.py
  --match-app/--match-state/--match-workload/--match-share ... --narrow <narrowing>` (or
  `--narrowing-scenario FILE`) answers "calls matching X carry narrowing Y": routes moved
  (by endpoint and tier), new rejections with their conflicting cores, on-prem load per
  endpoint (calls, tokens) and cost, with the existing `--uncertainty` ranges. It writes
  `narrowing.json` and `report.md`, labelled a **fixed-feature replay**: it does not predict
  how a harness's trajectory would change. The scenario is validated strictly (unknown
  narrowing: exit 2) and a declared share is sampled deterministically by `request_id` hash.
  See `docs/reference/policy-simulator.md` §13.

### Fixed

- **Replay now applies a call's recorded governance hint (B97).** Every simulator mode
  re-decides a row with the `governance_state` / `governance_narrowing` it was recorded
  with, so a call narrowed on-prem or tier-capped live no longer replays as if it had sent
  no hint. Exports with no recorded hint replay byte-for-byte as before; a malformed
  recorded hint is counted under `missing_features`.

## 0.50.0 - governance narrowing (B95, B96)

> **Migration -- run `scripts/migrate_app_policies.py` BEFORE rolling the image.** It
> adds three nullable columns: `app_policies.governance_narrowings` (JSON),
> `routing_outcomes.governance_state` (`VARCHAR(64)`) and
> `routing_outcomes.governance_narrowing` (JSON). Every existing row stays NULL, so no
> application changes behaviour until an operator opts it in. On an unmigrated database
> `/health` reports the columns in `schema_missing`.

### Added

- **Per-call governance narrowing (B95).** An app opted in via `governance_narrowings`
  (admin API, console Step 5) lets its clients send
  `x-routeforge-governance: state=<label>[, placement=onprem_only][, max_tier=<tier>][, require_verification][, no_cache]`.
  - **Raise-only.** It can narrow placement, cap the tier, force step-9 verification or
    skip the semantic cache. It can never widen placement or change a protection axis.
  - **`onprem_only` holds everywhere.** It is filtered before scoring, so it holds across
    failover, the circuit breaker, streaming and the semantic-cache re-check.
  - **`max_tier` never lowers the floor.** A cap below the risk floor is rejected with a
    conflicting core naming `governance_max_tier` and `risk_floor`.
  - **Refused, never ignored.** An off-grammar hint is `422 invalid_governance_hint`. A
    hint from an app that has not opted in, or a narrowing outside its opt-in, is
    `422 governance_hint_not_permitted`.
  - **Recorded.** `governance_state`, `governance_narrowing` and `request_policy_version`
    are on the response `policy` block and the trace. `governance_state` and
    `governance_narrowing` are also on `routing_outcomes`.
  - **No change without the header.** A request without it is unchanged.
- **Gateway-only evidence on every response (B96).** The `policy` block and the trace carry
  `verification_verdict`, `failover_attempts` and `backend_error_kinds`. These are closed
  enums and a count, with no text.
- **Governance interface spec, DRAFT (B94).** `docs/architecture/governance-interface.md`
  is pending owner and harness sign-off.
## 0.50.0 - admission limits (B59, B64)

### Added

- **Per-app tokens-per-minute and concurrency limits, shared across replicas (B59).**
  `app_policies` gains `max_tpm` (prompt + completion tokens per rolling minute: a prompt
  + capped `max_tokens` estimate at admission, replaced at release by the reconciled count,
  charged in the minute the request ended) and
  `max_concurrent` (requests in flight). With `max_rpm` they are enforced in the
  deployment's own database (`app/apps/admission.py`; new tables `admission_state` and
  `admission_leases`), so N API replicas enforce one limit and a restart keeps the window.
  `max_rpm` keeps its semantics but is no longer per process. Over a limit: 429
  `rate_limit_exceeded` with `Retry-After` (the OpenAI SDK raises `RateLimitError`), a
  `rejected` usage row with the new reason `rate_limited`, and
  `routeforge_admission_rejected_total{limit}`. If the limiter's store errors, a limited
  app's request is refused with 503 `admission_unavailable` (fail closed). Concurrency
  slots are released on every exit path and are leases that expire within 60 s if a
  replica dies. Admin API and console policy editor fields; whole numbers >= 1 only.
- **Calibrated admission cost estimate (B64).** Per-app `cost_estimate_stance:
  conservative | calibrated` (default conservative = unchanged). Calibrated sizes the
  prompt from the app's own measured backend/RouteForge token ratio on that endpoint once
  the app has 20 sizeable served rows there (clamped to 0.5–4×), never below the backend's count on any served row seen; it applies
  to the per-request budget check and the `max_tpm` charge. The ratio per endpoint is in
  `GET /admin/usage/token-ratio` and the offline outcome report (`token_count_ratio`).

An app with none of the new settings is admitted exactly as before and never touches the
limiter.

### Migration

Run `scripts/migrate_app_policies.py` **before rolling the image**: it adds
`app_policies.max_tpm`, `max_concurrent` (INTEGER) and `cost_estimate_stance`
(VARCHAR(16)), all nullable (NULL = no limit / conservative). The two limiter tables are
created by `create_all` at boot; the script also adds `admission_leases.charged_at` to a
ledger created by an earlier build of this change. `GET /health` `schema_missing` names any column still
missing.

## 0.50.0 - detector executor admission (B119)

### Fixed

- **The PII detector executor is bounded (B119).** When the detector executor a request's gate
  needs already has `detector_executor.max_queued` jobs waiting (`config/serving.yaml`, default
  64, range 1–4096, env `SP_DETECTOR_MAX_QUEUED`), the request is refused fail-closed with a
  503 `detector_overloaded` instead of queueing without limit. Counted in the new
  `routeforge_detector_rejections_total{hop,reason}`.
- **One detector executor per engine.** An app whose `pii_detection` differs from the global
  mode no longer waits behind the global engine's work. `PresidioDetector`'s engine lock is FIFO.
- **Opt-in stream lane.** With `detector_executor.stream_lane: true` (default `false`),
  `incremental_verify` per-delta passes run on a stream lane with its own Presidio engine replica,
  so they no longer wait behind other requests' gate passes. Costs ~0.5–1 GB more memory per
  Presidio engine and a one-off build stall on the first delta; a failed replica build is cached
  for 30 s and fails closed with an error frame.
- **An `incremental_verify` stream that fails after its first byte** now ends with an OpenAI
  error frame and `[DONE]` (as `stream_unverified` does) instead of a bare connection abort.
- **Unknown keys under `detector_executor`** fail the boot lint (`DETECTOR_EXECUTOR_INVALID`).
- **A failing per-app Presidio build is cached for 30 s**, still failing closed (503), instead of
  re-running a multi-second load on every request.
- **Hops with no detector work no longer queue**: egress tool-call redaction with no tool calls,
  verify over an empty completion, the export under a working `capture_io: full`, a redacted
  export/display with nothing left to scan. Redaction output is unchanged.
  See `docs/reference/routing-observability.md` §8.

## 0.50.0 - content guard v2 (B131, B133)

### Added

- **Guard ceiling (B131).** `serving.yaml` `policy.content_guard_required` (`"off"` by
  default, or `"monitor"` / `"enforce"`; env `SP_CONTENT_GUARD_REQUIRED`) is a raise-only
  minimum for every app's guard mode and per-category actions. A write below it is refused
  (422 `CONTENT_GUARD_BELOW_CEILING`). A stored row is raised. Unguarded apps run
  `policy.content_guard_default_preset`, which is required when the ceiling is not `off`.
  A junk ceiling denies to `enforce` and fails the boot (`CONTENT_GUARD_REQUIRED_INVALID`;
  quote `"off"`).
- **Shared guard presets (B131).** `policy.content_guard_presets` holds name-to-guard
  configs, validated at boot by the app guard's own parser
  (`CONTENT_GUARD_PRESET_INVALID`). Apps reference one with
  `content_guard: {"preset": "<name>", ...overrides}`, and the app's keys win whole. An
  unknown preset is a 422 `CONTENT_GUARD_PRESET_UNKNOWN`. A preset removed while referenced
  makes that app fail closed (503), logs `CONTENT_GUARD_PRESET_MISSING` at startup, and is
  listed in `/health` `content_guard_presets_missing`. `GET /admin/content-guard/presets`
  is read-only.
- **Per-category actions (B133).** `content_guard.category_actions:
  {<category>: monitor | enforce}`. The strictest flagged category wins, and unlisted
  categories use `mode`. Per-category actions relax only clean verdicts: errors, partial
  failures, regex timeouts, oversize input and unknown categories take `enforce` whenever
  any enforce obligation exists. The checks apply to input and output. Layer records carry
  `action` / `category_actions`.
- Certificate and trace: `content_guard_source`, `content_guard_preset` and
  `content_guard_required`, present only when a guard or ceiling applies. The ceiling and
  preset are folded into `app_policy_version`.
- Console: a guard preset selector, a per-category action table (duplicate rows block the
  save), and the ceiling shown as a locked minimum.

### Upgrade

There is no migration, and the new `serving.yaml` keys are optional. With
`content_guard_required: "off"` (the default) the following are unchanged:

- **An unguarded app** sees its response, certificate and `app_policy_version` unchanged
  byte for byte.
- **A v1 guarded app** (no `preset`, no `category_actions`) keeps the same verdicts, the
  same HTTP outcomes (served, 400 or 503), the same certificate keys and the same
  `app_policy_version`. Its layer records gain no `action` or `category_actions` keys.

Three things **do change** in a v1 guarded app's layer records. Dashboards that read these
fields should be checked:

- A classifier **block** where some chunks failed now carries the failed chunk's `error`
  (before, the error was dropped).
- A classifier **bare `unsafe`** verdict (no category) now records `categories: ["unknown"]`
  (before, `[]`).
- A judge with declared `categories` now records an undeclared, null or wrong-case answer
  as **`unknown`** (before, `policy`). Dashboards keyed on `policy` will shift.

**Reserved judge categories.** A stored judge that declares `policy` or `unknown` (legal
before 0.50.0) keeps serving: those names are dropped from its recognised categories, so an
answer naming one reads as `unknown`, which for a v1 config means it takes the app's mode,
exactly as before. Startup logs `CONTENT_GUARD_RESERVED_CATEGORY` with the app ids. Any new
write of such a guard, including an unrelated edit to that app, is refused with
`CONTENT_GUARD_INVALID: reserved_category` until the name is removed.

**Raising the ceiling.** Once `content_guard_required` is raised, an app whose own guard
sits below it is served at the ceiling. Every write to that app, including an unrelated
edit, is refused with `CONTENT_GUARD_BELOW_CEILING` until its guard is raised.

**Default preset.** Under a ceiling, the default preset must have a layer and a mode at
least the ceiling; otherwise the boot fails (`CONTENT_GUARD_DEFAULT_PRESET_NO_LAYERS`,
`CONTENT_GUARD_DEFAULT_PRESET_BELOW_CEILING`).

## 0.50.0 - policy simulator guard spend (B134)

### Fixed

- **Policy simulator compares like with like on content-guard spend (B134).** A guarded
  request's recorded cost includes its guard spend, which replay does not price, so it
  showed up as a routing effect. `routing_outcomes` gains a nullable `guard_cost_usd`
  column (run `scripts/migrate_app_policies.py` before rolling the image; it is in the
  outcome export). The simulator now subtracts it: `baseline.cost_usd.recorded` is
  routing-only, and guard spend is its own report line, overall and per app. Refusal and
  failure rows record the field too. Rows or exports without it (older ones) are reported as
  "unknown", never assumed 0; non-finite values count as unknown and a guard share above the
  recorded total is counted, not hidden.

## 0.50.0 - UI unit tests (B129)

### Added

- **UI unit-test runner (B129).** `ui/` now has Vitest: `npm test` runs `vitest run`.
  Committed tests cover `savings.ts` (baseline minus total-minus-guard), `streamEvents.ts`,
  `normalizeGuard` and the other pure content-guard editor helpers, and the rejections
  view's `reasonLabel` and offset clamp (the clamp is now the exported `clampedOffset`;
  behaviour unchanged). `ui/Dockerfile` runs `npm test` before `npm run build`.

## 0.50.0 - B147, B148

### Fixed

- **A streamed prompt sent but never answered is metered (B147).** A real-token stream
  (`stream_unverified`, `incremental_verify`) now seeds its B146 estimate (prompt at the
  registry price, `cost_estimated: true`) when the backend request is dispatched, not on the
  first chunk. A read timeout, reset or 5xx before any chunk keeps it, so it counts in the
  daily budget, as does a bare connection error whose cause is unknown. A failure the cause chain proves was never sent (connect error, connect/pool timeout, DNS, refused), a local error, a 429 or another 4xx clears it to 0. A
  `stream_unverified` fallback still writes one row with each call metered once. See
  `docs/reference/per-app-config.md`.

### Added

- **`/health` reports the running release (B148).** Build the API image with
  `--build-arg RELEASE_VERSION=<tag>` (optionally `--build-arg RELEASE_COMMIT=<sha>`) and
  `GET /health` returns `version` (and `commit`) exactly as given. Each key is omitted when
  unset or empty. Read once at startup; the FastAPI app version uses the same value.
  Requested by DevFoundry (F-1224).

## 0.49.0 - rejections view (B128)

### Added

- **Rejections view (B128).** `GET /admin/rejections` lists refused requests newest first
  from the existing content-free `usage_records` rows (`status = rejected`, with the B135
  `reason`), joined to the `routing_outcomes` status when present. Filters:
  `application_id`, `reason`, `since`, `until`, `include_errors` (adds backend-error rows),
  `limit` (default 100, max 1000) and `offset`. It returns `counts_by_reason` for the
  window. The console has a new "Rejections" section with a table, app and reason filters
  and the reason counts; an older server without the endpoint shows a "not available"
  note. No new table, no migration. See `docs/reference/api-reference.md`.

## 0.49.0 - B145, B146

> **Migration: `usage_records.cost_estimated`. Run it before rolling the image.** B146 adds
> the nullable boolean column `usage_records.cost_estimated`. The ORM names it on every usage
> write, so an unmigrated database fails usage writes (and `/health` lists it under
> `schema_missing`). Run `DATABASE_URL=... python scripts/migrate_app_policies.py`. Existing
> rows read NULL, meaning provider-reported.

### Fixed

- **The step-7 circuit breaker counts litellm timeouts (B145).** litellm's `Timeout` carries
  status 408, so `counts_as_endpoint_unhealth` read it as a request error. A dead endpoint
  whose inner litellm timeout surfaced therefore never opened its circuit. Timeout and
  connection errors now count whatever status they carry, as the guard breaker already did
  (B132). A plain HTTP 408 from an endpoint is unchanged and does not count.
- **A failed or abandoned real-token stream meters its model cost (B146).** A
  `stream_unverified` / `incremental_verify` stream whose backend died after emitting tokens,
  or whose client left before the final usage chunk, used to write `cost_usd = 0`, so the
  daily budget missed spend the provider may have billed. The row now carries an estimate:
  the prompt the router priced plus the completion tokens counted as chunks were emitted, at
  the registry price. It is flagged `cost_estimated = true` and counted by `day_spend_usd`. A
  drain-on-disconnect that is itself cancelled now writes its shielded `cancelled` row. A
  stream that completes still writes one exact `ok` row. `GET /admin/usage` adds
  `estimated_usd`, the estimated share of `total_usd`. The estimate starts on the
  provider's first chunk of any kind, including role-only chunks and a thinking model's
  reasoning phase, and counts streamed reasoning tokens. A client that disconnects
  mid-reasoning is metered. Reasoning text is still never forwarded.

## 0.49.0 - backlog fixes (B127, B135, B139)

> **Migration — run before rolling the image.** B135 adds the nullable column
> `usage_records.reason`. The ORM names it on every usage write, so an unmigrated database
> fails usage writes. Run `DATABASE_URL=... python scripts/migrate_app_policies.py`.
> Existing rows read NULL.

### Added

- **Usage rows say why a request was rejected (B135).** `usage_records.reason` is a
  content-free closed enum set on every `rejected` row: `budget`, `content_blocked`,
  `content_guard_unavailable`, `pinned_model`, `no_eligible`, `context_overflow`,
  `verify_failed`. NULL on other statuses and on older rows. `GET /admin/usage` and
  `GET /admin/usage/by-application` add `rejected_by_reason`, where NULL counts as
  `unknown`. The `rejected_count` total is unchanged.

### Fixed

- **`/health` reports a column that is too narrow (B127).** A new `schema_too_narrow` field
  lists widened columns whose live `VARCHAR` is narrower than the code writes. For example,
  `routing_outcomes.status` left at `VARCHAR(20)` silently drops `content_guard_unavailable`
  outcome rows. This is checked on Postgres only, at boot, with one error log line. An empty
  list means clean, and `null` means the check did not run.
- **The daily budget counts the model cost of a request that was served and then refused
  (B139).** `day_spend_usd` used to count `cost_usd` only on `ok` rows, and only guard spend
  on every other row. So the model cost of a `verify_failed` refusal, an output-check 503, or
  a client that left during the output check never reached the budget. The budget now sums
  `cost_usd` on every row. Each of those rows now carries the answered model's cost, tokens,
  model, provider and tier, where the output-check 503 row used to show `-`. A
  `verify_failed` refusal now writes a `rejected` usage row even when no content guard ran.
  A backend call that returned and was priced, followed by a failure, is metered on the
  `error` row too. For example, a low-confidence answer whose escalation then exhausts
  failover with a 502. The gateway records spend as each call returns. A real-token stream
  that dies or is abandoned before its final usage chunk is still not metered (B146, open).
  The console's spend figures (`/admin/usage`, `/admin/usage/by-application`, the fleet
  overview) count the same total, so a cap the console shows as unspent can no longer refuse
  requests. Two effects follow. The fleet `cost_intelligence_density` and the savings view now include
  refused spend. And an app whose answers often fail verification reaches its daily cap
  sooner than before. A real-token stream whose backend ends without its final chunk is now a
  502 `backend_unavailable`, metered `error`. It used to be mislabelled as a 422
  `response_failed_verification`.

## 0.49.0 - content guard: circuit breaker for guard endpoints (B132)

A dead or overloaded content guard endpoint now trips its own circuit breaker, so requests
fail fast with `circuit_open` (503 in `enforce`, `error` in `monitor`) instead of waiting the
full timeout. Only endpoint unhealth counts (timeouts, connection errors, 5xx, 429). The
console marks guard rows `guard circuit open`. New `serving.yaml` key
`policy.content_guard_breaker` with defaults (enabled, 3 failures, 30 s cooldown, 300 s cap).
No migration.

## 0.48.1 - content guard: warn when a prompt-only classifier reads redacted input (B144)

Saving an app policy now returns an advisory warning when the content guard is `monitor` or
`enforce`, its classifier is prompt-only (`nemoguard_jailbreak_detect` or
`sequence_classifier`), and `model_input` is `redact`. Redaction can turn a persona name such
as `DAN` into a placeholder and hide the jailbreak cue. The write is never refused, and what
the guard sees is unchanged. No migration.

## 0.48.0 - DevFoundry requests: session forwarding, cached tokens in outcomes, session cache bypass, scoped credentials (B140–B143)

> **Migration — run before rolling the image.** Four of these changes add nullable columns,
> and the ORM names them on every write, so an unmigrated database fails outcome writes and
> token/credential lookups. Run
> `DATABASE_URL=... python scripts/migrate_app_policies.py`. It adds
> `routing_outcomes.cached_prompt_tokens`, `app_tokens.workload`, `app_tokens.allowed_aliases`,
> `service_credentials.workload` and `service_credentials.allowed_aliases`.

### Added

- **Session affinity for serving routers (B140).** When a client sends `x-routeforge-session`,
  RouteForge forwards an application-scoped opaque key to **on-prem** backends so the
  operator's serving router can keep a session on one replica. The key is
  `sha256(application_id + "\0" + session)`, first 32 hex characters: stable across API
  replicas, never the client's raw id, and different for two applications that send the same
  value. It goes out under every name in `providers.onprem.session_headers` (default
  `x-routeforge-session`, `X-SMG-Routing-Key`, `X-Dynamo-Session-ID`) and, with
  `session_user_field: true`, as the OpenAI `user` field. Never sent to cloud candidates
  (including a cloud failover) or to guard calls; a request without the header is unchanged.
  Traces carry `sp.backend_session_forwarded`, including fully failed (502) traces. A bad
  header name fails the boot with `SESSION_HEADER_INVALID`. RouteForge still picks no replica.
  See [`docs/guides/onboarding-models.md`](docs/guides/onboarding-models.md#session-affinity-for-serving-routers).
- **`cached_prompt_tokens` on routing outcomes (B141).** A nullable integer: the prompt
  tokens the provider reported as served from its prefix cache. `NULL` means not reported,
  which is different from `0`. It is in `GET /admin/outcomes/export`.
- **Scoped tokens and service credentials (B143).** `POST /admin/applications/{app_id}/tokens`
  and `.../service-credentials` accept `workload` (a fixed workload tag) and `allowed_aliases`
  (the model aliases the credential may request). `/v1` refuses a mismatch with 403
  `workload_mismatch` or `model_not_allowed`; `GET /v1/models` lists only the allowed aliases that are still live. An alias removed from
  the app's policy after minting is refused with 403 `model_not_allowed`, never routed to a
  same-named slug. `POST /v1/feedback` with a scoped token is accepted only for an outcome in
  its scope (403 `workload_mismatch` or `model_not_allowed` otherwise; a bare `trace_id` that
  cannot be tied to an in-scope outcome is refused and posts no Langfuse score).
  A token minted by a scoped service credential inherits its scope and cannot widen it
  (403 `scope_widening`); an unknown alias is 422 `unknown_alias`. Requests record
  `workload_source: token`. Tokens and credentials without the fields behave as before. See
  [`docs/reference/per-app-config.md`](docs/reference/per-app-config.md#scoped-tokens-and-service-credentials).

### Fixed

- **Scoped-token feedback cannot be redirected (B143).** For a scoped token `/v1/feedback`
  now posts only to the verified outcome's own trace; a different `trace_id` is 403
  `workload_mismatch`. Creating a token with a service credential whose row cannot be
  loaded now fails closed (403) instead of using the body as given.
- **Session header lint (B140).** `providers.onprem.session_headers` also rejects reserved
  hop/auth headers (`SESSION_HEADER_RESERVED`) and case-insensitive duplicates
  (`SESSION_HEADER_DUPLICATE`). The Helm and HPE charts render `sessionHeaders` and
  `sessionUserField` under each entry of `servingPlane.providers` (defaults match
  `config/serving.yaml`).

### Changed

- **Behaviour change for deployments with the semantic cache on (B142).** A request that
  carries `x-routeforge-session` now bypasses the semantic cache (reason `client_session`):
  it is neither served from nor stored in the cache. `verified_then_stream` runs the full pipeline and gets the bypass; the real-token
  streaming modes (`stream_unverified`, `incremental_verify`) never consulted the cache. Requests without the header are unchanged, so the cache hit rate
  drops only for clients that send a session id.

## 0.47.0 - content guard output check (B130)

### Added

- **Content guard checks the model's answer (B130).** Opt in per app with
  `content_guard.check_output: true`. The guard then judges the answer in step 9, after
  verification and egress redaction, using the deterministic rules and a classifier whose
  protocol can read an answer (`llama_guard`, `nemoguard_content_safety`,
  `granite_guardian`). The prompt-only classifiers and the judge do not run on answers. In
  `enforce`, a blocked answer is a 200 with empty `content` and `finish_reason:
  "content_filter"`, an error is a 503 `content_guard_unavailable`, and `monitor` serves
  the answer unchanged. See [`docs/reference/content-guard.md`](docs/reference/content-guard.md#checking-the-answer).
- New certificate keys `content_guard_output_verdict` and `content_guard_output_would_block`
  (trace `sp.content_guard_output_*`), a `content_guard_output` per-layer record, and a
  `stage` label (`input | output`) on `routeforge_content_guard_total`.
- New 422 reasons: `CONTENT_GUARD_INVALID: no_output_layers` (opting in with no layer that
  can judge an answer) and `bad_shape` for a non-boolean `check_output`.
- Console: an "Also check the model's answer" option in the content-guard editor and an
  answer-guard step in the request drill-down.
- A starter set of seven prompt-injection rules in the content-guard reference (B136).

### Changed

- An opted-in app is floored to `verified_then_stream` and bypasses the semantic cache.
- The answer check's spend joins `guard_cost_usd`, the request total and the daily budget.
  An answer-check 503 is metered with the model's cost, because the model had already
  answered.

### Notes

- Apps without `check_output` are unchanged, apart from two new certificate keys reading
  `skipped` / `false` and the new `stage` label on `routeforge_content_guard_total`.
- No database migration.
- Known gaps: the daily budget omits the model cost of a paid-then-refused request (B139).

## 0.46.1 - B126 tool-call PII fix

### Fixed

- **B126: the privacy gate now sees PII in tool-call function names and in
  object-typed `arguments`.** A replayed tool call whose `function.arguments` was a JSON
  object rather than the spec's string, or whose `function.name` carried an identifier,
  used to reach the model unscanned and unredacted, and could not trigger
  `escalate_residency_on_detection`. Object-typed `arguments` are now normalised to the
  spec's JSON string when the request is parsed, so the backend receives exactly what the
  gate scanned. Function names are classified and redacted in both directions (ingress and
  egress). A name is rewritten only for an entity found in the name itself, so an ordinary
  tool name is never renamed.

## 0.46.0 - Content guard

### Added

- **Content guard** (step 2): an optional, per-application input-side blocker that can
  refuse a request before any model sees it. Three layers, cheapest first and each
  optional: deterministic regex/keyword rules, a safety classifier (Llama Guard, NemoGuard
  content safety and jailbreak detect, Granite Guardian, vLLM sequence classifiers such as
  Prompt Guard 2), and a pinned LLM judge with operator-written policy text. `monitor` mode
  records what would be blocked and serves the request; `enforce` blocks (400
  `content_blocked`) and fails closed (503 `content_guard_unavailable`). Off unless an app
  sets `content_guard`: unguarded apps see no behaviour change and no latency. See
  [`docs/reference/content-guard.md`](docs/reference/content-guard.md).
- `content_guard` is a protection axis (rule 2a). It never reads or moves placement, and
  the `policy_mode` presets do not set it. Guard models obey the request's placement,
  including `onprem_only` and mid-request escalation, data-handling declarations and the
  endpoint app allowlist.
- Guard models: `POST/PUT /admin/infra/models` accept `role` (`chat | guard`) and
  `guard_protocol`. A `role=guard` row never enters the routable pool, `/v1/models`, or
  the config snapshot. On `PUT`, omitting `role`/`guard_protocol` keeps the stored values;
  switching a guard row to chat needs an explicit `guard_protocol: null`.
- Guard spend is metered into the request cost, the new `guard_cost_usd` line item and the
  daily budget, including for blocked requests. Savings are computed as
  `baseline - (total - guard)`, so guard spend never shows as lost savings. The console
  shows it as "guard overhead".
- Evidence on every response and trace: `content_guard_mode`, `content_guard_verdict`,
  `content_guard_layers`, `content_guard_would_block` (`sp.content_guard_*`), a per-layer
  content-free `GuardRecord`, failure traces for blocked requests, and the
  `routeforge_content_guard_total{layer,outcome,mode}` metric. Nothing carries request
  text, a matched span, a rule value or raw model output.
- Deployment keys in `serving.yaml` `policy:`: `content_guard_timeout_ms` (2000),
  `content_guard_max_scan_chars` (16000), `content_guard_max_chunks` (8), range-checked by
  config lint (`CONTENT_GUARD_LIMIT_OUT_OF_RANGE`).
- Console: a content-guard editor in the app's protection settings, guard-role onboarding
  and labelling, and the guard record in the request drill-down.

### Defaults worth knowing

- Scan scope defaults to `all`. `new_turn` is opt-in and trusts client-supplied history (a
  client can fabricate an assistant turn to push content out of scope); deterministic
  rules always scan every message.
- Oversize text blocks by default (`on_oversize: block`). Model-layer chunks overlap by 512
  chars and are capped at `content_guard_max_chunks`.

### Database changes (upgrade note)

New nullable columns, all added by `scripts/migrate_app_policies.py`:

- `app_policies.content_guard` (JSON)
- `onboarded_models.role`, `onboarded_models.guard_protocol`
- `usage_records.guard_cost_usd`

**Run `scripts/migrate_app_policies.py` before rolling a Postgres deployment.** Skipping
it breaks serving, not just reporting: the ORM selects the new columns, so loading any
application's policy (every authenticated request) and refreshing the model registry fail
against a database that lacks them. `/health`
`schema_missing` names the missing columns after a roll. The script also widens
`routing_outcomes.status` from 20 to 32 characters, because `content_guard_unavailable`
is 25; `schema_missing` **does not detect a too-narrow column**, so a database that has the
columns but not the widening silently drops `content_guard_unavailable` outcome rows
(Postgres enforces VARCHAR length; SQLite does not). Existing rows are unchanged.
