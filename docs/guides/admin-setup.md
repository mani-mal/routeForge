# Admin Setup — Onboarding an Application

This is the administrator's path: stand up routeForge, create an application for
a developer, issue its token, and set the policy that governs how that
application's requests are routed and protected.

Everything here is done either in the **Admin dashboard** or against the
**`/admin/*` API** (same operations). All `/admin/*` calls require an admin
session — see [Admin authentication](#1-admin-authentication).

---

## 0. Prerequisites the admin controls

routeForge boots from four config YAMLs and a handful of env vars. The
onboarding-relevant ones:

**Env vars**

| Var | Purpose | Note |
|---|---|---|
| `DATABASE_URL` | Application/token/policy/usage store | Unset → local SQLite `./routeforge.db`. In a real deploy point at the shared Postgres. |
| `ADMIN_EMAIL` / `ADMIN_PASSWORD` | Seeds the first admin login on first boot | Defaults `admin@routeforge.local` / `changeme` — **override these**. |
| `ENCRYPTION_KEY` | Fernet key encrypting per-app Langfuse secrets and onboarded endpoint API keys at rest | 32-byte / 64-hex. Unset → Langfuse secrets stored as plaintext (dev only); an endpoint `api_key` is **refused** (`422`), never stored in clear — also when the key decodes to fewer than 32 bytes. Changing it makes stored endpoint keys undecryptable (re-enter them). |
| `LANGFUSE_HOST` | Langfuse ingestion host | Needed for any Langfuse feature. |
| `LANGFUSE_ORG_PUBLIC_KEY` / `LANGFUSE_ORG_SECRET_KEY` | Org-scoped keys used by **per-app Langfuse project provisioning** (only when `observability.langfuse.provision_projects` is on; names configurable) | Optional. Absent → provisioning refuses; all apps share the default project. |

**Config files** (one owner per concern — don't restate a value across files; the
boot-time config lint fails otherwise):

- `config/policy.yaml` — sensitivity enum, residency, budgets, the `tenants:` map.
- `config/routing.yaml` — the canonical `tiers` (`cheap | mid | frontier`), the
  `model_pool` (each model's `name` slug, `provider`, `tier`), scoring, risk floors.
- `config/pricing.yaml` — per-model USD and the savings baseline. Each price may carry an
  optional `as_of: YYYY-MM-DD` (the date you last checked it against the provider's list),
  and the file an optional `baseline_as_of` and `pricing_stale_days` (default 30, must be
  >= 1). The dates are operator-maintained; RouteForge does not verify them. They are part
  of the routing+pricing content hash, so editing a date changes `routing_policy_version`.
- `config/serving.yaml` — infra switches (`pii_detection`, provider on/off, Langfuse
  on/off, `reject_stream_requests`, `auth_cache_ttl_s` — see §3; `detector_executor` —
  the PII detector executor's admission bound `max_queued` (default `64`, range 1–4096,
  env `SP_DETECTOR_MAX_QUEUED`) and `stream_lane` (default `false`; opt-in, costs ~0.5–1 GB more memory per Presidio engine), see
  [routing-observability §8](../reference/routing-observability.md#8-detector-queuerun-timings-b119-step-1-2026-11-15)). On-prem models are **onboarded at runtime**, not set
  here — see [`onboarding-models.md`](./onboarding-models.md).

> The **model slugs** live in the `ModelRegistry`: cloud built-ins from `routing.yaml`'s
> `model_pool` (e.g. `azure-gpt-mid`, `bedrock-frontier`) plus whatever on-prem models the
> operator has onboarded. Those slugs are what you reference when you narrow an app to
> specific `allowed_models`. Providers are exactly `onprem | azure | bedrock`.

> **Schema note:** the DB uses `create_all` — it creates missing tables but
> **never ALTERs** existing ones. If a routeForge upgrade adds a *column* to an
> existing table, that column must be added manually (or the table recreated) on
> an already-deployed database. New *tables* appear automatically.

---

## 1. Admin authentication

The first admin is seeded from `ADMIN_EMAIL` / `ADMIN_PASSWORD` on first boot.

```bash
# Log in — sets the rf_admin_session cookie
curl -c cookies.txt http://<host>:<port>/admin/login \
  -H "Content-Type: application/json" \
  -d '{"email":"admin@routeforge.local","password":"changeme"}'
```

| Method | Path | Body | Result |
|---|---|---|---|
| POST | `/admin/login` | `{email, password}` | Sets `rf_admin_session` cookie (HttpOnly, SameSite=Lax); `{email}`. 401 on bad creds. |
| GET  | `/admin/me` | — | `{admin_id, deployment: {...}}` — session identity plus the deployment's read-only policy envelope (below) |
| POST | `/admin/logout` | — | Clears the session; `{ok: true}` |

**`GET /admin/me` response**

```json
{
  "admin_id": "adm_…",
  "deployment": {
    "default_policy_mode": "enforced",
    "default_pii_detection": "presidio",
    "default_capture_io": "redacted",
    "reject_stream_requests": true,
    "allow_app_passthrough": true,
    "allow_app_pii_downgrade": true,
    "quality_floors": {"mode": "off", "workloads": {}}
  }
}
```

| Field | Source in `config/serving.yaml` | Why it's here |
|---|---|---|
| `default_policy_mode` | `policy.default_policy_mode` | The posture a per-app `policy_mode: null` inherits. |
| `default_pii_detection` | `policy.pii_detection` | The detector a per-app `pii_detection: null` inherits. |
| `default_capture_io` | `observability.langfuse.capture_io` | The capture mode a per-app `capture_io: null` inherits. |
| `reject_stream_requests` | `server.reject_stream_requests` | Whether inbound `stream: true` is refused for an app that never opted in. |
| `allow_app_passthrough` | `policy.allow_app_passthrough` | Deployment **ceiling**: `false` and no app may resolve to `policy_mode: passthrough`. |
| `allow_app_pii_downgrade` | `policy.allow_app_pii_downgrade` | Deployment **ceiling**: `false` and no app may set `pii_detection` to `off`/`regex`. |
| `quality_floors` | `routing.quality_floors` in `config/routing.yaml` | `{mode, workloads}`: the deployment default floor mode and per-workload floors an app's `quality_floor_mode` and `quality_floors` inherit or can only raise (B80). |

The `deployment` block exists because a per-app field left `null` inherits a deployment
default, and a control (or a script) that renders that as a bare "global default" says
nothing useful — this lets the console name the value actually being inherited. The two
ceilings decide whether a posture is reachable *at all*, so without them a client can
only offer `passthrough` and let the write 422.

**It is deliberately read-only.** These values live in the operator's `serving.yaml`
ConfigMap and constrain what an admin may do; an admin-editable ceiling would not be a
ceiling. There is no endpoint to change them — edit the ConfigMap and restart. Nothing
in the block is per-tenant or secret: it is the same envelope every app on the
deployment sits inside.

The session is an opaque server-side id stored in-process (12h TTL). It is
**not** a JWT and **not** a bearer token. Sessions are lost on server restart —
log in again. In the dashboard this all happens through the login screen; pass
`-b cookies.txt` on subsequent `curl` calls below.

---

## 2. Create the application

Creating an application also **mints its first token** (returned once) and, if
org Langfuse keys are configured, **provisions a per-app Langfuse project**.

```bash
curl -b cookies.txt http://<host>:<port>/admin/applications \
  -H "Content-Type: application/json" \
  -d '{"id":"acme-support","name":"Acme Support Bot","owner_email":"dev@acme.com","default_residency":"any"}'
```

**Request — `CreateAppIn`**

| Field | Type | Required | Default | Notes |
|---|---|---|---|---|
| `id` | string | yes | — | Slug. This **is** the tenant key: it keys usage records, traces, and the `tenants:` map in `policy.yaml`. Immutable. |
| `name` | string | yes | — | Display name. |
| `owner_email` | string | no | `null` | |
| `default_residency` | string | no | `"any"` | `any \| private_cloud_ok \| onprem_only`. Fallback when the policy row leaves residency null. |

**Response** `{ "application": AppDict, "token": "rf_live_…" }` — **copy the
`token` now; the plaintext is never shown again** (only its hash is stored).

> Match `id` to a key in `policy.yaml`'s `tenants:` map so residency defaults
> resolve cleanly (e.g. `acme`, `hospital`, `default`). If it isn't listed, the
> app falls back to `default`.

Other application endpoints:

| Method | Path | Purpose |
|---|---|---|
| GET | `/admin/applications` | List all apps (with policy + tokens) |
| GET | `/admin/applications/{id}` | Get one app |
| PATCH | `/admin/applications/{id}` | Update `name`, `owner_email`, `status` (`active\|disabled`), `default_residency` |
| PUT | `/admin/applications/{id}/policy` | Upsert routing/quota policy (§4) |
| PUT | `/admin/applications/{id}/privacy` | Replace the privacy profile (§5) |
| PUT | `/admin/applications/{id}/langfuse` | Set per-app Langfuse credentials manually (§6) |

Disabling an app (`status: disabled`) makes every request with its tokens fail
closed with `401`.

---

## 3. Issue and revoke tokens

An application can hold several tokens (rotate without downtime).

| Method | Path | Body | Response |
|---|---|---|---|
| POST | `/admin/applications/{id}/tokens` | `{"name":"ci", "expires_in_s":3600, "session":"attempt-42"}` (all optional) | `{token, id, prefix, expires_at, session}` — plaintext token shown **once** |
| POST | `/admin/tokens/{token_id}/revoke` | — | `{ok: true, id}` |

```bash
curl -b cookies.txt http://<host>:<port>/admin/applications/acme-support/tokens \
  -H "Content-Type: application/json" -d '{"name":"prod"}'
```

- Token format: `rf_live_<random>`; only its SHA-256 is persisted.
- Rotation: mint a new token, hand it over, then revoke the old one. No config
  change — the developer just swaps the string.
- A revoked token → `401` on the next request **served by the replica you revoked it
  on**. Each API process caches a successful token lookup for
  `server.auth_cache_ttl_s` seconds (`config/serving.yaml`, default `5`), so a revoked
  token can keep working on **another replica** for up to `auth_cache_ttl_s` seconds.
  The same bound applies to disabling an app or editing its policy: the replica that
  took the write applies it at once, the others within one TTL. It also applies to
  changes made outside the serving process — `scripts/migrate_app_policies.py`, other
  scripts, or SQL run directly against the database — which every replica picks up
  within one TTL. Set it to `0` to
  disable the cache (every request then looks the token up in the database).
  An unknown, revoked or expired token is never cached, so a newly issued token works
  at once on every replica, and expiry and session binding are checked on every request.
- The token list's `last_used_at` is updated at most once a minute per token per
  replica (every request when `auth_cache_ttl_s` is `0`), so it can be up to 60 s old.
- `expires_in_s` (optional, 1 to 2 592 000 = 30 days): the token is refused with
  `401` from that many seconds after creation, exactly like a revoked token, and
  is listed with `status: "expired"`. Omitted = never expires.
- `session` (optional, 1–128 chars of `[A-Za-z0-9._:-]`): the token is refused
  with `401` on any call whose `x-routeforge-session` header is missing or
  different. Omitted = the header is not checked (it still groups requests).

**Upgrading an existing database.** These three `app_tokens` columns are new and
RouteForge does not migrate (`create_all` adds the new `service_credentials` table
but never alters an existing one). **Run these before rolling the image**: the ORM
names every column when it looks a token up, so against an unmigrated table every
`/v1/*` request fails authentication.

```sql
ALTER TABLE app_tokens ADD COLUMN IF NOT EXISTS expires_at TIMESTAMP WITH TIME ZONE;
ALTER TABLE app_tokens ADD COLUMN IF NOT EXISTS session_binding VARCHAR(128);
ALTER TABLE app_tokens ADD COLUMN IF NOT EXISTS issued_by VARCHAR(64);
```

Existing tokens keep all three null: no expiry, no session binding, admin-issued.

**Per-app quality floors (B80).** Two more nullable columns, on `app_policies`.
**Run these before rolling the image**: the policy row is read on every request,
so against an unmigrated table every `/v1/*` request fails.

```sql
ALTER TABLE app_policies ADD COLUMN IF NOT EXISTS quality_floors JSON;
ALTER TABLE app_policies ADD COLUMN IF NOT EXISTS quality_floor_mode VARCHAR(16);
```

Existing apps keep both null: they inherit the deployment's floors and mode.

**Per-app Switchyard advisor (B108).** Two more nullable columns on `app_policies`, and one
on `routing_outcomes` (see [`../reference/routing-outcomes.md`](../reference/routing-outcomes.md)).
**Run these before rolling the image.**

```sql
ALTER TABLE app_policies ADD COLUMN IF NOT EXISTS adaptive_routing VARCHAR(16);
ALTER TABLE app_policies ADD COLUMN IF NOT EXISTS adaptive_routing_sample_rate DOUBLE PRECISION;
ALTER TABLE routing_outcomes ADD COLUMN IF NOT EXISTS switchyard_applied BOOLEAN;
```

(SQLite: without `IF NOT EXISTS`, `FLOAT` for the rate.) Existing apps keep both null: they
inherit the deployment `routing.switchyard.mode` capped at `shadow`.

### Upgrading `onboarded_models` for stored endpoint keys (B68)

An onboarded endpoint's API key can be given at onboarding time and is stored
encrypted in a new column (see
[`onboarding-models.md` (b3)](onboarding-models.md#b3-endpoint-api-keys--two-ways-exactly-one-per-model)).
`create_all` does not add it to an existing table. **Run this before rolling the
image** (or run `scripts/migrate_app_policies.py`, which includes it); the
image's boot-time schema check (B62) names the column if it is missing:

```sql
ALTER TABLE onboarded_models ADD COLUMN IF NOT EXISTS api_key_enc TEXT;
```

Existing rows read `NULL`: no stored key, so each keeps using its
`api_key_env` (or the provider default) exactly as before.

### Service credentials (machine-issued, short-lived tokens)

A **service credential** lets a system — for example a CI runner or an agent
platform that starts one sandbox per task — create and revoke tokens for **one**
application without an admin session. It can do exactly three things:

- `POST /admin/applications/{id}/tokens` for its own application (`403` for any
  other application), with the same optional `expires_in_s` and `session`;
- `POST /admin/tokens/{token_id}/revoke` for tokens **it created** (`404` for
  any other token, including the admin's);
- `GET /admin/outcomes/export` for its own application only (`application_id`
  omitted means its own; any other value is `403`) — it returns that
  application's outcome rows and feedback, nothing else.

Every other `/admin/*` route answers it with `401`, and it is not an app token:
`/v1/*` refuses it. Send it as `Authorization: Bearer rf_svc_…`.

| Method | Path (admin cookie) | Body | Response |
|---|---|---|---|
| POST | `/admin/applications/{id}/service-credentials` | `{"name":"ci"}` (optional) | `{credential, id, prefix, application_id}` — plaintext shown **once** |
| GET | `/admin/applications/{id}/service-credentials` | — | list, without the secret |
| POST | `/admin/service-credentials/{cred_id}/revoke` | — | `{ok: true, id}` — also revokes every token it issued |

Expiry and session binding are checked when a request authenticates; a request
already in flight (for example a long stream) finishes.

```bash
# admin: issue a service credential for one app
curl -b cookies.txt http://<host>:<port>/admin/applications/acme-support/service-credentials \
  -H "Content-Type: application/json" -d '{"name":"agent-platform"}'

# the service: one token per task, bound to the task id, expiring with it
curl http://<host>:<port>/admin/applications/acme-support/tokens \
  -H "Authorization: Bearer $RF_SERVICE_CREDENTIAL" -H "Content-Type: application/json" \
  -d '{"name":"task-42","expires_in_s":5400,"session":"task-42"}'

# the task's calls carry the session header
curl http://<host>:<port>/v1/chat/completions -H "Authorization: Bearer $TOKEN" \
  -H "x-routeforge-session: task-42" -H "Content-Type: application/json" -d '{...}'

# the service: revoke when the task's workspace is gone
curl -X POST http://<host>:<port>/admin/tokens/$TOKEN_ID/revoke \
  -H "Authorization: Bearer $RF_SERVICE_CREDENTIAL"
```

---

## 4. Set routing & quota policy

`PUT /admin/applications/{id}/policy` — a per-app policy can only **narrow** the
global rules, never widen them. Any field left `null` means "no extra
restriction from this app."

```bash
curl -b cookies.txt -X PUT \
  http://<host>:<port>/admin/applications/acme-support/policy \
  -H "Content-Type: application/json" -d '{
    "allowed_tiers": ["cheap","mid"],
    "allowed_providers": ["onprem","azure"],
    "residency": "private_cloud_ok",
    "max_spend_usd_per_day": 5.0,
    "max_rpm": 120,
    "compression_enabled": true
  }'
```

**`PolicyIn`**

| Field | Type | Meaning |
|---|---|---|
| `allowed_tiers` | list[str] \| null | Subset of `cheap \| mid \| frontier`. |
| `allowed_providers` | list[str] \| null | Subset of `onprem \| azure \| bedrock`. |
| `allowed_models` | list[str] \| null | Specific model slugs from `routing.yaml` `model_pool`. |
| `residency` | str \| null | `any \| private_cloud_ok \| onprem_only`; falls back to the app's `default_residency`. |
| `max_spend_usd_per_day` | float \| null | Daily USD cap. Over it → request rejected `429` and a `rejected` usage row recorded. |
| `max_rpm` | int \| null | Requests/minute (sliding window). Over it → `429`. |
| `compression_enabled` | bool \| null | Gate Headroom compression for this app. `null` = inherit the global toggle. Safety bypass rules still apply regardless. |
| `capture_io` | str \| null | `off \| redacted \| full` telemetry I/O capture. `null` = inherit global. `full` **always** needs the app's own Langfuse project, and — at any residency — a declared no-protection posture: `model_input` and `client_output` both `raw` (`policy_mode: passthrough`); off-prem only, the app's own `pii_detection: off` also qualifies. A row saved before this rule (B31) without the posture is served as `redacted`, and its policy writes are refused, until `capture_io` is changed or a posture declared. `redacted` is refused wherever nothing is sanitized (`passthrough`, or `pii_detection: off`) — `pii_detection: regex` still sanitizes (at lower fidelity than `presidio`) so it pairs fine with `redacted`. See [`../reference/per-app-config.md`](../reference/per-app-config.md). |
| `policy_mode` | str \| null | `enforced \| passthrough` — the **protection** posture. `null` = inherit `policy.default_policy_mode`. `enforced` runs detection, redaction, escalation and the capture ceiling; `passthrough` makes RouteForge a router, meter and tracer only. Refused when the deployment sets `allow_app_passthrough: false`. **It never touches placement** — it cannot widen `allowed_providers` or clear `onprem_only`, and `onprem_only` + `passthrough` is a valid configuration. |
| `pii_detection` | str \| null | `off \| regex \| presidio` per-app override of the detector. `null` = inherit global (not a downgrade). An explicit `off`/`regex` is refused unless the deployment sets `allow_app_pii_downgrade`. Only `off` is additionally refused in combination with `capture_io: redacted` (`regex` is allowed there). It is **allowed** for an `onprem_only` app (detection and residency are independent axes) — but an `onprem_only` + `enforced` app with `pii_detection: off` needs `capture_io: off`. Off-prem, `off` is itself a declared no-protection posture, so it also pairs with `full` (own project). |
| `pii_entity_denylist` | list[str] \| null | Entity **types** the gate detects but does not redact for this app. Presidio built-in names only; an unknown name is a 422. `US_SSN` can never be named. No deployment ceiling — this is a narrowing, not a downgrade. |
| `pii_score_threshold` | float \| null | `[0.0, 1.0]`. Scored entities below this confidence are dropped before redaction. Never applies to `US_SSN`; never drops unscored (regex / custom-recognizer) hits. To remove a stored floor entirely, name it in `reset`; `0` is a different thing — a floor that passes every score. |
| `tool_args_min_score` | float \| null | `[0.0, 1.0]`. The **tool-argument bar** (B69): inside tool-call `function.arguments` only, a detected span of a type in the deployment's `policy.tool_args_bar_types` list (default `US_DRIVER_LICENSE, PERSON, LOCATION, NRP, DATE_TIME, URL`) is rewritten only if its detector score is at least this — every other type is always rewritten; weaker matches of a listed type (Presidio's 0.3 `US_DRIVER_LICENSE` on `-n1`) pass through and are counted on the trace and outcome row. `null` = inherit `serving.yaml` `policy.tool_args_min_score` (`0.5`). Either direction is allowed. Never exempts `US_SSN`, regex or custom-recognizer matches; detection and message text are unchanged. Deployed DBs need `ALTER TABLE app_policies ADD COLUMN IF NOT EXISTS tool_args_min_score DOUBLE PRECISION;` (SQLite: `FLOAT`, no `IF NOT EXISTS`), or run `scripts/migrate_app_policies.py`. See [`../reference/per-app-config.md`](../reference/per-app-config.md#tool_args_min_score--the-tool-argument-bar). |
| `risk_min_score` | float \| null | `[0.0, 1.0]`, at most the deployment ceiling `policy.max_risk_min_score` (default `0.0` = axis off; above it is a 422 naming the ceiling). The **risk-floor bar** (B122): a detected span of a type in `policy.tool_args_bar_types` scoring below it is ignored when the request's risk floor (minimum tier) is derived — placement, detection and redaction still see it. `null` = `0.0`. See [per-app-config](../reference/per-app-config.md#risk_min_score--the-risk-floor-bar). |
| `pii_exempt_patterns` | list[str] \| null | Regexes `fullmatch`ed against a detected entity's **value**, whatever type it was given — the type-independent complement to the denylist. Max 25 patterns, 200 chars each, each must compile under Python `re`. Never exempts `US_SSN`. |
| `stream_mode` | str \| null | `off \| verified_then_stream \| stream_unverified \| incremental_verify`. `null`/`off` = reject inbound `stream:true`. `stream_unverified` is refused for `onprem_only` apps at write time; `onprem_only`/`require_verification` requests always fall back to the verified path at runtime. See [`../reference/per-app-config.md`](../reference/per-app-config.md). |
| `quality_floors` | object \| null | `{workload: floor}`, each floor in `(0, 1]`: the app's minimum calibrated quality lower bound per workload. **Raise-only** against the deployment floor. Read as `null` = none; to clear a stored map, name it in `reset`. Replaces the whole map. See [`../reference/per-app-config.md`](../reference/per-app-config.md). |
| `quality_floor_mode` | str \| null | `off \| shadow \| enforce`. Read as `null` = inherit `routing.quality_floors.mode` (default `off`); to clear a stored value, name it in `reset`. |
| `adaptive_routing` | str \| null | `off \| shadow \| enforce` (B108): the Switchyard advisor for this app. Effective mode = min(`routing.switchyard.mode`, this); `null` = inherit the deployment mode **capped at `shadow`**. `enforce` above a lower ceiling is accepted and shown capped in `effective.adaptive_routing`. Not a placement or protection axis. See [`../reference/per-app-config.md`](../reference/per-app-config.md#adaptive_routing-and-adaptive_routing_sample_rate----the-switchyard-advisor-per-app). |
| `adaptive_routing_sample_rate` | float \| null | `[0.0, 1.0]`: the deterministic share of `enforce` requests the advisor's proposal is applied to; the rest are recorded as in shadow. `null` = `1.0`. |
| `reset` | list[str] \| null | Policy field names to write back to `NULL` ("inherit the deployment default"), applied **after** the merge — the only way to clear a field, since `null` in the body means "leave it alone". An unknown name is a 422 (never silently ignored), and naming a field here *and* sending a value for it in the same request is a 422 contradiction. Every clamp above is judged on the **post-reset** effective state, so a reset that would produce a forbidden posture is refused whole. |

> **The PUT merges — `null` does not clear; `reset` does.** The body is persisted with
> `exclude_none=True`, so an omitted field *or an explicit JSON `null`* keeps the app's
> currently stored value. To clear a list send `[]`; to return any field to "inherit the
> deployment default" name it in `reset`, e.g.
> `{"reset": ["policy_mode", "pii_score_threshold"]}`. Every clamp above is evaluated on
> the *effective* (post-merge, post-reset) state, so a partial PUT is judged on what the
> write will actually produce — clearing `policy_mode` on an app that is
> storing `capture_io: full` is refused, because the app would land back in the
> `enforced` posture while still capturing raw I/O. Full detail in
> [`../reference/per-app-config.md`](../reference/per-app-config.md).
>
> **All of the above is also settable in the console** — *Application → Settings tab*,
> since `ui:0.17.0`. The tab is six numbered steps: **1 Access** (tokens), **2 Placement**,
> **3 Protection**, **4 Telemetry** (the app's Langfuse credentials, then `capture_io`),
> **5 Delivery and limits**, **6 Privacy rules**; steps 2–5 all write through this one
> PUT. Same endpoint, same clamps; the console shows the server's 422 verbatim. This API
> remains the scriptable path.

> **Residency beats everything.** `onprem_only` removes cloud providers from the
> candidate pool *by construction* before routing scores anything. When no on-prem model
> is enabled (empty pool, or every onboarded model unreachable/disabled — `ModelRegistry`
> reports no healthy on-prem), an `onprem_only` request has no candidates and is
> **rejected** — never silently sent to cloud.

---

## 5. Set the privacy profile (custom recognizers + sensitivity rules)

`PUT /admin/applications/{id}/privacy` replaces the whole profile atomically. Use
this to teach the gate a customer-specific identifier (an MRN, an account
number) and to map detected entities to a sensitivity/residency outcome.

```bash
curl -b cookies.txt -X PUT \
  http://<host>:<port>/admin/applications/acme-support/privacy \
  -H "Content-Type: application/json" -d '{
    "recognizers": [
      {"name":"ACME_ACCT","regex":"\\bACME-\\d{8}\\b","score":0.9,"enabled":true}
    ],
    "rules": [
      {"entities":["US_SSN","ACME_ACCT"],"sensitivity":"restricted",
       "risk_class":"high","residency":"onprem_only","require_verification":true}
    ]
  }'
```

**`recognizers[]`** — `name` (must match `^[A-Z][A-Z0-9_]{1,31}$`, can't collide
with a Presidio builtin), `regex` (≤512 chars, must compile, passes a ReDoS
screen), `score` (0.0–1.0, default 0.85), `enabled` (default true). Max 32.

**`rules[]`** — `entities` (each a Presidio builtin or one of your recognizer
names), `sensitivity` (`public|internal|confidential|restricted`), `risk_class`
(`low|medium|high`), `residency` (`any|private_cloud_ok|onprem_only`),
`require_verification` (default false). Max 64, ordered most-severe first.

If `rules` is empty, the app inherits the global `policy.yaml` `sensitivity_rules`.
Any rule provided overrides the global set for that app. The whole profile is
validated **before** it is persisted — a bad recognizer or unknown entity → `422`
with the first violation, and nothing is saved.

`GET /admin/applications/{id}/privacy` returns the current profile.

---

## 6. Per-application observability (optional)

With `observability.langfuse.provision_projects: true` in `serving.yaml` and an
org-scoped key pair in `LANGFUSE_ORG_PUBLIC_KEY` / `LANGFUSE_ORG_SECRET_KEY` (Langfuse
Enterprise Edition on self-hosted), the app's Telemetry step offers **Create a project for
this app** (`POST /admin/applications/{id}/langfuse/provision`), which creates a
**dedicated Langfuse project** and stores its keys (secret encrypted with
`ENCRYPTION_KEY`, never shown). With `provision_on_create: true` it also runs when an app is
created. The developer then sees only their own traces. If provisioning fails, nothing is
stored and the app's traces stay in the shared project (never raw there). RouteForge never
deletes a Langfuse project; retire one by hand in Langfuse.

Give the developer read access to their project in Langfuse, or point them at the
`trace` array returned in every response (see the API reference).

**Manual credentials** — `PUT /admin/applications/{id}/langfuse` sets an app's
Langfuse host + key pair by hand (secret encrypted at rest with `ENCRYPTION_KEY`).
Use it in an air-gapped deploy that can't reach the org-scoped provisioning API.
Once set, the app has its own residency-local project, which is what makes it
eligible for `capture_io: full` (raw I/O goes only to that project, never the
shared one).

---

## 7. Watching traffic as an admin

The console API (admin-cookie-gated) surfaces what's flowing:

| Method | Path | Purpose |
|---|---|---|
| GET | `/admin/usage` | Usage records (per-app, billing/audit) |
| GET | `/admin/usage/by-application` | Per-application usage rollup (backs the cross-app usage report) |
| GET | `/api/requests?limit=&app=` | Recent request summaries |
| GET | `/api/requests/{request_id}` | Full stored trace for one request |
| GET | `/api/stats` | Aggregate cost/latency/tier stats |
| GET | `/api/fleet` | Per-application aggregate rows |
| GET | `/api/stream` | Live decision SSE stream (the dashboard's flow visualizer) |

Usage records store metadata only (model, provider, tier, tokens, cost, latency,
sensitivity, status) — **never** prompt or answer text.

---

## Onboarding checklist

1. [ ] Override `ADMIN_EMAIL` / `ADMIN_PASSWORD`; log in.
2. [ ] Confirm `policy.yaml` `tenants:` has (or defaults cover) the app id.
3. [ ] `POST /admin/applications` → **save the returned token**.
4. [ ] `PUT …/policy` — tiers, providers, residency, budget, rpm.
5. [ ] `PUT …/privacy` — custom recognizers + sensitivity rules (if any).
6. [ ] (Optional) confirm the per-app Langfuse project was created.
7. [ ] Hand the developer: the **base URL** (`…/v1`) and the **token**. Point
       them at [`api-reference.md`](../reference/api-reference.md).
