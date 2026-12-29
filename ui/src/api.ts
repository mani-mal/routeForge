// API client + shared types — the single contract the UI consumes.
// Matches the Phase-6a backend (app/api/ui_routes.py, app/api/routes.py).
// The Vite dev server proxies /api and /v1 to the backend (vite.config.ts).

import { TIER_HEX } from "./tokens";

export type Tier = "cheap" | "mid" | "frontier" | "?";

export interface RequestSummary {
  id: string;
  tenant_id: string;
  sensitivity: string;
  onprem_only: boolean;
  model: string;
  model_display: string; // human-facing model name; UI renders this, `model` is the slug
  tier: Tier;
  total_usd: number;
  baseline_usd: number;
  routing_saved_usd: number;
  compression_saved_usd: number;
  prompt_cache_saved_usd: number;
  cache_saved_usd?: number; // semantic-cache lever (skipped model); absent on older servers
  guard_cost_usd?: number; // content-guard spend, INSIDE total_usd; absent on older servers (reads 0)
  latency_ms: number;
  hops: number;
  detected_entities: string[]; // TYPES only, never raw values
  created_seq: number;
  ts?: string | null;
  total_tokens: number;
  quality_sum: number; // Σ per-call quality — Token/Cost Intelligence Density numerator
  // Chosen model's quality score + its provenance (tier_default | calibrated |
  // published | customer — see app/routing/quality.py). A tier-quality PROXY
  // in the demo, NOT measured accuracy; always show provenance alongside it.
  quality?: number | null;
  quality_source?: string | null;
  session_id?: string | null; // B17: client workflow-run correlation id (opaque); groups rows
  content_guard_output_verdict?: "skipped" | "allow" | "block" | "error" | string; // B130; absent on older servers
}

export interface RejectedCandidate {
  name: string;
  provider: string;
  tier: string;
  reason: string;
  display_name?: string | null; // human-facing name; falls back to `name`
  // Stable stage identifier (app/policy/feasible.py's `code`, e.g.
  // "region_not_allowed") for a P1b data-handling exclusion; null/absent for
  // every other rejection reason (residency/app_scope/budget/tier/score),
  // which have no stable code of their own.
  code?: string | null;
}

// B105: `advisor` on the served router hop (app/pipeline.py::_record_advice).
// Ids, enums and numbers only. `agreed` is null on a fallback.
export interface AdvisorRecord {
  mode: "shadow" | "enforce";
  role: "efficient" | "capable" | null;
  tier: string | null;
  confidence: number | null;
  agreed: boolean | null;
  fallback_cause: string | null;
  // B108: the proposal was passed to the router (effective mode enforce).
  applied?: boolean;
  latency_ms: number;
  version: string | null;
  algorithm: string | null;
  evidence?: Record<string, unknown>;
}

// A trace record is one of several step shapes; fields are optional per step.
export interface TraceRecord {
  step: string;
  chosen?: string | null;
  chosen_display_name?: string | null; // human-facing name for `chosen`
  reason?: string;
  rejected?: RejectedCandidate[];
  est_cost_usd?: number;
  actual_cost_usd?: number | null;
  latency_ms?: number;
  hop_index?: number;
  tokens_priced?: number;
  // router hops: the P2a scoring record; B80 adds `quality_floor` beside it.
  scoring?: { quality_floor?: QualityFloorRecord | null; [k: string]: unknown } | null;
  // B105: the Switchyard advisor's proposal, on the served router hop only,
  // and only when the app's effective mode != off. Acted on only when
  // `applied` (B108 enforce).
  advisor?: AdvisorRecord | null;
  // verify
  required?: boolean;
  performed?: boolean;
  passed?: boolean;
  entities_found?: string[];
  escalated?: boolean;
  // compression
  enabled?: boolean;
  applied?: boolean;
  bypass_reason?: string | null;
  tokens_before?: number;
  tokens_after?: number;
  reduction_pct?: number;
  compressor?: string | null;
  ccr_stored?: boolean;
  ccr_retrievals?: number;
  ccr_retrievals_to_cloud?: number;
}

export interface ChatResponse {
  id: string;
  model: string;
  model_display?: string; // human-facing model name (falls back to `model`)
  langfuse_url?: string | null; // live deep-link to this request's Langfuse trace
  display?: { mode: "off" | "redacted" | "full"; input: string | null; output: string | null };
  choices: { index: number; message: { role: string; content: string }; finish_reason: string }[];
  usage: { prompt_tokens: number; completion_tokens: number; total_tokens: number };
  trace: TraceRecord[];
  cost: {
    total_usd: number;
    baseline_usd: number;
    routing_saved_usd: number;
    compression_saved_usd: number;
    prompt_cache_saved_usd: number;
    cache_saved_usd?: number;
    guard_cost_usd?: number; // inside total_usd
  };
  policy: {
    sensitivity: string;
    onprem_only: boolean;
    allowed_providers: string[];
    detected_entities: string[];
    app_policy_version?: string;
    policy_mode?: "enforced" | "passthrough" | string;
    content_integrity_mode?: "exact" | "transformations_allowed" | string;
    // The decision certificate (design P1a §6) — placement + the four
    // protection axes named individually, the declared cross-axis rules that
    // fired, and the one per-request proof (`checks`). Optional: a snapshot
    // stored before this shipped (or a fixture that doesn't build one) won't
    // carry these — the console must render around their absence, never
    // re-derive them.
    placement?: "any" | "private_cloud_ok" | "onprem_only" | string;
    placement_sources?: string[];
    model_input_mode?: "raw" | "redact" | string;
    client_output_mode?: "raw" | "redact" | string;
    telemetry_io_mode?: "off" | "redacted" | "full" | string;
    detection_mode?: "off" | "regex" | "presidio" | string;
    stream_mode?: string;
    // Content guard certificate (spec 5.10): what RAN, not what was configured.
    content_guard_mode?: GuardMode | string;
    content_guard_verdict?: "allow" | "block" | "error" | "skipped" | string;
    content_guard_layers?: string; // comma list of layers that ran, "" when none
    content_guard_would_block?: boolean; // monitor only
    content_guard_output_verdict?: "skipped" | "allow" | "block" | "error" | string; // B130 answer check
    content_guard_output_would_block?: boolean; // B130, monitor only
    cross_axis_rules_fired?: string[];
    detected_entity_types?: string[]; // same TYPES-only list as detected_entities
    checks?: {
      chosen_in_eligible_set: boolean | null;
      fallback_in_eligible_set: boolean | null;
    };
    // P1b design §6: a content hash over the effective pool's identity and
    // data-handling metadata — names the endpoint registry this decision was
    // made against, beside `app_policy_version` above. "" with no registry
    // (the internal/direct pipeline paths), mirroring that field's own
    // empty-string "not applicable" default. Optional for the same reason
    // every certificate field is: a snapshot stored before this shipped
    // won't carry it.
    endpoint_registry_version?: string;
    // The served endpoint's three P1b declarations plus where each came from
    // (model | provider_default | unknown) — a declaration, never a verified
    // fact (design §2).
    endpoint_data_handling?: {
      region: string;
      prompt_retention: string;
      accepts_raw_sensitive: string;
      source: Record<string, string>;
    };
  };
}

