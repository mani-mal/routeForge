# Developer API Reference

The contract your application uses to send requests to routeForge and read the
response. routeForge is **OpenAI-compatible**: any OpenAI client works if you
point its base URL at routeForge and use your app token as the API key.

- **Base URL:** `http://<host>:<port>/v1` (default port `8080`).
- **Auth:** `Authorization: Bearer rf_live_…` (your app token). Never `X-API-Key`.
- **You get from your admin:** the base URL and the token. That's all.

---

## `POST /v1/chat/completions`

The one endpoint your app calls for inference.

### Request

Headers: `Authorization: Bearer rf_live_…`, `Content-Type: application/json`.
Optional: `x-routeforge-session` (see [Sessions and tracing](#sessions-and-tracing)),
`x-routeforge-workload` (see [Workload tag](#workload-tag)), `x-routeforge-trajectory` (see
[`per-app-config.md`](./per-app-config.md#trajectory_mode--carrying-a-restriction-along-a-conversation))
and `x-routeforge-governance` (see [Governance hint](#governance-hint)).

Body:

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `messages` | array of `{role, content, …}` | **yes** | — | Standard chat messages. `role` is `system`/`user`/`assistant`/`tool`; `content` is a string **or `null`** (an assistant turn that only requested tools). Tool-calling turns may also carry `tool_calls`, `tool_call_id` and `name` — see [Tool calling](#tool-calling). |
| `model` | string | no | `"auto"` | `"auto"` lets the router choose. **A non-`"auto"` value is a hard model pin** — see below. |
| `stream` | bool | no | `false` | Per-app capability via `stream_mode`; default (unset) still **rejected** (`400`). See [Streaming](#streaming). |
| `tools` | array of tool definitions | no | `null` | Standard OpenAI tool/function definitions, passed through to the backend. See [Tool calling](#tool-calling). |
| `tool_choice` | string \| object | no | `null` | Standard OpenAI tool-choice control, passed through with `tools`. |
| `max_tokens` | integer ≥ 1 | no | — | Output length cap — forwarded to the backend. Priced at this cap if set, else the default estimated output tokens. A non-integer or value < 1 is rejected `422`. Because it is forwarded, a prompt plus `max_tokens` larger than the backend's context window is refused upstream and returned as `400 request exceeds the model's context window` rather than being silently dropped. |
| `max_completion_tokens` | integer ≥ 1 | no | — | OpenAI-compatible alias for `max_tokens` — forwarded to the backend, validated the same way. |
| `temperature` | float | no | — | Forwarded to the backend. |
| `top_p` | float | no | — | Forwarded to the backend. |
| `stop` | string \| array | no | — | Stop sequences — forwarded to the backend. |
| `seed` | integer | no | — | Forwarded to the backend. |
| `presence_penalty` | float | no | — | Forwarded to the backend. |
| `frequency_penalty` | float | no | — | Forwarded to the backend. |
| `response_format` | object | no | — | Forwarded to the backend (e.g. `{"type": "json_object"}`). |
| `parallel_tool_calls` | boolean | no | — | Forwarded to the backend. |
| `reasoning_effort` | string | no | — | One of `none`, `minimal`, `low`, `medium`, `high`, `xhigh`, `max` (the pinned `openai` SDK's `ReasoningEffort`). routeForge never changes it (B81). **To an on-prem (OpenAI-compatible) model it is forwarded verbatim**, exempt from the provider library's parameter dropping. **To a cloud provider (Azure, Bedrock) it is passed to the provider library, which applies its own mapping** — e.g. Bedrock/Anthropic thinking, or dropping it for a deployment the library does not treat as a reasoning model — exactly as for any other OpenAI parameter. Any other value (including `""`, a different case, or a non-string) is rejected `422 invalid_request`. A model whose operator declared its supported `reasoning_efforts` without your level is ineligible for the request; a model with no declaration is eligible and receives the value as-is (see [onboarding-models §(b6)](../guides/onboarding-models.md#b6-reasoning_efforts--declared-reasoning-effort-levels-b81)). If no eligible model is left the request is a `422 no_eligible_model` whose conflicting core names `reasoning_effort`. Recorded on the `router` trace record, the trace (`sp.reasoning_effort`) and `routing_outcomes.reasoning_effort`. The semantic cache keys on it: a hit is never an answer made at a different level, and absent is its own key, distinct from `none`. |

Unknown fields are **accepted, not rejected** (the model allows extras). The
OpenAI `metadata` object is accepted too; only its `workload` key is read (see
[Workload tag](#workload-tag)), and `metadata` is never forwarded to the backend. The
demo-only hint fields `mock_confidence` / `mock_fail` (mock-backend generation
hints) are read if present. See
[`agentic-app-guide.md`](../guides/agentic-app-guide.md).

> **`model: "auto"` lets the router choose; any other value pins routing to that
> exact slug.** With `"auto"`, routeForge picks the tier from request complexity
> and the risk floor, clamps to your app's `allowed_tiers` / `allowed_providers` /
> `allowed_models`, then scores within the tier. If you send a concrete slug
> instead (e.g. `"onprem-7b"`), the router drops every candidate whose name
> doesn't match — routing is pinned to that one model, and the semantic cache
> honors the pin too. If the pinned slug isn't in your app's permitted/available
> pool the request is **rejected `422`** with
> `model request rejected: requested model '<model>' is not permitted or unavailable: <gate>`,
> where `<gate>` names what refused it (see the error table below).
> The pin can only narrow within your policy; it can't reach a model your admin
> hasn't allowed.
>
> There is also **no tenant field** in the body — your tenant is derived from the
> token.

### Response `200`

A standard `ChatCompletion` **plus routeForge-specific fields**:

```jsonc
{
  "id": "req-1a2b3c4d5e6f47a8b9c0d1e2f3a4b5c6", // request id: "req-" + 32 hex (a UUID4) — correlates trace + usage
  "object": "chat.completion",
  "created": 1757030400,                     // unix seconds — always present
  "model": "onprem-7b",                      // slug of the model actually chosen
  "model_display": "Qwen2.5-7B-Instruct (on-prem)",
  "choices": [
    { "index": 0,
      "message": { "role": "assistant", "content": "…" },
      "finish_reason": "stop" }
  ],
  "usage": { "prompt_tokens": 123, "completion_tokens": 45, "total_tokens": 168,
             "prompt_tokens_details": { "cached_tokens": 64 },  // only when the provider reported it
             "cached_prompt_tokens": 64 },                      // DEPRECATED duplicate, see notes

  // ---- routeForge extensions ----
  "trace":  [ /* DecisionRecord, VerificationRecord, CompressionRecord, MemoryRecord, CacheRecord */ ],
  "cost":   { "total_usd": 0.00012, "baseline_usd": 0.0009,
              "routing_saved_usd": 0.00078, "compression_saved_usd": 0.0,
              "prompt_cache_saved_usd": 0.0 },
              // baseline_usd is B0: the UNCACHED all-frontier price of the pre-compression tokens.
              // Three levers telescope in pipeline order (compression -> routing -> prompt cache):
              //   compression + routing + prompt_cache == baseline_usd - total_usd.
              // routing_saved_usd is not clamped and may be negative (a dearer model was served).
              // Basis caveats: B0/B1 are priced on RouteForge's token estimate while the actual cost uses
              // backend-reported tokens, so any tokenizer/template difference lands in routing. After a
              // confidence escalation only the FINAL hop's prompt-cache discount is counted as the cache
              // lever (earlier hops' discounts sit inside routing). Routing equals B1 - C0 because
              // compression is never clamped in practice (tokens_after <= tokens_before).
              // "cache_saved_usd" (semantic cache) is also present when that feature is enabled
  "quality":{ "sum": 0.5, "chosen": 0.5, "source": "tier_default" },
  "policy": { "sensitivity": "public", "onprem_only": false,
              "allowed_providers": ["azure","bedrock","onprem"],
              "detected_entities": [],           // entity TYPES only, never values
              "app_policy_version": "39260c5ee1ad",
              "policy_mode": "enforced",
              // B96: gateway-only evidence (always present; enums and an int)
              "verification_verdict": "not_required", // not_required|verified|failed|waived_stream|incremental
              "failover_attempts": 0,                 // backend calls that failed on this request
              "backend_error_kinds": [],              // one closed kind per failed call, in order
              // B95: present ONLY when an x-routeforge-governance hint was accepted
              // "governance_state": "M", "governance_narrowing": ["placement=onprem_only"],
              // "request_policy_version": "5b1f0c2a9e77"
              /* …plus the decision certificate, see per-app-config.md */ },
  "session_id": null,                        // echoes X-RouteForge-Session, or null
  "display": { "mode": "off", "input": null, "output": null },  // console-internal, see below
  "langfuse_url": "https://…",                  // present only when telemetry is configured
  "trace_id": "abc123…"                         // present only when telemetry is configured; use for POST /v1/feedback
}
```

Notes:
- `choices[0].message.content` is your answer — reading only that makes routeForge
  a drop-in for OpenAI.
- **`message.content` is the *post-verification* answer, not the raw model output.**
  Step 9 (Output Controls & Verification) can change it: egress PII redaction scrubs any
  PII the model itself emitted (values the input gate never saw), and a request with
  `require_verification` set is **rejected** if the completion is unverifiable. On the
  common path — no PII in the completion and `require_verification` unset — `content` is
  the model's answer verbatim. The `VerificationRecord` in `trace` (`step:"verify"`)
  reports what step 9 did. The unmodified model output — and, for tool calls, the
  unredacted `function.arguments` — is kept internally as `raw_completion` /
  `raw_tool_calls`: popped before serialization, **never** a key on this response body
  or on `display.output`. It reaches telemetry only when the app is configured
  `capture_io: "full"`, and only into that app's own Langfuse project.
- **`usage`** follows OpenAI's shape. When the serving provider reports how many prompt
  tokens it served from its own prompt cache, the count is in
  `usage.prompt_tokens_details.cached_tokens`, exactly where OpenAI puts it. When the
  provider reports nothing (or no provider was called, e.g. a semantic-cache hit),
  `prompt_tokens_details` is **omitted** rather than sent as `null` or a guessed `0`.
  **Deprecated:** the flat `usage.cached_prompt_tokens` key is still sent beside it (`0`
  when unreported) for clients that started reading it before the nested shape existed
  (B43, 2026-11-11). It will be removed in a later release; read
  `prompt_tokens_details.cached_tokens` instead. The same rules apply to a stream's
  terminal usage frame.
- `model` is the slug; `model_display` is the human-readable name.
- `object` and `created` are **always** emitted, on every response shape (direct,
  cache hit and streaming). The `openai` SDK's `ChatCompletion` model
  rejects a response missing `created`, so both are set at the single post-model
  chokepoint every shape passes through (`app/api/routes.py:_finalize`).
- `policy.detected_entities` lists entity **types** (`US_SSN`, `EMAIL_ADDRESS`),
  never the values. Raw PII never appears in the response metadata. `sensitivity` is one
  of the four canonical values (`public | internal | confidential | restricted`), never a
  risk-class value like `"low"`. `app_policy_version` and `policy_mode` are always present
  — see [`per-app-config.md`](./per-app-config.md) for what each means.
- **Gateway evidence (B96).** `policy.verification_verdict`, `policy.failover_attempts` and
  `policy.backend_error_kinds` summarise, without free text, what only the gateway saw:
  the step-9 verdict (the same vocabulary as `routing_outcomes.verify_mode`), how many
  backend calls failed before the served one, and each failure's closed kind (`timeout`,
  `connect`, `http_429`, `http_4xx`, `http_5xx`, `context_overflow`, `local_error`,
  `other`). A failed effort-first re-send (B81 step 2a) is one of the kinds but not a
  failover attempt: it re-sent to the model that had already served, and that answer was
  kept. Its `routing_outcomes.backend_errors` entry carries `"effort_escalation": true`.
  They are on every response shape, the console record of a stream included, and
  on the trace as `sp.verification_verdict` / `sp.failover_attempts` /
  `sp.backend_error_kinds`. A live SSE stream does not carry the `policy` block.
- **Router-chosen reasoning effort (B81 step 2a).** `policy.reasoning_effort` (the level
  sent) and `policy.reasoning_effort_source` (always `"router"`) are present **only when
  the router sent a level** on the served hop — an opted-in app under `enforce`, in the
  treatment arm, on an on-prem endpoint that declared that level. Both keys are absent for
  a client's own `reasoning_effort` (never changed, and not echoed here), for shadow mode,
  the control arm, every abstain (high risk, verification, an escalation floor, a cloud
  candidate, an undeclared endpoint, …) and a cache hit, so those bodies are unchanged.
- `session_id` echoes the sanitized `X-RouteForge-Session` request header (`null` if you
  didn't send one or it failed validation) — an opaque workflow-run correlation label, never
  a policy input. See [`agentic-app-guide.md`](../guides/agentic-app-guide.md).
- `display` is additive metadata for the admin console's own drilldown (mode-appropriate
  redacted/raw copies of the prompt and completion, per the app's `capture_io`) — **not** a
  telemetry channel and not meant for API clients to consume; ignore it.
- `trace_id` is the Langfuse trace id, present only when telemetry export succeeded. Pass it
  as `trace_id` to `POST /v1/feedback` to attach a score to this request. `id` works too,
  as `request_id`, and needs no telemetry.

### The `trace` array

The trace is the "why." Each element is one of:

**`DecisionRecord`** — one per routing decision. RouteForge answers every
request with a single model call, so a request's trace carries one `router`
record (plus a `gateway` record when a candidate failed and the gateway fell
back). An application's agent loop produces one request, and therefore one
trace, per hop:

| Field | Meaning |
|---|---|
| `step` | `router` \| `gateway` |
| `chosen` / `chosen_display_name` | Model slug / human name selected |
| `chosen_tier` / `chosen_provider` | Tier and provider of the chosen candidate |
| `reason` | Human-readable rationale (the demo line) |
| `rejected[]` | Candidates not chosen — each `{name, provider, tier, reason, display_name}`, including "excluded by policy" |
| `est_cost_usd` / `actual_cost_usd` | Estimated vs actual USD for this call |
| `latency_ms` | This call's latency |
| `hop_index` | Index of this record within the request's trace (0 for the first) |
| `tokens_priced` / `tokens_out` | Post-compression prompt tokens the cost was computed on / completion tokens for this call |
| `quality_score` / `quality_source` | Expected quality and where it came from (`customer` \| `calibrated` \| `published` \| `tier_default`) |
| `reasoning_effort` | The client's requested `reasoning_effort` (B81). **Absent** when the request sent none. |
| `reasoning_effort_sent` / `reasoning_effort_source` / `reasoning_effort_reason` / `reasoning_effort_shadow` / `reasoning_effort_arm` | B81 step 2a, on `router` and failed `gateway` hops: the level on the wire for THIS hop's candidate, who set it (`client` \| `router` \| `none`), why the router chose or abstained (a closed reason code), the level it would send (shadow / both enforce arms), and the enforce arm (`treatment` \| `control`). Closed enums only; each is **absent** when null, and all five are absent when the deployment ceiling is `off`. Chosen per attempt, so a failover to a cloud candidate drops the router's level. |

**`VerificationRecord`** (`step:"verify"`) — `required, performed, passed,
entities_found, escalated, escalations_used, reason, latency_ms`.

**`CompressionRecord`** (`step:"compression"`) — `enabled, applied, bypass_reason,
tokens_before, tokens_after, reduction_pct, compressor, ccr_stored,
ccr_retrievals, ccr_retrievals_to_cloud, latency_ms`.

**`MemoryRecord`** (`step:"memory"`) — persistent-memory recall, counts only:
`recalled_count, tokens_recalled, recall_stayed_local, retrievals_to_cloud`.
Present only when persistent memory is enabled. No memory contents ever reach the
trace.

**`CacheRecord`** (`step:"cache"`) — semantic-cache decision, counts only:
`enabled, hit, bypass_reason, tokens_saved, cache_saved_usd, entries_size,
blocked_cloud_entries, latency_ms`. Present only when the semantic cache is
enabled. No query or response text ever reaches the trace.

---

## Tool calling

routeForge is a drop-in OpenAI endpoint for tool-using clients. Send `tools`
(and optionally `tool_choice`) exactly as you would to OpenAI; both are threaded
through the gateway to the backend unchanged, and the assistant turn comes back
in the standard shape:

```jsonc
"choices": [
  { "index": 0,
    "message": {
      "role": "assistant",
      "content": null,                         // null when the turn only requested tools
      "tool_calls": [
        { "id": "call_abc", "type": "function",
          "function": { "name": "get_order", "arguments": "{\"id\":\"4821\"}" } }
      ]
    },
    "finish_reason": "tool_calls" }             // "stop" for an ordinary answer
]
```

Switch on `finish_reason`: `"tool_calls"` means run your tools and replay the
result the normal way — append the assistant turn verbatim, then a
`{"role": "tool", "tool_call_id": "call_abc", "content": "…"}` message — and send
the whole list back as a new request.

`"length"` means the turn was cut off: the backend stopped at its limit, or the
completion used your whole `max_completion_tokens` / `max_tokens` budget. routeForge
reports `"length"` in that case even when the backend labelled the turn `tool_calls`, and
leaves any partial `tool_calls` in the message as received, so do not run them as if the
turn were complete. A backend's `"content_filter"` is passed through unchanged.

Three things specific to routeForge:

- **Your loop, not routeForge's.** A request carrying `tools` is served as a
  single completion. routeForge runs no agent loop of its own — the client drives
  the loop (see [`agentic-app-guide.md`](../guides/agentic-app-guide.md)).
- **Every turn is a fresh, independently-gated request, redacted per message.** A
  tool conversation keeps its roles and `tool_calls` / `tool_call_id` structure
  intact and the gate redacts **each message's text individually**, rather than
  flattening the whole request into one blob as the ordinary single-prompt path
  does. So data a tool pulled is detected and its residency enforced on the turn
  that carries it, with the tool round-trip still well-formed.
- **Compression, the semantic cache and persistent memory are all skipped.** They
  each assume that single flattened prompt, and Headroom would corrupt tool-call
  structure. The trace records
  `CompressionRecord.bypass_reason = "tool_calling"`.

---

## Streaming

Inbound streaming is a **per-app capability**, not a flat rejection. Your admin
sets your `AppPolicy.stream_mode` — one of `off | verified_then_stream |
stream_unverified | incremental_verify` (see
[`per-app-config.md`](./per-app-config.md) for what each mode guarantees).

If your app has no `stream_mode` set (or it's `off`) and the deployment rejects
inbound streaming (`server.reject_stream_requests`), sending `"stream": true`
still returns:

```
400
{"error": {"message": "streaming is not supported for this application: set the application's stream_mode (verified_then_stream, stream_unverified or incremental_verify)",
           "type": "invalid_request_error", "param": null, "code": "streaming_not_supported"}}
```

(All `/v1/*` errors use this envelope — see [Errors](#errors) below.)

Output verification (step 9) needs the **complete** response, which token
streaming can't provide without a partial-leak window — which is why streaming is
gated and why `onprem_only` / `require_verification` requests always fall back to
the fully-verified path regardless of `stream_mode`. (The dashboard's live
decision stream is a *separate*, admin-only channel — see
[Decision stream](#the-decision-stream-admin-only).)

### Streaming with `tools`

A tool-calling turn (`tools` offered, or `role: "tool"` results replayed) streams
**live** only for an app with `stream_mode: stream_unverified`, compiled
`client_output: raw` (e.g. `policy_mode: passthrough`), that is not `onprem_only` and has
no `require_verification` on the request. Text deltas and `delta.tool_calls` fragments
(`index`, then `id`/`type`/`function.name` on the first fragment, `function.arguments`
pieces after) arrive as the model produces them, and the stream finishes with
`finish_reason: "tool_calls"`. All other tool turns are served as one complete,
verified completion and then emitted as the same SSE shape (the whole `tool_calls`
in one frame) — no time-to-first-token benefit. See
[`stream_mode`](per-app-config.md#stream_mode).

### Token usage on a stream (`stream_options.include_usage`)

Send `"stream_options": {"include_usage": true}` to receive token usage on a stream,
exactly as OpenAI does. The stream then ends with one extra frame, after the
`finish_reason` frame and before `data: [DONE]`, whose `choices` array is empty:

```
data: {"id":"req-…","object":"chat.completion.chunk","created":…,"model":"…","choices":[],"usage":{"prompt_tokens":53,"completion_tokens":8,"total_tokens":61,"cached_prompt_tokens":32,"prompt_tokens_details":{"cached_tokens":32}}}
data: [DONE]
```

The numbers are RouteForge's own accounting, the same `usage` object a non-streamed
response carries (`prompt_tokens_details.cached_tokens` when the provider reported a
prompt-cache count, plus the deprecated flat `cached_prompt_tokens`). The frame is
emitted in every `stream_mode`. Without `include_usage: true` the stream is
unchanged and carries no usage frame. A stream that ends early (client disconnect)
or fails at the backend has no usage frame. Agent clients that size their context
from reported usage (for example Qwen Code's auto-compaction) need this set:
without it they fall back to a local estimate that can undercount token-dense
history badly (B53).

### Keepalive comments for long-running requests

When a request waits for a complete, verified answer — such as a tool turn, `verified_then_stream` streaming, or a request floored to the fully-verified path — RouteForge sends SSE keepalive comment lines every `server.stream_keepalive_s` seconds (default 5) once the answer takes longer than one interval. The format is `: keepalive` on a line by itself. OpenAI-compatible clients ignore comment lines, so keepalive frames do not affect request/response semantics. They are transparent to tool calling and standard streaming clients.

**Why keepalives matter:** Some OpenAI-SDK-based agent clients apply a separate request timeout (often 120 s) to connect and first response bytes. Without keepalives, a request that produces its first byte after 120 s abandons the backend work and retries, leading to overlapped computation and multiple identical usage rows. Keepalives are a few bytes each and hold the connection open.

### Late failures as SSE error frames

If an error occurs after the SSE stream has opened (status 200 is on the wire), the error is conveyed as an SSE frame:

```
data: {"error": {"message": "<detail>", "type": "<openai-type>", "param": null, "code": "<openai-code>"}}
data: [DONE]
```

**This shape changed (B49).** The frame used to carry the constant `"type":
"routeforge_error"` and `"code": <http-status>` (the integer status, e.g. `502`).
It now shares the exact same `(type, code)` mapping the non-streamed HTTP body
uses (see [Errors](#errors) below) — `type` is a real OpenAI error type
(`invalid_request_error`, `rate_limit_error`, `insufficient_quota`,
`server_error`) and `code` is a string code (e.g. `"context_length_exceeded"`),
never an integer. A failure now renders identically whether or not the
response had already started streaming. Anything parsing the old frame shape
by field type must be updated.

The message text is identical to what the HTTP error response would contain. Clients that parse SSE will raise an `APIError` on the error frame.

**Fast responses and rejections** — errors that occur before streaming starts (validation, policy gate, no-eligible-model checks) — still return their normal HTTP status code and do not use SSE frames.

### Client disconnect handling

When a client disconnects while waiting for a complete answer, the backend work is cancelled and the usage row is recorded with `status: cancelled`.

On a real-token stream (`stream_unverified` / `incremental_verify`), a mid-answer disconnect drains the remaining backend output to recover the request's normal accounting. If the backend fails during that drain, the request is recorded as `status: cancelled` (with its `cancelled` routing outcome), never left unmetered.

For non-streamed requests (`stream: false`), a disconnected client receives:

```
499  (empty body)
```

The `499 Client Closed Request` status indicates the request was abandoned by the client, not a server error.

**Streamed requests** that use real backend streaming (`stream_unverified`, `incremental_verify`) drain the backend to keep cost and token accounting accurate, even if the client has disconnected.

### Sessions and tracing

Without an `x-routeforge-session` header, the session id is derived from a hash of:

- The application id
- The first system message (if any)
- The first user message

The derived id is formatted as `auto-` followed by 24 hex characters: a keyed HMAC-SHA256 (no content stored), not a raw unkeyed hash — an unkeyed hash over raw pre-gate text would let a telemetry viewer who sees the redacted prompt brute-force a low-entropy redacted value (e.g. an SSN) against the exported id. The HMAC key is `SP_SESSION_ID_KEY` when set (any non-empty string); otherwise a random 32-byte key generated once per process, which means derived ids reset on restart and differ across replicas unless `SP_SESSION_ID_KEY` is set to the same value on every replica. Derivation itself is controlled by `server.derive_session_id` (default `true`) and can be disabled by setting it to `false`.

The session id is used for **trace and console grouping only**. Persistent memory (agent long-term context) is partitioned by the client-supplied `x-routeforge-session` header only; a derived session id does not change memory partitioning or affect memory semantics. An agent conversation with no header still groups into one session in Langfuse and the console as its history grows, without touching the memory partition it reads and writes.

### Workload tag

An optional label for the kind of work a request does, such as `claims.summary`. It
groups your requests in RouteForge's routing outcome records
([`routing-outcomes.md`](./routing-outcomes.md)). It **never affects routing** and is not
echoed on the response.

- Send it as the `x-routeforge-workload` header, or as `metadata.workload` in the body.
  The header wins whenever it is present, even if it is invalid.
- The value is lower-cased and must match `^[a-z0-9][a-z0-9._-]{0,63}$`.
- **An invalid tag is dropped, never rejected.** The request is served normally (`200`)
  and the outcome record notes that the tag was invalid.
- `metadata` is never forwarded to the backend.
- **Do not put personal data in it.** Like `x-routeforge-session`, it is a label for a
  kind of work, not an identifier for a person or a record. It is stored as given.

### Governance hint

An optional, per-call, **raise-only** narrowing for a client whose own governance
controller wants one call to run under tighter rules. The application must opt in
(`governance_narrowings`, see
[`per-app-config.md`](./per-app-config.md#governance_narrowings--letting-a-client-narrow-one-call-b95)).

```
x-routeforge-governance: state=M, placement=onprem_only, max_tier=mid, require_verification, no_cache
```

- Members are comma-separated, with optional spaces. `state=<label>` is **required**. The
  label is 1–64 characters, starts with a letter, uses `A–Z a–z 0–9 . _ : -`, and has at
  most 4 digits in total. It is redacted once, in the gate, with the request's own detector (the app's custom recognizers included) and cut to 64 characters; the response, the outcome row, the trace and `request_policy_version` carry that one value. When no detector runs for the app (detection off and nothing needs one) it is recorded as the grammar admits it -- client metadata, not scanned.
  RouteForge records it and does not verify it. **Do not put personal data in it.**
- The narrowings come from a fixed vocabulary. Each is optional and appears at most once:
  `placement=onprem_only`, `max_tier=cheap|mid|frontier`, `require_verification`,
  `no_cache`.
- It can only narrow. `placement` accepts only `onprem_only`, and nothing widens anything.
- **Strict, fail closed.** Each of the following is a `422 invalid_governance_hint`:
  - an empty value
  - an unknown or duplicate key, or a bad value
  - a flag with a value, or a valued key without one
  - a value over 256 characters, or the header sent twice

  The hint is never dropped or ignored.
- An app that has not opted in, or a narrowing outside its opt-in, gets
  `422 governance_hint_not_permitted`.
- The response's `policy` block echoes `governance_state`, `governance_narrowing` and
  `request_policy_version`. A request without the header carries none of them.

---

## Errors

**Every failure on `/v1/*` renders in the OpenAI error envelope (B49):**

```json
{"error": {"message": "...", "type": "invalid_request_error", "param": null, "code": "context_length_exceeded"}}
```

The HTTP status is unchanged from before this shape existed; only the body
changed. `param` is always present and `null` — routeForge never attributes a
failure to one request field. The OpenAI Python SDK reads `code`/`type` off
the inner `error` object, so `openai.BadRequestError.code` is exactly the
string in the table below — this is what let a real OpenAI-SDK client (the
origin of this fix) show a real message instead of "API error".

**`/admin/*` and `/api/*` are not affected** — those keep FastAPI's
`{"detail": ...}` shape, unchanged, because the admin console reads `detail`
directly. This envelope is `/v1/*` only.

Every error the inference endpoint can return:

| Status | `error.message` | `code` | Cause |
|---|---|---|---|
| `400` | `streaming is not supported for this application: set the application's stream_mode (verified_then_stream, stream_unverified or incremental_verify)` | `streaming_not_supported` | You sent `stream: true` and your app has no `stream_mode`; set one, or send `stream: false`. |
| `401` | `invalid or missing API token` | `invalid_api_key` | Missing/unknown/revoked token, or the application is disabled. **Fail closed.** A revocation reaches every replica within `server.auth_cache_ttl_s` seconds (default 5), including one made by a script or direct SQL outside the serving process (see [admin-setup §3](../guides/admin-setup.md#3-issue-and-revoke-tokens)). |
| `422` | *(FastAPI validation error, e.g. `messages: field required`)* | `invalid_request` | Malformed body — e.g. missing `messages`, or `max_tokens` / `max_completion_tokens` outside 1–1 000 000, or a message `role` longer than 32 characters (B82; any role name is accepted otherwise), or a `reasoning_effort` outside `none`/`minimal`/`low`/`medium`/`high`/`xhigh`/`max` (B81). Extra unknown fields do **not** cause this. |
| `422` | `no model is available for this request's policy: no candidates after residency filter: <counts and fixes>` | `no_eligible_model` | Nothing survived placement or app scope; the detail lists each reason and the field to change. Includes `excluded · reasoning effort '<level>' not declared (declares: …)` when a remaining model declared its `reasoning_efforts` without your level (B81; only ever for models your application may use). |
| `422` | `no model is available for this request's policy: no candidates for the requested reasoning effort: the request's risk floor is <tier> but no model at or above it declares reasoning effort '<level>' …` | `no_eligible_model` | Only models below the request's risk/escalation floor support your `reasoning_effort` (B81). A client's level never lowers the floor; send a level a floor-tier model declares, or ask the operator to onboard/declare one. Core: `reasoning_effort` + `risk_floor`. |
| `400` | `request exceeds the model's context window: <model>: This model's maximum context length is … -- shorten the conversation …` | `context_length_exceeded` | Prompt + `max_tokens` is larger than every tried model's context window. Compact or summarise the history, or lower `max_tokens`. Returned only when **every** candidate refused for this reason; retrying the same request will fail the same way. |
| `422` | `no model is available for this request's policy: no candidates after budget filter: cheapest candidate … estimated at $X … over the per-request cap $Y …` | `no_eligible_model` | Raise the app's `max_cost_usd_per_request`, lower `max_tokens`, or lower the model's price. The router has already tried cheaper allowed tiers. |
| `422` | `model request rejected: requested model '<model>' is not permitted or unavailable: <gate>` | `model_not_found` | The pinned `model` failed the named gate; `GET /v1/models` lists what this app can pin. |
| `422` | `response failed verification: <detail>` | `response_failed_verification` | Output leakage / verification failed. |
| `422` | `x-routeforge-governance: <what is wrong>` | `invalid_governance_hint` | The [governance hint](#governance-hint) is off-grammar. Fail closed: nothing ran. |
| `422` | `x-routeforge-governance: … not permitted for this application …` | `governance_hint_not_permitted` | The app has not opted in to governance hints, or not to that narrowing. |
| `422` | `unknown score_name: <name>` (`POST /v1/feedback` only) | `invalid_value` | `score_name` is not one of the recognized names. |
| `422` | `one of trace_id or request_id is required` (`POST /v1/feedback` only) | `invalid_value` | The feedback body names no request. |
| `429` | `rate limit exceeded for this application (max_rpm N)` | `rate_limit_exceeded` | Over your `max_rpm`. Carries `Retry-After` (seconds). Limits hold across replicas (B59). |
| `429` | `token rate limit exceeded for this application (max_tpm N; …)` / `request too large for this application's token rate limit: …` | `rate_limit_exceeded` | Over your `max_tpm`, or this one request's estimate exceeds it (it can never fit; `Retry-After: 60`). Carries `Retry-After`. |
| `429` | `too many requests in flight for this application (max_concurrent N)` | `rate_limit_exceeded` | Over your `max_concurrent`. `Retry-After: 1`. |
| `429` | `daily budget exceeded for this application` | `insufficient_quota` | Over your `max_spend_usd_per_day`. |
| `429` | `this API token has reached its spend cap …` / `this request's worst-case cost … exceeds what is left of this API token's spend cap …` | `insufficient_quota` | The token's `max_spend_usd` (B82). Permanent: `x-should-retry: false`, no `Retry-After` (issue a new token, or send a smaller `max_tokens`). |
| `429` | `this API token's spend cap is held by requests in flight …` | `insufficient_quota` | The token's other in-flight requests have reserved the rest of its cap. `Retry-After: 5`. |
| `500` | `internal error` | `internal_error` | Unexpected server-side failure. |
| `502` | `no backend could serve this request: … (last error: <model>: <ErrorType>: <message>)` | `backend_unavailable` | Every candidate failed upstream; the last upstream error is included. A context-window refusal mixed with any other failure stays `502`. When the request's only eligible endpoint failed, the message adds `; no failover candidate: the only eligible endpoint … failed`; when only candidates below the request's risk or escalation floor remain, it adds `; no failover candidate at or above the request's <risk floor\|escalation floor> (<tier>): …` -- failover never serves a request below that floor (2026-11-11). |
| `503` | `policy evaluation unavailable` | `policy_unavailable` | **Fail-closed:** the privacy gate itself errored. |
| `503` | `admission limits could not be checked; the request was refused rather than admitted unchecked` | `admission_unavailable` | **Fail-closed:** your app has a `max_rpm`/`max_tpm`/`max_concurrent` and the limiter's database errored. `Retry-After: 5`. |
| `503` | `no endpoint has capacity for this request: every endpoint eligible for this request is at its concurrency limit (max_concurrent): <slugs>; retry shortly` | `endpoint_capacity_exhausted` | Every endpoint that could serve the request is at its onboarded `max_concurrent` (B82), shared by every app. `Retry-After: 1`. `error.conflicting_core` has no requirements and state `at_capacity: [slugs]` -- capacity is endpoint state, never policy. Returned only when no backend call failed (a mix stays `502`). |
| `503` | `the API token's spend cap could not be checked; …` | `admission_unavailable` | **Fail-closed:** the token has a `max_spend_usd` and its ledger (or the model registry pricing it) could not be read. `Retry-After: 5`. |
| `503` | `policy evaluation unavailable: detector queue full, retry later` | `detector_overloaded` | **Fail-closed, transient (B119):** the PII detector executor this request's gate needs already has `detector_executor.max_queued` jobs waiting (`config/serving.yaml`, default 64). Nothing past the gate ran; retry with backoff. |

**Which codes are whose.** `context_length_exceeded`, `invalid_api_key`,
`model_not_found`, `rate_limit_exceeded`, `insufficient_quota` and
`invalid_value` are **OpenAI's own codes** — the ones a client's existing
`except openai.BadRequestError` branches already look for. `no_eligible_model`,
`response_failed_verification`, `streaming_not_supported`,
`invalid_governance_hint`, `governance_hint_not_permitted`,
`backend_unavailable`, `policy_unavailable`, `detector_overloaded`, `admission_unavailable`,
`internal_error` and `invalid_request` are **routeForge's own** — conditions OpenAI has no
equivalent for. routeForge
never reuses an OpenAI code for a condition OpenAI does not have (a policy
rejection is never dressed up as `insufficient_quota`, for example). An
`HTTPException` raised on `/v1/*` with no code registered for it still renders
a valid envelope: `type` falls back to the status class
(4xx → `invalid_request_error`, 5xx → `server_error`) and `code: null` — this
should not currently be reachable for any status in the table above, but the
fallback exists so a future addition can't ship without a valid envelope.

**Client-side example** (the OpenAI Python SDK):

```python
import openai

client = openai.OpenAI(base_url="http://<host>:<port>/v1", api_key="rf_live_...")
try:
    client.chat.completions.create(model="auto", messages=[...])
except openai.BadRequestError as e:
    if e.code == "context_length_exceeded":
        # shorten the conversation and retry
        ...
```

Things that surprise people:

- A **bad token is `401`, never `403`.** There is no `403` on this endpoint.
- `onprem_only` + no healthy on-prem model → **`422 no model is available…`**,
  never a silent cloud call.
- The `503` is now narrow: **only** a privacy-gate error. "No candidates" is
  `422`, a request too large for the context window is `400`, backend exhaustion is `502`, and an agent step-cap is `500` — each maps
  to its own honest status rather than a catch-all `503`.

Handle `429` with backoff; treat a `422`/`503` rejection as "routeForge declined
to serve this safely," not "server crashed."

---

## `GET /v1/models`

App-token authenticated (same `Authorization: Bearer rf_live_…` as inference;
`401` without a valid token). Returns the OpenAI model list, **scoped to your
application**: exactly the ids you may send as `model` on
`/v1/chat/completions`. The list applies your app's residency,
`allowed_providers`, `allowed_tiers` and `allowed_models`, plus per-model
onboarding restrictions, and drops disabled models.

```json
{"object": "list",
 "data": [{"id": "qwen3.8-27b", "object": "model", "created": 0, "owned_by": "onprem",
           "max_model_len": 131072}]}
```

**Aliases.** If your application's policy has `model_aliases` (see
[`per-app-config.md`](per-app-config.md#model_aliases----stable-names-for-pinned-models)),
each alias whose target your app may request is listed too, after the slugs:

```json
{"id": "df.patch-worker", "object": "model", "created": 0, "owned_by": "alias",
 "alias_of": "qwen3.8-27b", "max_model_len": 262144}
```

`alias_of` is the model the alias resolves to now (an extra field OpenAI
clients ignore); `max_model_len` is the target's, under the rule below. An
alias whose target is filtered out of this list (residency, allowlists, a
disabled model) is omitted with it. If an alias shares its name with a slug,
the alias wins at request time, so only the alias entry is listed.

A request whose content raises residency (for example PII under an
`onprem_only` rule) can narrow the choice further than this list. `created` is
always `0`. Omitting `model` still lets RouteForge route.

**`max_model_len` (B50).** An onboarded (on-prem) model's context window, in
tokens — vLLM's own field name, used here because it's the one clients
already read. Present only when known and **omitted entirely** (never `null`
or `0`) when it is not — a static cloud pool entry from `pricing.yaml`/
`routing.yaml` has no such column and always omits it. The value is captured
from the endpoint's own `GET /models` (`max_model_len`) when the endpoint
onboards or is edited, or set explicitly by the operator; it is **never
guessed**, and **routeForge does not enforce it** — publishing the number
does not stop an oversized request from being sent. An oversized request
still fails upstream and returns as this endpoint's own `400
context_length_exceeded` (B36; see [Errors](#errors) above). See
[`onboarding-models.md`](../guides/onboarding-models.md) for how the value is
captured and kept current.

---

## `GET /v1/token` (B154)

App-token authenticated, exactly like `/v1/chat/completions`: the same
`Authorization: Bearer rf_live_…` (and `x-routeforge-session` for a
session-bound token). Describes **the calling token only** — its identity and
its B82 lifetime spend — so a client holding nothing but its token can stop
cleanly before the cap refuses a request mid-task.

```json
{"object": "token", "token_id": "tok_…", "application_id": "my-app", "name": "attempt-1",
 "max_spend_usd": 5.0, "spent_usd": 1.2345, "reserved_usd": 0.02,
 "remaining_usd": 3.7455, "as_of": "2026-12-28T08:00:00.123456+00:00"}
```

- `spent_usd` and `reserved_usd` are the figures the admin view shows for the
  token, read from the same credential ledger: `spent_usd` is settled spend
  (plus any lapsed reservation, which is already owed), `reserved_usd` the
  worst cases of the token's requests still in flight.
- `remaining_usd` = `max_spend_usd − spent_usd − reserved_usd`, floored at `0`.
  It is a snapshot (`as_of`): a request admitted after it can still be refused
  with `429 insufficient_quota` if its own worst case does not fit.
- **Uncapped token:** `max_spend_usd` and `remaining_usd` are `null`;
  `spent_usd` and `reserved_usd` are `0` (B82 meters only capped tokens — the
  app's usage rows still record its spend).
- **Exactly these fields.** The token's B143 scope (`workload`,
  `allowed_aliases`) is **not** returned: an operator label such as a study-arm
  name must not be readable by the holder (in a blinded study the agent under
  test holds the token). Note that `name` is returned, so don't put a label the
  holder must not see in the token name. The call takes no model and no
  workload, so a scoped token needs no `x-routeforge-workload` header here.
- **Service credential (`rf_svc_…`):** `403 service_credential_not_a_token`. It
  is not an inference token and has no spend; nothing about it is returned.
- **Errors:** a missing, unknown, revoked or expired token, a session mismatch
  or a disabled application is the same `401 invalid_api_key` envelope
  `/v1/chat/completions` returns. Each 401 logs one content-free WARNING line
  (`event: token_self_read_unauthorized`, `request_id`, `reason`), never the
  bearer; it is not counted in `routeforge_requests`. A ledger read failure for a capped token is
  `503 admission_unavailable` with `Retry-After: 5` (never a guessed figure).
- **Self-read log (B155).** Each `200` writes one row to the `token_self_reads`
  table: `token_id`, `application_id`, `at` (UTC), and the `User-Agent` and
  `x-routeforge-session` header values (each cut to 200 characters, `null` when
  absent). Any credential-shaped text in either (`rf_<env>_…`, and the caller's
  own secret even without its prefix) is stored as `[token]`. No IP, no other header, never the token or its hash. A refusal
  (401, 403, 503) writes nothing. The write is best effort: if it fails the
  response is the same `200` and one WARNING line
  (`event: token_self_read_record_failed`) is logged with `token_id`,
  `application_id`, the `at` the row would have had, a fresh `request_id` and
  the error class, so a lost read can still be placed on an attempt. Never the
  token or the header text.
  Rows are pruned after `serving.yaml` `outcomes.retention_days` (default 90).
  Read them with [`GET /admin/token-self-reads`](#get-admintoken-self-reads-admin-b155).
- **Not a model request.** No policy gate (there is no content), no admission
  ticket or `max_rpm`/`max_tpm` charge, no usage row, no `routing_outcomes`
  row, no credential reservation. The response never carries the token's
  secret or hash, another token, or another application's data; nothing in
  the query string or headers selects a different token.
- **Known behaviour.** An uncapped token's `spent_usd: 0` means *not metered*,
  not "nothing spent" (the admin view shows `null`). Calls are not throttled
  (no `max_rpm` applies). Every call reads the database — the token row and,
  for a capped token, the ledger — even on an auth-cache hit, so a token revoked
  on another replica stops reading at once; and, like any authenticated `/v1`
  call, it stamps the token's `last_used_at`, so a monitor that only polls this
  endpoint keeps an idle token looking recently used.

---

## `POST /v1/feedback`

App-token authenticated (same `Authorization: Bearer rf_live_…` as inference).
Posts an evaluation/RLHF score for a prior request straight to your app's **own**
residency-local Langfuse project — never the shared project.

Body — `{ request_id?, trace_id?, score_name, value, comment?, corrected_output? }`.

- **Name the request** by `request_id` (the response `id`), by `trace_id`, or both. At
  least one is required; neither gives `422 one of trace_id or request_id is required`.
  `request_id` works without telemetry. With only `request_id`, the Langfuse post uses
  that request's own `trace_id`, if it has one.
- `score_name` must be one of `route_correct`, `preferred_model`, `failure_type`,
  `quality`, `corrected_output` (otherwise `422 unknown score_name: …`).
- `value` is a number or a string. A string is stored locally only if it matches
  `[A-Za-z0-9._:/-]{1,100}` (so a model slug such as `nvidia/llama-3.1-nemotron-nano-8b-v1`
  fits); a number only if it is finite.
- `comment` and `corrected_output` go to your Langfuse project only. RouteForge never
  stores their text itself.

Returns `{"stored": <bool>, "recorded": <bool>}`, always HTTP `200`:

- `stored` — the score reached your app's own Langfuse project. `false` when your app
  has no provisioned project or no trace id is known. A missing project is not an error.
- `recorded` — the score was written to RouteForge's own outcome records
  ([`routing-outcomes.md`](./routing-outcomes.md) §6). Lookups are scoped to your
  application: a request that belongs to another app is treated exactly like one that
  does not exist, and gives `recorded: false`. Also `false` when outcome records are
  switched off, or `value` fails the checks above.

---

## `GET /admin/outcomes/export` (admin or service credential)

Not for applications: it needs the admin session cookie or a service credential
(`Bearer rf_svc_…`), not an app token (`401` without either). A service credential is
scoped to its own application: `application_id` omitted means its own application, any
other value is `403` (`service credential is scoped to another application`). It streams RouteForge's routing outcome records, with their feedback, as
NDJSON (`application/x-ndjson`), one `routeforge.outcome/v1` record per line, across all
applications (admin) or its own application (service credential).

| Parameter | Default | Notes |
|---|---|---|
| `since`, `until` | the last 7 days | ISO-8601; a value with no offset is UTC; a bad value is `422` |
| `application_id` | all | filter to one application |
| `limit` | `100000` | capped at 100 000; below 1 is `422` |

Errors use FastAPI's `{"detail": ...}` shape, like the rest of `/admin/*`. The records
hold ids, enum values, numbers, entity types and version hashes only, never request or
response text. Line format, columns and an example:
[`routing-outcomes.md`](./routing-outcomes.md) §7.

---

## `GET /admin/token-self-reads` (admin) (B155)

Admin session only (`401` without it; an app token or a service credential is
also `401`). Lists the `token_self_reads` rows, one per successful
[`GET /v1/token`](#get-v1token-b154), ordered by `at` — so a study can tell its
runner's reads (between attempts) from a read made during an attempt by
anything else holding the token.

| Parameter | Default | Notes |
|---|---|---|
| `application_id` | all | repeat it or comma-separate it (`?application_id=a,b`) |
| `since`, `until` | unbounded | ISO-8601, inclusive; no offset means UTC; unparseable or `since` > `until` is `422` |
| `limit` | `10000` | 1 to 100 000; outside that is `422` (never silently lowered) |
| `after_at`, `after_id` | none | the previous page's `next_after_at` / `next_after_id`; give both or neither (`422`) |

```json
{"object": "list", "data": [
  {"token_id": "tok_…", "application_id": "my-app",
   "at": "2026-12-28T08:00:00.123456+00:00",
   "user_agent": "study-runner/1.0", "session": "attempt-7"}],
 "has_more": true, "next_after_at": "2026-12-28T08:00:00.123456+00:00",
 "next_after_id": 4812}
```

Content-free: ids, an instant, and two header values cut to 200 characters.

**Paging.** `has_more: true` means rows matched that this page left out. To get
the next page, repeat the call with the same filters plus
`after_at=<next_after_at>&after_id=<next_after_id>`; stop when `has_more` is
`false` (both `next_*` are then `null`). The cursor is a keyset on (`at`, `id`),
so a paged export returns every row exactly once, in order. **An export is
complete only when the last page says `has_more: false`.**

A read still being committed when the cursor passes its `at` can be missed by that
export (a window of milliseconds; the next export includes it). For a complete
audit, set `until` a few seconds in the past.

---

## `GET /admin/applications/{app_id}/cache-report` (admin) (B82)

`?key=<trajectory key or session label>&kind=trajectory|session` (default
`trajectory`; anything else is a 422). The prompt-cache report of one trajectory
(`routing_outcomes.trajectory_key`) or one client session (`x-routeforge-session`):

| Field | Meaning |
|---|---|
| `calls` | served model calls (semantic-cache hits excluded) |
| `semantic_cache_hits` | requests RouteForge's own response cache answered (no model call) |
| `input_tokens`, `cached_tokens` | prompt tokens sent, and those the endpoint reported cached |
| `resent_tokens` | Σ over calls with a predecessor of max(0, min(previous prompt, this prompt) − cached) |
| `hit_rate` | `cached_tokens` / prompt tokens of calls whose endpoint reports cache counts |
| `cost_usd`, `realised_saving_usd`, `estimated_uncached_cost_usd` | Σ usage `cost_usd`; Σ `prompt_cache_saved_usd`; their sum |
| `misses_by_cause` | count per `routing_outcomes.cache_miss_cause` ([routing-outcomes §3.6](routing-outcomes.md#36-cache_miss_cause-why-a-prompt-cache-miss-happened-b82)) |
| `endpoints[]` | per served endpoint: `cache_kind` (`self_hosted_prefix_cache` for `onprem`, else `provider_prompt_cache`), calls, input/cached tokens, `reports_cache` |

Content-free: counts, endpoint names, money. At most 5 000 rows per key.

## `GET /admin/pricing-warnings` (admin) (B125)

`?hours=` (1-8760, default 720). Explains a negative Saved figure from prices alone:
`{window_hours, baseline: {model, input, output, cached_input}, warnings: [{model, kind,
fields, message}]}`. `kind` is `price_above_baseline` (the model's input and/or output price
exceeds the baseline's) or `no_cached_price` (the baseline has a cached-input rate, the model
has none and served cached tokens in the window; those bill at the full input rate). Only
models that served `ok` traffic in the window are named, including ones disabled since;
a served model with no price is skipped. Content-free, read-only.

## `GET /admin/rejections` (admin)

Refused requests, newest first (B128). Request history stores served requests only; this
view reads the refused ones from `usage_records` (`status = rejected`, with the B135
`reason`) and joins the `routing_outcomes` row for the same request when one exists.
Admin session cookie required (`401` without). No new table.

| Parameter | Default | Notes |
|---|---|---|
| `application_id` | all | filter to one application |
| `reason` | all | one of `budget`, `content_blocked`, `content_guard_unavailable`, `pinned_model`, `no_eligible`, `context_overflow`, `verify_failed`, `rate_limited`, `credential_cap`, `at_capacity`, or `unknown` (rows with no recorded reason); anything else is `422` |
| `since`, `until` | `until` = now, `since` = `until` minus 7 days | ISO-8601; a value with no offset is UTC; a bad value is `422`. The effective values are echoed in the response |
| `include_errors` | `false` | `true` adds `status = error` rows (backend failures) to the `rejected` rows |
| `limit` | `100` | capped at `1000`; below 1 is `422` |
| `offset` | `0` | below 0 is `422`. Offset paging: pages can shift when new rows arrive between requests |

Response: `items`, `total` (rows matching all filters), `limit`, `offset`, the effective
`since` and `until`, and `counts_by_reason`. `counts_by_reason` covers the whole window (application, time and
`include_errors` filters) but not the `reason` filter, so it still lists the other reasons;
a NULL reason counts as `unknown`. Each item:

```json
{"request_id": "...", "created_at": "2026-12-01T12:03:00+00:00",
 "application_id": "default", "application_name": "Demo", "status": "rejected",
 "reason": "content_blocked", "model": "-", "provider": "-", "tier": "-",
 "cost_usd": 0.1, "guard_cost_usd": 0.1, "outcome_status": "content_blocked",
 "guard": {"step": "content_guard", "verdict": "block", "layers": [
   {"layer": "deterministic", "model": null, "outcome": "block",
    "categories": ["confidential_topic"], "rule_ids": ["no-falcon"], "error": null}]}}
```

`model`, `provider` and `tier` are `-` when the request was refused before routing.
`outcome_status` is the `routing_outcomes.status` for the request, or `null` when no
outcome row exists (outcome records off, or pruned). `guard` (B152) is the
`routing_outcomes.guard_block` of a `content_blocked` / `content_guard_unavailable` row: the step
(`content_guard`, or `content_guard_output` for an output-check 503), the verdict (`block` or
`error`), and each non-`allow` layer's name, model slug, outcome, categories, rule ids and
error code, plus `action` (`monitor` / `enforce`) when the app's guard uses `category_actions`; the
console lists the enforcing layer first and marks the others "(monitor)". It is `null` for every other refusal and when no outcome row exists. Rows hold ids, enums
and numbers only, never request or response text.

---

## `GET /admin/content-guard/presets` (admin)

This endpoint reads the content guard's deployment settings (B131). Presets live in
`config/serving.yaml` `policy:` and cannot be written through the API. An admin session
cookie is required; without one the response is `401`.

```json
{"required": "enforce", "default_preset": "baseline",
 "presets": [{"name": "baseline", "mode": "enforce", "layers": ["deterministic", "classifier"],
              "category_actions": {"violence": "enforce"}, "check_output": false}]}
```

- `required` is `policy.content_guard_required`, the ceiling.
- `default_preset` is the preset an app with no guard runs under that ceiling.
- Each preset returns its name, mode, layer names, category actions and `check_output`.
  Rule values and judge policy text are never returned.

---

## `POST /admin/applications/{app_id}/tokens` — `max_spend_usd` (B82)

Optional `max_spend_usd` (finite, `> 0`, `≤ 1 000 000`, else 422) caps what the token may
ever spend; see [per-app-config](per-app-config.md#per-credential-spend-cap----max_spend_usd-on-a-token-b82).
The response and every token in `GET /admin/applications[/{id}]` carry `max_spend_usd`,
`spent_usd` (settled) and `reserved_usd` (in-flight worst cases); the last two are `null`
for an uncapped token. The token itself reads the same figures with
[`GET /v1/token`](#get-v1token-b154) (B154).

## `GET /admin/infra/models` — `liveness` (B156)

Each row carries `liveness`: this replica's periodic liveness check of the endpoint,
`{ "state": "up" | "down" | "unknown", "last_ok_at", "last_checked_at",
"consecutive_failures", "last_error_kind" }` (timestamps ISO-8601 or `null`).
`last_error_kind` is one of `timeout`, `connect`, `http_4xx`, `http_5xx`, `auth`,
`bad_response`, `model_not_served`, or `null`. `unknown` means not checked yet; a disabled
row is never checked. `liveness` is `null` when `model_liveness.enabled` is false. It is
observational: it never changes `enabled`, `probe_status`, `circuit` or routing. See
[onboarding-models §(c1)](../guides/onboarding-models.md#c1-liveness-vs-probe_status-b156).

## `POST`/`PUT`/`GET /admin/infra/models` — `max_concurrent` (B82)

Optional `max_concurrent` (whole number 1–100 000, `null` = no limit; full-replace on PUT
like the other optional fields): see [onboarding-models §(b4)](../guides/onboarding-models.md#b4-max_concurrent--per-endpoint-concurrency-admission-b82).

## `POST`/`PUT`/`GET /admin/infra/models` — declared capacity (B66)

Optional `declared_requests_per_minute`, `declared_tokens_per_minute`, `declared_output_tokens_per_minute`: finite
numbers > 0 (`null` = not declared; full-replace on PUT). **Declarations only** — nothing at
request time reads them; `max_concurrent` above is the one enforced limit and is the
simulator's `max_concurrency`. Listed back by `GET`, and exported in
`GET /admin/config-snapshot`. See
[onboarding-models §(b5)](../guides/onboarding-models.md#b5-declared-capacity--what-the-offline-simulator-reads-b66).

## `POST`/`PUT`/`GET /admin/infra/models` — `reasoning_efforts` (B81)

Optional `reasoning_efforts`: a non-empty list of `none`, `minimal`, `low`, `medium`,
`high`, `xhigh`, `max` — the levels the operator **declares** the endpoint supports (never
probed or verified). `null`/omitted = not declared (full-replace on PUT). Stored
de-duplicated in that canonical order; an empty list, an unknown level or a non-list is
`422`. **Enforced:** a request whose `reasoning_effort` the declaration leaves out cannot be
routed to this model. Listed back by `GET`, folded into `sp.endpoint_registry_version` when
declared, and exported in `GET /admin/config-snapshot`. See
[onboarding-models §(b6)](../guides/onboarding-models.md#b6-reasoning_efforts--declared-reasoning-effort-levels-b81).

## `POST`/`PUT`/`GET /admin/infra/models` — endpoint API key fields (admin-only)

The full onboarding body is in
[`onboarding-models.md`](../guides/onboarding-models.md#b-onboard-it); these are the
key fields (B68), detailed in its section (b3):

| Field | In | Notes |
|---|---|---|
| `api_key` | request | The endpoint's bearer token, stored encrypted with `ENCRYPTION_KEY` and never returned. `422` (nothing stored or probed) if sent with `api_key_env`, if not printable ASCII without spaces/control characters (empty included), or if `ENCRYPTION_KEY` is unset or shorter than 32 bytes. On `PUT`: omitted = keep the stored key — but `422` if the endpoint's scheme/host/port changes; `null` = remove it; a value = replace it, clear `api_key_env` and re-probe. `POST` never keeps a prior row's key. |
| `api_key_env` | request | Name of an env var in the API container. Sending it removes any stored key. On `PUT`: omitted = keep the stored name (B153; `422` if the endpoint's scheme/host/port changes); explicit `null` = clear it. |
| `api_key_source` | response | `"stored"` \| `"env"` \| `null`. On `GET` rows and the `POST`/`PUT` acks. |
| `api_key_hint` | response (`GET`) | Last 4 characters of a stored key of 12+ characters; otherwise `null`. |

Neither the key nor its ciphertext appears in any response, the config snapshot,
traces, outcome rows or logs. A rotated key is used at once by the replica that took the
write and by every other replica within `routing.quality_refresh_s` (60 s default).

## `POST /admin/quality/calibrations` (admin-only)

Admin-only, like every route in this section (`401` without the admin session cookie).
Validates and, unless `?dry_run=true`, applies a `recommendation.json` produced by
`scripts/quality_recommend.py` — the offline, human-approved quality-calibration workflow
(P2b-3). Body is the recommendation file as-is; query params `dry_run` (default `false`)
and `force_registry_mismatch` (default `false`).

A validation failure (unsupported schema, a `set_id` that doesn't match the file's own
content hash, an unknown model, a unit `workload` that is not null or a lower-case
workload slug, an out-of-range score, duplicate `(model, workload)` units, no recommended
units and no lower bound, a recommended or `no_change` unit whose `ci_low` is non-finite,
outside `[0, 1]` or above its `mean`, or a registry-version mismatch without
`force_registry_mismatch`) is `422`
and writes nothing. Re-applying an already-applied `set_id` is `409`. A dry run previews
each recommended unit's current effective quality/source and proposed score, whether a
`customer` row would still win (`customer_wins`), and any more specific existing rows
that will keep winning for their workload (`shadowed_by`), without writing anything. A
dry run also returns `bounds`, the list of calibrated lower bounds (`{model, workload,
lower, ci_level}`) an apply would store for the quality-floor router, one per
`recommended` or `no_change` unit that carries a `ci_low`. An apply writes one
`model_quality` row per recommended unit plus one `model_quality_bounds` row per bound
(a file of only `no_change` units with `ci_low` is a valid bounds-only set), refreshes this replica's
routing quality snapshot immediately, and returns `{"set_id", "applied", "refreshed",
"registry_version_match", "forced"}`. Apply and revert each log one JSON audit line.

## `GET /admin/quality/calibrations` (admin-only)

Lists applied calibration sets: `[{"set_id", "applied_at", "units", "bounds"}, ...]`,
newest first. `units` counts score rows, `bounds` lower-bound rows; a bounds-only set has
`units: 0`. A set applied before bounds existed shows `bounds: 0`: revert it and re-apply
the same file to give it bounds. Re-apply only the newest set, or several sets in their
original oldest-to-newest order: the newest `calibrated_at` wins per key, so re-applying an
older set while a newer one exists makes it outrank the newer one. A changed registry may
need `force_registry_mismatch=true`.

## `DELETE /admin/quality/calibrations/{set_id}` (admin-only)

Reverts one applied set (deletes its `model_quality` and `model_quality_bounds` rows and
refreshes this replica's snapshot immediately) and returns `{"set_id", "deleted"}`, where
`deleted` counts score rows plus bound rows. `404` if `set_id` is not an applied set. Other sets and any
`customer` row are untouched.

Full field reference, the estimator, the replay diff, precedence and the refresh
behaviour: [`quality-calibration.md`](./quality-calibration.md).

## Quality floors on the admin API and the response (B80)

Quality-floor routing is off by default. Reference:
[`per-app-config.md`](./per-app-config.md) `quality_floors`.

- **Per-app policy.** `PUT /admin/applications/{id}/policy` accepts `quality_floors`
  (`{workload: number in (0, 1]}`) and `quality_floor_mode` (`off | shadow | enforce`);
  A stored `null` means inherit (none). A `null` or omitted value in the PUT body leaves the stored value unchanged; to clear one, name it in `reset` (`reset: ["quality_floors"]`). A malformed value is `422`. The policy read returns both.
- **`GET /admin/me`.** The `deployment` envelope gains `quality_floors`:
  `{"mode": "off", "workloads": {"claims": 0.8}}`, the deployment default mode and floors,
  so a client can show an app's value beside the one it can only raise.
- **Chat completion response.** `policy.quality_floor` carries the quality-floor record of
  the served router hop (floor, mode, workload, status, the chosen model's lower bound and
  its source, every eligible candidate's bound); `null` when no floor decided the request.
  Shape: [`routing-observability.md`](./routing-observability.md) §6.

---

## Router-chosen reasoning effort on the admin API (B81 step 2a)

Off by default at every level. Reference:
[`per-app-config.md`](./per-app-config.md) `reasoning_effort_routing`.

- **Per-app policy.** `PUT /admin/applications/{id}/policy` accepts
  `reasoning_effort_routing` (`off | shadow | enforce`), `reasoning_effort_sample_rate`
  (a number in `[0, 1]`) and `reasoning_effort_workloads` (a non-empty
  `{workload: level}` map, each level inside the deployment's current `levels` range).
  A stored `null` means inherit. A `null` or omitted value in the PUT body leaves the
  stored value unchanged; to clear one, name it in `reset`. The policy read returns all
  three as stored.
- **`422`s, each naming the field:** a mode that is not one of the three values (case
  matters); a sample rate that is not a finite number in `[0, 1]` (`true` and `"0.5"` are
  refused); a workload map that is not a map, is empty, has a key outside the workload
  grammar (`^[a-z0-9][a-z0-9._-]{0,63}$`), or has a value that is not a level or lies outside
  `levels` (default `low..high`, so `xhigh` is refused). `enforce` under a lower deployment
  ceiling is accepted and shown capped.
- **`effective`.** The application read gains `effective.reasoning_effort_routing` (the
  ceiling-capped mode; `off` when a stored value no longer parses) and
  `effective.reasoning_effort_sample_rate`.

## `GET /metrics`

No auth. A Prometheus scrape surface (in-process exporter; `503 metrics
unavailable: install the observability extra` when the `observability` extra
isn't installed). Bounded labels only — no tenant or PII. See
[`routing-observability.md`](./routing-observability.md).

---

## `GET /health`

No auth. `{ "status", "backend", "models": [...], "unavailable": [{"model", "reason"}], "schema_missing": [...] | null, "schema_too_narrow": [...] | null, "content_guard_presets_missing": [...] | null, "models_unreachable": N | null, "model_liveness": "pending" | "ok" | "degraded" | "disabled" | "unavailable", "version"?, "commit"? }`.
`status` is API liveness; `models` excludes known-down models (open circuit or
non-healthy probe), which appear under `unavailable`. `schema_missing` lists DB
columns the code expects but the live DB lacks; `null` means the boot-time
check did not run (it errored). `schema_too_narrow` lists widened columns (the migration
script's `WIDEN` list, for example `routing_outcomes.status`) whose live `VARCHAR` is
narrower than the code writes. Postgres only: SQLite does not enforce lengths, so the list is
always empty there. `null` again means the check did not run. Either list being non-empty
means `scripts/migrate_app_policies.py` has not been run.

`content_guard_presets_missing` (B131) lists, by name only, the guard presets that a
stored app references but `serving.yaml` no longer defines. Those apps fail closed, with a
`503` on every request. The app ids appear only in the startup log line
`CONTENT_GUARD_PRESET_MISSING`. A `null` value means the startup check did not run.

`models_unreachable` (B156) is how many enabled onboarded models this replica's liveness
check last found not answering, with `model_liveness: "degraded"` when it is above 0
(`"pending"` until this replica's first sweep has finished; a model disabled since the last
sweep is not counted). If the read itself fails, the value is `null` with
`"unavailable"`, and the call still returns 200. It is
a count only, never slugs (the slugs are on `GET /admin/infra/models`), and `null`
(`model_liveness: "disabled"`) when the check is off. It never changes `status`, the HTTP
status code or `models`, so a dead backend never fails a liveness or readiness probe.

The call has no side effects on
breaker state.
`version` (B148) is the running release, exactly the `RELEASE_VERSION` build arg the image
was built with (`ROUTEFORGE_VERSION` in its environment); `commit` is `RELEASE_COMMIT`
(`ROUTEFORGE_COMMIT`), never derived. Each key is **omitted** when its value is unset or
empty, so a missing field means "not given". Both are read once at startup.
Use it for readiness checks.

---

## The decision stream (admin-only)

`GET /api/stream` is a Server-Sent Events feed of live `DecisionRecord`s that
powers the dashboard's flow visualizer. **It is gated by the admin session
cookie, not your app token** — your application cannot subscribe to it. To
observe your own traffic programmatically, read the `trace` array in each
response, or ask your admin for access to your Langfuse project.

For completeness, the wire format: `text/event-stream`, a `: connected` comment on
open, `: ping` heartbeats every 15s, and `data: <json>\n\n` events of shape
`{"type":"request","summary":{…}}` and `{"type":"step","request_id":…,"index":…,"record":{…}}`.
There is no replay on connect; backfill via `GET /api/requests`.

`GET /api/requests` and its drill-down read the shared `request_snapshots` table. The
snapshot is written off the response path, in batches: the replica that served a
request always shows it (it writes its buffer before answering a console read), and
other replicas see it — and receive its live-stream events — within one flush interval
(default 1 s; `SP_SNAPSHOT_FLUSH_S`, a positive number of seconds, checked at boot). Buffered snapshots are written on graceful
shutdown. Each replica prunes the table to its newest `SP_SNAPSHOT_CAPACITY` (500)
rows every 100 of its own writes, so it can briefly hold up to 99 more rows per
replica.

---

## Minimal working examples

**curl**

```bash
curl http://<host>:<port>/v1/chat/completions \
  -H "Authorization: Bearer rf_live_x7Kp...your-token" \
  -H "Content-Type: application/json" \
  -d '{"model":"auto","messages":[{"role":"user","content":"Summarize this ticket: ..."}]}'
```

**Python (official OpenAI SDK — there is no routeForge SDK)**

```python
from openai import OpenAI

client = OpenAI(base_url="http://<host>:<port>/v1", api_key="rf_live_...")

resp = client.chat.completions.create(
    model="auto",                 # router chooses; a concrete slug pins to that model
    messages=[{"role": "user", "content": "Summarize this ticket: ..."}],
)
print(resp.choices[0].message.content)

# routeForge extensions ride alongside the standard fields:
raw = resp.model_dump()
print(raw["model_display"], raw["cost"]["total_usd"])
for rec in raw["trace"]:
    print(rec["step"], rec.get("chosen"), rec.get("reason"))
```

The OpenAI SDK ignores unknown response fields, so `resp.choices[0].message`
works normally; reach the routeForge extras via `resp.model_dump()` (or a raw
`httpx`/`requests` call if you prefer the plain dict).

Next: if you're building an agent, read
[`agentic-app-guide.md`](../guides/agentic-app-guide.md).
