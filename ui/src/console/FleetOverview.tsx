// Fleet overview — the admin's landing screen. An all-apps aggregate strip
// on top, then a sortable per-application table. Clicking a row drills into
// that app (wired by the caller via `onOpenApp`).
import { useEffect, useState } from "react";
import { api, adminApi, TIER_COLOR } from "../api";
import type { AdminApp, FleetRow, PricingWarning } from "../api";
import { PRICE_WARNINGS_ANCHOR, whyNegativeNote } from "./priceWarnings";
import { savedPct as pctSaved, savedUsd } from "./savings";
import { Panel, StatTile, TierDot, formatUsd, formatUsdFleet, formatMs } from "../components/common";

const POLL_MS = 3000;
const TIER_ORDER = ["cheap", "mid", "frontier", "?"];

const WINDOWS: { label: string; hours: number | undefined }[] = [
  { label: "24 h", hours: 24 },
  { label: "7 d", hours: 24 * 7 },
  { label: "30 d", hours: 24 * 30 },
  { label: "All", hours: undefined },
];

type SortKey = "name" | "requests" | "spend" | "saved" | "pii" | "onprem" | "latency";

interface JoinedRow {
  app: AdminApp;
  count: number;
  total_usd: number;
  saved_usd: number;
  saved_pct: number;
  pii_count: number;
  served_onprem_count: number;
  latency_p50_ms: number;
  tier_distribution: Record<string, number>;
  warn: boolean;
}

function joinRows(apps: AdminApp[], fleet: FleetRow[]): JoinedRow[] {
  const byApp = new Map(fleet.map((f) => [f.app, f]));
  return apps.map((app) => {
    const f = byApp.get(app.id);
    const total_usd = f?.total_usd ?? 0;
    const baseline_usd = f?.baseline_usd ?? 0;
    const guard_usd = f?.guard_cost_usd ?? 0;
    const saved_usd = savedUsd(baseline_usd, total_usd, guard_usd);
    const saved_pct = pctSaved(baseline_usd, total_usd, guard_usd);
    const pii_count = f?.pii_count ?? 0;
    const served_onprem_count = f?.served_onprem_count ?? 0;
    return {
      app,
      count: f?.count ?? 0,
      total_usd,
      saved_usd,
      saved_pct,
      pii_count,
      served_onprem_count,
      latency_p50_ms: f?.latency_p50_ms ?? 0,
      tier_distribution: f?.tier_distribution ?? {},
      // Warn ONLY on a genuine residency breach — a request that had to stay
      // on-prem (onprem_only) but was served off-prem. Detecting *any* PII that
      // wasn't kept local (the old rule) cried wolf on private_cloud_ok tenants
      // carrying low-risk entities, which is compliant, not a leak.
      warn: (f?.onprem_violations ?? 0) > 0,
    };
  });
}

function sortRows(rows: JoinedRow[], key: SortKey, dir: "asc" | "desc"): JoinedRow[] {
  const sign = dir === "asc" ? 1 : -1;
  return [...rows].sort((a, b) => {
    switch (key) {
      case "name":
        return sign * a.app.name.localeCompare(b.app.name);
      case "requests":
        return sign * (a.count - b.count);
      case "spend":
        return sign * (a.total_usd - b.total_usd);
      case "saved":
        return sign * (a.saved_pct - b.saved_pct);
      case "pii":
        return sign * (a.pii_count - b.pii_count);
      case "onprem":
        return sign * (a.served_onprem_count - b.served_onprem_count);
      case "latency":
        return sign * (a.latency_p50_ms - b.latency_p50_ms);
      default:
        return 0;
    }
  });
}

// Cap the displayed percentage so a runaway ratio can't blow the column out.
function formatSavedPct(p: number): string {
  if (!Number.isFinite(p)) return "–";
  if (p <= -1000) return "<-999%";
  if (p >= 1000) return ">999%";
  return `${p.toFixed(0)}%`;
}

function TierMiniBar({ dist }: { dist: Record<string, number> }) {
  const total = Object.values(dist).reduce((a, b) => a + b, 0);
  if (total === 0) return <span className="text-xs text-gray-600">–</span>;
  const title = TIER_ORDER.filter((t) => dist[t]).map((t) => `${t}: ${dist[t]}`).join(", ");
  return (
    <div className="flex h-2 w-16 overflow-hidden rounded-sm bg-ink/60" title={title}>
      {TIER_ORDER.map((t) => {
        const v = dist[t] ?? 0;
        if (v <= 0) return null;
        return (
          <div
            key={t}
            style={{ width: `${(v / total) * 100}%`, backgroundColor: TIER_COLOR[t] ?? TIER_COLOR["?"] }}
          />
        );
      })}
    </div>
  );
}

