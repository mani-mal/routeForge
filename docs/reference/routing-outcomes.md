# Routing outcome records (P2b-2)

RouteForge writes one content-free row per routed request to `routing_outcomes`. The row
records what was eligible, what was tried, what was served, what it cost, and how step 9
verified it. Feedback scores go to a second table, `outcome_feedback`. An admin can export
both as NDJSON, and `scripts/outcome_report.py` summarises an export offline.

These records are a dataset for later analysis (P2b-3: learning bounded by the feasible
set). **Nothing reads them back into routing.** The router's decisions are the same with
the feature on or off.

- Design: the routing-outcome-records design spec (amended
  2026-09-23 where the build differs).
- Research notes (the dataset's model, invariants and limits):
  [`docs/research/feasible-route-bench.md`](../research/feasible-route-bench.md) §13.
- The offline report: [`docs/guides/feasible-route-bench.md`](../guides/feasible-route-bench.md) §8.

## 1. Config

`config/serving.yaml` owns the switch. It is infrastructure, like the other observability
switches.

```yaml
outcomes:
  enabled: true
  retention_days: 90
```

| Key | Default | Effect |
|---|---|---|
| `enabled` | `true` | `false` writes no outcome row and no local feedback row (`recorded` is always `false`), skips the retention prune, and changes nothing else. The response and the usage row are the same either way. |
| `retention_days` | `90` | Rows older than this are deleted hourly (§8). Must be `> 0`; otherwise the config lint fails the boot with `OUTCOMES_RETENTION_NOT_POSITIVE`. |

A mounted `serving.yaml` written before this feature has no `outcomes:` block. It loads with
the defaults above.

**Deploy.** Both tables are new, so `create_all` creates them and no `ALTER` is needed. The
`tier_target` field added to the router's `DecisionRecord` lives in JSON (trace and
snapshot), not in a column.

**Upgrade: the `outcome_feedback` composite index (2026-09-23).** `outcome_feedback` gained
a composite index on `(application_id, request_id)`. `create_all` builds it on a fresh
database, but it never adds an index to a table that already exists, so a database that
already has `outcome_feedback` (the Spark) needs it created by hand. The statement is
idempotent and valid on both Postgres and SQLite, and is safe to run before or after
rolling the image (the index only speeds up lookups; no code depends on it existing):

```sql
CREATE INDEX IF NOT EXISTS ix_outcome_feedback_app_request
    ON outcome_feedback (application_id, request_id);
```

**Upgrade: `requested_model` and `max_tokens` (B55, 2026-09-24).** `routing_outcomes`
gained two nullable columns (§3.2). `create_all` never adds a column to a table that
already exists, so a database that already has `routing_outcomes` (the Spark) needs them
added by hand. **Run these before rolling the image**: the ORM names both columns in every
`INSERT` and `SELECT` on the table, so against an unmigrated table every outcome write fails
(swallowed, so serving continues, but no rows are recorded) and every read of it -- the
export, the `/v1/feedback` outcome lookup, the report -- errors until the ALTERs run.

```sql
ALTER TABLE routing_outcomes ADD COLUMN IF NOT EXISTS requested_model VARCHAR(100);
ALTER TABLE routing_outcomes ADD COLUMN IF NOT EXISTS max_tokens INTEGER;
```

Rows written before the ALTER keep both columns null; the policy simulator replays those
unpinned, at the default output estimate (`docs/reference/policy-simulator.md`).

**Upgrade: `conflicting_core` (P3b, 2026-09-25).** `routing_outcomes` gained one nullable
JSON column (§3.2). `create_all` never adds a column to a table that already exists, so a
database that already has `routing_outcomes` (the Spark) needs it added by hand. **Run this
before rolling the image**: the ORM names the column in every `INSERT` and `SELECT` on the
table, so against an unmigrated table every outcome write fails (swallowed, so serving
continues, but no rows are recorded) and every read of it -- the `/v1/feedback` outcome
lookup, the admin export, the report -- errors until the ALTER runs.

```sql
ALTER TABLE routing_outcomes ADD COLUMN IF NOT EXISTS conflicting_core JSON;
```

Rows written before the ALTER keep the column null, same as any `no_eligible` row the
router's core computation itself failed to explain (`app/routing/router.py::_safe_core`).

**Upgrade: `session` (2026-10-21).** `routing_outcomes` gained one nullable indexed column
(§3.2). `create_all` never adds a column to a table that already exists, so a database that
already has `routing_outcomes` needs it added by hand. **Run this before rolling the image**:
the ORM names the column in every `INSERT` and `SELECT` on the table, so against an
unmigrated table every outcome write fails (swallowed, so serving continues, but no rows are
recorded) and every read of it errors until the ALTER runs.

```sql
ALTER TABLE routing_outcomes ADD COLUMN IF NOT EXISTS session VARCHAR(128);
CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_routing_outcomes_session ON routing_outcomes (session);
```

No backfill; rows written before the ALTER keep it null. Build the index `CONCURRENTLY` on any
live deployment: a plain `CREATE INDEX` takes a lock that blocks every write to
`routing_outcomes` until the build finishes. `CONCURRENTLY` cannot run inside a transaction
block, so send it as its own statement (e.g. its own `psql -c`), not inside `BEGIN … COMMIT`.
If a concurrent build is interrupted it leaves an `INVALID` index; drop it
(`DROP INDEX CONCURRENTLY ix_routing_outcomes_session;`) and run the statement again.

**Upgrade: `requested_alias` (2026-10-21).** `routing_outcomes` gained one more nullable
column: the per-application model alias the client sent as `model` (see `model_aliases` in
`docs/reference/per-app-config.md`), null when it sent none. `requested_model` stays the
slug the alias resolved to. Same failure mode as above if the ALTER is missed; run it before
rolling the image.

```sql
ALTER TABLE routing_outcomes ADD COLUMN IF NOT EXISTS requested_alias VARCHAR(64);
```

**Upgrade: `backend_errors` (B117, 2026-11-15).** `routing_outcomes` gained one nullable JSON
column recording why each failed backend attempt failed (class name, HTTP status, a closed
kind enum; never a message). Same failure mode as above if the ALTER is missed; run it before
rolling the image.

```sql
ALTER TABLE routing_outcomes ADD COLUMN IF NOT EXISTS backend_errors JSON;
```

**Upgrade: Switchyard advisor columns (B104/B105, 2026-11-12).** Six nullable columns record
what the Switchyard advisor proposed (§3.2): `switchyard_mode`, `switchyard_role`,
`switchyard_tier`, `switchyard_confidence`, `switchyard_agreed` and
`switchyard_fallback_cause`. Null on older rows and whenever the advisor did not run.
**Release note: run these six ALTERs before rolling this image in EVERY mode, including
`routing.switchyard.mode: off`.** Otherwise every outcome write fails: serving continues
(fail-open, logged as `outcome record failed`) and the B62 boot check warns of the missing
columns, but no rows are recorded until the ALTERs (or `scripts/migrate_app_policies.py`) run.

```sql
ALTER TABLE routing_outcomes ADD COLUMN IF NOT EXISTS switchyard_mode VARCHAR(16);
ALTER TABLE routing_outcomes ADD COLUMN IF NOT EXISTS switchyard_role VARCHAR(16);
ALTER TABLE routing_outcomes ADD COLUMN IF NOT EXISTS switchyard_tier VARCHAR(16);
ALTER TABLE routing_outcomes ADD COLUMN IF NOT EXISTS switchyard_confidence DOUBLE PRECISION;
ALTER TABLE routing_outcomes ADD COLUMN IF NOT EXISTS switchyard_agreed BOOLEAN;
ALTER TABLE routing_outcomes ADD COLUMN IF NOT EXISTS switchyard_fallback_cause VARCHAR(32);
```

(SQLite: the same six statements without `IF NOT EXISTS`, with `FLOAT` for
`switchyard_confidence`.)

**Upgrade: `switchyard_applied` (B108, 2026-11-13).** One more nullable column: whether the
Switchyard advisor's proposal was passed to the router (per-app `enforce`). **Release note:
run this ALTER before rolling this image in EVERY mode, including `routing.switchyard.mode:
off`**, for the same reason as the six above: the ORM names the column in every outcome
write, so on an unmigrated table no outcome rows are recorded until it runs.

```sql
ALTER TABLE routing_outcomes ADD COLUMN IF NOT EXISTS switchyard_applied BOOLEAN;
```

(SQLite: without `IF NOT EXISTS`. `scripts/migrate_app_policies.py` adds it too.) The same
release adds two `app_policies` columns (`adaptive_routing`, `adaptive_routing_sample_rate`);
see `docs/reference/per-app-config.md`.

**Upgrade: `request_shape` (B123, 2026-11-18).** One nullable JSON column: the content-free
shape of the client's request (§3.2), so "what did the model receive?" can be answered
from the record rather than inferred. **Release note: run this ALTER before rolling this
image**, for the same reason as `switchyard_applied` above: the ORM names the column in
every outcome write, so on an unmigrated table no outcome rows are recorded until it runs.

```sql
ALTER TABLE routing_outcomes ADD COLUMN IF NOT EXISTS request_shape JSON;
```

(SQLite: without `IF NOT EXISTS`. `scripts/migrate_app_policies.py` adds it too.)

**Upgrade: `cached_prompt_tokens` (B141, 2026-12-15).** One nullable integer column. **Release
note: run this ALTER before rolling this image**, for the same reason as `request_shape`:
the ORM names the column in every outcome write, so on an unmigrated table no outcome rows
are recorded until it runs.

