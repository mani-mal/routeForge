import { describe, expect, it } from "vitest";
import { wholeOrNull } from "./limits";

describe("wholeOrNull (B59 limit inputs)", () => {
  it("blank is no limit", () => {
    expect(wholeOrNull("")).toBeNull();
    expect(wholeOrNull("   ")).toBeNull();
  });
  it("a whole number is kept", () => {
    expect(wholeOrNull("5")).toBe(5);
    expect(wholeOrNull("120000")).toBe(120000);
  });
  it("anything else is passed through as a number so the server's 422 explains it", () => {
    expect(wholeOrNull("0")).toBe(0);
    expect(wholeOrNull("1.5")).toBe(1.5);
  });
});
