import type { RecoveryLogContext } from "./types";

const ISO_DATE_PATTERN = /^(\d{4})-(\d{2})-(\d{2})$/;
const MS_PER_DAY = 86_400_000;
// Inclusive 7-day rolling window anchored on the latest reading: [latest - 6d, latest].
const ROLLING_WINDOW_MAX_DAY_DIFF = 6;

type ValidHrvEntry = {
  hrvMs: number;
  logDate: string;
  utcDay: number;
};

export type HrvTrendSummary = {
  baselineAvgMs: number | null;
  baselineCount: number;
  deltaPct: number | null;
  latestDate: string;
  latestHrvMs: number;
  rolling7dAvgMs: number;
  rolling7dCount: number;
};

function parseIsoDateToUtcDay(dateStr: string): number | null {
  const match = ISO_DATE_PATTERN.exec(dateStr);
  if (!match) return null;
  const year = Number(match[1]);
  const month = Number(match[2]);
  const day = Number(match[3]);
  const utcMs = Date.UTC(year, month - 1, day);
  const check = new Date(utcMs);
  if (
    check.getUTCFullYear() !== year ||
    check.getUTCMonth() + 1 !== month ||
    check.getUTCDate() !== day
  ) {
    return null;
  }
  return Math.floor(utcMs / MS_PER_DAY);
}

function roundToOneDecimal(value: number): number {
  const rounded = (Math.sign(value) * Math.round(Math.abs(value) * 10)) / 10;
  return rounded === 0 ? 0 : rounded;
}

function mean(entries: readonly ValidHrvEntry[]): number {
  const sum = entries.reduce((total, entry) => total + entry.hrvMs, 0);
  return sum / entries.length;
}

function isValidHrvValue(value: unknown): value is number {
  return typeof value === "number" && Number.isFinite(value) && value > 0;
}

function extractValidHrvEntries(
  entries: readonly RecoveryLogContext[],
): ValidHrvEntry[] {
  const seenDates = new Set<string>();
  const valid: ValidHrvEntry[] = [];
  for (const entry of entries) {
    if (!isValidHrvValue(entry.hrv_ms) || seenDates.has(entry.log_date)) {
      continue;
    }
    const utcDay = parseIsoDateToUtcDay(entry.log_date);
    if (utcDay === null) continue;
    seenDates.add(entry.log_date);
    valid.push({ hrvMs: entry.hrv_ms, logDate: entry.log_date, utcDay });
  }
  valid.sort((a, b) => b.utcDay - a.utcDay);
  return valid;
}

export function summarizeHrvTrend(
  entries: readonly RecoveryLogContext[],
): HrvTrendSummary | null {
  const valid = extractValidHrvEntries(entries);
  const latest = valid[0];
  if (!latest) return null;

  const recent7d = valid.filter(
    (entry) => latest.utcDay - entry.utcDay <= ROLLING_WINDOW_MAX_DAY_DIFF,
  );
  const baseline = valid.filter(
    (entry) => latest.utcDay - entry.utcDay > ROLLING_WINDOW_MAX_DAY_DIFF,
  );

  const rawRollingAvg = mean(recent7d);
  const rawBaselineAvg = baseline.length > 0 ? mean(baseline) : null;
  const deltaPct =
    rawBaselineAvg !== null
      ? roundToOneDecimal(
          ((rawRollingAvg - rawBaselineAvg) / rawBaselineAvg) * 100,
        )
      : null;

  return {
    baselineAvgMs:
      rawBaselineAvg !== null ? roundToOneDecimal(rawBaselineAvg) : null,
    baselineCount: baseline.length,
    deltaPct,
    latestDate: latest.logDate,
    latestHrvMs: roundToOneDecimal(latest.hrvMs),
    rolling7dAvgMs: roundToOneDecimal(rawRollingAvg),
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
  entries: readonly RecoveryLogContext[],
): string | null {
  const summary = summarizeHrvTrend(entries);
  if (!summary) return null;

  const {
    baselineAvgMs,
    baselineCount,
    deltaPct,
    latestDate,
    latestHrvMs,
    rolling7dAvgMs,
    rolling7dCount,
  } = summary;

  if (baselineAvgMs !== null && deltaPct !== null) {
    const baseLine = `Recent HRV: 7-day rolling avg ${rolling7dAvgMs} ms (${readingCountLabel(rolling7dCount)}; latest ${latestHrvMs} ms on ${latestDate}) vs prior baseline ${baselineAvgMs} ms (${readingCountLabel(baselineCount)}, ${signedPercent(deltaPct)}).`;
    return rolling7dCount === 1
      ? `${baseLine} Only 1 reading in the 7-day window — do not cut load from single-day noise alone.`
      : baseLine;
  }

  if (rolling7dCount === 1) {
    return `Recent HRV: latest ${latestHrvMs} ms on ${latestDate} (1 reading; no 7-day rolling average or longer-term baseline in context — do not cut load from single-day noise).`;
  }

  return `Recent HRV: 7-day rolling avg ${rolling7dAvgMs} ms (${readingCountLabel(rolling7dCount)}; latest ${latestHrvMs} ms on ${latestDate}; no longer-term baseline in context — compare against longer-term baseline before cutting load and ignore single-day noise).`;
}

function isRecoveryLogEntry(value: unknown): value is RecoveryLogContext {
  return (
    typeof value === "object" &&
    value !== null &&
    "log_date" in value &&
    typeof value.log_date === "string"
  );
}

export function formatRecentHrvSummaryFromSlice(
  contextSlice: unknown,
): string | null {
  if (
    typeof contextSlice !== "object" ||
    contextSlice === null ||
    !("recent_recovery" in contextSlice) ||
    !Array.isArray(contextSlice.recent_recovery)
  ) {
    return null;
  }
  return formatRecentHrvSummary(
    contextSlice.recent_recovery.filter(isRecoveryLogEntry),
  );
}
