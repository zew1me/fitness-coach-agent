"use client";

import { useId, useState, useSyncExternalStore } from "react";
import type { ReactNode } from "react";

import {
  LATEST_REMINDER_TIME,
  type NotificationPreferences,
} from "../lib/schemas";
import {
  useWorkoutReminders,
  type WorkoutReminderDraft,
} from "../lib/use-workout-reminders";
import { browserTimeZone, isPushSupported } from "../lib/web-push";

// Shared chat CSS keeps the reminder controls identical to the profile fields above them.
import styles from "./coach-chat.module.css";
import { useNotifications } from "./notifications-provider";
import reminderStyles from "./workout-reminder-settings.module.css";

function ReminderForm({
  preferences,
  saving,
  blocked,
  onSave,
}: Readonly<{
  preferences: NotificationPreferences;
  saving: boolean;
  blocked: boolean;
  onSave: (_draft: WorkoutReminderDraft) => void;
}>): ReactNode {
  const [draft, setDraft] = useState<WorkoutReminderDraft>({
    enabled: preferences.workout_reminders_enabled,
    time: preferences.workout_reminder_time,
  });
  const timeId = useId();
  const zone = browserTimeZone();
  const zoneChanged =
    preferences.workout_reminders_enabled &&
    preferences.time_zone !== null &&
    preferences.time_zone !== zone;
  // A push service can expire every registered browser (404/410), which leaves reminders
  // on but undeliverable; saving here registers this browser again.
  const unreachable =
    preferences.workout_reminders_enabled &&
    preferences.push_subscription_count === 0;

  return (
    <form
      className={styles.fieldGrid}
      onSubmit={(event) => {
        event.preventDefault();
        onSave(draft);
      }}
    >
      <label className={reminderStyles.toggleRow}>
        <input
          checked={draft.enabled}
          disabled={blocked && !draft.enabled}
          onChange={(event) =>
            setDraft({ ...draft, enabled: event.target.checked })
          }
          type="checkbox"
        />
        Remind me on mornings with a planned workout
      </label>
      <label className={styles.fieldLabel} htmlFor={timeId}>
        Reminder time
        <input
          className={styles.fieldInput}
          id={timeId}
          max={LATEST_REMINDER_TIME}
          onChange={(event) => setDraft({ ...draft, time: event.target.value })}
          required
          step={900}
          type="time"
          value={draft.time}
        />
      </label>
      {unreachable ? (
        <p className={reminderStyles.hint}>
          No browser is registered for reminders right now. Save to register
          this one.
        </p>
      ) : null}
      <p className={reminderStyles.hint}>
        {zoneChanged
          ? `Reminders currently follow ${preferences.time_zone}. Save to switch to ${zone}.`
          : `Times are in ${zone}.`}
      </p>
      <div className={styles.actionRow}>
        <button
          className={styles.primaryButton}
          disabled={saving}
          type="submit"
        >
          {saving ? "Saving..." : "Save reminders"}
        </button>
      </div>
    </form>
  );
}

function ReminderBody({
  hook,
  blocked,
}: Readonly<{
  hook: ReturnType<typeof useWorkoutReminders>;
  blocked: boolean;
}>): ReactNode {
  if (hook.loadError !== null) {
    return <p className={styles.drawerStatus}>{hook.loadError}</p>;
  }
  if (hook.preferences === null) {
    return <p className={styles.drawerStatus}>Loading reminder settings…</p>;
  }
  return (
    <>
      {blocked ? (
        <p className={reminderStyles.hint}>
          Notifications are blocked for this site. Allow them in your
          browser&apos;s site settings to turn reminders on.
        </p>
      ) : null}
      <ReminderForm
        blocked={blocked}
        onSave={(draft) => {
          void hook.save(draft);
        }}
        preferences={hook.preferences}
        saving={hook.saving}
      />
      {hook.status !== null ? (
        <p className={styles.drawerStatus} role="status">
          {hook.status}
        </p>
      ) : null}
    </>
  );
}

function SupportedReminderSettings(): ReactNode {
  const { permission, requestEnable } = useNotifications();
  const hook = useWorkoutReminders(requestEnable);
  const titleId = useId();
  // The server has no VAPID keys yet, so there is nothing to offer: stay out of the way.
  if (hook.preferences !== null && !hook.preferences.push_available) {
    return null;
  }
  return (
    <section aria-labelledby={titleId} className={reminderStyles.section}>
      <h3 className={reminderStyles.title} id={titleId}>
        Workout reminders
      </h3>
      <p className={reminderStyles.hint}>
        One quiet notification on mornings with a planned workout, so you can
        tell your coach you&apos;re in, need a change, or want to move it.
        Nothing on rest days, nothing once it&apos;s done, never more than once
        a day.
      </p>
      <ReminderBody blocked={permission === "denied"} hook={hook} />
    </section>
  );
}

type PushSupport = "supported" | "unsupported" | "unknown";

function noSubscription(): () => void {
  return () => {};
}

function clientPushSupport(): PushSupport {
  return isPushSupported() ? "supported" : "unsupported";
}

function serverPushSupport(): PushSupport {
  return "unknown";
}

/** Opt-in morning workout reminders (#665), shown in the profile drawer. */
export function WorkoutReminderSettings(): ReactNode {
  // Push support is a browser fact; the server renders nothing rather than guess.
  const support = useSyncExternalStore(
    noSubscription,
    clientPushSupport,
    serverPushSupport,
  );
  if (support === "unknown") return null;
  if (support === "unsupported") {
    return (
      <section className={reminderStyles.section}>
        <h3 className={reminderStyles.title}>Workout reminders</h3>
        <p className={reminderStyles.hint}>
          This browser can&apos;t receive reminders while the app is closed.
        </p>
      </section>
    );
  }
  return <SupportedReminderSettings />;
}