```sql
ALTER TABLE routing_outcomes ADD COLUMN IF NOT EXISTS cached_prompt_tokens INTEGER;
```

(SQLite: without `IF NOT EXISTS`. `scripts/migrate_app_policies.py` adds it too.)

**Upgrade: `reasoning_effort` (B81, 2026-12-25).** One nullable string column. **Release
note: run this ALTER before rolling this image.**

```sql
ALTER TABLE routing_outcomes ADD COLUMN IF NOT EXISTS reasoning_effort VARCHAR(16);
```

(SQLite: without `IF NOT EXISTS`. `scripts/migrate_app_policies.py` adds it too, with
`onboarded_models.reasoning_efforts JSON`.)

**Upgrade: governance hint (B95, 2026-12-24).** Two nullable columns. **Release note: run
these ALTERs before rolling this image.**

```sql
ALTER TABLE routing_outcomes ADD COLUMN IF NOT EXISTS governance_state VARCHAR(64);
ALTER TABLE routing_outcomes ADD COLUMN IF NOT EXISTS governance_narrowing JSON;
```

(SQLite: without `IF NOT EXISTS`. `scripts/migrate_app_policies.py` adds both.)

**Upgrade: `guard_cost_usd` (B134, 2026-12-24).** One nullable float column. **Release note:
run this ALTER before rolling this image**, as for `cached_prompt_tokens`.

```sql
ALTER TABLE routing_outcomes ADD COLUMN IF NOT EXISTS guard_cost_usd DOUBLE PRECISION;
```

(SQLite: `FLOAT`, without `IF NOT EXISTS`. `scripts/migrate_app_policies.py` adds it too.)

**Upgrade: `answer_confidence` and `answer_confidence_source` (B67 item 1, 2026-12-25).** Two
nullable columns: the first answer's confidence and where it came from. **Release note: run
these ALTERs before rolling this image**, as for `cached_prompt_tokens`.

```sql
ALTER TABLE routing_outcomes ADD COLUMN IF NOT EXISTS answer_confidence DOUBLE PRECISION;
ALTER TABLE routing_outcomes ADD COLUMN IF NOT EXISTS answer_confidence_source VARCHAR(16);
```

(SQLite: `FLOAT` / `VARCHAR(16)`, without `IF NOT EXISTS`. `scripts/migrate_app_policies.py`
adds both.)

**Upgrade: the router-chosen reasoning effort (B81 step 2a, 2026-12-25).** Five nullable
columns (§3.2). **Release note: run these ALTERs before rolling this image**, as for
`cached_prompt_tokens`. `reasoning_effort_sent`, `_reason` and `_shadow` are read from the
request's **first served hop** (the first decision hop when nothing served), the same hop
`answer_confidence` reads (§3.5). `reasoning_effort_arm` is the **request's** arm, written on
every row of the request, and `reasoning_effort_source` is `client` whenever the client sent
a level (see §3.2).

```sql
ALTER TABLE routing_outcomes ADD COLUMN IF NOT EXISTS reasoning_effort_sent VARCHAR(16);
ALTER TABLE routing_outcomes ADD COLUMN IF NOT EXISTS reasoning_effort_source VARCHAR(8);
ALTER TABLE routing_outcomes ADD COLUMN IF NOT EXISTS reasoning_effort_reason VARCHAR(24);
ALTER TABLE routing_outcomes ADD COLUMN IF NOT EXISTS reasoning_effort_shadow VARCHAR(16);
ALTER TABLE routing_outcomes ADD COLUMN IF NOT EXISTS reasoning_effort_arm VARCHAR(10);
```

(SQLite: without `IF NOT EXISTS`. `scripts/migrate_app_policies.py` adds all five.)

**Upgrade: `floor_risk_class` and `risk_ignored_entities` (B150, 2026-12-25).** Two nullable
columns: the risk class the router's tier floor used, and what the app's `risk_min_score`
(B122) set aside. **Release note: run these ALTERs before rolling this image**, as for
`cached_prompt_tokens`.

```sql
ALTER TABLE routing_outcomes ADD COLUMN IF NOT EXISTS floor_risk_class VARCHAR(8);
ALTER TABLE routing_outcomes ADD COLUMN IF NOT EXISTS risk_ignored_entities JSON;
```

(SQLite: without `IF NOT EXISTS`. `scripts/migrate_app_policies.py` adds both.)

**Upgrade: `guard_block` (B152, 2026-12-26).** One nullable JSON column. **Release note: run
this ALTER before rolling this image**, as for `cached_prompt_tokens`.

```sql
ALTER TABLE routing_outcomes ADD COLUMN IF NOT EXISTS guard_block JSON;
```

(SQLite: without `IF NOT EXISTS`. `scripts/migrate_app_policies.py` adds it.)

**Upgrade: `backend_ms` and `request_started_at` (B66 item 9, 2026-12-25).** Two nullable
columns: the served backend call's own duration, and when the request entered RouteForge.
**Release note: run these ALTERs before rolling this image**, as for `cached_prompt_tokens`.

```sql
ALTER TABLE routing_outcomes ADD COLUMN IF NOT EXISTS backend_ms INTEGER;
ALTER TABLE routing_outcomes ADD COLUMN IF NOT EXISTS request_started_at TIMESTAMP WITH TIME ZONE;
```

(SQLite: without `IF NOT EXISTS`, and `DATETIME` for the timestamp.
`scripts/migrate_app_policies.py` adds both.)

**Upgrade: tool-argument bar counts (B69, 2026-11-11).** Three nullable columns record what
the tool-argument bar did — `tool_arg_redactions`, `tool_arg_skipped` and
`tool_arg_skipped_types` (§3.2). Null on older rows. Same failure mode as above if the
ALTERs are missed; run them (or `scripts/migrate_app_policies.py`) before rolling the image.

```sql
ALTER TABLE routing_outcomes ADD COLUMN IF NOT EXISTS tool_arg_redactions INTEGER;
ALTER TABLE routing_outcomes ADD COLUMN IF NOT EXISTS tool_arg_skipped INTEGER;
ALTER TABLE routing_outcomes ADD COLUMN IF NOT EXISTS tool_arg_skipped_types JSON;
```

**Upgrade: detection-raised placement (B71 item 7, 2026-11-26).** Two nullable columns say
when a detection-fired `sensitivity_rules` rule *tightened* placement on this request (the
only declared cross-axis path; see CLAUDE.md rule 2a): `placement_raised_by` (the sorted
entity TYPES that fired the rule — types only, never values) and `placement_raised_to` (the
residency it tightened to, e.g. `onprem_only`). Both are null when no rule moved placement:
an app already at that residency, or with `escalate_residency_on_detection: false`, records
nothing, because nothing was raised. `GET /admin/usage/by-application` rolls them up as
`placement_raised_by_type` (entity type → requests, over the `hours` window, per app); the
console's Cross-app usage view sums them fleet-wide in a "Placement raised by detection"
table, hidden when empty. A request matching two types counts once under each. This counts
the cost of a pattern detector's false positives (random numbers read as `CREDIT_CARD`);
it does not say whether any one detection was a false positive. The counts come from
`routing_outcomes`, so they cover the outcome-retention window, while the rest of the
rollup row is all-time `usage_records`. A DB without the two columns still serves the rollup
(the count is omitted and a warning is logged).

```sql
ALTER TABLE routing_outcomes ADD COLUMN IF NOT EXISTS placement_raised_by JSON;
ALTER TABLE routing_outcomes ADD COLUMN IF NOT EXISTS placement_raised_to VARCHAR(16);
```

**Upgrade: reply shape (B71 item 6, 2026-10-09).** Four nullable columns say what kind of
reply the backend gave, without recording any of it: `finish_reason` (the backend's own:
`stop` | `length` | `tool_calls` | `content_filter` | `function_call` | `other`; any other
string a backend sends is recorded as `other`, never verbatim), `reply_has_text` (was
there any non-blank text), `reply_tool_calls` (how many), and `reasoning_tokens` (when the
backend reports them). A served row with `reply_has_text = false` and
`reply_tool_calls = 0` is an HTTP 200 that said nothing — a reasoning model that spent its
whole budget thinking, for example. Null on rows with no reply and on older rows. The
`finish_reason` the *client* receives is decided separately by
`app/models.py::client_finish_reason`: the backend's `length`/`content_filter` passes
through (B113), and a completion whose `completion_tokens` reaches the client's own cap is
reported `length` whatever the backend labelled it (B116). This column keeps the backend's
own label, so a B116 case shows on the row as `finish_reason = tool_calls` (or `stop`) with
`completion_tokens >= max_tokens`.

```sql
ALTER TABLE routing_outcomes ADD COLUMN IF NOT EXISTS finish_reason VARCHAR(16);
ALTER TABLE routing_outcomes ADD COLUMN IF NOT EXISTS reply_has_text BOOLEAN;
ALTER TABLE routing_outcomes ADD COLUMN IF NOT EXISTS reply_tool_calls INTEGER;
ALTER TABLE routing_outcomes ADD COLUMN IF NOT EXISTS reasoning_tokens INTEGER;
```

(SQLite: the same four statements without `IF NOT EXISTS`.) Run them before rolling the
image, for the reason given under `routing_tokens` below.

