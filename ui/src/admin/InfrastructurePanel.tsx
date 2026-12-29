import { useEffect, useState } from "react";
import { onboardApi, adminApi, GUARD_PROTOCOLS } from "../api";
import type { OnboardedModel, OnboardIn, AdminApp, ModelRole, PricingWarningsResponse } from "../api";
import { priceHint } from "../console/priceWarnings";
import { Panel, TierDot } from "../components/common";

const TIERS = ["cheap", "mid", "frontier"] as const;
// B81: the server's reasoning-effort levels (app/models.py::REASONING_EFFORTS,
// the pinned openai SDK's enum), in its canonical order.
export const REASONING_EFFORTS = ["none", "minimal", "low", "medium", "high", "xhigh", "max"] as const;

function Toggle({ on, onToggle, label }: { on: boolean; onToggle: () => void; label: string }) {
  return (
    <button
      type="button"
      onClick={onToggle}
      aria-pressed={on}
      aria-label={label}
      title={label}
      className="relative inline-flex h-4 w-7 shrink-0 items-center rounded-full transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent"
    >
      <span
        aria-hidden="true"
        className={`absolute inset-0 rounded-full transition-colors ${on ? "bg-cheap" : "bg-gray-600"}`}
      />
      <span
        aria-hidden="true"
        className={`relative inline-block h-3 w-3 rounded-full bg-white transition-transform ${
          on ? "translate-x-[15px]" : "translate-x-0.5"
        }`}
      />
    </button>
  );
}

const inputCls =
  "rounded bg-ink border border-edge px-2 py-1 text-xs font-mono text-gray-100 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent";

function HealthBadge({ status, error }: { status: string; error: string | null }) {
  const cls =
    status === "healthy"
      ? "text-cheap"
      : status === "unreachable" || status === "unauthorized"
        ? "text-alert"
        : "text-gray-500";
  const mark = status === "healthy" || status === "unreachable" || status === "unauthorized" ? "●" : "○";
  const label = status === "unauthorized" ? "unauthorized (credentials rejected)" : status;
  return (
    <span className={`inline-flex items-center gap-1 whitespace-nowrap font-mono text-xs ${cls}`} title={error ?? undefined}>
      <span aria-hidden="true">{mark}</span>
      {label}
    </span>
  );
}

// Step-7 circuit breaker (B45): a small badge next to HealthBadge when this
// replica's breaker state is not "closed" -- "circuit open" (amber, the
// existing `frontier` tier color) or "half-open" for half_open (cooldown
// over; the next reported result closes or reopens it -- see
// app/gateway/breaker.py). Nothing renders when closed, matching
// HealthBadge's convention of silence for the unremarkable case.
function CircuitBadge({
  circuit,
  scope,
}: {
  circuit: OnboardedModel["circuit"];
  scope?: OnboardedModel["circuit_scope"];
}) {
  if (!circuit || circuit.state === "closed") return null;
  // B132: a guard row's circuit is the content guard's own, not the routing one.
  const guard = scope === "guard";
  const label = guard
    ? circuit.state === "half_open" ? "guard half-open" : "guard circuit open"
    : circuit.state === "half_open" ? "half-open" : "circuit open";
  const retry =
    circuit.state === "open" && circuit.open_until_s != null
      ? `; retry in ${Math.max(0, Math.round(circuit.open_until_s))}s`
      : "";
  const title = guard
    ? `guard endpoint: ${circuit.consecutive_failures} consecutive failures${retry} — requests that use it fail closed (503 in enforce)`
    : `${circuit.consecutive_failures} consecutive failures${retry}`;
  return (
    <span
      className="inline-flex items-center gap-1 whitespace-nowrap font-mono text-xs text-frontier"
      title={title}
    >
      <span aria-hidden="true">●</span>
      {label}
    </span>
  );
}

// B156: a red badge when this replica's periodic liveness check last found the
// endpoint not answering, even though the stored onboarding `probe_status` may
// still say "healthy". Silent for "up" and "unknown", like CircuitBadge.
function LivenessBadge({ liveness }: { liveness: OnboardedModel["liveness"] }) {
  if (!liveness || liveness.state !== "down") return null;
  const since = liveness.last_ok_at ? `last answered ${liveness.last_ok_at}` : "never answered since this replica started";
  return (
    <span
      className="inline-flex items-center gap-1 whitespace-nowrap font-mono text-xs text-alert"
      title={`liveness check: ${liveness.last_error_kind ?? "error"}, ${liveness.consecutive_failures} consecutive failures; ${since}. Observational only: routing is unchanged.`}
    >
      <span aria-hidden="true">●</span>
      not answering
    </span>
  );
}

