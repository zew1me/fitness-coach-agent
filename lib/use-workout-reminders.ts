import { useCallback, useEffect, useRef, useState } from "react";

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

async function registerDeviceForReminders(
  preferences: NotificationPreferences,
  timeZone: string,
  userId: string,
  requestPermission: () => Promise<NotificationPermissionState>,
  isActive: () => boolean,
): Promise<string | null> {
  const permission =
    Notification.permission === "default"
      ? await requestPermission()
      : Notification.permission;
  if (!isActive()) return "";
  if (permission !== "granted") {
    return blockedMessage(permission);
  }
  if (preferences.vapid_public_key === null) {
    return "Workout reminders aren't available right now.";
  }
  const subscription = await subscribeToPush(preferences.vapid_public_key);
  if (!isActive()) return "";
  await registerPushSubscription(subscription, timeZone, fetch, userId);
  return isActive() ? null : "";
}

type SaveResult =
  | { kind: "cancelled" }
  | { kind: "blocked"; message: string }
  | { kind: "saved"; preferences: NotificationPreferences };

async function performReminderSave(
  draft: WorkoutReminderDraft,
  preferences: NotificationPreferences,
  userId: string,
  requestPermission: () => Promise<NotificationPermissionState>,
  isActive: () => boolean,
): Promise<SaveResult> {
  const timeZone = browserTimeZone();
  if (draft.enabled) {
    const stopReason = await registerDeviceForReminders(
      preferences,
      timeZone,
      userId,
      requestPermission,
      isActive,
    );
    if (stopReason === "") return { kind: "cancelled" };
    if (stopReason !== null) return { kind: "blocked", message: stopReason };
  }
  const saved = await saveNotificationPreferences(
    {
      time_zone: timeZone,
      workout_reminder_time: draft.time,
      workout_reminders_enabled: draft.enabled,
    },
    fetch,
    userId,
  );
  return isActive()
    ? { kind: "saved", preferences: saved }
    : { kind: "cancelled" };
}

/**
 * Load and save the athlete's morning workout reminder (#665).
 *
 * Turning reminders on asks for notification permission through `requestPermission` (the shared
 * notifications provider's permission-only action, so permission state stays in sync without
 * overriding an independent coach-reply opt-out), subscribes this browser for Web Push,
 * registers it, and only then saves the preference. Turning them off only saves.
 *
 * Every API call is bound to `userId` via `authorizedFetch`, so a cross-tab sign-in change
 * aborts instead of saving one athlete's reminder settings to another athlete's account.
 */
export function useWorkoutReminders(
  requestPermission: () => Promise<NotificationPermissionState>,
  userId: string,
): WorkoutRemindersHook {
  const [preferences, setPreferences] =
    useState<NotificationPreferences | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [status, setStatus] = useState<string | null>(null);
  const activeUserIdRef = useRef<string | null>(userId);

  useEffect(() => {
    activeUserIdRef.current = userId;
    let cancelled = false;
    loadNotificationPreferences(fetch, userId)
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
      activeUserIdRef.current = null;
    };
  }, [userId]);

  const save = useCallback(
    async (draft: WorkoutReminderDraft): Promise<void> => {
      if (preferences === null) return;
      const isActive = (): boolean => activeUserIdRef.current === userId;
      setSaving(true);
      setStatus(null);
      try {
        const result = await performReminderSave(
          draft,
          preferences,
          userId,
          requestPermission,
          isActive,
        );
        if (result.kind === "blocked") {
          setStatus(result.message);
        } else if (result.kind === "saved") {
          setPreferences(result.preferences);
          setStatus(savedMessage(result.preferences));
        }
      } catch (error: unknown) {
        if (isActive()) {
          setStatus(
            errorMessage(error, "Reminder settings could not be saved."),
          );
        }
      } finally {
        if (isActive()) setSaving(false);
      }
    },
    [preferences, requestPermission, userId],
  );

  return { loadError, preferences, save, saving, status };
}
