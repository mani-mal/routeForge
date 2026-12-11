# Changelog

Notable changes to RouteForge. Versions follow the serving-plane image tags
(the lab was last deployed at 0.47.0).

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
