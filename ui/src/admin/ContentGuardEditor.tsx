// Per-app content guard editor (spec 5.1 / 5.12): the "Content guard" group in
// the Protection step of AppSettings. A pure form over `AdminPolicy.content_guard`;
// the field names mirror the backend schema (app/policy/guard/config.py), and
// the SERVER is the authority on every rule: the limits below are echoed so an
// operator sees them while typing, and a 422 from the save is shown inline.
import { useEffect, useId, useState } from "react";
import type { KeyboardEvent } from "react";
import { adminApi, onboardApi } from "../api";
import type {
  ContentGuardCfg, GuardCategoryAction, GuardMode, GuardPresets, GuardRuleCfg, OnboardedModel,
} from "../api";

// Mirrors app/policy/guard/config.py.
export const MAX_RULES = 50;
export const MAX_RULE_VALUE = 200;
export const MAX_POLICY = 4000;
export const MAX_JUDGE_CATEGORIES = 32;
export const MAX_BLOCK_CATEGORIES = 64;
export const MAX_CATEGORY_ACTIONS = 64;
export const CATEGORY_ACTIONS: GuardCategoryAction[] = ["monitor", "enforce"];
const MODE_RANK: Record<GuardMode, number> = { off: 0, monitor: 1, enforce: 2 };

/** Stricter of two actions (enforce beats monitor). */
function stricter(a: GuardCategoryAction, b: GuardCategoryAction): GuardCategoryAction {
  return MODE_RANK[a] >= MODE_RANK[b] ? a : b;
}

/** The per-category rows as the map the server takes. Names are trimmed and
 *  blank rows skipped; `duplicates` lists every trimmed name that appears in
 *  more than one row -- the form must not save then (it would silently drop a
 *  row). Category codes are case-sensitive (`S1`), as on the server. */
export function categoryRowsToMap(rows: [string, GuardCategoryAction][]): {
  map: Record<string, GuardCategoryAction>; duplicates: string[];
} {
  const map: Record<string, GuardCategoryAction> = {};
  const dups = new Set<string>();
  for (const [raw, action] of rows) {
    const c = raw.trim();
    if (!c) continue;
    if (c in map) { dups.add(c); map[c] = stricter(map[c], action); }
    else map[c] = action;
  }
  return { map, duplicates: Array.from(dups) };
}

/** True when `m` sits below the deployment ceiling (the server refuses it). */
export function belowCeiling(m: GuardMode | undefined, ceiling: GuardMode | undefined): boolean {
  return !!m && !!ceiling && MODE_RANK[m] < MODE_RANK[ceiling];
}
const SLUG = /^[a-z0-9_-]{1,64}$/;

export const GUARD_MODES: GuardMode[] = ["off", "monitor", "enforce"];

// 422 reasons a policy write can answer with for this field (spec 5.12).
const GUARD_ERROR = /CONTENT_GUARD_|unknown_classifier_model|classifier_not_guard_role|unknown_judge_model|judge_not_chat_role|judge_not_allowed_for_app/;

/** True when a save error message is about the content guard. */
export function isGuardError(msg: string | null | undefined): boolean {
  return !!msg && GUARD_ERROR.test(msg);
}

/** What a save sends: blank scaffolding dropped, empty layers omitted. `null`
 *  stays null (inherit; goes in `reset`). Never throws on a partial form. */