export interface Stats {
  count: number;
  total_usd: number;
  baseline_usd: number;
  routing_saved_usd: number;
  compression_saved_usd: number;
  prompt_cache_saved_usd: number;
  cache_saved_usd?: number;
  guard_cost_usd?: number; // inside total_usd
  onprem_count: number;
  tier_distribution: Record<string, number>;
  latency_p50_ms: number;
  latency_p95_ms: number;
  // Quality-per-resource, same formula as app/api/history.py's stats_over —
  // a tier-quality PROXY, not measured accuracy.
  token_intelligence_density: number;
  cost_intelligence_density: number;
}

export interface FleetRow {
  app: string;
  count: number;
  total_usd: number;
  guard_cost_usd?: number; // inside total_usd
  baseline_usd: number;
  onprem_count: number; // = required_onprem_count, kept for compatibility
  served_onprem_count: number; // ok rows served by a local provider
  required_onprem_count: number; // ok rows policy forced onprem_only
  error_count: number;
  cancelled_count: number;
  rejected_count: number;
  pii_count: number;
  onprem_violations: number; // onprem_only requests served off-prem — a real Rule-3 breach
  latency_p50_ms: number;
  tier_distribution: Record<string, number>;
  token_intelligence_density: number;
  cost_intelligence_density: number;
}

export interface Controls {
  headroom_enabled: boolean;
  min_tokens: number;
  deferred_controls: string[];
}

// A content-guard refusal on the decision stream (`_publish_rejection`,
// app/api/routes.py). Content-free: ids, status and the guard's verdict only.
export interface RejectedEvent {
  type: "rejected";
  request_id: string;
  application_id: string;
  status: "content_blocked" | "content_guard_unavailable" | string;
  ts: string;
  content_guard: {
    mode: GuardMode | string;
    verdict: string;
    layers: string[];
    would_block: boolean;
    layer: string | null;
    categories: string[];
    rule_ids: string[];
    cost_usd: number;
  } | null;
}

export type StreamEvent =
  | { type: "request"; summary: RequestSummary }
  | { type: "step"; request_id: string; record: TraceRecord; index: number }
  | RejectedEvent;

// Pull the human-facing message out of a non-2xx response. FastAPI answers
// `{"detail": "..."}` for an HTTPException and `{"detail": [{loc, msg}, …]}`
// for a request-validation failure. The admin policy clamps are the authority
// on every posture decision and their 422 `detail` names which rule fired and
// what to do instead — that text IS the product's guidance, so it must reach
// the operator instead of a bare "422 Unprocessable Entity". Falls back to the
// status line when the body isn't JSON (proxy/HTML error pages).
async function errDetail(r: Response): Promise<string> {
  const status = `${r.status} ${r.statusText}`;
  try {
    const body = (await r.json()) as { detail?: unknown };
    const d = body?.detail;
    if (typeof d === "string" && d.trim()) return d;
    if (Array.isArray(d) && d.length) {
      const parts = (d as { loc?: (string | number)[]; msg?: string }[])
        .map((e) => [(e.loc ?? []).slice(1).join("."), e.msg].filter(Boolean).join(": "))
        .filter(Boolean);
      if (parts.length) return parts.join("; ");
    }
  } catch {
    /* non-JSON error body; keep the status line */
  }
  return status;
}

// Every caller that renders `e.message` (PolicyEditor, InfrastructurePanel,
// PrivacyRulesEditor) gets the server's explanation for free; callers that
// only care that it threw are unaffected.
async function j<T>(r: Response): Promise<T> {
  if (!r.ok) throw new Error(await errDetail(r));
  return (await r.json()) as T;
}

// The /api/* console surface is admin-gated (app/apps/admin_auth.require_admin).
// Every read/control call must carry the admin session cookie. `same-origin` is
// the Fetch default, but state it explicitly so intent survives refactors and a
// reverse-proxy deploy (UI nginx proxies /api same-origin to the API pod).
const CRED: RequestCredentials = "same-origin";

export const api = {
  requests: (limit = 100, app?: string) =>
    fetch(`/api/requests?limit=${limit}${app ? `&app=${encodeURIComponent(app)}` : ""}`,
      { credentials: CRED })
      .then(j<RequestSummary[]>),
  fleet: (hours?: number) =>
    fetch(hours ? `/api/fleet?hours=${hours}` : `/api/fleet`, { credentials: CRED }).then(j<FleetRow[]>),
  request: (id: string) => fetch(`/api/requests/${id}`, { credentials: CRED }).then(j<ChatResponse>),
  stats: () => fetch(`/api/stats`, { credentials: CRED }).then(j<Stats>),
  controls: () => fetch(`/api/controls`, { credentials: CRED }).then(j<Controls>),
  setControls: (headroom_enabled: boolean) =>
    fetch(`/api/controls`, {
      method: "POST",
      credentials: CRED,
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ headroom_enabled }),
    }).then(j<Controls>),
  feedback: (requestId: string, body: { score_name: string; value: number | string;
             comment?: string; corrected_output?: string }) =>
    fetch(`/api/requests/${requestId}/feedback`, {
      method: "POST",
      credentials: CRED,
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    }).then(j<{ stored: boolean; reason?: string }>),
  chat: (body: object, apiKey: string) =>
    fetch(`/v1/chat/completions`, {
      method: "POST",
      headers: { "Content-Type": "application/json", Authorization: `Bearer ${apiKey}` },
      body: JSON.stringify(body),
    }).then(j<ChatResponse>),
};

// Subscribe to the live decision stream. Returns an unsubscribe fn.
// `onStatus` (optional) reports the live connection state so the UI's "live"
// dot stays truthful — EventSource silently auto-reconnects on drop.
export function subscribeStream(
  onEvent: (e: StreamEvent) => void,
  onStatus?: (connected: boolean) => void,
): () => void {
  const es = new EventSource(`/api/stream`);
  es.onopen = () => onStatus?.(true);
  es.onerror = () => onStatus?.(false); // dropped; EventSource retries in bg
  es.onmessage = (m) => {
    try {
      onEvent(JSON.parse(m.data) as StreamEvent);
    } catch {
      /* ignore heartbeats / malformed lines */
    }
  };
  return () => es.close();
}

// --- Admin API (multi-tenant console; spec 2026-07-25) ---------------------

export interface AdminToken {
  id: string;
  prefix: string;
  name: string;
  status: string;
  created_at: string | null;
  last_used_at: string | null;
  revoked_at: string | null;
  // B82: lifetime spend cap (null = none), settled spend and in-flight
  // reservations (null when not read).
  max_spend_usd?: number | null;
  spent_usd?: number | null;
  reserved_usd?: number | null;
}

