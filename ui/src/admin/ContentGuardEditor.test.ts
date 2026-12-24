import { describe, expect, it } from "vitest";
import type { ContentGuardCfg, GuardRuleCfg } from "../api";
import { guardLayerCount, isGuardError, normalizeGuard, ruleError } from "./ContentGuardEditor";

const rule = (over: Partial<GuardRuleCfg> = {}): GuardRuleCfg => ({
  id: "r1",
  kind: "keyword",
  value: "secret",
  category: "leak",
  ...over,
});

describe("normalizeGuard", () => {
  it("null/undefined stay null (inherit)", () => {
    expect(normalizeGuard(null)).toBeNull();
    expect(normalizeGuard(undefined)).toBeNull();
  });

  it("a bare mode keeps only the mode", () => {
    expect(normalizeGuard({ mode: "monitor" })).toEqual({ mode: "monitor" });
  });

  it("keeps scan, on_oversize and check_output only when set", () => {
    const g: ContentGuardCfg = { mode: "enforce", scan: "new_turn", on_oversize: "allow", check_output: true };
    expect(normalizeGuard(g)).toEqual(g);
    expect(normalizeGuard({ mode: "enforce", check_output: false })).toEqual({ mode: "enforce" });
  });

  it("trims rule id/category and drops fully blank scaffold rows", () => {
    const out = normalizeGuard({
      mode: "enforce",
      deterministic: { rules: [rule({ id: " r1 ", category: " leak " }), rule({ id: " ", value: "  ", category: "" })] },
    });
    expect(out?.deterministic?.rules).toEqual([rule()]);
  });

  it("omits deterministic when every rule is blank, or rules are missing", () => {
    expect(normalizeGuard({ mode: "enforce", deterministic: { rules: [rule({ id: "", value: "", category: "" })] } })).toEqual({ mode: "enforce" });
    expect(normalizeGuard({ mode: "enforce", deterministic: null })).toEqual({ mode: "enforce" });
  });

  it("keeps a rule that has only a value", () => {
    const out = normalizeGuard({ mode: "enforce", deterministic: { rules: [rule({ id: "", value: "x", category: "" })] } });
    expect(out?.deterministic?.rules).toHaveLength(1);
  });

  it("classifier: dropped when model is blank, trimmed otherwise", () => {
    expect(normalizeGuard({ mode: "enforce", classifier: { model: "  " } })).toEqual({ mode: "enforce" });
    expect(normalizeGuard({ mode: "enforce", classifier: { model: " guard-1 ", block_categories: [], min_score: 0.7 } })).toEqual({
      mode: "enforce",
      classifier: { model: "guard-1", min_score: 0.7 },
    });
  });

  it("classifier: keeps block_categories, min_score 0, drops NaN min_score", () => {
    const out = normalizeGuard({ mode: "enforce", classifier: { model: "g", block_categories: ["violence"], min_score: 0 } });
    expect(out?.classifier).toEqual({ model: "g", block_categories: ["violence"], min_score: 0 });
    const nan = normalizeGuard({ mode: "enforce", classifier: { model: "g", min_score: Number.NaN } });
    expect(nan?.classifier).toEqual({ model: "g" });
  });

  it("judge: dropped when model is blank, trimmed otherwise, empty categories omitted", () => {
    expect(normalizeGuard({ mode: "enforce", judge: { model: "", policy: "p" } })).toEqual({ mode: "enforce" });
    expect(normalizeGuard({ mode: "enforce", judge: { model: " j ", policy: "p", categories: [] } })).toEqual({
      mode: "enforce",
      judge: { model: "j", policy: "p" },
    });
    expect(normalizeGuard({ mode: "enforce", judge: { model: "j", policy: "p", categories: ["a"] } })?.judge?.categories).toEqual(["a"]);
  });

  it("does not throw on a partial form", () => {
    expect(() => normalizeGuard({ mode: "off", deterministic: {} as { rules: GuardRuleCfg[] } })).not.toThrow();
  });
});

describe("guardLayerCount", () => {
  it("is 0 for null and for no layers", () => {
    expect(guardLayerCount(null)).toBe(0);
    expect(guardLayerCount({ mode: "enforce" })).toBe(0);
  });

  it("counts only layers that survive normalization", () => {
    expect(
      guardLayerCount({
        mode: "enforce",
        deterministic: { rules: [rule()] },
        classifier: { model: "" },
        judge: { model: "j", policy: "p" },
      }),
    ).toBe(2);
  });
});

describe("isGuardError", () => {
  it("matches content-guard 422 reasons", () => {
    expect(isGuardError("CONTENT_GUARD_RULE_INVALID: bad")).toBe(true);
    expect(isGuardError("unknown_classifier_model foo")).toBe(true);
    expect(isGuardError("judge_not_allowed_for_app")).toBe(true);
  });
  it("rejects other and empty messages", () => {
    expect(isGuardError("budget too low")).toBe(false);
    expect(isGuardError("")).toBe(false);
    expect(isGuardError(null)).toBe(false);
    expect(isGuardError(undefined)).toBe(false);
  });
});

describe("ruleError", () => {
  it("a fully blank row is not an error", () => {
    expect(ruleError(rule({ id: "", value: "", category: "" }), [])).toBeNull();
  });
  it("valid rule passes", () => {
    const r = rule();
    expect(ruleError(r, [r])).toBeNull();
  });
  it("flags bad id, duplicate id, missing/long value, bad category", () => {
    expect(ruleError(rule({ id: "Bad ID" }), [])).toMatch(/^id:/);
    const a = rule(), b = rule();
    expect(ruleError(a, [a, b])).toBe("duplicate id");
    expect(ruleError(rule({ value: "  " }), [])).toBe("value is required");
    expect(ruleError(rule({ value: "x".repeat(201) }), [])).toMatch(/too long/);
    expect(ruleError(rule({ value: "x".repeat(200) }), [])).toBeNull();
    expect(ruleError(rule({ category: "Bad Cat" }), [])).toMatch(/^category:/);
  });
});
