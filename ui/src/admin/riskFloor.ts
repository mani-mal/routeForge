// B122: the per-app risk-floor bar (`risk_min_score`, docs/reference/
// per-app-config.md). Below it, a span of a deployment-listed noisy type is
// ignored when the request's risk floor (minimum tier) is derived -- never
// placement, detection or redaction. The deployment ceiling
// `max_risk_min_score` (default 0 = axis off) comes from the server's
// compiled `effective` block; the server's 422 stays authoritative, this only
// stops an obviously refused save before it is sent.

export function riskMinScoreError(
  value: number | null | undefined,
  ceiling: number | undefined,
): string | null {
  if (value === null || value === undefined) return null;
  if (!Number.isFinite(value) || value < 0 || value > 1) {
    return "risk-floor bar must be a number from 0.0 to 1.0";
  }
  if (ceiling === undefined || value <= ceiling) return null;
  if (ceiling === 0) {
    return "risk-floor bar is disabled on this deployment (max_risk_min_score = 0); "
      + "clear the box or ask the operator to raise the ceiling";
  }
  return `risk-floor bar ${value} is above this deployment's ceiling `
    + `max_risk_min_score = ${ceiling}`;
}

export function riskMinScoreHint(ceiling: number | undefined): string {
  if (ceiling === 0) return "off on this deployment (max_risk_min_score = 0)";
  const top = ceiling === undefined ? "1.0" : String(ceiling);
  return `0.0–${top}; blank = 0 (ignore nothing)`;
}
