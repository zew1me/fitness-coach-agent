import type { AgentInputItem } from "@openai/agents";
import { z } from "zod";

import type { ChatMessage, IntervalsSyncResponse } from "./types";

export const athleteProfileSchema = z.object({
  coaching_state: z.string().min(1).default("onboarding"),
  dietary_restrictions: z.array(z.string().trim().min(1)).optional(),
  display_name: z.string().trim().min(1).nullable().optional(),
  nutrition_notes: z.string().trim().min(1).nullable().optional(),
  primary_sports: z.array(z.string().trim().min(1)).default([]),
  user_id: z.string().uuid().or(z.string().min(1)),
  weekly_available_hours: z.number().positive().nullable().optional(),
});

export const activityUploadConflictSchema = z.object({
  detail: z.object({
    code: z.literal("duplicate_activity"),
    activity_id: z.uuid(),
    message: z.string().min(1),
  }),
});

export const coachDataChangesSchema = z.strictObject({
  event_ids: z.array(z.uuid()).max(256),
  summaries: z
    .array(
      z.strictObject({
        data_type: z.enum(["activity", "recovery"]),
        source: z.enum([
          "fit_upload",
          "gpx_upload",
          "tcx_upload",
          "intervals_sync",
          "manual",
          "text_extract",
          "screenshot_extract",
          "garmin",
          "other",
        ]),
        start_date: z.iso.date(),
        end_date: z.iso.date(),
        created_records: z.number().int().nonnegative(),
        updated_records: z.number().int().nonnegative(),
      }),
    )
    .max(18),
  has_more: z.boolean(),
});

export type CoachDataChanges = z.infer<typeof coachDataChangesSchema>;

const chatMessagePartSchema = z.looseObject({
  type: z.string().trim().min(1),
});

const chatRequestMessageSchema = z.looseObject({
  id: z.string().min(1),
  role: z.enum(["system", "user", "assistant"]),
  parts: z.array(chatMessagePartSchema),
});

export const chatRequestBodySchema = z.union([
  z.strictObject({
    id: z.string().optional(),
    message: chatRequestMessageSchema,
    messages: z.never().optional(),
  }),
  z.strictObject({
    id: z.string().optional(),
    message: z.never().optional(),
    messages: z.array(chatRequestMessageSchema),
  }),
]);

export type ChatRequestBody = z.infer<typeof chatRequestBodySchema>;

const chatMessageMetadataSchema = z
  .object({
    message_kind: z.string().optional(),
    pending_profile_field: z.string().nullable().optional(),
    plan: z.unknown().optional(),
  })
  .catchall(z.unknown());

export const chatMessageSchema = z.preprocess(
  (raw) => {
    if (raw !== null && typeof raw === "object" && !Array.isArray(raw)) {
      const msg = raw as Record<string, unknown>;
      if (!Array.isArray(msg["parts"])) {
        const content = msg["content"];
        const parts =
          typeof content === "string" && content.length > 0
            ? [{ type: "text", text: content }]
            : [];
        return { ...msg, parts };
      }
    }
    return raw;
  },
  z
    .object({
      attachments: z.array(z.record(z.string(), z.unknown())),
      content: z.string().default(""),
      created_at: z.string(),
      id: z.string().min(1),
      metadata: chatMessageMetadataSchema,
      parts: z.array(chatMessagePartSchema),
      role: z.enum(["user", "assistant"]),
      thread_id: z.string().min(1),
      user_id: z.string().min(1),
    })
    .transform((message): ChatMessage => message as ChatMessage),
);

export const chatMessagePageSchema = z.object({
  messages: z.array(chatMessageSchema),
  next_cursor: z.string().nullable(),
});

export type ParsedChatMessagePage = z.infer<typeof chatMessagePageSchema>;

// Every athlete-authored message from one database snapshot (#687); an
// incomplete snapshot carries no messages.
export const chatUserMessageSnapshotSchema = z.object({
  complete: z.boolean(),
  messages: z.array(chatMessageSchema),
});

export const chatThreadResponseSchema = z.object({
  attachments_enabled: z.boolean(),
  next_cursor: z.string().nullable().default(null),
  profile_complete: z.boolean(),
  thread: z.object({
    created_at: z.string(),
    id: z.string().min(1),
    messages: z.array(chatMessageSchema),
    state: z.record(z.string(), z.unknown()),
    updated_at: z.string(),
    user_id: z.string().min(1),
  }),
});

