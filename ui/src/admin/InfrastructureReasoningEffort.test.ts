import { describe, expect, it } from "vitest";
import { REASONING_EFFORTS, fieldsOf, toBody } from "./InfrastructurePanel";
import type { OnboardedModel } from "../api";

const row = {
  slug: "ep", display_name: "ep", tier: "cheap", endpoint: "http://x/v1", api_key_env: null,
  price_input: 0.1, price_output: 0.1, quality: null, context_window: null,
  context_window_source: null, allowed_app_ids: null, notes: null, enabled: true,
} as unknown as OnboardedModel;

describe("B81 declared reasoning efforts in the model form", () => {
  it("offers exactly the server's levels", () => {
    expect(REASONING_EFFORTS).toEqual(["none", "minimal", "low", "medium", "high", "xhigh", "max"]);
  });

  it("round-trips a declaration through the form into the body", () => {
    const f = fieldsOf({ ...row, reasoning_efforts: ["low", "high"] });
    expect(f.reasoningEfforts).toEqual(["low", "high"]);
    expect(toBody(f, true).reasoning_efforts).toEqual(["low", "high"]);
  });

  it("nothing checked is undeclared (null), and an older server's row reads as undeclared", () => {
    const f = fieldsOf(row);
    expect(f.reasoningEfforts).toEqual([]);
    expect(toBody(f, true).reasoning_efforts).toBeNull();
  });
});