// B75: amber badge when served traffic shows the endpoint never reports
// prompt_tokens_details (so cached tokens are billed at full price). Silent
// for "reported" and "unknown" (too little traffic to say).
function CacheBadge({ status }: { status: OnboardedModel["cache_reporting"] }) {
  if (status !== "not_reported") return null;
  return (
    <span
      className="inline-flex items-center gap-1 whitespace-nowrap font-mono text-xs text-frontier"
      title="This endpoint returns no prompt_tokens_details, so RouteForge can't see prefix-cache hits and bills every prompt token at full price. On vLLM, start the server with --enable-prompt-tokens-details."
    >
      <span aria-hidden="true">●</span>
      No cache data
    </span>
  );
}

// The onboard/edit field set, held as strings (what the inputs actually carry)
// so one control block serves both forms. Onboard (POST) and edit (PUT) take
// the same full `OnboardIn` body server-side, so they take the same fields.
type KeyMode = "none" | "env" | "stored";

type ModelFormFields = {
  slug: string;
  displayName: string;
  tier: string;
  endpoint: string;
  // B68: how the endpoint's key is supplied. "stored" = typed here, stored
  // encrypted, never shown again; "env" = name of an env var in the API pod.
  keyMode: KeyMode;
  apiKeyEnv: string;
  // The password input. Never pre-filled from the server (it cannot be: the
  // key is write-only). Empty in "stored" mode = keep the stored key.
  apiKey: string;
  priceInput: string;
  priceOutput: string;
  quality: string;
  contextWindow: string;
  maxConcurrent: string;        // B82: "" = no limit
  // B66: declared capacity for the offline simulator ("" = not declared).
  // Declarations only -- nothing enforces them.
  requestsPerMinute: string;
  tokensPerMinute: string;
  outputTokensPerMinute: string;
  // B81: declared reasoning-effort levels; none checked = not declared
  // (eligible for every request). A declaration is enforced: a request
  // naming a level left out here is never routed to this model.
  reasoningEfforts: string[];
  appIds: string[];
  notes: string;
  // P1b data-handling declarations (design §2/§8): what the operator
  // declares about this endpoint, not a verified fact. "unknown" is the
  // default for all three -- an endpoint that declares nothing behaves
  // exactly as it did before P1b (design §12).
  region: string;               // free token, "" = unset/unknown
  promptRetention: string;      // "unknown" | "none" | "retained"
  acceptsRawSensitive: string;  // "unknown" | "true" | "false"
  // Content guard: a `guard` row is a classifier endpoint, never routed for
  // user traffic. `guardProtocol` only means anything when role is guard.
  role: ModelRole;
  guardProtocol: string;        // "" = none chosen (only legal for chat)
};

const EMPTY_FIELDS: ModelFormFields = {
  slug: "", displayName: "", tier: "mid", endpoint: "", keyMode: "none", apiKeyEnv: "", apiKey: "",
  priceInput: "", priceOutput: "", quality: "", contextWindow: "", maxConcurrent: "",
  requestsPerMinute: "", tokensPerMinute: "", outputTokensPerMinute: "",
  reasoningEfforts: [],
  appIds: [], notes: "",
  region: "", promptRetention: "unknown", acceptsRawSensitive: "unknown",
  role: "chat", guardProtocol: "",
};

// Seed the edit form from the row the server already stored.
export function fieldsOf(m: OnboardedModel): ModelFormFields {
  return {
    slug: m.slug,
    displayName: m.display_name,
    tier: m.tier,
    endpoint: m.endpoint,
    keyMode: m.api_key_source === "stored" ? "stored" : m.api_key_env ? "env" : "none",
    apiKeyEnv: m.api_key_env?.startsWith("(invalid") ? "" : (m.api_key_env ?? ""),
    apiKey: "",
    priceInput: String(m.price_input),
    priceOutput: String(m.price_output),
    quality: m.quality === null ? "" : String(m.quality),
    contextWindow: m.context_window === null ? "" : String(m.context_window),
    maxConcurrent: m.max_concurrent == null ? "" : String(m.max_concurrent),
    requestsPerMinute: m.declared_requests_per_minute == null ? "" : String(m.declared_requests_per_minute),
    tokensPerMinute: m.declared_tokens_per_minute == null ? "" : String(m.declared_tokens_per_minute),
    outputTokensPerMinute:
      m.declared_output_tokens_per_minute == null ? "" : String(m.declared_output_tokens_per_minute),
    reasoningEfforts: m.reasoning_efforts ?? [],
    appIds: m.allowed_app_ids ?? [],
    notes: m.notes ?? "",
    // `undefined` (the server doesn't send these back yet -- see the
    // OnboardedModel comment in api.ts) and `null` (declared unset) both
    // read as "unknown", same as the server's own `_declared()`.
    region: m.region ?? "",
    promptRetention: m.prompt_retention ?? "unknown",
    acceptsRawSensitive: m.accepts_raw_sensitive == null ? "unknown" : String(m.accepts_raw_sensitive),
    // An older server sends neither: read as a chat row.
    role: m.role === "guard" ? "guard" : "chat",
    guardProtocol: m.guard_protocol ?? "",
  };
}