export type CostEstimateStance = "conservative" | "calibrated";

export interface AdminPolicy {
  allowed_tiers: string[] | null;
  allowed_providers: string[] | null;
  allowed_models: string[] | null;
  residency: string | null;
  max_spend_usd_per_day: number | null;
  monthly_budget_usd: number | null;   // display only; never enforced
  max_cost_usd_per_request: number | null;
  max_rpm: number | null;
  // B59: tokens per rolling minute / requests in flight, shared across
  // replicas; null = no limit. Positive whole numbers only (server-validated).
  max_tpm?: number | null;
  max_concurrent?: number | null;
  // B64: how the admission estimate sizes a prompt; null = conservative.
  cost_estimate_stance?: CostEstimateStance | null;
  compression_enabled: boolean | null;   // null = inherit global Headroom toggle
  capture_io: string | null;   // null = inherit global capture_io; off|redacted|full
  // --- per-app protection posture + detector overrides (PolicyIn, app/api/admin_routes.py).
  // Every one of these is clamped server-side; the UI explains the clamps, it
  // never invents its own. See docs/reference/per-app-config.md.
  pii_detection: string | null;   // null = inherit the deployment's live global detector; PII_MODES
  stream_mode: string | null;   // null = inherit (inbound stream rejected); STREAM_MODES
  policy_mode: string | null;   // null = inherit serving.policy.default_policy_mode; POLICY_MODES
  pii_entity_denylist: string[] | null;   // null = inherit (nothing exempt); detect-but-don't-redact types
  pii_score_threshold: number | null;   // null = inherit (no floor); 0.0–1.0 min Presidio confidence
  pii_exempt_patterns: string[] | null;   // null = inherit (none); regexes fullmatched against the entity VALUE
  // B122 risk-floor bar: 0..max_risk_min_score; null = 0 (ignore nothing).
  // Below it a span of a deployment-listed noisy type is ignored for the risk
  // floor (tier) only -- never placement, detection or redaction.
  risk_min_score?: number | null;
  // B80 quality floors. Raise-only over the deployment's floors (a lower app
  // value is accepted but has no effect); null = inherit.
  quality_floors?: Record<string, number> | null;   // workload -> floor in (0, 1]
  quality_floor_mode?: QualityFloorMode | null;   // null = inherit the deployment mode
  // B108 Switchyard advisor. Capped at the deployment's routing.switchyard.mode;
  // null = inherit (the deployment mode capped at shadow).
  adaptive_routing?: AdaptiveRoutingMode | null;
  adaptive_routing_sample_rate?: number | null;   // 0..1; null = 1.0
  // Content guard (spec 5.1). null = no guard configured (off); a null here
  // goes in `reset` like every other field.
  content_guard?: ContentGuardCfg | null;
  // B95: which narrowings this app's clients may request through the
  // x-routeforge-governance header. null = not opted in (a request carrying
  // the header is refused 422); [] = record the state label only.
  governance_narrowings?: GovernanceNarrowing[] | null;
}

export const GOVERNANCE_NARROWINGS = ["placement", "max_tier", "require_verification", "no_cache"] as const;
export type GovernanceNarrowing = (typeof GOVERNANCE_NARROWINGS)[number];

// --- Content guard config (app/policy/guard/config.py is the schema) --------
export type GuardMode = "off" | "monitor" | "enforce";
export type GuardRuleKind = "keyword" | "regex";

export interface GuardRuleCfg {
  id: string;        // slug [a-z0-9_-]{1,64}
  kind: GuardRuleKind;
  value: string;     // <= 200 chars
  category: string;  // slug
}

export type GuardCategoryAction = "monitor" | "enforce";

export interface ContentGuardCfg {
  // B131: a deployment preset this config builds on; every key below then
  // overrides the preset's key whole. `mode` may be omitted to take the preset's.
  preset?: string;
  mode?: GuardMode;
  // B133: per-category action; a category not listed uses `mode`.
  category_actions?: Record<string, GuardCategoryAction>;
  scan?: "all" | "new_turn";            // default all
  on_oversize?: "block" | "allow";      // default block
  check_output?: boolean;               // B130: also check the model's answer; omitted when false
  deterministic?: { rules: GuardRuleCfg[] } | null;
  classifier?: {
    model: string;                       // slug of a role=guard model
    block_categories?: string[];         // empty/absent = any unsafe verdict blocks
    min_score?: number;                  // 0..1, default 0.5
  } | null;
  judge?: {
    model: string;                       // slug of a role=chat model
    policy: string;                      // <= 4000 chars
    categories?: string[];               // slugs, <= 32
  } | null;
}

export type GuardLayerName = "deterministic" | "classifier" | "judge" | string;

// One layer's result inside a GuardRecord (app/models.py GuardLayerResult).
export interface GuardLayerResult {
  layer: GuardLayerName;
  model?: string | null;
  outcome: "allow" | "block" | "error" | "oversize" | string;
  categories: string[];
  rule_ids: string[];
  score?: number | null;
  error?: string | null;
  latency_ms: number;
  cost_usd: number;
}

export type AdaptiveRoutingMode = "off" | "shadow" | "enforce";

export type QualityFloorMode = "off" | "shadow" | "enforce";

// `scoring.quality_floor` on a router hop (app/routing/router.py).
export type QualityFloorStatus =
  | "none" | "met" | "unmet_no_qualifier" | "unmet_context" | "unmet_budget"
  | "shadow_met" | "shadow_unmet_no_qualifier" | "shadow_unmet_context" | "shadow_unmet_budget";

export interface QualityFloorRecord {
  floor: number | null;
  mode: QualityFloorMode;
  workload: string | null;
  status: QualityFloorStatus;
  chosen_lower?: number | null;
  chosen_lower_source?: string | null;
  bounds?: unknown;
  shadow_choice?: string | null;
  shadow_est_cost_usd?: number | null;
}

// The PUT body: a policy plus the one escape from its merge semantics. `null`
// in the body still means "leave the stored value alone"; `reset` names the
// fields to write back to NULL ("inherit the deployment default"). Naming a
// field in `reset` while also sending a value for it is a 422, so the editor
// only ever lists fields it is sending as null.
export interface AdminPolicyWrite extends AdminPolicy {
  reset?: string[];
}