export function normalizeGuard(g: ContentGuardCfg | null | undefined): ContentGuardCfg | null {
  if (!g) return null;
  const out: ContentGuardCfg = {};
  if (g.preset) out.preset = g.preset;
  if (g.mode) out.mode = g.mode;
  // Trimmed; any remaining collision resolves to the stricter action.
  const { map } = categoryRowsToMap(Object.entries(g.category_actions ?? {}));
  if (Object.keys(map).length) out.category_actions = map;
  if (g.scan) out.scan = g.scan;
  if (g.on_oversize) out.on_oversize = g.on_oversize;
  if (g.check_output) out.check_output = true;
  const rules = (g.deterministic?.rules ?? [])
    .map((r) => ({ ...r, id: r.id.trim(), value: r.value, category: r.category.trim() }))
    .filter((r) => r.id || r.value.trim() || r.category);
  if (rules.length) out.deterministic = { rules };
  if (g.classifier && g.classifier.model.trim()) {
    const c: NonNullable<ContentGuardCfg["classifier"]> = { model: g.classifier.model.trim() };
    if (g.classifier.block_categories?.length) c.block_categories = g.classifier.block_categories;
    if (g.classifier.min_score !== undefined && !Number.isNaN(g.classifier.min_score)) c.min_score = g.classifier.min_score;
    out.classifier = c;
  }
  if (g.judge && g.judge.model.trim()) {
    const j: NonNullable<ContentGuardCfg["judge"]> = { model: g.judge.model.trim(), policy: g.judge.policy };
    if (g.judge.categories?.length) j.categories = g.judge.categories;
    out.judge = j;
  }
  return out;
}

/** Layers the form currently configures (for the "needs a layer" hint). */
export function guardLayerCount(g: ContentGuardCfg | null | undefined): number {
  const n = normalizeGuard(g);
  return n ? Number(!!n.deterministic) + Number(!!n.classifier) + Number(!!n.judge) : 0;
}

/** Client echo of the rule checks the server makes (slug, length, duplicates). */
export function ruleError(r: GuardRuleCfg, all: GuardRuleCfg[]): string | null {
  if (!r.id && !r.value && !r.category) return null;
  if (!SLUG.test(r.id)) return "id: a-z 0-9 _ - (max 64)";
  if (all.filter((x) => x.id === r.id).length > 1) return "duplicate id";
  if (!r.value.trim()) return "value is required";
  if (r.value.length > MAX_RULE_VALUE) return `value too long (>${MAX_RULE_VALUE})`;
  if (!SLUG.test(r.category)) return "category: a-z 0-9 _ - (max 64)";
  return null;
}

const inputCls =
  "rounded bg-ink border border-edge px-2 py-1 text-xs font-mono text-gray-100 " +
  "focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent";
const selectCls =
  "cursor-pointer rounded bg-ink border border-edge px-2 py-1 text-xs text-gray-100 " +
  "focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent";
const linkBtnCls =
  "cursor-pointer text-xs text-accent hover:underline disabled:opacity-40 disabled:no-underline " +
  "disabled:cursor-not-allowed focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent rounded";
const labelCls = "text-xs text-gray-500 w-28 shrink-0";
const hintCls = "text-[10px] text-gray-600";

function ChipInput({ label, values, max, onChange, validate, placeholder }: {
  label: string;
  values: string[];
  max: number;
  onChange: (v: string[]) => void;
  validate?: (v: string) => string | null;
  placeholder?: string;
}) {
  const [draft, setDraft] = useState("");
  const [err, setErr] = useState<string | null>(null);
  function commit() {
    const v = draft.trim();
    if (!v) return;
    const bad = validate?.(v) ?? (values.includes(v) ? "already added" : values.length >= max ? `at most ${max}` : null);
    if (bad) { setErr(bad); return; }
    setErr(null);
    setDraft("");
    onChange([...values, v]);
  }
  function onKey(e: KeyboardEvent<HTMLInputElement>) {
    if (e.key === "Enter" || e.key === ",") { e.preventDefault(); commit(); }
    else if (e.key === "Backspace" && !draft && values.length) onChange(values.slice(0, -1));
  }
  return (
    <div className="flex min-w-48 flex-1 flex-col gap-1">
      <div className="flex flex-wrap items-center gap-1">
        {values.map((v) => (
          <span key={v} className="inline-flex items-center gap-1 rounded border border-accent bg-accent/10 px-2 py-0.5 text-xs text-accent">
            {v}
            <button type="button" aria-label={`remove ${v} from ${label}`}
              onClick={() => onChange(values.filter((x) => x !== v))}
              className="cursor-pointer text-accent/70 hover:text-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent rounded">
              ×
            </button>
          </span>
        ))}
        <input value={draft} aria-label={label} placeholder={placeholder ?? "add, then Enter"}
          onChange={(e) => { setDraft(e.target.value); setErr(null); }}
          onKeyDown={onKey} onBlur={commit}
          className={`${inputCls} w-40`} />
      </div>
      {err && <span className="text-[10px] text-frontier">{err}</span>}
    </div>
  );
}

