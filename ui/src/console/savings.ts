// Savings derivation, in ONE place. `total_usd` includes content-guard spend
// (the real total), but a guard is overhead, not a lost saving: the all-frontier
// baseline never pays for one. So every savings figure is
//   baseline - (total - guard)
// while the displayed total spend stays the real total and the guard overhead
// is shown on its own line. A missing guard figure (an older server) reads 0.

export function guardOf(guard: number | null | undefined): number {
  return guard ?? 0;
}

/** Spend with content-guard overhead taken out: what savings are measured on. */
export function netSpend(total: number, guard?: number | null): number {
  return total - guardOf(guard);
}

/** baseline - (total - guard). */
export function savedUsd(baseline: number, total: number, guard?: number | null): number {
  return baseline - netSpend(total, guard);
}

/** Percentage of the baseline saved; 0 when there is no baseline. */
export function savedPct(baseline: number, total: number, guard?: number | null): number {
  return baseline > 0 ? (savedUsd(baseline, total, guard) / baseline) * 100 : 0;
}