// The already-compiled axis VALUES for this app (app/policy/compile.py's
// `EffectivePolicy.protection`, minus sources/rules/version — the request-level
// certificate, design P1a §6, already carries those). Fix round 1 (Task 9
// review): the admin console must READ this, never re-derive it — a
// client-side mirror of `compile_policy`'s precedence (per-app value > preset
// > deployment default > ceiling clamps) drifts the moment a rung is added or
// changed server-side, which is exactly what happened to the redacted-capture
// clamp this fixes. Present only when the server compiled one (every real
// response does; absent only for a caller with no deployment context, which
// does not exist in this codebase today).
export interface AdminEffectivePolicy {
  model_input: string;
  client_output: string;
  telemetry_io: string;
  detection: string;
  content_integrity: string;
  // B122: the effective risk-floor bar and the deployment ceiling (absent on
  // older servers).
  risk_min_score?: number;
  max_risk_min_score?: number;
  // B108: min(deployment ceiling, app setting) -- what actually applies.
  adaptive_routing?: AdaptiveRoutingMode;
  adaptive_routing_sample_rate?: number;
  // Content guard, compiled (`_effective_dict`): what ran, not what was asked.
  content_guard_mode?: GuardMode;
  content_guard_layers?: string[];
  // B131/B133 (absent on older servers): the rung the mode came from, the
  // preset it resolved through, the deployment ceiling, compiled actions.
  content_guard_source?: string;
  content_guard_preset?: string | null;
  content_guard_required?: GuardMode;
  content_guard_category_actions?: Record<string, GuardCategoryAction>;
}

// B131: GET /admin/content-guard/presets (read-only; serving.yaml owns them).
export interface GuardPresetSummary {
  name: string;
  mode: GuardMode;
  layers: string[];
  category_actions: Record<string, GuardCategoryAction>;
  check_output: boolean;
}
export interface GuardPresets {
  required: GuardMode;
  default_preset: string | null;
  presets: GuardPresetSummary[];
}

export interface LangfuseSummary {
  host: string | null;
  host_source?: "app" | "deployment";
  public_key: string | null;
  project_id: string | null;
  secret_set: boolean;
  secret_last4: string | null;
}

export interface AdminApp {
  id: string;
  name: string;
  owner_email: string | null;
  status: string;
  default_residency: string;
  langfuse_project_id: string | null;
  langfuse_host?: string | null;
  has_langfuse_keys?: boolean;
  created_at: string | null;
  policy: AdminPolicy | null;
  tokens: AdminToken[];
  effective?: AdminEffectivePolicy;
}

export interface UsageSummary {
  count: number;
  rejected_count: number;
  // B135: rejected_count split by reason (budget, content_blocked,
  // content_guard_unavailable, pinned_model, no_eligible, context_overflow,
  // verify_failed, rate_limited, credential_cap, at_capacity; "unknown" for
  // rows written before the column existed).
  rejected_by_reason?: Record<string, number>;
  // Requests that failed on the backend (status "error", spec §4 / B38).
  // Counted here only -- never in count, spend, tokens or latency.
  error_count: number;
  total_usd: number;
  guard_cost_usd?: number; // inside total_usd
  baseline_usd: number;
  total_tokens: number;
  prompt_tokens: number;
  completion_tokens: number;
  onprem_count: number;
  tier_distribution: Record<string, number>;
  model_distribution: Record<string, number>;
  application_distribution: Record<string, number>;
  latency_p50_ms: number;
  latency_p95_ms: number;
  // Quality-per-resource + its provenance breakdown (app/apps/store.py
  // usage_summary), mirroring history.py's stats_over formula exactly. A
  // tier-quality PROXY (or calibrated/customer when set) — not measured
  // accuracy; quality_source_distribution shows how much of it is which.
  token_intelligence_density: number;
  cost_intelligence_density: number;
  quality_source_distribution: Record<string, number>;
}

// Per-application rollup for the cross-app usage report (durable, DB-backed).
// Backend: GET /admin/usage/by-application?hours= (app/api/admin_routes.py).
export interface UsageByApp {
  application_id: string;
  count: number;
  rejected_count: number;
  rejected_by_reason?: Record<string, number>; // B135, see UsageSummary
  error_count: number; // backend failures; not in count or spend (see UsageSummary)
  total_usd: number;
  guard_cost_usd?: number; // inside total_usd
  baseline_usd: number;
  total_tokens: number;
  onprem_count: number;
  tier_distribution: Record<string, number>;
  model_distribution: Record<string, number>;
  sensitivity_distribution: Record<string, number>;
  token_intelligence_density: number;
  cost_intelligence_density: number;
  quality_source_distribution: Record<string, number>;
  // B71 item 7: entity type -> requests whose placement a detection-fired rule
  // tightened (types and counts only).
  placement_raised_by_type?: Record<string, number>;
}

// Admin routes use a session cookie; same-origin (Vite proxies /admin) so the
// browser sends it automatically. `credentials: "same-origin"` is the default,
// set explicitly for clarity.
const opts = (method: string, body?: object): RequestInit => ({
  method,
  credentials: "same-origin",
  headers: { "Content-Type": "application/json" },
  ...(body ? { body: JSON.stringify(body) } : {}),
});

// The deployment-wide policy envelope every application sits inside, returned
// read-only by GET /admin/me (app/api/admin_routes.py). The console needs it to
// be honest about two things it otherwise has to guess: (1) what a per-app
// field left null actually inherits — "(global default)" on its own tells an
// operator nothing; (2) which postures the deployment ceilings forbid outright.
// It is never editable here: an admin-editable ceiling would not be a ceiling.
export interface DeploymentEnvelope {
  default_policy_mode: string;
  default_pii_detection: string;
  default_capture_io: string;
  reject_stream_requests: boolean;
  allow_app_passthrough: boolean;
  allow_app_pii_downgrade: boolean;
  // B80: absent on a server that predates quality floors.
  quality_floors?: { mode: QualityFloorMode; workloads: Record<string, number> };
  // B15(c): observability.langfuse.enabled && provision_projects. Absent on an
  // older server, which means "not offered".
  langfuse_provisioning?: boolean;
}

// `deployment` is optional so the console still boots (and still authenticates)
// against a server that predates the envelope; consumers fall back to naming
// nothing rather than guessing a value.
export interface AdminMe {
  admin_id: string;
  deployment?: DeploymentEnvelope;
}

// B128: refused requests (GET /admin/rejections). Content-free by contract.
export interface RejectionItem {
  request_id: string;
  created_at: string;
  application_id: string;
  application_name: string;
  status: "rejected" | "error";
  reason: string | null; // closed B135 enum; null on rows older than the column
  model: string;
  provider: string;
  tier: string;
  cost_usd: number;
  guard_cost_usd: number;
  outcome_status: string | null; // routing_outcomes.status when a row exists
  guard: GuardBlock | null; // B152: which guard layer/category/rule refused it
}

// B152: content-free record of the refusing guard (routing_outcomes.guard_block).
export interface GuardBlockLayer {
  layer: "deterministic" | "classifier" | "judge";
  model: string | null;
  outcome: "block" | "error" | "oversize";
  categories: string[];
  rule_ids: string[];
  error: string | null;
  action?: "monitor" | "enforce"; // B133; absent for a v1 guard
}
export interface GuardBlock {
  step: "content_guard" | "content_guard_output";
  verdict: "block" | "error";
  layers: GuardBlockLayer[];
}

export interface RejectionsResponse {
  items: RejectionItem[];
  total: number;
  limit: number;
  offset: number;
  since?: string;
  until?: string;
  counts_by_reason: Record<string, number>;
}

