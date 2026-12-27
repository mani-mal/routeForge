// Rejections view (B128) — refused requests that request history never stores,
// read from GET /admin/rejections. Content-free: time, app, reason, model and
// cost only. An older server without the endpoint gets a short note.
import { useEffect, useState } from "react";
import { adminApi } from "../api";
import type { AdminApp, GuardBlock, GuardBlockLayer, RejectionsResponse } from "../api";
import { Panel, formatUsd } from "../components/common";
import { categoryDisplay } from "../guardCategory";

const REASON_LABELS: Record<string, string> = {
  budget: "Daily budget exhausted",
  content_blocked: "Blocked by content guard",
  content_guard_unavailable: "Content guard unavailable",
  pinned_model: "Pinned model refused",
  no_eligible: "No eligible model",
  context_overflow: "Context too long",
  verify_failed: "Output verification failed",
  rate_limited: "Rate limited (rpm / tpm / in flight)",
  credential_cap: "Token spend cap reached",
  at_capacity: "Endpoints at capacity",
  unknown: "Not recorded",
};

export function reasonLabel(reason: string | null): string {
  return REASON_LABELS[reason ?? "unknown"] ?? reason ?? "Not recorded";
}

/** B152: one short line per refusing guard layer, e.g.
 *  `deterministic · confidential_topic · rule no-falcon` or
 *  `classifier some-model · error timeout`. Empty when no guard detail. */
export function guardLines(guard: GuardBlock | null | undefined): string[] {
  const layers = guard?.layers ?? [];
  // Enforcing layers first; a layer that only monitored is suffixed.
  const monitorOnly = (l: GuardBlockLayer) => l.action === "monitor";
  const ordered = [...layers.filter((l) => !monitorOnly(l)), ...layers.filter(monitorOnly)];
  return ordered.map((l) =>
    [
      l.model ? `${l.layer} ${l.model}` : l.layer,
      ...l.categories.map((c) => categoryDisplay(c, l.layer)),
      ...l.rule_ids.map((id) => `rule ${id}`),
      ...(l.error ? [`error ${l.error}`] : []),
    ].join(" · ") + (monitorOnly(l) ? " (monitor)" : ""),
  );
}

const PAGE = 100;

/** Where to jump when the current page came back empty because rows aged out
 *  (last page that still has rows), or null when no jump is needed. */
export function clampedOffset(total: number, itemCount: number, offset: number, page: number): number | null {
  if (itemCount === 0 && total > 0 && offset > 0) return Math.max(0, Math.floor((total - 1) / page) * page);
  return null;
}
const WINDOWS: { hours: number; label: string }[] = [
  { hours: 24, label: "Last 24 hours" },
  { hours: 24 * 7, label: "Last 7 days" },
  { hours: 24 * 30, label: "Last 30 days" },
];
const GRID = "grid grid-cols-[150px_minmax(120px,1.5fr)_minmax(160px,2fr)_minmax(100px,1.5fr)_90px] items-center gap-3";
const HEAD = "text-[11px] font-display font-semibold uppercase tracking-[0.12em] text-gray-500";