function Line({ label, hint, children, align = "center" }: {
  label: string; hint?: string; children: React.ReactNode; align?: "center" | "start";
}) {
  return (
    <div className={`flex flex-wrap gap-2 ${align === "start" ? "items-start" : "items-center"}`}>
      <span className={`${labelCls} ${align === "start" ? "pt-1" : ""}`}>{label}</span>
      {children}
      {hint && <span className={hintCls}>{hint}</span>}
    </div>
  );
}

export function ContentGuardEditor({ value, onChange, serverError, effectiveMode, effectiveLayers,
  effectivePreset, effectiveSource, required, onInvalid }: {
  value: ContentGuardCfg | null;
  onChange: (v: ContentGuardCfg | null) => void;
  serverError: string | null;
  // The server's compiled answer for the SAVED policy (`app.effective`).
  effectiveMode?: GuardMode;
  effectiveLayers?: string[];
  effectivePreset?: string | null;
  effectiveSource?: string;
  // B131: the deployment ceiling -- a locked minimum for mode and actions.
  required?: GuardMode;
  // Called with a reason while the form cannot be saved (duplicate
  // category rows), and with null once it can.
  onInvalid?: (reason: string | null) => void;
}) {
  const uid = useId();
  const [presets, setPresets] = useState<GuardPresets | null>(null);
  useEffect(() => {
    let cancelled = false;
    adminApi.guardPresets()
      .then((p) => !cancelled && setPresets(p))
      .catch(() => { /* older server: no presets, no ceiling shown */ });
    return () => { cancelled = true; };
  }, []);
  const ceiling: GuardMode = required ?? presets?.required ?? "off";
  const [models, setModels] = useState<OnboardedModel[] | null>(null);
  const [modelsErr, setModelsErr] = useState(false);
  useEffect(() => {
    let cancelled = false;
    onboardApi.list()
      .then((m) => !cancelled && setModels(m))
      .catch(() => !cancelled && setModelsErr(true));
    return () => { cancelled = true; };
  }, []);

  const guardModels = (models ?? []).filter((m) => m.role === "guard");
  const chatModels = (models ?? []).filter((m) => (m.role ?? "chat") === "chat");

  const g = value;
  const rules = g?.deterministic?.rules ?? [];
  const set = (patch: Partial<ContentGuardCfg>) => g && onChange({ ...g, ...patch });
  const setRules = (next: GuardRuleCfg[]) => set({ deterministic: { rules: next } });
  const layerCount = guardLayerCount(g);
  const classifier = g?.classifier ?? null;
  const judge = g?.judge ?? null;
  const policyLen = judge?.policy.length ?? 0;

  // The rows are an ordered array in local state, never re-keyed per
  // keystroke: two rows naming one category must stay two rows (shown as a
  // duplicate, save blocked), not silently collapse to whichever came last.
  const [actionRows, setActionRows] = useState<[string, GuardCategoryAction][]>(
    () => Object.entries(g?.category_actions ?? {}) as [string, GuardCategoryAction][]);
  const savedKey = JSON.stringify(g?.category_actions ?? {});
  useEffect(() => {
    // An outside change (reset, preset switch, reload): adopt it unless it is
    // just the echo of our own rows.
    if (JSON.stringify(categoryRowsToMap(actionRows).map) !== savedKey)
      setActionRows(Object.entries(JSON.parse(savedKey)) as [string, GuardCategoryAction][]);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [savedKey]);
  const { duplicates } = categoryRowsToMap(actionRows);
  useEffect(() => {
    onInvalid?.(duplicates.length ? `duplicate category: ${duplicates.join(", ")}` : null);
  }, [duplicates.join("\u0000"), onInvalid]);  // eslint-disable-line react-hooks/exhaustive-deps
  const setActions = (next: [string, GuardCategoryAction][]) => {
    setActionRows(next);
    const { map, duplicates: d } = categoryRowsToMap(next);
    if (d.length) return;                 // keep the last valid map; save is blocked
    set({ category_actions: Object.keys(map).length ? map : undefined });
  };
  const knownCategories = Array.from(new Set([
    ...rules.map((r) => r.category).filter(Boolean),
    ...(classifier?.block_categories ?? []),
    ...(judge?.categories ?? []),
  ]));

  function onMode(v: string) {
    if (v === "") onChange(null); // inherit: goes in `reset`
    else if (v === "__preset__") {
      const rest = { ...(g ?? {}) };
      delete rest.mode;                // take the preset's mode
      onChange(rest);
    } else onChange({ ...(g ?? {}), mode: v as GuardMode });
  }

  function onPreset(v: string) {
    if (v) { onChange({ ...(g ?? {}), preset: v }); return; }
    const rest = { ...(g ?? {}) };
    delete rest.preset;
    onChange(rest.mode ? rest : null);  // no preset and no mode: nothing to keep
  }

  return (
    <div className="flex flex-col gap-3" data-testid="content-guard-editor">
      {ceiling !== "off" && (
        <p className="text-[10px] text-mid" data-testid="content-guard-ceiling">
          Deployment minimum: <span className="font-mono">{ceiling}</span> (serving.yaml
          policy.content_guard_required). Modes and category actions below it are locked;
          {presets?.default_preset
            ? <> an app with no guard runs preset <span className="font-mono">{presets.default_preset}</span>.</>
            : <> an app with no guard is refused.</>}
        </p>
      )}
      {(presets?.presets.length ?? 0) > 0 && (
        <Line label="preset" hint="a shared deployment config; settings below override its keys whole">
          <select aria-label="content guard preset" value={g?.preset ?? ""}
            onChange={(e) => onPreset(e.target.value)} className={selectCls}>
            <option value="">(none)</option>
            {g?.preset && !presets?.presets.some((p) => p.name === g.preset) && (
              <option value={g.preset}>{g.preset} (not defined)</option>
            )}
            {presets?.presets.map((p) => (
              <option key={p.name} value={p.name}>
                {p.name} — {p.mode}{p.layers.length ? ` · ${p.layers.join(", ")}` : ""}
              </option>
            ))}
          </select>
        </Line>
      )}
      <Line label="mode" hint="an input-side request blocker; unset = off for this app">
        <select id={`${uid}-mode`} aria-label="content guard mode"
          value={g ? (g.mode ?? "__preset__") : ""}
          onChange={(e) => onMode(e.target.value)} className={selectCls}>
          <option value="">
            {ceiling === "off" ? "(inherit — no guard)"
              : `(inherit — ${presets?.default_preset ? `preset ${presets.default_preset}` : "refused"})`}
          </option>
          {g?.preset && <option value="__preset__">(from preset)</option>}
          {GUARD_MODES.map((m) => (
            <option key={m} value={m} disabled={belowCeiling(m, ceiling)}>
              {m}{belowCeiling(m, ceiling) ? " (below deployment minimum)" : ""}
            </option>
          ))}
        </select>
        {effectiveMode && (
          <span className={hintCls}>
            saved: <span className="text-gray-400">{effectiveMode}</span>
            {effectiveLayers && effectiveLayers.length > 0 && <> · layers {effectiveLayers.join(", ")}</>}
            {effectivePreset && <> · preset {effectivePreset}</>}
            {effectiveSource && <> · from {effectiveSource}</>}
          </span>
        )}
      </Line>

      {g && (
        <>
          {g.mode && g.mode !== "off" && !g.preset && layerCount === 0 && (
            <p className="text-[10px] text-mid">
              {g.mode} needs at least one layer below (rules, a classifier or a judge); the save is refused otherwise.
            </p>
          )}
          <Line label="scan" hint="all = whole conversation (safe default); new_turn = messages after the last assistant turn only, trusting client-supplied history (a fabricated assistant turn can push text out of scope; rules still scan everything) - use only for trusted callers">
            <select aria-label="content guard scan" value={g.scan ?? "all"}
              onChange={(e) => set({ scan: e.target.value as "all" | "new_turn" })} className={selectCls}>
              <option value="all">all</option>
              <option value="new_turn">new_turn</option>
            </select>
          </Line>
          <Line label="on oversize" hint="text too large for a model layer to scan">
            <select aria-label="content guard on oversize" value={g.on_oversize ?? "block"}
              onChange={(e) => set({ on_oversize: e.target.value as "block" | "allow" })} className={selectCls}>
              <option value="block">block</option>
              <option value="allow">allow</option>
            </select>
          </Line>

          <Line label="answer" hint="prompt-only classifiers (NemoGuard jailbreak detect, sequence classifiers) are skipped on output; streaming becomes verified-then-stream; the semantic cache is bypassed for this app">
            <label className="flex cursor-pointer items-center gap-2 text-xs text-gray-300">
              <input type="checkbox" aria-label="content guard check output" checked={!!g.check_output}
                onChange={(e) => set({ check_output: e.target.checked ? true : undefined })} />
              Also check the model's answer
            </label>
          </Line>

          {/* --- deterministic rules -------------------------------------- */}
          <Line label="rules" align="start"
            hint={`${rules.length}/${MAX_RULES} · value max ${MAX_RULE_VALUE} chars · keyword = case-insensitive substring`}>
            <div className="flex min-w-64 flex-1 flex-col gap-1.5">
              {rules.length > 0 && (
                <div className="grid grid-cols-[1fr_6rem_2fr_1fr_auto] gap-1.5 text-[10px] uppercase tracking-wide text-gray-600">
                  <span>id</span><span>kind</span><span>value</span><span>category</span><span />
                </div>
              )}
              {rules.map((r, i) => {
                const err = ruleError(r, rules);
                const upd = (patch: Partial<GuardRuleCfg>) =>
                  setRules(rules.map((x, idx) => (idx === i ? { ...x, ...patch } : x)));
                return (
                  <div key={i} className="flex flex-col gap-0.5">
                    <div className="grid grid-cols-[1fr_6rem_2fr_1fr_auto] items-center gap-1.5">
                      <input aria-label={`rule ${i + 1} id`} value={r.id} onChange={(e) => upd({ id: e.target.value })}
                        placeholder="no-merger" className={`${inputCls} min-w-0 ${err ? "border-frontier" : ""}`} />
                      <select aria-label={`rule ${i + 1} kind`} value={r.kind}
                        onChange={(e) => upd({ kind: e.target.value as GuardRuleCfg["kind"] })} className={selectCls}>
                        <option value="keyword">keyword</option>
                        <option value="regex">regex</option>
                      </select>
                      <input aria-label={`rule ${i + 1} value`} value={r.value} maxLength={MAX_RULE_VALUE}
                        onChange={(e) => upd({ value: e.target.value })}
                        placeholder={r.kind === "regex" ? "(?i)ignore (all )?previous" : "project falcon"}
                        className={`${inputCls} min-w-0`} />
                      <input aria-label={`rule ${i + 1} category`} value={r.category}
                        onChange={(e) => upd({ category: e.target.value })}
                        placeholder="confidential_topic" className={`${inputCls} min-w-0`} />
                      <button type="button" aria-label={`Delete rule ${i + 1}`}
                        onClick={() => setRules(rules.filter((_, idx) => idx !== i))}
                        className="cursor-pointer rounded text-xs text-frontier hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent">
                        delete
                      </button>
                    </div>
                    {err && <span className="text-[10px] text-frontier">{err}</span>}
                  </div>
                );
              })}
              <button type="button" disabled={rules.length >= MAX_RULES}
                onClick={() => setRules([...rules, { id: "", kind: "keyword", value: "", category: "" }])}
                className={`${linkBtnCls} self-start`}>
                + add rule
              </button>
              <span className={hintCls}>
                A regex is compiled and screened for catastrophic backtracking by the server on save; an invalid or slow one is refused.
              </span>
            </div>
          </Line>

          {/* --- classifier ------------------------------------------------ */}
          <Line label="classifier" hint={modelsErr ? "could not load models" : "guard-role models only (Infrastructure → Onboard)"}>
            <select aria-label="content guard classifier model" value={classifier?.model ?? ""}
              onChange={(e) => set({
                classifier: e.target.value ? { ...(classifier ?? {}), model: e.target.value } : null,
              })} className={selectCls}>
              <option value="">(none)</option>
              {classifier?.model && !guardModels.some((m) => m.slug === classifier.model) && (
                <option value={classifier.model}>{classifier.model} (not a guard model)</option>
              )}
              {guardModels.map((m) => (
                <option key={m.slug} value={m.slug}>
                  {m.display_name} ({m.slug}){m.enabled ? "" : " — disabled"}
                </option>
              ))}
            </select>
          </Line>
          {classifier && (
            <>
              <Line label="block categories" align="start"
                hint={`${classifier.block_categories?.length ?? 0}/${MAX_BLOCK_CATEGORIES} · empty = any unsafe verdict blocks`}>
                <ChipInput label="classifier block categories" values={classifier.block_categories ?? []}
                  max={MAX_BLOCK_CATEGORIES} placeholder="e.g. S1, then Enter"
                  validate={(v) => (v.length > 64 ? "max 64 chars" : (classifier.block_categories ?? []).includes(v) ? "already added" : null)}
                  onChange={(v) => set({ classifier: { ...classifier, block_categories: v } })} />
              </Line>
              <Line label="min score" hint="0–1; only for protocols that return a score (default 0.5)">
                <input type="number" aria-label="classifier min score" min={0} max={1} step="0.05"
                  value={classifier.min_score ?? ""} placeholder="0.5"
                  onChange={(e) => set({
                    classifier: { ...classifier, min_score: e.target.value === "" ? undefined : Number(e.target.value) },
                  })} className={`${inputCls} w-20`} />
              </Line>
            </>
          )}

          {/* --- judge ----------------------------------------------------- */}
          <Line label="judge" hint={modelsErr ? "could not load models" : "a chat model allowed for this app; calls cost money"}>
            <input list={`${uid}-chat-models`} aria-label="content guard judge model"
              value={judge?.model ?? ""} placeholder="(none) — pick or type a slug"
              onChange={(e) => set({
                judge: e.target.value ? { policy: "", ...(judge ?? {}), model: e.target.value } : null,
              })} className={`${inputCls} min-w-56`} />
            <datalist id={`${uid}-chat-models`}>
              {chatModels.map((m) => <option key={m.slug} value={m.slug}>{m.display_name}</option>)}
            </datalist>
          </Line>
          {judge && (
            <>
              <Line label="policy" align="start" hint="">
                <div className="flex min-w-64 flex-1 flex-col gap-0.5">
                  <textarea aria-label="judge policy" rows={4} maxLength={MAX_POLICY} value={judge.policy}
                    onChange={(e) => set({ judge: { ...judge, policy: e.target.value } })}
                    placeholder="Plain-English description of what this app must refuse."
                    className={`${inputCls} font-sans`} />
                  <span className={`${hintCls} ${policyLen > MAX_POLICY * 0.9 ? "text-mid" : ""}`}>
                    {policyLen}/{MAX_POLICY}
                  </span>
                </div>
              </Line>
              <Line label="categories" align="start"
                hint={`${judge.categories?.length ?? 0}/${MAX_JUDGE_CATEGORIES} · optional allowlist of slugs`}>
                <ChipInput label="judge categories" values={judge.categories ?? []} max={MAX_JUDGE_CATEGORIES}
                  placeholder="e.g. legal_advice, then Enter"
                  validate={(v) => (!SLUG.test(v) ? "a-z 0-9 _ - (max 64)" : (judge.categories ?? []).includes(v) ? "already added" : null)}
                  onChange={(v) => set({ judge: { ...judge, categories: v } })} />
              </Line>
            </>
          )}
        </>
      )}

      {g && (
        <Line label="category actions" align="start"
          hint={`${actionRows.length}/${MAX_CATEGORY_ACTIONS} · a category not listed uses the mode · errors refuse the request when any category enforces`}>
          <div className="flex min-w-64 flex-1 flex-col gap-1.5" data-testid="content-guard-category-actions">
            {actionRows.map(([cat, act], i) => {
              const upd = (c: string, a: GuardCategoryAction) =>
                setActions(actionRows.map((x, idx): [string, GuardCategoryAction] => (idx === i ? [c, a] : x)));
              const dup = duplicates.includes(cat.trim());
              return (
                <div key={i} className="grid grid-cols-[2fr_8rem_auto] items-center gap-1.5">
                  <input list={`${uid}-cats`} aria-label={`category action ${i + 1} category`} value={cat}
                    maxLength={64} onChange={(e) => upd(e.target.value, act)}
                    aria-invalid={dup}
                    placeholder="violence" className={`${inputCls} min-w-0 ${dup ? "border-frontier" : ""}`} />
                  <select aria-label={`category action ${i + 1} action`} value={act}
                    onChange={(e) => upd(cat, e.target.value as GuardCategoryAction)} className={selectCls}>
                    {CATEGORY_ACTIONS.map((a) => (
                      <option key={a} value={a} disabled={belowCeiling(a, ceiling)}>
                        {a}{belowCeiling(a, ceiling) ? " (locked)" : ""}
                      </option>
                    ))}
                  </select>
                  <button type="button" aria-label={`Delete category action ${i + 1}`}
                    onClick={() => setActions(actionRows.filter((_, idx) => idx !== i))}
                    className="cursor-pointer rounded text-xs text-frontier hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent">
                    delete
                  </button>
                </div>
              );
            })}
            {duplicates.length > 0 && (
              <span role="alert" className="text-[10px] text-frontier" data-testid="content-guard-duplicate-category">
                duplicate category: {duplicates.join(", ")} — each category may appear once; save is blocked
              </span>
            )}
            <datalist id={`${uid}-cats`}>
              {knownCategories.map((c) => <option key={c} value={c} />)}
            </datalist>
            <button type="button" disabled={actionRows.length >= MAX_CATEGORY_ACTIONS || actionRows.some(([c]) => !c.trim())}
              onClick={() => setActions([...actionRows, ["", belowCeiling("monitor", ceiling) ? "enforce" : "monitor"]])}
              className={`${linkBtnCls} self-start`}>
              + add category action
            </button>
          </div>
        </Line>
      )}

      {/* Server 422 for this field, shown where it can be acted on. */}
      {isGuardError(serverError) && (
        <p role="alert" className="text-xs text-frontier" data-testid="content-guard-error">{serverError}</p>
      )}
    </div>
  );
}