export interface RejectionsParams {
  applicationId?: string;
  reason?: string;
  includeErrors?: boolean;
  since?: string;
  limit?: number;
  offset?: number;
}

// B125: why Saved can be negative (GET /admin/pricing-warnings).
export type PricingWarning = {
  model: string;
  kind: "price_above_baseline" | "no_cached_price";
  fields: string[];
  message: string;
};
export type PricingWarningsResponse = {
  window_hours: number;
  baseline: { model: string; input: number; output: number; cached_input: number | null };
  warnings: PricingWarning[];
};

// B72 step 4: task-level reporting per trajectory
// (GET /admin/applications/{id}/trajectories[/{key}]). Content-free by
// contract: ids, counts, money, enums, entity TYPES and timestamps.
export interface TrajectoryListItem {
  trajectory_key: string;
  anonymous: boolean;
  first_seen: string;
  last_seen: string;
  calls: number;
  served: number;
  cost_usd: number;
  latency_ms_total: number;
  prompt_tokens: number;
  completion_tokens: number;
  cached_prompt_tokens: number | null;
  models_used: number;
  onprem_only_calls: number;
  placement_raised_calls: number;
}

export interface TrajectoryList {
  application_id: string;
  since: string;
  until: string;
  offset: number;
  trajectories: TrajectoryListItem[];
  next_offset: number | null;
}

export type SwitchCause = "policy" | "failover" | "score";

export interface TrajectorySummary {
  trajectory_key: string;
  anonymous: boolean;
  first_seen: string | null;
  last_seen: string | null;
  duration_s: number | null;
  calls: number;
  served: number;
  semantic_cache_hits: number;
  by_status: Record<string, number>;
  cost_usd: number;
  guard_cost_usd: number | null;
  latency_ms_total: number;
  latency_ms_mean: number | null;
  latency_ms_max: number | null;
  prompt_tokens: number;
  completion_tokens: number;
  cached_prompt_tokens: number | null;
  cache_reported_calls: number;
  resent_prompt_tokens_estimate: number;
  uncached_resent_tokens: number | null;
  models: { model: string; calls: number; cost_usd: number }[];
  model_switches: number;
  switches_by_cause: Partial<Record<SwitchCause, number>>;
  switches: { request_id: string; ts: string; from: string; to: string; cause: SwitchCause }[];
  onprem_only_calls: number;
  placement_raised_calls: number;
  placement_tightenings: { request_id: string; ts: string; raised_to: string; raised_by: string[] }[];
  inherited_calls: number;
  inherited_entity_types: string[];
}

export interface TrajectoryCall {
  request_id: string;
  ts: string;
  status: string;
  chosen: string | null;
  tier_target: string | null;
  cost_usd: number;
  latency_ms: number;
  prompt_tokens: number;
  completion_tokens: number;
  cached_prompt_tokens: number | null;
  cache_hit: boolean;
  onprem_only: boolean | null;
  placement_raised_to: string | null;
  inherited: boolean;
}

export interface TrajectoryDetail {
  application_id: string;
  truncated: boolean;
  since: string | null;
  until: string;
  offset: number;
  next_offset: number | null;
  summary: TrajectorySummary;
  calls: TrajectoryCall[];
  envelope: {
    trajectory_mode: string;
    // none: nothing inherited; key: this trajectory's envelope; application:
    // the union of every live envelope of the app (`sticky`).
    inherit_scope: "none" | "key" | "application";
    next_call_inherits: string[];
    live_entity_types: string[];
    expires_at: string | null;
  };
}

