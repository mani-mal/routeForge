// B72 step 4 — pure helpers for the Trajectories tab (tested in
// trajectories.test.ts). Content-free inputs only: ids, counts, money, enums.
import type { SwitchCause, TrajectoryListItem, TrajectorySummary } from "../api";

/** A stored key is a 32-hex hash; show its first 8 characters. The anonymous
 *  `sticky` envelope (`-`) gets a name instead. */
export function shortKey(key: string): string {
  return key === "-" ? "anonymous (sticky)" : key.slice(0, 8);
}

export const SWITCH_CAUSE_LABEL: Record<SwitchCause, string> = {
  policy: "policy (previous model not eligible)",
  failover: "failover (previous model failed)",
  score: "score (router chose another)",
};

export function switchCauseLabel(c: string): string {
  return SWITCH_CAUSE_LABEL[c as SwitchCause] ?? c;
}

/** "3 policy · 1 score", or "none". Causes in a fixed order. */
export function switchesLine(s: Pick<TrajectorySummary, "model_switches" | "switches_by_cause">): string {
  if (s.model_switches === 0) return "none";
  const order: SwitchCause[] = ["policy", "failover", "score"];
  return order
    .filter((c) => (s.switches_by_cause[c] ?? 0) > 0)
    .map((c) => `${s.switches_by_cause[c]} ${c}`)
    .join(" · ");
}

/** Share of prompt tokens a provider reported as cached, over the calls that
 *  reported at all; null when none did ("not reported" is not 0%). */
export function cachedShare(cached: number | null, promptTokens: number): number | null {
  if (cached === null || promptTokens <= 0) return null;
  return cached / promptTokens;
}

export function duration(seconds: number | null): string {
  if (seconds === null || Number.isNaN(seconds)) return "–";
  if (seconds < 60) return `${Math.round(seconds)} s`;
  if (seconds < 3600) return `${Math.round(seconds / 60)} min`;
  return `${(seconds / 3600).toFixed(1)} h`;
}

export function tokens(v: number | null | undefined): string {
  if (v === null || v === undefined) return "–";
  return v.toLocaleString("en-US");
}

/** Append a fetched page to the rows already shown, dropping a key the
 *  earlier page already has (a trajectory that moved up between fetches). */
export function mergePage(prev: TrajectoryListItem[], page: TrajectoryListItem[]): TrajectoryListItem[] {
  const seen = new Set(prev.map((t) => t.trajectory_key));
  return [...prev, ...page.filter((t) => !seen.has(t.trajectory_key))];
}

export interface ListWindow {
  since: string;
  until: string;
}

/** The window a list fetch uses: the pinned one when paging (so Load more
 *  covers exactly the window of the first page), else a fresh one ending now. */
export function listWindow(pinned: ListWindow | null, hours: number, now: number): ListWindow {
  if (pinned) return pinned;
  return { since: new Date(now - hours * 3600 * 1000).toISOString(), until: new Date(now).toISOString() };
}

/** One line on what the next call of this trajectory inherits, by scope. */
export function inheritLine(scope: "none" | "key" | "application", types: string[]): string {
  if (scope === "none") return "nothing (trajectory_mode inherits nothing for this call)";
  const what = types.length === 0 ? "nothing" : types.join(", ");
  return scope === "application" ? `${what} — sticky: every live envelope of this application` : what;
}
