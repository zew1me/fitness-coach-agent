import type { HrvHistoryEntry, RecoveryLogContext } from "./types";

const ISO_DATE_PATTERN = /^(\d{4})-(\d{2})-(\d{2})$/;
const MS_PER_DAY = 86_400_000;

// Inclusive 7-day rolling window anchored on athlete-local asOfDate: [asOfDate - 6d, asOfDate].
const ROLLING_WINDOW_MAX_DAY_DIFF = 6;
// Prior 28-day baseline window strictly before the 7-day window: [asOfDate - 34d, asOfDate - 7d].
const BASELINE_WINDOW_MIN_DAY_DIFF = 7;
const BASELINE_WINDOW_MAX_DAY_DIFF = 34;

// Minimum sample gates prevent single-day noise or 1-2 older rows from emitting a trend or % delta.
const MIN_ROLLING_7D_READINGS = 3;
const MIN_BASELINE_READINGS = 7;
// Inclusive calendar days spanned from oldest to newest baseline reading (e.g. Nov 1..Nov 10 = 10 days).
const MIN_BASELINE_SPAN_DAYS = 10;

// Physiological RMSSD bounds in ms; filters corrupt extremes (e.g. 0.01 or 1e308) before averaging.
const MIN_PLAUSIBLE_HRV_MS = 1;
const MAX_PLAUSIBLE_HRV_MS = 500;

type HrvLogEntry = RecoveryLogContext | HrvHistoryEntry;

type ValidHrvEntry = {
  hrvMs: number;
  logDate: string;
  utcDay: number;
};

export type HrvTrendSummary = {
  baselineAvgMs: number | null;
  baselineCount: number;
  baselineSpanDays: number;
  deltaPct: number | null;
  latestDate: string;
  latestHrvMs: number;
  rolling7dAvgMs: number | null;
  rolling7dCount: number;
};

function isCalendarDateMatch(
  date: Date,
  year: number,
  month: number,
  day: number,
): boolean {
  return (
    date.getUTCFullYear() === year &&
    date.getUTCMonth() + 1 === month &&
    date.getUTCDate() === day
  );
}

function parseIsoDateToUtcDay(dateStr: string): number | null {
  const match = ISO_DATE_PATTERN.exec(dateStr);
  if (!match) return null;
  const year = Number(match[1]);
  const month = Number(match[2]);
  const day = Number(match[3]);
  if (year < 1) return null;
  // setUTCFullYear avoids Date.UTC's 0..99 -> 1900..1999 remapping while keeping UTC midnight exact.
  const check = new Date(0);
  check.setUTCFullYear(year, month - 1, day);
  if (!isCalendarDateMatch(check, year, month, day)) {
    return null;
  }
  return Math.floor(check.getTime() / MS_PER_DAY);
}

function roundToOneDecimal(value: number): number {
  const rounded = (Math.sign(value) * Math.round(Math.abs(value) * 10)) / 10;
  return rounded === 0 ? 0 : rounded;
}

function mean(entries: readonly ValidHrvEntry[]): number | null {
  if (entries.length === 0) return null;
  const sum = entries.reduce((total, entry) => total + entry.hrvMs, 0);
  const average = sum / entries.length;
  return Number.isFinite(average) ? average : null;
}

function isValidHrvValue(value: unknown): value is number {
  return (
    typeof value === "number" &&
    Number.isFinite(value) &&
    value >= MIN_PLAUSIBLE_HRV_MS &&
    value <= MAX_PLAUSIBLE_HRV_MS
  );
}

function extractValidHrvEntries(
  entries: readonly HrvLogEntry[],
  asOfUtcDay: number,
): ValidHrvEntry[] {
  const seenDates = new Set<string>();
  const valid: ValidHrvEntry[] = [];
  for (const entry of entries) {
    if (!isValidHrvValue(entry.hrv_ms) || seenDates.has(entry.log_date)) {
      continue;
    }
    const utcDay = parseIsoDateToUtcDay(entry.log_date);
    if (utcDay === null) continue;
    const dayDiff = asOfUtcDay - utcDay;
    if (dayDiff < 0 || dayDiff > BASELINE_WINDOW_MAX_DAY_DIFF) {
      continue;
    }
    seenDates.add(entry.log_date);
    valid.push({ hrvMs: entry.hrv_ms, logDate: entry.log_date, utcDay });
  }
  valid.sort((a, b) => b.utcDay - a.utcDay);
  return valid;
}

function computeBaselineSpanDays(baseline: readonly ValidHrvEntry[]): number {
  const newest = baseline[0];
  const oldest = baseline.at(-1);
  if (!newest || !oldest) return 0;
  return newest.utcDay - oldest.utcDay + 1;
}

function computeDeltaPct(
  rawRollingAvg: number | null,
  rawBaselineAvg: number | null,
): number | null {
  if (
    rawRollingAvg === null ||
    rawBaselineAvg === null ||
    rawBaselineAvg <= 0
  ) {
    return null;
  }
  const rawDelta = ((rawRollingAvg - rawBaselineAvg) / rawBaselineAvg) * 100;
  if (!Number.isFinite(rawDelta)) return null;
  const rounded = roundToOneDecimal(rawDelta);
  return Number.isFinite(rounded) ? rounded : null;
}