// One body shape for POST and PUT — the server re-validates and re-probes the
// whole body on either. `enabled` is explicit admin intent; the server ANDs it
// with the probe result, so an unreachable model is always saved disabled.
// B68 key fields: exactly one of api_key / api_key_env. In "stored" mode an
// empty password input OMITS api_key, which the server reads as "keep the
// stored key"; "none" (and "env" with no name) sends api_key: null, which
// removes any stored key.
function keyBody(f: ModelFormFields): Pick<OnboardIn, "api_key" | "api_key_env"> {
  if (f.keyMode === "stored") {
    return f.apiKey.trim() ? { api_key_env: null, api_key: f.apiKey } : { api_key_env: null };
  }
  if (f.keyMode === "env" && f.apiKeyEnv.trim()) return { api_key_env: f.apiKeyEnv.trim() };
  return { api_key_env: null, api_key: null };
}

export function toBody(f: ModelFormFields, enabled: boolean): OnboardIn {
  return {
    slug: f.slug.trim(),
    display_name: f.displayName.trim(),
    tier: f.tier,
    endpoint: f.endpoint.trim(),
    ...keyBody(f),
    price_input: Number(f.priceInput),
    price_output: Number(f.priceOutput),
    quality: f.quality.trim() ? Number(f.quality) : null,
    context_window: f.contextWindow.trim() ? Number(f.contextWindow) : null,
    max_concurrent: f.maxConcurrent.trim() ? Number(f.maxConcurrent) : null,
    declared_requests_per_minute: f.requestsPerMinute.trim() ? Number(f.requestsPerMinute) : null,
    declared_tokens_per_minute: f.tokensPerMinute.trim() ? Number(f.tokensPerMinute) : null,
    declared_output_tokens_per_minute: f.outputTokensPerMinute.trim()
      ? Number(f.outputTokensPerMinute) : null,
    reasoning_efforts: f.reasoningEfforts.length > 0
      ? REASONING_EFFORTS.filter((e) => f.reasoningEfforts.includes(e)) : null,
    allowed_app_ids: f.appIds.length > 0 ? f.appIds : null,
    notes: f.notes.trim() ? f.notes.trim() : null,
    enabled,
    // P1b declarations -- "unknown" in the form means "declare nothing",
    // sent as null (the server's own no-declaration value), not the string
    // "unknown". Region is a free token; the server normalizes it
    // (strip + lowercase) the same way ModelRegistry resolves it for
    // routing, so no client-side normalization is needed here.
    //
    // accepts_raw_sensitive is always sent explicitly by this form (as an
    // actual JSON `null` when "unknown" is selected, never omitted) -- so
    // this form is unaffected by the server's omission-vs-null distinction
    // for that field (app/api/admin_routes.py::_resolved_accepts_raw_sensitive):
    // choosing "unknown" here is a real, explicit clear, exactly as it looks.
    region: f.region.trim() ? f.region.trim() : null,
    prompt_retention: f.promptRetention === "unknown" ? null : f.promptRetention,
    accepts_raw_sensitive: f.acceptsRawSensitive === "unknown" ? null : f.acceptsRawSensitive === "true",
    // Content guard: BOTH are always sent explicitly. On PUT an omitted role or
    // guard_protocol keeps the stored value, and turning a guard row back into
    // chat only works with `guard_protocol: null` sent. So a chat row sends
    // role "chat" + guard_protocol null; a guard row sends its protocol.
    role: f.role,
    guard_protocol: f.role === "guard" ? (f.guardProtocol || null) : null,
  };
}

