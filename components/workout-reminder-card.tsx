"use client";

import type { ReactNode } from "react";

import {
  reminderQuickReplies,
  type WorkoutReminderLink,
} from "../lib/workout-reminder-link";

import styles from "./workout-reminder-card.module.css";

/** Shown at the top of the chat when the athlete opens it from a workout reminder (#665). */
export function WorkoutReminderCard({
  reminder,
  onPick,
  onDismiss,
  onManage,
}: Readonly<{
  reminder: WorkoutReminderLink;
  onPick: (_prompt: string) => void;
  onDismiss: () => void;
  onManage: () => void;
}>): ReactNode {
  return (
    <div
      aria-label="Today's workout"
      className={styles.card}
      data-testid="workout-reminder-card"
      role="region"
    >
      <div className={styles.content}>
        <p className={styles.eyebrow}>Today&apos;s workout</p>
        <p className={styles.workout}>{reminder.workout}</p>
        <div className={styles.replies}>
          {reminderQuickReplies(reminder.workout).map((reply) => (
            <button
              className={styles.reply}
              key={reply.label}
              onClick={() => onPick(reply.prompt)}
              type="button"
            >
              {reply.label}
            </button>
          ))}
        </div>
        <button className={styles.manage} onClick={onManage} type="button">
          Reminder settings
        </button>
      </div>
      <button
        aria-label="Dismiss today's workout"
        className={styles.close}
        onClick={onDismiss}
        type="button"
      >
        ×
      </button>
    </div>
  );
}
