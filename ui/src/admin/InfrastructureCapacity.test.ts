import { describe, expect, it } from "vitest";
import { fieldsOf, toBody } from "./InfrastructurePanel";
import type { OnboardedModel } from "../api";

const row = {
  slug: "ep", display_name: "ep", tier: "cheap", endpoint: "http://x/v1", api_key_env: null,
  price_input: 0.1, price_output: 0.1, quality: null, context_window: null,
  context_window_source: null, allowed_app_ids: null, notes: null, enabled: true,
} as unknown as OnboardedModel;

describe("B66 declared capacity in the model form", () => {
  it("round-trips declared limits through the form into the body", () => {
    const f = fieldsOf({
      ...row, declared_requests_per_minute: 600, declared_tokens_per_minute: 90000.5,
      declared_output_tokens_per_minute: 12000,
    });
    expect(f.requestsPerMinute).toBe("600");
    const body = toBody(f, true);
    expect(body.declared_requests_per_minute).toBe(600);
    expect(body.declared_tokens_per_minute).toBe(90000.5);
    expect(body.declared_output_tokens_per_minute).toBe(12000);
  });

  it("an undeclared limit stays null, and an older server's row reads as undeclared", () => {
    const f = fieldsOf(row);
    expect([f.requestsPerMinute, f.tokensPerMinute, f.outputTokensPerMinute]).toEqual(["", "", ""]);
    const body = toBody(f, true);
    expect(body.declared_requests_per_minute).toBeNull();
    expect(body.declared_tokens_per_minute).toBeNull();
    expect(body.declared_output_tokens_per_minute).toBeNull();
  });
});