export type ParsedChatThreadResponse = z.infer<typeof chatThreadResponseSchema>;

export const chatTurnLeaseStatusSchema = z.object({
  expires_at: z.string().datetime().nullable(),
  in_flight: z.boolean(),
  // Legacy responses can gate the composer without supplying a turn receipt key.
  turn_id: z.string().min(1).nullish(),
});

export type ParsedChatTurnLeaseStatus = z.infer<
  typeof chatTurnLeaseStatusSchema
>;

export const intervalsConnectionStatusSchema = z.object({
  connected: z.boolean(),
  connected_at: z.string().nullable().optional(),
  intervals_athlete_id: z.string().nullable().optional(),
  intervals_athlete_name: z.string().nullable().optional(),
  scopes: z.array(z.string()).default([]),
});

export const intervalsAuthorizeResponseSchema = z.object({
  redirect_url: z.string().url(),
});

export const intervalsSyncRequestSchema = z.object({
  days: z.number().int().min(1).max(90),
});

export const intervalsSyncResponseSchema = z
  .object({
    activities: z.array(z.record(z.string(), z.unknown())),
    skipped_duplicates: z.number().int().nonnegative(),
    skipped_invalid: z.number().int().nonnegative(),
    synced: z.number().int().nonnegative(),
  })
  .transform((response): IntervalsSyncResponse => response);

const reminderTimeSchema = z.string().regex(/^([01]\d|2[0-3]):[0-5]\d$/);

export const notificationPreferencesSchema = z.object({
  workout_reminders_enabled: z.boolean(),
  workout_reminder_time: reminderTimeSchema,
  time_zone: z.string().nullable(),
  push_available: z.boolean(),
  vapid_public_key: z.string().min(1).nullable(),
  push_subscription_count: z.number().int().nonnegative(),
});

export type NotificationPreferences = z.infer<
  typeof notificationPreferencesSchema
>;

// The backend's latest allowed reminder time: its three-hour send window must end the same day.
export const LATEST_REMINDER_TIME = "21:00";

export const notificationPreferencesUpdateSchema = z.object({
  workout_reminders_enabled: z.boolean(),
  // Zero-padded HH:MM strings order the same way as the times they name.
  workout_reminder_time: reminderTimeSchema.refine(
    (value) => value <= LATEST_REMINDER_TIME,
    { message: `Choose ${LATEST_REMINDER_TIME} or earlier.` },
  ),
  time_zone: z.string().min(1).max(64),
});

export type NotificationPreferencesUpdate = z.infer<
  typeof notificationPreferencesUpdateSchema
>;

export const pushSubscriptionRegistrationSchema = z.object({
  endpoint: z.string().url().startsWith("https://").max(2048),
  keys: z.object({
    auth: z.string().min(16).max(32),
    p256dh: z.string().min(80).max(100),
  }),
  time_zone: z.string().min(1).max(64),
});

export const modelStateSchema = z.object({
  thread_id: z.string().min(1),
  version: z.number().int().nonnegative(),
  items: z.array(z.custom<AgentInputItem>()),
  coaching_memory: z.array(z.record(z.string(), z.unknown())),
  compaction_metadata: z.record(z.string(), z.unknown()),
});

export type ModelState = z.infer<typeof modelStateSchema>;

export const uploadRequestSchema = z.object({
  content_length: z
    .number()
    .int()
    .min(1)
    .max(25 * 1024 * 1024),
  content_type: z.string().trim().min(1),
  filename: z.string().trim().min(1),
  purpose: z.string().trim().min(1).default("check-in-image"),
});

const isoDateSchema = z.string().regex(/^\d{4}-\d{2}-\d{2}$/);

export const calendarPlannedWorkoutSchema = z.looseObject({
  id: z.string().min(1),
  plan_id: z.string().min(1),
  workout_date: isoDateSchema,
  sport: z.string().min(1),
  title: z.string().min(1),
  description: z.string().nullable().optional(),
  workout_type: z.string().min(1),
  phase_name: z.string().nullable().optional(),
  nutrition_focus: z.string().nullable().optional(),
  target_duration_minutes: z.number().nullable().optional(),
  target_distance_meters: z.number().nullable().optional(),
  target_tss: z.number().nullable().optional(),
  status: z.string().min(1).default("scheduled"),
  actual_activity_id: z.string().nullable().optional(),
});

