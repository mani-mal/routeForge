// Cross-app usage report — an admin-facing table backed by the durable
// per-application rollup (GET /admin/usage/by-application). Unlike the live
// FleetOverview (in-process, resets on restart), this reads DB-backed totals,
// so it's the source of truth for "how has each app used the fleet".
import { useEffect, useState } from "react";
import { adminApi } from "../api";
import type { AdminApp, UsageByApp } from "../api";
import { savedUsd } from "../console/savings";
import { Panel, formatUsd, formatPct, formatDensity, provenanceNote, QUALITY_CAVEAT } from "../components/common";

interface JoinedRow {
  appId: string;
  appName: string;
  count: number;
  // Backend failures (status "error") -- shown beside count, never in spend.
  error_count: number;
  total_usd: number;
  baseline_usd: number;
  saved_usd: number;
  onprem_pct: number;
  top_tier: string;
  // Quality-per-dollar (cost_intelligence_density) + its provenance — a
  // tier-quality PROXY, never measured accuracy (see QUALITY_CAVEAT).
  cost_intelligence_density: number;
  quality_provenance: string | null;
}

function topTier(dist: Record<string, number>): string {
  const entries = Object.entries(dist);
  if (entries.length === 0) return "—";
  return entries.reduce((best, cur) => (cur[1] > best[1] ? cur : best))[0];
}

function joinRows(apps: AdminApp[], usage: UsageByApp[]): JoinedRow[] {
  const usageById = new Map(usage.map((u) => [u.application_id, u]));
  return apps.map((app) => {
    const u = usageById.get(app.id);
    const count = u?.count ?? 0;
    const total_usd = u?.total_usd ?? 0;
    const baseline_usd = u?.baseline_usd ?? 0;
    const guard_usd = u?.guard_cost_usd ?? 0;
    const onprem_count = u?.onprem_count ?? 0;
    return {
      appId: app.id,
      appName: app.name,
      count,
      error_count: u?.error_count ?? 0,
      total_usd,
      baseline_usd,
      saved_usd: savedUsd(baseline_usd, total_usd, guard_usd),
      onprem_pct: count > 0 ? (onprem_count / count) * 100 : 0,
      top_tier: topTier(u?.tier_distribution ?? {}),
      cost_intelligence_density: u?.cost_intelligence_density ?? 0,
      quality_provenance: provenanceNote(u?.quality_source_distribution),
    };
  });
}

const GRID = "grid grid-cols-[minmax(140px,2fr)_80px_90px_90px_90px_80px_80px_100px] items-center gap-3";

export function CrossAppReport() {
  const [apps, setApps] = useState<AdminApp[]>([]);
  const [usage, setUsage] = useState<UsageByApp[]>([]);
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    let cancelled = false;

    Promise.all([adminApi.apps(), adminApi.usageByApplication()])
      .then(([a, u]) => {
        if (cancelled) return;
        setApps(a);
        setUsage(u.apps);
      })
      .catch(() => {})
      .finally(() => {
        if (!cancelled) setLoading(false);
      });

    return () => {
      cancelled = true;
    };
  }, []);

  const rows = joinRows(apps, usage);
  // B71 item 7: fleet-wide sum of detection-raised placements per entity type.
  const raised = new Map<string, number>();
  for (const u of usage) {
    for (const [t, n] of Object.entries(u.placement_raised_by_type ?? {})) {
      raised.set(t, (raised.get(t) ?? 0) + n);
    }
  }
  const raisedRows = [...raised.entries()].sort((a, b) => b[1] - a[1]);

  return (
    <Panel title="Cross-app usage">
      {loading ? (
        <p className="text-sm text-gray-500">Loading usage…</p>
      ) : apps.length === 0 ? (
        <p className="text-sm text-gray-500">No applications yet.</p>
      ) : (
        <div className="flex flex-col gap-1.5">
          <div className={`${GRID} px-3`}>
            <span className="text-[11px] font-display font-semibold uppercase tracking-[0.12em] text-gray-500">
              App
            </span>
            <span className="text-[11px] font-display font-semibold uppercase tracking-[0.12em] text-gray-500">
              Requests
            </span>
            <span className="text-[11px] font-display font-semibold uppercase tracking-[0.12em] text-gray-500">
              Spend
            </span>
            <span className="text-[11px] font-display font-semibold uppercase tracking-[0.12em] text-gray-500">
              Baseline
            </span>
            <span className="text-[11px] font-display font-semibold uppercase tracking-[0.12em] text-gray-500">
              Saved
            </span>
            <span className="text-[11px] font-display font-semibold uppercase tracking-[0.12em] text-gray-500">
              On-prem %
            </span>
            <span className="text-[11px] font-display font-semibold uppercase tracking-[0.12em] text-gray-500">
              Top tier
            </span>
            <span
              className="text-[11px] font-display font-semibold uppercase tracking-[0.12em] text-gray-500 cursor-help"
              title={QUALITY_CAVEAT}
            >
              Quality/$ *
            </span>
          </div>

          {rows.map((row) => (
            <div
              key={row.appId}
              className={`${GRID} w-full rounded-md border border-edge bg-ink/40 px-3 py-2`}
            >
              <div className="min-w-0">
                <div className="truncate text-sm font-medium text-gray-100">{row.appName}</div>
                <div className="truncate text-xs font-mono text-gray-500">{row.appId}</div>
              </div>
              <span className="text-sm font-mono text-gray-300">
                {row.count.toLocaleString()}
                {row.error_count > 0 && (
                  <span
                    className="ml-1 text-xs text-red-400"
                    title="requests that failed on the backend (not counted in spend)"
                  >
                    · {row.error_count.toLocaleString()} failed
                  </span>
                )}
              </span>
              <span className="text-sm font-mono text-gray-300">{formatUsd(row.total_usd)}</span>
              <span className="text-sm font-mono text-gray-300">{formatUsd(row.baseline_usd)}</span>
              <span className="text-sm font-mono text-gray-300">{formatUsd(row.saved_usd)}</span>
              <span className="text-sm font-mono text-gray-300">{formatPct(row.onprem_pct)}</span>
              <span className="text-sm font-mono text-gray-300">{row.top_tier}</span>
              <span
                className="text-sm font-mono text-gray-300 truncate"
                title={row.quality_provenance ? `${QUALITY_CAVEAT} (${row.quality_provenance})` : QUALITY_CAVEAT}
              >
                {formatDensity(row.cost_intelligence_density)}
              </span>
            </div>
          ))}
          <p className="px-3 text-[11px] text-gray-500">* {QUALITY_CAVEAT}</p>
          {raisedRows.length > 0 && (
            <div className="mt-3 px-3" data-testid="placement-raised">
              <h3 className="text-xs font-semibold uppercase tracking-wide text-gray-500 mb-1">
                Placement raised by detection
              </h3>
              <p className="text-[11px] text-gray-500 mb-2">
                Requests a detected entity type moved to a stricter residency. Pattern detectors can
                fire on look-alike numbers; this is the cost of that fail-safe. Counts cover the outcome-retention window, not all-time usage.
              </p>
              <table className="text-sm font-mono text-gray-300">
                <thead>
                  <tr className="text-[11px] uppercase tracking-[0.12em] text-gray-500 text-left">
                    <th className="pr-6 font-semibold">Entity type</th>
                    <th className="font-semibold">Requests</th>
                  </tr>
                </thead>
                <tbody>
                  {raisedRows.map(([t, n]) => (
                    <tr key={t}>
                      <td className="pr-6">{t}</td>
                      <td>{n.toLocaleString()}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </div>
      )}
    </Panel>
  );
}
