import { describe, expect, it } from "vitest";
import { clampedOffset, guardLines, reasonLabel } from "./RejectionsPanel";

describe("reasonLabel", () => {
  it("maps known reasons", () => {
    expect(reasonLabel("budget")).toBe("Daily budget exhausted");
    expect(reasonLabel("content_blocked")).toBe("Blocked by content guard");
    expect(reasonLabel("no_eligible")).toBe("No eligible model");
    expect(reasonLabel("rate_limited")).toBe("Rate limited (rpm / tpm / in flight)");
    expect(reasonLabel("credential_cap")).toBe("Token spend cap reached");
    expect(reasonLabel("at_capacity")).toBe("Endpoints at capacity");
  });
  it("null and 'unknown' read 'Not recorded'", () => {
    expect(reasonLabel(null)).toBe("Not recorded");
    expect(reasonLabel("unknown")).toBe("Not recorded");
  });
  it("an unrecognised reason is shown as-is", () => {
    expect(reasonLabel("some_new_reason")).toBe("some_new_reason");
  });
  it("an empty string is not mapped and is returned as-is (pins current behaviour)", () => {
    expect(reasonLabel("")).toBe("");
  });
});

describe("clampedOffset", () => {
  it("no jump when the page has rows", () => {
    expect(clampedOffset(250, 100, 100, 100)).toBeNull();
  });
  it("no jump on the first page, even if empty", () => {
    expect(clampedOffset(0, 0, 0, 100)).toBeNull();
    expect(clampedOffset(5, 0, 0, 100)).toBeNull();
  });
  it("no jump when there are no rows at all", () => {
    expect(clampedOffset(0, 0, 200, 100)).toBeNull();
  });
  it("jumps to the last page that still has rows", () => {
    expect(clampedOffset(250, 0, 500, 100)).toBe(200);
    expect(clampedOffset(101, 0, 300, 100)).toBe(100);
  });
  it("an exact multiple of the page size lands on the previous page", () => {
    expect(clampedOffset(200, 0, 400, 100)).toBe(100);
    expect(clampedOffset(100, 0, 200, 100)).toBe(0);
  });
});

describe("guardLines (B152)", () => {
  it("one line per layer: layer, model, categories, rule ids, error", () => {
    expect(
      guardLines({
        step: "content_guard",
        verdict: "block",
        layers: [
          { layer: "deterministic", model: null, outcome: "block", categories: ["confidential_topic"], rule_ids: ["no-falcon"], error: null },
          { layer: "classifier", model: "cs-1", outcome: "block", categories: ["S1"], rule_ids: [], error: null },
          { layer: "classifier", model: "cs-1", outcome: "error", categories: [], rule_ids: [], error: "timeout" },
        ],
      }),
    ).toEqual([
      "deterministic · confidential_topic · rule no-falcon",
      "classifier cs-1 · S1",
      "classifier cs-1 · error timeout",
    ]);
  });
  it("shows a sequence classifier's generic labels readably, only for the classifier layer", () => {
    const base = { model: "pg2", outcome: "block" as const, rule_ids: [], error: null };
    expect(
      guardLines({
        step: "content_guard",
        verdict: "block",
        layers: [
          { ...base, layer: "classifier", categories: ["label_1"] },
          { ...base, layer: "classifier", categories: ["label_0"] },
          { ...base, layer: "deterministic", categories: ["label_1"] },
        ],
      }),
    ).toEqual([
      "classifier pg2 · malicious (label_1)",
      "classifier pg2 · benign (label_0)",
      "deterministic pg2 · label_1",
    ]);
  });
  it("no guard detail gives no lines", () => {
    expect(guardLines(null)).toEqual([]);
    expect(guardLines(undefined)).toEqual([]);
  });
  it("lists enforcing layers first and marks monitor-only layers", () => {
    const base = { model: null, outcome: "block" as const, rule_ids: [], error: null };
    expect(
      guardLines({
        step: "content_guard",
        verdict: "block",
        layers: [
          { ...base, layer: "deterministic", categories: ["pii_hint"], rule_ids: ["r2"], action: "monitor" },
          { ...base, layer: "classifier", model: "m", categories: ["S1"], action: "enforce" },
        ],
      }),
    ).toEqual(["classifier m · S1", "deterministic · pii_hint · rule r2 (monitor)"]);
  });
});
