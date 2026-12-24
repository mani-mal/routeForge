import { describe, expect, it } from "vitest";
import { guardOf, netSpend, savedPct, savedUsd } from "./savings";

describe("savings", () => {
  it("guardOf reads a missing guard figure as 0", () => {
    expect(guardOf(undefined)).toBe(0);
    expect(guardOf(null)).toBe(0);
    expect(guardOf(0.25)).toBe(0.25);
  });

  it("netSpend takes guard overhead out of the total", () => {
    expect(netSpend(10, 2)).toBe(8);
    expect(netSpend(10)).toBe(10);
    expect(netSpend(10, null)).toBe(10);
  });

  it("savedUsd is baseline - (total - guard)", () => {
    expect(savedUsd(100, 30, 5)).toBe(75);
    // guard overhead is not a lost saving: with a guard the saving is larger
    expect(savedUsd(100, 30, 5)).toBeGreaterThan(savedUsd(100, 30, 0));
  });

  it("savedUsd with no guard figure is baseline - total", () => {
    expect(savedUsd(100, 30)).toBe(70);
    expect(savedUsd(100, 30, null)).toBe(70);
  });

  it("savedUsd can be negative when spend exceeds the baseline", () => {
    expect(savedUsd(10, 25, 5)).toBe(-10);
  });

  it("savedPct is a percentage of the baseline", () => {
    expect(savedPct(100, 30, 5)).toBeCloseTo(75);
    expect(savedPct(200, 50)).toBeCloseTo(75);
  });

  it("savedPct is 0 for a zero or negative baseline", () => {
    expect(savedPct(0, 5, 1)).toBe(0);
    expect(savedPct(-1, 5)).toBe(0);
  });

  it("all-zero spend saves everything of the baseline", () => {
    expect(savedPct(100, 0)).toBe(100);
    expect(savedUsd(0, 0, 0)).toBe(0);
  });
});