export const adminApi = {
  pricingWarnings: (hours?: number) =>
    fetch(hours ? `/admin/pricing-warnings?hours=${hours}` : `/admin/pricing-warnings`, { credentials: "same-origin" })
      .then(j<PricingWarningsResponse>),
  me: () => fetch("/admin/me", { credentials: "same-origin" }).then(j<AdminMe>),
  login: (email: string, password: string) =>
    fetch("/admin/login", opts("POST", { email, password })).then(j<{ email: string }>),
  logout: () => fetch("/admin/logout", opts("POST")).then(j<{ ok: boolean }>),
  apps: () => fetch("/admin/applications", { credentials: "same-origin" }).then(j<AdminApp[]>),
  createApp: (body: { id: string; name: string; owner_email?: string; default_residency?: string }) =>
    fetch("/admin/applications", opts("POST", body)).then(j<{ application: AdminApp; token: string;
      langfuse_provisioning?: { status: "created" | "existing" | "failed"; detail?: string } }>),
  updateApp: (id: string, body: Partial<{ name: string; owner_email: string; status: string; default_residency: string }>) =>
    fetch(`/admin/applications/${id}`, opts("PATCH", body)).then(j<AdminApp>),
  guardPresets: () =>
    fetch("/admin/content-guard/presets", { credentials: "same-origin" }).then(j<GuardPresets>),
  setPolicy: (id: string, body: AdminPolicyWrite) =>
    fetch(`/admin/applications/${id}/policy`, opts("PUT", body)).then(j<AdminApp>),
  // Per-app Langfuse creds (B15, B33). The secret is write-only: reads return
  // the non-secret fields plus `secret_set` (and the last 4 only for a long
  // secret). PUT is a partial update and verifies from the API process unless
  // `verify` is false (air-gapped).
  getLangfuseCreds: (id: string) =>
    fetch(`/admin/applications/${id}/langfuse`, { credentials: CRED }).then(j<LangfuseSummary>),
  setLangfuseCreds: (id: string,
    body: Partial<{ host: string; public_key: string; secret_key: string; project_id: string }>,
    verify = true) =>
    fetch(`/admin/applications/${id}/langfuse${verify ? "" : "?verify=false"}`, opts("PUT", body))
      .then(j<AdminApp & { verified: boolean; langfuse: LangfuseSummary }>),
  // B15(c): create (or reuse) the app's own Langfuse project. Idempotent; never
  // returns the secret key, and never overwrites credentials already set.
  provisionLangfuse: (id: string) =>
    fetch(`/admin/applications/${id}/langfuse/provision`, opts("POST"))
      .then(j<AdminApp & { langfuse: LangfuseSummary; created: boolean; reused_project: boolean }>),
  deleteLangfuseCreds: (id: string) =>
    fetch(`/admin/applications/${id}/langfuse`, opts("DELETE")).then(j<AdminApp>),
  createToken: (id: string, name: string, maxSpendUsd?: number | null) =>
    fetch(`/admin/applications/${id}/tokens`,
          opts("POST", maxSpendUsd != null ? { name, max_spend_usd: maxSpendUsd } : { name }))
      .then(j<{ token: string; id: string; prefix: string; max_spend_usd: number | null }>),
  revokeToken: (tokenId: string) =>
    fetch(`/admin/tokens/${tokenId}/revoke`, opts("POST")).then(j<{ ok: boolean }>),
  usage: (applicationId?: string, hours?: number) => {
    const q = new URLSearchParams();
    if (applicationId) q.set("application_id", applicationId);
    if (hours) q.set("hours", String(hours));
    return fetch(`/admin/usage?${q.toString()}`, { credentials: "same-origin" }).then(j<UsageSummary>);
  },
  // Resolves null when the server predates the endpoint (404), so the panel can
  // say "not available on this server" instead of showing an error.
  rejections: async (p: RejectionsParams = {}): Promise<RejectionsResponse | null> => {
    const q = new URLSearchParams();
    if (p.applicationId) q.set("application_id", p.applicationId);
    if (p.reason) q.set("reason", p.reason);
    if (p.includeErrors) q.set("include_errors", "true");
    if (p.since) q.set("since", p.since);
    if (p.limit) q.set("limit", String(p.limit));
    if (p.offset) q.set("offset", String(p.offset));
    const r = await fetch(`/admin/rejections?${q.toString()}`, { credentials: "same-origin" });
    if (r.status === 404) return null;
    return j<RejectionsResponse>(r);
  },
  // B72 step 4: an application's trajectories (paged, newest first) and one
  // trajectory's task-level detail.
  trajectories: async (appId: string, p: { since?: string; until?: string; limit?: number; offset?: number } = {}) => {
    const q = new URLSearchParams();
    if (p.since) q.set("since", p.since);
    if (p.until) q.set("until", p.until);
    if (p.limit) q.set("limit", String(p.limit));
    if (p.offset) q.set("offset", String(p.offset));
    return fetch(`/admin/applications/${encodeURIComponent(appId)}/trajectories?${q.toString()}`, {
      credentials: "same-origin",
    }).then(j<TrajectoryList>);
  },
  trajectory: (appId: string, key: string, p: { since?: string; until?: string; offset?: number } = {}) => {
    const q = new URLSearchParams();
    if (p.since) q.set("since", p.since);
    if (p.until) q.set("until", p.until);
    if (p.offset) q.set("offset", String(p.offset));
    return fetch(
      `/admin/applications/${encodeURIComponent(appId)}/trajectories/${encodeURIComponent(key)}?${q.toString()}`,
      { credentials: "same-origin" },
    ).then(j<TrajectoryDetail>);
  },
  usageByApplication: (hours?: number) => {
    const q = new URLSearchParams();
    if (hours) q.set("hours", String(hours));
    return fetch(`/admin/usage/by-application?${q.toString()}`, { credentials: "same-origin" }).then(
      j<{ apps: UsageByApp[]; window_hours: number | null }>,
    );
  },
  metricsSummary: (p: MetricsParams) =>
    fetch(`/admin/metrics/summary?${metricsQuery(p)}`, { credentials: "same-origin" }).then(j<MetricsSummary>),
  metricsModels: (p: MetricsParams) =>
    fetch(`/admin/metrics/models?${metricsQuery(p)}`, { credentials: "same-origin" }).then(j<MetricsModels>),
  metricsApp: (appId: string, hours: number) =>
    fetch(`/admin/metrics/app/${encodeURIComponent(appId)}?hours=${hours}`, { credentials: "same-origin" }).then(
      j<MetricsApp>,
    ),
  // Artificial Analysis published metrics (docs/reference/external-metrics.md)
  externalSnapshots: () =>
    fetch("/admin/external-metrics/snapshots", { credentials: "same-origin" }).then(extJson<ExternalSnapshots>),
  externalMap: () => fetch("/admin/external-metrics/map", { credentials: "same-origin" }).then(extJson<ExternalMap>),
  externalSetMap: (model: string, ext_model_slug: string | null) =>
    fetch("/admin/external-metrics/map", opts("PUT", { model, ext_model_slug })).then(extJson<unknown>),
  externalRefresh: () =>
    fetch("/admin/external-metrics/refresh", { method: "POST", credentials: "same-origin" }).then(
      extJson<ExternalImportResult>,
    ),
  externalImport: (file: File) =>
    fetch("/admin/external-metrics/import", {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json" },
      body: file,
    }).then(extJson<ExternalImportResult>),
};

// 409/413/422/502 carry `detail` as a string; 429 carries {message, retry_after_s}.
async function extJson<T>(r: Response): Promise<T> {
  if (r.ok) return (await r.json()) as T;
  let msg = `${r.status} ${r.statusText}`;
  try {
    const d = ((await r.json()) as { detail?: unknown }).detail;
    if (typeof d === "string" && d.trim()) msg = d;
    else if (Array.isArray(d)) {
      // FastAPI validation errors: a list of {msg}
      msg = d.map((e: { msg?: string }) => e.msg ?? "").filter(Boolean).join("; ") || msg;
    } else if (d && typeof d === "object") {
      const o = d as { message?: unknown; retry_after_s?: unknown };
      if (typeof o.message === "string") {
        msg = o.message;
        if (typeof o.retry_after_s === "number" && !msg.includes(String(Math.ceil(o.retry_after_s)))) {
          msg += ` Try again in ${Math.ceil(o.retry_after_s)} s.`;
        }
      }
    }
  } catch {
    /* non-JSON error body */
  }
  throw new Error(msg);
}

export interface ExternalSnapshotInfo {
  id: number;
  source: string;
  origin: string;
  retrieved_at: string;
  index_version: string | null;
  row_count: number;
  /** True when an import carried no fetch date: retrieved_at is the upload time. */
  dated_at_upload: boolean;
}
export interface ExternalSnapshots {
  snapshots: ExternalSnapshotInfo[];
  fetch_enabled: boolean;
  fetch_disabled_reason: string | null;
}
export interface ExternalMapRow {
  model: string;
  placement: string;
  ext_model_slug: string | null;
  suggestions: string[];
}
export interface ExternalMap {
  models: ExternalMapRow[];
  snapshot_id: number | null;
}
export interface ExternalImportResult {
  snapshot_id: number;
  row_count: number;
  dated_at_upload?: boolean;
}

/** Artificial Analysis figures for a mapped model. Every field is nullable
 *  (null = not published, never 0). `ttft_s` is SECONDS; local TTFT is ms. */
export interface PublishedMetrics {
  slug: string;
  name: string | null;
  creator: string | null;
  intelligence_index: number | null;
  coding_index: number | null;
  math_index: number | null;
  price_in: number | null;
  price_out: number | null;
  price_blended: number | null;
  output_tps: number | null;
  ttft_s: number | null;
  ttfat_s: number | null;
  snapshot_id: number;
  retrieved_at: string;
  dated_at_upload?: boolean;
  index_version: string | null;
}

export type ComparabilityValue =
  | "comparable"
  | "partially_comparable"
  | "not_comparable"
  | "insufficient_local_data";

export interface Comparability {
  overall: ComparabilityValue;
  /** 0 = comparable .. 3 = not_comparable; the server owns the severity order. */
  overall_rank: number;
  speed: ComparabilityValue;
  ttft: ComparabilityValue;
  price: ComparabilityValue;
  reasons: string[];
}