function roundFiniteOrNull(value: number | null): number | null {
  if (value === null || !Number.isFinite(value)) return null;
  const rounded = roundToOneDecimal(value);
  return Number.isFinite(rounded) ? rounded : null;
}

function computeBaselineStats(baseline: readonly ValidHrvEntry[]): {
  rawBaselineAvg: number | null;
  spanDays: number;
} {
  const spanDays = computeBaselineSpanDays(baseline);
  const established =
    baseline.length >= MIN_BASELINE_READINGS &&
    spanDays >= MIN_BASELINE_SPAN_DAYS;
  return {
    rawBaselineAvg: established ? mean(baseline) : null,
    spanDays,
  };
}

export function summarizeHrvTrend(
  entries: readonly HrvLogEntry[],
  asOfDate: string,
): HrvTrendSummary | null {
  const asOfUtcDay = parseIsoDateToUtcDay(asOfDate);
  if (asOfUtcDay === null) return null;

  const valid = extractValidHrvEntries(entries, asOfUtcDay);
  const recent7d = valid.filter(
    (entry) => asOfUtcDay - entry.utcDay <= ROLLING_WINDOW_MAX_DAY_DIFF,
  );
  const latest = recent7d[0];
  if (!latest) return null;

  const latestHrvMs = roundFiniteOrNull(latest.hrvMs);
  if (latestHrvMs === null) return null;

  const baseline = valid.filter(
    (entry) => asOfUtcDay - entry.utcDay >= BASELINE_WINDOW_MIN_DAY_DIFF,
  );
  const rawRollingAvg =
    recent7d.length >= MIN_ROLLING_7D_READINGS ? mean(recent7d) : null;
  const { rawBaselineAvg, spanDays } = computeBaselineStats(baseline);

  return {
    baselineAvgMs: roundFiniteOrNull(rawBaselineAvg),
    baselineCount: baseline.length,
    baselineSpanDays: spanDays,
    deltaPct: computeDeltaPct(rawRollingAvg, rawBaselineAvg),
    latestDate: latest.logDate,
    latestHrvMs,
    rolling7dAvgMs: roundFiniteOrNull(rawRollingAvg),
    rolling7dCount: recent7d.length,
  };
}

function readingCountLabel(count: number): string {
  return count === 1 ? "1 reading" : `${count} readings`;
}

function signedPercent(value: number): string {
  return value > 0 ? `+${value}%` : `${value}%`;
}

export function formatRecentHrvSummary(
  entries: readonly HrvLogEntry[],
  asOfDate: string,
): string | null {
  const summary = summarizeHrvTrend(entries, asOfDate);
  if (!summary) return null;

  const {
    baselineAvgMs,
    baselineCount,
    baselineSpanDays,
    deltaPct,
    latestDate,
    latestHrvMs,
    rolling7dAvgMs,
    rolling7dCount,
  } = summary;

  if (rolling7dAvgMs === null) {
    const baselineNote =
      baselineAvgMs !== null
        ? `; prior 28-day baseline ${baselineAvgMs} ms over ${readingCountLabel(baselineCount)}`
        : "";
    return `Recent HRV: latest ${latestHrvMs} ms on ${latestDate} (${readingCountLabel(rolling7dCount)} in the last 7 days${baselineNote} — insufficient recent readings to establish a 7-day rolling trend; do not cut load on single-day noise).`;
  }

  if (baselineAvgMs !== null && deltaPct !== null) {
    return `Recent HRV: 7-day rolling avg ${rolling7dAvgMs} ms (${readingCountLabel(rolling7dCount)}; latest ${latestHrvMs} ms on ${latestDate}) vs prior 28-day baseline ${baselineAvgMs} ms (${readingCountLabel(baselineCount)} over ${baselineSpanDays} days, ${signedPercent(deltaPct)}).`;
  }

  return `Recent HRV: 7-day rolling avg ${rolling7dAvgMs} ms (${readingCountLabel(rolling7dCount)}; latest ${latestHrvMs} ms on ${latestDate}; longer-term baseline not yet established — do not cut load from HRV alone without an established baseline).`;
}

function isHrvLogEntry(value: unknown): value is HrvLogEntry {
  return (
    typeof value === "object" &&
    value !== null &&
    "log_date" in value &&
    typeof value.log_date === "string"
  );
}

function extractEntriesFromField(
  slice: Record<string, unknown>,
  key: string,
): HrvLogEntry[] {
  const field = slice[key];
  if (!Array.isArray(field)) return [];
  return field.filter(isHrvLogEntry);
}

export function formatRecentHrvSummaryFromSlice(
  contextSlice: unknown,
  asOfDate: string,
): string | null {
  if (typeof contextSlice !== "object" || contextSlice === null) {
    return null;
  }
  const slice = contextSlice as Record<string, unknown>;
  const combined = [
    ...extractEntriesFromField(slice, "hrv_history"),
    ...extractEntriesFromField(slice, "recent_recovery"),
  ];
  if (combined.length === 0) return null;
  return formatRecentHrvSummary(combined, asOfDate);
}
