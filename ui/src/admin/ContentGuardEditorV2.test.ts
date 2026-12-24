// B131/B133 console helpers: per-category action rows, collision handling and
// the locked deployment minimum. Pure functions only (no DOM).
import { describe, expect, it } from "vitest";
import type { GuardCategoryAction } from "../api";
import { belowCeiling, categoryRowsToMap, normalizeGuard } from "./ContentGuardEditor";

type Row = [string, GuardCategoryAction];

describe("categoryRowsToMap", () => {
  it("maps distinct trimmed rows and skips blank ones", () => {
    const rows: Row[] = [[" violence ", "enforce"], ["profanity", "monitor"], ["  ", "monitor"]];
    expect(categoryRowsToMap(rows)).toEqual({
      map: { violence: "enforce", profanity: "monitor" },
      duplicates: [],
    });
  });

  it("flags a duplicate after trim (the save must be blocked)", () => {
    const rows: Row[] = [["violence", "enforce"], [" violence", "monitor"]];
    const { duplicates } = categoryRowsToMap(rows);
    expect(duplicates).toEqual(["violence"]);
    // The editor reports any duplicate as invalid, which blocks the save.
    expect(duplicates.length > 0).toBe(true);
  });

  it("resolves a collision to the stricter action, whatever the row order", () => {
    expect(categoryRowsToMap([["v", "enforce"], ["v ", "monitor"]]).map).toEqual({ v: "enforce" });
    expect(categoryRowsToMap([["v", "monitor"], [" v", "enforce"]]).map).toEqual({ v: "enforce" });
  });

  it("is case-sensitive like the server (S1 and s1 are different codes)", () => {
    expect(categoryRowsToMap([["S1", "monitor"], ["s1", "enforce"]])).toEqual({
      map: { S1: "monitor", s1: "enforce" },
      duplicates: [],
    });
  });
});

describe("normalizeGuard category_actions and preset", () => {
  it("trims keys and resolves a collision to enforce", () => {
    const out = normalizeGuard({
      mode: "monitor",
      category_actions: { " v": "monitor", v: "enforce" } as Record<string, GuardCategoryAction>,
    });
    expect(out?.category_actions).toEqual({ v: "enforce" });
  });

  it("omits an empty map and keeps a preset with no mode", () => {
    expect(normalizeGuard({ preset: "baseline", category_actions: {} })).toEqual({ preset: "baseline" });
  });
});

describe("belowCeiling (locked minimum)", () => {
  it("locks only values strictly below the ceiling", () => {
    expect(belowCeiling("off", "monitor")).toBe(true);
    expect(belowCeiling("monitor", "enforce")).toBe(true);
    expect(belowCeiling("monitor", "monitor")).toBe(false);
    expect(belowCeiling("enforce", "monitor")).toBe(false);
  });

  it("locks nothing when there is no ceiling or it is off", () => {
    expect(belowCeiling("off", "off")).toBe(false);
    expect(belowCeiling("off", undefined)).toBe(false);
    expect(belowCeiling(undefined, "enforce")).toBe(false);
  });
});
