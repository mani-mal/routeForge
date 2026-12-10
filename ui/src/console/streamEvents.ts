// Pure helpers for the console decision stream, so event handling is testable
// and an unknown or partial event can never throw.
import type { RejectedEvent, StreamEvent } from "../api";

/** A guard refusal as the request list shows it (content-free). */
export type BlockedRow = RejectedEvent;

/** The `rejected` event for this app, or null for anything else (including a
 *  malformed event: a missing field never throws). */
export function rejectedFor(evt: StreamEvent | null | undefined, appId: string): BlockedRow | null {
  if (!evt || evt.type !== "rejected") return null;
  if (evt.application_id !== appId || !evt.request_id) return null;
  return evt;
}

/** Newest-first, de-duplicated by request id, capped. */
export function addBlocked(prev: BlockedRow[], row: BlockedRow, cap: number): BlockedRow[] {
  return [row, ...prev.filter((r) => r.request_id !== row.request_id)].slice(0, cap);
}
