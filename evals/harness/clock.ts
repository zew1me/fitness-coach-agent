/**
 * Scenario clock for the eval harness.
 *
 * Each scenario fixes the instant its first turn happens at; turns may advance it. The
 * clock *ticks* from that instant rather than freezing, so lease TTLs, token expiry,
 * retry-after back-off and the circuit breaker cooldown keep their real durations while
 * the date the coach believes it is moves. The Python backend gets the same instant via
 * `eval-backend serve --now` (tools/eval-backend), so both sides agree on "today".
 */
import type { ClockAdvance } from "./schema";

const MS_PER_MINUTE = 60_000;

export function advanceInstant(instant: Date, advance: ClockAdvance): Date {
  const minutes = advance.days * 24 * 60 + advance.hours * 60 + advance.minutes;
  return new Date(instant.getTime() + minutes * MS_PER_MINUTE);
}

export function isZeroAdvance(advance: ClockAdvance | undefined): boolean {
  return (
    advance === undefined ||
    (advance.days === 0 && advance.hours === 0 && advance.minutes === 0)
  );
}

/** Calendar date (YYYY-MM-DD) of `instant` in `timeZone`. */
export function localDate(instant: Date, timeZone: string): string {
  // en-CA formats as YYYY-MM-DD.
  return new Intl.DateTimeFormat("en-CA", {
    timeZone,
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
  }).format(instant);
}

function offsetMinutes(instant: Date, timeZone: string): number {
  const parts = new Intl.DateTimeFormat("en-US", {
    timeZone,
    hourCycle: "h23",
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  }).formatToParts(instant);
  const value = (type: Intl.DateTimeFormatPartTypes): number =>
    Number(parts.find((part) => part.type === type)?.value ?? "0");
  const asUtc = Date.UTC(
    value("year"),
    value("month") - 1,
    value("day"),
    value("hour"),
    value("minute"),
    value("second"),
  );
  return Math.round((asUtc - instant.getTime()) / MS_PER_MINUTE);
}

/** The UTC instant of local wall time `date`T`time` in `timeZone`. */
export function zonedInstant(
  date: string,
  time: string,
  timeZone: string,
): Date {
  const [year, month, day] = date.split("-").map(Number);
  const [hour, minute] = time.split(":").map(Number);
  const guess = Date.UTC(
    year ?? 1970,
    (month ?? 1) - 1,
    day ?? 1,
    hour ?? 0,
    minute ?? 0,
  );
  // Two passes settle DST transitions: the offset at the guess may differ from the
  // offset at the corrected instant.
  let instant =
    guess - offsetMinutes(new Date(guess), timeZone) * MS_PER_MINUTE;
  instant = guess - offsetMinutes(new Date(instant), timeZone) * MS_PER_MINUTE;
  return new Date(instant);
}

/** Adds whole calendar days to a YYYY-MM-DD date. */
export function addDays(date: string, days: number): string {
  const [year, month, day] = date.split("-").map(Number);
  const shifted = new Date(Date.UTC(year ?? 1970, (month ?? 1) - 1, day ?? 1));
  shifted.setUTCDate(shifted.getUTCDate() + days);
  return shifted.toISOString().slice(0, 10);
}

type ShiftedClock = {
  /** Moves the process clock so that "now" reads as `instant` and ticks from there. */
  set(instant: Date): void;
  restore(): void;
};

/**
 * Replaces the global Date so `new Date()` and `Date.now()` follow a shifted clock.
 *
 * Module code in lib/agent reads the clock through these two entry points (system prompt
 * "today", coaching-memory dates, compaction stamps). `performance.now()` and timers are
 * left alone, so timeouts keep real durations.
 */
export function installShiftedClock(): ShiftedClock {
  const RealDate = globalThis.Date;
  let offsetMs = 0;

  class ShiftedDate extends RealDate {
    constructor(...args: ConstructorParameters<DateConstructor> | []) {
      if (args.length === 0) {
        super(RealDate.now() + offsetMs);
      } else {
        // Forwarding the caller's arguments unchanged keeps every Date overload intact.
        super(...(args as ConstructorParameters<DateConstructor>));
      }
    }

    static override now(): number {
      return RealDate.now() + offsetMs;
    }
  }

  globalThis.Date = ShiftedDate as DateConstructor;
  return {
    set(instant: Date): void {
      offsetMs = instant.getTime() - RealDate.now();
    },
    restore(): void {
      globalThis.Date = RealDate;
      offsetMs = 0;
    },
  };
}