// The shared control block. `lockSlug` renders slug read-only: the PUT is keyed
// by the path slug, so an edit can never rename a model — that is a delete +
// re-onboard (B21).
function ModelFields({
  fields,
  onChange,
  apps,
  lockSlug = false,
  contextWindowSource = null,
  storedKey = null,
  baseline = null,
  cachedInputPrice = null,
}: {
  fields: ModelFormFields;
  onChange: (f: ModelFormFields) => void;
  apps: AdminApp[];
  lockSlug?: boolean;
  // B68: on the edit form, whether a key is already stored for this model
  // (and its hint), so "stored" mode can say "leave blank to keep it".
  storedKey?: { hint: string | null } | null;
  // B50: the stored row's `context_window_source`, so the edit form can show
  // the number came from the endpoint rather than an operator. Undefined/null
  // on the onboard form (nothing stored yet) — no hint there.
  contextWindowSource?: string | null;
  // B125: the savings baseline and this model's stored cached-input price, so
  // the edit form can say why these prices make Saved read negative.
  baseline?: PricingWarningsResponse["baseline"] | null;
  cachedInputPrice?: number | null;
}) {
  const hint = priceHint(baseline, {
    input: fields.priceInput.trim() === "" ? NaN : Number(fields.priceInput),
    output: fields.priceOutput.trim() === "" ? NaN : Number(fields.priceOutput),
    cachedInput: cachedInputPrice,
  });
  const set = (patch: Partial<ModelFormFields>) => onChange({ ...fields, ...patch });
  return (
    <>
      <div className="grid grid-cols-2 gap-3">
        <label className="flex flex-col gap-1 text-xs text-gray-500">
          display name
          <input required value={fields.displayName} onChange={(e) => set({ displayName: e.target.value })} className={inputCls} />
        </label>
        <label className="flex flex-col gap-1 text-xs text-gray-500">
          slug{lockSlug ? " (fixed — delete & re-onboard to change)" : ""}
          <input
            required
            readOnly={lockSlug}
            value={fields.slug}
            onChange={(e) => set({ slug: e.target.value })}
            placeholder="e.g. llama-3-70b-onprem"
            title={lockSlug ? "The slug is the model's identity and the key the endpoint is probed for — to change it, delete the model and onboard it again." : undefined}
            className={`${inputCls}${lockSlug ? " text-gray-500 cursor-not-allowed" : ""}`}
          />
          <span className="text-[11px] text-gray-500">Must equal the model id the endpoint serves (its /v1/models id).</span>
        </label>
        <label className="flex flex-col gap-1 text-xs text-gray-500">
          tier
          <select value={fields.tier} onChange={(e) => set({ tier: e.target.value })} className={inputCls}>
            {TIERS.map((t) => (
              <option key={t} value={t}>{t}</option>
            ))}
          </select>
        </label>
        <label className="flex flex-col gap-1 text-xs text-gray-500">
          role
          <select
            value={fields.role}
            onChange={(e) => {
              const role = e.target.value as ModelRole;
              set({ role, guardProtocol: role === "guard" ? fields.guardProtocol : "" });
            }}
            className={inputCls}
          >
            <option value="chat">chat (routed for traffic)</option>
            <option value="guard">guard (content-guard classifier)</option>
          </select>
          {fields.role === "guard" && (
            <span className="text-[11px] text-gray-500">A guard model is never routed for user traffic; apps pick it as their content-guard classifier.</span>
          )}
        </label>
        {fields.role === "guard" && (
          <label className="flex flex-col gap-1 text-xs text-gray-500">
            guard protocol
            <select
              required
              value={fields.guardProtocol}
              onChange={(e) => set({ guardProtocol: e.target.value })}
              className={inputCls}
            >
              <option value="">select a protocol…</option>
              {GUARD_PROTOCOLS.map((g) => (
                <option key={g} value={g}>{g}</option>
              ))}
            </select>
          </label>
        )}
        <label className="flex flex-col gap-1 text-xs text-gray-500">
          endpoint
          <input required value={fields.endpoint} onChange={(e) => set({ endpoint: e.target.value })} placeholder="http://host:port/v1" className={inputCls} />
        </label>
        <div className="flex flex-col gap-1 text-xs text-gray-500">
          <label className="flex flex-col gap-1">
            endpoint API key
            <select
              value={fields.keyMode}
              onChange={(e) => set({ keyMode: e.target.value as KeyMode, apiKey: "" })}
              className={inputCls}
            >
              <option value="none">no key</option>
              <option value="stored">API key (stored encrypted)</option>
              <option value="env">API key env var</option>
            </select>
          </label>
          {fields.keyMode === "stored" && (
            <>
              <input
                type="password"
                autoComplete="new-password"
                aria-label="API key (stored encrypted)"
                required={!storedKey}
                value={fields.apiKey}
                onChange={(e) => set({ apiKey: e.target.value })}
                placeholder={storedKey ? `key stored ${keyDots(storedKey.hint)} — leave blank to keep` : "paste the endpoint's API key"}
                className={inputCls}
              />
              <span className="text-[11px] text-gray-500">
                Stored encrypted (needs ENCRYPTION_KEY on the API server) and never shown again. Takes effect immediately — no redeploy.
              </span>
              {storedKey && (
                <button
                  type="button"
                  onClick={() => set({ keyMode: "none", apiKey: "" })}
                  className="self-start rounded border border-edge text-gray-400 hover:text-frontier hover:border-frontier px-2 py-0.5 text-[11px] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent"
                >
                  remove stored key
                </button>
              )}
            </>
          )}
          {fields.keyMode === "env" && (
            <>
              <input
                aria-label="API key env var"
                value={fields.apiKeyEnv}
                onChange={(e) => set({ apiKeyEnv: e.target.value })}
                placeholder="SP_ONPREM_API_KEY"
                className={inputCls}
              />
              <span className="text-[11px] text-gray-500">Name of an environment variable in the API container, e.g. SP_ONPREM_API_KEY — not the key.</span>
            </>
          )}
          {fields.keyMode === "none" && storedKey && (
            <span className="text-[11px] text-frontier">The stored key will be removed on save.</span>
          )}
        </div>
        <div className="grid grid-cols-2 gap-3">
          <label className="flex flex-col gap-1 text-xs text-gray-500">
            price / 1M input ($)
            <input required type="number" step="any" min={0} value={fields.priceInput} onChange={(e) => set({ priceInput: e.target.value })} className={inputCls} />
          </label>
          <label className="flex flex-col gap-1 text-xs text-gray-500">
            price / 1M output ($)
            <input required type="number" step="any" min={0} value={fields.priceOutput} onChange={(e) => set({ priceOutput: e.target.value })} className={inputCls} />
          </label>
        </div>
        {hint && <p role="note" className="text-[11px] text-frontier">{hint}</p>}
        <label className="flex flex-col gap-1 text-xs text-gray-500">
          quality (optional)
          <input type="number" step="any" min={0} value={fields.quality} onChange={(e) => set({ quality: e.target.value })} placeholder="(none)" className={inputCls} />
        </label>
        <label className="flex flex-col gap-1 text-xs text-gray-500">
          {contextWindowSource === "probed" ? "context window (from endpoint)" : "context window (optional)"}
          <input
            type="number"
            step="1"
            min={1}
            value={fields.contextWindow}
            onChange={(e) => set({ contextWindow: e.target.value })}
            placeholder="(none)"
            title={
              contextWindowSource === "probed"
                ? "Read from the endpoint's /v1/models (max_model_len). Type a value to override it."
                : undefined
            }
            className={inputCls}
          />
        </label>
        <label className="flex flex-col gap-1 text-xs text-gray-500">
          max concurrent (optional)
          <input
            type="number"
            step="1"
            min={1}
            max={100000}
            value={fields.maxConcurrent}
            onChange={(e) => set({ maxConcurrent: e.target.value })}
            placeholder="(no limit)"
            title="Most requests in flight on this endpoint across every application and replica. When it is full, requests route to another eligible endpoint, or get a 503 with Retry-After."
            className={inputCls}
          />
        </label>
        <label className="flex flex-col gap-1 text-xs text-gray-500">
          requests / minute (declared, optional)
          <input
            type="number"
            step="any"
            min={0}
            value={fields.requestsPerMinute}
            onChange={(e) => set({ requestsPerMinute: e.target.value })}
            placeholder="(not declared)"
            title="A declaration for the offline capacity simulator only: RouteForge records it and enforces nothing with it. Use max concurrent for an enforced limit."
            className={inputCls}
          />
        </label>
        <label className="flex flex-col gap-1 text-xs text-gray-500">
          tokens / minute (declared, optional)
          <input
            type="number"
            step="any"
            min={0}
            value={fields.tokensPerMinute}
            onChange={(e) => set({ tokensPerMinute: e.target.value })}
            placeholder="(not declared)"
            title="A declaration for the offline capacity simulator only: RouteForge records it and enforces nothing with it. Use max concurrent for an enforced limit."
            className={inputCls}
          />
        </label>
        <label className="flex flex-col gap-1 text-xs text-gray-500">
          output tokens / minute (declared, optional)
          <input
            type="number"
            step="any"
            min={0}
            value={fields.outputTokensPerMinute}
            onChange={(e) => set({ outputTokensPerMinute: e.target.value })}
            placeholder="(not declared)"
            title="A declaration for the offline capacity simulator only: RouteForge records it and enforces nothing with it. Use max concurrent for an enforced limit."
            className={inputCls}
          />
        </label>
      </div>

      <fieldset
        className="flex flex-col gap-1 text-xs text-gray-500"
        title="The reasoning_effort levels this endpoint supports, as you declare them (not probed). None checked = not declared: every request may use this model and its reasoning_effort is forwarded as-is. Once declared, a request naming a level not checked here is never routed to this model."
      >
        <legend>reasoning efforts supported (declared, optional; none checked = not declared)</legend>
        <div className="flex flex-wrap gap-3">
          {REASONING_EFFORTS.map((e) => (
            <label key={e} className="flex items-center gap-1">
              <input
                type="checkbox"
                checked={fields.reasoningEfforts.includes(e)}
                onChange={(ev) => set({
                  reasoningEfforts: ev.target.checked
                    ? [...fields.reasoningEfforts, e]
                    : fields.reasoningEfforts.filter((x) => x !== e),
                })}
              />
              {e}
            </label>
          ))}
        </div>
      </fieldset>

      <label className="flex flex-col gap-1 text-xs text-gray-500">
        applications (none selected = all apps)
        <select
          multiple
          value={fields.appIds}
          onChange={(e) => set({ appIds: Array.from(e.target.selectedOptions).map((o) => o.value) })}
          className={`${inputCls} h-24`}
        >
          {apps.map((a) => (
            <option key={a.id} value={a.id}>{a.name}</option>
          ))}
        </select>
      </label>

      <label className="flex flex-col gap-1 text-xs text-gray-500">
        notes
        <input value={fields.notes} onChange={(e) => set({ notes: e.target.value })} placeholder="(none)" className={inputCls} />
      </label>

      <div className="flex flex-col gap-2 rounded-md border border-edge/60 p-2.5">
        <p className="text-[10px] uppercase tracking-wide text-gray-500">Data handling</p>
        <div className="grid grid-cols-3 gap-3">
          <label className="flex flex-col gap-1 text-xs text-gray-500">
            region
            <input
              value={fields.region}
              onChange={(e) => set({ region: e.target.value })}
              placeholder="unknown"
              title="A free token, e.g. us / eu / de / onprem — RouteForge ships no geography list; matched exactly against an application's allowed_regions."
              className={inputCls}
            />
          </label>
          <label className="flex flex-col gap-1 text-xs text-gray-500">
            prompt retention
            <select
              value={fields.promptRetention}
              onChange={(e) => set({ promptRetention: e.target.value })}
              className={inputCls}
            >
              <option value="unknown">unknown</option>
              <option value="none">none</option>
              <option value="retained">retained</option>
            </select>
          </label>
          <label className="flex flex-col gap-1 text-xs text-gray-500">
            accepts raw sensitive
            <select
              value={fields.acceptsRawSensitive}
              onChange={(e) => set({ acceptsRawSensitive: e.target.value })}
              className={inputCls}
            >
              <option value="unknown">unknown</option>
              <option value="true">true</option>
              <option value="false">false</option>
            </select>
          </label>
        </div>
        <p className="text-[10px] leading-relaxed text-gray-600">
          RouteForge enforces these against application policy but cannot verify them — they are what
          the operator declares about this endpoint.
        </p>
      </div>
    </>
  );
}

