import { describe, expect, it } from "vitest";
import { riskMinScoreError, riskMinScoreHint } from "./riskFloor";

describe("riskMinScoreError (B122 risk-floor bar)", () => {
  it("blank (inherit) and 0 are always legal", () => {
    expect(riskMinScoreError(null, 0)).toBeNull();
    expect(riskMinScoreError(undefined, 0)).toBeNull();
    expect(riskMinScoreError(0, 0)).toBeNull();
  });
  it("a value within the ceiling is legal", () => {
    expect(riskMinScoreError(0.5, 0.6)).toBeNull();
    expect(riskMinScoreError(0.6, 0.6)).toBeNull();
  });
  it("a value above the ceiling is refused and names it", () => {
    const msg = riskMinScoreError(0.7, 0.6);
    expect(msg).toContain("max_risk_min_score");
    expect(msg).toContain("0.6");
  });
  it("any positive value is refused under the default 0 ceiling", () => {
    expect(riskMinScoreError(0.3, 0)).toContain("disabled");
  });
  it("out of range or not a number is refused", () => {
    expect(riskMinScoreError(-0.1, 1)).toContain("0.0");
    expect(riskMinScoreError(1.5, 1)).toContain("0.0");
    expect(riskMinScoreError(Number.NaN, 1)).not.toBeNull();
  });
  it("an unknown ceiling (older server) defers the ceiling check to the server", () => {
    expect(riskMinScoreError(0.5, undefined)).toBeNull();
    expect(riskMinScoreError(1.5, undefined)).not.toBeNull();
  });
});

describe("riskMinScoreHint", () => {
  it("says the axis is off under a 0 ceiling", () => {
    expect(riskMinScoreHint(0)).toContain("off");
  });
  it("names the legal range otherwise", () => {
    expect(riskMinScoreHint(0.6)).toBe("0.0–0.6; blank = 0 (ignore nothing)");
  });
});
