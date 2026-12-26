# Governance interface: what RouteForge offers an external controller

> **Status: owner-approved 2026-12-26; first-harness sign-off pending (B94).** The narrowing
> hint (B95) and the evidence fields (B96) described here are implemented and tested. The
> forecast (B97) is built (§3). The names and meanings in §1 and §2 are **frozen**: a rename
> or a change of meaning is a breaking change. Announce it to known readers before it ships
> (see §2, "Known readers"). The first consuming harness may still ask for additions before
> it signs.

## 0. Scope

Some calling applications run their own governance controller. For example, an agent
harness that moves a task between states such as Stable, Meta-cognitive, Assisted and
Regulated, and tightens what the task may do as it moves. This document says what
RouteForge offers that controller:

1. a way to **narrow** one call (§1),
2. **evidence** about each call that only the gateway has (§2),
3. a **forecast** of what a narrowing policy would do to an app's traffic (§3),
4. answers to **two** of the controller's design questions (§4).

It says nothing about how the controller works. The following stay with the calling
application:

- the task state machine
- holds, approvals and human review
- tool gating
- bounded recovery
- domain anchors and their replay
- task identity
- task budgets

RouteForge builds none of them. A capability is RouteForge's only if it needs the
per-call policy context or produces the gateway's audit record.

## 1. The narrowing hint

### 1.1 Header

```
x-routeforge-governance: state=<label>[, <narrowing>]*
```

| member | required | values |
|---|---|---|
| `state=<label>` | yes | 1-64 chars, first a letter, then `A-Z a-z 0-9 . _ : -`, **at most 4 digits in total** (a state name, never an identifier). Recorded after being redacted once, in the gate, with the request's own detector (the app's custom recognizers included) and cut to 64 characters; the response, the outcome row, the trace and `request_policy_version` carry that one value. When no detector runs for the app (detection off and nothing needs one) it is recorded as the grammar admits it -- client metadata, not scanned. The controller's own state name. RouteForge **records it and does not verify it.** Do not put personal data in it. |
| `placement=onprem_only` | no | The only accepted value: the call runs on an on-prem endpoint or is rejected. |
| `max_tier=<tier>` | no | `cheap`, `mid` or `frontier`. No candidate above this tier. |
| `require_verification` | no | A flag. Step 9 verifies the complete answer, and streams are floored to `verified_then_stream`. |
| `no_cache` | no | A flag. The semantic cache is skipped, both lookup and store. |

- Members are separated by commas, with optional spaces.
- The whole value is at most 256 characters.
- The header may be sent at most once.
- Each narrowing appears at most once, in any order.

### 1.2 It can only narrow

The hint is a **second declared, raise-only cross-axis input**, beside `config/policy.yaml`'s
`sensitivity_rules` (CLAUDE.md rule 2a names the rules as the declared cross-axis path; the
hint follows the same contract: declared, raise-only, placement only, named on the response
and trace). When it requests placement it is recorded in `cross_axis_rules_fired` as
`governance:placement`. CLAUDE.md rule 2a names it as the second of exactly two declared
cross-axis paths.

Each narrowing reuses a mechanism RouteForge already enforces. None of them widens
anything, so **a client that lies can only restrict itself**.

- **`placement`** raises residency with the same raise-only operator as `sensitivity_rules`
  (CLAUDE.md rule 2a, the declared cross-axis path). Cloud candidates are removed before
  the router scores anything (rule 3), so the restriction holds on every path that reads
  the context: routing, failover, the circuit breaker, streaming, and the semantic cache's
  eligibility re-check. It is named `governance:placement` in `cross_axis_rules_fired`, and
  in `placement_sources` when it moved placement.
- **`max_tier`** is a feasible-set stage that runs before scoring. It never lowers the risk
  floor (rule 8). When the floor is above the cap, the call is **rejected** with a
  conflicting core `{governance_max_tier, risk_floor}`. It is never served below the floor
  and never lifted past the cap.
- **`require_verification`** sets the same flag a sensitivity rule sets.
- **`no_cache`** is a cache-bypass reason (`governance_no_cache`).
- **No protection axis moves.** `model_input`, `client_output`, `capture_io`,
  `pii_detection`, `content_integrity`, `stream_mode` and `tool_args_min_score` compile
  exactly as without the header. This is checked by a property test over the whole
  vocabulary (`tests/test_governance_narrowing.py`).

There is no "hold" narrowing. A task the controller has stopped simply does not call.

### 1.3 Opt-in, and what a bad value does

An operator opts an application in with `governance_narrowings` (admin API, console Step 5;
`docs/reference/per-app-config.md`).

| app setting | header absent | header present |
|---|---|---|
| `null` (default) | unchanged | `422 governance_hint_not_permitted` |
| `[]` | unchanged | state recorded; any narrowing gets `422 governance_hint_not_permitted` |
| e.g. `["placement", "no_cache"]` | unchanged | those narrowings applied; any other gets `422 governance_hint_not_permitted` |

An unparseable header is `422 invalid_governance_hint`. "Unparseable" covers:

- an empty value
- an unknown, duplicate or missing key
- a bad label or value
- a flag with a value
- a value over 256 characters
- the header sent twice

All refusals use the OpenAI error envelope and are not metered. **Fail closed:** a hint is
never dropped, ignored or partly applied. The error message never echoes the value.

### 1.4 What is recorded