function keyDots(hint: string | null | undefined): string {
  return hint ? `••••${hint}` : "••••";
}

// B68: one line saying where this endpoint's key comes from. Never the key.
function KeyStatus({ model }: { model: OnboardedModel }) {
  const text =
    model.api_key_source === "stored"
      ? `key stored ${keyDots(model.api_key_hint)}`
      : model.api_key_source === "env" || model.api_key_env
        ? `using env ${model.api_key_env}`
        : "no key";
  return <span className="font-mono text-[11px] text-gray-500">{text}</span>;
}

// What the POST/PUT ack tells us: the probe re-ran, and `enabled` is the
// intent-AND-probe result. Both forms report it the same way.
function ProbeResult({ status, error }: { status: string; error: string | null }) {
  return (
    <span className={`text-xs ${status === "healthy" ? "text-cheap" : "text-alert"}`}>
      {status === "healthy"
        ? "probe ok — enabled"
        : status === "unauthorized"
          ? `endpoint rejected the credentials — saved disabled: ${error ?? "unauthorized"}`
          : `probe failed — saved disabled: ${error ?? "unreachable"}`}
    </span>
  );
}

function OnboardForm({ apps, onOnboarded }: { apps: AdminApp[]; onOnboarded: () => void }) {
  const [fields, setFields] = useState<ModelFormFields>(EMPTY_FIELDS);

  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState<{ probe_status: string; probe_error: string | null } | null>(null);
  const [err, setErr] = useState<string | null>(null);

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    setBusy(true);
    setErr(null);
    setResult(null);
    try {
      const r = await onboardApi.create(toBody(fields, true));
      setResult({ probe_status: r.probe_status, probe_error: r.probe_error });
      setFields(EMPTY_FIELDS);
      onOnboarded();
    } catch (e) {
      setErr(e instanceof Error ? e.message : "onboard failed");
    } finally {
      setBusy(false);
    }
  }

  return (
    <Panel title="Onboard a model">
      <form onSubmit={submit} className="flex flex-col gap-3">
        <ModelFields fields={fields} onChange={setFields} apps={apps} />

        <div className="flex items-center gap-3">
          <button
            type="submit"
            disabled={busy}
            className="rounded-md border border-accent bg-accent/20 text-accent px-3 py-1.5 text-sm disabled:opacity-50 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent"
          >
            {busy ? "onboarding…" : "Onboard"}
          </button>
          {result && <ProbeResult status={result.probe_status} error={result.probe_error} />}
          {err && <span className="text-xs text-frontier">{err}</span>}
        </div>
      </form>
    </Panel>
  );
}