function Th({
  label,
  sortKey,
  activeKey,
  dir,
  onSort,
  className = "",
}: {
  label: string;
  sortKey: SortKey;
  activeKey: SortKey;
  dir: "asc" | "desc";
  onSort: (key: SortKey) => void;
  className?: string;
}) {
  const active = sortKey === activeKey;
  return (
    <button
      onClick={() => onSort(sortKey)}
      className={`flex items-center gap-1 text-left text-[11px] font-display font-semibold uppercase tracking-[0.12em] hover:text-gray-300 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent rounded ${
        active ? "text-gray-200" : "text-gray-500"
      } ${className}`}
    >
      {label}
      {active && <span className="text-[9px]">{dir === "asc" ? "▲" : "▼"}</span>}
    </button>
  );
}

// Fixed grid template shared by the header row and every data row so columns
// line up. Every data cell is `min-w-0 truncate` so a long value can never
// paint over a neighbouring column (B124). Buttons render `display: grid` fine via these classes.
const GRID =
  "grid grid-cols-[minmax(140px,2fr)_80px_110px_150px_56px_72px_80px_88px_28px] items-center gap-3";

export function FleetOverview({ onOpenApp }: { onOpenApp: (appId: string) => void }) {
  const [apps, setApps] = useState<AdminApp[]>([]);
  const [fleet, setFleet] = useState<FleetRow[]>([]);
  const [loading, setLoading] = useState(true);
  const [priceWarnings, setPriceWarnings] = useState<PricingWarning[]>([]);
  const [windowHours, setWindowHours] = useState<number | undefined>(24 * 30);
  const [sortKey, setSortKey] = useState<SortKey>("requests");
  const [sortDir, setSortDir] = useState<"asc" | "desc">("desc");

  useEffect(() => {
    let cancelled = false;

    Promise.all([adminApi.apps(), api.fleet(windowHours)])
      .then(([a, f]) => {
        if (cancelled) return;
        setApps(a);
        setFleet(f);
      })
      .catch(() => {})
      .finally(() => {
        if (!cancelled) setLoading(false);
      });

    // B125: why Saved can be negative. Best-effort; no warnings on failure.
    adminApi
      .pricingWarnings(windowHours ?? 8760)
      .then((r) => !cancelled && setPriceWarnings(r.warnings))
      .catch(() => {});

    // Fleet stats move fast (live traffic); apps (names/policy) don't need
    // to be re-fetched on the same cadence.
    const t = setInterval(() => {
      api
        .fleet(windowHours)
        .then((f) => !cancelled && setFleet(f))
        .catch(() => {});
    }, POLL_MS);

    return () => {
      cancelled = true;
      clearInterval(t);
    };
  }, [windowHours]);

  function toggleSort(key: SortKey) {
    if (key === sortKey) {
      setSortDir((d) => (d === "asc" ? "desc" : "asc"));
    } else {
      setSortKey(key);
      setSortDir(key === "name" ? "asc" : "desc");
    }
  }

  const totalRequests = fleet.reduce((a, r) => a + r.count, 0);
  const totalSpend = fleet.reduce((a, r) => a + r.total_usd, 0);
  const totalBaseline = fleet.reduce((a, r) => a + r.baseline_usd, 0);
  const totalGuard = fleet.reduce((a, r) => a + (r.guard_cost_usd ?? 0), 0);
  const totalSaved = savedUsd(totalBaseline, totalSpend, totalGuard);
  const savedPct = pctSaved(totalBaseline, totalSpend, totalGuard);
  const totalServedOnprem = fleet.reduce((a, r) => a + r.served_onprem_count, 0);
  const totalRequiredOnprem = fleet.reduce((a, r) => a + r.required_onprem_count, 0);

  const whyNote = whyNegativeNote(totalSaved, priceWarnings);

  const rows = sortRows(joinRows(apps, fleet), sortKey, sortDir);

  const tierLegend = (
    <div className="flex items-center gap-3 text-xs text-gray-500">
      {TIER_ORDER.filter((t) => t !== "?").map((t) => (
        <span key={t} className="flex items-center gap-1">
          <TierDot tier={t} />
          {t}
        </span>
      ))}
    </div>
  );

  const windowPicker = (
    <div className="flex items-center gap-2 text-xs text-gray-500">
      <span>Window</span>
      <div role="group" aria-label="Time window" className="flex overflow-hidden rounded-md border border-edge">
        {WINDOWS.map((w) => (
          <button
            key={w.label}
            onClick={() => setWindowHours(w.hours)}
            aria-pressed={windowHours === w.hours}
            className={`px-2.5 py-1 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent ${
              windowHours === w.hours ? "bg-ink/80 text-gray-100" : "hover:text-gray-300"
            }`}
          >
            {w.label}
          </button>
        ))}
      </div>
    </div>
  );

  return (
    <div className="flex flex-col gap-4">
      <div className="flex justify-end">{windowPicker}</div>
      <div className="grid grid-cols-2 sm:grid-cols-4 gap-3">
        <StatTile label="Requests" value={totalRequests.toLocaleString()} />
        <StatTile
          label="Spend"
          value={formatUsdFleet(totalSpend)}
          sub={totalGuard > 0 ? `incl. ${formatUsdFleet(totalGuard)} guard overhead` : undefined}
        />
        <StatTile
          label="Saved"
          value={formatUsdFleet(totalSaved)}
          sub={totalBaseline > 0 ? `${savedPct.toFixed(1)}% vs. all-frontier` : undefined}
        />
        <StatTile
          label="Served on-prem"
          value={totalServedOnprem.toLocaleString()}
          sub={`${totalRequiredOnprem.toLocaleString()} required by policy`}
        />
      </div>

      {whyNote && (
        <a href={`#${PRICE_WARNINGS_ANCHOR}`} className="text-xs text-frontier hover:underline">
          {whyNote}
        </a>
      )}

      {priceWarnings.length > 0 && (
        <div id={PRICE_WARNINGS_ANCHOR}>
          <Panel title={`Pricing warnings (${priceWarnings.length})`}>
            <ul className="flex flex-col gap-1 text-xs text-gray-400">
              {priceWarnings.map((w) => (
                <li key={`${w.model}-${w.kind}`}>{w.message}</li>
              ))}
            </ul>
            <p className="mt-2 text-[11px] text-gray-500">
              Fix the price in Infrastructure → edit model. RouteForge never changes a price itself.
            </p>
          </Panel>
        </div>
      )}

      <Panel title="Applications" right={tierLegend}>
        {loading ? (
          <p className="text-sm text-gray-500">Loading fleet…</p>
        ) : rows.length === 0 ? (
          <p className="text-sm text-gray-500">No applications yet.</p>
        ) : (
          <div className="flex flex-col gap-1.5">
            <div className={`${GRID} px-3`}>
              <Th label="App" sortKey="name" activeKey={sortKey} dir={sortDir} onSort={toggleSort} />
              <Th label="Requests" sortKey="requests" activeKey={sortKey} dir={sortDir} onSort={toggleSort} />
              <Th label="Spend" sortKey="spend" activeKey={sortKey} dir={sortDir} onSort={toggleSort} />
              <Th label="Saved" sortKey="saved" activeKey={sortKey} dir={sortDir} onSort={toggleSort} />
              <Th label="PII" sortKey="pii" activeKey={sortKey} dir={sortDir} onSort={toggleSort} />
              <Th label="On-prem" sortKey="onprem" activeKey={sortKey} dir={sortDir} onSort={toggleSort} />
              <Th label="p50" sortKey="latency" activeKey={sortKey} dir={sortDir} onSort={toggleSort} />
              <span className="text-[11px] font-display font-semibold uppercase tracking-[0.12em] text-gray-500">
                Tiers
              </span>
              <span />
            </div>

            {rows.map((row) => (
              <button
                key={row.app.id}
                onClick={() => onOpenApp(row.app.id)}
                className={`${GRID} w-full rounded-md border border-edge bg-ink/40 px-3 py-2 text-left transition-colors hover:border-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent`}
              >
                <div className="min-w-0">
                  <div className="truncate text-sm font-medium text-gray-100">{row.app.name}</div>
                  <div className="truncate text-xs font-mono text-gray-500">{row.app.id}</div>
                </div>
                <span className="min-w-0 truncate text-sm font-mono text-gray-300" title={String(row.count)}>
                  {row.count.toLocaleString()}
                </span>
                <span className="min-w-0 truncate text-sm font-mono text-gray-300" title={formatUsd(row.total_usd)}>
                  {formatUsdFleet(row.total_usd)}
                </span>
                <div
                  className="min-w-0"
                  title={`${formatUsd(row.saved_usd)} (${row.saved_pct.toFixed(2)}%)`}
                >
                  <div className="truncate text-sm font-mono text-gray-300">
                    {formatUsdFleet(row.saved_usd)}
                  </div>
                  <div className="truncate text-xs font-mono text-gray-500">
                    {formatSavedPct(row.saved_pct)}
                  </div>
                </div>
                <span className="min-w-0 truncate text-sm font-mono text-gray-300" title={String(row.pii_count)}>
                  {row.pii_count}
                </span>
                <span className="min-w-0 truncate text-sm font-mono text-gray-300" title={String(row.served_onprem_count)}>
                  {row.served_onprem_count}
                </span>
                <span className="min-w-0 truncate text-sm font-mono text-gray-300" title={formatMs(row.latency_p50_ms)}>
                  {formatMs(row.latency_p50_ms)}
                </span>
                <TierMiniBar dist={row.tier_distribution} />
                {row.warn ? (
                  <span
                    className="text-alert"
                    title="Residency breach: a request that must stay on-prem was served off-prem"
                  >
                    ⚠
                  </span>
                ) : (
                  <span />
                )}
              </button>
            ))}
          </div>
        )}
      </Panel>
    </div>
  );
}
