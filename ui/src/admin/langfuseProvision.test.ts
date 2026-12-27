import { describe, expect, it } from "vitest";
import type { DeploymentEnvelope, LangfuseSummary } from "../api";
import { canOfferProvision, provisionNote } from "./langfuseProvision";

const dep = (on?: boolean): DeploymentEnvelope => ({
  default_policy_mode: "enforced", default_pii_detection: "regex", default_capture_io: "off",
  reject_stream_requests: true, allow_app_passthrough: true, allow_app_pii_downgrade: false,
  ...(on === undefined ? {} : { langfuse_provisioning: on }),
});
const none: LangfuseSummary = {
  host: null, host_source: "deployment", public_key: null, project_id: null,
  secret_set: false, secret_last4: null,
};

describe("canOfferProvision (B15(c) console button)", () => {
  it("is offered only when the deployment switch is on and the app has no credentials", () => {
    expect(canOfferProvision(dep(true), none)).toBe(true);
    // the deployment host shown as a fallback is not a credential of the app's
    expect(canOfferProvision(dep(true), { ...none, host: "http://lf:3000" })).toBe(true);
  });
  it("is hidden when the switch is off or absent (older server)", () => {
    expect(canOfferProvision(dep(false), none)).toBe(false);
    expect(canOfferProvision(dep(), none)).toBe(false);
    expect(canOfferProvision(null, none)).toBe(false);
  });
  it("is hidden before the saved credentials have loaded", () => {
    expect(canOfferProvision(dep(true), null)).toBe(false);
  });
  it("is hidden when the app already has (even partial) credentials", () => {
    expect(canOfferProvision(dep(true), { ...none, secret_set: true })).toBe(false);
    expect(canOfferProvision(dep(true), { ...none, project_id: "p1" })).toBe(false);
    expect(canOfferProvision(dep(true), { ...none, public_key: "pk-lf-1" })).toBe(false);
    expect(canOfferProvision(dep(true), { ...none, host: "http://own:3000", host_source: "app" })).toBe(false);
  });
});

describe("provisionNote", () => {
  it("names what happened", () => {
    expect(provisionNote({ created: true, reused_project: false })).toMatch(/created/);
    expect(provisionNote({ created: true, reused_project: true })).toMatch(/earlier attempt/);
    expect(provisionNote({ created: false, reused_project: false })).toMatch(/already/);
  });
});
