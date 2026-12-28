# Per-application configuration: the protection and delivery knobs

Operator-facing reference for the per-app override knobs — `residency`, `policy_mode`,
`model_input`, `client_output`, `capture_io`, `pii_detection`, `content_integrity`,
`escalate_residency_on_detection`, `pii_entity_denylist`, `pii_score_threshold`,
`pii_exempt_patterns`, `tool_args_min_score`, `risk_min_score` and `stream_mode`. For the *why* (which knobs are safe to expose
per-app and which aren't), read the per-app-config flexibility design note
first — this page is the how-to. If the question is *"I have a new app, what should I
set?"* rather than *"what does this field do?"*, start with
[`choosing-app-settings.md`](../guides/choosing-app-settings.md) — the decision guide and
its three recipes — and come back here for the field-level detail.

> **This page is authoritative for the axes, their values, the precedence order, the
> presets and the validation rules.** [§ The axes](#the-axes--the-authoritative-model)
> below is the single source; every guide in `docs/guides/` states the same rules and
> links here. Where a guide and this page disagree, this page is wrong until it is
> fixed — but the real authority is `app/policy/compile.py`, which is one pure function
> and is what both the admin API and the request path read.

They all follow the same shape as the existing `capture_io` / `compression_enabled`
per-app overrides: `null` (unset) inherits the deployment-wide default; a set value
overrides it for that application only, subject to a write-time clamp that keeps the
override from ever being able to breach a hard guarantee.

---

## The axes — the authoritative model

There are **two kinds of setting**, and conflating them is the mistake this model exists
to prevent:

| | Governs | Fields |
|---|---|---|
| **Placement** | *Where compute may run.* Nothing else. | `residency`, and the placement-adjacent `allowed_regions` / `require_no_retention` |
| **Protection** | *How much is done to the data.* Nothing else. | `model_input`, `client_output`, `capture_io`, `pii_detection`, `content_integrity`, `stream_mode`, `tool_args_min_score`, `risk_min_score` |

`allowed_regions` and `require_no_retention` are placement-adjacent **constraints** rather
than a second placement axis: they can only narrow which endpoints a request may reach,
never widen it and never change what the gate does to the data. See
[Endpoint data handling](#endpoint-data-handling--region-retention-raw-sensitive-content).

**Neither may be inferred from the other.** A protection setting can never move
placement, and a placement setting can never change a protection value. The one
exception is declared, named and raise-only: `config/policy.yaml`'s `sensitivity_rules`
may *tighten* residency when an entity is detected, gated per app by
`escalate_residency_on_detection`, and every rule that fires is named on the response and
on the trace. That is the whole cross-axis surface; there is no other path.

All of this is resolved by one pure function, `compile_policy` in `app/policy/compile.py`.
It takes the stored per-app policy plus the deployment settings and returns an
`EffectivePolicy`. The admin API validates that compiled result, `app_policy_version`
hashes it, the gate and the pipeline read it, and the decision certificate reports it.
Nothing re-derives a posture anywhere else.

### The placement axis

| Field | Values | Meaning |
|---|---|---|
| `residency` | `any` \| `private_cloud_ok` \| `onprem_only` | Where compute may run. `onprem_only` filters cloud out of the candidate pool **before** the router scores anything (CLAUDE.md rule 3) — never a post-hoc check. |

`null` inherits the application row's `default_residency`, which itself defaults to `any`.
**A stored residency that is not one of the three legal values denies to `onprem_only`** —
the most restrictive placement — and the write that tried to store it is refused. That is
true in the compiler *and* in `app/policy/context.py`, which calls the same
`resolve_residency` function, so the two cannot disagree about one app's placement.

### The protection axes

| Field | Values | Meaning |
|---|---|---|
| `model_input` | `raw` \| `redact` | What the **model** is shown. `redact` replaces detected entities with placeholders before any backend sees the text; `raw` forwards the original. |
| `client_output` | `raw` \| `redact` | What the **client** receives. `redact` runs egress redaction over the completion (and over `tool_calls.function.arguments`); `raw` returns the model's text verbatim. Independent of `model_input`. |
| `capture_io` | `off` \| `redacted` \| `full` | What **telemetry** stores. `off` = no I/O content at all (metadata only); `redacted` = telemetry builds its *own* redacted copy of the raw values; `full` = raw, and only ever into the app's own Langfuse project. |
| `pii_detection` | `off` \| `regex` \| `presidio` | Which **detector** the above use when one is needed. `null` inherits `serving.policy.pii_detection`. |
| `content_integrity` | `transformations_allowed` (default) \| `exact` | `exact` disables all lossy compression (Headroom) for the app, so its content survives byte-for-byte. A **data** control, not a privacy control: it never changes placement. |
| `stream_mode` | `off` \| `verified_then_stream` \| `stream_unverified` \| `incremental_verify` | How `stream: true` is served. No deployment-wide default — `null` means the app never opted in. See [`stream_mode`](#stream_mode) below. |
| `tool_args_min_score` | float in `[0.0, 1.0]` (deployment default `0.5`) | The **tool-argument bar**: inside tool-call `function.arguments` only, a detected span of a type in the deployment's `tool_args_bar_types` list is rewritten only if its detector score is at least this; every other type is always rewritten. Rewriting only — detection, classification and message text are unchanged. See [`tool_args_min_score`](#tool_args_min_score--the-tool-argument-bar) below. |
| `risk_min_score` | float in `[0.0, 1.0]` (default `0.0`; capped by the deployment ceiling `max_risk_min_score`, default `0.0`) | The **risk-floor bar**: a detected span of a type in the deployment's `tool_args_bar_types` list that scores below this is ignored when the request's **risk floor** (minimum tier) is derived — and nowhere else. Placement, detection and redaction still see it. Off by default; see [`risk_min_score`](#risk_min_score--the-risk-floor-bar) below. |
| `escalate_residency_on_detection` | `true` (default when `null`) \| `false` | Whether a declared `sensitivity_rules` entry may **raise** this app's residency. It can only ever prevent a tightening; it can never loosen placement, and `false` does not stop the rule from setting `require_verification` or the sensitivity label. |
| `content_guard` | `null` (off) \| an object (below) | A **request blocker** in step 2 (and, with `check_output`, an answer blocker in step 9): deterministic rules, a safety classifier and/or an LLM judge, in `monitor` or `enforce` mode. `null` = no guard, no cost, no behaviour change. `policy_mode` presets never set it. The deployment ceiling `content_guard_required` raises it, and an app may reference a shared guard preset (B131). See [`content_guard`](#content_guard----block-disallowed-requests-and-prompt-injection) and [`content-guard.md`](content-guard.md). |

`policy_mode` is **a preset, not an axis.** It is a preset over two of them — see below.

### Precedence — how a value is resolved

For every axis, highest wins:

1. **Deployment ceiling** — `serving.policy.allow_app_passthrough`,
   `serving.policy.allow_app_pii_downgrade`. No app may weaken *past* it by its own
   choice. Note what each one floors an app at, because they differ:
   `allow_app_passthrough: false` clamps `model_input` and `client_output` to `redact`
   outright, so no app on the deployment is in a no-protection posture whatever its row
   or the deployment default says. `allow_app_pii_downgrade: false` clamps `detection`
   back to **the deployment's own `serving.policy.pii_detection`** — not to `presidio`.
   So on a deployment whose default is `regex` (or `off`), closing that ceiling leaves
   every app at `regex` (or `off`); it forbids an app from *choosing* a downgrade, not
   the deployment from *being* one. A deployment that wants `presidio` everywhere has to
   set the default as well as the ceiling.
2. **The explicit per-app value** — the column, when it is not `null`.
3. **The `policy_mode` preset** — for `model_input`, `client_output` and (only when
   `pii_detection` is `null`) `pii_detection`.
4. **The deployment default** — `serving.policy.pii_detection`,
   `observability.langfuse.capture_io`, `serving.policy.default_policy_mode`.

**Anything that cannot be parsed denies.** A ceiling that is not the literal boolean
`true` reads as closed. An axis value that is not a legal member of its vocabulary
resolves to that axis's protective end (`residency → onprem_only`, `model_input →
redact`, `client_output → redact`, `capture_io → off`, `pii_detection → presidio`,
`stream_mode → off`) **and** the write is refused with a 422 naming the value. A typo is
never answered `200` and stored as a policy nobody asked for. This holds for a malformed
*deployment default* too, not only for a per-app value.

### Default versus ceiling — they are different things

The three concepts the guides used to blur:

- A **default** is what an app inherits when it leaves a field `null`. It is a starting
  point, and an app may explicitly differ from it.
- A **ceiling** (`allow_app_passthrough`, `allow_app_pii_downgrade`) is an absolute
  deployment constraint. No app may weaken past it, and clearing a field does not escape
  it — a `reset` is judged on the value the app will inherit afterwards.
- An **explicitly permitted per-app downgrade** may legitimately differ from the default
  without violating any ceiling. "A per-app policy can only narrow the global rules" is
  *not* the rule and never was: an app may set `pii_detection: off` on a deployment whose
  default is `presidio`, as long as `allow_app_pii_downgrade` permits it.

### The presets

`policy_mode` sets two axes at once, and nothing else:

```
policy_mode: enforced     ->  model_input: redact,  client_output: redact
policy_mode: passthrough  ->  model_input: raw,     client_output: raw
```

Plus one narrow inheritance rule: an app whose `policy_mode` resolves to `passthrough`
**and** whose `pii_detection` is `null` resolves `pii_detection` to `off`. An app that
*names* a detector gets the detector it named, in either posture. (Before the compiler,
`passthrough` forced the null detector unconditionally — that was counterexample CE-3,
and there is a [pre-roll audit](#pre-roll-audit-policy_mode-passthrough-rows-that-also-set-pii_detection)
for rows in that shape.)

`policy_mode` is still reported on every response and trace, but it is now **derived**
from the compiled axes rather than read from the column: the stamp reads `passthrough`
exactly when `model_input` and `client_output` are both `raw`, and `enforced` otherwise —
including when a ceiling refused the app's requested `passthrough`. The stamp always
names what ran, never what was asked for.

`policy_mode` never touches placement. It does not widen `allowed_providers`, does not
clear `onprem_only`, and does not appear anywhere in `app/policy/context.py`'s placement
computation.

### The validation rules, with their error codes

Every rule is checked against the **compiled, post-write** effective policy — never
against the request body — so a partial `PUT` that never mentions a field is still judged
on the state the write will actually produce, and a `reset` is judged on what the app
falls back to. A rejected write applies nothing at all. Codes are from
`app/policy/compile.py::validate_effective` and are stable API surface.

| Code | Fires when | Fix |
|---|---|---|
| `<AXIS>_UNKNOWN_VALUE` (e.g. `CAPTURE_IO_UNKNOWN_VALUE`, `RESIDENCY_UNKNOWN_VALUE`) | a stored value is not a legal member of its axis | use one of the values the message lists |
| `AXIS_VALUE_NOT_IMPLEMENTED` | the value is named in the design but deliberately not built — `tokenize`, `authorized_rehydrate`, `resolve_tokens`, `trusted_raw`, `inherit_model` | pick an implemented value; see [Not implemented](#not-implemented--rejected-rather-than-faked) |
| `PASSTHROUGH_FORBIDDEN` | `policy_mode: passthrough`, or `model_input: raw`, or `client_output: raw`, while `allow_app_passthrough` is false | lift the deployment ceiling, or stay protected |
| `PII_DOWNGRADE_FORBIDDEN` | a per-app `pii_detection` of `off`/`regex` while `allow_app_pii_downgrade` is false | lift the ceiling, or use the narrow levers (`pii_entity_denylist` etc.), which this ceiling does not gate |
| `CAPTURE_FULL_NEEDS_OWN_PROJECT` | `capture_io: full` with no provisioned per-app Langfuse project | attach the app's own project first, or use `redacted` |
| `CAPTURE_FULL_NEEDS_NO_PROTECTION` | `capture_io: full` on an app — **at any residency** — that has not declared a no-protection posture. **`onprem_only`:** `model_input: raw` **and** `client_output: raw` only (unchanged by B31 — `pii_detection: off` alone does not qualify); **any other residency:** that, **or** `pii_detection: off` set by the app (or by its `passthrough` preset). The message names the condition for the app's residency. Replaced the `onprem_only`-only `CAPTURE_FULL_ONPREM_NEEDS_NO_PROTECTION` on 2026-11-11 (B31); the code was never on the wire (the 422 carries the message only) | declare the posture (`policy_mode: passthrough` resolves both data axes; off-prem, `pii_detection: off` also qualifies), or use `redacted`/`off` |
| `CAPTURE_REDACTED_NEEDS_A_DETECTOR` | `capture_io: redacted` with `pii_detection` resolving to `off` | set `pii_detection` to `regex` or `presidio`, or use `off`/`full` |
| `STREAM_UNVERIFIED_FORBIDDEN_ONPREM` | `stream_mode: stream_unverified` on an `onprem_only` app | use `verified_then_stream` or `incremental_verify` |
| `STREAM_UNVERIFIED_FORBIDDEN_REDACTED_OUTPUT` | `stream_mode: stream_unverified` with an **explicitly set** `client_output: redact` | use `incremental_verify` or `verified_then_stream`, or set `client_output: raw` |
| `INVARIANT_*` | the save-time invariant check (below) found that this app's compiled policy would break monotonicity, noninterference, or "placement never weakens protection" | report it — reaching one of these means the compiler misbehaved for this app, not that the operator typed something wrong |

**The save-time invariant check.** After the rules above pass, `set_policy` compiles the
same app over a fixed 18-point grid — the three residency values, both extremes of each
protection axis, and three detected-entity signals — and refuses the write if any of
design §7's first three invariants fails. It is bounded and I/O-free by construction
(the grid is a module-level constant), so it adds a small, fixed number of pure-function
calls to the write path and never unbounded work. What it does **not** catch is stated in
[the research note](../research/policy-compiler-noninterference.md#8-what-is-not-proven).

### The two deliberate unlocks

Two combinations that used to be refused are now legal. Each is a consequence of giving a
consumer its own view of the data, and each is a deliberate contract change:

1. **`capture_io: redacted` with `model_input: raw`** — including the
   `passthrough + capture_io: redacted` pair the admin API rejected outright. Telemetry no
   longer reuses whatever view the gate handed the *model*: `app/obs/export.py::_set_io`
   builds its **own** redacted copy from the raw values using the app's detector. So raw
   model input no longer implies raw telemetry. It stays rejected when `pii_detection`
   resolves to `off` (`CAPTURE_REDACTED_NEEDS_A_DETECTOR`) — with no detector there is
   nothing to build an honest redacted copy with, and that was all the old rule was ever
   really protecting against.
2. **`client_output: redact` with `model_input: raw`** — the configuration that could not
   previously be expressed at all: *the trusted, in-boundary model sees the real value;
   the client response is redacted; telemetry stores a redacted copy or nothing.*
   `app/output/verify.py` runs the real detector on egress whenever `client_output` is
   `redact`, whatever the model was shown.

Every other combination behaves exactly as it did. In particular these stay **rejected**:
`capture_io: full` without a declared no-protection posture (at any residency since B31,
2026-11-11; before that, only `onprem_only` apps were checked, and their rule — raw/raw
only — is unchanged); `capture_io: full` with no
own Langfuse project; `capture_io: redacted` with no detector; `stream_unverified +
onprem_only`.

### Recipes

Built from the axes. `residency` is always your own decision — set it from the customer's
contract, never from the recipe.

| Recipe | `model_input` | `client_output` | `capture_io` | `pii_detection` | Shorthand |
|---|---|---|---|---|---|
| **Protected** (default) | `redact` | `redact` | `redacted` | `presidio` | `policy_mode: enforced` |
| **Protected, no telemetry I/O** | `redact` | `redact` | `off` | `presidio` | `policy_mode: enforced` + `capture_io: off` |
| **Trusted compute, safe client response** | `raw` | `redact` | `redacted` or `off` | `presidio` or `regex` | set both axes explicitly |
| **Router only** | `raw` | `raw` | `full` or `off` | `off` | `policy_mode: passthrough` |
| **Router + meter + tracer, redacted traces** | `raw` | `raw` | `redacted` | `regex` or `presidio` | unlock 1 |

The third row is the one P1a exists for. Write it explicitly — no preset produces it:

```jsonc
PUT /admin/applications/{app_id}/policy
{ "residency": "onprem_only",
  "model_input": "raw",          // the in-boundary model sees the real values
  "client_output": "redact",     // the HTTP response does not
  "capture_io": "redacted",      // nor does the trace
  "pii_detection": "presidio" }
```

### Not implemented — rejected rather than faked

`model_input: tokenize`, `client_output: authorized_rehydrate`, the per-tool axes
(`tool_arguments`, `tool_results_to_model`), the protected-reference broker, and endpoint
data-handling metadata (region, retention) are **not built**. A policy naming one gets a
422 (`AXIS_VALUE_NOT_IMPLEMENTED`) saying so, rather than being accepted and silently run
as the nearest thing that does exist.

There is **no tokenization and no detokenization anywhere in RouteForge.** The gate
produces a redaction map while redacting and then discards it; nothing re-inserts original
values on egress. A redacted value is gone for the rest of that request. The practical
consequence, worth saying to a customer before they design around it: a redacted SSN
cannot be used as a lookup key by a tool. `<US_SSN_1>` is a placeholder, not a reference —
if the tool needs the real value, the app needs `model_input: raw`.

### The decision certificate

Every response's `policy` block and every trace carries what the compiler decided, so an
auditor never has to infer one axis from another:

```
sp.placement, sp.placement_sources
sp.model_input_mode, sp.client_output_mode, sp.telemetry_io_mode
sp.detection_mode, sp.content_integrity_mode, sp.stream_mode
sp.content_guard_mode, sp.content_guard_verdict,         # the content guard: what ran, what it
sp.content_guard_layers, sp.content_guard_would_block    #   decided (never any text)
sp.cross_axis_rules_fired, sp.detected_entity_types     # types only, never values
sp.candidates, sp.app_policy_version, sp.routing_policy_version
sp.endpoint_registry_version, endpoint_data_handling    # the endpoint declarations a decision rested on
sp.checks: {chosen_in_eligible_set, fallback_in_eligible_set}
sp.tool_args_min_score, sp.tool_args_bar_types,          # the tool-argument bar, its types
sp.tool_arg_redactions, sp.tool_arg_skipped,             # and what it did (counts,
sp.tool_arg_skipped_types                                #   types -- never values)
sp.risk_min_score, sp.risk_class,                        # B122: only when the app runs the
sp.floor_risk_class, sp.risk_ignored_entities            #   risk-floor bar (types:counts)
sp.verification_verdict, sp.failover_attempts,           # B96: the step-9 verdict, failed
sp.backend_error_kinds                                   #   backend calls, their closed kinds
sp.governance_state, sp.governance_narrowing,            # B95: only when a governance hint
sp.request_policy_version                                #   was accepted
```

`sp.detection_mode` reports the detector that **actually ran on this request**, not the
configured axis. The gate builds a detector only when some consumer needs one — the model
(`model_input: redact`), the client (`client_output: redact`), telemetry
(`capture_io: redacted`) or placement escalation
(`escalate_residency_on_detection`) — so an app in a raw/raw posture with `capture_io: off`
and no escalation scans nothing even if it names `pii_detection: presidio`, and the
certificate says `off`. That matters because `sp.detected_entity_types` is empty in both
cases: "nobody looked" must not read as "looked and found nothing". The configured value is
still available from the admin API's `effective.detection`, and it is folded into
`app_policy_version`.

`sp.checks` is the one per-request proof: the model(s) the gateway actually used were
drawn from *this request's* own eligible set. Policy-wide invariants are vouched for by
`app_policy_version`, which passed the save-time check. Raw values never appear — entity
types and counts are the evidence. The console's request drill-down reads the same fields.

---

## Two ways to set these

Most fields on this page can be set either way; they hit the same endpoint and the same
clamps. **The four P1a data-handling fields — `model_input`, `client_output`,
`content_integrity` and `escalate_residency_on_detection` — are API-only for now:** the
admin API accepts them, `compile_policy` resolves them and the request drill-down displays
the resolved values, but the Settings tab has no control for them yet.

- **Console** — *Application → Settings tab.* Since `ui:0.17.0` every field `PolicyIn`
  accepted at that time has a control there (the four P1a axes above are the exception). The tab is six numbered, collapsible steps, each showing a
  one-line summary of its current values: **1 Access** (API tokens), **2 Placement**
  (residency, providers, tiers, models), **3 Protection** (`policy_mode`, with a
  collapsible *Detection & narrowing* sub-group holding `pii_detection`,
  `pii_score_threshold`, `pii_entity_denylist` and `pii_exempt_patterns`), **4 Telemetry**
  (the app's own Langfuse credentials, then `capture_io`), **5 Delivery and limits**
  (`stream_mode`, Headroom, rate limit, budget) and **6 Privacy rules**. Steps 2–5 are one
  row server-side and one PUT: **Save policy** appears at the foot of each of them and
  every copy writes all four. The console mirrors the clamps below to disable an option it
  knows the server will refuse — always with the reason and the way out on the option
  itself — and shows the server's 422 verbatim under the Save button when a write is
  rejected anyway. The server remains the authority; the console only explains it.
- **Admin API** — `PUT /admin/applications/{app_id}/policy`, as in the examples
  throughout this page. Still the scriptable path, and still exactly equivalent.

The per-field sections below each name the console control alongside the API field.

## The PUT merges — `null` does not clear (`reset` does)

**This is the sharpest edge in the whole per-app surface, and it bites anyone scripting
against the endpoint.** `set_policy` persists `body.model_dump(exclude_none=True)`, so a
field the request body omits — **or sends as an explicit JSON `null`, which parses the
same way** — keeps the application's *currently stored* value. It is left untouched, not
blanked back to "inherit the deployment default". Every clamp on this page is then
evaluated on that *effective* (post-merge) value, so a partial PUT touching one field is
judged on the real state the write will actually produce, rather than on a value that is
about to be silently wiped.

One consequence worth stating plainly:

- **`{"pii_entity_denylist": null}` does not clear a denylist.** Send `[]`, or name the
  field in `reset` (below). The same holds for `pii_exempt_patterns` and every other
  list field.

Nothing in this codebase relies on clear-by-omit.

### `reset` — the one way to put a field back to `null`

Because `null` means "leave it alone", a field that has been set could never be returned
to `null` = *inherit the deployment default*. `reset` is the explicit, additive escape:

```jsonc
// clear the stored posture and the stored confidence floor; leave everything else alone
PUT /admin/applications/millwise/policy
{ "reset": ["policy_mode", "pii_score_threshold"] }
```

- Merge semantics are **unchanged**. A field is cleared only when it is named in `reset`.
- Names are validated against the writable policy columns (`app/apps/store.py`'s
  `POLICY_FIELDS`). An unknown name is a **422**, never a silent no-op.
- Naming a field in `reset` *and* sending a value for it in the same request is a **422**
  contradiction, not a precedence rule.
- **Every clamp is evaluated on the post-reset effective value.** A reset changes what the
  write produces, so it is judged on that state, and a rejected write applies nothing at
  all. In particular: an `onprem_only` + `passthrough` + `capture_io: "full"` application
  is legal, but `{"reset": ["policy_mode"]}` alone would leave it **`enforced`** and still
  storing raw I/O — refused with the usual 422 (CLAUDE.md rules 2/8). Clear the capture in
  the same write (`{"capture_io": "off", "reset": ["policy_mode"]}`) and it succeeds.
  Deployment ceilings fire the same way: on an install with
  `default_policy_mode: passthrough` and `allow_app_passthrough: false`, clearing an app's
  explicit `enforced` is refused, because the default it would inherit is forbidden.
- Resetting `pii_detection` is never a downgrade — `null` means "inherit the deployment's
  live global detector", the state of an app that never overrode the field.

**Console:** moving a control back to its "(global default)" option now clears that field.
Each of steps 2–5 lists exactly which stored values a save will clear, above its Save
button.

`pii_score_threshold` is worth a note: `{"reset": ["pii_score_threshold"]}` removes the
floor entirely, which is **not** the same as `0`. A `0` floor still runs
(`FilteredDetector` drops an entity only when `e.score < self._threshold`, and no Presidio
score is below `0.0`, so it passes everything); `null` means no per-app floor at all.

## `policy_mode` — the protection posture

**Start here.** This is the coarse switch; every knob below it is a refinement within
the `enforced` posture.

> **Console:** *Settings → step 3 Protection → policy mode.* Selecting `passthrough` raises
> an inline banner that **branches on whether this app names a detector**, because the
> answer differs:
> - it always leads with *"nothing is redacted, in either direction"* (both
>   data-handling axes resolve to `raw`);
> - for an app with no `pii_detection` of its own it adds that nothing is detected
>   either — recognizers and sensitivity rules do not run, and no entity can raise
>   residency;
> - for an app that **names** `regex` or `presidio` it says instead that **detection
>   still runs** — entities are detected, classified and traced, the app's custom
>   recognizers run, and a sensitivity rule can still *raise* residency. Redaction is the
>   only thing that stops.
>
> It then names what continues (routing, budgets, metering, the decision trace, Langfuse)
> and that **placement is untouched** — residency in step 2 still decides where compute
> may run. The *Detection & narrowing* sub-group below collapses to a one-line summary
> while `passthrough` is selected — because for the common case (no named detector)
> nothing is scanned — but it stays openable and editable, and naming a detector there is
> exactly how a `passthrough` app keeps detection with redaction off. Its stored values
> are **kept, not cleared** — the summary names what is being kept — and they apply again
> the moment the app returns to `enforced`.
> **API:** `PUT /admin/applications/{app_id}/policy`, field `policy_mode`.

RouteForge separates two things that are easy to confuse:

| Axis | Field | Question it answers |
|---|---|---|
| **Placement** | `residency` | *Where may compute run?* on-prem, private cloud, anywhere |
| **Protection** | `policy_mode` | *How much does the gate do to the data?* |

They are independent. `residency` says nothing about protection, and `policy_mode` says
nothing about placement — it never widens `allowed_providers`, never clears
`onprem_only`, and never touches `app/policy/context.py`. `onprem_only` + `passthrough`
("run only on my hardware, with PII detection/redaction and output verification
switched off") is a valid, honest configuration. Note `passthrough` does not touch
context compression: if Headroom is enabled deployment-wide, it can still transform
tool outputs/history for this app — disable compression too for byte-exact content.

| Value | Compiles to | Meaning |
|---|---|---|
| `enforced` (or unset/`null`) | `model_input: redact`, `client_output: redact` | Privacy-first. Input redaction before any model, egress redaction of the response, sensitivity escalation, custom recognizers, the capture ceiling. The hospital persona. |
| `passthrough` | `model_input: raw`, `client_output: raw` (and `pii_detection: off` **only if the app names no detector**) | RouteForge is a **router, meter and tracer only.** Nothing is redacted in either direction. Raw capture permitted into the app's own Langfuse project. |

> **`passthrough` is a preset over two axes, not a master switch.** It sets `model_input`
> and `client_output` to `raw` and — only when `pii_detection` is unset — resolves
> detection to `off`. An app that *names* a detector in `passthrough` gets it: entities are
> detected, classified and reported, and a declared cross-axis rule can raise residency;
> nothing is redacted, because both data-handling axes stay `raw`. That is a change from
> the pre-compiler behaviour and there is a
> [pre-roll audit](#pre-roll-audit-policy_mode-passthrough-rows-that-also-set-pii_detection)
> for rows in that shape.
>
> **What "untouched" does and does not cover.** `passthrough` says the **PII gate** does
> not alter the data. It says nothing about step 5: if Headroom is enabled deployment-wide
> it can still rewrite message text for token reduction, and its content-based bypasses
> (`high_risk`, `restricted_sensitivity`) are derived from *detected entities*, so for an
> app that detects nothing they never fire. An app that needs byte-exact content needs
> `content_integrity: "exact"` (or `compression_enabled: false`) **as well**.

Unset inherits the deployment-wide `policy.default_policy_mode` in
`config/serving.yaml` (env `SP_DEFAULT_POLICY_MODE`), so an install where no customer
wants PII checks sets it once rather than per app.

### Which customers want `passthrough`

The app's entire input is the customer's **own** content, and every field of it is
load-bearing output the app is contractually required to reproduce — engineering
drawings, order documents, contracts, medical forms the customer already owns. There is
no third party to protect, and redaction is not a safety feature there but a
correctness bug: a dimension label rewritten to `<PERSON_1>` destroys the identity of a
value while leaving the value itself intact, silently.

Reach for `passthrough` when there is nothing to protect **and** no enumerable set of
shapes to exempt. If only a handful of false positives are the problem, stay `enforced`
and use `pii_entity_denylist` / `pii_exempt_patterns` below — they keep every other
recognizer on.

### What you still get in `passthrough`

Everything that is not protection: model routing and tier selection, cost scoring and
the cheap-tier savings lever, budgets, rate limits, durable usage metering, the full
`DecisionRecord` per step, the decision stream, and Langfuse tracing. Turning protection
off does not turn RouteForge into a proxy — it is still the router and the meter.

### Guards

- **Deployment ceiling.** `policy.allow_app_passthrough` in `config/serving.yaml`
  (default `true`; env `SP_ALLOW_APP_PASSTHROUGH`). Set `false` and **no** app on the
  deployment may be `passthrough`, whatever its own policy says — the one setting a
  locked-down (e.g. hospital) install flips instead of relying on per-app discipline.
  A malformed `SP_ALLOW_APP_PASSTHROUGH` parses as `false`: the ceiling closes on a
  typo rather than opening.
- **Never silent.** `policy_mode` is folded into `AppPolicyView.version()`, stamped in
  every response's `policy` block, and emitted on the trace as `sp.policy_mode`. An
  unprotected app is never unprotected invisibly, and flipping the posture moves the
  `app_policy_version` stamp — so a customer's conformance probe detects the change
  instead of silently passing on a stale result.
- **Raw capture stays tenant-isolated.** `capture_io: "full"` still requires the app's
  own provisioned Langfuse project. `passthrough` satisfies the *posture* condition on
  `full`, never the own-project one: one customer's raw data must never land in
  another's traces or in the shared project.
- **`capture_io: "redacted"` needs a detector, not a posture.** A `passthrough` app that
  names `pii_detection: "regex"` or `"presidio"` **may** use `redacted` — telemetry builds
  its own redacted copy of the raw values (the first of the [two
  unlocks](#the-two-deliberate-unlocks)). What is still refused is `redacted` with
  `pii_detection` resolving to `off`, which is what a `passthrough` app that names no
  detector inherits: there is then nothing to build an honest redacted copy with
  (`CAPTURE_REDACTED_NEEDS_A_DETECTOR`). Use `full` (with the app's own project), `off`,
  or name a detector.
- **Boot lint.** An unrecognized `default_policy_mode` fails the boot with a named
  violation rather than resolving to something safe-but-silent.
- **Write-time validation.** An unrecognized per-app `policy_mode` value is a **422**
  (`bad policy_mode '<value>'`), never a silent fallback to `enforced` — the same
  guarantee `pii_detection` gives (`app/api/admin_routes.py:set_policy`).

### Turning protection back on later

`{"policy_mode": "enforced"}`. One field. The `app_policy_version` stamp changes on the
next response, which is how a client's conformance probe learns the posture moved
without anyone having to tell it.

## `pii_detection`

**Console:** *Settings → step 3 Protection → Detection & narrowing → pii detection.*
**API:** `PUT /admin/applications/{app_id}/policy`, body field `pii_detection`.
Values, from `app/policy/enums.py:PII_MODES`:

| Value | Meaning |
|---|---|
| `presidio` (or unset/`null`) | Inherit the deployment's live global detector (`serving.yaml policy.pii_detection`, normally `presidio`). Statistical NER plus Presidio's built-in recognizers. |
| `regex` | Use the lightweight built-in regex detector for this app only. **Exactly five patterns** (`app/policy/detectors.py:_PATTERNS`): `US_SSN`, `CREDIT_CARD`, `EMAIL_ADDRESS`, `PHONE_NUMBER`, `US_BANK_NUMBER`. Nothing else — no names, no addresses, no MRNs, no dates. |
| `off` | Run no built-in detector for this app. **The app's own custom recognizers still run** — see below. |

### Exactly what each value detects and redacts

The single most-asked question, and the one the guides used to answer three different ways:

| | built-in recognizers | the app's custom recognizers (privacy profile) | redacts model input? | redacts client output? | can produce `capture_io: redacted`? |
|---|---|---|---|---|---|
| `presidio` | yes, full Presidio | yes | when `model_input: redact` | when `client_output: redact` | yes |
| `regex` | the five patterns above, and only those | yes | when `model_input: redact` | when `client_output: redact` | yes — at regex fidelity |
| `off` | none | **yes** | nothing is found, so nothing is replaced | nothing is found, so nothing is replaced | no (`CAPTURE_REDACTED_NEEDS_A_DETECTOR`) |

Three consequences worth stating plainly:

- **`regex` really does sanitize** — that is why `regex` + `capture_io: "redacted"` is
  allowed. But it sanitizes only those five shapes. A bare name, an address, an MRN, a
  date, a passport number: all pass through untouched. `regex` is a *lower-fidelity*
  detector, not a partial Presidio.
- **`pii_detection: "off"` is not "guaranteed raw passthrough."** It switches off the
  *built-in* detector. If the application has a privacy profile with custom recognizers,
  those are layered on top (`EffectiveDetector`, `app/policy/effective.py`) and still run
  — so an app with an `MRN-\d{7}` recognizer still has its MRNs detected, classified and
  (under `model_input: redact`) replaced. It also still applies the app's
  `pii_entity_denylist` / `pii_score_threshold` / `pii_exempt_patterns` filtering, which
  is moot with nothing to filter but is not switched off.
- **The only configuration that is genuinely "nothing is scanned"** is `pii_detection:
  off` **together with** the no-protection posture — `model_input: raw` **and**
  `client_output: raw` (what `policy_mode: passthrough` resolves to). That combination
  gets a bare `NullDetector` with no recognizer layering at all: an app the operator has
  declared untouched must not have a leftover custom recognizer quietly rewriting its
  data. This is a deliberate behaviour difference from `pii_detection: "off"` on its own.

**When is a detector built at all?** Whenever *any* consumer needs one: `model_input:
redact`, or `client_output: redact`, or `capture_io: redacted`, or
`escalate_residency_on_detection` is true. Its *kind* then comes from `pii_detection`.
When no consumer needs one, nothing is scanned. This is why the axes are independent: an
app whose model sees raw text but whose client response must be redacted still gets a real
detector, which the old single-switch design could not express.

**Why an app would want this:** the gate redacts every detected entity into a
placeholder before any model sees the text. For a document-generation app that needs
the real values in its output (customer names, order numbers, revision lines), that
redaction is destructive. `pii_detection: off` (or a scoped `regex`) is the escape valve.

**Tool calls are scanned and redacted too.** Under `enforced`, `function.arguments` on
both a replayed assistant turn (ingress) and a model-generated tool call (egress) is
classified and redacted exactly like message content — an entity that appears only in
tool-call arguments still contributes to sensitivity/`onprem_only` escalation, and the
detector's redaction is applied to the arguments. Redaction keeps `arguments` valid JSON:
JSON arguments are redacted value by value (object keys are left alone) and re-serialized
only if something was redacted — arguments with no detected entity are forwarded
byte-for-byte; arguments that are not valid JSON are redacted as a plain string.
Inside tool-call arguments the placeholder is spelled in word characters only —
`REDACTED_US_SSN_1`, not the `<US_SSN_1>` used in message text — because a client executes
those arguments and `<NAME>` is a redirection in a shell. A general-purpose detector such
as `presidio` can match ordinary shell and code text (`-n1`, a file name); for a coding
agent, choose the detector for that app deliberately.
`passthrough` leaves tool call arguments untouched in both directions, same as message
content.

> **Tool arguments are machine-consumed — plan for false positives.** Under `enforced`,
> every value in `arguments` participates in classification the same way message content
> does, **numbers included**: a long numeric ID or Unix timestamp can match
> `US_BANK_NUMBER`/`PHONE_NUMBER`/`DATE_TIME`, and so can raise sensitivity or set
> `onprem_only` exactly as it would in a message. And a matched value is *replaced*: the
> client (or the model, on a replayed turn) receives a placeholder string such as
> `"<URL_1>"` or `"<DATE_TIME_1>"` where the real value was — a JSON number becomes that
> placeholder string — and a tool loop will execute with it. Typical offenders are URLs
> (`URL`), dates and timestamps (`DATE_TIME`), file paths or identifiers tagged `PERSON`,
> and long numbers. A tool-driven app that needs exact argument values should exempt
> those entity types with `pii_entity_denylist` (or specific value shapes with
> `pii_exempt_patterns`), or run in `policy_mode: passthrough`. `US_SSN` can never be
> exempted.

> **Prefer the narrow lever.** `off` is the blunt instrument — it blinds the gate to
> *everything*, a real SSN included. When the problem is a few false-positive entity
> *types* (a shop-order number mis-tagged `US_DRIVER_LICENSE`, a revision date mis-tagged
> `DATE_TIME`) or a few false-positive *value shapes*, reach for `pii_entity_denylist` /
> `pii_score_threshold` / `pii_exempt_patterns` (below) instead: they exempt exactly
> those, and keep every other recognizer on. Reach for `off` when the app's entire input
> is customer-owned content whose every field is load-bearing output — there is then
> nothing to protect and no enumerable set of shapes to exempt.

**Why it's safe:** detection can only ever **raise** residency, never lower it. The app's
own `residency` is the floor, and `_stricter(rule.residency, app.residency)` in
`app/policy/context.py` applies the declared cross-axis rule on top of it — a `max`, not
a replacement. So an `onprem_only` app with `pii_detection: off` still routes on-prem
only: turning detection off removes an *escalation* it might have earned, never the floor
it already has, and detection being off cannot lift it to cloud. What downgrading
detection genuinely costs is the tightening — an SSN that would have forced an
`any`-residency app on-prem no longer does. That is what `escalate_residency_on_detection`
is for, and why counterexample CE-3 mattered. Neither loss is silent: `detection: off` is
in the decision certificate and folded into `app_policy_version`.

That independence is why `onprem_only` apps **may** downgrade detection (with
`capture_io: "off"` — see the floors). An on-prem-only app is the *safest* place to run
the gate open: the model is inside the customer's boundary and no external party ever sees
the prompt. Refusing it there bought no protection and pushed operators toward
`residency: "any"` + an `allowed_providers` pin, which is strictly weaker — a mutable
allowlist in place of a hard residency floor, with `ctx.onprem_only` (the step-9 streaming
floor, the `capture_io=full` clamp) dropped along the way.

**The floors (all enforced at admin write-time, `app/api/admin_routes.py:set_policy`,
HTTP 422 on violation, keyed on the app's *effective* post-write residency/`capture_io` —
request body value if provided, else the app's stored policy, else its default):**

- **Deployment ceiling:** `policy.allow_app_pii_downgrade` in `config/serving.yaml`
  (default `true`; env override `SP_ALLOW_APP_PII_DOWNGRADE`). Set `false` to forbid
  *every* app on this deployment from downgrading detection at all — a locked-down
  (e.g. hospital) deployment sets this once instead of relying on per-app discipline.
- `pii_detection == "off"` is **rejected** when the app's effective `capture_io` is
  `"redacted"` (`CAPTURE_REDACTED_NEEDS_A_DETECTOR`). `redacted` telemetry is a promise
  about the content, and the only way to keep it is for the exporter to build a redacted
  copy of the raw values (`app/obs/export.py:_set_io`) — which needs a detector that
  actually ran. With none, there is no honest redacted copy to build. `capture_io="off"`
  is always safe with detection off, at **any** residency. `capture_io="full"` is
  allowed, but only under the guardrails below. `pii_detection == "regex"` is **not**
  rejected by this clamp: the `RegexDetector` really does redact, so telemetry's own copy
  is genuinely redacted — at regex quality (see below for exactly what regex catches),
  not raw. `allow_app_pii_downgrade` still gates `regex` the same as `off`; only the
  `redacted`-specific rejection is narrower.
  *This clamp no longer keys on the posture.* It used to fire for any `passthrough` app
  because the exporter reused whatever view the gate handed the model; telemetry now
  projects independently, so the rule is exactly "is there a detector", nothing more.
- An unrecognized value is a 422, never a silent fallback to `off`.

  **Net envelope:** with `pii_detection: "off"`, `capture_io: "redacted"` is refused at
  any residency (no detector to redact with). `"off"` is always legal. `"full"` into the
  app's **own** Langfuse project is legal off-prem; an `onprem_only` app additionally
  needs `model_input: raw` **and** `client_output: raw` (`policy_mode: "passthrough"`). (`pii_detection: "regex"` is not subject to this
  `redacted` restriction — see above.) No telemetry I/O is captured for `off` + `off`, so
  there is no egress path for the unsanitized prompt, and the runtime cannot widen it:
  `_set_io` returns early on `"off"`, and the fail-closed downgrade in
  `app/obs/export.py` only ever steps `full` down to `redacted`, never `off` up.

  *Amended by PR #34, and again by B31 (2026-11-11).* Raw capture needs a declared
  no-protection posture at every residency. For an `onprem_only` app that is
  `model_input: raw` **and** `client_output: raw` — exactly as before B31; detection off
  alone does not qualify (residency beats eval, and with detection off a privacy
  profile's custom recognizers can still redact the model input). For any other
  residency, the app's own `pii_detection: "off"` qualifies too. B31 only tightened: an
  `enforced` app with a detector running can no longer hold `full` anywhere. See the `capture_io` clamp
  under [`policy_mode`](#policy_mode--the-protection-posture) above. The own-project
  condition is never relaxed by anything.

### Operator-gated raw eval capture (`pii_detection=off` + `capture_io=full`)

An app may combine `pii_detection=off` with `capture_io=full`: raw, unredacted prompts
and completions are sent to Langfuse for eval purposes. This is a deliberate, narrow
exception to "telemetry is redacted on egress" (CLAUDE.md rule 2), approved by the
product owner — not a bug. Every one of these must hold, and each is enforced
independently:

- **The app must have declared a no-protection posture — at any residency.** For an
  **`onprem_only`** app that is `model_input: raw` **and** `client_output: raw` (what
  `policy_mode: "passthrough"` resolves to) — unchanged by B31; `pii_detection: "off"`
  alone does not qualify. For **any other residency** it is that, **or**
  `pii_detection: "off"` set by the app itself or by its `passthrough` preset (a
  detector that is off only because the *deployment* default is off is not the app's
  declaration). One predicate defines it:
  `app/policy/compile.py::has_no_protection_posture`; the refusal is
  `CAPTURE_FULL_NEEDS_NO_PROTECTION`, whose message names the condition for the app's
  residency. The compiled policy applies only the residency-independent half (a
  compiled protection value never depends on placement); the stricter `onprem_only`
  half is enforced when the policy is written, as it always was.
  *History: before PR #34, `full` was refused for `onprem_only` apps unconditionally —
  residency as a proxy for "maximum protection". PR #34 replaced the proxy with the
  posture for `onprem_only` apps only, which left an `enforced` non-`onprem_only` app
  free to hold `full` (B31). Since 2026-11-11 every residency needs a posture; B31 only
  tightened, so `onprem_only` keeps its stricter raw/raw rule.*
- **Rows saved before B31.** An app saved earlier with `capture_io: full` and no
  declared posture is **treated as `redacted` until its policy is re-saved.**
  `compile_policy` denies the axis to its protective end (`telemetry_io: redacted`,
  source `ceiling`) — every request still runs, the trace and the console's `display`
  carry a redacted copy, and raw I/O is never exported. The admin `GET` shows the stored
  `capture_io: "full"` beside `effective.telemetry_io: "redacted"`, and the console says
  so under the capture control. **A policy write to such an app is refused until
  `capture_io` is changed or a posture declared** — every write is judged on the
  post-write state, including one that only edits an unrelated field such as
  `max_rpm`.
- **Where the `onprem_only` half is checked, and where it is not.** The stricter
  `onprem_only` rule is enforced when a policy is written: by the policy `PUT`, and by
  `PATCH /admin/applications/{app_id}` when it changes `default_residency` (a policy with
  no residency of its own inherits that default, so moving it is judged like a policy
  write and refused with the same 422). The compiled policy itself never reads
  residency (a placement value may not change a protection value), so one path is
  *not* clamped: a per-request `sensitivity_rules` escalation that raises an off-prem
  `pii_detection: off` + `capture_io: full` app to `onprem_only` for that request still
  exports that request's raw I/O to the app's own project — the same as before B31.
- **Raw I/O only ever reaches the app's own provisioned Langfuse project**, never the
  shared/default project. `capture_io=full` is rejected (422) unless
  `load_app_langfuse(app)` resolves — the app must have its own project, either
  provisioned by RouteForge (B15(c), below) or attached manually via
  `PUT /admin/applications/{app_id}/langfuse` — in the console the credential fields sit in
  *Settings → step 4 Telemetry*, directly above `capture_io`, because they gate it (see
  `docs/guides/langfuse-per-app-projects.md`). See *Per-app Langfuse project provisioning*
  below for the opt-in automatic path.
  **The runtime backstop, in full** (`app/obs/export.py::resolve_capture_io`, the one
  place the decision is made, so the trace and the console's `display` block can never
  disagree): `full` with no own project steps down to `redacted`; `redacted` with no
  detector steps down to **`off`**, not to raw; an unrecognised value is `off`. Never raw
  content under a `redacted` label — that was counterexample CE-1, and it shipped once.
- **`allow_app_pii_downgrade` still gates it.** A deployment with the ceiling set
  `false` cannot reach this combination either, same as any other PII downgrade.
- **Still blocked:** `full` without a declared no-protection posture, at any residency —
  for `onprem_only`, anything short of raw/raw, `pii_detection: off` included
  (`CAPTURE_FULL_NEEDS_NO_PROTECTION`); `full` with no own Langfuse project
  (`CAPTURE_FULL_NEEDS_OWN_PROJECT`); `pii_detection` resolving to `off` +
  `capture_io=redacted` (`CAPTURE_REDACTED_NEEDS_A_DETECTOR` — `regex` and `presidio` +
  `redacted` are both allowed, in either posture); either deployment ceiling off
  (`PASSTHROUGH_FORBIDDEN` / `PII_DOWNGRADE_FORBIDDEN`). Each is a distinct 422 with a
  message naming which guardrail fired, and the console prints that message verbatim.
  **`passthrough` + `capture_io=redacted` is no longer on this list** when the app names a
  detector — see [the two unlocks](#the-two-deliberate-unlocks).

**What `full` stores.** The whole exchange, not just the last message. When a request
has more than one message or offers `tools`, the trace Input is JSON —
`{"messages": [...], "tools": [...], "tool_choice": ...}` — with every message's role,
content, `tool_calls` and `tool_call_id` intact, so an agentic client's earlier turns and
tool results are all there. When the model calls tools, the trace Output is the
assistant message as JSON with its `tool_calls` (a tool-call turn has no text, so it
used to be blank). A single plain message and a plain text answer stay plain text.
`redacted` and `off` are unchanged: raw tool arguments never leave for them.

> **"My customer is on-prem, has no PII, and wants raw capture in Langfuse — do I have
> to flip residency?"** **No — and you shouldn't.** Since PR #34 the answer is
> `policy_mode: "passthrough"` while `residency` stays `onprem_only`. That keeps the
> hard residency floor (cloud is filtered out of the candidate pool by construction,
> rule 3) *and* gives the app raw capture into its own Langfuse project. Flipping
> residency to `any` + an `allowed_providers` pin — the workaround this page used to
> recommend, see [`faq.md`](../guides/faq.md#legacy-config-raw-capture-via-a-residency-flip--an-allowed_providers-pin)
> — is strictly weaker: it trades a floor cloud cannot survive for a mutable allowlist,
> and drops `ctx.onprem_only`, which is what the step-9 streaming floor keys on.
>
> **This applies to raw *telemetry* only.** If the app just needs unredacted prompts to
> reach the model — the gate is mangling part numbers, field names, or engineering
> labels — you do not need `full` at all. Keep `onprem_only`, and either narrow the gate
> (`pii_entity_denylist` / `pii_exempt_patterns`, below) or set `pii_detection: "off"`
> with `capture_io: "off"`.

## `pii_entity_denylist` and `pii_score_threshold`

**Console:** *Settings → step 3 Protection → Detection & narrowing → **exempt types** (a
chip per Presidio built-in; `US_SSN` renders as `US_SSN (locked)`, is not clickable and
cannot be selected) and **min confidence** (the threshold box).*
**API:** the same `PUT /admin/applications/{app_id}/policy` endpoint.

These narrow the gate **without disabling it** — the surgical alternative to
`pii_detection: off`.

> **On the name.** `pii_entity_denylist` reads as "types that are denied" and means the
> opposite: types the gate **exempts** from redaction. `pii_exempt_entity_types` would be
> the honest name, and it is not being renamed — the field is live API surface on
> deployed installs and in operator scripts, and a rename with a deprecated alias is a
> separate change with its own compatibility cost. Read it as *"the denylist of entity
> types the redactor may not touch."*

| Field | Type | Meaning |
|---|---|---|
| `pii_entity_denylist` | list of entity-type strings, or `null` | Entity **types** the gate still detects but does **not** redact for this app. Names must be Presidio built-ins (`app/policy/recognizers.py:PRESIDIO_BUILTINS`), e.g. `US_DRIVER_LICENSE`, `DATE_TIME`, `LOCATION`. `null`/`[]` = redact everything detected. |
| `pii_score_threshold` | float in `[0.0, 1.0]`, or `null` | Detected entities scoring **below** this Presidio confidence are treated as non-matches. Culls low-confidence recognizers wholesale (many false positives score ~0.6). `null` = no floor. Only affects *scored* matches — regex/custom-recognizer hits (no score) are never dropped by it. |

Implemented as `FilteredDetector` (`app/policy/effective.py`), which wraps the app's base
detector and drops the denylisted / sub-threshold entities **before** redaction and
classification. So a value the app exempted reaches the model verbatim, and — because it
was never treated as an entity — never contributes to sensitivity/residency either.

**Why this is the preferred lever:**

- **Surgical, not wholesale.** The app keeps `PERSON`, `EMAIL_ADDRESS`, `US_SSN`, etc.
  and only stops mangling the two or three types that were false positives on its data.
- **No clamp of its own, at any residency or posture.** A denylist or a threshold is
  accepted while residency stays `onprem_only` and the app stays in the `enforced`
  posture — the strongest configuration available. An `onprem_only` app is precisely the
  case where in-boundary redaction of a *benign* identifier buys nothing (there is no
  third party to protect it from), so exempting a false-positive type there is safe.
  Unlike `pii_detection: off/regex`, these levers are not a downgrade of the detector
  and are not subject to the `allow_app_pii_downgrade` ceiling or the `capture_io`
  pairing rules — the gate keeps running on everything else, so nothing about the
  sanitized-prompt seam changes.

**The one hard limit — `US_SSN` can never be suppressed.** It is in
`FilteredDetector.PROTECTED_ENTITIES`: naming it in `pii_entity_denylist` is a 422, and no
`pii_score_threshold` can drop it (its backstop scores `1.0`). This preserves CLAUDE.md
rules 3/8 (`onprem_only` is absolute; an SSN can never slip the gate to cloud) regardless
of how an app is tuned. Unknown entity names and out-of-range thresholds are also 422s.

**Recommended recipe** for an app that carries structured business identifiers and must
stay on-prem (no `pii_detection` change needed):

```json
PUT /admin/applications/{app_id}/policy
{ "residency": "onprem_only",
  "pii_entity_denylist": ["US_DRIVER_LICENSE", "DATE_TIME"] }
```

## `pii_exempt_patterns`

**Console:** *Settings → step 3 Protection → Detection & narrowing → **exempt values**.* Add
one regex per row; each row validates as you type (length, then compilability) and a
browser-only tester lets you paste candidate values and see, line by line, which would
be exempted. Nothing typed into that tester is sent anywhere.
**API:** the same `PUT /admin/applications/{app_id}/policy` endpoint, field
`pii_exempt_patterns` (list of regex strings, or `null`).

The **type-independent** complement to `pii_entity_denylist`. A denylist exempts an
entity *type*; this exempts a *value shape*, whatever type Presidio happened to give it.
Reach for it when the same value keeps getting redacted under a different label from one
request to the next — a shop-order code that lands as `US_DRIVER_LICENSE` in one prompt
and `DATE_TIME` in the next — so no list of types ever quite catches it.

`FilteredDetector` compiles each pattern and drops a detected entity when any pattern
**`fullmatch`es the entity's value** (`app/policy/effective.py`). Two things follow from
`fullmatch` that catch people out:

- The pattern must match the **whole** value, not a substring. `\d{4}` does not exempt
  `12 3456 789A`; write the pattern for the entire shape.
- It is matched against the *detected value*, not against the prompt. The console's
  tester takes one candidate value per line for exactly this reason, and approximates
  Python's `fullmatch` with `^(?:…)$`.

Limits, enforced at write time with a 422 each: at most **25** patterns, each at most
**200** characters (a ReDoS/DoS guard on operator-supplied regex), and every pattern
must compile under Python's `re`. JS and Python regex dialects are not identical, so the
console's inline check is an early warning, not the authority.

**`US_SSN` is exempt from being exempted.** The pattern check skips
`PROTECTED_ENTITIES` entirely, so no regex — however SSN-shaped — can un-redact one.
Same guarantee as the denylist and the threshold, enforced at the same seam.

## `tool_args_min_score` — the tool-argument bar

**API:** `PUT /admin/applications/{app_id}/policy` with `{"tool_args_min_score": 0.5}`.
**Deployment default:** `config/serving.yaml` → `policy.tool_args_min_score` (`0.5`).

Tool-call `function.arguments` are not prose: they are a **command channel the client
executes** — a shell command, a file path, a SQL query. A weak, context-free pattern
match rewritten there breaks the command. B69 is the case that made this a setting:
Presidio's `US_DRIVER_LICENSE` recognizer scores any letter followed by digits at `0.3`,
so `xargs -0 -n1` came back as `xargs -0 -REDACTED_US_DRIVER_LICENSE_1` and the client ran
it. `n20` (`tail -n20`) and `c1500` (`head -c1500`) match the same way.

So inside tool-call arguments — and only there — a span of a **listed type** is rewritten
only if its detector score is **at least** the bar; below the bar it passes through byte
for byte. **Only the listed types are subject to the bar. Every other type is always
redacted in tool arguments, whatever its score**, with the inert `REDACTED_TYPE_N`
placeholder — exactly as before B69. That restriction matters: Presidio scores real PII
low too (`PHONE_NUMBER` `0.4` with no context word; `US_BANK_NUMBER` and `US_PASSPORT`
reach only `0.4` even with one), so a bar over every type would pass those raw.

The list is **deployment-level only** — `config/serving.yaml` → `policy.tool_args_bar_types`,
default `[US_DRIVER_LICENSE, PERSON, LOCATION, NRP, DATE_TIME, URL]`, the types seen
misfiring on shell text in B69. There is no per-app list. Each entry must be a non-empty
string (`TOOL_ARGS_BAR_TYPES_INVALID`), and naming `US_SSN` is a named boot failure
(`TOOL_ARGS_BAR_TYPE_PROTECTED`). A listed span whose score clears the bar (a `PERSON` at
`0.85`) is redacted as usual.

| | |
|---|---|
| **Values** | a number from `0.0` to `1.0`, or `null` (inherit the deployment default). Either direction is allowed: `0.0` rewrites every detected span (the pre-B69 behaviour); `0.9` lets nearly every span of a listed type through (unlisted types are still always redacted). Out of range is a 422 at write time, and a named boot failure (`TOOL_ARGS_MIN_SCORE_OUT_OF_RANGE`) in `serving.yaml`. |
| **Effective bar** | `max(pii_score_threshold or 0, tool_args_min_score)`. The app's `pii_score_threshold` already drops every scored match below it everywhere, so the bar the certificate reports is the one that actually applied (its source then reads `pii_score_threshold`). |
| **Overlaps** | a below-bar span that overlaps a span being redacted is redacted with it — never left half-raw next to the placeholder. |
| **Both directions** | ingress (an assistant turn's replayed `tool_calls` the client sends back) and egress (the model's own `tool_calls`, under `client_output: redact`) use the same helper and the same bar. |
| **Never exempts** | `US_SSN`, whatever its score (the same absolute guarantee `pii_entity_denylist` / `pii_score_threshold` / `pii_exempt_patterns` can never lift — CLAUDE.md rules 3/8; the SSN backstop scores `1.0` anyway); every **unscored** match, which is every `pii_detection: regex` match, so the bar never drops a regex hit; and every **custom-recognizer** match, whose pattern and score the operator declared. |
| **Does not change** | detection. Every detected type — skipped ones included — still sets sensitivity, still fires a `sensitivity_rules` entry (and so still escalates residency), and still appears in `detected_entity_types` on the response, the trace and the outcome row. Message text (`content`) is redacted exactly as before, whatever the score. |
| **Never silent** | every response's `policy` block and trace carry `tool_args_min_score` (the effective value), `tool_args_bar_types` (the listed types), `tool_arg_redactions` (spans rewritten), `tool_arg_skipped` (spans that passed through below the bar) and `tool_arg_skipped_types` (their entity **types**, never values); the outcome row records the last three ([routing-outcomes](routing-outcomes.md)). Ingress and egress are summed. |
| **Version** | a set value is folded into `app_policy_version`; `null` leaves the hash exactly as it was before this field existed. |

To go back to the deployment default send `{"reset": ["tool_args_min_score"]}`.

A deployed database needs the column before this field can be set — see
[Manual DB migration](#manual-db-migration-for-already-deployed-databases).

## `risk_min_score` — the risk-floor bar

**API:** `PUT /admin/applications/{app_id}/policy` with `{"risk_min_score": 0.5}`.
**Console:** Applications → *app* → Policy → *Risk-floor bar*.
**Deployment ceiling:** `config/serving.yaml` → `policy.max_risk_min_score` (`0.0` —
the axis is **off** until the operator raises it).

Presidio tags code identifiers, dates, paths and URLs as `PERSON`, `LOCATION`,
`DATE_TIME`, `US_DRIVER_LICENSE`, `NRP` and `URL` at low scores. `PERSON` /
`LOCATION` / `DATE_TIME` match the `confidential` sensitivity rule, whose `risk_class`
is `medium`, and the `medium` risk floor sends the request to the `mid` tier — so a
coding assistant's ordinary traffic never reaches the cheap tier (B122). This axis lets
an app opt out of **that one effect**.

When the app's `risk_min_score` is above `0.0`, the gate looks at every detected span
of a type in the deployment's `tool_args_bar_types` list (the same list the
[tool-argument bar](#tool_args_min_score--the-tool-argument-bar) uses — never `US_SSN`).
If **every** span of a type scores below the bar, that type is left out when the gate
picks the sensitivity rule that sets the **risk floor**. A type with even one span at or
above the bar counts as usual.

| | |
|---|---|
| **Values** | a number from `0.0` to the ceiling, or `null` (= `0.0`, ignore nothing). Outside `[0, 1]` is a 422 (`risk_min_score … out of range`); a stored value that cannot be parsed denies to `0.0` (`RISK_MIN_SCORE_INVALID`) and its source reads `rejected`. |
| **Ceiling** | `serving.yaml` `policy.max_risk_min_score`, default `0.0`. An app value **above** it is refused with a 422 that names the ceiling (`RISK_MIN_SCORE_ABOVE_CEILING`) — never silently clamped at write time. A row stored before the ceiling was lowered runs at the ceiling, and the ceiling is then folded into its `app_policy_version`. A ceiling outside `[0, 1]` is a named boot failure (`MAX_RISK_MIN_SCORE_OUT_OF_RANGE`) and denies to `0.0`. |
| **Changes** | only the risk class the router's **risk floor** reads (`floor_risk_class`), and only **`medium` → `low`**. Lower-only: it can never raise a floor. |
| **Never lowers `high`** | if the full set of detections matches a rule with `risk_class: high`, the axis does nothing — even when that rule names noisy types. An operator who declares `PERSON` + `DATE_TIME` high-risk (PHI, the hospital persona) keeps the high floor and its `require_verification` exactly as configured (CLAUDE.md rule 8). The cost: a code app whose own rules put noisy types at `high` gets no saving from this axis. |
| **Does not change** | placement — residency, `onprem_only`, the `sensitivity_rules` escalation and `allowed_providers` still see every detection (CLAUDE.md rules 2a/3). Detection and redaction — the spans are still redacted for the model, the client and telemetry. The request's `sensitivity` label, `require_verification` and `risk_class` (which the compression and memory bypasses read). |
| **Never exempts** | `US_SSN` (cannot be in the list, and the bar never exempts it); every **unscored** match (all `pii_detection: regex` matches); every **custom-recognizer** match; any type inherited from the trajectory envelope (it has no score in this request). |
| **Never silent** | when the axis is above `0.0`, every response's `policy` block carries `risk_min_score`, `risk_class` (what every detection implies), `floor_risk_class` (what the floor used) and `risk_ignored_entities` (`{TYPE: span count}` — types and counts, never values); the trace carries `sp.risk_min_score`, `sp.risk_class`, `sp.floor_risk_class` and `sp.risk_ignored_entities` (`"PERSON:2,URL:1"`). With the axis unset the policy block is byte-for-byte what it was. |
| **Version** | a set value is folded into `app_policy_version`; `null` leaves the hash exactly as it was before this field existed. |

To clear it send `{"reset": ["risk_min_score"]}`.

**Not reproduced by the policy simulator.** The outcome row stores entity types, not
detector scores, so `scripts/policy_simulate.py` cannot tell which spans this axis
ignored; it replays the risk floor from every recorded type (B150 tracks the fix).

A deployed database needs the column before this field can be set — see
[Manual DB migration](#manual-db-migration-for-already-deployed-databases).

## `model_input` and `client_output`

**API only** (no console control yet): the same
`PUT /admin/applications/{app_id}/policy` endpoint, fields `model_input` and
`client_output` (each `raw` | `redact` | `null` to inherit). The console's request
drill-down shows the resolved values per request.

The two data-handling axes `policy_mode` presets. Set either explicitly and it wins over
the preset; leave both `null` and the preset decides. They are independent of each other
and of `residency`.

- `model_input: "redact"` — the backend receives the redacted view. `raw` — the backend
  receives the original text. This is the axis that decides whether a trusted, in-boundary
  model can do its job on real values.
- `client_output: "redact"` — egress redaction runs over the completion **and** over
  model-generated `tool_calls.function.arguments`, with the app's detector
  (`app/output/verify.py::egress_detector` is the one place that choice is made, so
  `verify()`, the tool-call redactor and the streaming hold-back redactor cannot drift).
  `raw` — no egress redaction. The `UNVERIFIABLE` leakage check and `require_verification`
  fail-closed behaviour are **identical on both sides of the axis**: a failed verification
  returns nothing, whatever `client_output` says. Redaction is the only thing `raw`
  switches off.

**Both `raw` values are gated by `allow_app_passthrough`, independently.** Each is a
declared no-protection posture in its own right.

Under `client_output: "raw"` the response's `detected_entities` on the egress side is
always empty — not because nothing was there, but because nothing looked. The trace says
so rather than implying a clean verification.

## `content_guard` -- block disallowed requests and prompt injection

`content_guard` is a protection axis (rule 2a): it decides whether a request is **refused**
before any model sees it. It never reads or changes placement, and `policy_mode` presets
do not set it (`passthrough` leaves the guard as configured). Full behaviour, the
classifier protocols and worked configs are in [`content-guard.md`](content-guard.md); this
section is the field reference.

```jsonc
"content_guard": {
  "mode": "off" | "monitor" | "enforce",
  "scan": "all" | "new_turn",              // default "all"
  "on_oversize": "block" | "allow",        // default "block"
  "deterministic": {"rules": [
    {"id": "no-merger", "kind": "keyword" | "regex", "value": "...", "category": "confidential_topic"}
  ]},
  "classifier": {"model": "<role=guard slug>", "block_categories": ["S1"], "min_score": 0.5},
  "judge": {"model": "<role=chat slug>", "policy": "plain English", "categories": ["slug", ...]},
  "check_output": false,                   // default false; also check the model's answer
  "preset": "<name>",                      // B131: build on a deployment preset
  "category_actions": {"violence": "enforce", "profanity": "monitor"}  // B133
}
```

- **Absent or `null` is `off`**, unless the deployment sets a ceiling
  (`content_guard_required`). In that case the app runs `content_guard_default_preset`.
  `mode: off` runs nothing whatever else is set.
- **`preset`** (B131) names a deployment preset (`serving.yaml`
  `policy.content_guard_presets`). The app's own keys override the preset's keys whole, and
  `mode` may be omitted to take the preset's. An unknown name is a 422
  `CONTENT_GUARD_PRESET_UNKNOWN`. A preset removed later fails the app closed: every
  request is a 503.
- **Ceiling** (B131). A write whose own `mode` or `category_actions` value is below
  `content_guard_required` is a 422 `CONTENT_GUARD_BELOW_CEILING`. A stored row is raised
  instead.
- **`category_actions`** (B133) maps a category to `monitor` or `enforce`. A category the
  map does not name uses `mode`, and the strictest flagged category wins. Errors, partial
  failures, oversize input (without an explicit `oversize` entry), and unknown or missing
  categories are never relaxed: they take `enforce` whenever the guard has any enforce
  obligation. Bad values are refused with `bad_category_action`. See
  [`content-guard.md`](content-guard.md#deployment-ceiling-shared-presets-per-category-actions-v2).
- `monitor` and `enforce` need at least one layer. `classifier.model` must name an
  onboarded `role=guard` model; `judge.model` a `role=chat` model (onboarded or YAML pool)
  that is allowed for this app (`allowed_app_ids`).
- **`scan` defaults to `all`.** `new_turn` is opt-in and trusts client-supplied history (a
  client can fabricate an `assistant` turn to push content out of scope); deterministic
  rules scan every message regardless.
- **`on_oversize` defaults to `block`.** Model-layer chunks are
  `content_guard_max_scan_chars` long, overlap by 512 chars and are capped at
  `content_guard_max_chunks`; `allow` sets `partial` on the record.
- Limits: at most 50 rules; rule `value` at most 200 chars; `id`/`category` slugs
  `^[a-z0-9_-]{1,64}$`; judge `policy` at most 4000 chars; judge `categories` at most 32;
  `block_categories` at most 64; `min_score` in `0..1` (default 0.5). `keyword` is a
  case-insensitive literal; a `regex` is compiled and ReDoS-screened at write time.
- **`check_output`** (bool, default `false`) also judges the model's **answer** in step 9.
  Needs at least one layer that can judge an answer: a rule, or a classifier whose
  protocol is `llama_guard`, `nemoguard_content_safety` or `granite_guardian` (the judge
  and the prompt-only protocols do not run on answers). A block is a 200 with empty
  `content` and `finish_reason: "content_filter"`; an error in `enforce` is a 503. It floors
  streaming to `verified_then_stream` and bypasses the semantic cache. A non-boolean value is
  `bad_shape`; opting in with no answer-capable layer is `no_output_layers`. See
  [`content-guard.md`](content-guard.md#checking-the-answer).
- **Placement:** classifier and judge calls obey the request's placement (`onprem_only`,
  including mid-request escalation, `allowed_providers`, data-handling declarations, the
  endpoint's `allowed_app_ids`); scope, pin, exclusions and breakers are not consulted. A
  guard model that is not permitted is an error, which `enforce` turns into a 503.
- **Cost** is metered (request cost, `guard_cost_usd`, the daily budget), including for
  blocked requests, and excluded from the savings math.

**Writes.** The PUT **replaces the whole `content_guard` object** (it is not merged per
key). `null` does not clear it; use `"reset": ["content_guard"]`. An invalid config is a
422 `CONTENT_GUARD_INVALID: <reason>` where the reason is a code, never the offending value:
`bad_mode`, `bad_shape`, `bad_slug`, `bad_regex`, `regex_too_slow`, `no_layers`,
`no_output_layers`,
`too_many_rules`, `rule_value_too_long`, `duplicate_rule_id`, `policy_too_long`,
`too_many_categories`, `bad_min_score`, `bad_category_action`, `bad_preset`, `reserved_category` (judge `categories` may not declare `policy` or `unknown`), `unknown_classifier_model`,
`classifier_not_guard_role`, `unknown_judge_model`, `judge_not_chat_role`,
`judge_not_allowed_for_app`. A guard whose model is currently unusable under the app's
placement saves with a **warning**, not an error. A stored value that no longer parses
(corruption, downgrade) compiles to `enforce` with no usable layer: every request is a 503,
never an unguarded pass.

**Evidence.** The response certificate and the trace carry `content_guard_mode` (the
*compiled* mode that ran), `content_guard_verdict` (`allow | block | error | skipped`),
`content_guard_layers` and `content_guard_would_block`, plus `content_guard_output_verdict`
(`allow | block | error | skipped`) and `content_guard_output_would_block` for the answer
check (`skipped` / `false` unless `check_output` ran). When a guard is configured or a
ceiling applies, they also carry `content_guard_source`, `content_guard_preset` and
`content_guard_required`. The ceiling (when not `off`) and the preset in use are folded into
`app_policy_version` too. The non-null config is folded into
`app_policy_version`, so a guarded app's version moves when the guard changes; an unguarded
app's version is unchanged from before the feature.

**Migration.** `app_policies.content_guard` is a new nullable JSON column, and
`scripts/migrate_app_policies.py` adds it (plus `onboarded_models.role` /
`guard_protocol`, `usage_records.guard_cost_usd`, and widens `routing_outcomes.status` to
32 characters). Run the script on an already-deployed database before using the guard. See
the [CHANGELOG](../../CHANGELOG.md) upgrade note.

## `content_integrity`

**API only** (no console control yet): field `content_integrity`
(`transformations_allowed` | `exact` | `null`).

`exact` disables **all** lossy compression for this application: Headroom never runs, so
message text, tool outputs and history reach the model byte-for-byte as the app sent them
(modulo whatever the data-handling axes do, which is a separate question). Recorded on
the trace as `sp.content_integrity_mode`.

This is a **data** control, not a privacy control. It never changes placement and it never
changes what is detected or redacted. It exists because the policy gate and the compressor
are different subsystems with different reasons for rewriting text, and turning protection
off says nothing about the second one — the trap that has cost the most time on this
product. An app whose input is a column-aligned table needs `content_integrity: "exact"`
(or `compression_enabled: false`), not `policy_mode: "passthrough"`.

## `escalate_residency_on_detection`

**API only** (no console control yet): field `escalate_residency_on_detection`
(boolean, `null` = `true`).

Whether a declared `config/policy.yaml` `sensitivity_rules` entry may **raise** this app's
residency when an entity is detected. This is the one and only cross-axis path in the
product, and this field is its switch.

- It is **raise-only**. A rule can tighten placement (`any` → `onprem_only`); it can never
  loosen it below the app's own configured floor, in either setting of this field.
- `false` prevents the *placement* tightening only. The rule still applies
  `require_verification` and the sensitivity label.
- Every rule that fires is named in `sp.cross_axis_rules_fired`, and a rule that actually
  *moved* placement is additionally named in `sp.placement_sources`. A rule that fired
  without moving placement appears only in the first — `placement_sources` never claims an
  influence that did not happen.
- It is structurally inert for an app with no detector: `pii_detection` resolving to `off`
  means nothing is observed, so nothing can escalate. Not a bug — the axes are
  independent, and this switch governs whether a rule *may* move placement, not whether
  scanning happens.

## `trajectory_mode` — carrying a restriction along a conversation

An agent's task is a sequence of model calls, and RouteForge handles each call as its own
request. By default a placement raised by a detected entity therefore holds for that
request only: if the client later sends a summary that no longer contains the identifier,
that request is routed as if nothing sensitive had happened.

`trajectory_mode` makes the restriction follow the conversation. RouteForge remembers, per
trajectory, the entity **types** it has seen, and on each later call adds them to what it
detects before matching the sensitivity rules. Whatever the matched rule sets — placement,
sensitivity, risk class, verification — is inherited.

| value | behaviour |
|---|---|
| `off` (default, `null`) | No envelope. Each request stands alone, as before. |
| `header` | Calls that send the same `x-routeforge-trajectory` header share an envelope. A call with no header, or an invalid one, has none. |
| `sticky` | Every call inherits what **any** of the application's live envelopes has seen, whatever header it sends. |

- **The header** is 1–128 characters of `A–Z a–z 0–9 . _ : -`. It is stored only as a hash
  scoped to the application; two applications using the same id never share an envelope.
- **`header` trusts the client.** A client that sends a new id, or none, starts clean. Use
  it when the client is yours. **`sticky` does not trust the client**: once restricted data
  is seen, all of the application's traffic is restricted until the envelope expires.
  Harmless requests then go on-prem too; that is the price of failing closed.
- **It only tightens.** Nothing lowers an envelope except expiry: an entity type stops
  counting one lifetime (`SP_TRAJECTORY_TTL_HOURS`, default 24) after it was last
  **detected** in a request of the trajectory. A call that merely inherits a type does not
  renew it. Expiry is a loosening, so choose the lifetime deliberately.
- **Safe under concurrency.** The envelope is a set of append-only observations that are
  unioned on read, so simultaneous calls of one trajectory cannot overwrite each other.
  Expired observations are deleted hourly, one hour (`SP_TRAJECTORY_PRUNE_GRACE_HOURS`,
  at least 5 minutes) after they expire; a deleted row had already stopped counting
  ([routing outcomes §12.4](routing-outcomes.md#124-pruning-expired-envelopes)).
- **Placement and the rule's own signals only.** No protection axis changes. Redaction is
  unaffected: it works on the text of the current request.
- **Never silent.** The response's `policy` block carries `trajectory_mode` and
  `inherited_entity_types`; the outcome row carries the hashed id and the inherited types;
  `detected_entity_types` on both includes the inherited types, which is what replay reads.
- **Fail closed.** If the envelope cannot be read or written, the request is rejected.
  An unparseable stored value resolves to `sticky`.
- It respects `escalate_residency_on_detection`: an application that has turned placement
  escalation off inherits the rule's other signals but not a placement change.
- Sub-agents are covered only if they send the parent's id. There is no parent/child
  linkage, and no operation that lowers an envelope before it expires.

Only type names and a hash are stored (table `trajectory_envelopes`, in the deployment's
own database). No request text is kept.

Per-trajectory cost, calls, model switches and re-sent tokens are reported by
`GET /admin/applications/{app_id}/trajectories` and the console's **Trajectories** tab
([routing outcomes §12](routing-outcomes.md#12-trajectory-reports-b72-step-4)).

## `governance_narrowings` — letting a client narrow one call (B95)

A calling application's own governance controller (an agent harness, typically) sometimes
needs one call to run under tighter rules than the app's policy, for example "this step must
stay on-prem" or "no cached answer". `governance_narrowings` lets the app's clients ask for
that per call with the `x-routeforge-governance` header. The header can only **narrow**: a
client that lies can only restrict itself.

| value | behaviour |
|---|---|
| `null` (default) | Not opted in. A request that carries the header is refused `422 governance_hint_not_permitted`. A request without it is unchanged. |
| `[]` | The header is accepted and its `state` label is recorded. Any narrowing is refused `422`. |
| a subset of `placement`, `max_tier`, `require_verification`, `no_cache` | Those narrowings may be requested. Any other is refused `422`, never dropped. |

The admin API refuses an unknown name or a duplicate. Clear the field with `reset` to opt
the app out. A set value is folded into `app_policy_version`.

**The header** (full grammar in [`api-reference.md`](./api-reference.md#governance-hint)):

```
x-routeforge-governance: state=M, placement=onprem_only, max_tier=mid, require_verification, no_cache
```

| narrowing | effect | how it is enforced |
|---|---|---|
| `placement=onprem_only` | the call runs on-prem or is rejected | It raises residency in the context at step 3 with the same raise-only operator the sensitivity rules use. Cloud is filtered out of the candidate pool before scoring, so it is unreachable on failover, the breaker path, streaming and the semantic-cache re-check alike. Named `governance:placement` in `placement_sources` (when it moved placement) and in `cross_axis_rules_fired`. |
| `max_tier=cheap\|mid\|frontier` | no candidate above that tier | A feasible-set stage (`governance_max_tier`). It **never lowers the risk floor.** If the request's floor (risk class or escalation, clamped by residency as usual) is above the cap, the call is rejected `422 no_eligible_model` with a conflicting core naming `governance_max_tier` and `risk_floor`. It is never served below the floor and never lifted past the cap. A confidence escalation above the cap is skipped and the served answer kept. |
| `require_verification` | step 9 verifies the complete answer | It sets `require_verification`, so a streaming app is floored to `verified_then_stream`. |
| `no_cache` | the semantic cache is skipped, both lookup and store | bypass reason `governance_no_cache` |

- **A declared cross-axis input.** The hint is a **second declared, raise-only cross-axis
  input**, beside `sensitivity_rules`: it may only tighten placement, never a protection
  axis, and when it requests placement it is named in `cross_axis_rules_fired` as
  `governance:placement` (and in `placement_sources` when it moved placement).
- **No protection axis moves.** `model_input`, `client_output`, `capture_io`,
  `pii_detection`, `content_integrity`, `stream_mode` and `tool_args_min_score` are compiled
  exactly as without the header. A property test checks this over every combination of the
  vocabulary.
- **The semantic cache.** A cached answer is served to a narrowed call only if the endpoint
  that produced it is in the call's own eligible set. A cloud-produced answer is never served
  to an `onprem_only` call, and a frontier answer is never served under `max_tier=mid`. An
  answer produced on-prem may be served. Send `no_cache` to avoid sharing altogether.
- **Never silent.** The response's `policy` block, the trace and `routing_outcomes` carry
  `governance_state` and `governance_narrowing` (what was requested). The response and the
  trace also carry `request_policy_version`, which is the app's version with the hint folded
  in. `app_policy_version` is unchanged, because it is per-app. A request without the header
  carries none of these keys.
- **RouteForge records the state, it does not verify it.** It is a label for the
  controller's own state, such as `M` or `regulated`: 1–64 characters, starting with a
  letter, using `A–Z a–z 0–9 . _ : -`, with at most 4 digits in total (so no SSN, phone
  or card number fits). It is redacted once, in the gate, with the request's own detector (the app's custom recognizers included) and cut to 64 characters; the response, the outcome row, the trace and `request_policy_version` carry that one value. When no detector runs for the app (detection off and nothing needs one) it is recorded as the grammar admits it -- client metadata, not scanned. **Do not put personal data in it.**
- There is no "hold" narrowing. A task the harness has stopped simply does not call.

See [`docs/architecture/governance-interface.md`](../architecture/governance-interface.md)
for the full contract offered to an external controller.

## Scoped tokens and service credentials

An app token or a service credential can be limited to one workload and to a set of model
aliases (B143, 0.48.0). Both fields are optional; without them a token or credential
behaves as before. The limits are fixed when the credential is created and are checked on
every `/v1` request, including one served from the auth cache.

Create a scoped service credential (admin):

```
POST /admin/applications/{app_id}/service-credentials
{"name": "memory-writer", "workload": "memory", "allowed_aliases": ["memory-small"]}
```

Mint a token (admin, or a service credential for that application):

```
POST /admin/applications/{app_id}/tokens
{"name": "memory-1", "workload": "memory", "allowed_aliases": ["memory-small"]}
```

- `workload` is a workload tag (same rules as `x-routeforge-workload`). `allowed_aliases`
  holds 1 to 32 distinct names; each must be a current key of the
  application's `model_aliases`.
- A token minted by a **scoped service credential** inherits the credential's `workload`
  and `allowed_aliases` when the body omits them. It may narrow the alias list to a subset
  but never widen: a different workload, or aliases outside the credential's list, is
  `403 scope_widening`.
- A token with a `workload` stamps it on every request with `workload_source: token`. A
  client that sends a different tag in `x-routeforge-workload` or `metadata`, or an invalid
  one, is refused.
- A token with `allowed_aliases` may request only those names. `GET /v1/models` lists only
  those aliases (no raw model slugs). The alias must also still be **live** in the
  application's `model_aliases`: an alias removed after the token was minted is refused
  with 403 `model_not_allowed` and never falls through to a model slug of the same name.
  `GET /v1/models` likewise lists only allowed aliases that are still live.
- `POST /v1/feedback` with a scoped token is accepted only for an outcome inside its scope.
  A workload-scoped token needs the outcome's workload to match, else 403
  `workload_mismatch`; an alias-scoped token needs the outcome's requested alias to be in
  `allowed_aliases`, else 403 `model_not_allowed`. Feedback identified only by a `trace_id`
  that cannot be tied to an in-scope outcome is refused, and no Langfuse score is posted.
  For a scoped token the Langfuse target is the verified outcome's own trace: a `trace_id`
  that differs from it is refused with 403 `workload_mismatch` before anything is written or
  posted. If routing outcomes are disabled on the deployment, a scoped token's feedback is
  always refused (403), since no in-scope outcome can be verified. Unscoped tokens are
  unchanged.
- `GET /v1/token` (B154) needs no workload header or model: a scoped token reads its own
  identity and spend like any other, and its scope is **not** returned (an operator label
  such as a study arm stays unreadable to the holder). A service credential is not an inference token
  and gets `403 service_credential_not_a_token` there.

| Status | Code | When |
|---|---|---|
| 403 | `workload_mismatch` | `/v1`: the request names a workload other than the token's |
| 403 | `model_not_allowed` | `/v1`: `model` is not in the token's `allowed_aliases` |
| 403 | `scope_widening` | admin token mint: the body is wider than the minting service credential |
| 422 | `unknown_alias` | admin create: an alias is not in the application's `model_aliases` |

The two `/v1` refusals are checked before the gate. They count in metrics with status
`forbidden` and write no usage row.

### Client sessions bypass the semantic cache

A request that carries `x-routeforge-session` bypasses the semantic cache with reason
`client_session`: it is neither served from nor stored in the cache, since the caller wants
per-session backend state. Only the client's header counts, not the server-derived session
id. `verified_then_stream` runs the full pipeline, so it uses the cache and gets this bypass
like any other request; only the real-token streaming modes (`stream_unverified`,
`incremental_verify`) never consult the cache. See
[`docs/guides/onboarding-models.md`](../guides/onboarding-models.md#session-affinity-for-serving-routers)
for what RouteForge forwards to the backend.

### The semantic cache keys on the requested `reasoning_effort` (B81)

A client's `reasoning_effort` is a requirement, so the semantic cache never serves an answer
generated at a different level: the requested level is part of the cache partition
(`app/cache/store.py::_partition`, beside tenant, `onprem_only` and `allowed_providers`).
The same prompt at `low` and then `high` is a miss; at the same level it hits. **A request
that sends no `reasoning_effort` is its own key, distinct from the real level `none`.**
Entries stored before this change are keyed as "absent", so they can still serve requests
that send no effort and never serve one that names a level. Apps that vary the effort per
call get a lower hit rate.

**With router-chosen effort (B81 step 2a), the key is the level the answer was produced
at.** The cache lookup runs before routing, so no candidate is known yet:

- **Lookup key:** the client's value if it sent one; otherwise the router's **planned**
  level (`app/routing/effort.py::planned_effort`). A level is planned only in `enforce`, in
  the treatment arm, for a request that is not a hard abstain (high risk,
  `require_verification`) and whose app has no enforced quality floor. It is the workload's
  level clamped to `medium` on an uncapped request, never rounded. Every other request keys
  on "absent", as before.
- **Store key:** the level the **served** hop actually sent (a client value is sent
  unchanged).
- **When they differ, nothing is stored.** That happens when the candidate was cloud or
  undeclared, when the router rounded the level up to the endpoint's smallest declared one,
  or when an effort-first escalation re-sent the answer at a higher level. The trace's
  cache record names the skip with `bypass_reason` `effort_mismatch`. No entry ever sits
  under a level it was not produced at.

So a router-sent `low` answer is never served to a request keyed "absent" (a control-arm
request, an app that does not opt in, a workload with no level), and an absent-keyed entry
is never served to a request planned at `low`. `none` is a real level and its own key.
**The key is the level, not who chose it:** a client that sends `low` and a router that
planned `low` share entries, because both answers were produced at `low`. A hit whose key
came from the plan stamps the response `policy` with `reasoning_effort` and
`reasoning_effort_source: "router"`; a hit keyed by the client's value does not.
The stamp describes this request, not the entry: a plan-keyed hit says `router` because
the router planned that level for it, even when a client's own `low` request stored the
entry.

## `model_aliases` -- stable names for pinned models

`model_aliases` is a per-application map `{alias -> model slug}`. A client sends the alias
as `model`; RouteForge swaps in the slug before the gate runs, so from there it is an
ordinary slug pin through the same gate, residency, policy and feasibility checks. An alias
to a slug the request may not use fails exactly as pinning that slug directly would.

- **Shape.** Alias names match `^[a-z0-9][a-z0-9._-]{0,63}$` (for example `role.planner`).
  Targets must be a slug in the YAML pool or onboarded (enabled or not).
- **Validation (422, named message).** A name that does not match the pattern, the name
  `auto`, a name equal to a known slug, a target that is not a known slug, a non-string
  target, or an empty map (clear it with `reset: ["model_aliases"]`).
- **Replace, not merge.** A PUT carrying `model_aliases` replaces the whole map. Omit the
  field to leave it alone.
- **Resolution.** `auto` is never an alias. A name that is an alias resolves to its slug.
  A name that is not an alias but is a known slug is a plain slug pin. Any other name, for
  an app that has aliases, is `400` with `error.code == "unknown_model_alias"` and no model
  call; it never falls back to `auto`. An app with no aliases is unchanged by this feature,
  so an unknown name still gets the existing `422 model_not_found`.
- **Version.** Folded into `app_policy_version` only when set, so repointing an alias
  changes the version and an app without aliases keeps its hash.
- **Collision.** Aliases are checked against slugs at write time. If a later onboarding
  reuses an alias name as a slug, the alias wins for that app.
- **Outcome rows.** `routing_outcomes.requested_alias` records the alias sent;
  `requested_model` and `chosen` are the slug.
- **Discovery.** `GET /v1/models`, called with the app's own token, lists each alias
  whose target the app may request now, as `owned_by: "alias"` with `alias_of` (the
  current target) and the target's `max_model_len` when known. An alias whose target is
  infeasible (residency, allowlists, disabled) is not listed. See
  [`api-reference.md`](api-reference.md#get-v1models).

**Deploy.** Run before rolling the image. The ORM names the column in every policy
`SELECT`, so without `app_policies.model_aliases` every policy read fails -- effectively
a full outage for all applications, not just aliased ones:

```sql
ALTER TABLE app_policies ADD COLUMN IF NOT EXISTS model_aliases JSON;
```

## `quality_floors` and `quality_floor_mode` -- cheapest model that clears a quality floor

A quality floor says: for this workload, a model must have a calibrated quality **lower
bound** of at least this value before it may serve. Among the eligible models that clear
it, the router picks the cheapest, whatever its tier. It is **off by default**. How the
router uses it: [`docs/architecture/routing-tier-selection.md`](../architecture/routing-tier-selection.md)
(the quality-floor path). What it records: [`routing-observability.md`](./routing-observability.md)
§6. Where the bounds come from: [`quality-calibration.md`](./quality-calibration.md) §11.

A floor is **placement-neutral and protection-neutral**. It only chooses among models the
request may already use, after residency, regions, retention, allow-lists and the risk
floor have run. It never makes a model eligible, never reaches a provider `onprem_only`
excluded, and never lifts a high-risk request above the best allowed tier. A model with no
calibrated bound for the workload never clears a floor.

| Field | Type | Meaning |
|---|---|---|
| `quality_floors` | `{workload: number} \| null` | This app's floor per workload, each in `(0, 1]`. Workload keys are the lower-case workload slug (`^[a-z0-9][a-z0-9._-]{0,63}$`, the same tag a request carries). `null` = no app floors; the deployment's apply. |
| `quality_floor_mode` | `off \| shadow \| enforce \| null` | `off`: no floor is applied for this app. `shadow`: compute what the floor would choose and record it, but route as today. `enforce`: route by the floor. `null` = inherit the deployment `mode`. |

**Deployment side.** `config/routing.yaml` owns the deployment default and the per-workload
floors:

```yaml
quality_floors:
  mode: "off"          # off | shadow | enforce; quote it, a bare off is a YAML boolean
  workloads:
    claims: 0.80
    extraction: 0.70
```

The config lint refuses to boot on `QUALITY_FLOOR_MODE_UNKNOWN`,
`QUALITY_FLOOR_WORKLOAD_INVALID` (not a valid lower-case workload slug) and
`QUALITY_FLOOR_OUT_OF_RANGE` (not a finite number in `(0, 1]`). The block is part of
`routing_policy_version`, so changing it changes that hash.

**Precedence.**

- **Floor: raise-only.** The effective floor for an (app, workload) is the **larger** of the
  deployment floor and the app floor. An app may add a floor for a workload the deployment
  does not list. An app value *below* the deployment floor is accepted but has no effect;
  it is not an error, so raising the deployment floor later never breaks a saved policy.
- **Mode: not raise-only.** The app's `quality_floor_mode`, else the deployment `mode`. The
  mode cannot widen eligibility, so an app may set `enforce` under a `shadow` deployment
  (a pilot) or `off` under an `enforce` one.
- A request with no workload, or whose workload has no floor, or an effective mode of
  `off`, routes exactly as it does without this feature.

**Validation (422, named message).** `quality_floor_mode` not one of the three values;
`quality_floors` not a non-empty map (clear it with `reset: ["quality_floors"]`); a
workload key that is not a lower-case slug; a floor that is not a finite number in
`(0, 1]` (a boolean is refused). Like every field here, a PUT carrying `quality_floors`
**replaces** the whole map, and `reset: ["quality_floors", "quality_floor_mode"]` returns
both to inherit.

**Version.** Set values are folded into `app_policy_version`, so changing a floor or mode
changes the version; an app that sets neither keeps its hash.

**Example.** The deployment floors `claims` at 0.80 in mode `shadow`. This app enforces,
raises `claims` and adds a floor of its own for `summaries`:

```json
{"quality_floor_mode": "enforce",
 "quality_floors": {"claims": 0.90, "summaries": 0.60}}
```

`claims` requests need a lower bound of 0.90 (the larger of 0.80 and 0.90); `summaries`
requests need 0.60. Every other app stays in `shadow`. A value of `0.70` for `claims`
would change nothing: the deployment's 0.80 wins.

**Fallback, never reject.** When no eligible model qualifies, the request is routed as
today and the response and trace say why (`floor_status`, see the architecture note). A
floor never turns a servable request into a rejection.

**Deploy.** Two nullable columns on `app_policies`. Run the `ALTER`s in
[`docs/guides/admin-setup.md`](../guides/admin-setup.md) (the "Per-app quality floors (B80)"
paragraph) **before rolling the image**: the policy row is read on every request, so an
unmigrated table fails every `/v1/*` request.

## `adaptive_routing` and `adaptive_routing_sample_rate` -- the Switchyard advisor per app

Whether the NVIDIA Switchyard advisor runs for this app, and whether its proposal may set
the app's tier target (B108). How the advisor works, what it sees and what it records:
[`switchyard-integration.md`](./switchyard-integration.md) (Shadow mode, Enforce mode) and
[`../architecture/switchyard-advisor-design.md`](../architecture/switchyard-advisor-design.md).

| Field | Type | Meaning |
|---|---|---|
| `adaptive_routing` | `off \| shadow \| enforce \| null` | `off`: the advisor does not run for this app. `shadow`: its proposal is recorded, never acted on. `enforce`: its proposal's tier is used in place of the length-derived tier target. `null` = inherit (see below). |
| `adaptive_routing_sample_rate` | `number \| null` | `0..1`: the share of this app's `enforce` requests the proposal is applied to, chosen deterministically per request id. Unsampled requests behave like `shadow` (recorded, `applied: false`). `null` = `1.0`. Has no effect unless the effective mode is `enforce`. |

**Effective mode: raise-only toward the deployment ceiling, never past it.** The ceiling is
`config/routing.yaml` `switchyard.mode`. The effective mode is
**min(ceiling, app setting)**, ordered `off < shadow < enforce`:

| Deployment ceiling | App `null` (inherit) | App `off` | App `shadow` | App `enforce` |
|---|---|---|---|---|
| `off` | off | off | off | off |
| `shadow` | **shadow** | off | shadow | shadow (capped) |
| `enforce` | **shadow** | off | shadow | **enforce** |

**The inheritance rule.** An app with no explicit `adaptive_routing` inherits the ceiling
**capped at `shadow`**. So a `shadow` deployment keeps shadowing every app, exactly as it
did before B108, and `enforce` is **only** ever reached by an app explicitly set to
`enforce` under an `enforce` ceiling. Before B108 a deployment `enforce` was recorded as
`enforce` on every app but acted on like `shadow`; it now records `shadow` for every app
without a setting.

**Never placement, never protection (CLAUDE.md rule 2a).** `adaptive_routing` is a routing
preference *inside* the bounds placement and policy already set. It is not a policy axis:
it is not resolved by `compile_policy` (whose job is the placement and protection axes),
but by its own pure function, `app/routing/adaptive.py::resolve_adaptive_routing`, called
once from `build_context` after placement and eligibility are final, the same way the B80
`quality_floor_mode` is resolved. Nothing that decides residency, `allowed_providers`,
eligibility or any protection value reads it, and it reads none of them. Under `enforce` it
replaces only the length-derived tier target: the risk floor, escalation, the best-allowed
clamp (so `onprem_only` never reaches cloud), failover, the budget fallback and the breaker
are unchanged.

**Validation (422, named message).** `adaptive_routing` not one of the three values;
`adaptive_routing_sample_rate` not a finite number in `[0, 1]` (a boolean or a string is
refused). Setting `enforce` while the deployment ceiling is below `enforce` is **allowed**:
it is capped, and the response's `effective.adaptive_routing` (GET and PUT) shows the
mode that actually applies. `reset: ["adaptive_routing", "adaptive_routing_sample_rate"]`
returns both to inherit. A stored value that cannot be parsed (only possible by editing the
row by hand) denies: the mode to `off`, the rate to `0.0` (never applied).

**Version and certificate.** Set values are folded into `app_policy_version`; an app that
sets neither keeps its hash. When the effective mode is `enforce`, the response `policy`
block carries `"adaptive_routing": "enforce"` (an enum, nothing else). `off` and `shadow`
add nothing to the client body. The advisor's proposal and whether it was applied stay
operator-visible only (trace `sp.switchyard.*`, the console, `routing_outcomes`).

**Example.** Ceiling `enforce` (DGX lab); one evaluation app enforces on a quarter of its
requests, every other app keeps shadowing:

```json
{"adaptive_routing": "enforce", "adaptive_routing_sample_rate": 0.25}
```

**Deploy.** Two nullable columns on `app_policies`; run the `ALTER`s in
[Manual DB migration](#manual-db-migration-for-already-deployed-databases) (or
`scripts/migrate_app_policies.py`) **before rolling the image**: the policy row is read on
every request. The Helm charts still refuse a deployment `enforce` ceiling: enforce for
real deployments waits for Switchyard 0.4.0 final (owner decision).

## `reasoning_effort_routing`, `reasoning_effort_sample_rate`, `reasoning_effort_workloads` -- router-chosen reasoning effort (B81 step 2a)

Whether the router may choose a `reasoning_effort` for this app's requests when the client
sent none, and from which table. The design is
`docs/features/b81-reasoning-effort/design.md` (local-only). A client-sent value is never
changed on any path.

| Field | Type | Meaning |
|---|---|---|
| `reasoning_effort_routing` | `off \| shadow \| enforce \| null` | `off`: the router never chooses. `shadow`: the choice is computed and recorded, never sent. `enforce`: the choice is sent, on the sampled share of requests. `null` = inherit (see below). |
| `reasoning_effort_sample_rate` | `number \| null` | `0..1`: the share of this app's `enforce` requests sent the chosen level. The rest are the control arm (recorded, not sent). `null` = `1.0`. |
| `reasoning_effort_workloads` | `{workload: level} \| null` | This app's own entries, overriding the deployment table (`routing.yaml` `reasoning_effort_routing.workloads`) **key by key**. Each level must lie in the deployment's `levels` range. `null` = the deployment table only. |

**Effective mode: min(ceiling, app setting).** The ceiling is `config/routing.yaml`
`reasoning_effort_routing.mode`; an absent block means `off`. The matrix is B108's, ordered
`off < shadow < enforce`:

| Deployment ceiling | App `null` (inherit) | App `off` | App `shadow` | App `enforce` |
|---|---|---|---|---|
| `off` (default) | off | off | off | off |
| `shadow` | **shadow** | off | shadow | shadow (capped) |
| `enforce` | **shadow** | off | shadow | **enforce** |

An app with no setting is capped at `shadow`, so `enforce` needs both an operator ceiling and
an explicit app setting.

**The level range.** `reasoning_effort_routing.levels: {min, max}` bounds every level the
router may pick, ordered `none < minimal < low < medium < high < xhigh < max`. The default
`low..high` never switches reasoning off (`none`, `minimal`) and never picks unbounded spend
(`xhigh`, `max`) unless the operator widens it. The level for a request is the app's entry
for its workload (`x-routeforge-workload`), else the deployment's entry, else the
deployment `default`; with `default: null` the router abstains.

**Not raise-only.** The app map overrides the deployment table key by key and may name a
lower level than the deployment's (design D-6): effort is a cost/quality preference, not a
safety value. Safety is held elsewhere: high-risk requests, `require_verification` requests
and escalation-floored selections are a **hard abstain**, with no configuration that lets the
router set any level on them, and the router only ever sends a level to an on-prem endpoint
that declared `reasoning_efforts`.

**Deny to `off` (rule 5).** A stored value that cannot be parsed denies the whole app to
`off`: a mode outside the three values, a sample rate that is not a finite number in `[0, 1]`
(including a boolean or a string), a workload map that is not a map, or a key or level the
grammar refuses. So does a stored level that is **outside the current `levels` range**,
which happens when the operator narrows the range after the app was saved: the app reads
`off` (shown under `effective.reasoning_effort_routing`) and nothing raises. The admin API
refuses all of these on write with a 422 naming the field.

**Never placement, never protection (CLAUDE.md rule 2a).** Not a policy axis and not resolved
by `compile_policy`. `app/routing/effort.py::resolve_effort_policy` runs once in
`build_context`, after placement and eligibility are final, and its `EffortPolicy` is fed
into neither. Set values are folded into `app_policy_version`; an app that sets none of the
three keeps its hash.

**Example.** A pilot app enforcing with a 20% control arm:

```json
{"reasoning_effort_routing": "enforce", "reasoning_effort_sample_rate": 0.8,
 "reasoning_effort_workloads": {"claims": "low"}}
```

**Effort-first escalation (opt-in).** With
`reasoning_effort_routing.escalate_effort_first: true` (default `false`), a low-confidence
answer whose effort the router set is first re-sent to the **same model** at the next level
that model declared, capped by `levels.max` (and by `medium` when the client set no output
cap). The re-sent hop records reason `escalated`. It applies only when the confidence came
from logprobs (`answer_confidence_source: logprob`; a default figure never triggers it), at
most once per request, and only where a tier escalation would run today: the confidence is
below `confidence_escalation_threshold`, the request has `routing.max_escalations` budget
left (it spends the same budget), and the served model is not in the top tier
(`frontier`). So a request never makes more calls than it would without it. If the same
model cannot take the re-send (a backend error, or the endpoint is full), the answer
already served is kept and the trace records `effort escalation skipped`; the re-send is
never failed over to a peer at a freshly chosen level. With no higher
declared level, a client-set effort, or the flag off, escalation moves up a tier exactly as
before, and that higher-tier call carries no router-chosen effort (an escalation floor is a
hard abstain).

**Deploy.** Three nullable columns on `app_policies`; run the `ALTER`s in
[Manual DB migration](#manual-db-migration-for-already-deployed-databases) (or
`scripts/migrate_app_policies.py`) **before rolling the image**: the policy row is read on
every request.

## Model eligibility is two-sided

Worth restating here because it is asked as a policy question and answered in two places:

- The **model's** `allowed_app_ids` must permit the application (set at onboarding, see
  `docs/guides/onboarding-models.md`).
- The **application's** `allowed_providers` / `allowed_tiers` / `allowed_models` must
  permit the model.

Both must hold. On top of that, the request's **effective** residency — the app's floor,
possibly raised by a declared cross-axis rule for *this* request — filters the candidate
pool before the router scores anything. Neither a protection setting nor a telemetry
setting can lower the application's residency floor, and an empty eligible set is a clean
rejection, never a silent widening.

A third pair of constraints sits alongside those two — see the next section.

## Endpoint data handling — region, retention, raw sensitive content

**RouteForge records what an operator DECLARED about an endpoint and enforces policy
against that declaration — it cannot verify a provider's contractual claim.** Everything
in this section rests on that sentence. A `prompt_retention: none` on an endpoint is the
operator's statement about a contract they signed; RouteForge stores it, filters on it,
names it in the trace and shows its provenance to an auditor. It does not, and cannot,
prove the provider honours it.

### What an endpoint declares

Three attributes, on every endpoint RouteForge can reach — an onboarded on-prem row or a
`config/routing.yaml` `model_pool` entry:

| Attribute | Values | Meaning |
|---|---|---|
| `region` | any token, normalized to lowercase (`us`, `eu`, `de`, `onprem`, …) | Where the compute runs. |
| `prompt_retention` | `none` \| `retained` \| `unknown` | Whether the provider keeps prompts. |
| `accepts_raw_sensitive` | `true` \| `false` \| `unknown` | Whether this endpoint may receive **unredacted** sensitive content. |

**`region` is customer vocabulary, not a RouteForge enum.** It is compared exactly, after
lowercasing and stripping, and nothing validates it — RouteForge ships no geography list,
because one customer's `eu` may mean something specific to their contract. The other two
*are* fixed enums, and a value outside them fails the boot (see "Config lint" below).

Set them at onboarding — see `docs/guides/onboarding-models.md` for the API and YAML
shapes, and for the console form.

### Resolution order

Per attribute, most specific wins:

1. **the per-model value** — a column on `onboarded_models`, or a key on a
   `routing.yaml` `model_pool` entry;
2. **the provider default** — `providers.<name>.{region,prompt_retention,accepts_raw_sensitive}`
   in `config/serving.yaml`;
3. **`unknown`**.

`ModelRegistry.effective_pool()` is the one place this resolution happens; every consumer
reads the resolved candidate and none re-derives it. The resolved value **and its
provenance** (`model` / `provider_default` / `unknown`) are what the certificate reports,
so an auditor can see whether a decision rested on a per-endpoint declaration or on a
blanket provider default.

### What an application requires

Two nullable columns on `app_policies`, compiled like every other field:

| Field | Values | `null` means |
|---|---|---|
| `allowed_regions` | non-empty list of region tokens, e.g. `["us"]` | No regional constraint. |
| `require_no_retention` | `true` \| `false` | `false` — no retention constraint. |

They are **placement-adjacent constraints, not protection axes**: they narrow *where* a
request may run and never change what the gate does to the data. They can only ever
narrow the candidate set — no value of either can widen it, reach a provider residency
excluded, or touch `allowed_providers` / `onprem_only`.

`allowed_regions` has no ceiling, no preset and no deployment default — it is
explicit-or-null. An unparseable value (not a list, empty, or holding a non-string or
blank token) **denies** to "matches nothing" and the write is refused with
`ALLOWED_REGIONS_INVALID`. Tokens are normalized to lowercase on both sides, so an app
asking for `"US"` matches an endpoint declaring `us`. An empty list is one of the refused
shapes, so it is **not** how the constraint is cleared — send
`reset: ["allowed_regions"]`, which the 422 message names.

### The three exclusion rules

They run in `app/policy/feasible.py`, immediately **behind** the residency filter and
ahead of everything else — so an excluded endpoint is unreachable by construction rather
than rejected post-hoc, and a contractual refusal is never relabelled by a softer "not
permitted for application". Residency still outranks all three (CLAUDE.md rule 3).

| Rule | Fires when | Reason code | An `unknown` endpoint is |
|---|---|---|---|
| Region | the app set `allowed_regions` and the endpoint's region is not in it | `region_not_allowed` | **excluded** |
| Retention | the app set `require_no_retention` and the endpoint's retention is not `none` | `prompt_retention_not_allowed` | **excluded** |
| Raw sensitive | the request would send raw sensitive content **and** the endpoint declares `accepts_raw_sensitive: false` | `raw_sensitive_not_accepted` | **kept** |

"The request would send raw sensitive content" means the compiled `model_input` is `raw`
**and** either the gate classified the request above `public` **or** the app's compiled
`pii_detection` is `off`. Under `model_input: redact` the model is shown placeholders, so
the rule does not fire — which is how an endpoint that declares
`accepts_raw_sensitive: false` is *eligible after redaction* without needing a third
app-side knob.

**Why `pii_detection: off` counts on its own.** It is the `policy_mode: passthrough`
shape — the preset resolves to `model_input: raw` *and* `pii_detection: off` — and it is
the one app class that by definition sends unredacted content. With no detector nothing
is ever detected, no sensitivity rule matches, and the request classifies `public`
forever; on an "above public" test alone the rule would be permanently inert for exactly
the posture it exists to constrain. An app that has declared it sends *unclassified* raw
data cannot show its content is public, and an endpoint that declared it will not accept
raw sensitive content should not be handed content nobody has classified. That is the
same fail-closed reading as "`unknown` never satisfies a requirement", applied to the
request side. It still only ever bites on an operator's **explicit**
`accepts_raw_sensitive: false`: nothing backfills that declaration, so a passthrough app
over an undeclared pool routes exactly as before.

An excluded endpoint is excluded for failover and for confidence escalation too: both
draw from the same compiled feasible set, so a candidate refused on the first pass cannot
be reached on a retry. If every candidate is excluded, the request is **rejected with
reasons** — never relaxed onto a non-compliant endpoint (CLAUDE.md rule 5).

### `unknown` never satisfies a requirement, and never blocks a request that imposes none

Both halves of that sentence are load-bearing, and together they are why the `unknown`
column above is **not uniform**.

- **Region and retention exclude an `unknown` endpoint,** because *the application
  declared a requirement*. An endpoint that cannot show the property does not qualify —
  that is the entire content of the requirement. An endpoint whose region is `unknown` is
  therefore excluded only for an app that set `allowed_regions`; an app that set neither
  column is unaffected by it.
- **The raw-sensitive rule keeps an `unknown` endpoint** — it fires *only* on a declared
  `false`. This is the exception, and it differs because **no application declared
  anything**: the requirement comes from the request's own shape (a `raw` `model_input`
  over a better-than-public sensitivity, or a `raw` `model_input` with detection off).
  Excluding `unknown` there would retire **every
  endpoint in every existing deployment** on the first request carrying a detected
  entity — a rule nobody asked for. Nothing backfills `accepts_raw_sensitive`, so there is
  no upgrade path that avoids it. Only an operator's explicit `false` is enforced.

The practical consequence, and the upgrade promise: **an application that sets neither
`allowed_regions` nor `require_no_retention` routes exactly as it did before this feature
existed**, on a pool where every endpoint is `unknown` on all three.

A strict mode that excluded any incompletely-described endpoint was considered and
deliberately not built: it would be an outage for every existing deployment on upgrade.

### Config lint and save-time warnings

Four boot-failing violations, on top of the existing config lint:

```
PROVIDER_PROMPT_RETENTION_UNKNOWN providers.<name> prompt_retention=<v> not in ['none','retained','unknown']
PROVIDER_RAW_SENSITIVE_UNKNOWN    providers.<name> accepts_raw_sensitive=<v> not in ['false','true','unknown']
POOL_PROMPT_RETENTION_UNKNOWN     model_pool:<slug> prompt_retention=<v> not in [...]
POOL_RAW_SENSITIVE_UNKNOWN        model_pool:<slug> accepts_raw_sensitive=<v> not in [...]
```

An unset value is never a violation — "not declared here" is the normal state. `region`
is never linted, because it has no enum to lint against.

Saving an app policy whose `allowed_regions` no endpoint currently declares returns a
**warning**, not an error: the matching endpoint may be onboarded later. The warning
names what the app wants, what the pool declares, and that every request is rejected until
one of the two changes.

### Evidence on the response and the trace

```
sp.endpoint_registry_version   # content hash over the effective pool's identity + these three declarations
endpoint_data_handling         # the SERVED endpoint's three values + the provenance of each
sp.candidates                  # rejected entries carry `code`: region_not_allowed | prompt_retention_not_allowed | raw_sensitive_not_accepted
```

`endpoint_registry_version` changes the instant any endpoint's declaration changes, so an
edited declaration becomes visible in the trace instead of silent. It deliberately covers
only name/provider/tier plus the three declarations — a rename or a price change must not
churn a version a replay consumer keys on. See `docs/reference/routing-observability.md`.

## `stream_mode`

**Console:** *Settings → step 5 Delivery and limits → streaming.* The unset option names
what this deployment will actually do with `stream: true` — "(unset — `stream: true`
rejected)", or "(unset — `stream: true` served unstreamed)" where
`server.reject_stream_requests` is false — because `stream_mode` has no deployment-wide
default: unset simply means this app never opted in. `stream_unverified` is disabled for
an `onprem_only` app, with the reason on the option.
**API:** the same `PUT /admin/applications/{app_id}/policy` endpoint, body field
`stream_mode`. Values, from `app/policy/enums.py:STREAM_MODES`:

| Value | What happens | Real backend streaming? | Tokens released before the whole-response verdict? | Egress redaction across chunk boundaries? | Trace records |
|---|---|---|---|---|---|
| `off` (or unset/`null`) | `stream: true` is rejected 400 when `server.reject_stream_requests` is true (today's default behavior, unchanged). | — | — | — | — |
| `verified_then_stream` | The full request runs through the normal verified pipeline (including step 9), then the finished answer is chunked out as OpenAI-compatible SSE. | No — post-hoc chunking of an already-verified answer. No time-to-first-token benefit. | **No.** The verdict is reached first. | Yes — the whole answer was redacted before the first chunk. | the normal `VerificationRecord` |
| `stream_unverified` | Real token-by-token streaming straight from the backend. Step-9 verification is explicitly **waived** for this app's streamed traffic. | Yes | **Yes** — this is the waiver. | **No.** See the caveat above. | `performed=False, reason="waived: stream_unverified"` |
| `incremental_verify` | Real token-by-token streaming through a hold-back redactor (`app/output/streaming_verify.py`) that never releases raw entity text across a chunk boundary. | Yes | Yes, but each released token has passed the hold-back redactor. | **Yes**, per entity — but no whole-response verdict. | `performed=True, reason="incremental"` |

**An incompatible selection is refused at write time, not silently changed** —
`STREAM_UNVERIFIED_FORBIDDEN_ONPREM` and `STREAM_UNVERIFIED_FORBIDDEN_REDACTED_OUTPUT`.
A row that already exists in an incompatible shape is *visibly* floored at runtime to
`verified_then_stream` (the three `StreamFallback` reasons below), never served unverified.

**Tool-calling turns (`tools` offered, or tool results replayed).** Only one shape
streams live: `stream_mode: stream_unverified` **and** compiled `client_output: raw` **and**
not `onprem_only` **and** not `require_verification` (a `passthrough` app is the usual
case). Then the structured conversation (assistant `tool_calls`, `role: "tool"` results)
and `tools` / `tool_choice` go to the backend exactly as on the non-streamed tool path,
text deltas and `tool_calls` fragments are forwarded as they arrive (OpenAI streaming
shape, `finish_reason: "tool_calls"`), and tool-call arguments are never redacted. Every
other tool turn — `client_output: redact`, `incremental_verify`, `verified_then_stream`,
or either floor — stays buffered: served as one complete verified completion, then
emitted as SSE. The step-9 floor is unchanged.

An unrecognized `stream_mode` value is a **422** (`bad stream_mode '<value>'`), never a
silent fallback to `off` — the same guarantee `pii_detection` gives
(`app/api/admin_routes.py:set_policy`).

**`incremental_verify`'s documented limitation:** the hold-back verifier protects
against *per-entity* leakage split across a chunk boundary (e.g. an SSN arriving as
`"...123-45-"` then `"6789"`). It **cannot** enforce a *holistic* whole-response verdict
— the `UNVERIFIABLE` marker `app/output/verify.py` fails closed on for the non-streamed
path — because by the time the tail of the response arrives, earlier tokens have already
reached the client. It is a deliberately **weaker** guarantee than
`verified_then_stream`, not a full replacement for it. Choose it only for apps that need
both low time-to-first-token and per-entity protection, and where a fail-closed
whole-response verdict is not required.

**The fail-closed floor — the one that matters most:**

`onprem_only` and `require_verification` requests can **never** have step-9 verification
waived, no matter what `stream_mode` the app has configured. This is enforced twice,
independently:

1. **Admin write-time (422):** `stream_mode == "stream_unverified"` is rejected when the
   app's effective residency is `onprem_only` (`app/api/admin_routes.py:set_policy`) — the
   unsafe combination can't even be configured.
2. **Runtime backstop:** `app/pipeline.py:run_stream` raises `StreamFallback`, which
   `app/api/routes.py` catches and transparently serves as `verified_then_stream` — the
   client still gets a streamed response, but it is the complete, fully-verified one.
   It is raised **before any token is emitted**, for exactly **three** reasons:

   | # | Reason | Why |
   |---|---|---|
   | 1 | `ctx.onprem_only` or `ctx.require_verification` is true **for this request** | the privacy floor. It fires even for an app whose stored residency is looser, when a `sensitivity_rules` entry raised residency on this one request. |
   | 2 | the request is a **client-driven tool conversation** (it offers `tools`, or replays assistant `tool_calls` / `role: "tool"` results) | the live token path flattens messages into one prompt and cannot stream a `tool_calls` answer; the structured path can. Nothing to do with privacy. |
   | 3 | `stream_mode: stream_unverified` **and** an **explicitly set** `client_output: redact` | unverified streaming forwards backend deltas as they arrive, so no egress redaction can run over the complete response. This is the runtime twin of the `STREAM_UNVERIFIED_FORBIDDEN_REDACTED_OUTPUT` write-time rule, for a row written before that rule shipped or straight into the database. |

Reasons 1 and 3 live independently of the app's own configured mode, so no value an app
sets can lower the floor — the same "free-but-floored" shape as `pii_detection` and
`capture_io`.

> **`stream_unverified` waives egress redaction even when `client_output` resolves to
> `redact` through the `enforced` preset.** Say this out loud before enabling it.
> Reason 3 above, and the matching write-time 422, both key on an **explicitly set**
> `client_output: redact` — not on the effective value. That is deliberate: `redact` is
> also what `enforced` resolves to, so keying on the effective value would silently floor
> every `stream_unverified` app in existence, repealing the mode rather than honouring a
> contradiction its operator wrote down. The consequence is real: an `enforced` app that
> opts into `stream_unverified` streams the model's tokens **unredacted**, and step 9 is
> waived for that traffic (recorded on the trace as `performed=False, reason="waived:
> stream_unverified"`).
>
> **So: `client_output: redact` is a guarantee on every path except that one opt-in.**
> An app that wants the guarantee to be absolute should either set `client_output:
> "redact"` explicitly — which makes `stream_unverified` a 422 it cannot configure and a
> floored fallback if the row already exists — or use `incremental_verify`, which *does*
> redact egress (hold-back), or `verified_then_stream`.

**Tool-calling conversations stream as a finished answer.** Agentic clients (Qwen Code,
the `openai` SDK, LangChain) send `stream: true` on every turn, including the turns where
the model should call a tool. A request that offers `tools`, or replays assistant
`tool_calls` / `role: "tool"` results, is always served by the complete, structured
pipeline — `run_stream` raises `StreamFallback` for it, whatever the app's `stream_mode`.
The finished answer is then sent as SSE: any content frames, one frame carrying the
`tool_calls` delta (each call stamped with its stream `index`), and `finish_reason:
"tool_calls"`. The client's tool loop works in every streaming mode; the cost is no
time-to-first-token benefit on those turns — bytes arrive once the model has finished.
Live token streaming of tool calls is not implemented.

The decision-stream SSE (`GET /api/stream`, admin-gated, `app/api/ui_routes.py`) is a
**separate channel** from all of this — it streams `DecisionRecord`s for the console's
live view and never carries chat tokens, regardless of any app's `stream_mode`.

### `max_cost_usd_per_request`

Estimated-cost cap for one request, in USD. `null` inherits `budgets.default_max_spend_usd` (policy.yaml, 0.05). The router estimates `prompt_tokens × input price + (max_tokens or budgets.default_estimated_output_tokens) × output price`. It falls back to a cheaper allowed tier before rejecting, and never goes below the risk floor. A coding agent (≈25K prompt tokens, `max_tokens` 8192) on a model priced $10/$10 per 1M estimates ≈$0.33 and needs this raised, or the model priced realistically. On-prem models are often priced 0.

With `cost_estimate_stance: calibrated` (below) the prompt is priced at the chosen
candidate's calibrated estimate instead of RouteForge's own count, and the 422 names the
calibrated count and says so.

### `max_rpm`, `max_tpm`, `max_concurrent` -- admission limits (B59)

Three per-app limits, each a whole number `>= 1` or `null` (no limit; `reset` clears
one). `0`, a negative number, a fraction, `true` or a string is a 422. Each is folded into
`app_policy_version` only when set.

| Field | Counts | Refused with |
|---|---|---|
| `max_rpm` | requests admitted in the last 60 s (sliding) | 429 `rate_limit_exceeded`, `Retry-After` = seconds until the oldest counted request leaves the window |
| `max_tpm` | tokens of requests in flight plus those released in the last 60 s -- exactly as defined under **What `max_tpm` counts** below | 429 `rate_limit_exceeded`, `Retry-After` = seconds until enough released charges leave the window, or 5 when only in-flight requests stand in the way; a request whose own estimate exceeds `max_tpm` can never fit: 429 with `Retry-After: 60` and a message naming both numbers |
| `max_concurrent` | requests in flight | 429 `rate_limit_exceeded`, `Retry-After: 1` |

**What `max_tpm` counts.** Each admitted request has one charge, at one instant:

1. **At admission** it is charged an estimate: the prompt (RouteForge's own count of the
   message text and `name` / `tool_call_id` + replayed tool-call arguments + tool schemas + `tool_choice` + serialized `response_format` and `stop` (B82), or the calibrated estimate,
   see `cost_estimate_stance`) **plus** an output estimate: the request's own
   `max_completion_tokens` (else `max_tokens`), capped at **8192**, else 0. While the
   request is in flight (not released, lease not expired) its estimate counts **for as
   long as it is in flight**, however long ago it was admitted -- a 90-second stream holds
   its estimate against the limit for all 90 seconds.
2. **At release** (the request ends, however it ends) the estimate is replaced by the
   reconciled amount, which then counts for 60 s from the release instant (`charged_at`),
   so a 90-second stream's output counts in the minute it finished:
   - a served request (`ok` usage row): the metered `total_tokens` -- or the estimate if
     that is 0 (the meter failed to record the backend's counts; a served call is never
     free);
   - a request refused before anything was sent to a backend (usage reason `budget`,
     `content_blocked`, `content_guard_unavailable`, `pinned_model`, `no_eligible`,
     `rate_limited`, with no tokens): 0;
   - any other end (cancelled, error/timeout, refused after a backend call, e.g.
     `verify_failed`, `context_overflow`): the larger of the metered tokens and the
     estimate -- the backend may have done the work;
   - no usage row at all: the estimate.

So the TPM sum is: every in-flight request's estimate + every request released in the
last 60 s's reconciled tokens, by the database's clock (every replica reads the same
clock). **Retry-After** on a TPM 429 is the time until enough released charges leave the
window; if released charges alone cannot free enough (the app is blocked by requests
still in flight), it is a fixed **5 s** -- the window cannot predict when a request ends.
A request whose lease lapsed while it ran (its replica stopped renewing, and the row was
pruned) is still charged at release: the row is re-written as released.

**Size `max_tpm` for your clients' `max_tokens`.** A request's estimate includes up to
8192 output tokens, and a request whose estimate exceeds `max_tpm` can never fit (429,
`Retry-After: 60`). So an app with `max_tpm` below roughly 8192 + its typical prompt
cannot serve a client that always sends a large `max_tokens` (many SDKs and agents send
the model's full output limit) -- every such request is refused. Raise `max_tpm`, or have
the client send a realistic `max_tokens`.

Why 8192: it bounds how much one request can reserve up front (a client sending
`max_tokens: 1000000` would otherwise fill or "never fit" the minute), while staying above
most real completions; release reconciles to the truth either way.

- **Shared across replicas, survives a restart.** The limiter's state is two tables in the
  deployment's own database (`admission_state`, one lock row per app; `admission_leases`,
  one row per admitted request), so N API replicas enforce one limit, not N. Each
  admission is one transaction whose first statement locks the app's row, so two replicas
  can never both take the last slot. `max_rpm` moved onto this store; its semantics are
  unchanged.
- **Every admitted request counts** toward RPM, including one refused later (by the
  daily budget, the gate, the router). Its TPM charge follows the rules above.
- **Where it runs.** After the token is authenticated and scoped, before the daily budget,
  alias resolution and the gate. The admission estimate is RouteForge's own count of the
  request as received (message text and `name` / `tool_call_id` + replayed tool-call arguments + tool schemas + `tool_choice` + serialized `response_format` and `stop`): local
  arithmetic, nothing leaves the process (CLAUDE.md rule 1).
- **Concurrency slots are leases.** A slot is released on every exit path -- a served
  answer, any error, a client disconnect, the end of a stream however it ends. As a
  backstop each slot has a 60 s lease that the replica holding it renews every 20 s; a
  crashed replica's slots expire within 60 s. No slot is renewed past 1 hour.
- **Limits are whole numbers up to 2147483647** (the column is a 32-bit INTEGER; a larger
  value is a 422).
- **Fail closed.** If the limiter's store errors, a request for an app with a limit set is
  refused: 503 `admission_unavailable`, `Retry-After: 5`. An app with no limit never
  touches the store, so a DB outage changes nothing for it here.
- **Visible.** A refusal writes a content-free `rejected` usage row with `reason:
  rate_limited` (in the console's rejections view) and increments
  `routeforge_admission_rejected_total{limit="rpm"|"tpm"|"concurrency"|"unavailable"}`.
- **Known gap.** A served (`ok`) usage row carries the final answer's tokens, so a request
  that failed over or escalated is reconciled to the final call's tokens only.

### Per-credential spend cap -- `max_spend_usd` on a token (B82)

Not an app-policy field: a cap on **one API token**, set when it is issued
(`POST /admin/applications/{id}/tokens` with `max_spend_usd`, by an admin or the app's
service credential; console **Access → spend cap**). The token may spend at most that much
USD over its lifetime. A harness that mints one token per attempt gets that attempt's model
budget enforced at the gateway. RouteForge keeps no task or trajectory budget.

- **Value.** A finite amount, `0 < max_spend_usd ≤ 1 000 000`; anything else is a 422.
  Fixed at issue: to change a cap, issue a new token and revoke the old one. `null` (the
  default) = no cap, and the request path is exactly as before (no ledger access).
- **Reserve, then settle.** Before a capped request is dispatched, RouteForge reserves its
  **worst case**:
  `N × (P × max_input_price + O × max_output_price) / 1e6`, where
  `N = 1 + routing.max_failover_attempts + routing.max_escalations` (every backend call one
  request can make; 4 by default), `P` the admission prompt estimate (RouteForge's own
  count of every client field sent upstream -- message text and `name` / `tool_call_id`,
  replayed tool calls, tool schemas, `tool_choice`, serialized `response_format` and
  `stop` -- or the calibrated one under `cost_estimate_stance: calibrated`), `O` the
  **larger** of the client's `max_completion_tokens` and `max_tokens` when both are sent
  (either may be the one the backend honours), else **32 768**, and the prices the highest over
  the endpoints the request could reach (the pinned model, else the pool narrowed by the
  app's allowed models/providers/tiers and `onprem_only`). The request is admitted only if
  settled spend + every in-flight reservation of the token + this worst case fits the cap,
  so concurrent requests on one token cannot overshoot it together, on any replica.
  When the request ends, however it ends, the reservation is replaced by what was metered:

  | the request | keeps |
  |---|---|
  | served, with tokens | its metered `cost_usd` (a $0 endpoint stays free) + the unmetered calls before the served one (below) |
  | served, 0 tokens, not a semantic-cache hit | the full reservation (the meter's stash failed: a served call is never free) |
  | a semantic-cache hit | its metered cost (normally $0) |
  | refused before any dispatch | its metered cost (normally $0; a content-guard call is kept) |
  | failed / cancelled / refused after a backend call | max(metered + the unmetered calls, one floor) |
  | no usage row although a backend call started | the full reservation |

  **Unmetered calls** (the gateway meters only a call that returns): a call cancelled in
  flight (client disconnect) or that failed after the request went out (5xx, read
  timeout, anything unproven) has an unknown output cost and keeps one full **attempt**,
  `(P × max_input_price + O × max_output_price) / 1e6`; a call whose failure shows nothing
  was generated (never connected, a 4xx refusal -- B147's classification) keeps the
  **floor**, `P × max_input_price / 1e6`. A real-token stream that ends without its
  terminal usage chunk (cancelled, closed mid-stream, failed) keeps one full attempt **in
  place of** its partial estimate (or the estimate, if higher), never both. These hold
  even when the request then ends in a refusal (e.g. an output-guard block after a
  failover). A reservation whose replica died is settled at its full amount when its
  60 s lease lapses.
- **Also reserved.** A stream in `stream_unverified` / `incremental_verify` reserves
  `N + 1` attempts (it may fall back to the buffered pipeline). A guarded app adds the
  content guard's worst case, from the real call shape: per model layer that applies (the
  classifier and the judge on the input, the classifier again on the output under
  `check_output`), the guard's own chunks of the text it will scan (the scanned messages
  plus the tools / `response_format` definitions, separators included, cut into
  `content_guard_max_scan_chars` slices with 512 characters of overlap, at most
  `content_guard_max_chunks`; the output check's answer is not known yet, so any output bound > 0
  reserves `content_guard_max_chunks` output calls of `content_guard_max_scan_chars` × 4
  bytes each), each priced at (chunk tokens + the layer's fixed prompt template
  -- the judge's policy included -- + the output check's context tail) at that model's
  input price, plus 64 output tokens per chunk at its output price; 0 for an unguarded
  app. A request no model can serve still reserves the guard (it runs before routing
  refuses), at the highest configured guard price. If any guard call was dispatched and
  then timed out, was cancelled, or failed after it may have been billed, settlement keeps
  the larger of the metered guard spend and the **whole** guard part of the reservation.
- **A true upper bound on text.** For the credential worst case only, every client text
  the backend or the guard is sent -- message content, `name`, `tool_call_id`, replayed
  tool calls, tool schemas, `tool_choice`, `response_format`, `stop`, and each guard chunk
  as the exact messages sent for it (judge prompt, classifier template, neutralisation
  included) plus each message's role and 8 tokens of framing per message, tool call and
  tool definition -- is counted at its **UTF-8 byte length**: a BPE token is at least one byte,
  so this cannot undercount (CJK, emoji, any script). The prompt part is the larger of
  that and the shared estimate. Cost of this choice: for English text a capped token
  reserves up to ~4× more than the shared `len // 4` estimate, so near its cap it admits
  fewer concurrent requests; settlement still charges only what was metered. The shared
  estimate behind `max_tpm` and `cost_estimate_stance` is unchanged (it is reconciled at
  release).
- **A guard that ran is settled at what it metered.** When no model was called and no
  usage row exists (the guard allowed, then a refusal that writes no row of its own; or the
  guard metered $0, so no row was needed), settlement keeps the guard spend the request
  metered -- $0 for a guard that billed nothing. It keeps the whole guard part of the
  reservation only when the guard's cost is unknown (a timed-out, cancelled or failed
  call) or a usage-row write was swallowed, since the missing row may be the one that
  carried the spend.
- **Known limits.** The 32 768-token output bound is RouteForge's reservation bound only;
  it is not forwarded upstream as `max_tokens`, so a client that sends no cap can, once,
  overshoot by what the backend generates past it. Hidden reasoning tokens of an abandoned
  stream are not counted (the attempt rule covers them only when the stream ended without
  its terminal chunk). A stream disconnect may over-charge (one full attempt, the safe
  direction). Under `cost_estimate_stance: calibrated` the prompt part of the worst case
  is the calibrated estimate, which can be lower than RouteForge's own count. B59's
  `max_tpm` admission charge still prefers `max_completion_tokens` when both caps are
  sent; it is reconciled to the metered tokens at release.
- **Refusal.** 429 `insufficient_quota` (`type: insufficient_quota`; the OpenAI SDK raises
  `RateLimitError`). When waiting cannot help (the cap is spent, or this request's worst
  case alone exceeds what is left -- send a smaller `max_tokens`) the response carries
  `x-should-retry: false` and no `Retry-After`; when only the token's in-flight requests
  stand in the way, `Retry-After: 5`. A `rejected` usage row with reason `credential_cap`,
  and `routeforge_admission_rejected_total{limit="credential_spend"}`.
- **Fail closed.** If the ledger or the registry cannot be read for a capped token: 503
  `admission_unavailable`, `Retry-After: 5`.
- **Visible.** Every token in `GET /admin/applications[/{id}]` carries `max_spend_usd`,
  `spent_usd` (settled) and `reserved_usd` (in flight).
- **Self-read (B154).** The token itself — with no admin session — reads its own
  `max_spend_usd`, `spent_usd`, `reserved_usd` and `remaining_usd` (cap − spent −
  reserved, floored at 0; `null` with no cap) from `GET /v1/token`, the same ledger figures
  the admin view shows. It describes the calling token only, is authenticated and fails
  exactly like `/v1/chat/completions` (401), and is not a model request: no admission
  charge, no usage or `routing_outcomes` row. The token's workload and alias scope are not
  returned (its `name` is — keep labels the holder must not see out of it); a service
  credential gets `403 service_credential_not_a_token`. Known behaviour: an uncapped token
  reports `spent_usd` 0 (not metered); calls are not throttled, read the database each time
  and stamp `last_used_at`. See
  [`api-reference.md`](api-reference.md#get-v1token-b154).
- **Order.** After B59's app admission, before the daily app budget.

### `cost_estimate_stance` -- conservative or calibrated (B64)

`conservative | calibrated`; `null` = `conservative`, today's behaviour: the per-request
budget check and the `max_tpm` charge size the prompt with RouteForge's own count (`len //
4`), which runs ~1.5x what vLLM bills on English prose.

`calibrated` sizes it from the measured ratio **for this application on this endpoint**,
from the application's own served rows only (no other tenant's traffic moves its
estimate). For an (app, endpoint) with at least 20 served rows of at least 256 RouteForge
tokens (from its most recent 500 served rows in the last 30 days; a NULL `cache_hit` counts
as not a hit), the estimate is `ceil(a × rf) + b`: `a` is the **largest**
backend/RouteForge ratio over those rows, `b` the most any served row still exceeds
`ceil(a × rf)` by (chat-template overhead on tiny prompts). So it is never below what the
backend counted on any of the app's served requests -- within two clamps: `a` is kept in
[0.5, 4.0] (calibration never more than halves an estimate; one pathological row, e.g. an
image-heavy prompt the text count cannot see, cannot make every estimate absurd) and `b` in
[0, 1024] tokens. Where a clamp binds, that kind of request can be under-estimated. `a` is
not capped at 1.0: where the backend counts more, the calibrated estimate is higher than
the conservative one. An (app, endpoint) without enough rows stays conservative.

- The **budget check** prices each candidate at its own endpoint's estimate.
- The **`max_tpm` charge** happens before routing, so it takes the largest estimate over the
  endpoints the request could reach: the pinned or aliased model, else the known pool
  narrowed by `allowed_models`. Any uncalibrated one in reach means RouteForge's own count.
- Each replica rebuilds the calibration from `routing_outcomes` at startup and every
  5 minutes. `GET /admin/usage/token-ratio` (read-only) shows the per-endpoint aggregate
  across apps and the per-app numbers serving uses; the offline outcome report shows the
  per-endpoint table.
- The policy simulator replays budgets at the conservative estimate.

### `monthly_budget_usd`

A monthly spend budget in USD, `> 0` when set (0 or negative is a 422); `null` (or `reset: ["monthly_budget_usd"]`) means none. **Display only.** The Metrics tab shows month-to-date spend against it with a month-end forecast and a risk band; it never blocks a request (the daily cap, `max_spend_usd_per_day`, is the only spend limit that does) and it is not part of `app_policy_version`, so setting it changes nothing about routing or the policy certificate.

## Manual DB migration for already-deployed databases

RouteForge has no migration tool — `Base.metadata.create_all` (SQLAlchemy) only creates
*missing* tables at boot; it never `ALTER`s an existing table to add a new column (see
`docs/guides/onboarding-models.md` §(f) for the same pattern with an earlier column addition).
`pii_detection` and `stream_mode` are two new nullable columns on the existing
`app_policies` table (confirmed against `app/apps/models.py:AppPolicy`:
`String(16)` / `String(24)` respectively). A **fresh** database picks these up
automatically via `create_all`. An **already-deployed** SQLite or Postgres database needs
a manual `ALTER` before an operator can set either field — without it, the admin API call
fails with a database error (missing column), not a clean validation error:

```sql
ALTER TABLE app_policies ADD COLUMN pii_detection VARCHAR(16);
ALTER TABLE app_policies ADD COLUMN stream_mode VARCHAR(24);
```

The same applies to every column added since, each nullable and each meaning "inherit
the deployment default" when `NULL`. On a database deployed before the corresponding
release, run whichever it is missing:

```sql
ALTER TABLE app_policies ADD COLUMN pii_entity_denylist JSON;      -- 0.20.x
ALTER TABLE app_policies ADD COLUMN pii_score_threshold FLOAT;     -- 0.20.x
ALTER TABLE app_policies ADD COLUMN pii_exempt_patterns JSON;      -- 0.22.0
ALTER TABLE app_policies ADD COLUMN policy_mode VARCHAR(16);       -- policy_mode release
ALTER TABLE app_policies ADD COLUMN max_cost_usd_per_request FLOAT; -- 2026-09-15
ALTER TABLE app_policies ADD COLUMN model_input VARCHAR(16);       -- 2026-09-18 (P1a)
ALTER TABLE app_policies ADD COLUMN client_output VARCHAR(16);     -- 2026-09-18 (P1a)
ALTER TABLE app_policies ADD COLUMN content_integrity VARCHAR(32); -- 2026-09-18 (P1a)
ALTER TABLE app_policies ADD COLUMN escalate_residency_on_detection BOOLEAN; -- 2026-09-18 (P1a)
ALTER TABLE app_policies ADD COLUMN allowed_regions JSON;          -- 2026-09-19 (P1b)
ALTER TABLE app_policies ADD COLUMN require_no_retention BOOLEAN;  -- 2026-09-19 (P1b)
ALTER TABLE app_policies ADD COLUMN monthly_budget_usd FLOAT;      -- 2026-11-05 (metrics slice 4)
ALTER TABLE app_policies ADD COLUMN tool_args_min_score FLOAT;     -- 2026-11-11 (B69)
ALTER TABLE app_policies ADD COLUMN risk_min_score FLOAT;          -- unreleased (B122)
ALTER TABLE app_policies ADD COLUMN adaptive_routing VARCHAR(16);  -- 2026-11-13 (B108)
ALTER TABLE app_policies ADD COLUMN adaptive_routing_sample_rate FLOAT; -- 2026-11-13 (B108)
ALTER TABLE app_policies ADD COLUMN max_tpm INTEGER;               -- 0.50.0 (B59)
ALTER TABLE app_policies ADD COLUMN max_concurrent INTEGER;        -- 0.50.0 (B59)
ALTER TABLE app_policies ADD COLUMN cost_estimate_stance VARCHAR(16); -- 0.50.0 (B64)
ALTER TABLE app_policies ADD COLUMN IF NOT EXISTS reasoning_effort_routing VARCHAR(8); -- unreleased (B81 step 2a)
ALTER TABLE app_policies ADD COLUMN IF NOT EXISTS reasoning_effort_sample_rate DOUBLE PRECISION; -- unreleased (B81 step 2a)
ALTER TABLE app_policies ADD COLUMN IF NOT EXISTS reasoning_effort_workloads JSON; -- unreleased (B81 step 2a)
```

The limiter's two tables (`admission_state`, `admission_leases`, B59) are new and are
created by `create_all` at boot.

(Postgres: `DOUBLE PRECISION` for the `FLOAT` columns, and `IF NOT EXISTS` is safe to add.
`scripts/migrate_app_policies.py` applies all of them idempotently.)

P1b also adds three columns to a **second** table, `onboarded_models` — the endpoint side
of the same feature (what an operator declares about an endpoint, see
[Endpoint data handling](#endpoint-data-handling--region-retention-raw-sensitive-content)):

```sql
ALTER TABLE onboarded_models ADD COLUMN region VARCHAR(64);            -- 2026-09-19 (P1b)
ALTER TABLE onboarded_models ADD COLUMN prompt_retention VARCHAR(16);  -- 2026-09-19 (P1b)
ALTER TABLE onboarded_models ADD COLUMN accepts_raw_sensitive BOOLEAN; -- 2026-09-19 (P1b)
```

P2a (routing signal measurement) adds two more, on `onboarded_models` and on a
**third** table, `usage_records`:

```sql
ALTER TABLE onboarded_models ADD COLUMN price_cached_input FLOAT;   -- 2026-09-19 (P2a)
ALTER TABLE usage_records    ADD COLUMN cached_prompt_tokens INTEGER; -- 2026-09-19 (P2a)
```

- `onboarded_models.price_cached_input` — USD per 1M prompt tokens the endpoint
  served from its own prompt cache. `NULL` means *undeclared*, and undeclared
  bills cached tokens at the full `price_input` rate: RouteForge never invents a
  discount, so no deployment's cost figures move on upgrade. See
  [`docs/guides/onboarding-models.md`](../guides/onboarding-models.md).
- `usage_records.cached_prompt_tokens` — the provider-reported
  `usage.prompt_tokens_details.cached_tokens` for that call, `0` when the
  provider does not report it (indistinguishable from a genuine cache miss).
  Nullable in the model, written as `0` on every new row.

**Tokens and cost on a usage row (B139).** `cost_usd` is always what the request spent on
every paid backend call, including an earlier call that a confidence escalation replaced, plus
any content guard spend. The daily budget and the console's `total_usd` sum `cost_usd` on every
row, whatever its status. The token counts differ by status:

| Status | `prompt_tokens` / `completion_tokens` |
|---|---|
| `ok` | The **final** answer's tokens: the same `usage` the client received. After an escalation, the replaced call's tokens are in `cost_usd` but not in the token counts. |
| `rejected` / `error` / `cancelled` after a model answered | The **sum over every paid backend call** of the request, so the counts match `cost_usd`. No answer reached the client, so no wire `usage` exists to match. |
| Any status, before a model answered | `0`. |
| `error` / `cancelled` for a real-token stream (`stream_unverified`, `incremental_verify`) that ended before its final usage chunk (B146) | An **estimate**, flagged `cost_estimated = true`: the post-compression prompt count the router priced, plus the completion tokens counted as chunks were emitted (reasoning tokens included; B147: the prompt estimate starts when the backend request is dispatched, so a stream whose prompt was sent but never answered is metered too, unless the failure proves the provider never took it; see the table below), priced at the model's registry price. A stream that fails before its first visible token and falls back to the buffered path carries this estimate into that request's row (an `ok` row adds it to `cost_usd` only, like an escalation's replaced call, and is flagged estimated). The backend died, or the client left and the drain never finished, so no provider usage exists. Every other row carries `cost_estimated` false or NULL (provider-reported). `GET /admin/usage` reports the estimated share of `total_usd` as `estimated_usd`. |

**A real-token stream that fails before any chunk (B147).** The prompt estimate (prompt
tokens at the registry price, zero completion, `cost_estimated = true`) is seeded when the
request is dispatched. It is kept or cleared by what the failure proves (class names only, the
cause chain read, "after send" first, `__context__` only when not suppressed; `app/gateway/gateway.py::prompt_may_have_been_billed`):

| Failure before any chunk | Prompt estimate | Why |
|---|---|---|
| Read/write timeout, read/write error, reset, broken pipe, `RemoteProtocolError`, malformed response | Kept | The request went out. |
| The cause chain names `httpx.ConnectError`, `ConnectTimeout`, `PoolTimeout`, `socket.gaierror` (DNS) or `ConnectionRefusedError` | Cleared (`0`) | Never sent. |
| A bare connection error whose original class is lost (for example litellm `APIConnectionError` with no cause) | Kept | Not proven unsent (budget-safe). |
| Local programming error raised before the provider call | Cleared | Never sent. |
| Local error after dispatch (parsing the reply), or from a backend that does not mark dispatch | Kept | The request went out (or may have). |
| 429, any other 4xx, context overflow | Cleared | The provider refused the prompt. |
| 5xx, a bare timeout, anything unclassified | Kept | Not proven unbilled (budget-safe). |

`incremental_verify` has no fallback: its `error` row carries the kept estimate.
`stream_unverified` falls back to the buffered path, which carries the kept estimate into its
single row, so each call is metered once.

`usage_records.reason` (B135, nullable `VARCHAR(32)`) says why a `rejected` row was
rejected. It is a closed enum: `budget`, `content_blocked`, `content_guard_unavailable`,
`pinned_model`, `no_eligible`, `context_overflow`, `verify_failed`. NULL on every other status
and on rows written before the column existed. `scripts/migrate_app_policies.py` adds it.

B50 (published context limits) adds one more column to `onboarded_models`:

```sql
-- 2026-09-22 (B50): where an onboarded model's context window came from
ALTER TABLE onboarded_models ADD COLUMN context_window_source VARCHAR(16);
-- 2026-11-04 (model metrics slice 1): per-lever savings on usage_records.
-- Run before rolling the image; NULL routing_saved_usd marks a pre-change row.
ALTER TABLE usage_records    ADD COLUMN compression_saved_usd DOUBLE PRECISION;
ALTER TABLE usage_records    ADD COLUMN routing_saved_usd DOUBLE PRECISION;
ALTER TABLE usage_records    ADD COLUMN prompt_cache_saved_usd DOUBLE PRECISION;
ALTER TABLE usage_records    ADD COLUMN semantic_cache_saved_usd DOUBLE PRECISION;
-- 2026-10-09 (B72, trajectory envelope). The `trajectory_envelopes` table is new and
-- is created at boot; these three columns are on existing tables.
ALTER TABLE app_policies     ADD COLUMN trajectory_mode VARCHAR(16);
ALTER TABLE routing_outcomes ADD COLUMN trajectory_key VARCHAR(32);
ALTER TABLE routing_outcomes ADD COLUMN inherited_entity_types JSON;
-- 2026-12-24 (B95, governance narrowing): the opt-in, and the hint on the outcome row.
-- NULL everywhere = not opted in / no hint sent.
ALTER TABLE app_policies     ADD COLUMN governance_narrowings JSON;
ALTER TABLE routing_outcomes ADD COLUMN governance_state VARCHAR(64);
ALTER TABLE routing_outcomes ADD COLUMN governance_narrowing JSON;
```

- `onboarded_models.context_window_source` — `"probed"` when the stored value
  is what RouteForge itself would have recorded (the freshly probed
  `max_model_len`, or, when this probe learned nothing, the existing row's
  own already-`"probed"` value), `"operator"` when the submitted value
  differs from that — a human actually changed it — and `NULL` when
  `context_window` itself is `NULL`. Provenance follows the *value*, not
  whether the field was populated, because the console resubmits the whole
  row on every save: keying it on presence would relabel a probed number
  `"operator"` the moment anyone next edits the model. **Run this `ALTER`
  before rolling the image.** What actually breaks on a database still
  missing it: `GET`/`POST`/`PUT /admin/infra/models` call the store directly
  with no exception handling, so onboarding and editing a model surface a
  raw database error (500) until the column exists — the admin API breaks
  loudly. The serving path does not crash: `ModelRegistry.refresh` wraps its
  load in `try/except` and keeps last-known-good, but a freshly rolled
  process has none, so the onboarded pool reads empty and, by the existing
  "no on-prem model onboarded ⇒ derived reject" rule, `onprem_only` requests
  are **rejected**, never silently sent to cloud — apps that permit cloud
  are unaffected. So on-prem serving does stop, but by refusing requests,
  not by 500ing them; the visible error is on the admin API. Same trap the
  last two deploys hit.

> **Deploy note -- model metrics slice 1 (2026-11-04).** Run
> `scripts/migrate_app_policies.py` (or these statements) **BEFORE rolling the
> image**. On an unmigrated DB usage metering, observation flushes, boot seeding
> and the admin usage/outcome reads fail.
>
> ```sql
> ALTER TABLE usage_records         ADD COLUMN compression_saved_usd DOUBLE PRECISION;
> ALTER TABLE usage_records         ADD COLUMN routing_saved_usd DOUBLE PRECISION;
> ALTER TABLE usage_records         ADD COLUMN prompt_cache_saved_usd DOUBLE PRECISION;
> ALTER TABLE usage_records         ADD COLUMN semantic_cache_saved_usd DOUBLE PRECISION;
> ALTER TABLE endpoint_observations ADD COLUMN completion_tokens INTEGER;
> ALTER TABLE routing_outcomes      ADD COLUMN route_reason VARCHAR(16);
> ```

> **Run `scripts/migrate_app_policies.py` before rolling any new image.** It
> covers **every** column added to an existing table after that table's first
> release (all tables in `app/apps/models.py`), plus the later-added indexes
> (`CREATE INDEX IF NOT EXISTS`, `CONCURRENTLY` on Postgres). It is idempotent --
> it skips an absent table, a column that exists and an index that exists -- and
> runs one transaction per table. `tests/test_migration_completeness.py` fails
> when a model column is neither in the frozen original set nor listed in the
> script, so it stays complete; the per-feature `ALTER` notes below are history.
> **Run it against a restored Postgres snapshot first; the Spark and DGX both run
> Postgres.**

> **Upgrade order for the five P1b columns (2026-09-19): migrate first, then roll the
> image.** Run these five `ALTER`s — or `scripts/migrate_app_policies.py`, which now
> covers both tables and is safe to run repeatedly — **before** rolling any image built
> from the P1b branch. The new image reads `allowed_regions` / `require_no_retention` on
> every policy lookup and the three `onboarded_models` columns on every registry refresh,
> so on a database missing them the failure is a raw DB error, not a clean 422. The old
> image never references them, so applying the `ALTER`s early is always safe.
>
> **No backfill, and no behavior change for existing rows.** All five are nullable with
> no default, so every existing row gets `NULL`. On `app_policies`, `NULL` means *no
> constraint* — `allowed_regions` NULL is "no regional requirement" and
> `require_no_retention` NULL reads as `false`. On `onboarded_models`, `NULL` means
> *undeclared*, which resolves to `unknown`, and an `unknown` endpoint is only ever
> excluded for an application that declared a matching requirement. So after this
> migration **every existing application routes to exactly the endpoints it routed to
> before**, and nothing changes until an operator sets a declaration or a requirement.

> **Upgrade order for the four P1a data-handling columns (2026-09-18): migrate
> first, then roll the image**, same as `max_cost_usd_per_request` above. These
> four are added by Task 2 of the policy-compiler-p1a plan (`app/policy/compile.py`)
> with NO behavior wired to them yet — they add no new decision path on their own —
> but a later task's `AppPolicyView`/`compile_policy` reads them on every policy
> lookup, so on a database without them the same `500` failure mode applies once
> that task's image rolls. Run these `ALTER`s (or `scripts/migrate_app_policies.py`,
> updated with the same four columns) before rolling any image built from a commit
> that reads them. All four are nullable with no default; every existing row gets
> `NULL`, which is "inherit" for each axis, so this migration alone changes no
> app's effective policy.

> **Upgrade order for `max_cost_usd_per_request` (2026-09-15): migrate first, then roll
> the image.** Run this `ALTER` (or `scripts/migrate_app_policies.py`) **before** rolling
> out the new image. The new image reads this column on every policy lookup, so on a
> database without it **every authenticated request fails with `500`** — not just admin
> writes — until the column exists. The old image never references the column, so
> applying it early is safe.

> **The console does not exempt you from this.** Since `ui:0.17.0` the Settings tab
> offers a control for every one of these fields, and it writes through the same
> `PUT /admin/applications/{id}/policy`. On a database missing the column, saving from
> the console fails the same way as `curl` — with a database error rather than a clean
> validation message. Run the `ALTER`s first.

`policy_mode` is `NULL` for every existing row, which inherits
`serving.policy.default_policy_mode` — `enforced` on a deployment that has not changed
it. So no existing application's protection posture moves as a result of the upgrade.
Run the `ALTER` **before** rolling the new image, not after: the old image never
references the column, so it is safe to apply early, while the new admin API errors with
a raw database error (not a clean 422) if an operator sets `policy_mode` before the
column exists.

Both are nullable with no default — existing rows get `NULL`, which is exactly "inherit
the deployment default" for both fields, so this is safe to run against a live database
with existing applications and does not change behavior for any app until an admin
explicitly sets a value. Works unmodified on both SQLite and Postgres (SQLite ignores the
`VARCHAR` length but accepts the syntax; Postgres enforces it).

Run it once per already-deployed environment (DGX, PCAI, any customer install predating
this change) before rolling out this version, or the first admin write attempting to set
either field will fail with a raw DB error instead of a 422.

### Pre-roll audit: `policy_mode: passthrough` rows that also set `pii_detection`

**Do this BEFORE rolling any image built from the policy-compiler-p1a branch.** It is a
read-only audit, not a migration, and it is the one behavior change in that branch that
can affect an application already in a deployed database.

Until now, `policy_mode: passthrough` forced the null detector *whatever* the app's own
`pii_detection` said. The two axes are independent under the compiler: an app that
**names** a detector now gets it. `passthrough` still means the app's data is untouched —
both `model_input` and `client_output` stay `raw`, so nothing is redacted to the model or
to the client — but **detection runs again**, and detection feeds the declared cross-axis
rule.

The admin API validated `policy_mode` and `pii_detection` independently and never
cross-checked them, so rows in this shape can exist and were accepted at write time. Find
them:

```sql
SELECT application_id, residency, policy_mode, pii_detection, stream_mode, capture_io
FROM   app_policies
WHERE  policy_mode = 'passthrough'
  AND  pii_detection IS NOT NULL;
```

(If the deployment sets `serving.policy.default_policy_mode: passthrough`, widen it to
`WHERE (policy_mode = 'passthrough' OR policy_mode IS NULL) AND pii_detection IS NOT NULL`
— a `NULL` `policy_mode` inherits that default and is just as affected.)

For every row returned, after the roll a request whose content trips a
`config/policy.yaml` `sensitivity_rules` entry can now:

| Consequence | What the operator sees |
|---|---|
| **Residency raised to `onprem_only`** by the rule | cloud providers drop out of `allowed_providers` for that request |
| **A derived reject** if that app has no healthy on-prem model | `onprem_only` with an empty candidate set is rejected, never silently sent to cloud — the correct behavior, but it is a *new* rejection for this app |
| **`require_verification` set** | step 9 runs the full verification path |
| **`stream_unverified` floored** | the request falls back to `verified_then_stream` (`StreamFallback`); real token streaming stops for those requests |
| **Semantic-cache bypass** | a restricted/high-risk classification bypasses the cache, so cached-hit rate drops |
| **`detected_entities` populated** | entity *types* appear on the response `policy` block and on the trace (values never do) |

None of these weakens anything — every one is a *tightening*, and the change exists
because the old behavior was the counterexample `CE-3` ("selecting `passthrough` silently
disabled placement escalation for a detected SSN"). But an app that was quietly running
with escalation disabled may start being rejected or stop streaming, so audit before the
roll rather than diagnosing it afterwards.

**If a row should keep the old behavior**, set its detector off explicitly — this is the
configuration that has always meant "scan nothing", and it is unchanged by the compiler:

```sql
UPDATE app_policies SET pii_detection = 'off'
WHERE  policy_mode = 'passthrough' AND pii_detection IS NOT NULL;
```

Do that per application after confirming with its owner, not as a blanket statement:
setting `pii_detection` on a `passthrough` app was previously inert, so some of those
rows are an operator's *intent* that never took effect, and this change grants it.

Rows with `policy_mode = 'passthrough'` and `pii_detection IS NULL` are unaffected: the
preset still resolves detection to `off`, which is exactly what they do today.

## Per-app Langfuse project provisioning (B15(c))

Opt-in, deployment-wide, in `config/serving.yaml` → `observability.langfuse` (serving owns
`observability`, so these keys pass the one-owner-per-concern lint):

| Key | Default | Meaning |
|---|---|---|
| `provision_projects` | `false` | Enables `POST /admin/applications/{app_id}/langfuse/provision` and the console's **Create a project for this app** button (step 4 Telemetry). Needs `enabled: true` (`LANGFUSE_PROVISION_WITHOUT_LANGFUSE`). |
| `provision_on_create` | `false` | Also provision when an app is created (`POST /admin/applications`). Needs `provision_projects` (`LANGFUSE_PROVISION_ON_CREATE_WITHOUT_PROVISION`). |
| `org_public_key_env` | `LANGFUSE_ORG_PUBLIC_KEY` | **Name** of the env var holding the organization-scoped public key. Never the key itself (`LANGFUSE_ORG_KEY_ENV_INVALID`). Only the named variable is read. |
| `org_secret_key_env` | `LANGFUSE_ORG_SECRET_KEY` | Same, for the organization-scoped secret key. |

Helm: `langfuse.provisionProjects`, `langfuse.provisionOnCreate`, `langfuse.orgPublicKeyEnv`,
`langfuse.orgSecretKeyEnv` (both charts); set the key pair through `extraEnv` with
`valueFrom.secretKeyRef`.

**Langfuse requirement.** Provisioning uses Langfuse's Organization Management API
(`GET /api/public/organizations/projects`, `POST /api/public/projects`,
`POST /api/public/projects/{id}/apiKeys`), which on self-hosted Langfuse is an **Enterprise
Edition** feature (`LANGFUSE_EE_LICENSE_KEY` on web and worker). On OSS Langfuse every call
returns 403 and the action reports it; use the manual `PUT .../langfuse` path instead.

**`POST /admin/applications/{app_id}/langfuse/provision`** (admin session):

| Result | When |
|---|---|
| `409` | the switches are off (`enabled` and `provision_projects`) — no Langfuse call; or the app has a *partial* credential set (complete or remove it first) |
| `200`, `created: false` | the app already has its own complete credentials, operator-entered or earlier provisioned. They are never overwritten; no Langfuse call |
| `503` | the named org-key env var(s) are unset (the detail names them) — no Langfuse call |
| `422` | the app id is shorter than 3 characters (Langfuse project names are 3–60) — no Langfuse call; attach a project by hand |
| `502` | Langfuse refused, was unreachable, or returned a malformed body; the detail is content-free (status code, project id). **Nothing is stored** |
| `409` `credentials_changed_during_provision: …` | credentials were stored for the app (a manual `PUT`, or a provision on another replica) while this provision was talking to Langfuse. **Those credentials are kept**; the detail names the key id and project of the key this call minted, which is now unused — revoke it in Langfuse |
| `200`, `created: true` | project created (or, `reused_project: true`, found from an earlier half-finished attempt) and a fresh project key stored |

The response is the app record plus `langfuse` (the same non-secret summary as
`GET .../langfuse`), `created` and `reused_project`. **The secret key is never returned** —
not even once — and never logged; it is stored with `encrypt_secret` in
`langfuse_secret_key_enc`, exactly like manually entered credentials, with `langfuse_host` set
to the host the project was created on (`observability.langfuse.host`).

- **Naming:** the project is named after the app **id** (content-free; the free-text app name
  is never sent), shortened deterministically past 60 characters, with metadata
  `routeforge_app` (the id) and `routeforge_app_created_at` (the app's creation time, UTC
  seconds). A project tagged with the same id but a different creation time belongs to an
  earlier, deleted app whose id was reused; it is refused (`502`), never attached.
- **Idempotent at Langfuse too:** a project tagged for *this* app (same id and creation
  time), left by an attempt that failed while minting the key, is reused instead of
  duplicated. Older 3.x without the list endpoint get no reuse.
- **Concurrency.** The credential write is one conditional `UPDATE` that applies only while
  all four credential columns are empty, so nothing that committed first is ever
  overwritten (the loser gets the `409` above). Provision calls for one app are serialised
  within one API process (an in-process lock), so a double-click creates one project.
  Across replicas this is best-effort: two simultaneous calls on different replicas can
  each create a project — Langfuse's name check is check-then-act, not a unique index — and
  one is left unused. It holds no traces; delete it by hand.
- **On create:** with `provision_on_create`, the create response carries
  `langfuse_provisioning: {status: created | existing | failed, detail?}`. A failure never
  fails the create.
- **Failure ⇒ shared project, fail-closed.** With nothing stored, `load_app_langfuse` is
  `None`: `capture_io: full` stays refused (`CAPTURE_FULL_NEEDS_OWN_PROJECT`) and
  `resolve_capture_io` steps a stale `full` down to `redacted`. The shared project never
  receives raw I/O (rule 2 unchanged).
- **HTTP:** 5 s connect / 10 s per phase, 30 s total, no redirects, bodies over 4 MiB
  refused.
- **Deprovision is manual.** RouteForge never deletes a Langfuse project or key: a project
  holds the app's traces (and training data). `DELETE .../langfuse` only forgets the
  credentials locally. To retire a project: export what you need, then in Langfuse
  (Organization → Projects; find it by the `routeforge_app` metadata or the app id name)
  revoke its RouteForge key (note `routeforge:<app_id>`) and delete or archive the project.