function ModelRow({
  model,
  apps,
  onChanged,
  baseline,
}: {
  model: OnboardedModel;
  apps: AdminApp[];
  onChanged: () => void;
  baseline: PricingWarningsResponse["baseline"] | null;
}) {
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const [editing, setEditing] = useState(false);
  const [fields, setFields] = useState<ModelFormFields>(() => fieldsOf(model));
  const [result, setResult] = useState<{ probe_status: string; probe_error: string | null } | null>(null);

  // Re-seed from the server row whenever it changes underneath us — the panel
  // refetches after every mutation — but never while the operator is typing.
  useEffect(() => {
    if (!editing) setFields(fieldsOf(model));
  }, [model, editing]);

  async function toggleEnabled() {
    setBusy(true);
    setErr(null);
    try {
      await onboardApi.update(model.slug, toBody(fieldsOf(model), !model.enabled));
      onChanged();
    } catch (e) {
      setErr(e instanceof Error ? e.message : "update failed");
    } finally {
      setBusy(false);
    }
  }

  // B21: edit an onboarded model in place. Same PUT the toggle uses, with the
  // edited body instead of a flipped `enabled` — enablement stays the Toggle's
  // job, so an edit carries the model's current state through. The PUT re-probes
  // the (possibly new) endpoint for this slug, so the ack's probe outcome is
  // reported and the panel refetch below re-renders the health badge from it.
  async function save(e: React.FormEvent) {
    e.preventDefault();
    setBusy(true);
    setErr(null);
    setResult(null);
    try {
      const r = await onboardApi.update(model.slug, toBody(fields, model.enabled));
      setResult({ probe_status: r.probe_status, probe_error: r.probe_error });
      setEditing(false);
      onChanged();
    } catch (e) {
      // 404/409/422 from the admin clamps (bad tier, non-http endpoint,
      // negative price, unknown application) — say so instead of silently
      // leaving the form as it was.
      setErr(e instanceof Error ? e.message : "save failed");
    } finally {
      setBusy(false);
    }
  }

  function cancel() {
    setEditing(false); // the effect above re-seeds the fields from the row
    setErr(null);
  }

  async function remove() {
    if (!window.confirm(`Remove ${model.display_name} (${model.slug})?`)) return;
    setBusy(true);
    setErr(null);
    try {
      await onboardApi.remove(model.slug);
      onChanged();
    } catch (e) {
      setErr(e instanceof Error ? e.message : "delete failed");
    } finally {
      setBusy(false);
    }
  }

  const appNames =
    model.allowed_app_ids && model.allowed_app_ids.length > 0
      ? model.allowed_app_ids
          .map((id) => apps.find((a) => a.id === id)?.name ?? id)
          .join(", ")
      : "all";

  return (
    <>
      <tr
        className={`border-b border-edge/60 last:border-0 transition-colors ${
          model.enabled ? "" : "bg-ink/40 opacity-60"
        }`}
      >
        <td className="py-2 pr-3 align-top">
          <div className="flex items-center gap-1.5 text-sm text-gray-100">
            {model.display_name}
            {model.role === "guard" && (
              <span
                className="rounded bg-privacy/20 text-privacy px-1.5 py-0.5 text-[10px] font-semibold"
                title={`content-guard classifier (${model.guard_protocol ?? "no protocol"}); never routed for user traffic`}
              >
                guard
              </span>
            )}
          </div>
          <div className="font-mono text-xs text-gray-500">{model.slug}</div>
        </td>
        <td className="py-2 pr-3 align-top">
          <span className="flex items-center gap-1.5">
            <TierDot tier={model.tier} />
            <span className="text-xs text-gray-400">{model.tier}</span>
          </span>
        </td>
        <td className="py-2 pr-3 align-top">
          <div className="flex flex-col gap-0.5">
            <span className="font-mono text-xs text-gray-400 break-all">{model.endpoint}</span>
            <KeyStatus model={model} />
          </div>
        </td>
        <td className="py-2 pr-3 align-top">
          <span className="text-xs text-gray-400">{appNames}</span>
        </td>
        <td className="py-2 pr-3 align-top">
          <Toggle on={model.enabled} onToggle={toggleEnabled} label={`${model.display_name} enabled`} />
        </td>
        <td className="py-2 pr-3 align-top">
          <div className="flex flex-col gap-1">
            <HealthBadge status={model.probe_status} error={model.probe_error} />
            <CircuitBadge circuit={model.circuit} scope={model.circuit_scope} />
            <LivenessBadge liveness={model.liveness} />
            <CacheBadge status={model.cache_reporting} />
          </div>
        </td>
        <td className="py-2 align-top">
          <div className="flex items-center gap-2">
            <button
              type="button"
              onClick={() => (editing ? cancel() : setEditing(true))}
              disabled={busy}
              aria-expanded={editing}
              className="rounded border border-edge text-gray-400 hover:text-accent hover:border-accent px-2 py-1 text-xs disabled:opacity-40 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent"
            >
              {editing ? "close" : "edit"}
            </button>
            <button
              type="button"
              onClick={remove}
              disabled={busy}
              className="rounded border border-edge text-gray-400 hover:text-alert hover:border-alert px-2 py-1 text-xs disabled:opacity-40 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent"
            >
              delete
            </button>
            {!editing && result && <ProbeResult status={result.probe_status} error={result.probe_error} />}
            {!editing && err && <span className="text-xs text-frontier">{err}</span>}
          </div>
        </td>
      </tr>
      {editing && (
        <tr className="border-b border-edge/60 last:border-0">
          <td colSpan={7} className="pb-3">
            <form onSubmit={save} className="flex flex-col gap-3 rounded-md border border-edge bg-ink/40 p-3">
              <ModelFields
                fields={fields}
                onChange={setFields}
                apps={apps}
                lockSlug
                baseline={model.role === "guard" ? null : baseline}
                cachedInputPrice={model.price_cached_input ?? null}
                contextWindowSource={model.context_window_source}
                storedKey={model.api_key_source === "stored" ? { hint: model.api_key_hint ?? null } : null}
              />
              <div className="flex items-center gap-3">
                <button
                  type="submit"
                  disabled={busy}
                  className="rounded-md border border-accent bg-accent/20 text-accent px-3 py-1 text-xs disabled:opacity-50 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent"
                >
                  {busy ? "saving…" : "Save"}
                </button>
                <button
                  type="button"
                  onClick={cancel}
                  disabled={busy}
                  className="text-xs text-gray-500 hover:underline"
                >
                  Cancel
                </button>
                <span className="text-[10px] text-gray-600">
                  saving re-probes the endpoint for this slug; an unreachable model is saved disabled
                </span>
                {err && <span className="text-xs text-frontier">{err}</span>}
              </div>
            </form>
          </td>
        </tr>
      )}
    </>
  );
}