export function RejectionsPanel() {
  const [apps, setApps] = useState<AdminApp[]>([]);
  const [appId, setAppId] = useState("");
  const [reason, setReason] = useState("");
  const [includeErrors, setIncludeErrors] = useState(false);
  const [hours, setHours] = useState(24 * 7);
  const [offset, setOffset] = useState(0);
  const [data, setData] = useState<RejectionsResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [unavailable, setUnavailable] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    adminApi.apps().then(setApps).catch(() => {});
  }, []);

  useEffect(() => {
    let cancelled = false;
    setLoading(true);
    const since = new Date(Date.now() - hours * 3600_000).toISOString();
    adminApi
      .rejections({ applicationId: appId, reason, includeErrors, since, limit: PAGE, offset })
      .then((r) => {
        if (cancelled) return;
        setUnavailable(r === null);
        setData(r);
        setError(null);
        // Clamp: rows may have aged out since the last page.
        const jump = r ? clampedOffset(r.total, r.items.length, offset, PAGE) : null;
        if (jump !== null) setOffset(jump);
      })
      .catch((e: Error) => !cancelled && setError(e.message))
      .finally(() => !cancelled && setLoading(false));
    return () => {
      cancelled = true;
    };
  }, [appId, reason, includeErrors, hours, offset]);

  const counts = Object.entries(data?.counts_by_reason ?? {}).sort((a, b) => b[1] - a[1]);
  const items = data?.items ?? [];
  const total = data?.total ?? 0;
  const select = "rounded-md border border-edge bg-ink/40 px-2 py-1 text-sm text-gray-200";

  return (
    <Panel title="Rejections">
      {unavailable ? (
        <p className="text-sm text-gray-500">Rejections are not available on this server.</p>
      ) : (
        <>
          <div className="flex flex-wrap items-center gap-3">
            <select
              aria-label="Filter by application"
              className={select}
              value={appId}
              onChange={(e) => { setAppId(e.target.value); setOffset(0); }}
            >
              <option value="">All applications</option>
              {apps.map((a) => (
                <option key={a.id} value={a.id}>{a.name}</option>
              ))}
            </select>
            <select
              aria-label="Filter by reason"
              className={select}
              value={reason}
              onChange={(e) => { setReason(e.target.value); setOffset(0); }}
            >
              <option value="">All reasons</option>
              {Object.keys(REASON_LABELS).map((r) => (
                <option key={r} value={r}>{REASON_LABELS[r]}</option>
              ))}
            </select>
            <select
              aria-label="Time window"
              className={select}
              value={hours}
              onChange={(e) => { setHours(Number(e.target.value)); setOffset(0); }}
            >
              {WINDOWS.map((w) => (
                <option key={w.hours} value={w.hours}>{w.label}</option>
              ))}
            </select>
            <label className="flex items-center gap-1.5 text-sm text-gray-400">
              <input
                type="checkbox"
                checked={includeErrors}
                onChange={(e) => { setIncludeErrors(e.target.checked); setOffset(0); }}
              />
              Include backend errors
            </label>
          </div>

          {counts.length > 0 && (
            <ul className="flex flex-wrap gap-2" aria-label="Rejections by reason">
              {counts.map(([r, n]) => (
                <li key={r} className="rounded-full border border-edge px-2.5 py-0.5 text-xs text-gray-300">
                  {reasonLabel(r)} <span className="font-mono text-gray-100">{n}</span>
                </li>
              ))}
            </ul>
          )}

          {error && <p className="text-sm text-red-400">{error}</p>}
          {loading ? (
            <p className="text-sm text-gray-500">Loading rejections…</p>
          ) : items.length === 0 ? (
            <p className="text-sm text-gray-500">No rejected requests match.</p>
          ) : (
            <div className="flex flex-col gap-1.5">
              <div className={`${GRID} px-3`}>
                <span className={HEAD}>Time</span>
                <span className={HEAD}>App</span>
                <span className={HEAD}>Reason</span>
                <span className={HEAD}>Model</span>
                <span className={HEAD}>Cost</span>
              </div>
              {items.map((it) => (
                <div
                  key={`${it.application_id}:${it.request_id}`}
                  className={`${GRID} rounded-md border border-edge bg-ink/40 px-3 py-2`}
                  title={it.request_id}
                >
                  <span className="text-xs font-mono text-gray-400">
                    {new Date(it.created_at).toLocaleString()}
                  </span>
                  <span className="truncate text-sm text-gray-100">{it.application_name}</span>
                  <span className="text-sm text-gray-200">
                    <span className="block truncate">
                      {it.status === "error" ? "Backend error" : reasonLabel(it.reason)}
                    </span>
                    {guardLines(it.guard).map((line, i) => (
                      <span key={i} className="block truncate text-xs font-mono text-gray-400">
                        {line}
                      </span>
                    ))}
                  </span>
                  <span className="truncate text-xs font-mono text-gray-400">{it.model}</span>
                  <span className="text-sm font-mono text-gray-200">{formatUsd(it.cost_usd)}</span>
                </div>
              ))}
              <div className="flex items-center justify-between pt-1 text-xs text-gray-500">
                <span>
                  {offset + 1}–{offset + items.length} of {total}
                </span>
                <span className="flex gap-2">
                  <button
                    type="button"
                    disabled={offset === 0}
                    onClick={() => setOffset(Math.max(0, offset - PAGE))}
                    className="rounded border border-edge px-2 py-0.5 disabled:opacity-40"
                  >
                    Newer
                  </button>
                  <button
                    type="button"
                    disabled={offset + PAGE >= total}
                    onClick={() => setOffset(offset + PAGE)}
                    className="rounded border border-edge px-2 py-0.5 disabled:opacity-40"
                  >
                    Older
                  </button>
                </span>
              </div>
            </div>
          )}
        </>
      )}
    </Panel>
  );
}
