// Trajectories section (B72 step 4) — an agent's task, added back up. Each
// row is one trajectory: the outcome rows sharing one trajectory key (the
// app-scoped hash of the client's `x-routeforge-trajectory` id). Click a row
// for the detail drawer over the same window: cost, calls, model switches and
// why, re-sent and cached prompt tokens, placement tightenings, what the next
// call inherits, and the per-call timeline.
// Content-free: entity TYPES only, never values. There is no stream for
// trajectories, so the list loads on open and on an explicit Refresh — no
// polling loop.
import { useCallback, useEffect, useRef, useState } from "react";
import type { ReactNode } from "react";
import { adminApi } from "../../api";
import type { TrajectoryDetail, TrajectoryListItem } from "../../api";
import { Panel, formatMs, formatUsd } from "../../components/common";
import { stamp } from "../../admin/models/format";
import { cachedShare, duration, inheritLine, listWindow, mergePage, shortKey, switchCauseLabel, switchesLine, tokens } from "../trajectories";
import type { ListWindow } from "../trajectories";

const WINDOWS: { hours: number; label: string }[] = [
  { hours: 24, label: "Last 24 hours" },
  { hours: 24 * 7, label: "Last 7 days" },
  { hours: 24 * 30, label: "Last 30 days" },
];
const PAGE = 50;
const SELECT =
  "bg-ink border border-edge rounded-md px-2 py-1.5 text-sm text-gray-100 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent";
const BTN =
  "px-3 py-1.5 text-sm rounded-md border border-edge text-gray-200 hover:border-accent hover:text-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent disabled:opacity-50";
const HEAD = "text-[11px] font-display font-semibold uppercase tracking-[0.12em] text-gray-500";
const GRID = "grid grid-cols-[110px_minmax(150px,1fr)_60px_90px_70px_80px] items-center gap-3";

function Fact({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div className="flex flex-col gap-0.5 border-b border-edge pb-2">
      <dt className={HEAD}>{label}</dt>
      <dd className="text-sm text-gray-50">{children}</dd>
    </div>
  );
}

