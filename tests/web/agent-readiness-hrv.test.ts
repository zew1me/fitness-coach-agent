import { describe, expect, it } from "vitest";

import {
  formatRecentHrvSummary,
  formatRecentHrvSummaryFromSlice,
  summarizeHrvTrend,
} from "../../lib/agent/readiness-hrv";

describe("readiness-hrv", () => {
  it("returns null when there are no valid positive HRV readings", () => {
    expect(summarizeHrvTrend([])).toBeNull();
    expect(
      summarizeHrvTrend([
        { log_date: "2026-11-19", hrv_ms: null, sleep_score: 75 },
        { log_date: "2026-11-18", hrv_ms: 0 },
        { log_date: "2026-11-17", hrv_ms: -10 },
        { log_date: "2026-11-16", hrv_ms: Number.NaN },
        { log_date: "2026-02-30", hrv_ms: 55 },
        { log_date: "not-a-date", hrv_ms: 60 },
      ]),
    ).toBeNull();
    expect(formatRecentHrvSummary([])).toBeNull();
  });

  it("warns against reacting to a single-day HRV reading when only one entry exists", () => {
    const summary = summarizeHrvTrend([{ log_date: "2026-05-03", hrv_ms: 48 }]);
    expect(summary).toEqual({
      baselineAvgMs: null,
      baselineCount: 0,
      deltaPct: null,
      latestDate: "2026-05-03",
      latestHrvMs: 48,
      rolling7dAvgMs: 48,
      rolling7dCount: 1,
    });

    const formatted = formatRecentHrvSummary([
      { log_date: "2026-05-03", hrv_ms: 48 },
    ]);
    expect(formatted).toContain("latest 48 ms on 2026-05-03 (1 reading");
    expect(formatted).toContain("do not cut load from single-day noise");
  });

  it("sorts unordered readings, deduplicates same-day entries, and computes 7-day rolling avg without baseline", () => {
    const formatted = formatRecentHrvSummary([
      { log_date: "2026-11-17", hrv_ms: 58 },
      { log_date: "2026-11-19", hrv_ms: 55 },
      { log_date: "2026-11-19", hrv_ms: 99 },
      { log_date: "2026-11-18", hrv_ms: 61 },
    ]);

    expect(formatted).toBe(
      "Recent HRV: 7-day rolling avg 58 ms (3 readings; latest 55 ms on 2026-11-19; no longer-term baseline in context — compare against longer-term baseline before cutting load and ignore single-day noise).",
    );
  });

  it("splits inclusive 7-day rolling window [latest-6d, latest] against older baseline readings", () => {
    const entries = [
      // Inclusive 7-day window: 2026-11-13 through 2026-11-19 (diff 0..6)
      { log_date: "2026-11-19", hrv_ms: 50 },
      { log_date: "2026-11-16", hrv_ms: 54 },
      { log_date: "2026-11-13", hrv_ms: 52 },
      // Older baseline: diff >= 7
      { log_date: "2026-11-12", hrv_ms: 62 },
      { log_date: "2026-11-08", hrv_ms: 66 },
    ];

    const summary = summarizeHrvTrend(entries);
    expect(summary).toEqual({
      baselineAvgMs: 64,
      baselineCount: 2,
      deltaPct: -18.8,
      latestDate: "2026-11-19",
      latestHrvMs: 50,
      rolling7dAvgMs: 52,
      rolling7dCount: 3,
    });

    expect(formatRecentHrvSummary(entries)).toBe(
      "Recent HRV: 7-day rolling avg 52 ms (3 readings; latest 50 ms on 2026-11-19) vs prior baseline 64 ms (2 readings, -18.8%).",
    );
  });

  it("formats positive HRV deltas with a leading plus sign and flags a single reading inside the 7-day window", () => {
    const formatted = formatRecentHrvSummary([
      { log_date: "2026-11-19", hrv_ms: 66 },
      { log_date: "2026-11-10", hrv_ms: 60 },
      { log_date: "2026-11-08", hrv_ms: 60 },
    ]);

    expect(formatted).toBe(
      "Recent HRV: 7-day rolling avg 66 ms (1 reading; latest 66 ms on 2026-11-19) vs prior baseline 60 ms (2 readings, +10%). Only 1 reading in the 7-day window — do not cut load from single-day noise alone.",
    );
  });

  it("extracts HRV summaries defensively from untyped specialist context slices", () => {
    expect(formatRecentHrvSummaryFromSlice(null)).toBeNull();
    expect(formatRecentHrvSummaryFromSlice("invalid")).toBeNull();
    expect(formatRecentHrvSummaryFromSlice({})).toBeNull();
    expect(
      formatRecentHrvSummaryFromSlice({ recent_recovery: "not-an-array" }),
    ).toBeNull();
    expect(
      formatRecentHrvSummaryFromSlice({
        recent_recovery: [
          null,
          { log_date: 123 },
          { log_date: "2026-11-19", hrv_ms: 60 },
        ],
      }),
    ).toContain("latest 60 ms on 2026-11-19");
  });
});