**Upgrade: `routing_tokens` (B60, 2026-10-06).** `routing_outcomes` gained one nullable
integer column (§3.2). `create_all` never adds a column to a table that already exists, so a
database that already has `routing_outcomes` (the Spark, the DGX lab) needs it added by hand.
**Run this before rolling the image.** The application still boots against an unmigrated
table and still serves: the ORM names the column in every `INSERT` and `SELECT` on the
table, so every outcome write fails (swallowed, logged as `outcome record failed`, so serving
continues, but no rows are recorded) and reads of the table fail until the ALTER runs. The
admin export returns an empty stream: the error is raised after the `200` header has been
sent, so it shows in the server log, not in the status code. The `/v1/feedback` outcome
lookup errors.

PostgreSQL:

```sql
ALTER TABLE routing_outcomes ADD COLUMN IF NOT EXISTS routing_tokens INTEGER;
```

SQLite (it has no `IF NOT EXISTS` for `ADD COLUMN`; a second run fails with
`duplicate column name`, which is harmless):

```sql
ALTER TABLE routing_outcomes ADD COLUMN routing_tokens INTEGER;
```

Rows written before the ALTER keep the column null. The policy simulator replays a served
row from before it as it always did, and **excludes** a rejected or failed one, counted under
`missing_routing_tokens` (`docs/reference/policy-simulator.md` §6).

That the application boots and serves against the unmigrated table, records nothing, and
records again after the SQLite statement is pinned by
`tests/test_outcome_routing_tokens.py::test_r13_unmigrated_table_serving_continues_and_the_documented_alter_repairs_it`
(a SQLite file, three real boots). The PostgreSQL statement is not run by any test.

## 2. Content-free by contract

Both tables hold **ids, enum values, numbers, entity types and version hashes only.** They
never hold prompt or completion text, tool-call arguments, `reason` strings, upstream error
text, feedback comments or corrected output.

This is the same rule the trace's `sp.candidates` and `sp.scoring` attributes follow. It is
what makes an admin-wide export acceptable: the export carries routing metadata, not
request content.

Enforced by:

| What | Test |
|---|---|
| No column on either table has a name that suggests text (`prompt_text`, `completion`, `content`, `message`, `comment`, `corrected`, `reason`, `error`); token counts are the only exemptions. `routing_tokens` is a nullable integer | `tests/test_outcome_store.py::test_schema_is_content_free` |
| A request **rejected** for its size, carrying a marker, an SSN and an e-mail address, writes a row with none of them; `routing_tokens` is an integer count | `tests/test_outcome_routing_tokens.py::test_r1_rejected_row_with_pii_carries_a_count_and_no_content` |
| A served request that contains an SSN and an e-mail address writes a row with neither value in any column; the entity **types** remain | `tests/test_outcome_hooks.py::test_outcome_row_carries_no_request_content` |
| The builder copies no text from the response or the trace | `tests/test_outcome_builder.py::test_build_ok_outcome_is_content_free` |
| `rejected` keeps `name` and `code` only, never `reason` | `tests/test_outcome_builder.py::test_build_failure_outcome_no_eligible_stores_only_name_and_code` |
| The gate's outcome context carries no prompt text, even when the prompt has an SSN | `tests/test_outcome_ctx_pipeline.py::test_outcome_ctx_has_no_prompt_text_even_with_ssn` |
| Feedback `comment` and `corrected_output` text is never stored locally | `tests/test_outcome_feedback.py::test_comment_and_corrected_output_text_never_stored_locally` |
| `request_shape` keys come from closed sets: a sentinel in message text, in a part's `type` and in a role name reaches neither the row, the `sp.request.*` trace attributes nor the dropped-parts log line | `tests/test_request_shape.py` |
| `workload` and categorical feedback values are regex-validated slugs of at most 64 characters | `tests/test_outcome_builder.py::test_parse_workload_*`, `tests/test_outcome_feedback.py::test_bad_categorical_value_is_refused` |

Failure rows are built from the same outcome context as served ones, and from candidate
names and codes only. End-to-end tests send PII through a served request, a `no_eligible`
request and a `verify_failed` one.

**Token counts are lengths, not content.** `prompt_tokens`, `completion_tokens`,
`prompt_tokens_bucket`, `complexity` and `routing_tokens` say how large a request was and
nothing about what it said. They are a side channel on length only. Since `routing_tokens`
(B60) that length is recorded for rejected requests too, where before only the capped
`complexity` was.

The one field a client controls is `workload`. The slug format limits what fits there, but
it cannot stop a client from encoding personal data in a slug. Clients must not do that
(§4).

## 3. `routing_outcomes`: one row per request that reached routing

Source: `app/apps/models.py::RoutingOutcome`, built by `app/apps/outcomes.py`
(`build_ok_outcome`, `build_failure_outcome`).

### 3.1 Statuses: when a row is written

| `status` | HTTP | Written when |
|---|---|---|
| `ok` | 200 | The request was served. Covers the plain response and every stream mode (`verified_then_stream`, `stream_unverified`, `incremental_verify`). |
| `backend_failed` | 502 | Every attempt failed upstream (`BackendUnavailable`), or a real-token stream's backend failed. The same request also gets a usage row with `status="error"`. |
| `verify_failed` | 422 | Step 9 failed closed (`response failed verification`). A model **was** served before step 9 refused it, so the row is attributed like an `ok` row (§3.5). |
| `no_eligible` | 422 | The candidate set was empty: after the eligibility filters, or after the router's per-request budget filter (`no_eligible_model`). |
| `context_overflow` | 400 | Every attempt refused on context length (`context_length_exceeded`). |
| `at_capacity` | 503 | Every endpoint that could serve the request was at its `max_concurrent` (B82) and no backend call failed (`endpoint_capacity_exhausted`). `conflicting_core` carries no requirements and state `at_capacity`; `rejected` lists the full endpoints with code `at_capacity`. A usage row with reason `at_capacity` is written beside it. |
| `cancelled` | 499 | The client disconnected before an answer (non-stream, and the keepalive stream). No model is attributed (`chosen` is null, `attempts` empty). A usage row with `status="cancelled"` is written beside it. Consumers must treat the status set as open: parse unknown values rather than rejecting them. |

**No row is written** for requests that never reached a routing decision, or whose failure
says nothing about one:

- `401` (bad or missing token), `429` rate limit, `429` daily budget;
- `503` policy-gate error (`PolicyGateError`);
- `400` `streaming_not_supported`, `422` body validation errors;
- `422` pinned-model rejection (`model_not_found`: the client pinned a model the app may not
  use);