When a hint was accepted, the record is made in three places:

- **The response `policy` block and the trace:**
  - `governance_state` (trace: `sp.governance_state`)
  - `governance_narrowing`, the canonical requested narrowings, for example
    `["placement=onprem_only", "max_tier=mid"]` (trace: `sp.governance_narrowing`,
    comma-joined)
  - `request_policy_version`, which is a hash of `app_policy_version` together with the
    hint
- **`routing_outcomes`**, on served and refused rows alike:
  - `governance_state`
  - `governance_narrowing`

`app_policy_version` is unchanged, because it is per-app. A request without the header
carries none of these keys. What is recorded is what was **requested**. Whether placement
actually moved is in `placement_sources`.

## 2. The evidence contract

These are the per-response fields a controller can read on the `policy` block. Each is
also on the trace with an `sp.` prefix. All are content-free: enums, counts, hashes and
entity **types**, never values or text.

**Deterministic** means the field is a fact about what the gateway did, and the same
inputs give the same value. **Estimated** means it is a model of something the gateway
cannot observe exactly.

| field | meaning | kind |
|---|---|---|
| `placement`, `placement_sources` | resolved residency and what raised it | deterministic |
| `cross_axis_rules_fired` | sensitivity rules and `governance:placement` that fired | deterministic |
| `detected_entity_types`, `inherited_entity_types` | entity types the detector found, and types carried from the trajectory | deterministic given the detector. The detector itself is statistical (Presidio scores), so "not detected" is not "absent". |
| `model_input_mode`, `client_output_mode`, `telemetry_io_mode`, `detection_mode`, `content_integrity_mode`, `stream_mode` | the compiled protection posture, and the detector that actually ran | deterministic |
| `content_guard_*` | content-guard mode, verdict, layers, would-block | deterministic record of a classifier's output. The classifier is a model. |
| `checks.chosen_in_eligible_set`, `checks.fallback_in_eligible_set` | the served model came from this request's own eligible set | deterministic |
| `verification_verdict` (B96) | `not_required`, `verified`, `failed`, `waived_stream` or `incremental` | deterministic. `verified` means the step-9 checks passed, not that the answer is correct. |
| `failover_attempts` (B96) | backend calls that failed before the served one | deterministic |
| `backend_error_kinds` (B96) | one closed kind per failed call, in order: `timeout`, `connect`, `http_429`, `http_4xx`, `http_5xx`, `context_overflow`, `local_error` or `other` | deterministic |
| `scoring` | the chosen candidate's four scoring terms and where each came from | the record is deterministic. The terms are estimates (`measured` signals, `tier_default` or `neutral`). |
| `quality_floor` | the B80 decision | deterministic decision over an estimated (calibrated) quality bound |
| `app_policy_version`, `routing_policy_version`, `endpoint_registry_version`, `request_policy_version` | content hashes of what the decision rested on | deterministic |
| cost and token fields | per-call spend | estimated before the call, reported by the provider after it |

These are not offered:

- answer quality
- whether the model "knew" the answer
- task-level outcome

RouteForge sees one call at a time. A live SSE stream carries no `policy` block. A
streaming controller reads the evidence from the request record (`/api/requests/{id}`)
or the trace.

### Known readers (2026-12-26)

DevFoundry stores three §2 fields verbatim from `GET /admin/outcomes/export`:
`routing_policy_version`, `app_policy_version` and `endpoint_registry_version`. HarnessLab
also carries `routing_policy_version` through its records. Neither parses or compares
these values. A rename would silently blank their columns, so tell DevFoundry before
changing any of them. Neither DevFoundry nor HarnessLab sends the §1 header.

## 3. The forecast (B97)

`scripts/policy_simulate.py` takes a scenario of the form "calls matching X carry
narrowing Y" (`--match-app`, `--match-state`, `--match-workload`, `--match-share`,
`--narrow`, or `--narrowing-scenario FILE`; `docs/reference/policy-simulator.md` §13). X
is the recorded `routing_outcomes.governance_state` (exact or glob), an app, a workload, or
a declared share of the calls before any state is recorded. Y is any narrowing in §1. The
replay also honours the hint each recorded call carried.

- **What it predicts, with bootstrap ranges under `--uncertainty`:**
  - routes moved, by endpoint and tier
  - new rejections, with their conflicting cores
  - on-prem load per endpoint (calls, tokens)
  - cost
- **What it does not predict:** how the controller's trajectory would change. A narrowed
  call might make the task take more steps, or reach a different state. The forecast is a
  **fixed-feature replay**, and the report says so: each recorded call is re-decided under
  the new policy, and nothing else changes. Replaying anchors over task trajectories is the
  harness's job. It does not check the app's opt-in, and it says nothing about quality.

## 4. The two proposal questions RouteForge answers

1. **Which gateway signals are deterministic and which are estimated?** See the table in
   §2.
2. **Is local-only recovery required?** RouteForge guarantees the narrowing. A call with
   `placement=onprem_only` runs on-prem or is rejected, on every path, with no
   exceptions. **The application decides when to ask for it.** RouteForge does not infer
   a controller state from traffic.

Every other question in the proposal belongs to the harness. That includes when to
change state, what counts as recovery, and how long a hold lasts.

## 5. Sign-off

| role | name | date |
|---|---|---|
| RouteForge owner | Mani Malarvannan | 2026-12-26 |
| First consuming harness | _pending_ | |
