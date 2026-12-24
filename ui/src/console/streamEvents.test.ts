import { describe, expect, it } from "vitest";
import type { RejectedEvent, StreamEvent } from "../api";
import { addBlocked, rejectedFor } from "./streamEvents";

const rej = (over: Partial<RejectedEvent> = {}): RejectedEvent => ({
  type: "rejected",
  request_id: "r1",
  application_id: "app-a",
  status: "content_blocked",
  ts: "2026-12-24T00:00:00Z",
  content_guard: null,
  ...over,
});

describe("rejectedFor", () => {
  it("returns the rejected event for the matching app", () => {
    const e = rej();
    expect(rejectedFor(e, "app-a")).toBe(e);
  });

  it("returns null for another app", () => {
    expect(rejectedFor(rej(), "app-b")).toBeNull();
  });

  it("returns null for null/undefined events", () => {
    expect(rejectedFor(null, "app-a")).toBeNull();
    expect(rejectedFor(undefined, "app-a")).toBeNull();
  });

  it("returns null for non-rejected event types", () => {
    const e = { type: "request", summary: {} } as unknown as StreamEvent;
    expect(rejectedFor(e, "app-a")).toBeNull();
  });

  it("returns null (never throws) when request_id is missing or empty", () => {
    expect(rejectedFor(rej({ request_id: "" }), "app-a")).toBeNull();
    const partial = { type: "rejected", application_id: "app-a" } as unknown as StreamEvent;
    expect(rejectedFor(partial, "app-a")).toBeNull();
  });
});

describe("addBlocked", () => {
  it("puts the newest row first", () => {
    const out = addBlocked([rej({ request_id: "a" })], rej({ request_id: "b" }), 10);
    expect(out.map((r) => r.request_id)).toEqual(["b", "a"]);
  });

  it("de-duplicates by request id, moving it to the front", () => {
    const prev = [rej({ request_id: "a" }), rej({ request_id: "b" })];
    const out = addBlocked(prev, rej({ request_id: "b", status: "content_guard_unavailable" }), 10);
    expect(out.map((r) => r.request_id)).toEqual(["b", "a"]);
    expect(out[0].status).toBe("content_guard_unavailable");
  });

  it("caps the list, dropping the oldest", () => {
    const prev = [rej({ request_id: "a" }), rej({ request_id: "b" })];
    const out = addBlocked(prev, rej({ request_id: "c" }), 2);
    expect(out.map((r) => r.request_id)).toEqual(["c", "a"]);
  });

  it("works from an empty list and does not mutate the input", () => {
    const prev: RejectedEvent[] = [];
    expect(addBlocked(prev, rej(), 5)).toHaveLength(1);
    expect(prev).toHaveLength(0);
  });

  it("cap 0 yields an empty list", () => {
    expect(addBlocked([], rej(), 0)).toEqual([]);
  });
});