export interface PublishedSnapshotInfo {
  snapshot_id: number;
  retrieved_at: string;
  dated_at_upload?: boolean;
  index_version: string | null;
  source: string;
  origin: string;
}

// --- Models-page metrics (GET /admin/metrics/*; docs/reference/metrics-api.md) ---
export interface MetricField {
  value: number | null;
  n: number;
  insufficient?: boolean;
  scope?: string;
  // `completed` extras
  failures?: number;
  // of `failures`: the only attempted endpoint failed, nothing to fail over to
  no_failover?: number;
  // null when a placement filter is on: rejections and cancels have no model
  policy_rejections?: number | null;
  excluded?: number | null;
  // `successful_reported` extra
  apps_reporting?: number;
}

export interface MetricsAlert {
  kind: string;
  severity: "warning" | "info" | string;
  model: string | null;
  message: string;
}

export interface MetricsSavings {
  routing: number;
  prompt_cache: number;
  compression: number;
  semantic_cache: number;
  total: number;
  excluded_rows: number;
}

export interface MetricsWindowSummary {
  /** No usage and no outcome rows at all in this window (server-decided). */
  empty: boolean;
  spend: { value: number; n: number };
  completed: MetricField;
  successful_reported: MetricField | null;
  cost_per_task: {
    attempted: number | null;
    successful: number | null;
    successful_insufficient: boolean;
    n_tasks: number;
    n_labelled: number;
    task_unit: "task" | "request" | string;
  };
  savings: MetricsSavings;
  route_reasons: Record<string, number>;
  workloads: string[];
}

export interface MetricsSummary {
  window: { hours: number; since: string; until: string };
  current: MetricsWindowSummary;
  previous: MetricsWindowSummary;
  alerts: MetricsAlert[];
  /** Newest AA snapshot, or null when none has been imported. */
  published?: PublishedSnapshotInfo | null;
  baseline: { model: string; as_of: string | null };
  generated_at: string;
}

/** The one point a model contributes to the cost chart, chosen by the server. */
export interface ChartPoint {
  x: number;
  x_kind: "per_successful_task" | "per_task";
  y: number;
  y_kind: "reported" | "completed";
}

export interface ModelMetricsRow {
  model: string;
  placement: "onprem" | "cloud" | "unknown" | string;
  requests: number;
  spend: number;
  completed: MetricField;
  successful_reported: MetricField;
  chart: ChartPoint | null;
  cost_per_successful_task: MetricField;
  cost_per_task: MetricsWindowSummary["cost_per_task"];
  p95_latency_ms: number | null;
  cache_hit_rate: number | null;
  errors: number;
  failovers: number;
  speed_tps: MetricField;
  ttft_ms: { p50: number | null; p95: number | null; n: number; insufficient?: boolean; scope?: string };
  status: string;
  /** 0 = worst (cost anomaly) .. 5 = healthy; the server owns the order. */
  status_rank: number;
  status_reasons: string[];
  /** AA figures; null when unmapped or the slug is not in the latest snapshot. */
  published?: PublishedMetrics | null;
  comparability?: Comparability;
}

export interface MetricsModels {
  window: { hours: number; since: string; until: string };
  models: ModelMetricsRow[];
  generated_at: string;
}

export interface MetricsParams {
  hours: number;
  applicationId?: string;
  workload?: string;
  placement?: string;
}

export interface AppBudget {
  monthly_budget_usd: number | null;
  month_to_date_usd: number;
  forecast_usd: number;
  risk: "low" | "watch" | "high" | null;
  month: string;
}

export interface AppWindowView {
  budget: AppBudget;
  cost_per_task: MetricsWindowSummary["cost_per_task"];
  successful_reported: MetricField | null;
  completed: MetricField;
  p95_task_time_ms: { value: number | null; n: number; insufficient: boolean; task_unit: "task" | "request" | string };
  spend_by_workload: { workload: string | null; usd: number }[];
  retries_and_failovers_usd: number;
  models_used: { model: string; requests: number; share: number }[];
  route_reasons: { reason: string; count: number; share: number }[];
}

export interface MetricsApp {
  application_id: string;
  window: { hours: number; since: string; until: string };
  current: AppWindowView;
  previous: AppWindowView;
  generated_at: string;
}

function metricsQuery(p: MetricsParams): string {
  const q = new URLSearchParams();
  q.set("hours", String(p.hours));
  if (p.applicationId) q.set("application_id", p.applicationId);
  if (p.workload) q.set("workload", p.workload);
  if (p.placement) q.set("placement", p.placement);
  return q.toString();
}

// --- Model onboarding (pure router; Task 5/7) -------------------------------
// routeForge deploys nothing — operators stand up an OpenAI-compatible
// endpoint themselves and onboard it here at runtime (name, slug, tier,
// endpoint, price, which apps may use it). Backend: app/api/admin_routes.py —
// POST/GET /admin/infra/models, PUT/DELETE /admin/infra/models/{slug}.

