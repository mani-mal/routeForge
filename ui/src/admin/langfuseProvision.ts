// B15(c): when the console offers "Create a project for this app".
//
// Only when the deployment has switched provisioning on (GET /admin/me →
// deployment.langfuse_provisioning, false or absent on an older server) and the
// app has no Langfuse credentials of its own at all. An app with operator-entered
// (or earlier provisioned) credentials never gets the button: the server would
// not overwrite them anyway, and a partial set has to be completed or removed
// by hand first.
import type { DeploymentEnvelope, LangfuseSummary } from "../api";

export function canOfferProvision(
  dep: DeploymentEnvelope | null | undefined,
  saved: LangfuseSummary | null | undefined,
): boolean {
  if (dep?.langfuse_provisioning !== true || !saved) return false;
  // Same condition as the server's "no credentials at all": an app-level host
  // on its own (host_source "app") is a partial set the server refuses (409).
  return !saved.secret_set && !saved.public_key && !saved.project_id
    && saved.host_source !== "app";
}

// The one-line result shown after the button is pressed.
export function provisionNote(r: { created: boolean; reused_project: boolean }): string {
  if (!r.created) return "this app already has its own project";
  return r.reused_project
    ? "project found from an earlier attempt; new key stored"
    : "project created; key stored";
}