const calendarActivitySchema = z.looseObject({
  id: z.string().min(1),
  sport: z.string().min(1),
  activity_date: isoDateSchema,
  started_at: z.string().nullable().optional(),
  duration_seconds: z.number().nullable().optional(),
  distance_meters: z.number().nullable().optional(),
  elevation_gain_meters: z.number().nullable().optional(),
  avg_hr_bpm: z.number().nullable().optional(),
  tss: z.number().nullable().optional(),
  rpe: z.number().nullable().optional(),
  athlete_notes: z.string().nullable().optional(),
  planned_workout_id: z.string().nullable().optional(),
});

// Nullable fields satisfy strict tool schemas; null leaves the existing value unchanged.
export const updateActivityInputSchema = z.strictObject({
  activity_id: z.uuid(),
  sport: z.string().trim().min(1).nullable(),
  activity_date: z.iso.date().nullable(),
  rpe: z.number().int().min(1).max(10).nullable(),
  athlete_notes: z.string().nullable(),
  fatigue_notes: z.string().nullable(),
  fueling_notes: z.string().nullable(),
});

// Mirrors ImageActivityRow and SaveActivitiesFromImageRequest in
// backend/services/image_activities.py, so a value the engine would reject fails here, where
// the coach can still correct it. Null means the image does not show that value.
const imageActivityRowSchema = z.strictObject({
  activity_date: z.iso.date(),
  sport: z.string().trim().min(1).max(64),
  title: z.string().trim().min(1).max(200).nullable(),
  duration_seconds: z.number().int().positive().max(172_800).nullable(),
  distance_meters: z.number().positive().max(1_000_000).nullable(),
  elevation_gain_meters: z.number().nonnegative().max(20_000).nullable(),
  avg_hr_bpm: z.number().int().min(30).max(240).nullable(),
  max_hr_bpm: z.number().int().min(30).max(250).nullable(),
  avg_power_watts: z.number().int().positive().max(2000).nullable(),
  tss: z.number().nonnegative().max(2000).nullable(),
  confirmed_distinct: z.boolean().nullable(),
  key_change_confirmation: z
    .string()
    .regex(/^[0-9a-f]{64}$/)
    .nullable(),
});

export const IMAGE_ACTIVITY_MAX_ROWS = 60;
export const IMAGE_ACTIVITY_MAX_SPAN_DAYS = 92;
const DAY_MS = 86_400_000;

export const saveActivitiesFromImageInputSchema = z
  .strictObject({
    image_url: z.string().trim().min(1).max(2048).nullable(),
    source_app: z.string().trim().min(1).max(64).nullable(),
    activities: z
      .array(imageActivityRowSchema)
      .min(1)
      .max(IMAGE_ACTIVITY_MAX_ROWS),
  })
  .refine(
    ({ activities }) => {
      const days = activities.map((row) => Date.parse(row.activity_date));
      return (
        Math.max(...days) - Math.min(...days) <=
        IMAGE_ACTIVITY_MAX_SPAN_DAYS * DAY_MS
      );
    },
    {
      message: `rows span more than ${IMAGE_ACTIVITY_MAX_SPAN_DAYS} days; save them in separate calls by date range`,
      path: ["activities"],
    },
  );

export const resolvePlanWorkoutResponseSchema = z.object({
  workout: calendarPlannedWorkoutSchema,
});

export const calendarResponseSchema = z.object({
  active_plan_id: z.string().nullable().optional(),
  start: isoDateSchema,
  end: isoDateSchema,
  planned_workouts: z.array(calendarPlannedWorkoutSchema),
  activities: z.array(calendarActivitySchema),
});

export type CalendarPlannedWorkout = z.infer<
  typeof calendarPlannedWorkoutSchema
>;
export type CalendarActivity = z.infer<typeof calendarActivitySchema>;
export type CalendarResponse = z.infer<typeof calendarResponseSchema>;