export type OnboardedModel = {
  slug: string; display_name: string; tier: string; provider: string;
  endpoint: string; api_key_env: string | null;
  // B68: where this endpoint's key comes from -- "stored" (given at onboarding,
  // encrypted at rest, write-only), "env" (api_key_env) or null (no key). The
  // key itself is never returned; `api_key_hint` is its last 4 characters for
  // a stored key of 12+ characters, else null.
  api_key_source?: "stored" | "env" | null;
  api_key_hint?: string | null;
  price_input: number; price_output: number;
  quality: number | null; context_window: number | null;
  // B82: concurrency admission across every app (null = no limit).
  max_concurrent?: number | null;
  // B66: capacity the operator DECLARED for the offline simulator. Declaration
  // only -- nothing at request time reads these (null = not declared).
  declared_requests_per_minute?: number | null;
  declared_tokens_per_minute?: number | null;
  declared_output_tokens_per_minute?: number | null;
  // B81: reasoning-effort levels the operator DECLARED this endpoint
  // supports (null/absent = not declared: eligible for every request).
  reasoning_efforts?: string[] | null;
  // B50: where `context_window` came from — "operator" (a human typed it),
  // "probed" (captured from the endpoint's own `max_model_len` on onboard or
  // edit), or null when context_window is null. Server-derived only — never
  // part of OnboardIn, never sent by the client.
  context_window_source: string | null;
  enabled: boolean; allowed_app_ids: string[] | null;
  probe_status: string; probe_error: string | null; notes: string | null;
  // P1b endpoint data-handling declarations (design §2), returned raw (the
  // stored value, not resolved through a provider default) by
  // GET/POST/PUT /admin/infra/models (app/api/admin_routes.py::_onboarded_dict).
  // Optional here only because a row onboarded before this shipped has them
  // as null — the field itself is always present on the wire.
  region?: string | null;
  prompt_retention?: string | null;
  accepts_raw_sensitive?: boolean | null;
  // Step-7 circuit breaker (B45) -- THIS REPLICA's view (per-process, like
  // app/gateway/breaker.py). "closed" when the breaker is disabled or the
  // model has never failed. Optional only for the same reason the P1b
  // declarations above are: rows returned before this shipped had no field
  // on the wire; the server always sends it now.
  circuit?: { state: string; consecutive_failures: number; open_until_s: number | null };
  // B132: which breaker `circuit` is -- "guard" for a guard-role row (the content
  // guard's own circuit), "routing" for every other row (the step-7 breaker).
  circuit_scope?: "guard" | "routing";
  // B156: THIS replica's periodic liveness check (GET {endpoint}/models every
  // model_liveness.interval_s). Observational only -- it never changes
  // `enabled` or `probe_status`. null when the check is off; "unknown" when not
  // checked yet (disabled rows are never checked). Listing (GET) only.
  liveness?: {
    state: "up" | "down" | "unknown";
    last_ok_at: string | null;
    last_checked_at: string | null;
    consecutive_failures: number;
    last_error_kind: string | null;
  } | null;
  // B75: derived from served traffic -- "not_reported" means the endpoint
  // returns no prompt_tokens_details. Listing (GET) only; optional elsewhere.
  cache_reporting?: "reported" | "not_reported" | "unknown";
  // USD/1M for provider-cached prompt tokens; null = none declared (bills at price_input).
  price_cached_input?: number | null;
  // Content guard: a `guard` row is a classifier endpoint, never routed for
  // user traffic. Older servers omit both (read as chat / null).
  role?: ModelRole;
  guard_protocol?: string | null;
};
export type ModelRole = "chat" | "guard";
// app/policy/guard/adapters.py GUARD_PROTOCOLS.
export const GUARD_PROTOCOLS = [
  "llama_guard", "nemoguard_content_safety", "nemoguard_jailbreak_detect",
  "granite_guardian", "sequence_classifier",
] as const;
export type OnboardIn = {
  slug: string; display_name: string; tier: string; endpoint: string;
  api_key_env?: string | null; price_input: number; price_output: number;
  quality?: number | null; context_window?: number | null;
  max_concurrent?: number | null;
  declared_requests_per_minute?: number | null;
  declared_tokens_per_minute?: number | null;
  declared_output_tokens_per_minute?: number | null;
  reasoning_efforts?: string[] | null;
  allowed_app_ids?: string[] | null; notes?: string | null;
  enabled?: boolean;
  // B68: the endpoint key itself (stored encrypted; needs ENCRYPTION_KEY on
  // the server). Never together with api_key_env. OMITTED = keep the stored
  // key (the console never has it to resubmit); null = remove it; a string =
  // replace it (and clear api_key_env).
  api_key?: string | null;
  // P1b endpoint data-handling declarations (design §2/§8), accepted by
  // POST/PUT /admin/infra/models (app/api/admin_routes.py::OnboardIn) and
  // passed through to store.upsert_onboarded. null/omitted = undeclared
  // ("unknown" at resolution time). Full-replace on PUT, like every other
  // optional field on this route: an omitted value clears the stored one
  // back to undeclared, it does not preserve it.
  region?: string | null;
  prompt_retention?: string | null;       // "none" | "retained" | null (unknown)
  accepts_raw_sensitive?: boolean | null; // JSON boolean, null = unknown
  // Content guard. On PUT an OMITTED role / guard_protocol keeps the stored
  // value, and switching a guard row to chat needs `guard_protocol: null`
  // sent explicitly -- so the console form always sends BOTH (see toBody).
  role?: ModelRole;
  guard_protocol?: string | null;
};
export const onboardApi = {
  list: () => fetch("/admin/infra/models", { credentials: CRED }).then(j<OnboardedModel[]>),
  create: (body: OnboardIn) =>
    fetch("/admin/infra/models", opts("POST", body)).then(j<OnboardedModel & {enabled: boolean}>),
  update: (slug: string, body: Partial<OnboardIn>) =>
    fetch(`/admin/infra/models/${encodeURIComponent(slug)}`, opts("PUT", body)).then(j<OnboardedModel>),
  remove: (slug: string) =>
    fetch(`/admin/infra/models/${encodeURIComponent(slug)}`, opts("DELETE")).then(j<{ ok: boolean }>),
};

// --- Per-app privacy rules (custom recognizers + sensitivity rules) --------
// Backend: app/api/admin_routes.py — GET/PUT /admin/applications/{id}/privacy.

export interface Recognizer {
  name: string;
  regex: string;
  score: number;
}

export interface SensitivityRule {
  entities: string[];
  sensitivity: string;
  risk_class: string;
  residency: string;
  require_verification: boolean;
}

export interface PrivacyProfile {
  recognizers: Recognizer[];
  rules: SensitivityRule[];
}

export async function getPrivacy(appId: string): Promise<PrivacyProfile> {
  return fetch(`/admin/applications/${appId}/privacy`, { credentials: "same-origin" }).then(j<PrivacyProfile>);
}

// The backend's PUT handler only ever returns `{"ok": true}` on success — it
// does not echo the stored profile. Callers must re-fetch via getPrivacy() to
// see what was actually persisted (and, on Reset, the global-fallback rules
// the server now serves).
export async function putPrivacy(appId: string, profile: PrivacyProfile): Promise<void> {
  const r = await fetch(`/admin/applications/${appId}/privacy`, opts("PUT", profile));
  if (!r.ok) throw new Error(await errDetail(r));
}

// The ten serving-plane steps, in order, for the flow visualizer. `caption` is
// the one-line "what this step does", shown on the node and in the step inspector.
export interface StepMeta {
  key: string;
  label: string;
  caption: string;
}
export const STEPS: StepMeta[] = [
  { key: "request", label: "Request", caption: "Incoming OpenAI-compatible call" },
  { key: "gate", label: "Policy Gate", caption: "Detect & redact PII/PHI, set residency" },
  { key: "context", label: "Policy Context", caption: "Immutable policy travels with the request" },
  { key: "task_mode", label: "Task Mode", caption: "Direct — agent loops run in the client" },
  { key: "compression", label: "Compression", caption: "Headroom shrinks tool output & history" },
  { key: "router", label: "Model Router", caption: "Picks model + tier per call, by cost & risk" },
  { key: "gateway", label: "Gateway", caption: "Quotas, breakers, fallback on failure" },
  { key: "backend", label: "Backend", caption: "Runs on the chosen serving path" },
  { key: "verify", label: "Verify", caption: "Leakage check on the completion" },
  { key: "response", label: "Response", caption: "Governed answer + full decision trace" },
];

export function stepMeta(key: string): StepMeta | undefined {
  return STEPS.find((s) => s.key === key);
}

// Cheap/mid/frontier come from the single token source (tokens.ts). "?" is a
// local fallback for an unresolved tier — not part of the semantic palette,
// so it isn't in tokens.ts — kept here so existing `TIER_COLOR[t] ?? TIER_COLOR["?"]`
// call sites keep their grey fallback behaviour unchanged.
export const TIER_COLOR: Record<string, string> = {
  ...TIER_HEX,
  "?": "#6b7280",
};
