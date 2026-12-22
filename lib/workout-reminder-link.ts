import { useCallback, useEffect, useState } from "react";

import { athleteLocalDate } from "./agent/athlete-time";
import { loadCalendar } from "./coach-api";
import { browserTimeZone } from "./web-push";

/** A reminder click carries no athlete data; the signed-in calendar supplies the title. */
export type WorkoutReminderLink = {
  date: string;
  workout: string;
};

export type QuickReply = {
  label: string;
  prompt: string;
};

const REMINDER_PARAM = "reminder";
const WORKOUT_PARAM = "workout";
const MAX_WORKOUT_CHARS = 120;
const ROLLOVER_BUFFER_MS = 1_000;
const STALE_CHECK_INTERVAL_MS = 60_000;

/** Milliseconds until the next local midnight, plus a small buffer so the date has flipped. */
function msUntilNextLocalDay(now: Date): number {
  const nextMidnight = new Date(
    now.getFullYear(),
    now.getMonth(),
    now.getDate() + 1,
  );
  return Math.max(
    ROLLOVER_BUFFER_MS,
    nextMidnight.getTime() - now.getTime() + ROLLOVER_BUFFER_MS,
  );
}

/** The marker contains no date or title. Legacy links may be consumed only today. */
export function isWorkoutReminderLink(search: string, today: string): boolean {
  return (
    new URLSearchParams(search).get(REMINDER_PARAM) === "1" ||
    new URLSearchParams(search).get(REMINDER_PARAM) === today
  );
}

/** Strip both the marker and old reminder parameters, retaining unrelated URL state. */
export function withoutWorkoutReminderParams(href: string): string | null {
  const url = new URL(href);
  if (
    !url.searchParams.has(REMINDER_PARAM) &&
    !url.searchParams.has(WORKOUT_PARAM)
  ) {
    return null;
  }
  url.searchParams.delete(REMINDER_PARAM);
  url.searchParams.delete(WORKOUT_PARAM);
  return `${url.pathname}${url.search}${url.hash}`;
}

/**
 * The replies the issue asks for. They prefill the composer and never send by themselves,
 * so the athlete can add detail ("legs are cooked after yesterday") before sending.
 */
export function reminderQuickReplies(workout: string): QuickReply[] {
  return [
    { label: "I'm in", prompt: `I'm in for today's ${workout}.` },
    {
      label: "I need a change",
      prompt: `Can we modify today's ${workout}? `,
    },
    {
      label: "Can we do more?",
      prompt: `I'm feeling up for more than today's ${workout}. Can we add to it?`,
    },
    {
      label: "Move it",
      prompt: `Can we move today's ${workout} to another day?`,
    },
  ];
}

export function useWorkoutReminderLink(userId: string): {
  dismiss: () => void;
  reminder: WorkoutReminderLink | null;
} {
  const [requested, setRequested] = useState(
    () =>
      typeof window !== "undefined" &&
      isWorkoutReminderLink(
        window.location.search,
        athleteLocalDate(browserTimeZone()),
      ),
  );
  const [owned, setOwned] = useState<{
    userId: string;
    reminder: WorkoutReminderLink;
  } | null>(null);
  // Never render a previous athlete's result while the new session is loading.
  const reminder = owned?.userId === userId ? owned.reminder : null;

  useEffect(() => {
    const cleaned = withoutWorkoutReminderParams(window.location.href);
    if (cleaned !== null) window.history.replaceState(null, "", cleaned);
  }, []);

  useEffect(() => {
    if (!requested) return;
    const controller = new AbortController();
    const today = athleteLocalDate(browserTimeZone());
    void loadCalendar(today, today, fetch, controller.signal, userId)
      .then((calendar) => {
        if (
          controller.signal.aborted ||
          today !== athleteLocalDate(browserTimeZone())
        )
          return;
        const open = calendar.planned_workouts.filter(
          (workout) =>
            calendar.active_plan_id != null &&
            workout.plan_id === calendar.active_plan_id &&
            workout.workout_date === today &&
            workout.workout_type !== "rest" &&
            workout.status === "scheduled" &&
            !workout.actual_activity_id,
        );
        const first = open[0];
        if (first === undefined) return;
        const title = first.title
          .replace(/\s+/g, " ")
          .trim()
          .slice(0, MAX_WORKOUT_CHARS);
        const extra = open.length - 1;
        setOwned({
          userId,
          reminder: {
            date: today,
            workout: `${title || "workout"}${extra ? ` + ${extra} more` : ""}`,
          },
        });
      })
      .catch(() => {
        // A failed or changed session must not fall back to data from the link.
      });
    return (): void => controller.abort();
  }, [requested, userId]);

  useEffect(() => {
    if (reminder === null) return;
    const reminderDate = reminder.date;
    let timerId: number | undefined;

    const expireIfStale = (): boolean => {
      if (athleteLocalDate(browserTimeZone()) !== reminderDate) {
        setOwned(null);
        return true;
      }
      return false;
    };

    const scheduleRolloverCheck = (): void => {
      timerId = window.setTimeout(() => {
        if (!expireIfStale()) {
          scheduleRolloverCheck();
        }
      }, msUntilNextLocalDay(new Date()));
    };

    const handleResume = (): void => {
      if (document.visibilityState === "hidden") return;
      expireIfStale();
    };

    scheduleRolloverCheck();
    const intervalId = window.setInterval(() => {
      expireIfStale();
    }, STALE_CHECK_INTERVAL_MS);
    document.addEventListener("visibilitychange", handleResume);
    window.addEventListener("focus", handleResume);
    window.addEventListener("pageshow", handleResume);

    return (): void => {
      if (timerId !== undefined) window.clearTimeout(timerId);
      window.clearInterval(intervalId);
      document.removeEventListener("visibilitychange", handleResume);
      window.removeEventListener("focus", handleResume);
      window.removeEventListener("pageshow", handleResume);
    };
  }, [reminder]);

  const dismiss = useCallback((): void => {
    setOwned(null);
    setRequested(false);
  }, []);

  return { dismiss, reminder };
}
