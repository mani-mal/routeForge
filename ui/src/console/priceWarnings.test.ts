import { describe, expect, it } from "vitest";
import { priceHint, whyNegativeNote } from "./priceWarnings";

const BASE = { model: "bf", input: 3, output: 15, cached_input: 0.3 };
const W = (model: string) => ({ model, kind: "price_above_baseline" as const, fields: ["input"], message: "m" });

describe("whyNegativeNote", () => {
  it("is null unless Saved is negative and there are warnings", () => {
    expect(whyNegativeNote(5, [W("a")])).toBeNull();
    expect(whyNegativeNote(0, [W("a")])).toBeNull();
    expect(whyNegativeNote(-5, [])).toBeNull();
  });
  it("does not say 'priced above' when every warning is a missing cached price", () => {
    const note = whyNegativeNote(-5, [{ ...W("glm"), kind: "no_cached_price" as const }]);
    expect(note).not.toContain("priced above");
    expect(note).toContain("no cached-input price");
    expect(note).toContain("glm");
  });
  it("names the models once each", () => {
    expect(whyNegativeNote(-5, [W("glm"), { ...W("glm"), kind: "no_cached_price" as const }])).toBe(
      "Why negative? glm is priced above the baseline — see warnings",
    );
    expect(whyNegativeNote(-5, [W("a"), W("b"), W("c")])).toContain("a, b +1 are");
  });
});

describe("priceHint", () => {
  it("is null without a baseline or when nothing is off", () => {
    expect(priceHint(null, { input: 10, output: 10, cachedInput: null })).toBeNull();
    expect(priceHint(BASE, { input: 1, output: 1, cachedInput: 1 })).toBeNull();
  });
  it("flags input above baseline", () => {
    expect(priceHint(BASE, { input: 10, output: 1, cachedInput: 1 })).toContain("input $10/M is above");
  });
  it("flags output above baseline", () => {
    expect(priceHint(BASE, { input: 1, output: 20, cachedInput: 1 })).toContain("output $20/M is above");
  });
  it("flags a missing cached price only when the baseline has one", () => {
    expect(priceHint(BASE, { input: 1, output: 1, cachedInput: null })).toContain("no cached-input price");
    expect(priceHint({ ...BASE, cached_input: null }, { input: 1, output: 1, cachedInput: null })).toBeNull();
  });
  it("ignores a blank (NaN) field", () => {
    expect(priceHint(BASE, { input: NaN, output: NaN, cachedInput: 1 })).toBeNull();
  });
});
