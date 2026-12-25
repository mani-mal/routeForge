// B125: explain a negative "Saved" figure. Pure helpers; the server computes
// the warnings (GET /admin/pricing-warnings), the edit-model form recomputes
// its hint live from the same baseline so it tracks what the operator types.
import type { PricingWarning, PricingWarningsResponse } from "../api";

export const PRICE_WARNINGS_ANCHOR = "price-warnings";

type Baseline = PricingWarningsResponse["baseline"];

/** The short note under a negative Saved figure, or null (nothing to explain). */
export function whyNegativeNote(totalSaved: number, warnings: PricingWarning[]): string | null {
  if (!(totalSaved < 0) || warnings.length === 0) return null;
  const models = [...new Set(warnings.map((w) => w.model))];
  const names = models.length <= 2 ? models.join(", ") : `${models.slice(0, 2).join(", ")} +${models.length - 2}`;
  return `Why negative? ${names} ${models.length === 1 ? "is" : "are"} priced above the baseline — see warnings`;
}

/** Hint next to the price fields of the edit-model form, or null. `cachedInput`
 * is the model's stored cached-input price (null = none declared). */
export function priceHint(
  baseline: Baseline | null,
  price: { input: number; output: number; cachedInput: number | null },
): string | null {
  if (!baseline) return null;
  const parts: string[] = [];
  if (Number.isFinite(price.input) && price.input > baseline.input) {
    parts.push(`input $${price.input}/M is above the savings baseline's $${baseline.input}/M`);
  }
  if (Number.isFinite(price.output) && price.output > baseline.output) {
    parts.push(`output $${price.output}/M is above the savings baseline's $${baseline.output}/M`);
  }
  if (baseline.cached_input != null && price.cachedInput == null) {
    parts.push(
      `no cached-input price, so cached tokens bill at the full input rate while the baseline's cache hits cost $${baseline.cached_input}/M`,
    );
  }
  if (parts.length === 0) return null;
  return `Savings: ${parts.join("; ")}. This makes Saved read negative.`;
}
