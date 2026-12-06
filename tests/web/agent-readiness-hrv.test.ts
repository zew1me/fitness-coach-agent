import { describe, expect, it } from "vitest";

import { buildContextSlices } from "../../lib/agent/context-slices";
import {
  formatRecentHrvSummary,
  formatRecentHrvSummaryFromSlice,
  summarizeHrvTrend,
} from "../../lib/agent/readiness-hrv";

import { athleteContextFixture } from "./agent-fixtures";

function establishedBaselineEntries(hrvMs = 64): Array<{
  hrv_ms: number;
  log_date: string;
}> {
  // 7 readings spanning 2026-11-01..2026-11-12 (12 inclusive calendar days) inside [asOf - 34, asOf - 7] for asOfDate=2026-11-19.
  return [
    { log_date: "2026-11-12", hrv_ms: hrvMs },
    { log_date: "2026-11-10", hrv_ms: hrvMs },
    { log_date: "2026-11-08", hrv_ms: hrvMs },
    { log_date: "2026-11-06", hrv_ms: hrvMs },
    { log_date: "2026-11-04", hrv_ms: hrvMs },
    { log_date: "2026-11-02", hrv_ms: hrvMs },
    { log_date: "2026-11-01", hrv_ms: hrvMs },
  ];
}

describe("readiness-hrv", () => {
  it("returns null when there are no valid in-range HRV readings or asOfDate is invalid", () => {
    expect(summarizeHrvTrend([], "2026-11-19")).toBeNull();
    expect(
      summarizeHrvTrend([{ log_date: "2026-11-19", hrv_ms: 55 }], "not-a-date"),
    ).toBeNull();
    expect(
      summarizeHrvTrend([{ log_date: "2026-11-19", hrv_ms: 55 }], "2026-02-29"),
    ).toBeNull();
    expect(
      summarizeHrvTrend(
        [
          { log_date: "2026-11-19", hrv_ms: null, sleep_score: 75 },
          { log_date: "2026-11-18", hrv_ms: 0 },
          { log_date: "2026-11-17", hrv_ms: -10 },
          { log_date: "2026-11-16", hrv_ms: 0.01 },
          { log_date: "2026-11-15", hrv_ms: 500.1 },
          { log_date: "2026-11-14", hrv_ms: 1e308 },
          { log_date: "2026-11-13", hrv_ms: Number.NaN },
          { log_date: "2026-11-13", hrv_ms: Number.POSITIVE_INFINITY },
          { log_date: "2026-02-30", hrv_ms: 55 },
          { log_date: "0000-01-01", hrv_ms: 55 },
          { log_date: "not-a-date", hrv_ms: 60 },
        ],
        "2026-11-19",
      ),
    ).toBeNull();
    expect(formatRecentHrvSummary([], "2026-11-19")).toBeNull();
  });

  it("anchors to asOfDate, excludes future-dated readings, and omits stale/old-only readings", () => {
    // Only readings older than [asOfDate - 6d, asOfDate] -> omitted entirely (no stale "Recent HRV").
    expect(
      summarizeHrvTrend(
        [
          { log_date: "2026-11-12", hrv_ms: 60 },
          { log_date: "2026-10-01", hrv_ms: 62 },
        ],
        "2026-11-19",
      ),
    ).toBeNull();
    expect(
      formatRecentHrvSummary(
        [{ log_date: "2026-06-01", hrv_ms: 60 }],
        "2026-11-19",
      ),
    ).toBeNull();

    // Future-dated readings (> asOfDate) are excluded even when present alongside current readings.
    const summary = summarizeHrvTrend(
      [
        { log_date: "2026-11-21", hrv_ms: 99 },
        { log_date: "2026-11-20", hrv_ms: 95 },
        { log_date: "2026-11-19", hrv_ms: 50 },
        { log_date: "2026-11-17", hrv_ms: 54 },
        { log_date: "2026-11-13", hrv_ms: 52 },
      ],
      "2026-11-19",
    );

    expect(summary).toEqual({
      baselineAvgMs: null,
      baselineCount: 0,
      baselineSpanDays: 0,
      deltaPct: null,
      latestDate: "2026-11-19",
      latestHrvMs: 50,
      rolling7dAvgMs: 52,
      rolling7dCount: 3,
    });
  });

  it("requires at least 3 readings in the 7-day window before emitting a rolling average or % delta", () => {
    const oneReading = summarizeHrvTrend(
      [{ log_date: "2026-11-19", hrv_ms: 48 }, ...establishedBaselineEntries()],
      "2026-11-19",
    );
    expect(oneReading).toEqual({
      baselineAvgMs: 64,
      baselineCount: 7,
      baselineSpanDays: 12,
      deltaPct: null,
      latestDate: "2026-11-19",
      latestHrvMs: 48,
      rolling7dAvgMs: null,
      rolling7dCount: 1,
    });

    const formattedOne = formatRecentHrvSummary(
      [{ log_date: "2026-11-19", hrv_ms: 48 }, ...establishedBaselineEntries()],
      "2026-11-19",
    );
    expect(formattedOne).toBe(
      "Recent HRV: latest 48 ms on 2026-11-19 (1 reading in the last 7 days; prior 28-day baseline 64 ms over 7 readings — insufficient recent readings to establish a 7-day rolling trend; do not cut load on single-day noise).",
    );
    expect(formattedOne).not.toContain("%");

    const formattedTwo = formatRecentHrvSummary(
      [
        { log_date: "2026-11-19", hrv_ms: 48 },
        { log_date: "2026-11-18", hrv_ms: 50 },
      ],
      "2026-11-19",
    );
    expect(formattedTwo).toBe(
      "Recent HRV: latest 48 ms on 2026-11-19 (2 readings in the last 7 days — insufficient recent readings to establish a 7-day rolling trend; do not cut load on single-day noise).",
    );
  });

  it("requires >= 7 baseline readings spanning >= 10 calendar days before emitting baseline avg or % delta", () => {
    const recent3 = [
      { log_date: "2026-11-19", hrv_ms: 45 },
      { log_date: "2026-11-18", hrv_ms: 45 },
      { log_date: "2026-11-17", hrv_ms: 45 },
    ];

    // 1 older row must NEVER produce a misleading -30% delta.
    const oneOlder = formatRecentHrvSummary(
      [...recent3, { log_date: "2026-11-10", hrv_ms: 65 }],
      "2026-11-19",
    );
    expect(oneOlder).toContain("longer-term baseline not yet established");
    expect(oneOlder).not.toContain("%");

    // 6 older rows spanning 20 days -> count < 7 -> no baseline.
    const sixOlder = summarizeHrvTrend(
      [
        ...recent3,
        { log_date: "2026-11-12", hrv_ms: 65 },
        { log_date: "2026-11-08", hrv_ms: 65 },
        { log_date: "2026-11-04", hrv_ms: 65 },
        { log_date: "2026-10-31", hrv_ms: 65 },
        { log_date: "2026-10-27", hrv_ms: 65 },
        { log_date: "2026-10-23", hrv_ms: 65 },
      ],
      "2026-11-19",
    );
    expect(sixOlder?.baselineAvgMs).toBeNull();
    expect(sixOlder?.deltaPct).toBeNull();
    expect(sixOlder?.baselineCount).toBe(6);

    // 7 consecutive older rows spanning only 7 days -> span < 10 -> no baseline.
    const narrowSpan = summarizeHrvTrend(
      [
        ...recent3,
        { log_date: "2026-11-12", hrv_ms: 65 },
        { log_date: "2026-11-11", hrv_ms: 65 },
        { log_date: "2026-11-10", hrv_ms: 65 },
        { log_date: "2026-11-09", hrv_ms: 65 },
        { log_date: "2026-11-08", hrv_ms: 65 },
        { log_date: "2026-11-07", hrv_ms: 65 },
        { log_date: "2026-11-06", hrv_ms: 65 },
      ],
      "2026-11-19",
    );
    expect(narrowSpan?.baselineCount).toBe(7);
    expect(narrowSpan?.baselineSpanDays).toBe(7);
    expect(narrowSpan?.baselineAvgMs).toBeNull();
    expect(narrowSpan?.deltaPct).toBeNull();

    // Readings older than [asOfDate - 34d] (e.g. 2026-10-15 for 2026-11-19) are excluded from the 28-day baseline.
    const withStaleBaseline = summarizeHrvTrend(
      [
        ...recent3,
        { log_date: "2026-11-12", hrv_ms: 65 },
        { log_date: "2026-11-10", hrv_ms: 65 },
        { log_date: "2026-11-08", hrv_ms: 65 },
        { log_date: "2026-11-06", hrv_ms: 65 },
        { log_date: "2026-11-04", hrv_ms: 65 },
        { log_date: "2026-11-02", hrv_ms: 65 },
        { log_date: "2026-10-15", hrv_ms: 90 }, // 35 days before 2026-11-19 -> outside 28-day baseline window
      ],
      "2026-11-19",
    );
    expect(withStaleBaseline?.baselineCount).toBe(6);
    expect(withStaleBaseline?.baselineAvgMs).toBeNull();
  });

  it("computes 7-day rolling avg vs established 28-day baseline and formats negative and positive deltas", () => {
    const declining = [
      { log_date: "2026-11-19", hrv_ms: 50 },
      { log_date: "2026-11-16", hrv_ms: 54 },
      { log_date: "2026-11-13", hrv_ms: 52 },
      ...establishedBaselineEntries(64),
    ];

    expect(summarizeHrvTrend(declining, "2026-11-19")).toEqual({
      baselineAvgMs: 64,
      baselineCount: 7,
      baselineSpanDays: 12,
      deltaPct: -18.8,
      latestDate: "2026-11-19",
      latestHrvMs: 50,
      rolling7dAvgMs: 52,
      rolling7dCount: 3,
    });
    expect(formatRecentHrvSummary(declining, "2026-11-19")).toBe(
      "Recent HRV: 7-day rolling avg 52 ms (3 readings; latest 50 ms on 2026-11-19) vs prior 28-day baseline 64 ms (7 readings over 12 days, -18.8%).",
    );

    const rising = [
      { log_date: "2026-11-19", hrv_ms: 66 },
      { log_date: "2026-11-18", hrv_ms: 66 },
      { log_date: "2026-11-17", hrv_ms: 66 },
      ...establishedBaselineEntries(60),
    ];
    expect(formatRecentHrvSummary(rising, "2026-11-19")).toBe(
      "Recent HRV: 7-day rolling avg 66 ms (3 readings; latest 66 ms on 2026-11-19) vs prior 28-day baseline 60 ms (7 readings over 12 days, +10%).",
    );
  });

  it("falls back to a valid duplicate when the first same-day entry is invalid, and keeps the first valid entry", () => {
    const summary = summarizeHrvTrend(
      [
        { log_date: "2026-11-19", hrv_ms: null },
        { log_date: "2026-11-19", hrv_ms: 1e308 },
        { log_date: "2026-11-19", hrv_ms: 55 },
        { log_date: "2026-11-19", hrv_ms: 99 },
        { log_date: "2026-11-18", hrv_ms: 0.01 },
        { log_date: "2026-11-18", hrv_ms: 61 },
        { log_date: "2026-11-17", hrv_ms: 58 },
      ],
      "2026-11-19",
    );

    expect(summary).toEqual({
      baselineAvgMs: null,
      baselineCount: 0,
      baselineSpanDays: 0,
      deltaPct: null,
      latestDate: "2026-11-19",
      latestHrvMs: 55,
      rolling7dAvgMs: 58,
      rolling7dCount: 3,
    });
  });

  it("handles leap days, DST transition dates, early years (0001-0099), and plausible HRV boundary values", () => {
    // Leap day 2024-02-29 inside [2024-02-25..2024-03-02].
    const leap = summarizeHrvTrend(
      [
        { log_date: "2024-03-02", hrv_ms: 50 },
        { log_date: "2024-02-29", hrv_ms: 53 },
        { log_date: "2024-02-25", hrv_ms: 56 }, // diff = 6 days (inclusive)
        { log_date: "2024-02-24", hrv_ms: 70 }, // diff = 7 days (baseline)
      ],
      "2024-03-02",
    );
    expect(leap?.rolling7dCount).toBe(3);
    expect(leap?.rolling7dAvgMs).toBe(53);
    expect(leap?.baselineCount).toBe(1);

    // US DST spring-forward (2026-03-08) and fall-back (2026-11-01) preserve exact UTC calendar-day diffs.
    const dst = summarizeHrvTrend(
      [
        { log_date: "2026-03-10", hrv_ms: 50 },
        { log_date: "2026-03-08", hrv_ms: 54 },
        { log_date: "2026-03-04", hrv_ms: 52 }, // diff = 6 days
        { log_date: "2026-03-03", hrv_ms: 65 }, // diff = 7 days
      ],
      "2026-03-10",
    );
    expect(dst?.rolling7dCount).toBe(3);
    expect(dst?.baselineCount).toBe(1);

    // Years 0001-0099 are NOT remapped to 1900-1999 by setUTCFullYear.
    expect(
      summarizeHrvTrend(
        [
          { log_date: "0050-05-10", hrv_ms: 60 },
          { log_date: "0050-02-29", hrv_ms: 60 }, // invalid non-leap date in year 50
        ],
        "1950-05-10",
      ),
    ).toBeNull();
    expect(
      summarizeHrvTrend([{ log_date: "0050-05-10", hrv_ms: 60 }], "0050-05-10")
        ?.latestDate,
    ).toBe("0050-05-10");

    // Plausible boundary values [1, 500] are accepted and finite.
    const boundaries = summarizeHrvTrend(
      [
        { log_date: "2026-11-19", hrv_ms: 1 },
        { log_date: "2026-11-18", hrv_ms: 500 },
        { log_date: "2026-11-17", hrv_ms: 250 },
      ],
      "2026-11-19",
    );
    expect(boundaries?.rolling7dAvgMs).toBe(250.3);
  });

  it("extracts HRV summaries defensively from untyped and built specialist context slices", () => {
    expect(formatRecentHrvSummaryFromSlice(null, "2026-11-19")).toBeNull();
    expect(formatRecentHrvSummaryFromSlice("invalid", "2026-11-19")).toBeNull();
    expect(formatRecentHrvSummaryFromSlice({}, "2026-11-19")).toBeNull();
    expect(
      formatRecentHrvSummaryFromSlice(
        { recent_recovery: "not-an-array" },
        "2026-11-19",
      ),
    ).toBeNull();
    expect(
      formatRecentHrvSummaryFromSlice(
        {
          recent_recovery: [
            null,
            { log_date: 123 },
            { log_date: "2026-11-19", hrv_ms: 60 },
          ],
        },
        "2026-11-19",
      ),
    ).toContain("latest 60 ms on 2026-11-19");

    const slices = buildContextSlices({
      ...athleteContextFixture,
      hrv_history: [
        { log_date: "2026-11-19", hrv_ms: 50 },
        { log_date: "2026-11-18", hrv_ms: 52 },
        { log_date: "2026-11-17", hrv_ms: 54 },
        ...establishedBaselineEntries(64),
      ],
      recent_recovery: [{ log_date: "2026-11-19", hrv_ms: 50 }],
    });
    expect(formatRecentHrvSummaryFromSlice(slices.recovery, "2026-11-19")).toBe(
      "Recent HRV: 7-day rolling avg 52 ms (3 readings; latest 50 ms on 2026-11-19) vs prior 28-day baseline 64 ms (7 readings over 12 days, -18.8%).",
    );
  });
});