- `500` unhandled errors;
- a real-token stream whose backend finished but produced no final result ("stream ended
  without a final result"). This is rare, fits no status, and writes no usage row either.
  It is a known gap.

A real-token stream (`stream_unverified`, `incremental_verify`) whose client disconnects
mid-stream is different: RouteForge drains the backend to recover the accounting, then
writes the `ok` row as usual.

### 3.2 Columns

"Null on failure rows" means `build_failure_outcome` leaves the column null, empty or zero,
because no response exists to read it from. **Exception:** a `verify_failed` row is built
from the served attempt's trace (§3.5), so the routing, verify, cost and token columns are
filled on it exactly as on an `ok` row.

| Column | Type | What it is |
|---|---|---|
| `request_id` | str, PK | The response `id`: `req-` followed by the 32 hex digits of a random UUID4 (36 characters, 128 random bits), so ids do not collide within the retention window. |
| `application_id` | str, indexed | The tenant. Foreign key to `applications`, `ON DELETE CASCADE`, like `usage_records`. |
| `ts` | datetime, indexed | When the row was written (UTC). |
| `request_started_at` | datetime, nullable | When the request entered RouteForge (UTC): taken at `/v1/chat/completions` handler entry, **before** authentication, B59 admission and the daily spend check -- the same instant a failure row's `latency_ms` is measured from. On every row of a request that has one, whatever its status. Exported in ISO-8601 with an offset, like `ts`. Null only on rows written before the column. With it, a request's arrival is recorded rather than estimated as `ts − latency_ms` (the capacity model, `docs/reference/policy-simulator.md`). Added 2026-12-25 (B66 item 9). |
| `trace_id` | str, nullable, indexed | The Langfuse trace id, present only when telemetry exported one. Always null on failure rows. A join key for `/v1/feedback`. |
| `status` | enum | §3.1. |
| `app_policy_version` | str | The app's compiled policy version, from the gate. |
| `endpoint_registry_version` | str, nullable | The endpoint registry version. `ok` rows read it from the response's `policy` block; failure rows read the live registry, and it is null if that read fails. |
| `routing_policy_version` | str | The routing+pricing content hash (`sp.routing_policy_version`). |
| `workload` | str, nullable | The validated client tag (§4). |
| `workload_source` | enum | `client` (a valid tag was supplied), `none` (nothing supplied) or `invalid` (supplied but rejected; `workload` is then null). |
| `session` | str, nullable, indexed | The client's own `x-routeforge-session` label, at most 128 characters, validated. Null when the header is absent or invalid. Never the server-derived session id (`server.derive_session_id`), which only groups traces. A label the client chose, content-free by contract (§2). Written on every status. |
| `requested_alias` | str, nullable | The per-app model alias the client sent as `model` (see `docs/reference/per-app-config.md`, `model_aliases`). `requested_model` and `chosen` hold the resolved slug. Null for a plain slug pin or `auto`. |
| `tier_target` | str, nullable | The **first routing decision's** own target tier (§3.5). A failed gateway hop records it too, so after a failover it is the failed attempt's target; it is never borrowed from a later hop (a trace from before 2026-09-23 whose failed hop lacks it reads null). The target is the tier after the complexity rule, risk floor, escalation and the clamp to the best **policy**-allowed tier (prior failures and open circuits never clamp it, 2026-11-11), and **before** the budget fallback. The served tier can be lower when the budget fallback stepped down, or when a prior failure or an open circuit forced a `tier_downgrade` (see `scoring`). Null on `no_eligible` and `cancelled` rows; on `backend_failed` and `context_overflow` rows it is the failed request's first routing decision's (2026-11-11, B70 item 2; null on rows written before). |
| `route_reason` | enum, nullable | Why the served model sits in its tier, first match wins: null on a cache hit or no attempts; `failover` (some attempted model was not served); `escalation` (more than one served router hop, no failed attempt); `quality_floor` (B80: an enforced quality floor was met, so the served model is the cheapest qualifier; shadow and `unmet_*` floor decisions never claim it); `placement` (a candidate rejected by a placement rule -- residency, region, retention, raw-sensitive -- sat at or above the length tier and strictly below the served tier); `risk_floor` (target tier above the length tier); `length_tier` (served tier is the length tier); `advisor` (B108, 2026-11-13: the Switchyard advisor's tier was applied -- `switchyard_applied` true -- and the served tier is that tier; on such a row every rule above that reads "the length tier" reads the advisor's tier instead, since it replaced the length tier as the soft target); `only_eligible` (the first hop's `scoring` record lists exactly one candidate; a missing record is not evidence); `other`. `failover` also covers a request an open circuit moved below its targeted tier (`scoring.tier_downgrade.cause == "circuit_open"`, 2026-11-11). A failed effort-first re-send (B81 step 2a: a failed gateway hop whose `reasoning_effort_reason` is `escalated`) is not counted as an attempt here -- it re-sent to the model that had just served, and that answer was kept -- so the row reads the reason it would have without the re-send; the attempt stays in `attempts` and `backend_errors`. Null on a cache hit, a row with no attempts, and failure rows other than `verify_failed` -- except `no_failover` (2026-11-11, B70 item 1): a `backend_failed` row where exactly one distinct endpoint was attempted and, after it failed, the router had no candidate left at or above the request's risk/escalation floor (including because every other candidate was over the per-request budget). Not set when the failover attempt cap ended the loop instead (e.g. `max_failover_attempts: 0`), nor when several endpoints were tried. It tells a feasible set of one apart from a generic outage; the 502's message says "no failover candidate". Deployed DBs need `ALTER TABLE routing_outcomes ADD COLUMN route_reason VARCHAR(16);` (or `scripts/migrate_app_policies.py`). Added 2026-11-04. |
| `complexity` | float, nullable | The router's complexity input, `tokens_after / 2000` (post-compression tokens). Written on failure rows too when compression ran before the failure. Null on a semantic-cache hit. |
| `routing_tokens` | int, nullable | The token count the router was given: `tokens_after`, RouteForge's **own** count of the model-facing messages (and, on a tool conversation, the replayed tool-call arguments and the tool schemas) after the gate and after step-5 compression. It is the number `complexity` is derived from, the per-request budget is checked against and the cost term of the score is computed from. **Not the backend's count**: that is `prompt_tokens`, and the two differ on almost every request. Written on **every** status, rejected rows included, so the policy simulator can replay a rejected request at its real size. Null on a semantic-cache hit (no router ran) and on rows written before the column existed. A count, never text (§2). Added 2026-10-06 (B60). |
| `prompt_tokens_bucket` | enum, nullable | `<1k`, `1k-4k`, `4k-16k`, `16k-64k` or `>64k`, over the response's `usage.prompt_tokens`. Lower bound inclusive: exactly 1000 tokens is `1k-4k`. Null on failure rows other than `verify_failed`. |
| `sensitivity` | enum | `public`, `internal`, `confidential` or `restricted`, from the gate. |
| `risk_class` | str | From the gate. |
| `floor_risk_class` | str, nullable | The risk class the router's tier floor read (`ctx.risk_class_for_floor`, B150): `low` \| `medium` \| `high`. Equal to `risk_class` unless the app's `risk_min_score` lowered it (never a `high` one). Written on every row from the gate on, so a routed row with the axis unset records `floor_risk_class == risk_class`. Null only on rows written before the column. The policy simulator and shadow replay prefer it over the class rebuilt from `detected_entity_types` (`docs/reference/policy-simulator.md`). Added 2026-12-25. |
| `risk_ignored_entities` | JSON object, nullable | `{entity TYPE: span count}` the bar set aside for the floor (B150). `{}` when nothing was; types and counts only, never a value or a detector score. Those types are still in `detected_entity_types`. Null only on rows written before the column. Included in `GET /admin/outcomes/export`. Added 2026-12-25. |
| `guard_block` | JSON object, nullable | B152: which content-guard layer refused the request. Set only on `content_blocked` and `content_guard_unavailable` rows; NULL on every other row, `ok` rows and monitor-mode would-blocks included. Shape: `{"step": "content_guard" \| "content_guard_output", "verdict": "block" \| "error", "layers": [{"layer", "model", "outcome": "block" \| "error" \| "oversize", "categories", "rule_ids", "error", "action"?}]}`, non-`allow` layers only. `action` (`monitor` \| `enforce`) is present only when the guard config has `category_actions` (B133); a `monitor` layer was flagged but did not refuse. A B130 output-check 503 records the output record (`content_guard_output`). Operator category slugs / protocol codes, rule ids and reason codes only: never a score, latency, cost, rule value, matched text, judge policy or model output. Returned as `guard` by `GET /admin/rejections` and included in `GET /admin/outcomes/export`. Added 2026-12-26. |
| `onprem_only` | bool | From the gate. |
| `detected_entity_types` | JSON list[str] | Entity **types** the gate detected (`US_SSN`, `EMAIL_ADDRESS`), sorted and de-duplicated. Never values. |
| `requested_model` | str, nullable | The model slug the client pinned in the request's `model` field. Null when the request was unpinned (`model: "auto"` or omitted -- the gate's own meaning of "auto"). Written on every status, failure rows included. A pin the app may not use is a `model_not_found` 422 and writes no row (§3.1). Added 2026-09-24 (B55). |
| `max_tokens` | int, nullable | The client's output-token cap: `max_completion_tokens` if set, else `max_tokens` -- the same value the router prices the request at (`app/routing/router.py::client_output_cap`). Null when the client set neither (the router then prices at `budgets.default_estimated_output_tokens`). Written on every status. Added 2026-09-24 (B55). |
| `eligible` | JSON list[str] | The names the **first routing decision** (§3.5) **scored** (`scoring.candidates`): the candidates left after the eligibility filters and the router's own tier, budget and circuit filters. Falls back to `[chosen]` when the hop carries no scoring record. On `backend_failed` and `context_overflow` rows whose request reached the router, the failed first decision's scored set (2026-11-11, B70 item 2); `[]` on `no_eligible` and `cancelled` rows. |
| `rejected` | JSON list[{name, code}] | Candidates excluded, `{name, code}` only. On `ok` and `verify_failed` rows -- and, since 2026-11-11, `backend_failed`/`context_overflow` rows whose request reached the router -- the first routing decision's (§3.5) rejected list. An eligibility-stage rejection carries its stable code (`residency`, `region_not_allowed`, `circuit_open`, …); the router's own later filters (tier, budget, lower score) have `code: null`. A scored candidate that lost appears in both `eligible` and `rejected` (code null). On `no_eligible` rows, see §3.3. |
| `attempts` | JSON list[str] | Models tried, in hop order, including failed hops. `ok`: each failed gateway hop's first-scored candidate and each router hop's chosen model. `verify_failed`: read from the served attempt's trace, as for `ok`. `backend_failed` and `context_overflow`: the models the gateway attempted; a real-token stream has exactly one. `[]` on `no_eligible`. |
| `chosen` | str, nullable | The served model: the last router hop that chose one. Null when nothing was served, and also on a semantic-cache hit (§3.4). |
| `scoring` | JSON, nullable | The first routing decision's (§3.5) scoring record (`RankResult.to_record()`, the same content as `sp.scoring`): weights, and per candidate its score and four terms with their sources. Ids and numbers only. When any decision hop was served below its targeted tier because of endpoint state, `scoring.tier_downgrade` is the last such hop's `{"from": tier, "to": tier, "cause": "prior_failure" \| "circuit_open"}` (2026-11-11, B70/B71; stored here so no migration is needed) -- never below the request's risk/escalation floor. Null on `no_eligible` and `cancelled` rows; on `backend_failed`/`context_overflow` rows the failed first decision's (2026-11-11). |
| `circuit_bypass` | bool | True if any routing decision -- a router hop or a failed gateway hop -- bypassed the circuit breaker (every candidate in the target tier was open). Read from the failed request's decisions on `backend_failed`/`context_overflow` rows (2026-11-11); false on other failure rows. |
| `cache_hit` | bool | True when a semantic-cache entry served the request (§3.4). False otherwise, and on every failure row. |
| `cost_usd` | float | The total cost across hops (`cost.total_usd`). On `verify_failed` rows the served attempt's cost, which was incurred. `0` on other failure rows. |
| `latency_ms` | float | **Two definitions.** `ok` rows: the sum of the trace records' `latency_ms` (the same figure the usage row carries). Failure rows: wall-clock time from the start of the request handler to the failure, which includes authentication and gate time. Do not pool the two. |
| `backend_ms` | int, nullable | The **served** backend call's own duration, in whole milliseconds (rounded down): the `latency_ms` of the router hop whose answer was returned -- the backend adapter's timing of that one call (`app/gateway/backends/litellm_backend.py`), with any queueing inside the endpoint, but none of RouteForge's own steps. **On a streamed request** (`stream_unverified`, `incremental_verify`) it is the time the backend stream was **open** -- from the start of `generate_stream` to after its last chunk -- so it includes RouteForge's per-chunk redaction (the hold-back redactor) and any backpressure from a slow client: endpoint occupancy, not pure generation time. After a failover it is the attempt that served, never a failed one; after a confidence escalation it is the last call, whose answer was returned. Null on a semantic-cache hit and on every row with no served call (`backend_failed`, `no_eligible`, a refusal); set on a `verify_failed` row, and on a `content_guard_unavailable` row that carries an output-guard record, whose call was served and then refused. Null on rows written before the column. On an `ok` row it is never more than `latency_ms`. Added 2026-12-25 (B66 item 9). |
| `prompt_tokens`, `completion_tokens` | int | The **backend's** billed counts, from the response `usage` (on `verify_failed`, the served attempt's). `0` on other failure rows: no backend answered, so nothing was billed. For how large such a request was, read `routing_tokens`. |
| `verify_required`, `verify_performed`, `verify_passed` | bool, nullable | From the trace's `verify` record. On `verify_failed` rows `true`, `true`, `false`. Null on other failure rows. |
| `verify_mode` | enum, nullable | See below. `failed` on `verify_failed` rows; null on other failure rows. |
| `tool_arg_redactions`, `tool_arg_skipped` | int, nullable | What the **tool-argument bar** (B69, `tool_args_min_score` in `docs/reference/per-app-config.md`) did on this request, ingress (replayed tool calls) and egress (the model's tool calls) summed: spans rewritten inside `tool_calls[*].function.arguments`, and detected spans that passed through unredacted because they scored below the bar. `0` when nothing was rewritten or skipped (including every request without tool calls); written on every status from the gate on, so a failure row still records what was skipped on the way in. Null only on rows written before the columns existed. Counts, never text (§2). Added 2026-11-11. |
| `tool_arg_skipped_types` | JSON list[str], nullable | The entity **types** of the skipped spans, sorted, de-duplicated (`["US_DRIVER_LICENSE"]`). Never values. These types are still in `detected_entity_types` — the bar changes rewriting, never detection. Added 2026-11-11 (B69). |
| `switchyard_mode` | enum, nullable | The app's **effective** Switchyard advisor mode for this request (`shadow` \| `enforce`), when it ran: min(deployment `routing.switchyard.mode`, the app's `adaptive_routing`), an app with no setting capped at `shadow` (B108; see `docs/reference/switchyard-integration.md`). Null when it did not run: effective mode `off`, a semantic-cache hit, or a request rejected before routing. Rows written before B108 recorded the deployment mode, and an `enforce` there was acted on like `shadow`. Added 2026-11-12 (B104/B105). |
| `switchyard_role`, `switchyard_tier` | enum, nullable | What the advisor proposed: role `efficient` \| `capable` and the tier it maps to (`cheap`, or `switchyard.capable_tier`). Null on a fallback. In `shadow` the proposal is never acted on. Added 2026-11-12. |
| `switchyard_confidence` | float, nullable | The advisor's confidence (0..1); null when Switchyard reported none (holds, overrides, the picker default) and on a fallback. Added 2026-11-12. |
| `switchyard_agreed` | bool, nullable | `switchyard_tier` equals the **served** tier (the served router hop's `chosen_tier`). Null on a fallback and on a row where nothing was served. The agreement rate is `avg(switchyard_agreed::int)` over non-null rows. Added 2026-11-12. |
| `switchyard_fallback_cause` | enum, nullable | Why the advisor made no proposal: `timeout` \| `error` \| `unconvertible` \| `invalid_role` \| `routing_call_refused`; `pinned` (B115): the request named a model (a slug, or a per-app alias resolved to one; `requested_model` is set), so there was no tier choice and the advisor was not called -- role and tier are null; or, under `enforce` only, `quality_floor`: the advisor did propose (role and tier are set) but a live B80 floor in `enforce` decided, so the proposal was not applied (design §2). Null otherwise. Added 2026-11-12. |
| `switchyard_applied` | bool, nullable | True when the proposal was passed to the router (effective mode `enforce`, request inside the app's deterministic `adaptive_routing_sample_rate` sample, no fallback). False when the advisor ran but its proposal was only recorded: `shadow`, an unsampled `enforce` request, any fallback, a deciding B80 floor. Null when the advisor did not run and on rows written before the column existed. Added 2026-11-13 (B108). |
| `backend_errors` | JSON list, nullable | One entry per **failed** backend attempt, in `attempts` order: `{"model": slug, "type": exception class name, "http_status": int or null, "kind": ...}` (B117, `app/gateway/gateway.py::classify_backend_error`). `kind` is a closed enum, first match wins: `context_overflow` (`ContextWindowExceeded`), `local_error` (a local programming-error class, our bug), `timeout` (checked before `connect`: litellm's `Timeout` is also an `APIConnectionError`), `connect` (before the status, because litellm reports status 500 on a connection error that never got a response), then by status `http_429`, `http_4xx`, `http_5xx`, else `other`. Written on `backend_failed` rows (for a stream, the one streamed attempt), on buffered `context_overflow` rows (a streamed context overflow writes no outcome row at all, as before B117) and on `ok` rows that succeeded after a failover -- or, B81 step 2a, whose effort-first re-send failed after the served answer. That entry names the served model and carries one extra key, `"effort_escalation": true` (a closed bool, present only on the re-send's entry, absent on every other entry and on every row from before step 2a); the policy simulator reads the marker, never the model name, to tell it from a failover. `connect` also covers `httpx.RemoteProtocolError` ("server disconnected"). If a registered secret appeared in the upstream error text, the scrubbed exception (`UpstreamError`) replaces the original class, so only its status is kept and `kind` follows the status. Null when no attempt failed. Never the exception message, a URL or a host (§2). The failure trace carries the kinds as `sp.backend_error_kinds`, and each failed hop's span `sp.backend_error`. Added 2026-11-15 (B117). |
| `request_shape` | JSON, nullable | The client request's shape as received (B123, `ChatRequest.shape()`): `has_tools` (bool), `n_tools`, `tool_mode` (bool: the client-driven tool path ran, `_is_tool_conversation`), `message_roles` (count per role; `system` \| `developer` \| `user` \| `assistant` \| `tool` \| `function`, anything else `other`), `content_parts` (count per content type across all messages: `string` for plain-string content, else the part type — `text` \| `input_text` \| `output_text` \| `image_url` \| `input_image` \| `file` \| `input_file` \| `input_audio` \| `refusal`, anything else `other`), `dropped_parts` (same keys: the non-text parts flattening discarded; `{}` when none) and `empty_messages` (system/developer/user messages with no text after flattening and no `tool_calls`). Closed-set keys and counts only — a client's role or part-type string is never stored verbatim. Written on every status that writes a row; null on older rows. The same record is on the trace root span as `sp.request.*`. Added 2026-11-18. |
| `cached_prompt_tokens` | int, nullable | Prompt tokens the provider reported as served from its prefix cache for the served call (B141). `NULL` means the provider reported nothing, which is not the same as `0` (reported, none cached). Included in `GET /admin/outcomes/export`. Added 2026-12-15 (0.48.0). |
| `guard_cost_usd` | float, nullable | Content guard spend (input and output check) already inside `cost_usd` (B134). `0.0` on an `ok` row with no guard; `NULL` only on rows written before the column (unknown, not 0); refusal and failure rows carry their guard share (`0.0` when no guard ran). Included in `GET /admin/outcomes/export`. Added 2026-12-24 (0.50.0). |
| `governance_state` | string, nullable | The client's `x-routeforge-governance` state label (B95): charset-checked at parse time (1-64 chars, starts with a letter, `A-Z a-z 0-9 . _ : -`, at most 4 digits), then redacted once, in the gate, with the request's own detector (the app's custom recognizers included) and cut to 64 characters; the response, the outcome row, the trace and `request_policy_version` carry that one value. When no detector runs for the app (detection off and nothing needs one) it is recorded as the grammar admits it -- client metadata, not scanned. Never verified. Null when no hint was sent. Written on served and failed rows alike. Added 2026-12-24 (0.50.0). |
| `governance_narrowing` | JSON list, nullable | The canonical narrowings that hint requested, in vocabulary order, e.g. `["placement=onprem_only", "max_tier=mid"]`; `[]` for a state-only hint; null when no hint was sent. What was REQUESTED (whether placement actually moved is in the trace's `sp.placement_sources`). What B97's forecast replays: the policy simulator applies a recorded hint to the row in every arm (`docs/reference/policy-simulator.md` §6) and its narrowing forecast matches on it (§13). Added 2026-12-24 (0.50.0). |
| `reasoning_effort` | string, nullable | The client's requested `reasoning_effort` (B81): one of `none`, `minimal`, `low`, `medium`, `high`, `xhigh`, `max` (a closed enum; any other value was a `422` and wrote no row). Null when the request sent none -- distinct from the real level `none`. Written on served and failed rows alike, so the policy simulator replays the request's feasible-set exclusion (a model declared without the level is ineligible). Exported by `GET /admin/outcomes/export`. Added 2026-12-25. |
| `answer_confidence` | float, nullable | The FIRST answer's confidence (B67 item 1): `GenerationResult.confidence`, the figure the gateway's escalation rule compared with `routing.confidence_escalation_threshold` -- `min(1, exp(mean token logprob / confidence_logprob_temperature))` when the provider returned logprobs, else the backend's fixed stand-in (`DEFAULT_CONFIDENCE = 0.9`). Read off the FIRST router hop that served an answer: the figure compared against the threshold, so after a confidence escalation it is the triggering (below-threshold) figure -- what calibrating the threshold needs -- and with no escalation it is the served answer's own. The escalated answer's figure is on its own hop in the trace (`sp.answer_confidence`); `route_reason: escalation` marks such a row. Null with no served answer (failures, cache hits), on a streamed answer (no logprobs) and on rows written before the column. Recorded only: nothing reads it back into routing. Included in `GET /admin/outcomes/export`. Added 2026-12-25. |
| `answer_confidence_source` | enum, nullable | Where `answer_confidence` came from: `logprob` (derived from the provider's token logprobs -- a measurement), `default` (a fixed stand-in, not a measurement: the provider sent no logprobs, the bench's simulated backend, or a backend that did not label its figure) or `none` (no figure at all: a streamed answer). Null exactly when the row has no served router hop. A `0.9` that is a real measurement reads `logprob`; the default reads `default`. Added 2026-12-25. |
| `reasoning_effort_sent` | enum, nullable | The effort level the FIRST served hop actually sent to its backend (B81 step 2a): a client's own value or one the router chose; one of `none`, `minimal`, `low`, `medium`, `high`, `xhigh`, `max`. Null when no level was sent (the request sent none and the router abstained or was in the control arm), with no served hop, and on rows written before the column. Added 2026-12-25. |
| `reasoning_effort_source` | enum, nullable | Who set `reasoning_effort_sent`: `client` whenever the client sent a level, on any ceiling (then `reasoning_effort_sent` is that level); `router` when the router sent one; else `none` (nobody; also what a row reads when the deployment ceiling is `off` and the client sent nothing). Null only with no hop to read and no client level, and on older rows. Added 2026-12-25. |
| `reasoning_effort_reason` | enum, nullable | Why the router chose or abstained (closed set): `risk_floor`, `cloud_candidate`, `undeclared`, `no_entry`, `level_not_declared`, `quality_floor`, `sample_out`, `workload_table`, `default`, `uncapped_clamp`, `escalated`, `mode_off`. Null when the ceiling is `off` and on older rows. Added 2026-12-25. |
| `reasoning_effort_shadow` | enum, nullable | The level the table WOULD have sent, recorded in shadow mode and in the control arm where nothing was sent (same closed enum as `reasoning_effort_sent`). Null when there is none. Added 2026-12-25. |
| `reasoning_effort_arm` | enum, nullable | The request's randomised arm under `enforce`: `treatment` or `control`, by a hash of `"effort:" + request_id` at the app's `reasoning_effort_sample_rate`. A property of the REQUEST, fixed before any candidate is known, so it is on every row the request writes -- served, failed over to a cloud or undeclared model, failed, or a semantic-cache hit -- and treatment's failures stay in the A/B. Null outside `enforce`, when the client sent a level, on a high-risk or `require_verification` request, when the workload has no level, and on older rows. The per-hop fields say what the served hop did. Added 2026-12-25. |
| `conflicting_core` | JSON, nullable | A `no_eligible` row's minimal conflicting core (P3b): `ConflictingCore.to_record()` — requirement ids/`security`/`source`/`detail`, endpoint state, `candidates_considered`; no `label`, no `hints`. Content-free. Null on every other status, and null when the router's own core computation failed (`core=None`). See `docs/reference/conflicting-core.md`. Added 2026-09-25 (P3b). |

**`verify_mode`** is derived from the `verify` record, checking the reason first:

1. reason starts with `waived` → `waived_stream` (`stream_unverified`);
2. reason is `incremental` → `incremental` (`incremental_verify`);
3. `required` is false → `not_required`;
4. `passed` is false → `failed`;
5. otherwise → `verified`.

The reason is checked first because real `stream_unverified` and `incremental_verify` rows
always carry `required: false`. Checking `required` first would record them all as
`not_required`. A `verified_then_stream` request runs the full pipeline, so it records
`verified` or `not_required` like a plain request.

### 3.3 `no_eligible` rows: telling the cases apart

A `no_eligible` row has no trace, so `eligible` is `[]` and `rejected` comes from the
exception (`NoEligibleCandidate.rejected`):

| Case | `rejected` |
|---|---|
| Eligibility filters removed every candidate (residency, app scope, region, retention, …) | every candidate, each with its stable `code` |
| Per-request budget filter (`max_cost_usd_per_request`) removed every candidate in reach | the over-budget candidates, each with `code: null` |
| The pool is empty (no model onboarded, none in YAML) | `[]` |

So the budget case and the empty-pool case are distinguishable only by `rejected` being
non-empty with null codes. `conflicting_core` (P3b) names the same rejection more
precisely — the minimal set of requirements no available candidate met together, with
endpoint state (disabled, empty pool, …) kept separate — for both the eligibility case and
the budget case; see `docs/reference/conflicting-core.md`.

### 3.4 Semantic-cache hits

A request served from the semantic cache is recorded as `ok`, but its trace has no router
hop (only the `verify` and `cache` records). So a cache-hit row has `cache_hit: true`, and
`chosen`, `tier_target`, `scoring`, `complexity` and `routing_tokens` are null (the hit
returns before compression), and `eligible` and `attempts` are `[]`. The model that produced the cached answer is not recorded. The report puts these
rows in their own chosen bucket, `(cache)`: never in an endpoint's bucket (that endpoint
did not answer), and never in `(none)` (the request was served).

### 3.5 Which hop each column describes

A request can take several hops: a **failover** (the chosen model's call failed, the
gateway re-selects without it) or a **confidence escalation** (the served answer scored
below the threshold, the gateway re-routes to a higher tier). The row describes two
different hops, on purpose:

- `eligible`, `scoring`, `tier_target` and `rejected` describe the request's **first
  routing decision**: the first trace entry that is either a router hop or a failed gateway
  hop carrying `scoring`. That is the decision that picked the first attempt. After a
  failover it is the failed hop (its scoring and rejected set are kept on the gateway
  record); after an escalation it is the first, unserved router hop. `tier_target` comes
  from that record alone: the gateway records the decision's `tier_target` and
  `circuit_bypass` on a failed hop too, so there is no fallback to a later router hop
  (whose target can differ after an escalation). `circuit_bypass` is true when any
  decision hop, router or failed gateway, bypassed an open circuit.
- `chosen` is the **served** model: the last router hop that chose one. `backend_ms`
  (B66 item 9) is that same hop's backend-call duration.
- `attempts` lists every model tried, in order, so the path between the two is visible.

So the scoring record ranks the first attempt, not necessarily `chosen`. It is enough to
recompute the router's **first** ranking offline; it is not the record of the hop that
served. Learning studies the router's first choice and its outcome, and every later hop
is recoverable from `attempts`.

A `verify_failed` row follows the same rules. `Pipeline.run` stashes the trace of the
served attempt, with every free-text `reason` removed, in the route's `internals`
out-parameter before it raises (`app/apps/outcomes.py::outcome_trace`); the route builds
the row from it through the same reader as an `ok` row (`trace_features`).

### 3.6 `cache_miss_cause`: why a prompt-cache miss happened (B82)

Nullable `VARCHAR(32)`, written with the row (`app/apps/cache_miss.py`). Three caches stay
apart: `cached_prompt_tokens` measures the **provider prompt cache** (a non-`onprem`
endpoint) or the **self-hosted prefix cache** (vLLM/Dynamo, an `onprem` endpoint); the
**semantic cache** (`cache_hit` rows) is RouteForge's own and is never a prompt-cache miss.

A served row is classified against its **predecessor**: the latest earlier `ok`,
non-semantic-cache-hit row of the same application with the same `trajectory_key` (else
the same `session` label). It is a **miss** when the endpoint reported cached counts
(never guessed when it did not), the expected prefix `min(previous prompt, this prompt)` is
at least 1 024 tokens, and fewer than half of it came back cached. Cause, first match:

| cause | when |
|---|---|
| `endpoint_switch_policy` | another endpoint served, and the previous one was not in this request's eligible set (policy, residency, capacity, an open circuit) or failed on this request |
| `endpoint_switch_score` | another endpoint served though the previous one was eligible: the score chose it |
| `provider_or_config_change` | same endpoint, but `endpoint_registry_version` or `routing_policy_version` changed |
| `ttl_expired` | same endpoint and config, more than 300 s since the predecessor (a self-hosted prefix cache evicts by LRU, so a long gap there reads this too) |
| `prefix_changed` | the prompt is shorter than the predecessor's (history compacted or rewritten) |
| `unknown` | none of the above |

Null: not a miss, no predecessor, no key, an endpoint that reports no counts, a
semantic-cache hit, any non-`ok` status. The per-key report is
`GET /admin/applications/{app_id}/cache-report` (api-reference). Content-free: endpoint
names, version hashes, counts and times only. A deployed DB needs
`ALTER TABLE routing_outcomes ADD COLUMN IF NOT EXISTS cache_miss_cause VARCHAR(32);`
(`scripts/migrate_app_policies.py` adds it).

## 4. Workload tagging

A client may label a request with a workload, such as `claims.summary`. The label groups
outcomes in the export and the report. It never affects routing.

| Source | Precedence |
|---|---|
| `x-routeforge-workload` request header | wins whenever present, valid or not |
| `metadata.workload` in the request body (the OpenAI `metadata` object) | used only when no header was sent |

- **Validation.** The value is lower-cased, then must match `^[a-z0-9][a-z0-9._-]{0,63}$`
  (at most 64 characters).
- **Invalid tags are dropped, not rejected.** The request is served normally (HTTP 200) and
  the row records `workload: null, workload_source: "invalid"`. A header that fails
  validation is not replaced by `metadata.workload`. A `metadata` that is not an object, or
  a `workload` that is not a string, is also `invalid`. No header and no `metadata.workload`
  key gives `workload_source: "none"`.
- **Not forwarded upstream.** `metadata` is not in `FORWARDED_PARAMS`, so the backend never
  sees it (`tests/test_outcome_hooks.py::test_metadata_workload_is_stored_and_not_forwarded_upstream`).
- **No personal data.** Treat the tag like `x-routeforge-session`: a label for a kind of
  work, not an identifier for a person or a record. Clients must not put personal data in
  it. The slug format limits what fits, but it cannot enforce this, and the tag is stored
  as given.

## 5. `outcome_feedback`: zero or more rows per request

Source: `app/apps/models.py::OutcomeFeedback`.

| Column | Type | What it is |
|---|---|---|
| `id` | int, PK, autoincrement | |
| `request_id` | str, indexed | A **logical** link to `routing_outcomes.request_id`, not a foreign key. |
| `application_id` | str, indexed | Always the application that owns the outcome row: the authenticated caller for `/v1/feedback`, the snapshot's tenant for admin feedback. |
| `ts` | datetime, indexed | When the score was recorded. |
| `score_name` | str | One of `route_correct`, `preferred_model`, `failure_type`, `quality`, `corrected_output`. |
| `value_num` | float, nullable | A numeric score. NaN and ±infinity are refused (no row). |
| `value_cat` | str, nullable | A categorical score. Must match `[A-Za-z0-9._:/-]{1,100}` (`/` so a `preferred_model` score can name a slashed model slug such as `nvidia/llama-3.1-nemotron-nano-8b-v1`); a value that does not is refused (no row), not truncated. |
| `source` | enum | `app` (`POST /v1/feedback`) or `admin` (the console). |

**Never stored:** `comment` and `corrected_output` text. Both are free text that can carry
PII. They go only to the app's own Langfuse project, as before this feature. A
`corrected_output` submission writes a second row, `score_name: "corrected_output"`,
`value_num: 1.0`, so "a correction was submitted" can still be counted.

## 6. Feedback linkage

### 6.1 `POST /v1/feedback` (app token)

The body names the request by `request_id`, `trace_id`, or both. At least one is required;
neither gives `422 one of trace_id or request_id is required`.

1. **Lookup.** RouteForge looks for the outcome row by `request_id` when given, otherwise by
   `trace_id`, **scoped to the authenticated caller's application**. Another application's
   request is indistinguishable from one that does not exist: both give `recorded: false`
   and no local row.
2. **Local record.** If the row exists, the score is written to `outcome_feedback` with
   `source: "app"`.
3. **Langfuse.** The score is posted to the app's own Langfuse project, as before, when a
   trace id is known: the one in the body, or else the outcome row's `trace_id`.

The response is `{"stored": <bool>, "recorded": <bool>}`, always HTTP 200:

| Field | Meaning |
|---|---|
| `stored` | Unchanged: whether the score reached the app's Langfuse project. `false` when the app has no provisioned project, no trace id is known, or the post failed. |
| `recorded` | Whether the **primary** score was written locally. `false` when outcomes are disabled, the request was not found for this app, a categorical value failed validation, or the local store failed. The extra `corrected_output` row does not affect it. |

Local store failures are logged (`serving.obs` warning) and swallowed. They never change
the HTTP status or `stored`, and never block the Langfuse post.

Feedback can be recorded for any status, including failures, by `request_id`. A failure
row has no `trace_id`, so feedback on it is local only.

### 6.2 Admin feedback (`POST /api/requests/{request_id}/feedback`, admin session)

The console's feedback form records with `source: "admin"`, under the request's own
application. It records locally **even when the request has no trace**. That case
previously did nothing; it now returns `{"stored": false, "reason": "no trace",
"recorded": <bool>}`. The request must still be in the console's `request_snapshots`
cache (404 otherwise), and that cache keeps only the most recent requests.

## 7. Export: `GET /admin/outcomes/export`

The admin session cookie (all applications) or a service credential `rf_svc_…` (its own
application only: `application_id` omitted defaults to it, any other value is `403`);
`401` without either, and an app token is refused. Returns `application/x-ndjson`,
streamed.

| Parameter | Default | Notes |
|---|---|---|
| `since` | `until` minus 7 days | ISO-8601. A value with no offset is taken as UTC. A bad value is `422`. |
| `until` | now | ISO-8601, as above. The range is inclusive at both ends. |
| `application_id` | all applications | Filter to one application. |
| `limit` | `100000` | Maximum lines. Values above 100 000 are capped at 100 000; a value below 1 is `422`. |

Rows are ordered by `(ts, request_id)` and read in keyset pages of 1000, each in its own
database session, so a large export is never held in memory. Each row's feedback is joined
per page by `(application_id, request_id)`, never by `request_id` alone.

**Line format** (`routeforge.outcome/v1`), one JSON object per line:

```json
{"schema": "routeforge.outcome/v1",
 "outcome": {"request_id": "req-3f9c1a2b0d4e4c6f8a1b2c3d4e5f6a7b", "application_id": "app-claims",
             "ts": "2026-09-23T10:15:02.118000+00:00", "trace_id": "8d2e…",
             "status": "ok", "app_policy_version": "39260c5ee1ad",
             "endpoint_registry_version": "a41c…", "routing_policy_version": "5be0…",
             "workload": "claims.summary", "workload_source": "client",
             "tier_target": "cheap", "complexity": 0.41, "prompt_tokens_bucket": "<1k",
             "sensitivity": "restricted", "risk_class": "high", "onprem_only": true,
             "detected_entity_types": ["US_SSN"],
             "eligible": ["qwen3.8-27b", "llama-8b"],
             "rejected": [{"name": "gpt-cloud", "code": "residency"},
                          {"name": "llama-8b", "code": null}],
             "attempts": ["qwen3.8-27b"], "chosen": "qwen3.8-27b",
             "scoring": {"weights": {…}, "candidates": [{"name": "qwen3.8-27b", "score": …, …}, …], …},
             "circuit_bypass": false, "cache_hit": false, "cost_usd": 0.00021, "latency_ms": 3620.4,
             "prompt_tokens": 812, "completion_tokens": 140, "routing_tokens": 820,
             "verify_required": true, "verify_performed": true, "verify_passed": true,
             "verify_mode": "verified"},
 "feedback": [{"score_name": "quality", "value": 0.8, "source": "app",
               "ts": "2026-09-23T10:20:44.002000+00:00"}]}
```

(Wrapped here for reading; on the wire each record is one line. Values are illustrative.)

- `outcome` carries every `routing_outcomes` column. `ts` and `request_started_at` (when
  not null) are ISO-8601 with an explicit offset.
- `feedback` lists that request's `outcome_feedback` rows. `value` is `value_num` when set,
  otherwise `value_cat`.
- The schema tag's major version (`v1`) changes only on an incompatible change. The loader
  refuses any other major.

```bash
curl -s -b "rf_admin_session=<session>" \
  "http://<host>:8080/admin/outcomes/export?since=2026-09-16T00:00:00Z&application_id=app-claims" \
  > outcomes.ndjson
```

`rf_admin_session` is the cookie the console sets at admin login.

Tested by `tests/test_outcome_export.py` (shape, feedback join, filters, `limit`, paging
across a page boundary, 401 without admin, 422 on bad dates).

## 8. Retention

The hourly beat of the observation flusher (`app/main.py::_observation_loop`, which also
runs once at startup) calls `prune_outcomes(older_than_days=retention_days)`:

- it deletes `routing_outcomes` rows by their `ts`, and `outcome_feedback` rows by **their
  own** `ts`. Feedback given late can outlive its outcome row by up to that delay;
- it runs in its own session and `try` block, independent of the observation-log prune. A
  failure in one never stops the other or the flusher;
- it is skipped when `outcomes.enabled` is `false`. Rows written before the switch was turned
  off stay until it is turned back on.

## 9. Write path and failure handling

- **Where.** `ok` rows are written in `_finalize` (`app/api/routes.py`), right after the usage
  row, for every response shape. Failure rows are written from the same error handlers that
  map the exception to its HTTP status (`_record_exception_outcome`), on the plain path and
  in the keepalive stream's error frame. A real-token stream's backend failure goes through
  `_record_failed_stream`.
- **Best effort.** A failed build or write is logged as a `serving.obs` warning
  (`outcome record failed request=<id>`) and swallowed. It never fails the request or
  changes the response, and it never touches the usage row. Metering stays the billing
  record.
- **Cost.** The write is inline, in its own database session: **one extra commit per
  request**, in the same place as the usage row. It does add that latency.
- **No metric.** There is no write-failure counter; `/metrics` still has five families. A
  failed write is an operator log concern, not a routing signal. Alert on the log line if
  you need to.
- **Identity.** `tests/test_outcome_hooks.py::test_outcomes_disabled_writes_no_row_and_same_response`
  checks that the response is the same with the feature on and off.

## 10. Store functions

`app/apps/store.py`: `write_outcome`, `get_outcome`, `find_outcome`, `write_feedback`,
`feedback_for`, `prune_outcomes`, `iter_outcomes`. `feedback_for` takes an optional
`application_id`; the export always passes it. Each takes an `AsyncSession`, and the
caller commits. `get_outcome` and `find_outcome` are app-scoped: a row owned by another app
returns `None`. `find_outcome` with neither id returns `None`, never an unscoped query.
`iter_outcomes` pages by the keyset `(ts, request_id)` rather than `OFFSET`, so paging stays
stable under concurrent writes.

## 11. What these records cannot tell you

**Production observes only the served endpoint for each request.** There is no record of
what another eligible endpoint would have returned, so oracle regret cannot be computed
from outcomes, and the report never prints it. Comparing endpoints across requests is
confounded by the router's own choices: the router sends different kinds of request to
different endpoints. The router is deterministic, so there are no propensities to correct
for that either. Treat any per-endpoint figure as descriptive, not causal.

**The one exception is the reasoning-effort control arm (B81 step 2a).** When an app sets
`reasoning_effort_sample_rate`, the router assigns each request to `treatment` or `control`
at random, independently of the request, and records it in `reasoning_effort_arm`. Within
one app, comparing the two arms is a randomised comparison, so a difference in cost, latency
or quality between them is causal for the effort level. It says nothing about any other
column, and nothing across apps or without the arm. `scripts/effort_report.py` is the report
that makes that comparison: per (app, workload), treatment against control
only, each quality signal judged on its own with Holm's correction, the saving an estimate
printed only beside those verdicts. See
[the FeasibleRouteBench guide](../guides/feasible-route-bench.md#production-the-effort-ab-report).
FeasibleRouteBench (the offline sweep of every eligible endpoint) is the tool for
counterfactual comparisons; exploration within the feasible set is P2b-3.

## 12. Trajectory reports (B72 step 4)

An agent's task is a sequence of calls, each with its own outcome row. When an application
sets `trajectory_mode` to `header` or `sticky` ([per-app config](per-app-config.md#trajectory_mode--carrying-a-restriction-along-a-conversation)),
each row carries `trajectory_key` — the app-scoped hash of the client's
`x-routeforge-trajectory` id, or `-` for the anonymous `sticky` envelope that every id-less
call of the application shares (it mixes unrelated calls and is reported with
`anonymous: true`). A **trajectory** is the rows of one application with one key. Rows with
no key belong to no trajectory and are not reported.

The reports are **a query over `routing_outcomes`**. No table and no column, but **one index**:
`ix_routing_outcomes_app_ts` on `(application_id, ts, trajectory_key)`, added after release.
Run `scripts/migrate_app_policies.py` before rolling the image (it creates the index
`CONCURRENTLY` on Postgres, `IF NOT EXISTS`); until then `/health` `schema_missing` names
`routing_outcomes.ix_routing_outcomes_app_ts` and the list falls back to the `ts` index.
Read-only and content-free: ids, counts, money, enums, entity **types** and timestamps.

### 12.1 Endpoints

Both accept an admin session (any application) or a service credential (`rf_svc_`, its own
application only; any other application, existing or not, is `403` before anything is
read). App tokens are `401`. A credential scoped to one workload (B143) still sees every
workload's trajectories of its application, as with `/admin/outcomes/export`.

**`GET /admin/applications/{app_id}/trajectories?since=&until=&limit=&offset=`** — the
application's trajectories with at least one row in `[since, until]` (ISO-8601; default the
last 7 days, like the export; at most 31 days wide, and `since` after `until` is `422`), most
recently active first. `limit` 1–200 (default 50);
`next_offset` is set when another page exists. Each item: `trajectory_key`, `anonymous`,
`first_seen`, `last_seen`, `calls`, `served`, `cost_usd`, `latency_ms_total`,
`prompt_tokens`, `completion_tokens`, `cached_prompt_tokens` (null when no row reported
it), `models_used` (distinct endpoints that served a model call), `onprem_only_calls`,
`placement_raised_calls`. **These figures cover the window only.** The response echoes the
`since` and `until` it used; pass them back when paging so every page covers one window.

Cost: two statements per page. The first picks the page of keys from
`ix_routing_outcomes_app_ts` alone (an index-only scan of the window and an in-memory hash of
its keys); the second aggregates only that page's keys. On a local Postgres 16 with 1.44 M
rows for one application over 90 days (default `work_mem`), a 30-day page took about 0.3 s
with nothing written to disk; the single-statement query it replaced took 0.7 s there and
sorted 37 MB to disk.

**`GET /admin/applications/{app_id}/trajectories/{trajectory_key}?since=&until=&offset=`** —
the trajectory's rows in `[since, until]` (no `since`: from its first row; no `until`: now).
One page is the **newest** 5000 rows of that window, summarised oldest first; `truncated:
true` says older rows exist and `next_offset` pages back to them. The console passes the
list's window, so a row and its drawer cover the same calls. `422` for a key that is not 32
hex characters or `-`, or `since` after `until`; `404` for an unknown application, or a key
with no row in the window. Returns `summary`, `calls` (the per-call timeline: request id,
time, status, served endpoint, tier target, cost, latency, tokens, cache hit, on-prem,
placement raised, inherited) and `envelope`, read-only:

| `envelope` field | Meaning |
|---|---|
| `trajectory_mode` | The application's compiled mode now. |
| `inherit_scope`, `next_call_inherits` | What a call of this trajectory made now would inherit, read by the same function the gate reads with (`app/policy/trajectory.py::inherited_types`): `none` under `off` (and for `-` under `header`), `key` (this envelope) under `header`, `application` under `sticky` — **the union of every live envelope of the application**, not only this key's. |
| `live_entity_types`, `expires_at` | This key's own live observations and their latest expiry. |

### 12.2 The summary

| Field | Meaning |
|---|---|
| `calls`, `served`, `by_status`, `semantic_cache_hits` | Rows, `ok` rows, rows per `status`, `ok` rows that were semantic-cache hits. |
| `cost_usd`, `guard_cost_usd` | Sum of row `cost_usd` (already includes guard spend); guard spend alone, null when no row recorded it. |
| `latency_ms_total`, `_mean`, `_max` | Over row `latency_ms`. |
| `first_seen`, `last_seen`, `duration_s` | First and last row time. |
| `prompt_tokens`, `completion_tokens` | Sums. |
| `cached_prompt_tokens`, `cache_reported_calls` | Sum of `cached_prompt_tokens` (B141) over the model calls that reported it, and how many did. Null when none did: *not reported* is not 0. |
| `resent_prompt_tokens_estimate` | Σ over consecutive model calls of `min(previous prompt, this prompt)`: the tokens re-sent if each call extends the previous one ([research note §2.2](../research/trajectory-feasible-routing.md)). An estimate; content-free rows cannot prove the prefix. |
| `uncached_resent_tokens` | The B82 cache report's `resent_tokens` (§3.6): of those, the part the endpoint did not report as cached, over calls that report cached counts. Null when none do. |
| `models` | Per served endpoint: model calls and cost. |
| `model_switches`, `switches`, `switches_by_cause` | Where consecutive model calls were served by different endpoints, with `cause`: `policy` (the previous endpoint was not eligible for this call), `failover` (it was eligible and failed on this call), `score` (it was eligible and did not fail; the router chose another). |
| `onprem_only_calls` | Rows with `onprem_only`. |
| `placement_raised_calls`, `placement_tightenings` | Rows where a sensitivity rule raised placement (`placement_raised_to`, `placement_raised_by` types, B71 item 7). |
| `inherited_calls`, `inherited_entity_types` | Rows that inherited types from the envelope, and the union of those types. |

"Model calls" are `ok` rows that are not semantic-cache hits and have a served endpoint;
failed rows and cache hits are not in the switch or re-sent sequence.

### 12.3 Console

The per-application page has a **Trajectories** tab: a window select, a paged list (Refresh
and Load more — there is no stream for trajectories, so nothing polls), and a detail drawer
over the list's window (pinned when the first page loads, so Load more covers the same
window) with the summary, models, switches, placement tightenings, what the next call
inherits, this key's own envelope and the call timeline; it pages to older calls.

### 12.4 Pruning expired envelopes

`trajectory_envelopes` rows are deleted once `expires_at <= now - grace`
(`app/policy/trajectory.py::prune_expired_envelopes`). It runs on the observation flusher's
hourly beat (due at startup, so the first run is about `flush_interval_s` after boot), in its
own guarded run: a failure is logged and never stops the observation or outcome prune. At
most 20 batches of 5000 rows per run, each its own short transaction; the next run continues
a larger backlog. The log line is `trajectory envelopes pruned rows=N` — counts only.

- **Grace** `SP_TRAJECTORY_PRUNE_GRACE_HOURS` (default 1) absorbs clock skew between
  replicas. A negative, non-finite or unparseable value falls back to the default; a value
  below 5 minutes is raised to 5 minutes.
- **It cannot change a decision.** The gate's envelope read and its write-skip check ignore
  every row with `expires_at <= now`, and the grace is never negative, so a deleted row had
  already stopped counting (`tests/test_trajectory_envelope_prune.py` checks it as a property).
- **Multi-replica safe.** Every replica may run it: the delete is idempotent, and a row one
  replica deleted is simply not found by another.
- Outcome rows are not touched; they follow `outcomes.retention_days` (§8).
