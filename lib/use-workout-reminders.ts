import { useCallback, useEffect, useState } from "react";

import {
  loadNotificationPreferences,
  registerPushSubscription,
  saveNotificationPreferences,
} from "./coach-api";
import { errorMessage } from "./errors";
import type { NotificationPermissionState } from "./notifications";
import type { NotificationPreferences } from "./schemas";
import { browserTimeZone, subscribeToPush } from "./web-push";

export type WorkoutReminderDraft = {
  enabled: boolean;
  time: string;
};

export type WorkoutRemindersHook = {
  loadError: string | null;
  preferences: NotificationPreferences | null;
  save: (_draft: WorkoutReminderDraft) => Promise<void>;
  saving: boolean;
  status: string | null;
};

function blockedMessage(permission: NotificationPermissionState): string {
  return permission === "denied"
    ? "Notifications are blocked for this site. Allow them in your browser's site settings, then try again."
    : "Notifications weren't allowed, so workout reminders stay off.";
}

export function savedMessage(preferences: NotificationPreferences): string {
  if (!preferences.workout_reminders_enabled) {
    return "Workout reminders are off.";
  }
  const zone = preferences.time_zone ?? browserTimeZone();
  return `Saved. At most one reminder a day, around ${preferences.workout_reminder_time} (${zone}), and only when a workout is planned.`;
}

/**
 * Load and save the athlete's morning workout reminder (#665).
 *
 * Turning reminders on asks for notification permission through `requestPermission` (the shared
 * notifications provider's permission-only action, so permission state stays in sync without
 * overriding an independent coach-reply opt-out), subscribes this browser for Web Push,
 * registers it, and only then saves the preference. Turning them off only saves.
 */
export function useWorkoutReminders(
  requestPermission: () => Promise<NotificationPermissionState>,
): WorkoutRemindersHook {
  const [preferences, setPreferences] =
    useState<NotificationPreferences | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [status, setStatus] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    loadNotificationPreferences()
      .then((loaded) => {
        if (!cancelled) setPreferences(loaded);
      })
      .catch((error: unknown) => {
        if (!cancelled) {
          setLoadError(
            errorMessage(error, "Reminder settings could not be loaded."),
          );
        }
      });
    return (): void => {
      cancelled = true;
    };
  }, []);

  const save = useCallback(
    async (draft: WorkoutReminderDraft): Promise<void> => {
      if (preferences === null) return;
      setSaving(true);
      setStatus(null);
      try {
        const timeZone = browserTimeZone();
        if (draft.enabled) {
          const permission =
            Notification.permission === "default"
              ? await requestPermission()
              : Notification.permission;
          if (permission !== "granted") {
            setStatus(blockedMessage(permission));
            return;
          }
          if (preferences.vapid_public_key === null) {
            setStatus("Workout reminders aren't available right now.");
            return;
          }
          const subscription = await subscribeToPush(
            preferences.vapid_public_key,
          );
          await registerPushSubscription(subscription, timeZone);
        }
        const saved = await saveNotificationPreferences({
          time_zone: timeZone,
          workout_reminder_time: draft.time,
          workout_reminders_enabled: draft.enabled,
        });
        setPreferences(saved);
        setStatus(savedMessage(saved));
      } catch (error: unknown) {
        setStatus(errorMessage(error, "Reminder settings could not be saved."));
      } finally {
        setSaving(false);
      }
    },
    [preferences, requestPermission],
  );

  return { loadError, preferences, save, saving, status };
}
