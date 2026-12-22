import { useCallback, useEffect, useState } from "react";

import { athleteLocalDate } from "./agent/athlete-time";
import { browserTimeZone } from "./web-push";

/**
 * Tapping a workout reminder (#665) opens `/?reminder=<date>&workout=<title>`. The chat
 * reads those parameters once, shows today's workout with quick replies, and clears them
 * from the address bar so a reload or a copied link does not bring the card back.
 */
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

/** Only a link for the athlete's local today counts: yesterday's reminder is stale. */
export function parseWorkoutReminderLink(
  search: string,
  today: string,
): WorkoutReminderLink | null {
  const params = new URLSearchParams(search);
  const date = params.get(REMINDER_PARAM);
  if (date !== today) return null;
  const workout = (params.get(WORKOUT_PARAM) ?? "")
    .replace(/\s+/g, " ")
    .trim()
    .slice(0, MAX_WORKOUT_CHARS);
  return { date, workout: workout.length > 0 ? workout : "workout" };
}

/** The same URL without the reminder parameters, or `null` when it has none. */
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

export function useWorkoutReminderLink(): {
  dismiss: () => void;
  reminder: WorkoutReminderLink | null;
} {
  // The chat body renders only in the browser (after the session loads), so the URL is
  // available on first render and the card never flashes in after mount.
  const [reminder, setReminder] = useState<WorkoutReminderLink | null>(() =>
    typeof window === "undefined"
      ? null
      : parseWorkoutReminderLink(
          window.location.search,
          athleteLocalDate(browserTimeZone()),
        ),
  );

  useEffect(() => {
    const cleaned = withoutWorkoutReminderParams(window.location.href);
    if (cleaned !== null) {
      window.history.replaceState(null, "", cleaned);
    }
  }, []);

  const dismiss = useCallback((): void => {
    setReminder(null);
  }, []);

  return { dismiss, reminder };
}