function FleetTable({ models, apps, onChanged, baseline }: { models: OnboardedModel[]; apps: AdminApp[]; onChanged: () => void; baseline: PricingWarningsResponse["baseline"] | null }) {
  return (
    <Panel title="On-prem fleet">
      {models.length === 0 ? (
        <p className="text-sm text-gray-500">No models onboarded — add one above.</p>
      ) : (
        <div className="overflow-x-auto">
          <table className="w-full min-w-[760px] border-collapse text-left">
            <thead>
              <tr className="border-b border-edge text-[10px] uppercase tracking-wide text-gray-500">
                <th scope="col" className="py-2 pr-3 font-display font-semibold">Model</th>
                <th scope="col" className="py-2 pr-3 font-display font-semibold">Tier</th>
                <th scope="col" className="py-2 pr-3 font-display font-semibold">Endpoint</th>
                <th scope="col" className="py-2 pr-3 font-display font-semibold">Apps</th>
                <th scope="col" className="py-2 pr-3 font-display font-semibold">Enabled</th>
                <th scope="col" className="py-2 pr-3 font-display font-semibold">Health</th>
                <th scope="col" className="py-2 font-display font-semibold">&nbsp;</th>
              </tr>
            </thead>
            <tbody>
              {models.map((m) => (
                <ModelRow key={m.slug} model={m} apps={apps} onChanged={onChanged} baseline={baseline} />
              ))}
            </tbody>
          </table>
        </div>
      )}
    </Panel>
  );
}

