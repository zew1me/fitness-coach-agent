/**
 * The athlete's "today", resolved from the browser timezone the client sends.
 * Shared by the prompt builders and the orchestrator so every model stage of a
 * turn agrees on which date it is (coaching-memory expiry included).
 */
export function browserTimeContext(timeZone?: string): {
  date: string;
  timeZone: string;
} {
  let resolvedTimeZone = "UTC";
  if (timeZone !== undefined && timeZone.length <= 64) {
    try {
      resolvedTimeZone = new Intl.DateTimeFormat("en-US", {
        timeZone,
      }).resolvedOptions().timeZone;
    } catch {
      // A client header is untrusted; UTC remains a safe, deterministic fallback.
    }
  }

  // The timezone comes from each request, so the formatter cannot be a module
  // constant. It is built once per coach turn, which is not a hot path.
  // react-doctor-disable-next-line react-doctor/js-hoist-intl
  const dateParts = new Intl.DateTimeFormat("en-US", {
    day: "2-digit",
    month: "2-digit",
    timeZone: resolvedTimeZone,
    year: "numeric",
  }).formatToParts(new Date());
  const part = (type: Intl.DateTimeFormatPartTypes): string =>
    dateParts.find((item) => item.type === type)?.value ?? "00";

  return {
    date: `${part("year")}-${part("month")}-${part("day")}`,
    timeZone: resolvedTimeZone,
  };
}

/** Today's date (YYYY-MM-DD) in the athlete's browser timezone, UTC if unknown. */
export function athleteLocalDate(timeZone?: string): string {
  return browserTimeContext(timeZone).date;
}
