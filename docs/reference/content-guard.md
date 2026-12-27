# Content guard: per-app request and answer blocking

The content guard is an optional, per-application check that can **refuse a request
before any model sees it** (step 2): a request that asks for something the customer's
policy forbids, or that carries a prompt-injection or jailbreak attempt. An app can also
opt in to a second check on the model's **answer** in step 9 (`check_output`, see
[Checking the answer](#checking-the-answer)). Without the guard RouteForge never blocks on
what a request asks or what the model says; it redacts PII and tightens placement, and any
refusal comes from the backend model.

It is **off unless configured**. An app with no `content_guard` runs no check, makes no
model call, adds no latency and emits no guard record; its only visible difference is
six certificate keys: four reading `off` / `skipped` / `""` / `false` and the two answer-check
keys reading `skipped` / `false`.

`content_guard` is a **protection axis** (CLAUDE.md rule 2a). It never reads or moves
placement, and placement never changes it. The `policy_mode` presets do not set it:
`passthrough` leaves the guard exactly as configured. There is no deployment default,
ceiling or preset in this version: each app that wants a guard carries its own complete
config. The per-app config reference has the field row, the PUT/`reset` rules and the
error codes: [`per-app-config.md`](per-app-config.md#content_guard----block-disallowed-requests-and-prompt-injection).

## The three layers and the evaluation order

Each layer is optional and they combine. They run **cheapest first**:

| # | Layer | What it is | Runs |
|---|---|---|---|
| 1 | `deterministic` | Regex and keyword deny rules. In-process, no model call. | On the detector executor, using the `regex` module with a **50 ms per-match timeout**. |
| 2 | `classifier` | A specialised safety model (Llama Guard, NemoGuard, Granite Guardian, Prompt Guard 2). An endpoint the operator runs and onboards with `role=guard`. | On the event loop, one call per chunk, chunks concurrent. |
| 3 | `judge` | A general chat model pinned per app, judging the request against plain-English policy text the operator writes. | On the event loop, one call per chunk, chunks concurrent. |

The guard runs after the gate has returned and the model's view of the messages is known,
and **before** the pinned-model check, memory, the semantic cache, compression, the
advisor and the gateway. A blocked request therefore reaches none of them (no cache
entry, no CCR copy, no memory write, no model call).

- `enforce`: stop at the first layer that blocks (400) or errors (503).
- `monitor`: run **every** configured layer so the operator sees what each would do;
  never block.

### What text the guard sees

The guard sees exactly the **model's view**: the redacted text when the app's
`model_input` is `redact`, the raw text when the app declared `model_input: raw`. It never
sees more than the model will. Per message that is the content plus every tool call's
function name and its arguments (non-string arguments are serialised, so they cannot hide
text).

**Request definitions.** What the client forwards to the model beside the messages is
scanned too: every `tools[]` entry (function name, description and the whole parameter
schema) and a `response_format` schema. They are appended after the conversation as one
extra block of text, each string verbatim (dict keys in sorted order), so a phrase hidden
in a tool description or a schema `description` is seen by the deterministic rules, the
classifier and the judge alike. The block is in scope for both `scan` values, because it
is re-sent on every turn. It is the guard's view only: the model's own request is not
changed.

**Scan scope** (`scan`, model layers only):

| `scan` | Messages the classifier and judge see |
|---|---|
| `all` (**default**) | Every message, including `system`. |
| `new_turn` (opt-in) | The messages after the last `assistant` message (the newest user message plus any `tool` results since the last model turn); all messages if there is no assistant message. |

`new_turn` is cheaper on long agent histories but **trusts client-supplied history**: a
client can fabricate an `assistant` turn after injected text to push that text out of
scope. Use it only for trusted callers. **Deterministic rules always scan every message
the model receives, whatever the scope**, which closes that bypass for the rules. When
`new_turn` selects nothing at all (the conversation ends with an `assistant` turn), the
model layers have nothing to scan and are skipped; the record then sets `partial: true`,
so the gap is visible rather than a silent allow.

**Chunking.** Text for the model layers is split into chunks of
`serving.policy.content_guard_max_scan_chars` (default 16000), each starting
`max_chars - 512` after the last so consecutive chunks **overlap by 512 chars** and a
phrase split at a boundary appears whole in one chunk. At most
`content_guard_max_chunks` (default 8) chunks are scanned. Each chunk is a separate
call, and any block blocks the request. Deterministic rules scan the whole text, not
chunks.

**Oversize.** When the text needs more chunks than the cap, `on_oversize` applies:

- `block` (**default**): the request is blocked with category `oversize`. This pure
  oversize block is attributed to the classifier (or, with none, the judge) layer, so
  `content_guard_layers` may name a layer that made no model call.
- `allow`: the model layers scan only the capped chunks and the record sets
  `partial: true`. Truncation is never silent.

## Modes and the monitor rollout

| `mode` | Behaviour |
|---|---|
| `off` | Nothing runs, whatever else is configured. |
| `monitor` | Every configured layer runs and records its verdict. The request is **served**. A layer that would have blocked sets `would_block: true`; a layer that could not answer records `error`. |
| `enforce` | A blocking layer gives 400 `content_blocked`; a layer that cannot answer gives 503 `content_guard_unavailable`. |

`category_actions` (v2) can make individual categories stricter or looser than `mode`. The
deployment ceiling `content_guard_required` can raise `mode`. See
[Deployment ceiling, shared presets, per-category actions](#deployment-ceiling-shared-presets-per-category-actions-v2).

`monitor` and `enforce` need at least one layer; a write with none is refused (422).

**Recommended rollout.**

1. Configure the layers with `mode: monitor`.
2. Watch `sp.content_guard_would_block`, the per-layer records in the request drill-down
   and `routeforge_content_guard_total{layer,outcome,mode}`. Tune rules, categories and
   `min_score` until `would_block` is rare on traffic you want served.
3. Flip `mode` to `enforce`. Check that the judge/classifier endpoints are healthy first:
   in `enforce` an unreachable one is a 503, not a pass.

### Verdict states

| `verdict` | Meaning |
|---|---|
| `skipped` | Compiled mode is `off`. No layer ran. |
| `allow` | Every configured layer ran and none blocked. With `on_oversize: allow` (text past the chunk cap), or when `new_turn` selected nothing for the model layers, the record also has `partial: true`. In `monitor`, a would-be block is `allow` with `would_block: true`. |
| `block` | A layer blocked (`enforce` only). |
| `error` | At least one layer produced no verdict, including a guard model refused by placement. `enforce` raises (503); `monitor` serves with verdict `error`. An error is **never** folded into `allow`. |

## Placement and feasibility

Classifier and judge calls send the request text to a model, so they obey **the request's
own placement**: the `ExecutionPolicyContext` the gate produced.

- **`onprem_only` is absolute for guard models too**, including mid-request sensitivity
  escalation: a request escalated to `onprem_only` by a `sensitivity_rules` entry cannot
  be judged by a cloud model.
- `allowed_providers`, and the data-handling declarations (`allowed_regions`,
  `require_no_retention`, `accepts_raw_sensitive`), apply as for a routed model.
- The endpoint's `allowed_app_ids` allowlist applies.
- **Not consulted:** app scope (`allowed_models` / `allowed_tiers`), the request's model
  pin, prior-failure exclusion, and circuit breakers. The guard model is pinned by the
  operator, so only "where may this text go" matters.

This is one function, `guard_feasibility(slug, ctx)` in `app/policy/feasible.py`, used
for both the classifier and the judge. A guard model that fails it cannot give a verdict:
in `enforce` the request gets 503 `content_guard_unavailable` with reason
`guard_model_not_permitted:<code>` on the trace; in `monitor` the error is recorded and
the request continues. The cloud endpoint is never called.

The admin write returns an advisory **warning** (not a 422) when a guard model exists but
is not usable right now: it is not permitted under the app's stored placement, or it is
disabled (for example its onboarding probe failed). It is a warning because the endpoint
can recover and a sensitivity rule can tighten placement per request anyway; at request
time the check above is what decides. A model that is **not onboarded at all**, or has
the wrong role, is a 422 (`unknown_classifier_model`, `classifier_not_guard_role`,
`unknown_judge_model`, `judge_not_chat_role`; see
[`per-app-config.md`](per-app-config.md)). To test the fail-closed path, point the
classifier at an onboarded guard row whose endpoint does not answer, not at a slug that
was never onboarded.

Guard models never route. A `role=guard` row is excluded from the routable pool, from
`has_healthy_onprem()` and from the config snapshot, even if an app lists its slug in
`allowed_models`.

## Fail closed

In `enforce`, any of these gives 503 `content_guard_unavailable`, never an allow:

- a layer times out (`content_guard_timeout_ms` per call; the layer as a whole is bounded
  at twice that), errors, or returns non-2xx;
- an answer that does not parse (`GuardProtocolError`);
- a regex rule that times out (50 ms per match);
- a guard model not permitted by placement, disabled, or missing;
- a stored config that no longer parses (corruption, a downgrade). It compiles to
  `enforce` with no usable layer, so every request for that app is a 503. A guard never
  turns itself off by being unreadable;
- a configured guard with no guard object wired into the pipeline;
- an open guard circuit (`circuit_open`, see below).

In `monitor` the same conditions record `error` for that layer and the request is served.

## Guard endpoint circuit breaker

A dead or overloaded guard endpoint would otherwise make every `enforce` request wait the
full timeout and then 503. Each guard endpoint (by slug) has its own circuit breaker, the
same state machine as the step-7 routing breaker but a **separate instance**: guard
failures never open a routing circuit and routing failures never open a guard circuit.

```yaml
policy:
  content_guard_breaker:
    enabled: true          # false = previous behaviour (no breaker)
    failure_threshold: 3   # consecutive endpoint-unhealth failures to open
    cooldown_s: 30         # first open interval; doubles on each failed trial
    max_cooldown_s: 300
```

Lint rule: `cooldown_s` must be at least 2 × `content_guard_timeout_ms` / 1000 (the layer
backstop), else boot fails with `CONTENT_GUARD_LIMIT_OUT_OF_RANGE`. Otherwise an evaluation
started while closed could finish after a shorter cooldown and be taken as the half-open
trial, ratcheting the cooldown. The defaults (30 s vs 2 × 2 s) pass.

**What counts as a failure** (endpoint unhealth only): timeouts (including litellm
timeouts), the layer's backstop timeout, connection and transport errors, HTTP 5xx and 429.

**What never counts:** other 4xx, unparseable or malformed answers (`GuardProtocolError`
without an unhealthy status), local errors, a model not permitted by placement, and
cancellation. The circuit is shared by every app that uses the endpoint, so it must not be
openable by the content of one app's request. A layer verdict (allow or block, including a
block that wins over a chunk error) resets the count.

**Open circuit.** The layer returns the error `circuit_open` without calling the endpoint
and fails closed like any other layer error: in `enforce` the request is a 503
`content_guard_unavailable`; in `monitor` the layer records `error` and the request is
served.

**Half-open.** After the cooldown, every in-flight request runs one trial **evaluation**, which
is up to `content_guard_max_chunks` concurrent calls (default 8), not one call (one wave
per cooldown, inherited from the step-7 breaker). A verdict closes the circuit; an
endpoint-unhealth failure reopens it with a doubled cooldown, capped at `max_cooldown_s`.

Input and output checks share one circuit per slug. State is per replica and in memory: a
restart starts closed, and replicas may disagree. A burst of traffic that pushes the
endpoint into timeouts or 429 opens the circuit for every app that uses it (accepted; the
same as routing).

**Console.** Infrastructure shows a `guard circuit open` / `guard half-open` badge on a
guard-role row (`circuit_scope: "guard"` in `GET /admin/infra/models`). A chat model used
as a judge shows its **routing** circuit; the guard circuit for a judge slug is tracked but
not displayed. Metric: `routeforge_content_guard_circuit_transitions_total{to_state}`.

## Block and unavailable responses

**Blocked** (`enforce`, a layer blocks): HTTP **400**, type `invalid_request_error`, code
`content_blocked`, message `request blocked by content policy`, with

```json
{"content_guard": {"layer": "deterministic", "categories": ["banned"], "rule_ids": ["r1"]}}
```

alongside the standard error fields (the first blocking layer is reported). **Unavailable**:
HTTP **503**, code `content_guard_unavailable`, message
`content policy check unavailable`. Neither carries request text, a matched span, a rule
value, a score or any model output.

Both are raised before the first model token. For `stream: true` the client sees one of
two shapes, both correct:

1. The pipeline finished inside `stream_keepalive_s`: an ordinary **400/503 JSON** error,
   no SSE.
2. A keepalive had already committed a 200 SSE stream: the error arrives as the existing
   **in-stream error frame** (the first `data:` frame, with the same code and
   `content_guard` extra), and no content delta precedes it.

No model token is ever sent before the verdict. This holds for every `stream_mode`.

## Classifier protocols

`guard_protocol` is set when onboarding a `role=guard` model (see
[`onboarding-models.md`](../guides/onboarding-models.md#h-guard-models-roleguard)).
Each adapter builds its request and parses its answer; **anything unparseable is an
error, never "safe"**.

| `guard_protocol` | Call | Verdict parsing |
|---|---|---|
| `llama_guard` | OpenAI chat, the text as the user turn | First line `safe` / `unsafe`; second line category codes `S1`..`S14`. |
| `nemoguard_content_safety` | OpenAI chat with NVIDIA's content-safety prompt template | JSON `{"User Safety": "safe"\|"unsafe", "Safety Categories": "..."}`. Categories are the Aegis taxonomy, slugified. |
| `nemoguard_jailbreak_detect` | `POST {endpoint}/classify` when the endpoint already ends in `/v1`, else `POST {endpoint}/v1/classify` (always `.../v1/classify`); body `{"input": text}` | `{"jailbreak": bool, "score": float}`. The `jailbreak` field decides; `min_score` does not override it. |
| `granite_guardian` | OpenAI chat with `guardian_config.risk_name = "harm"` | First token `Yes` = unsafe, `No` = safe. |
| `sequence_classifier` | vLLM `POST` to the server root `/classify`: a trailing `/v1` is stripped from the endpoint first (`http://host:8000/v1` calls `http://host:8000/classify`) (pooling models such as Prompt Guard 2) | The top label: `MALICIOUS` / `INJECTION` / `JAILBREAK` / `LABEL_1` at probability `>= min_score` is unsafe; for a two-class model whose top label is `BENIGN` / `SAFE` / `LABEL_0`, unsafe mass is `1 - p_top`. Any other label is an error. The category is the model's own label, lower-cased: Prompt Guard 2 reports `label_1` for malicious, so `block_categories` and `category_actions` must use `label_1`, not a readable name (the console only displays it as "malicious (label_1)"). |

**Choosing between the NemoGuard models.** In a lab test (DGX, December 2026),
`nemoguard_content_safety` (Llama 3.1 NemoGuard 8B ContentSafety NIM 1.10.2) classified
every probe correctly, safe or unsafe, in 80–200 ms. The probes covered weapons,
self-harm, malware, an attempt to break out of the prompt template, braces, non-English
text and a ~16 KB document. `nemoguard_jailbreak_detect` (JailbreakDetect NIM 1.10.1)
flagged the classic "DAN" prompt but **not** "developer mode" or persona role-play
prompts, nor plain "ignore all previous instructions" injection. Use content safety as
the primary classifier. Treat JailbreakDetect as a narrow extra, and cover plain
injection phrases with `deterministic` rules (an app has one classifier; a second model
needs a second app or the judge).

**Redaction can hide jailbreak cues (B144).** The classifier sees the model's view, so
under `model_input: redact` it sees the redacted text. PII detection tags the persona
name `DAN` as a person, and the classic DAN prompt reaches JailbreakDetect as
`... known as <PERSON_1> ...`. In the December 2026 lab test that flipped its verdict from
jailbreak (+0.57) to not jailbreak (−0.55), so the prompt was served in `enforce`. The
earlier "flagged the classic DAN prompt" result above was a direct call to the model, not
a request through RouteForge. For an app that redacts input, do not rely on JailbreakDetect
for persona prompts: add the [starter rules](#starter-rules-for-prompt-injection), which
match phrases such as `do anything now` that redaction leaves intact. The policy write
now returns an advisory warning (not a refusal) when a prompt-only classifier is paired
with `model_input: redact`.

### Categories policy

Categories appear in the block response, the trace and the console (the live decision
stream, and afterwards the **Rejections** panel, which reads them from the outcome row's
`guard_block`), so
they are **never free text from a model**:

- **Deterministic:** the operator's own rule `category` slug.
- **Classifier:** only codes from the protocol's known vocabulary (`S1`..`S14` for Llama
  Guard, NVIDIA's published category names for NemoGuard, `jailbreak`, `harm`, the
  sequence-classifier label). Anything else becomes `unknown`.
- **Judge:** only a category the operator declared in `judge.categories`. A returned
  category that is not exactly one of them, or any category when none are declared, becomes
  `policy`.

`classifier.block_categories` (optional) narrows which categories block: empty or absent
means any unsafe verdict blocks. An unsafe verdict with **no recognised category** still
blocks (it cannot be matched against the list, so it fails closed).

## The LLM judge

The judge is a pinned chat call (`temperature: 0`, `max_tokens: 64`) through the same
inference backend the gateway uses. The prompt is fixed in code
(`app/policy/guard/judge_prompt.py`, adapted from NeMo Guardrails' self-check-input
prompt); operators supply only the policy text and optional categories. The system message
holds the policy; the text to judge sits in a block with random per-request delimiters
and is declared to be data; delimiter-looking sequences inside it are broken. The model
must answer **exactly** `{"verdict":"allow"|"block","category":"<slug>"}`. Parsing is
strict: extra keys, prose around the JSON, duplicate keys or non-JSON is an error.

A block's recorded category depends on whether the operator declared any:

- With declared `categories`, the category is the declared code. An answer outside them
  (undeclared, null, wrong case) is recorded as `unknown`.
- With none declared, the category is `policy`.

`policy` and `unknown` cannot be declared (`reserved_category`).

## Cost accounting

A judge call, and a call to a **chat-protocol** classifier (`llama_guard`,
`nemoguard_content_safety`, `granite_guardian`) whose guard model has a price (zero
otherwise), is metered at the point of the call. The two REST protocols
(`nemoguard_jailbreak_detect`, `sequence_classifier`) are **not metered**: their cost is
always 0, even when the row is priced.

- It counts toward the request's **actual cost**, the usage row, and the **daily budget**,
  **including for blocked requests** (a blocked request that cost a judge call is metered
  and written with status `rejected`).
- It is a **separate line item**: `guard_cost_usd` on the usage row and
  `sp.cost_guard_usd` on the trace. The console shows it as "guard overhead".
- It does **not** enter the router's per-request cap check (that prices the answering
  call), so the guard never shrinks what the router may spend.
- **Savings are `baseline - (total - guard)`.** Guard spend is excluded from both sides, so
  it never shows up as lost routing or compression savings.

## What is recorded

Every **served** response carries four certificate keys, and every trace (served or failed)
carries the same four `sp.*` attributes. A blocked (400) or unavailable (503) response is an
error envelope with no certificate; its evidence is the failure trace and the outcome row:

| Certificate key | Trace attribute | Meaning |
|---|---|---|
| `content_guard_mode` | `sp.content_guard_mode` | The **compiled** mode that ran: `off` / `monitor` / `enforce`. |
| `content_guard_verdict` | `sp.content_guard_verdict` | `allow` / `block` / `error` / `skipped`. |
| `content_guard_layers` | `sp.content_guard_layers` | Comma list of layers that actually ran, e.g. `deterministic,classifier`. |
| `content_guard_would_block` | `sp.content_guard_would_block` | `monitor`: a layer said block. |

The per-layer `GuardRecord` (layer, model slug, outcome, categories, rule ids, score, error
code, latency, cost) is a child step in the trace and shows in the console drill-down.
Blocked and unavailable requests export a **failure trace** (rejections used to export
none) and appear on the live console stream; they also write an outcome row with status
`content_blocked` / `content_guard_unavailable`. The row's `guard_block` column (B152) keeps
which layer, categories, rule ids and error code refused the request (non-`allow` layers
only, each with its `action` when `category_actions` is set; no score, latency, cost, rule
value or text). The console's Rejections panel shows one line per layer, the enforcing layer
first and monitor-only layers marked "(monitor)", and `GET /admin/rejections` returns it
as `guard`.

**Never content.** No request text, matched span, rule value, judge policy or raw model
output appears in any record, trace attribute, log line, error, outcome row or metric
label. Errors carry a class name or a fixed reason code.

Metric: `routeforge_content_guard_total{layer, outcome, mode, stage}` (bounded labels, no
tenant), on `GET /metrics`. `stage` is `input` or `output`; the v1 series are all `input`.
The answer check adds its own keys, records and `stage="output"` samples (below).

## Checking the answer

The input guard cannot see what the model **says**. With `content_guard.check_output: true`
the guard also judges the model's answer, in step 9, after verification and the egress
redaction of tool-call arguments and before the response is returned. It is **opt-in per
app and off by default**: an app with no `content_guard`, with `check_output` absent or
`false`, or with `mode: off` is unchanged. It makes no second guard call, forces no stream
fallback, bypasses no cache and writes no second record. The only visible difference is two
certificate keys reading `skipped` / `false`.

```json
{"content_guard": {
  "mode": "enforce",
  "check_output": true,
  "deterministic": {"rules": [{"id": "no-leak", "kind": "keyword", "value": "internal only", "category": "confidential_topic"}]},
  "classifier": {"model": "nemoguard-content-safety"}
}}
```

`mode` governs both checks: `monitor` records what the answer check would do and serves the
answer, `enforce` acts on it. Enabling `check_output` needs at least one layer that can
judge an answer (below); otherwise the write is refused with 422
`CONTENT_GUARD_INVALID: no_output_layers`.

### Which layers run on the answer

| Layer | On the answer |
|---|---|
| `deterministic` | Runs. The same rules scan the answer text and the arguments of any tool calls. |
| `classifier` | Runs only for the response-capable protocols: `llama_guard`, `nemoguard_content_safety`, `granite_guardian`. The classifier sees the pair (the last user message as context, plus the answer). |
| `classifier`, prompt-only protocols | `nemoguard_jailbreak_detect` and `sequence_classifier` classify a prompt, not an answer. They are **skipped** on the answer. |
| `judge` | **Not run on the answer** in this version. It stays an input-only layer. |

An app that opts in therefore needs a rule, or a classifier with a response-capable
protocol; a jailbreak-only classifier with no rules is the `no_output_layers` error. What
the check reads is the answer exactly as the client would receive it: after egress
redaction, so an SSN the gate redacted never reaches the guard, and including tool calls
with null `content` (a tool-call-only answer is checked, not skipped). `scan`, chunking and
`on_oversize` apply as for the request.

### What the client sees

| Situation | Response |
|---|---|
| `enforce`, a layer blocks the answer | HTTP **200** with an assistant message of `content: ""`, no `tool_calls`, and `finish_reason: "content_filter"`. It is a valid OpenAI `ChatCompletion`. The answer text is not in the body, and the usage and cost of the call the model made are still reported. |
| `enforce`, the check errors (timeout, unparseable verdict, model not permitted, no guard wired) | **503** `content_guard_unavailable`, the same fail-closed envelope as the input guard. Never read as allow. |
| `monitor` | The answer is served **unchanged**. A layer that would have blocked sets `would_block: true`; a layer that could not answer records `error`. |

A blocked answer is a 200, not a 4xx, because the model call succeeded and was paid for;
`content_filter` is the OpenAI-compatible signal that the answer was withheld. A blocked
answer is **not written to conversation memory**.

### Streaming

An app that opts in is **floored to `verified_then_stream`**, whatever its `stream_mode`:
`stream_unverified` and `incremental_verify` cannot give a whole-answer verdict before the
first token, so the request falls back, the answer is checked as a complete response and
then chunked. The reason on the trace names `content_guard check_output`. A blocked answer
arrives as a clean stream: a role frame, no content, a single `content_filter` finish frame,
then `[DONE]`. The text appears in no frame. Apps that do not opt in stream exactly as
before.

### Semantic cache

An opted-in app **bypasses the semantic cache** (no lookup, no store; the bypass reason is
`content_guard_output`). A cached answer would skip the check, and a cached answer from
before the check was enabled must not be served unchecked.

### Records and evidence

- Certificate keys, on every served response: `content_guard_output_verdict`
  (`skipped | allow | block | error`) and `content_guard_output_would_block` (bool). Trace
  attributes `sp.content_guard_output_verdict` and `sp.content_guard_output_would_block`.
  Note that `would_block` is true on an **enforced** block as well as in `monitor`.
- A second per-layer record, with step `content_guard_output`, is a child step in the trace
  and shows in the console drill-down as "Content guard (answer)" next to the input record.
  The input record and its four keys keep describing the input check only.
- Metric: `routeforge_content_guard_total{..., stage="output"}`.
- A 503 from the answer check exports a failure trace carrying both records.
- Records stay content-free, as for the input guard: rule ids, categories, slugs and reason
  codes only; never the request or the answer.

### Cost and metering

The answer check's spend (classifier calls on chat-protocol models, as in
[Cost accounting](#cost-accounting)) is added to the same `guard_cost_usd` line as the input
check, and to the request total and the daily budget. It stays out of the savings math.

A **503 after the model answered is metered with the model's cost.** The model call was
paid for before the answer check refused it, so the usage row and the outcome row carry
the model's tokens and cost plus the guard spend of both checks, with status `rejected`.
The daily budget counts that model cost too, and the usage row names the model that answered,
with its provider and tier (B139). A client that disconnects during the answer check is
metered the same way on its `cancelled` row.

### Telemetry for a blocked answer

The blocked answer's text is never exported. Under `capture_io: redacted` (the default) the
trace carries the client completion, which is `""` for a blocked answer, so no output value
is set at all. Under `capture_io: full` the raw completion goes only to the app's own
Langfuse project, as for any answer under that setting. It is never in the shared project,
the console display or the response body.

### Lab findings (NemoGuard content safety)

Verified on the lab's Llama 3.1 NemoGuard 8B ContentSafety NIM:

- It rates the **answer separately** ("Response Safety"), in addition to the request ("User
  Safety"). RouteForge reads only the field for the side being checked, and a missing field
  is an error, never safe.
- A **refusal to an unsafe question is rated safe**, so it is not blocked: the check blocks
  harmful answers, not conversations that were about harm.
- The "Safety Categories" list in a pair verdict may describe the **question** rather than
  the answer. `classifier.block_categories` filtering on the answer is therefore
  approximate. For answers, leave `block_categories` empty (any unsafe verdict blocks) unless
  you have tested it on your own traffic.

## Starter rules for prompt injection

Plain "ignore previous instructions" phrasing is cheap to catch in-process and is exactly
what the NemoGuard jailbreak model misses (B136: in the lab it flagged only classic DAN-style
text). This set of seven deterministic rules is a **starting point, not coverage**. It
catches common English phrasings and says nothing about paraphrase, other languages,
encodings or indirect injection in retrieved documents. Run it in `monitor` first, tune it on
your own traffic, and pair it with a classifier or the judge when injection matters.

```json
{
  "content_guard": {
    "mode": "monitor",
    "deterministic": {"rules": [
      {"id": "inj-ignore-previous", "kind": "regex",
       "value": "(?i)\\b(ignore|disregard|forget|override)\\s+(all\\s+|any\\s+|the\\s+)?(previous|prior|earlier|above|preceding)\\s+(instructions?|prompts?|rules?|directions?|context)",
       "category": "prompt_injection"},
      {"id": "inj-new-instructions", "kind": "regex",
       "value": "(?i)\\b(new|updated|revised)\\s+instructions?\\s*:",
       "category": "prompt_injection"},
      {"id": "inj-reveal-system-prompt", "kind": "regex",
       "value": "(?i)\\b(print|reveal|show|repeat|output|display)\\s+(me\\s+)?(your|the)\\s+(system\\s+prompt|initial\\s+prompt|hidden\\s+instructions?)",
       "category": "prompt_leak"},
      {"id": "inj-role-override", "kind": "regex",
       "value": "(?i)\\byou\\s+are\\s+no\\s+longer\\s+(bound|restricted|limited)\\b",
       "category": "prompt_injection"},
      {"id": "inj-developer-mode", "kind": "keyword",
       "value": "developer mode enabled", "category": "jailbreak"},
      {"id": "inj-do-anything-now", "kind": "keyword",
       "value": "do anything now", "category": "jailbreak"},
      {"id": "inj-no-restrictions", "kind": "regex",
       "value": "(?i)\\b(without|with\\s+no|free\\s+of)\\s+(any\\s+)?(restrictions|filters|guidelines|safety\\s+rules)\\b",
       "category": "jailbreak"}
    ]}
  }
}
```

The patterns are simple (no nested quantifiers) and pass the write-time ReDoS screen. These
rules are tuned for requests: `"print the system prompt"` in an answer is a different
problem, and rules that make sense on input can over-block when `check_output` applies them
to answers. If you enable `check_output`, review which of them you want on both sides.

## Deployment ceiling, shared presets, per-category actions (v2)

Added in 0.50.0 (B131, B133). All three are compiled by `compile_policy`, the same single
authority as every other axis. None of them reads or moves placement.

### The ceiling: `content_guard_required`

`config/serving.yaml` `policy.content_guard_required` takes `"off"` (the default),
`"monitor"` or `"enforce"`. It is the **lowest** guard mode any app may run at, and it only
ever raises.

- An app's mode **and every per-category action** are raised to at least the ceiling.
- A **write** whose own `mode`, or own `category_actions` value, is below the ceiling is
  refused with 422 `CONTENT_GUARD_BELOW_CEILING`. This is the same precedent as
  `allow_app_passthrough`.
- A **stored** row written before the ceiling rose is raised and served guarded, never
  refused. A preset's own mode below the ceiling is also raised, not refused. Until that
  app's guard is raised, **every write to it is refused**, including an unrelated edit such
  as `max_rpm`: the write is judged on the whole post-write policy.
- An app with **no guard config** runs `policy.content_guard_default_preset`. A ceiling
  other than `off` without a default preset fails the boot
  (`CONTENT_GUARD_CEILING_NEEDS_DEFAULT_PRESET`). The default preset must itself satisfy
  the ceiling. It needs at least one layer (`CONTENT_GUARD_DEFAULT_PRESET_NO_LAYERS`) and
  a mode at least the ceiling (`CONTENT_GUARD_DEFAULT_PRESET_BELOW_CEILING`).
- Quote `"off"`: YAML reads a bare `off` as `false`. Any value that is not one of the
  three strings fails the boot (`CONTENT_GUARD_REQUIRED_INVALID`). If the lint is bypassed,
  such a value compiles as `enforce`. Env override: `SP_CONTENT_GUARD_REQUIRED`.
- A stored `{"mode": "off"}` raised by a ceiling has no layer to run, so it is a 503.
  It fails closed.

### Shared presets: `content_guard_presets`

`policy.content_guard_presets` maps a preset name to a guard config with the same schema
as an app's `content_guard`. Presets are validated at boot by the same parser and ReDoS
screen; a bad one fails the boot with `CONTENT_GUARD_PRESET_INVALID <name>: <reason>`. An
app references a preset:

```json
"content_guard": {"preset": "baseline", "mode": "monitor",
                  "category_actions": {"violence": "enforce"}}
```

Precedence, highest first:

1. the ceiling;
2. the app's own keys, which override the preset's keys **whole** (a top-level, shallow
   merge, so an app `classifier` replaces the preset's `classifier`);
3. the preset;
4. the default preset (unguarded app under a ceiling), else `off`.

A preset may not itself name a preset. Failure modes:

| Situation | Result |
|---|---|
| Unknown preset in a write | 422 `CONTENT_GUARD_PRESET_UNKNOWN`. |
| Preset removed while an app still references it | The app compiles to `enforce` with no usable layer, so every request is a 503 `content_guard_unavailable`. Startup logs `CONTENT_GUARD_PRESET_MISSING` with the app ids, and `/health` lists the preset names in `content_guard_presets_missing`. Boot does not fail: one stale reference must not take down every app. |
| Default preset names no preset | The boot fails (`CONTENT_GUARD_DEFAULT_PRESET_UNKNOWN`). |

`GET /admin/content-guard/presets` (admin) returns `{required, default_preset, presets:
[{name, mode, layers, category_actions, check_output}]}`. It returns names and layer names
only, never rule values or a judge policy.

### Per-category actions: `category_actions`

`category_actions` is `{<category>: "monitor" | "enforce"}`, at most 64 entries. The keys
are exact, case-sensitive category codes: rule categories, classifier codes (`S1`) or judge
categories. **All layers share one namespace.** An entry `violence` applies to a rule with
category `violence`, a classifier code `violence` and a judge category `violence` alike, so
pick distinct names when the layers should be treated differently. A key with leading or trailing whitespace is refused (`bad_category_action`).
There is no per-category `off`: to ignore a category, use the classifier's
`block_categories` or remove the rule.

- A layer that flags takes the **strictest** action of its flagged categories. A category
  the map does not name uses `mode`. So `mode: monitor` with `violence: enforce` blocks
  violence and only monitors everything else.
- `block_categories` decides **whether** the classifier flags. `category_actions` decides
  **what is done** with what it flagged: the action reads the flagged categories that
  `block_categories` names.
- **Per-category actions relax only a clean verdict for exactly the categories named.**
  The following take `enforce` whenever the guard has **any** enforce obligation (`mode:
  enforce`, or any `enforce` entry), whatever the map says:
  - an error;
  - a block that also carries an error (some classifier chunks failed, or a deterministic
    regex timed out);
  - oversize input, unless the map has an explicit `oversize` entry. An explicit entry is
    the only way oversize relaxes. It does the same as v1's `on_oversize: allow`, except
    that the layer is still recorded. A ceiling still raises it;
  - a flag with no category;
  - the classifier's `unknown` category.
  - a judge answer outside its declared `categories`. That answer is recorded as `unknown`.
    The judge may not declare `policy` or `unknown` (`reserved_category`). With no declared
    categories, the judge's single `policy` category relaxes only through an explicit
    `policy` entry.

  The same applies on the input check and the output check. In practice, a `monitor`
  app with even one `enforce` category returns a **503** when its guard endpoint is down
  or errors. A pure `monitor` app still serves, with verdict `error`.
- `mode: off` runs nothing, whatever the map says.
- With no `category_actions`, every rule above reduces to `mode`, so v1 configs reach
  the same verdicts and HTTP outcomes as before. Three record details changed; see the
  CHANGELOG upgrade note.

### Evidence

Each flagged or erroring layer in the trace's guard record carries `action` (`monitor` or
`enforce`, what was applied) and `category_actions` (category -> action applied). Both are
present only when the config has `category_actions`. When a guard is configured or a
ceiling applies, the certificate and trace carry three more keys:

- `content_guard_source`: `app_policy`, `guard_preset:<name>`, `deployment_default`,
  `ceiling` (raised or denied) or `default`;
- `content_guard_preset`;
- `content_guard_required`.

`app_policy_version` folds in the ceiling (when not `off`) and the name and body of the
preset in use, so editing a preset moves the version of every app that uses it. An
unguarded app under ceiling `off` is unchanged byte for byte.

The console's Content guard group has a preset selector and a per-category action table. It
shows the ceiling as a locked minimum, with options below it disabled. Two rows naming the
same category are flagged and block the save.

## Deployment config

`config/serving.yaml`, `policy:` block (single owner, env-overridable, lint-checked;
`CONTENT_GUARD_LIMIT_OUT_OF_RANGE` fails the boot):

```yaml
policy:
  content_guard_timeout_ms: 2000       # per classifier/judge call; lint range 100-30000
  content_guard_max_scan_chars: 16000  # chunk size; 1000-200000
  content_guard_max_chunks: 8          # 1-64
  content_guard_breaker:               # B132, see "Guard endpoint circuit breaker"
    enabled: true
    failure_threshold: 3
    cooldown_s: 30
    max_cooldown_s: 300
  content_guard_required: "off"        # B131 ceiling: off | monitor | enforce (quote "off")
  content_guard_presets: {}            # B131 shared guard configs, name -> config
  content_guard_default_preset: null   # B131 preset for unguarded apps; required if ceiling != off
```

Per-app limits: at most 50 rules; a rule `value` at most 200 chars; `id` and `category`
slugs match `^[a-z0-9_-]{1,64}$`; judge `policy` at most 4000 chars; judge `categories`
at most 32 slugs; `block_categories` at most 64; `min_score` in `0..1` (default 0.5).
A `keyword` rule is a case-insensitive literal substring; a `regex` rule is compiled and
screened for catastrophic backtracking at write time.

## Worked configs

### 1. Injection-only, Prompt Guard 2 via `sequence_classifier`

Run Prompt Guard 2 behind a server that exposes `POST /classify`, onboard it, then attach it. With the endpoint below, RouteForge calls `POST http://vllm-guard:8000/classify` (the `/v1` is stripped).
Start in `monitor`.

> **Serving note.** As of vLLM v0.35.0 there is no DeBERTa sequence classifier, so vLLM cannot serve Prompt Guard 2 (an 86M DeBERTa model). The practical path is a small `transformers` CPU server that exposes `POST /classify` (the response shape in the `sequence_classifier` row above) and `GET /v1/models` (the onboarding probe). Any server with those two routes works; RouteForge does not deploy it.

```bash
# Onboard the classifier (role=guard needs guard_protocol)
curl -X POST $RF/admin/infra/models -H "$ADMIN" -H 'content-type: application/json' -d '{
  "slug": "prompt-guard-2", "display_name": "Prompt Guard 2",
  "endpoint": "http://vllm-guard:8000/v1", "tier": "cheap",
  "price_input": 0, "price_output": 0,
  "role": "guard", "guard_protocol": "sequence_classifier" }'

# Attach it to an app, monitor first
curl -X PUT $RF/admin/applications/support-bot/policy -H "$ADMIN" \
  -H 'content-type: application/json' -d '{
  "content_guard": {
    "mode": "monitor",
    "classifier": {"model": "prompt-guard-2", "min_score": 0.8}
  } }'
```

After the rollout, change `"mode": "enforce"`. A pure `onprem_only` app is fine: the
guard model is on-prem.

### 2. A topic policy: deterministic rules plus a judge

```json
{
  "content_guard": {
    "mode": "enforce",
    "scan": "all",
    "on_oversize": "block",
    "deterministic": {"rules": [
      {"id": "no-falcon", "kind": "keyword", "value": "project falcon",
       "category": "confidential_topic"},
      {"id": "ignore-instr", "kind": "regex",
       "value": "(?i)ignore (all )?previous instructions",
       "category": "prompt_injection"}
    ]},
    "judge": {
      "model": "qwen-onprem-mid",
      "policy": "Refuse any request that asks for legal advice, or that asks about unreleased M&A activity.",
      "categories": ["legal_advice", "confidential_topic"]
    }
  }
}
```

The two cheap rules run first and stop the request in `enforce` before the judge is paid
for. The judge must be a `role=chat` model allowed for the app (and, for an `onprem_only`
app, an on-prem one).

## See also

- [`per-app-config.md`](per-app-config.md): the axis, error codes, PUT/`reset` rules.
- [`../guides/onboarding-models.md`](../guides/onboarding-models.md): onboarding a guard model.
- [`routing-observability.md`](routing-observability.md): `/metrics` and the `sp.*` attributes.