export function InfrastructurePanel() {
  const [models, setModels] = useState<OnboardedModel[] | null>(null);
  const [apps, setApps] = useState<AdminApp[]>([]);
  const [err, setErr] = useState(false);
  const [baseline, setBaseline] = useState<PricingWarningsResponse["baseline"] | null>(null);

  async function load() {
    // B125: the savings baseline for the price hint; best-effort.
    adminApi.pricingWarnings().then((r) => setBaseline(r.baseline)).catch(() => {});
    try {
      const [rows, appRows] = await Promise.all([onboardApi.list(), adminApi.apps()]);
      setModels(rows);
      setApps(appRows);
      setErr(false);
    } catch {
      setErr(true);
    }
  }

  useEffect(() => {
    load();
  }, []);

  return (
    <div className="flex flex-col gap-4">
      <OnboardForm apps={apps} onOnboarded={load} />
      {err && (
        <Panel title="On-prem fleet">
          <p className="text-sm text-frontier">Could not load the on-prem fleet.</p>
        </Panel>
      )}
      {!err && models === null && (
        <Panel title="On-prem fleet">
          <p className="text-sm text-gray-500">Loading…</p>
        </Panel>
      )}
      {!err && models !== null && <FleetTable models={models} apps={apps} onChanged={load} baseline={baseline} />}
    </div>
  );
}