function Drawer({
  appId,
  trajectoryKey,
  window: win,
  onClose,
}: {
  appId: string;
  trajectoryKey: string;
  window: ListWindow;
  onClose: () => void;
}) {
  const [detail, setDetail] = useState<TrajectoryDetail | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [offset, setOffset] = useState(0);
  const closeRef = useRef<HTMLButtonElement>(null);

  // Move focus into the drawer when it opens (it is modal).
  useEffect(() => {
    closeRef.current?.focus();
  }, [trajectoryKey]);
  useEffect(() => setOffset(0), [trajectoryKey, win]);

  useEffect(() => {
    let cancelled = false;
    setDetail(null);
    setError(null);
    // The list row's window, so the drawer summarises the same calls.
    adminApi
      .trajectory(appId, trajectoryKey, { since: win.since, until: win.until, offset })
      .then((d) => !cancelled && setDetail(d))
      .catch((e) => !cancelled && setError(String(e?.message ?? e)));
    return () => {
      cancelled = true;
    };
  }, [appId, trajectoryKey, win, offset]);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => e.key === "Escape" && onClose();
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);

  const s = detail?.summary;
  const share = s ? cachedShare(s.cached_prompt_tokens, s.prompt_tokens) : null;
  return (
    <aside
      role="dialog"
      aria-modal="true"
      aria-label={`Trajectory ${shortKey(trajectoryKey)}`}
      className="fixed inset-y-0 right-0 z-40 w-full max-w-xl overflow-y-auto border-l border-edge bg-panel p-4 shadow-2xl"
    >
      <div className="mb-3 flex items-center justify-between gap-2">
        <h2 className="font-display text-sm font-semibold text-gray-50">
          Trajectory <span className="font-mono">{shortKey(trajectoryKey)}</span>
        </h2>
        <button ref={closeRef} className={BTN} onClick={onClose}>
          Close
        </button>
      </div>
      {error && <p className="text-sm text-red-300">Could not load: {error}</p>}
      {!detail && !error && <p className="text-sm text-gray-400">Loading…</p>}
      {s && detail && (
        <>
          {s.anonymous && (
            <p className="mb-3 text-xs text-amber-200">
              The anonymous envelope: every call of this application that sent no usable trajectory id under
              <span className="font-mono"> sticky</span>. Unrelated calls are mixed here.
            </p>
          )}
          <p className="mb-3 text-xs text-gray-400">
            Calls from {stamp(detail.since ?? win.since)} to {stamp(detail.until)} — the list's window.
          </p>
          {(detail.truncated || detail.offset > 0) && (
            <div className="mb-3 flex items-center gap-2 text-xs text-amber-200">
              <span>
                Summarising {s.calls} calls{detail.offset > 0 ? `, ${detail.offset} newer calls skipped` : " (the newest)"}
                {detail.truncated ? "; older calls exist." : "."}
              </span>
              {detail.offset > 0 && (
                <button className={BTN} onClick={() => setOffset(0)}>
                  Newest
                </button>
              )}
              {detail.next_offset !== null && (
                <button className={BTN} onClick={() => setOffset(detail.next_offset ?? 0)}>
                  Older calls
                </button>
              )}
            </div>
          )}
          <dl className="grid grid-cols-2 gap-3">
            <Fact label="Calls">
              {s.calls} <span className="text-gray-400">({s.served} served{s.semantic_cache_hits ? `, ${s.semantic_cache_hits} semantic-cache hits` : ""})</span>
            </Fact>
            <Fact label="Cost">{formatUsd(s.cost_usd)}</Fact>
            <Fact label="Latency (total / mean / max)">
              {formatMs(s.latency_ms_total)} / {formatMs(s.latency_ms_mean)} / {formatMs(s.latency_ms_max)}
            </Fact>
            <Fact label="First → last seen">
              {s.first_seen ? stamp(s.first_seen) : "–"} · {duration(s.duration_s)}
            </Fact>
            <Fact label="Prompt / completion tokens">
              {tokens(s.prompt_tokens)} / {tokens(s.completion_tokens)}
            </Fact>
            <Fact label="Re-sent prompt tokens (estimate)">
              {tokens(s.resent_prompt_tokens_estimate)}
              <span className="block text-xs text-gray-400">assumes each call extends the previous one</span>
            </Fact>
            <Fact label="Cached prompt tokens">
              {s.cached_prompt_tokens === null ? (
                "not reported by the endpoints"
              ) : (
                <>
                  {tokens(s.cached_prompt_tokens)}
                  {share !== null && <span className="text-gray-400"> ({(share * 100).toFixed(1)}% of prompt)</span>}
                  <span className="block text-xs text-gray-400">
                    {s.cache_reported_calls} calls reported · {tokens(s.uncached_resent_tokens)} re-sent but not cached
                  </span>
                </>
              )}
            </Fact>
            <Fact label="Model switches">{switchesLine(s)}</Fact>
            <Fact label="On-prem only calls">{s.onprem_only_calls}</Fact>
            <Fact label="Next call inherits">
              <span className="font-mono">
                {inheritLine(detail.envelope.inherit_scope, detail.envelope.next_call_inherits)}
              </span>
              <span className="block text-xs text-gray-400">
                trajectory_mode <span className="font-mono">{detail.envelope.trajectory_mode}</span>
              </span>
            </Fact>
            <Fact label="This trajectory's own envelope">
              {detail.envelope.live_entity_types.length === 0 ? (
                "empty"
              ) : (
                <>
                  <span className="font-mono">{detail.envelope.live_entity_types.join(", ")}</span>
                  {detail.envelope.expires_at && (
                    <span className="block text-xs text-gray-400">until {stamp(detail.envelope.expires_at)}</span>
                  )}
                </>
              )}
            </Fact>
          </dl>

          <h3 className={`mt-4 mb-1 ${HEAD}`}>Models</h3>
          <ul className="text-sm text-gray-100">
            {s.models.length === 0 && <li className="text-gray-400">No model served a call.</li>}
            {s.models.map((m) => (
              <li key={m.model} className="flex justify-between gap-2 font-mono">
                <span className="truncate">{m.model}</span>
                <span className="shrink-0">
                  {m.calls} · {formatUsd(m.cost_usd)}
                </span>
              </li>
            ))}
          </ul>

          {s.switches.length > 0 && (
            <>
              <h3 className={`mt-4 mb-1 ${HEAD}`}>Switches</h3>
              <ul className="text-sm text-gray-100">
                {s.switches.map((w) => (
                  <li key={w.request_id} className="flex flex-col">
                    <span className="font-mono">
                      {w.from} → {w.to}
                    </span>
                    <span className="text-xs text-gray-400">
                      {stamp(w.ts)} · {switchCauseLabel(w.cause)}
                    </span>
                  </li>
                ))}
              </ul>
            </>
          )}

          {(s.placement_tightenings.length > 0 || s.inherited_calls > 0) && (
            <>
              <h3 className={`mt-4 mb-1 ${HEAD}`}>Placement tightenings</h3>
              <ul className="text-sm text-gray-100">
                {s.placement_tightenings.map((p) => (
                  <li key={p.request_id}>
                    <span className="font-mono">{p.raised_to}</span>
                    <span className="text-gray-400"> by {p.raised_by.join(", ") || "rule"} · {stamp(p.ts)}</span>
                  </li>
                ))}
                {s.inherited_calls > 0 && (
                  <li className="text-gray-300">
                    {s.inherited_calls} calls inherited <span className="font-mono">{s.inherited_entity_types.join(", ")}</span> from
                    the envelope
                  </li>
                )}
              </ul>
            </>
          )}

          <h3 className={`mt-4 mb-1 ${HEAD}`}>Calls</h3>
          <table className="w-full text-xs text-gray-200">
            <thead>
              <tr className="text-left text-gray-500">
                <th className="py-1 pr-2 font-normal">Time</th>
                <th className="py-1 pr-2 font-normal">Status</th>
                <th className="py-1 pr-2 font-normal">Model</th>
                <th className="py-1 pr-2 font-normal text-right">Prompt</th>
                <th className="py-1 pr-2 font-normal text-right">Cost</th>
              </tr>
            </thead>
            <tbody>
              {detail.calls.map((c) => (
                <tr key={c.request_id} className="border-t border-edge">
                  <td className="py-1 pr-2">{stamp(c.ts)}</td>
                  <td className="py-1 pr-2">
                    {c.status}
                    {c.cache_hit ? " · cache" : ""}
                    {c.onprem_only ? " · on-prem" : ""}
                    {c.inherited ? " · inherited" : ""}
                  </td>
                  <td className="py-1 pr-2 font-mono truncate max-w-[160px]">{c.chosen ?? "–"}</td>
                  <td className="py-1 pr-2 text-right font-mono">{tokens(c.prompt_tokens)}</td>
                  <td className="py-1 pr-2 text-right font-mono">{formatUsd(c.cost_usd)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </>
      )}
    </aside>
  );
}

export function TrajectoriesSection({ appId }: { appId: string }) {
  const [hours, setHours] = useState(24 * 7);
  const [rows, setRows] = useState<TrajectoryListItem[]>([]);
  const [nextOffset, setNextOffset] = useState<number | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [selected, setSelected] = useState<string | null>(null);
  // The first page's window, pinned so Load more and the drawer cover exactly
  // the same calls; Refresh and a window change start a fresh one.
  const [win, setWin] = useState<ListWindow | null>(null);

  const load = useCallback(
    (offset: number, pinned: ListWindow | null) => {
      setLoading(true);
      setError(null);
      const w = listWindow(offset === 0 ? null : pinned, hours, Date.now());
      adminApi
        .trajectories(appId, { since: w.since, until: w.until, limit: PAGE, offset })
        .then((page) => {
          setWin({ since: page.since, until: page.until });
          setRows((prev) => (offset === 0 ? page.trajectories : mergePage(prev, page.trajectories)));
          setNextOffset(page.next_offset);
        })
        .catch((e) => setError(String(e?.message ?? e)))
        .finally(() => setLoading(false));
    },
    [appId, hours],
  );

  useEffect(() => {
    setSelected(null);
    load(0, null);
  }, [load]);

  const closeDrawer = useCallback(() => setSelected(null), []);

  return (
    <Panel
      title="Trajectories"
      right={
        <div className="flex items-center gap-2">
          <select aria-label="Window" className={SELECT} value={hours} onChange={(e) => setHours(Number(e.target.value))}>
            {WINDOWS.map((w) => (
              <option key={w.hours} value={w.hours}>
                {w.label}
              </option>
            ))}
          </select>
          <button className={BTN} onClick={() => load(0, null)} disabled={loading}>
            Refresh
          </button>
        </div>
      }
    >
      <p className="text-xs text-gray-400">
        An agent's task across its calls: calls sharing one <span className="font-mono">x-routeforge-trajectory</span> id
        (the app's <span className="font-mono">trajectory_mode</span> must be <span className="font-mono">header</span> or{" "}
        <span className="font-mono">sticky</span>). Figures cover the chosen window; open a row for the whole trajectory.
      </p>
      {error && <p className="text-sm text-red-300">Could not load trajectories: {error}</p>}
      {!error && rows.length === 0 && !loading && (
        <p className="text-sm text-gray-400">No trajectories in this window.</p>
      )}
      {rows.length > 0 && (
        <div className="flex flex-col">
          <div className={`${GRID} ${HEAD} pb-1 border-b border-edge`}>
            <span>Trajectory</span>
            <span>Last seen</span>
            <span className="text-right">Calls</span>
            <span className="text-right">Cost</span>
            <span className="text-right">Models</span>
            <span className="text-right">On-prem</span>
          </div>
          {rows.map((t) => (
            <button
              key={t.trajectory_key}
              onClick={() => setSelected(t.trajectory_key)}
              className={`${GRID} py-1.5 text-sm text-left border-b border-edge hover:bg-ink/60 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent ${
                selected === t.trajectory_key ? "bg-ink/60" : ""
              }`}
            >
              <span className="font-mono text-gray-100 truncate">{shortKey(t.trajectory_key)}</span>
              <span className="text-gray-300 truncate">{stamp(t.last_seen)}</span>
              <span className="text-right font-mono text-gray-100">{t.calls}</span>
              <span className="text-right font-mono text-gray-100">{formatUsd(t.cost_usd)}</span>
              <span className="text-right font-mono text-gray-100">{t.models_used}</span>
              <span className="text-right font-mono text-gray-100">
                {t.onprem_only_calls}
                {t.placement_raised_calls > 0 ? " ↑" : ""}
              </span>
            </button>
          ))}
          {nextOffset !== null && (
            <button className={`${BTN} mt-2 self-start`} onClick={() => load(nextOffset, win)} disabled={loading}>
              Load more
            </button>
          )}
        </div>
      )}
      {selected && win && <Drawer appId={appId} trajectoryKey={selected} window={win} onClose={closeDrawer} />}
    </Panel>
  );
}
