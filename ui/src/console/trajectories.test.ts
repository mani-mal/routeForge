import { describe, expect, it } from "vitest";
import type { TrajectoryListItem } from "../api";
import { cachedShare, duration, mergePage, shortKey, switchCauseLabel, switchesLine, tokens } from "./trajectories";

function item(key: string): TrajectoryListItem {
  return {
    trajectory_key: key, anonymous: key === "-", first_seen: "", last_seen: "", calls: 1, served: 1,
    cost_usd: 0, latency_ms_total: 0, prompt_tokens: 0, completion_tokens: 0, cached_prompt_tokens: null,
    models_used: 1, onprem_only_calls: 0, placement_raised_calls: 0,
  };
}

describe("shortKey", () => {
  it("shortens a hash and names the anonymous envelope", () => {
    expect(shortKey("0123456789abcdef0123456789abcdef")).toBe("01234567");
    expect(shortKey("-")).toBe("anonymous (sticky)");
  });
});

describe("switchesLine", () => {
  it("none when there were no switches", () => {
    expect(switchesLine({ model_switches: 0, switches_by_cause: {} })).toBe("none");
  });
  it("lists causes in a fixed order", () => {
    expect(switchesLine({ model_switches: 4, switches_by_cause: { score: 1, policy: 3 } })).toBe("3 policy · 1 score");
  });
});

describe("switchCauseLabel", () => {
  it("labels known causes and passes unknown ones through", () => {
    expect(switchCauseLabel("failover")).toBe("failover (previous model failed)");
    expect(switchCauseLabel("new_cause")).toBe("new_cause");
  });
});

describe("cachedShare", () => {
  it("is null when nothing was reported", () => {
    expect(cachedShare(null, 1000)).toBeNull();
    expect(cachedShare(0, 0)).toBeNull();
  });
  it("is a share when reported, including 0", () => {
    expect(cachedShare(0, 1000)).toBe(0);
    expect(cachedShare(250, 1000)).toBe(0.25);
  });
});

describe("duration / tokens", () => {
  it("formats", () => {
    expect(duration(null)).toBe("–");
    expect(duration(42)).toBe("42 s");
    expect(duration(600)).toBe("10 min");
    expect(duration(5400)).toBe("1.5 h");
    expect(tokens(null)).toBe("–");
    expect(tokens(1234567)).toBe("1,234,567");
  });
});

describe("mergePage", () => {
  it("appends without duplicating a key", () => {
    const merged = mergePage([item("a"), item("b")], [item("b"), item("c")]);
    expect(merged.map((t) => t.trajectory_key)).toEqual(["a", "b", "c"]);
  });
});
