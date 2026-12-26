import { RunContext, type FunctionTool } from "@openai/agents";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { z } from "zod";

import {
  type CoachAgentRunContext,
  createAgentCoachTools,
  createCoachTools,
} from "../../lib/agent/coach-tools";
import type { SupabaseAgentSession } from "../../lib/agent/supabase-agent-session";
import { ToolRoundBudget } from "../../lib/agent/tool-round-budget";
import { coachToolDefinitions } from "../../lib/agent/tools";

const sentryMocks = vi.hoisted(() => ({
  captureException: vi.fn(),
}));

vi.mock("@sentry/nextjs", () => sentryMocks);

type RecordedRequest = { body: unknown; url: string };

function createRecordingFetch(responseBody: unknown): {
  fetchImpl: typeof fetch;
  requests: RecordedRequest[];
} {
  const requests: RecordedRequest[] = [];
  const fetchImpl = (
    url: RequestInfo | URL,
    init?: RequestInit,
  ): Promise<Response> => {
    requests.push({
      body: JSON.parse(String(init?.body)),
      url: String(url),
    });

    return Promise.resolve(
      new Response(JSON.stringify(responseBody), {
        headers: { "Content-Type": "application/json" },
        status: 200,
      }),
    );
  };

  return { fetchImpl, requests };
}

function assertTypedAdditionalProperties(schema: unknown, path = "$"): void {
  if (schema === null || typeof schema !== "object") {
    return;
  }

  if (Array.isArray(schema)) {
    schema.forEach((item, index) =>
      assertTypedAdditionalProperties(item, `${path}[${index}]`),
    );
    return;
  }

  const record = schema as Record<string, unknown>;
  const additionalProperties = record["additionalProperties"];
  if (
    additionalProperties !== undefined &&
    additionalProperties !== false &&
    additionalProperties !== true
  ) {
    expect(additionalProperties, `${path}.additionalProperties`).toEqual(
      expect.objectContaining({ type: expect.anything() }),
    );
  }

  for (const [key, value] of Object.entries(record)) {
    assertTypedAdditionalProperties(value, `${path}.${key}`);
  }
}

describe("coachToolDefinitions", () => {
  it("exposes the planned coaching tool surface", () => {
    expect(Object.keys(coachToolDefinitions)).toEqual([
      "get_athlete_context",
      "get_recent_activities",
      "get_active_plan",
      "get_compliance_summary",
      "find_plan_workout",
      "resolve_plan_workout",
      "save_activity_from_text",
      "save_activities_from_image",
      "update_activity",
      "process_uploaded_file",
      "save_recovery_data",
      "update_schedule",
      "update_goals",
      "update_athlete_profile",
      "record_cycling_ftp",
      "calculate_zones",
      "estimate_thresholds",
      "analyze_w_prime_balance",
      "model_banister_performance",
      "generate_training_plan",
      "adjust_plan",
      "recalibrate_thresholds",
      "analyze_aerobic_decoupling",
      "analyze_hrv_baseline",
      "search_chat_history",
    ]);
  });

  it("validates analyze_w_prime_balance segment payloads", () => {
    const schema = coachToolDefinitions.analyze_w_prime_balance.inputSchema;
    const validPayload = {
      cp_watts: 250,
      segments: [
        { duration_seconds: 120, label: "interval-1", power_watts: 350 },
        { duration_seconds: 300, label: null, power_watts: 0 },
      ],
      w_prime_joules: 20_000,
    };

    expect(schema.parse(validPayload)).toEqual(validPayload);
    // Nullable, not optional: OpenAI rejects nested objects with incomplete `required`.
    expect(
      schema.safeParse({
        ...validPayload,
        segments: [{ duration_seconds: 120, power_watts: 350 }],
      }).success,
    ).toBe(false);
    expect(schema.safeParse({ ...validPayload, segments: [] }).success).toBe(
      false,
    );
    expect(
      schema.safeParse({
        ...validPayload,
        segments: [{ duration_seconds: 120, label: null, power_watts: 3000 }],
      }).success,
    ).toBe(true);
    expect(
      schema.safeParse({
        ...validPayload,
        segments: [{ duration_seconds: 120, label: null, power_watts: 3001 }],
      }).success,
    ).toBe(false);
    expect(
      schema.safeParse({
        ...validPayload,
        segments: [{ duration_seconds: 120, label: null, power_watts: -1 }],
      }).success,
    ).toBe(false);
    expect(
      schema.safeParse({
        ...validPayload,
        segments: [{ duration_seconds: 0, label: null, power_watts: 300 }],
      }).success,
    ).toBe(false);
    expect(schema.safeParse({ ...validPayload, cp_watts: 0 }).success).toBe(
      false,
    );
    expect(
      schema.safeParse({ ...validPayload, w_prime_joules: 200_001 }).success,
    ).toBe(false);
  });

  it("validates halves, segments, and sessions for analyze_aerobic_decoupling", () => {
    const schema = coachToolDefinitions.analyze_aerobic_decoupling.inputSchema;
    const base = {
      first_half: null,
      second_half: null,
      segments: null,
      sessions: null,
      total_duration_seconds: null,
    };

    expect(
      schema.parse({
        ...base,
        first_half: { avg_hr_bpm: 140, avg_power_watts: 200 },
        second_half: { avg_hr_bpm: 147, avg_power_watts: 200 },
        total_duration_seconds: 3600,
      }).total_duration_seconds,
    ).toBe(3600);
    expect(
      schema.parse({
        ...base,
        segments: [
          { avg_hr_bpm: 132, avg_power_watts: 180, duration_seconds: 1200 },
          { avg_hr_bpm: 140, avg_power_watts: 200, duration_seconds: 1200 },
        ],
      }).segments,
    ).toHaveLength(2);
    expect(
      schema.parse({
        ...base,
        sessions: [
          { avg_power_watts: 190, decoupling_pct: 3.1, duration_seconds: 3600 },
          { avg_power_watts: 220, decoupling_pct: 6.4, duration_seconds: 3600 },
        ],
      }).sessions,
    ).toHaveLength(2);
    // Nullable, not optional: OpenAI strict schemas require every key.
    expect(
      schema.safeParse({
        first_half: { avg_hr_bpm: 140, avg_power_watts: 200 },
        second_half: { avg_hr_bpm: 147, avg_power_watts: 200 },
      }).success,
    ).toBe(false);
    expect(
      schema.safeParse({
        ...base,
        first_half: { avg_hr_bpm: 20, avg_power_watts: 200 },
      }).success,
    ).toBe(false);
    expect(
      schema.safeParse({
        ...base,
        first_half: { avg_hr_bpm: 140, avg_power_watts: 2001 },
      }).success,
    ).toBe(false);
  });

  it("validates analyze_hrv_baseline inputs with required nullable fields", () => {
    const schema = coachToolDefinitions.analyze_hrv_baseline.inputSchema;
    const allNulls = {
      as_of_date: null,
      baseline_window_days: null,
      readings: null,
      rolling_window_days: null,
    };
    const readings = [
      { log_date: "2026-03-30", rmssd_ms: 58.5 },
      { log_date: "2026-03-31", rmssd_ms: 500 },
    ];

    expect(schema.parse(allNulls)).toEqual(allNulls);
    expect(
      schema.parse({
        as_of_date: "2026-03-31",
        baseline_window_days: 14,
        readings,
        rolling_window_days: 3,
      }),
    ).toEqual({
      as_of_date: "2026-03-31",
      baseline_window_days: 14,
      readings,
      rolling_window_days: 3,
    });
    // Nullable, not optional: OpenAI strict schemas require every key in `required`.
    expect(schema.safeParse({}).success).toBe(false);
    expect(
      schema.safeParse({ ...allNulls, as_of_date: "03/31/2026" }).success,
    ).toBe(false);
    expect(
      schema.safeParse({
        ...allNulls,
        readings: [{ log_date: "2026-03-31", rmssd_ms: 0 }],
      }).success,
    ).toBe(false);
    expect(
      schema.safeParse({
        ...allNulls,
        readings: [{ log_date: "2026-03-31", rmssd_ms: 501 }],
      }).success,
    ).toBe(false);
    expect(
      schema.safeParse({ ...allNulls, baseline_window_days: 13 }).success,
    ).toBe(false);
    expect(
      schema.safeParse({ ...allNulls, baseline_window_days: 91 }).success,
    ).toBe(false);
    expect(
      schema.safeParse({ ...allNulls, rolling_window_days: 2 }).success,
    ).toBe(false);
    expect(
      schema.safeParse({ ...allNulls, rolling_window_days: 15 }).success,
    ).toBe(false);
  });

  it("validates model_banister_performance inputs as required-but-nullable", () => {
    const schema = coachToolDefinitions.model_banister_performance.inputSchema;
    const allNulls = {
      as_of_date: null,
      baseline_performance: null,
      daily_loads: null,
      k_fatigue: null,
      k_fitness: null,
      planned_loads: null,
      projection_days: null,
      sport: null,
      tau_fatigue_days: null,
      tau_fitness_days: null,
    };

    expect(schema.parse(allNulls)).toEqual(allNulls);
    expect(
      schema.parse({
        ...allNulls,
        as_of_date: "2026-06-15",
        daily_loads: [{ load_date: "2026-06-15", tss: 85 }],
        planned_loads: [{ load_date: "2026-06-17", tss: 40 }],
        projection_days: 14,
        sport: "cycling",
        tau_fatigue_days: 15,
        tau_fitness_days: 45,
      }).projection_days,
    ).toBe(14);

    // Nullable, not optional: OpenAI strict tool schemas require every field key.
    expect(schema.safeParse({}).success).toBe(false);
    expect(
      schema.safeParse({
        ...allNulls,
        daily_loads: [{ load_date: "2026-06-15", tss: 2001 }],
      }).success,
    ).toBe(false);
    expect(
      schema.safeParse({
        ...allNulls,
        projection_days: 43,
      }).success,
    ).toBe(false);
    expect(
      schema.safeParse({
        ...allNulls,
        as_of_date: "not-a-date",
      }).success,
    ).toBe(false);
  });

  it("accepts maximal efforts for estimate_thresholds", () => {
    const schema = coachToolDefinitions.estimate_thresholds.inputSchema;
    const singleTest = {
      race_distance_meters: null,
      race_time_seconds: null,
      sport: "cycling",
      test_duration_minutes: 20,
      test_power_watts: 300,
    };
    const efforts = [
      { duration_seconds: 300, power_watts: 345.5 },
      { duration_seconds: 1200, power_watts: 297 },
    ];

    expect(schema.parse({ ...singleTest, efforts }).efforts).toEqual(efforts);
    expect(schema.parse({ ...singleTest, efforts: null }).efforts).toBeNull();
    // Nullable, not optional: OpenAI rejects tool schemas with incomplete `required`.
    expect(schema.safeParse(singleTest).success).toBe(false);
    expect(
      schema.safeParse({
        ...singleTest,
        efforts: [{ duration_seconds: 300.5, power_watts: 345 }],
      }).success,
    ).toBe(false);
    expect(
      schema.safeParse({
        ...singleTest,
        efforts: [{ duration_seconds: 300, power_watts: 0 }],
      }).success,
    ).toBe(false);
    expect(
      schema.safeParse({
        ...singleTest,
        efforts: [{ duration_seconds: 300, power_watts: 3000 }],
      }).success,
    ).toBe(true);
    // Mirrors the engine's ceiling so a unit error fails at the tool boundary.
    expect(
      schema.safeParse({
        ...singleTest,
        efforts: [{ duration_seconds: 300, power_watts: 3001 }],
      }).success,
    ).toBe(false);
  });

  it("validates a goal update payload with course details", () => {
    const parsed = coachToolDefinitions.update_goals.inputSchema.parse({
      action: "create",
      goal: {
        title: "Hill climb",
        goal_type: "event",
        sport: "running",
        target_date: "2026-07-01",
        course_distance_meters: 14000,
        course_elevation_gain_meters: 700,
        course_profile_notes: null,
        improvement_baseline_value: null,
        improvement_metric: null,
        improvement_target_value: null,
      },
    });

    expect(parsed.goal?.title).toBe("Hill climb");
    expect(parsed.goal?.course_elevation_gain_meters).toBe(700);
  });

  it("rejects unsupported goal_type values before tool execution", () => {
    const parsed = coachToolDefinitions.update_goals.inputSchema.safeParse({
      action: "create",
      goal: {
        title: "Half marathon",
        goal_type: "race",
        sport: "running",
        target_date: "2026-08-29",
        course_distance_meters: 21097,
        course_elevation_gain_meters: null,
        course_profile_notes: null,
        improvement_baseline_value: null,
        improvement_metric: null,
        improvement_target_value: null,
      },
    });

    expect(parsed.success).toBe(false);
  });

  it("accepts explicit training model policy for plan generation", () => {
    const parsed =
      coachToolDefinitions.generate_training_plan.inputSchema.parse({
        goal_id: "goal-1",
        training_model: "longevity",
      });

    expect(parsed).toEqual({
      goal_id: "goal-1",
      training_model: "longevity",
    });
  });

  it("accepts an exact mixed-sport workout schedule for plan generation", () => {
    const workouts = [
      {
        description: "Keep this easy after travel.",
        phase_name: "Run build",
        sport: "running",
        target_distance_meters: null,
        target_duration_minutes: 45,
        target_tss: null,
        title: "Easy trail run",
        workout_date: "2026-07-14",
        workout_type: "endurance",
      },
      {
        description: "Planned bike intensity; running remains the priority.",
        phase_name: "Run build",
        sport: "cycling",
        target_distance_meters: null,
        target_duration_minutes: 165,
        target_tss: null,
        title: "Ride with criterium",
        workout_date: "2026-07-16",
        workout_type: "race",
      },
    ];

    const parsed =
      coachToolDefinitions.generate_training_plan.inputSchema.parse({
        goal_id: "goal-1",
        title: "Half-marathon-first plan",
        training_model: "performance",
        workouts,
      });

    expect(parsed).toEqual({
      goal_id: "goal-1",
      title: "Half-marathon-first plan",
      training_model: "performance",
      workouts,
    });
  });

  it("accepts a zero-minute rest day in an exact workout schedule", () => {
    // Real preview payload that was rejected with the SDK's generic
    // "Invalid JSON input for tool" because duration had to be positive.
    const restDay = {
      sport: "rest",
      title: "Rest",
      phase_name: "constrained reset",
      target_tss: null,
      description: "Full rest day.",
      workout_date: "2026-10-22",
      workout_type: "rest",
      target_distance_meters: null,
      target_duration_minutes: 0,
    };
    const schema = coachToolDefinitions.generate_training_plan.inputSchema;

    const parsed = schema.safeParse({
      title: "Constrained reset",
      goal_id: "335cbb02-356c-4faa-8d8b-a21aa493735a",
      workouts: [restDay, { ...restDay, target_distance_meters: 0 }],
      training_model: "performance",
    });
    const negative = schema.safeParse({
      workouts: [{ ...restDay, target_duration_minutes: -1 }],
    });

    expect(parsed.success).toBe(true);
    expect(negative.success).toBe(false);
  });

  it("accepts complete and abandon actions without a goal payload", () => {
    for (const action of ["complete", "abandon"] as const) {
      const parsed = coachToolDefinitions.update_goals.inputSchema.safeParse({
        action,
        goal_id: "goal-1",
      });

      expect(
        parsed.success,
        `${action} should be a valid update_goals call`,
      ).toBe(true);
    }
  });

  it("accepts complete and abandon actions with an explicit null goal", () => {
    // Real preview payload previously rejected as "Invalid JSON input for tool".
    for (const action of ["complete", "abandon"] as const) {
      const parsed = coachToolDefinitions.update_goals.inputSchema.safeParse({
        goal: null,
        action,
        goal_id: "21a5eb90-b47d-49bc-af20-1a19cba0d041",
      });

      expect(
        parsed.success,
        `${action} with goal: null should be a valid update_goals call`,
      ).toBe(true);
    }
  });

  it("validates update_goals payloads by action", () => {
    const partialUpdate =
      coachToolDefinitions.update_goals.inputSchema.safeParse({
        action: "update",
        goal_id: "goal-1",
        goal: { title: "Sharpen for Leadville" },
      });
    const incompleteCreate =
      coachToolDefinitions.update_goals.inputSchema.safeParse({
        action: "create",
        goal: { title: "Sharpen for Leadville" },
      });
    const missingGoalId =
      coachToolDefinitions.update_goals.inputSchema.safeParse({
        action: "complete",
      });
    const terminalGoalPayload =
      coachToolDefinitions.update_goals.inputSchema.safeParse({
        action: "complete",
        goal_id: "goal-1",
        goal: { title: "Ignored title" },
      });

    expect(partialUpdate.success).toBe(true);
    expect(incompleteCreate.success).toBe(false);
    expect(missingGoalId.success).toBe(false);
    expect(terminalGoalPayload.success).toBe(false);
  });

  it("emits OpenAI-compatible schemas for all coach tools", () => {
    for (const [name, definition] of Object.entries(coachToolDefinitions)) {
      const jsonSchema = z.toJSONSchema(definition.inputSchema);

      expect(() =>
        assertTypedAdditionalProperties(jsonSchema, name),
      ).not.toThrow();
    }
  });

  it("validates profile onboarding, recovery, and schedule domain field names", () => {
    const fullProfileFields = {
      biological_sex: "not_specified" as const,
      birth_date: null,
      coaching_state: null,
      constraints: null,
      dietary_restrictions: ["vegetarian"],
      display_name: null,
      height_cm: null,
      hormone_status: "not_specified" as const,
      injuries_rehab: null,
      max_hr_bpm: null,
      notes: null,
      nutrition_notes: null,
      onboarding_collected: { nutrition: true },
      primary_sports: null,
      resting_hr_bpm: null,
      specialization_pct: null,
      weekly_available_hours: null,
      weight_kg: null,
    };
    expect(
      coachToolDefinitions.update_athlete_profile.inputSchema.parse({
        fields: fullProfileFields,
      }),
    ).toMatchObject({
      fields: {
        biological_sex: "not_specified",
        hormone_status: "not_specified",
        onboarding_collected: { nutrition: true },
      },
    });

    expect(() =>
      coachToolDefinitions.update_athlete_profile.inputSchema.parse({
        fields: { ...fullProfileFields, hormone_status: "not_provided" },
      }),
    ).toThrow();

    expect(
      coachToolDefinitions.save_recovery_data.inputSchema.parse({
        entries: [
          {
            body_battery: 55,
            hrv_ms: 48,
            log_date: "2026-05-30",
            notes: null,
            resting_hr_bpm: null,
            sleep_consistency_pct: null,
            sleep_duration_hours: 7.5,
            sleep_score: null,
            source: null,
            stress_score: 22,
            subjective_energy: 4,
          },
        ],
      }),
    ).toMatchObject({
      entries: [{ hrv_ms: 48, sleep_duration_hours: 7.5 }],
    });

    expect(
      coachToolDefinitions.update_schedule.inputSchema.parse({
        overrides: [
          {
            available: false,
            max_hours: 0,
            override_date: "2026-06-01",
            reason: "travel",
          },
        ],
        weekly_pattern: {
          monday: { available: true, max_hours: 1.5, notes: null },
        },
      }),
    ).toMatchObject({
      weekly_pattern: {
        monday: { available: true, max_hours: 1.5 },
      },
    });
  });
});

describe("coachToolDefinitions engine routing", () => {
  it("routes athlete profile updates to the engine with nutrition fields", async () => {
    const requests: Array<{ body: unknown; url: string }> = [];
    const fetchImpl = (
      url: RequestInfo | URL,
      init?: RequestInit,
    ): Promise<Response> => {
      requests.push({
        body: JSON.parse(String(init?.body)),
        url: String(url),
      });

      return Promise.resolve(
        new Response(JSON.stringify({ status: "ok" }), {
          headers: { "Content-Type": "application/json" },
          status: 200,
        }),
      );
    };
    const tools = createCoachTools({
      accessToken: "token",
      baseUrl: "https://coach.test",
      fetchImpl,
    });

    await (
      tools["update_athlete_profile"] as {
        execute: (input: unknown) => Promise<unknown>;
      }
    ).execute({
      fields: {
        dietary_restrictions: ["vegetarian"],
        onboarding_collected: { nutrition: true },
      },
      user_id: "ignored-client-user",
    });

    expect(requests).toEqual([
      {
        body: {
          fields: {
            dietary_restrictions: ["vegetarian"],
            onboarding_collected: { nutrition: true },
          },
        },
        url: "https://coach.test/api/engine/update-athlete-profile",
      },
    ]);
  });

  it("executes save_activity_from_text by calling the engine text activity endpoint", async () => {
    const requests: Array<{ body: unknown; url: string }> = [];
    const fetchImpl = (
      url: RequestInfo | URL,
      init?: RequestInit,
    ): Promise<Response> => {
      requests.push({
        body: JSON.parse(String(init?.body)),
        url: String(url),
      });

      return Promise.resolve(
        new Response(
          JSON.stringify({
            activity: {
              activity_summary: {
                estimates: { estimated_duration_moving_s: 1140 },
              },
              id: "activity-1",
              source: "text_extract",
            },
            status: "saved",
          }),
          {
            headers: { "Content-Type": "application/json" },
            status: 200,
          },
        ),
      );
    };
    const tools = createCoachTools({
      accessToken: "token",
      baseUrl: "https://coach.test",
      fetchImpl,
    });

    const result = await (
      tools["save_activity_from_text"] as {
        execute: (input: unknown) => Promise<unknown>;
      }
    ).execute({
      text: "Log an easy run, RPE 3.",
      user_id: "ignored-client-user",
    });

    expect(result).toEqual({
      activity: {
        activity_summary: {
          estimates: { estimated_duration_moving_s: 1140 },
        },
        id: "activity-1",
        source: "text_extract",
      },
      status: "saved",
    });
    expect(requests).toEqual([
      {
        body: { text: "Log an easy run, RPE 3." },
        url: "https://coach.test/api/engine/save-activity-from-text",
      },
    ]);
  });

  it("saves only image workouts shown as done (#700)", () => {
    const description =
      coachToolDefinitions.save_activities_from_image.description;
    expect(description).toContain(
      "never save a planned or scheduled session it does not show as completed",
    );
  });

  it("warns that image retries can be ambiguous", () => {
    const description =
      coachToolDefinitions.save_activities_from_image.description;
    expect(description).toContain("retries are not always safe");
    expect(description).toContain(
      "disclose every workout in possible_existing_activities",
    );
    expect(description).toContain("If no confirmation_token is returned");
    expect(description).toContain(
      "Only if the athlete confirms another workout",
    );
    expect(description).toContain(
      "confirmation_token as key_change_confirmation",
    );
  });

  it("validates image workout rows against the engine bounds (#700)", () => {
    const schema = coachToolDefinitions.save_activities_from_image.inputSchema;
    const row = {
      activity_date: "2026-12-08",
      sport: "E-Bike Ride",
      title: "Morning commute",
      duration_seconds: 1500,
      distance_meters: 9000,
      elevation_gain_meters: null,
      avg_hr_bpm: 120,
      max_hr_bpm: null,
      avg_power_watts: null,
      tss: null,
      confirmed_distinct: null,
      key_change_confirmation: null,
    };
    const input = {
      image_url: "https://pub.example.r2.dev/users/a/chat-attachment/log.png",
      source_app: "Garmin Connect",
      activities: [row],
    };

    expect(schema.parse(input)).toEqual(input);
    expect(schema.safeParse({ ...input, activities: [] }).success).toBe(false);
    expect(
      schema.safeParse({ ...input, activities: Array(61).fill(row) }).success,
    ).toBe(false);
    const spanning = (activityDate: string): unknown => ({
      ...input,
      activities: [row, { ...row, activity_date: activityDate }],
    });
    expect(schema.safeParse(spanning("2026-09-07")).success).toBe(true);
    expect(schema.safeParse(spanning("2026-09-06")).success).toBe(false);
    for (const invalid of [
      { activity_date: "Dec 8" },
      { sport: " " },
      { duration_seconds: 0 },
      { avg_hr_bpm: 400 },
      { key_change_confirmation: "not a token" },
      { rpe: 5 },
    ]) {
      expect(
        schema.safeParse({ ...input, activities: [{ ...row, ...invalid }] })
          .success,
      ).toBe(false);
    }
    // Nullable, not optional: OpenAI strict schemas require every nested key.
    const withoutTitle = Object.fromEntries(
      Object.entries(row).filter(([key]) => key !== "title"),
    );
    expect(
      schema.safeParse({ ...input, activities: [withoutTitle] }).success,
    ).toBe(false);
  });

  it("dispatches image workout saves one at a time (#700)", async () => {
    const order: string[] = [];
    const release: Array<() => void> = [];
    const fetchImpl = (
      url: RequestInfo | URL,
      init?: RequestInit,
    ): Promise<Response> => {
      const body = JSON.parse(String(init?.body)) as {
        source_app: string;
        user_id?: string;
      };
      expect(String(url)).toBe(
        "https://coach.test/api/engine/save-activities-from-image",
      );
      expect(body.user_id).toBeUndefined();
      order.push(`start ${body.source_app}`);
      return new Promise((resolve) => {
        release.push(() => {
          order.push(`end ${body.source_app}`);
          resolve(
            new Response(JSON.stringify({ saved_count: 1 }), { status: 200 }),
          );
        });
      });
    };
    const tools = createCoachTools({
      accessToken: "token",
      baseUrl: "https://coach.test",
      fetchImpl,
    });
    const save = tools["save_activities_from_image"] as {
      execute: (input: unknown) => Promise<unknown>;
    };
    const call = (sourceApp: string): Promise<unknown> =>
      save.execute({
        image_url: null,
        source_app: sourceApp,
        user_id: "spoofed",
        activities: [],
      });

    const first = call("first");
    const second = call("second");
    await vi.waitFor(() => expect(order).toEqual(["start first"]));
    release.shift()!();
    await expect(first).resolves.toEqual({ saved_count: 1 });
    await vi.waitFor(() =>
      expect(order).toEqual(["start first", "end first", "start second"]),
    );
    release.shift()!();
    await expect(second).resolves.toEqual({ saved_count: 1 });
  });

  it("blocks the next image save if an earlier outcome is unknown", async () => {
    let calls = 0;
    const fetchImpl = (): Promise<Response> => {
      calls += 1;
      return Promise.resolve(
        calls === 1
          ? new Response("unavailable", { status: 503 })
          : new Response(JSON.stringify({ saved_count: 0 }), { status: 200 }),
      );
    };
    const tools = createCoachTools({
      accessToken: "token",
      baseUrl: "https://coach.test",
      fetchImpl,
    });
    const save = tools["save_activities_from_image"] as {
      execute: (input: unknown) => Promise<unknown>;
    };
    const input = { image_url: null, source_app: null, activities: [] };

    const failed = save.execute(input);
    const next = save.execute(input);

    await expect(failed).rejects.toThrow(/HTTP 503/);
    await expect(next).rejects.toThrow(/earlier save could not be confirmed/);
    expect(calls).toBe(1);
  });

  it("allows a corrected image save in the same context after a pre-write 4xx rejection", async () => {
    let calls = 0;
    const fetchImpl = (): Promise<Response> => {
      calls += 1;
      return Promise.resolve(
        calls === 1
          ? new Response("span too wide", { status: 422 })
          : new Response(JSON.stringify({ saved_count: 2 }), { status: 200 }),
      );
    };
    const tools = createCoachTools({
      accessToken: "token",
      baseUrl: "https://coach.test",
      fetchImpl,
    });
    const save = tools["save_activities_from_image"] as {
      execute: (input: unknown) => Promise<unknown>;
    };
    const input = { image_url: null, source_app: null, activities: [] };

    await expect(save.execute(input)).rejects.toThrow(/HTTP 422/);
    await expect(save.execute(input)).resolves.toEqual({ saved_count: 2 });
    expect(calls).toBe(2);
  });

  it("still blocks follow-up image saves after a 408 request timeout", async () => {
    let calls = 0;
    const fetchImpl = (): Promise<Response> => {
      calls += 1;
      return Promise.resolve(new Response("timeout", { status: 408 }));
    };
    const tools = createCoachTools({
      accessToken: "token",
      baseUrl: "https://coach.test",
      fetchImpl,
    });
    const save = tools["save_activities_from_image"] as {
      execute: (input: unknown) => Promise<unknown>;
    };
    const input = { image_url: null, source_app: null, activities: [] };

    await expect(save.execute(input)).rejects.toThrow(/HTTP 408/);
    await expect(save.execute(input)).rejects.toThrow(
      /earlier save could not be confirmed/,
    );
    expect(calls).toBe(1);
  });

  it("validates and dispatches explicit activity corrections", async () => {
    const input = {
      activity_id: "e0146029-c788-4d7f-9af5-c230500279ab",
      sport: "strength",
      activity_date: null,
      rpe: null,
      athlete_notes: null,
      fatigue_notes: null,
      fueling_notes: null,
    };
    const schema = coachToolDefinitions.update_activity.inputSchema;
    expect(schema.parse(input)).toEqual(input);
    expect(
      schema.safeParse({ ...input, activity_id: "guessed-id" }).success,
    ).toBe(false);
    expect(
      schema.safeParse({ ...input, activity_date: "2026-02-30" }).success,
    ).toBe(false);
    expect(schema.safeParse({ ...input, rpe: 11 }).success).toBe(false);
    expect(schema.safeParse({ ...input, duration_seconds: 1800 }).success).toBe(
      false,
    );
    expect(
      coachToolDefinitions.save_activity_from_text.inputSchema.safeParse({
        activity_id: input.activity_id,
        text: "Correct an existing activity",
      }).success,
    ).toBe(false);

    const output = { status: "updated", changed_fields: ["sport"] };
    const { fetchImpl, requests } = createRecordingFetch(output);
    const tools = createCoachTools({
      accessToken: "token",
      baseUrl: "https://coach.test",
      fetchImpl,
    });
    const update = tools["update_activity"] as {
      execute: (input: unknown) => Promise<unknown>;
    };
    await expect(update.execute(input)).resolves.toEqual(output);
    expect(requests).toEqual([
      { body: input, url: "https://coach.test/api/engine/update-activity" },
    ]);
  });

  it.each([
    ["application/vnd.garmin.fit", "ride.fit"],
    ["application/gpx+xml", "run.gpx"],
    ["application/vnd.garmin.tcx+xml", "run.tcx"],
  ])(
    "redirects a %s upload stub passed to save_activity_from_text to process_uploaded_file",
    async (contentType, filename) => {
      const { fetchImpl, requests } = createRecordingFetch({
        activity: { duration_seconds: 5880, sport: "cycling" },
        status: "saved",
      });
      const tools = createCoachTools({
        accessToken: "token",
        baseUrl: "https://coach.test",
        fetchImpl,
      });

      const objectKey = `users/athlete-1/chat-attachment/2026/07/06/${filename}`;
      const publicUrl = `https://cdn.example.com/${filename}`;
      const stub =
        `Uploaded file: ${filename}\r\n` +
        `content_type=${contentType}\r\n` +
        `public_url=${publicUrl}\r\n` +
        `object_key=${objectKey}`;

      const result = await (
        tools["save_activity_from_text"] as {
          execute: (input: unknown) => Promise<unknown>;
        }
      ).execute({ text: stub });

      expect(result).toEqual({
        activity: { duration_seconds: 5880, sport: "cycling" },
        status: "saved",
      });
      expect(requests).toEqual([
        {
          body: {
            content_type: contentType,
            filename,
            object_key: objectKey,
            public_url: publicUrl,
          },
          url: "https://coach.test/api/engine/process-uploaded-file",
        },
      ]);
    },
  );

  it.each([
    ["application/zip", "garmin-export.zip"],
    ["application/x-zip-compressed", "activities.zip"],
  ])(
    "redirects a %s upload stub passed to save_activity_from_text to the zip unpacker",
    async (contentType, filename) => {
      const { fetchImpl, requests } = createRecordingFetch({
        processed: [{ activity: { sport: "running" }, kind: "activity" }],
        skipped_count: 0,
        status: "ok",
      });
      const tools = createCoachTools({
        accessToken: "token",
        baseUrl: "https://coach.test",
        fetchImpl,
      });

      const objectKey = `users/athlete-1/chat-attachment/2026/07/06/${filename}`;
      const publicUrl = `https://cdn.example.com/${filename}`;
      const stub =
        `Uploaded file: ${filename}\r\n` +
        `content_type=${contentType}\r\n` +
        `public_url=${publicUrl}\r\n` +
        `object_key=${objectKey}`;

      const result = await (
        tools["save_activity_from_text"] as {
          execute: (input: unknown) => Promise<unknown>;
        }
      ).execute({ text: stub });

      expect(result).toEqual({
        processed: [{ activity: { sport: "running" }, kind: "activity" }],
        skipped_count: 0,
        status: "ok",
      });
      expect(requests).toEqual([
        {
          body: {
            content_type: contentType,
            filename,
            object_key: objectKey,
            public_url: publicUrl,
          },
          url: "https://coach.test/api/engine/process-uploaded-zip",
        },
      ]);
    },
  );

  it("does not redirect ordinary free-text activity descriptions", async () => {
    const { fetchImpl, requests } = createRecordingFetch({ status: "saved" });
    const tools = createCoachTools({
      accessToken: "token",
      baseUrl: "https://coach.test",
      fetchImpl,
    });

    await (
      tools["save_activity_from_text"] as {
        execute: (input: unknown) => Promise<unknown>;
      }
    ).execute({ text: "Add RPE 9 and two gels." });

    expect(requests).toEqual([
      {
        body: { text: "Add RPE 9 and two gels." },
        url: "https://coach.test/api/engine/save-activity-from-text",
      },
    ]);
  });

  it("does not redirect a stub-shaped text for a non-activity content_type", async () => {
    const { fetchImpl, requests } = createRecordingFetch({ status: "saved" });
    const tools = createCoachTools({
      accessToken: "token",
      baseUrl: "https://coach.test",
      fetchImpl,
    });

    const stub =
      "Uploaded file: notes.pdf\n" +
      "content_type=application/pdf\n" +
      "public_url=https://cdn.example.com/notes.pdf\n" +
      "object_key=users/athlete-1/chat-attachment/2026/07/06/notes.pdf";

    await (
      tools["save_activity_from_text"] as {
        execute: (input: unknown) => Promise<unknown>;
      }
    ).execute({ text: stub });

    expect(requests).toEqual([
      {
        body: { text: stub },
        url: "https://coach.test/api/engine/save-activity-from-text",
      },
    ]);
  });

  it("routes analyze_w_prime_balance to the engine endpoint and strips client user_id", async () => {
    const engineResponse = {
      cp_watts: 250,
      segments: [],
      summary: { exhausted: false, feasible: true, min_w_prime_joules: 8000 },
      w_prime_joules: 20_000,
    };
    const { fetchImpl, requests } = createRecordingFetch(engineResponse);
    const tools = createCoachTools({
      accessToken: "token",
      baseUrl: "https://coach.test",
      fetchImpl,
    });
    const segments = [
      { duration_seconds: 120, label: "hard", power_watts: 350 },
      { duration_seconds: 300, label: null, power_watts: 100 },
    ];

    const result = await (
      tools["analyze_w_prime_balance"] as {
        execute: (input: unknown) => Promise<unknown>;
      }
    ).execute({
      cp_watts: 250,
      segments,
      user_id: "ignored-client-user",
      w_prime_joules: 20_000,
    });

    expect(result).toEqual(engineResponse);
    expect(requests).toEqual([
      {
        body: {
          cp_watts: 250,
          segments,
          w_prime_joules: 20_000,
        },
        url: "https://coach.test/api/engine/analyze-w-prime-balance",
      },
    ]);
  });

  it("routes analyze_aerobic_decoupling to the engine endpoint and strips client user_id", async () => {
    const responseBody = {
      hr_power_regression: null,
      lt1_estimate: null,
      session_decoupling: {
        classification: "moderate_drift",
        decoupling_pct: 5,
      },
    };
    const { fetchImpl, requests } = createRecordingFetch(responseBody);
    const tools = createCoachTools({
      accessToken: "token",
      baseUrl: "https://coach.test",
      fetchImpl,
    });
    const payload = {
      first_half: { avg_hr_bpm: 140, avg_power_watts: 200 },
      second_half: { avg_hr_bpm: 147, avg_power_watts: 200 },
      segments: null,
      sessions: null,
      total_duration_seconds: 3600,
    };

    const result = await (
      tools["analyze_aerobic_decoupling"] as {
        execute: (input: unknown) => Promise<unknown>;
      }
    ).execute({ ...payload, user_id: "ignored-client-user" });

    expect(result).toEqual(responseBody);
    expect(requests).toEqual([
      {
        body: payload,
        url: "https://coach.test/api/engine/analyze-aerobic-decoupling",
      },
    ]);
  });

  it("routes analyze_hrv_baseline to the engine HRV baseline endpoint", async () => {
    const responseBody = {
      autonomic_state: "normal",
      rolling_z_score: 0.1,
      status: "ready",
    };
    const { fetchImpl, requests } = createRecordingFetch(responseBody);
    const tools = createCoachTools({
      accessToken: "token",
      baseUrl: "https://coach.test",
      fetchImpl,
    });

    const result = await (
      tools["analyze_hrv_baseline"] as {
        execute: (input: unknown) => Promise<unknown>;
      }
    ).execute({
      as_of_date: "2026-03-31",
      baseline_window_days: null,
      readings: null,
      rolling_window_days: null,
      user_id: "ignored-client-user",
    });

    expect(result).toEqual(responseBody);
    expect(requests).toEqual([
      {
        body: {
          as_of_date: "2026-03-31",
          baseline_window_days: null,
          readings: null,
          rolling_window_days: null,
        },
        url: "https://coach.test/api/engine/analyze-hrv-baseline",
      },
    ]);
  });
});

describe("coachToolDefinitions plan and profile routing", () => {
  it("routes get_compliance_summary to the engine compliance endpoint", async () => {
    const requests: Array<{ body: unknown; url: string }> = [];
    const fetchImpl = (
      url: RequestInfo | URL,
      init?: RequestInit,
    ): Promise<Response> => {
      requests.push({
        body: JSON.parse(String(init?.body)),
        url: String(url),
      });

      return Promise.resolve(
        new Response(JSON.stringify({ compliance_pct: 66.7, status: "ok" }), {
          headers: { "Content-Type": "application/json" },
          status: 200,
        }),
      );
    };
    const tools = createCoachTools({
      accessToken: "token",
      baseUrl: "https://coach.test",
      fetchImpl,
    });

    const result = await (
      tools["get_compliance_summary"] as {
        execute: (input: unknown) => Promise<unknown>;
      }
    ).execute({ user_id: "ignored-client-user" });

    expect(result).toEqual({ compliance_pct: 66.7, status: "ok" });
    expect(requests).toEqual([
      {
        body: {},
        url: "https://coach.test/api/engine/get-compliance-summary",
      },
    ]);
  });

  it("routes resolve_plan_workout to the engine with coach provenance", async () => {
    const requests: Array<{ body: unknown; url: string }> = [];
    const fetchImpl = (
      url: RequestInfo | URL,
      init?: RequestInit,
    ): Promise<Response> => {
      requests.push({
        body: JSON.parse(String(init?.body)),
        url: String(url),
      });

      return Promise.resolve(
        new Response(JSON.stringify({ workout: { status: "skipped" } }), {
          headers: { "Content-Type": "application/json" },
          status: 200,
        }),
      );
    };
    const tools = createCoachTools({
      accessToken: "token",
      baseUrl: "https://coach.test",
      fetchImpl,
    });

    const result = await (
      tools["resolve_plan_workout"] as {
        execute: (input: unknown) => Promise<unknown>;
      }
    ).execute({
      activity_id: null,
      outcome: "skipped",
      plan_workout_id: "workout-1",
      user_id: "ignored-client-user",
    });

    expect(result).toEqual({ workout: { status: "skipped" } });
    expect(requests).toEqual([
      {
        body: {
          activity_id: null,
          outcome: "skipped",
          plan_workout_id: "workout-1",
          source: "coach",
        },
        url: "https://coach.test/api/engine/resolve-plan-workout",
      },
    ]);
  });

  it("routes adjust_plan to the engine adjust endpoint and strips client user_id", async () => {
    const requests: Array<{ body: unknown; url: string }> = [];
    const fetchImpl = (
      url: RequestInfo | URL,
      init?: RequestInit,
    ): Promise<Response> => {
      requests.push({
        body: JSON.parse(String(init?.body)),
        url: String(url),
      });

      return Promise.resolve(
        new Response(
          JSON.stringify({ plan_id: "plan-1", status: "adjusted" }),
          {
            headers: { "Content-Type": "application/json" },
            status: 200,
          },
        ),
      );
    };
    const tools = createCoachTools({
      accessToken: "token",
      baseUrl: "https://coach.test",
      fetchImpl,
    });

    const result = await (
      tools["adjust_plan"] as {
        execute: (input: unknown) => Promise<unknown>;
      }
    ).execute({
      plan_id: "plan-1",
      reason: "Ease off next week",
      user_id: "ignored-client-user",
    });

    // The mapping must resolve — no pending_implementation fallthrough.
    expect(result).toEqual({ plan_id: "plan-1", status: "adjusted" });
    expect(requests).toEqual([
      {
        body: { plan_id: "plan-1", reason: "Ease off next week" },
        url: "https://coach.test/api/engine/adjust-plan",
      },
    ]);
  });

  it("routes recalibrate_thresholds to the engine recalibrate endpoint", async () => {
    const requests: Array<{ body: unknown; url: string }> = [];
    const fetchImpl = (
      url: RequestInfo | URL,
      init?: RequestInit,
    ): Promise<Response> => {
      requests.push({
        body: JSON.parse(String(init?.body)),
        url: String(url),
      });

      return Promise.resolve(
        new Response(
          JSON.stringify({
            results: [
              {
                candidate_id: "candidate-1",
                confidence: "high",
                explanation: "…",
                sport: "running",
                status: "candidate_queued",
              },
            ],
          }),
          {
            headers: { "Content-Type": "application/json" },
            status: 200,
          },
        ),
      );
    };
    const tools = createCoachTools({
      accessToken: "token",
      baseUrl: "https://coach.test",
      fetchImpl,
    });

    const result = await (
      tools["recalibrate_thresholds"] as {
        execute: (input: unknown) => Promise<unknown>;
      }
    ).execute({});

    // The mapping must resolve — no pending_implementation fallthrough.
    expect(result).not.toEqual({
      input: {},
      status: "pending_implementation",
      tool: "recalibrate_thresholds",
    });
    expect(requests).toEqual([
      {
        body: {},
        url: "https://coach.test/api/engine/recalibrate-thresholds",
      },
    ]);
  });

  it("routes model_banister_performance to the engine Banister endpoint", async () => {
    const responseBody = {
      as_of_date: "2026-06-15",
      current: {
        daily_tss: 80,
        date: "2026-06-15",
        fatigue: 80,
        fitness: 80,
        performance: -80,
      },
    };
    const { fetchImpl, requests } = createRecordingFetch(responseBody);
    const tools = createCoachTools({
      accessToken: "token",
      baseUrl: "https://coach.test",
      fetchImpl,
    });
    const input = {
      as_of_date: "2026-06-15",
      baseline_performance: null,
      daily_loads: null,
      k_fatigue: null,
      k_fitness: null,
      planned_loads: null,
      projection_days: 14,
      sport: "cycling",
      tau_fatigue_days: null,
      tau_fitness_days: null,
    };

    const result = await (
      tools["model_banister_performance"] as {
        execute: (payload: unknown) => Promise<unknown>;
      }
    ).execute(input);

    expect(result).toEqual(responseBody);
    expect(requests).toEqual([
      {
        body: input,
        url: "https://coach.test/api/engine/model-banister",
      },
    ]);
  });

  it("routes save_recovery_data to the engine and strips any client-sent user_id", async () => {
    const requests: Array<{ body: unknown; url: string }> = [];
    const fetchImpl = (
      url: RequestInfo | URL,
      init?: RequestInit,
    ): Promise<Response> => {
      requests.push({
        body: JSON.parse(String(init?.body)),
        url: String(url),
      });

      return Promise.resolve(
        new Response(JSON.stringify({ count: 1, saved: [{ id: "rec-1" }] }), {
          headers: { "Content-Type": "application/json" },
          status: 200,
        }),
      );
    };
    const tools = createCoachTools({
      accessToken: "token",
      baseUrl: "https://coach.test",
      fetchImpl,
    });

    const result = await (
      tools["save_recovery_data"] as {
        execute: (input: unknown) => Promise<unknown>;
      }
    ).execute({
      entries: [
        {
          hrv_ms: 48,
          log_date: "2026-05-30",
          sleep_duration_hours: 7.5,
        },
      ],
      user_id: "ignored-client-user",
    });

    expect(result).toEqual({ count: 1, saved: [{ id: "rec-1" }] });
    expect(requests).toEqual([
      {
        body: {
          entries: [
            {
              hrv_ms: 48,
              log_date: "2026-05-30",
              sleep_duration_hours: 7.5,
            },
          ],
        },
        url: "https://coach.test/api/engine/save-recovery-data",
      },
    ]);
  });

  it("routes goal updates to the engine and strips any client-sent user_id", async () => {
    const requests: Array<{ body: unknown; url: string }> = [];
    const fetchImpl = (
      url: RequestInfo | URL,
      init?: RequestInit,
    ): Promise<Response> => {
      requests.push({
        body: JSON.parse(String(init?.body)),
        url: String(url),
      });

      return Promise.resolve(
        new Response(JSON.stringify({ id: "goal-new", status: "active" }), {
          headers: { "Content-Type": "application/json" },
          status: 200,
        }),
      );
    };
    const tools = createCoachTools({
      accessToken: "token",
      baseUrl: "https://coach.test",
      fetchImpl,
    });

    const result = await (
      tools["update_goals"] as {
        execute: (input: unknown) => Promise<unknown>;
      }
    ).execute({
      action: "create",
      goal: {
        goal_type: "event",
        title: "Leadville 100",
        sport: "cycling",
      },
      user_id: "ignored-client-user",
    });
    const completeResult = await (
      tools["update_goals"] as {
        execute: (input: unknown) => Promise<unknown>;
      }
    ).execute({
      action: "complete",
      goal_id: "goal-new",
      user_id: "ignored-client-user",
    });

    expect(result).toEqual({ id: "goal-new", status: "active" });
    expect(completeResult).toEqual({ id: "goal-new", status: "active" });
    expect(requests).toEqual([
      {
        body: {
          action: "create",
          goal: {
            goal_type: "event",
            title: "Leadville 100",
            sport: "cycling",
          },
        },
        url: "https://coach.test/api/engine/update-goals",
      },
      {
        body: {
          action: "complete",
          goal_id: "goal-new",
        },
        url: "https://coach.test/api/engine/update-goals",
      },
    ]);
  });
});

describe("coachToolDefinitions upload handling", () => {
  it("keeps long activity text extraction requests alive past 30 seconds", async () => {
    vi.useFakeTimers();
    let requestSignal: AbortSignal | undefined;
    let resolveResponse:
      | ((response: Response | PromiseLike<Response>) => void)
      | undefined;
    const fetchImpl = (
      _url: RequestInfo | URL,
      init?: RequestInit,
    ): Promise<Response> => {
      requestSignal = init?.signal ?? undefined;
      return new Promise<Response>((resolve) => {
        resolveResponse = resolve;
      });
    };
    const tools = createCoachTools({
      accessToken: "token",
      baseUrl: "https://coach.test",
      fetchImpl,
    });

    try {
      const resultPromise = (
        tools["save_activity_from_text"] as {
          execute: (input: unknown) => Promise<unknown>;
        }
      ).execute({ text: "Hard ride with two gels." });

      await vi.advanceTimersByTimeAsync(30_001);
      expect(requestSignal?.aborted).toBe(false);

      resolveResponse?.(
        new Response(JSON.stringify({ status: "saved" }), {
          headers: { "Content-Type": "application/json" },
          status: 200,
        }),
      );
      await expect(resultPromise).resolves.toEqual({ status: "saved" });
    } finally {
      vi.useRealTimers();
    }
  });

  it("describes zip handling and the no_processable_files outcome for the coach", () => {
    const description = coachToolDefinitions.process_uploaded_file.description;

    expect(description).toContain(".zip");
    expect(description).toContain("unpacked server-side");
    expect(description).toContain("no_processable_files");
  });

  it("tells the coach that a course result was not saved", () => {
    // The backend refuses to log a course, but the model still has to describe it
    // honestly — reporting a planned route as a completed workout is the failure
    // this wording exists to prevent.
    const description = coachToolDefinitions.process_uploaded_file.description;

    expect(description).toContain("Check the 'kind' field on every result");
    expect(description).toContain(
      "'activity' is a workout the athlete completed and it has been saved",
    );
    expect(description).toContain("'course' is a route they plan to do");
    expect(description).toContain("nothing was written");
    expect(description).toContain(
      "treating it as completed would credit them with a workout they have not done",
    );
  });

  it.each([
    ["application/zip", "garmin-export.zip"],
    ["application/x-zip-compressed", "garmin-export.zip"],
  ])(
    "routes a %s upload to process-uploaded-zip",
    async (contentType, filename) => {
      const { fetchImpl, requests } = createRecordingFetch({
        processed: [{ kind: "activity" }],
        skipped_count: 0,
        status: "ok",
      });
      const tools = createCoachTools({
        accessToken: "token",
        baseUrl: "https://coach.test",
        fetchImpl,
      });

      const objectKey = `users/athlete-1/chat-attachment/2026/07/06/${filename}`;
      const publicUrl = `https://cdn.example.com/${filename}`;

      const result = await (
        tools["process_uploaded_file"] as {
          execute: (input: unknown) => Promise<unknown>;
        }
      ).execute({
        content_type: contentType,
        filename,
        object_key: objectKey,
        public_url: publicUrl,
        user_id: "ignored-client-user",
      });

      expect(result).toEqual({
        processed: [{ kind: "activity" }],
        skipped_count: 0,
        status: "ok",
      });
      expect(requests).toEqual([
        {
          body: {
            content_type: contentType,
            filename,
            object_key: objectKey,
            public_url: publicUrl,
          },
          url: "https://coach.test/api/engine/process-uploaded-zip",
        },
      ]);
    },
  );

  it("routes a .zip filename with a generic content_type to process-uploaded-zip", async () => {
    // resolveContentType only infers gpx/fit/tcx from filename, so a zip with a
    // generic/missing content_type must still be detected as a zip by filename.
    const { fetchImpl, requests } = createRecordingFetch({
      processed: [],
      skipped_count: 0,
      status: "no_processable_files",
    });
    const tools = createCoachTools({
      accessToken: "token",
      baseUrl: "https://coach.test",
      fetchImpl,
    });

    await (
      tools["process_uploaded_file"] as {
        execute: (input: unknown) => Promise<unknown>;
      }
    ).execute({
      content_type: "application/octet-stream",
      filename: "garmin-export.zip",
      object_key:
        "users/athlete-1/chat-attachment/2026/07/06/garmin-export.zip",
      public_url: "https://cdn.example.com/garmin-export.zip",
    });

    expect(requests).toEqual([
      {
        body: {
          content_type: "application/octet-stream",
          filename: "garmin-export.zip",
          object_key:
            "users/athlete-1/chat-attachment/2026/07/06/garmin-export.zip",
          public_url: "https://cdn.example.com/garmin-export.zip",
        },
        url: "https://coach.test/api/engine/process-uploaded-zip",
      },
    ]);
  });

  it("does not route a .zip upload to any engine endpoint when object_key is missing", async () => {
    const { fetchImpl, requests } = createRecordingFetch({ status: "ok" });
    const tools = createCoachTools({
      accessToken: "token",
      baseUrl: "https://coach.test",
      fetchImpl,
    });

    const result = await (
      tools["process_uploaded_file"] as {
        execute: (input: unknown) => Promise<unknown>;
      }
    ).execute({
      content_type: "application/zip",
      filename: "garmin-export.zip",
      public_url: "https://cdn.example.com/garmin-export.zip",
    });

    expect(requests).toEqual([]);
    expect(result).toMatchObject({
      message: expect.stringContaining("Unsupported file type"),
      status: "unsupported_file_type",
      tool: "process_uploaded_file",
    });
  });

  it("forwards extra internal headers to engine tool calls", async () => {
    const requests: Array<{ headers: Headers; url: string }> = [];
    const fetchImpl = (
      url: RequestInfo | URL,
      init?: RequestInit,
    ): Promise<Response> => {
      requests.push({
        headers: new Headers(init?.headers),
        url: String(url),
      });

      return Promise.resolve(
        new Response(JSON.stringify({ status: "ok" }), {
          headers: { "Content-Type": "application/json" },
          status: 200,
        }),
      );
    };
    const tools = createCoachTools({
      accessToken: "token",
      baseUrl: "https://coach.test",
      extraHeaders: { "x-vercel-protection-bypass": "preview-bypass" },
      fetchImpl,
    });

    await (
      tools["get_recent_activities"] as {
        execute: (input: unknown) => Promise<unknown>;
      }
    ).execute({ limit: 1 });

    expect(requests).toHaveLength(1);
    const request = requests[0];
    if (request === undefined) {
      throw new Error("Expected one engine request.");
    }
    expect(request.url).toBe(
      "https://coach.test/api/engine/get-recent-activities",
    );
    expect(request.headers.get("authorization")).toBe("Bearer token");
    expect(request.headers.get("content-type")).toBe("application/json");
    expect(request.headers.get("x-vercel-protection-bypass")).toBe(
      "preview-bypass",
    );
  });

  it.each([
    {
      code: "duplicate_activity",
      activity_id: "c9e7f240-318b-46e2-9e43-0ea10fe24446",
      message: "Already imported.",
    },
    "Conflicts with existing data.",
  ])(
    "distinguishes an exact upload replay from a generic conflict: %j",
    async (detail) => {
      const tools = createCoachTools({
        accessToken: "token",
        baseUrl: "https://coach.test",
        fetchImpl: () =>
          Promise.resolve(Response.json({ detail }, { status: 409 })),
      });
      const result = await (
        tools["process_uploaded_file"] as {
          execute: (input: unknown) => Promise<unknown>;
        }
      ).execute({
        content_type: "application/vnd.garmin.fit",
        filename: "ride.fit",
        object_key: "users/athlete-1/chat-attachment/2026/07/06/ride.fit",
      });

      if (typeof detail === "string") {
        expect(result).toMatchObject({ status: "error" });
      } else {
        expect(result).toEqual({
          ...detail,
          kind: "duplicate_activity",
          status: "duplicate",
        });
      }
    },
  );

  it("returns an error result instead of throwing when the engine rejects a .fit upload", async () => {
    const fetchImpl = (): Promise<Response> =>
      Promise.resolve(
        new Response(
          JSON.stringify({
            detail:
              "Could not resolve the file reference in storage. Do not retry this file; report it to the athlete.",
          }),
          { status: 404 },
        ),
      );
    const tools = createCoachTools({
      accessToken: "token",
      baseUrl: "https://coach.test",
      fetchImpl,
    });

    const result = await (
      tools["process_uploaded_file"] as {
        execute: (input: unknown) => Promise<unknown>;
      }
    ).execute({
      content_type: "application/vnd.garmin.fit",
      filename: "ride.fit",
      object_key: "users/athlete-1/chat-attachment/2026/07/06/ride.fit",
      public_url: "https://cdn.example.com/ride.fit",
    });

    expect(result).toEqual({
      detail: expect.stringContaining("could not be processed"),
      status: "error",
    });
    // A retry re-sends the same failing reference and spends one of the turn's
    // few tool rounds (see ToolRoundBudget), so the result must not invite one
    // (Sentry 7633993901).
    const detail = (result as { detail: string }).detail;
    expect(detail).toContain("Do not retry");
    expect(detail).not.toMatch(/retry (with|using)/i);
  });

  it("returns an error result instead of throwing when the engine rejects a .zip upload", async () => {
    const fetchImpl = (): Promise<Response> =>
      Promise.resolve(new Response("Internal Server Error", { status: 500 }));
    const tools = createCoachTools({
      accessToken: "token",
      baseUrl: "https://coach.test",
      fetchImpl,
    });

    const result = await (
      tools["process_uploaded_file"] as {
        execute: (input: unknown) => Promise<unknown>;
      }
    ).execute({
      content_type: "application/zip",
      filename: "rides.zip",
      object_key: "users/athlete-1/chat-attachment/2026/07/06/rides.zip",
      public_url: "https://cdn.example.com/rides.zip",
    });

    expect(result).toEqual({
      detail: expect.stringContaining("could not be processed"),
      status: "error",
    });
  });

  it("returns a graceful result for unsupported uploaded file types", async () => {
    let fetchCalled = false;
    const fetchImpl = (): Promise<Response> => {
      fetchCalled = true;
      return Promise.resolve(new Response(null, { status: 200 }));
    };
    const tools = createCoachTools({
      accessToken: "token",
      baseUrl: "https://coach.test",
      fetchImpl,
    });

    const result = await (
      tools["process_uploaded_file"] as {
        execute: (input: unknown) => Promise<unknown>;
      }
    ).execute({
      content_type: "application/pdf",
      filename: "plan.pdf",
      object_key: "uploads/plan.pdf",
      public_url: "https://files.test/plan.pdf",
    });

    expect(fetchCalled).toBe(false);
    expect(result).toMatchObject({
      status: "unsupported_file_type",
      tool: "process_uploaded_file",
    });
  });
});

describe("createAgentCoachTools input validation errors", () => {
  const restDay = {
    description: "Full rest day.",
    phase_name: "constrained reset",
    sport: "rest",
    target_distance_meters: null,
    target_duration_minutes: 0,
    target_tss: null,
    title: "Rest",
    workout_date: "2026-10-22",
    workout_type: "rest",
  };

  beforeEach(() => {
    sentryMocks.captureException.mockClear();
    // Exercise detailed error handling only when the SDK is explicitly allowed
    // to retain parser details; production keeps its default redaction.
    vi.stubEnv("OPENAI_AGENTS_DONT_LOG_TOOL_DATA", "false");
  });

  afterEach(() => {
    vi.unstubAllEnvs();
  });

  function agentTool(
    name: string,
    fetchImpl: typeof fetch,
    updateCoachingMemory = vi.fn(),
  ): FunctionTool<CoachAgentRunContext> {
    const modelSession = {
      updateCoachingMemory,
    } as unknown as SupabaseAgentSession;
    const found = createAgentCoachTools({
      accessToken: "token",
      baseUrl: "https://coach.test",
      fetchImpl,
      modelSession,
    }).find((candidate) => candidate.name === name);
    if (found?.type !== "function") {
      throw new Error(`Missing function tool ${name}`);
    }
    return found;
  }

  function invoke(
    tool: FunctionTool<CoachAgentRunContext>,
    rawArgs: string,
  ): Promise<unknown> {
    return tool.invoke(
      new RunContext<CoachAgentRunContext>({
        hasActivityFileAttachment: false,
        toolCalled: false,
        toolRounds: new ToolRoundBudget(),
      }),
      rawArgs,
    );
  }

  it("respects SDK parser redaction without misreporting malformed JSON", async () => {
    vi.stubEnv("OPENAI_AGENTS_DONT_LOG_TOOL_DATA", "true");
    const { fetchImpl, requests } = createRecordingFetch({});
    const tool = agentTool("generate_training_plan", fetchImpl);

    const output = await invoke(
      tool,
      JSON.stringify({
        title: "Private athlete note",
        workouts: [{ ...restDay, target_duration_minutes: -5 }],
      }),
    );

    expect(requests).toEqual([]);
    expect(output).toContain("arguments did not match the tool input schema");
    expect(output).not.toContain("not valid JSON");
    expect(
      JSON.stringify(sentryMocks.captureException.mock.calls),
    ).not.toContain("Private athlete note");
  });

  it("names the failing fields to the model and reports them to Sentry at error level", async () => {
    const { fetchImpl, requests } = createRecordingFetch({});
    const tool = agentTool("generate_training_plan", fetchImpl);

    const output = await invoke(
      tool,
      JSON.stringify({
        title: "Constrained reset",
        goal_id: "335cbb02-356c-4faa-8d8b-a21aa493735a",
        workouts: [restDay, { ...restDay, target_duration_minutes: -5 }],
        training_model: "performance",
      }),
    );

    expect(requests).toEqual([]);
    expect(output).toEqual(
      expect.stringContaining(
        "Invalid input for generate_training_plan: workouts[1].target_duration_minutes:",
      ),
    );
    expect(output).not.toContain("Invalid JSON input for tool");
    expect(sentryMocks.captureException).toHaveBeenCalledTimes(1);
    const [, captureContext] = sentryMocks.captureException.mock.calls[0] as [
      unknown,
      {
        extra: { issues: string[] };
        fingerprint: string[];
        level: string;
        tags: Record<string, string>;
      },
    ];
    expect(captureContext.level).toBe("error");
    expect(captureContext.fingerprint).toEqual([
      "coach-tool-input-invalid",
      "generate_training_plan",
    ]);
    expect(captureContext.tags).toMatchObject({
      tool: "generate_training_plan",
    });
    expect(captureContext.extra.issues).toEqual([
      expect.stringMatching(/^workouts\[1\]\.target_duration_minutes: /),
    ]);
    // Raw arguments carry athlete data and must not be attached.
    expect(JSON.stringify(captureContext)).not.toContain("Full rest day.");
  });

  it("reports cross-field update_goals refinements with their path", async () => {
    const { fetchImpl } = createRecordingFetch({});
    const tool = agentTool("update_goals", fetchImpl);

    const output = await invoke(
      tool,
      JSON.stringify({ action: "complete", goal: null }),
    );

    expect(output).toEqual(
      expect.stringContaining(
        "Invalid input for update_goals: goal_id: goal_id is required for complete/abandon.",
      ),
    );
    expect(sentryMocks.captureException).toHaveBeenCalledWith(
      expect.anything(),
      expect.objectContaining({
        fingerprint: ["coach-tool-input-invalid", "update_goals"],
        level: "error",
      }),
    );
  });

  const memoryRecord = {
    id: "memory-1",
    category: "follow_up",
    statement: "Private athlete note",
    confidence: 0.8,
    sourceMessageIds: ["message-1"],
  };

  it("advertises the actual coaching-memory constraints in strict mode", () => {
    const tool = agentTool(
      "update_coaching_memory",
      createRecordingFetch({}).fetchImpl,
    );

    expect(tool.strict).toBe(true);
    expect(tool.parameters).toMatchObject({
      properties: {
        operation: {
          anyOf: [
            {
              properties: {
                record: {
                  required: expect.arrayContaining([
                    "sourceMessageIds",
                    "plannedDate",
                  ]),
                  properties: {
                    id: { minLength: 1 },
                    sourceMessageIds: { minItems: 1, items: { minLength: 1 } },
                    confidence: { minimum: 0, maximum: 1 },
                    plannedDate: {
                      anyOf: [{ format: "date" }, { type: "null" }],
                    },
                  },
                },
              },
            },
            expect.any(Object),
            expect.any(Object),
            expect.any(Object),
          ],
        },
      },
    });
  });

  it.each([
    { action: "upsert", record: memoryRecord },
    { action: "supersede", id: "old-id", replacement: memoryRecord },
    { action: "resolve", id: "memory-1" },
    { action: "dismiss", id: "memory-1" },
  ])(
    "accepts $action with omitted or null optional fields",
    async (operation) => {
      const update = vi.fn();
      const tool = agentTool(
        "update_coaching_memory",
        createRecordingFetch({}).fetchImpl,
        update,
      );
      const strictRecord = {
        ...memoryRecord,
        effectiveFrom: null,
        effectiveUntil: null,
        supersededBy: null,
        plannedDate: null,
        followUpAt: null,
        outcome: null,
        pinned: null,
      };
      const strictOperation =
        operation.action === "upsert"
          ? { ...operation, record: strictRecord }
          : operation.action === "supersede"
            ? { ...operation, replacement: strictRecord }
            : operation.action === "resolve"
              ? { ...operation, outcome: null }
              : operation;

      for (const input of [operation, strictOperation]) {
        expect(
          await invoke(tool, JSON.stringify({ operation: input })),
        ).toEqual({ status: "updated" });
      }
      expect(update).toHaveBeenCalledTimes(2);
      for (const [savedOperation] of update.mock.calls) {
        // toEqual ignores keys whose value is undefined, so a null optional
        // field normalised to undefined compares equal to an omitted one.
        expect(savedOperation).toEqual(operation);
      }
      expect(sentryMocks.captureException).not.toHaveBeenCalled();
    },
  );

  it("rejects an empty memory source list with safe diagnostics under SDK redaction", async () => {
    vi.stubEnv("OPENAI_AGENTS_DONT_LOG_TOOL_DATA", "true");
    const update = vi.fn();
    const tool = agentTool(
      "update_coaching_memory",
      createRecordingFetch({}).fetchImpl,
      update,
    );
    const output = await invoke(
      tool,
      JSON.stringify({
        operation: {
          action: "upsert",
          record: { ...memoryRecord, sourceMessageIds: [] },
        },
      }),
    );

    expect(output).toContain("operation.record.sourceMessageIds:");
    expect(output).toContain("Nothing was saved.");
    expect(update).not.toHaveBeenCalled();
    expect(sentryMocks.captureException).toHaveBeenCalledWith(
      new Error("Invalid coaching memory input"),
      expect.objectContaining({
        fingerprint: ["coach-tool-input-invalid", "update_coaching_memory"],
        extra: {
          issues: [
            { path: "operation.record.sourceMessageIds", code: "too_small" },
          ],
        },
      }),
    );
    expect(
      JSON.stringify(sentryMocks.captureException.mock.calls),
    ).not.toContain(memoryRecord.statement);
  });

  it("covers update_coaching_memory and malformed JSON arguments", async () => {
    const { fetchImpl } = createRecordingFetch({});
    const tool = agentTool("update_coaching_memory", fetchImpl);

    // V8 quotes a fragment of the input in some JSON.parse messages.
    const output = await invoke(tool, '{"note": "left knee pain" oops}');

    expect(output).toEqual(
      expect.stringContaining(
        "Invalid input for update_coaching_memory: arguments are not valid JSON",
      ),
    );
    expect(String(output)).not.toContain("knee");
    expect(sentryMocks.captureException).toHaveBeenCalledWith(
      expect.anything(),
      expect.objectContaining({
        fingerprint: ["coach-tool-input-invalid", "update_coaching_memory"],
        level: "error",
        extra: { issues: ["arguments are not valid JSON"] },
      }),
    );
  });

  it("keeps the default tool error for failures after validation", async () => {
    const fetchImpl = (): Promise<Response> =>
      Promise.resolve(new Response("boom", { status: 500 }));
    const tool = agentTool("update_goals", fetchImpl);

    const output = await invoke(
      tool,
      JSON.stringify({
        action: "complete",
        goal: null,
        goal_id: "21a5eb90-b47d-49bc-af20-1a19cba0d041",
      }),
    );

    expect(output).toEqual(
      expect.stringContaining(
        "An error occurred while running the tool. Please try again. Error: Error: Engine request failed for /api/engine/update-goals: HTTP 500",
      ),
    );
    expect(sentryMocks.captureException).not.toHaveBeenCalled();
  });

  describe("save_recovery_data source provenance", () => {
    const baseEntry = {
      body_battery: null,
      hrv_ms: 48,
      log_date: "2026-05-30",
      notes: null,
      resting_hr_bpm: null,
      sleep_consistency_pct: null,
      sleep_duration_hours: 7.5,
      sleep_score: null,
      stress_score: null,
      subjective_energy: null,
    };
    const schema = coachToolDefinitions.save_recovery_data.inputSchema;

    it("accepts a null source", () => {
      expect(
        schema.parse({ entries: [{ ...baseEntry, source: null }] }),
      ).toMatchObject({ entries: [{ source: null }] });
    });

    it.each(["", "   ", "x".repeat(65)])(
      "rejects an empty or oversized source %j at the Zod boundary",
      (source) => {
        expect(() =>
          schema.parse({ entries: [{ ...baseEntry, source }] }),
        ).toThrow();
      },
    );

    // Each of these passes trim/min/max but is rejected by normalize_recovery_source in
    // backend/models/athlete.py, so it has to fail before tool execution.
    it.each([
      ["symbols only", "!!!"],
      ["separators only", "---"],
      ["underscores only", "___"],
      ["no ASCII letter or digit", "心拍"],
    ])("rejects a source that normalizes to nothing: %s", (_label, source) => {
      expect(() =>
        schema.parse({ entries: [{ ...baseEntry, source }] }),
      ).toThrow("source must contain at least one Latin letter or digit");
    });

    it("rejects a source whose slug outgrows the limit once folded", () => {
      // Each "ﬃ" ligature folds to "ffi", so 22 raw characters become a 66-character slug.
      const source = "ﬃ".repeat(22);
      expect(() =>
        schema.parse({ entries: [{ ...baseEntry, source }] }),
      ).toThrow("source must normalize to at most 64 characters");
    });

    it("accepts a dotted capital I, which folds to a plain ASCII letter", () => {
      expect(() =>
        schema.parse({ entries: [{ ...baseEntry, source: "İ".repeat(64) }] }),
      ).not.toThrow();
    });
  });

  describe("search_chat_history (#637)", () => {
    const schema = coachToolDefinitions.search_chat_history.inputSchema;
    const baseInput = {
      query: "Limber 11",
      role: null,
      thread_id: null,
      after: null,
      before: null,
      limit: null,
    };

    it("validates structured search parameters and enforces caps and strict keys", () => {
      expect(schema.parse(baseInput)).toEqual(baseInput);
      expect(
        schema.parse({
          query: "  May FTP  ",
          role: "user",
          thread_id: "11111111-1111-4111-8111-111111111111",
          after: "2026-05-01",
          before: "2026-05-31",
          limit: 20,
        }),
      ).toEqual({
        query: "May FTP",
        role: "user",
        thread_id: "11111111-1111-4111-8111-111111111111",
        after: "2026-05-01",
        before: "2026-05-31",
        limit: 20,
      });

      expect(schema.safeParse({ ...baseInput, query: "   " }).success).toBe(
        false,
      );
      expect(
        schema.safeParse({ ...baseInput, query: "a".repeat(201) }).success,
      ).toBe(false);
      expect(schema.safeParse({ ...baseInput, limit: 0 }).success).toBe(false);
      expect(schema.safeParse({ ...baseInput, limit: 21 }).success).toBe(false);
      expect(
        schema.safeParse({ ...baseInput, thread_id: "not-a-uuid" }).success,
      ).toBe(false);
      expect(
        schema.safeParse({
          ...baseInput,
          after: "2026-06-10",
          before: "2026-06-01",
        }).success,
      ).toBe(false);
      // Strict schema rejects model-supplied user_id and persona overrides.
      expect(
        schema.safeParse({ ...baseInput, user_id: "other-athlete" }).success,
      ).toBe(false);
      expect(
        schema.safeParse({ ...baseInput, persona: "recovery" }).success,
      ).toBe(false);
    });

    it("routes to /api/engine/search-chat-history and enforces server-bound persona", async () => {
      const { fetchImpl, requests } = createRecordingFetch({
        content_notice: "Quoted historical conversation excerpts only",
        query: "Limber 11",
        persona: "lead_coach",
        matches: [],
        returned_count: 0,
        has_more: false,
        truncated_by_char_budget: false,
        scan_truncated: false,
      });
      const leadTools = createCoachTools({
        accessToken: "token-123",
        baseUrl: "http://api.test",
        fetchImpl,
      });
      const searchTool = leadTools["search_chat_history"] as unknown as {
        execute: (input: unknown) => Promise<unknown>;
      };

      await searchTool.execute({
        ...baseInput,
        user_id: "spoofed-user",
        persona: "recovery",
      });

      expect(requests).toEqual([
        {
          url: "http://api.test/api/engine/search-chat-history",
          body: {
            ...baseInput,
            persona: "lead_coach",
          },
        },
      ]);

      const recoveryTools = createCoachTools({
        accessToken: "token-123",
        baseUrl: "http://api.test",
        fetchImpl,
        persona: "recovery",
      });
      const recoverySearch = recoveryTools[
        "search_chat_history"
      ] as unknown as {
        execute: (input: unknown) => Promise<unknown>;
      };

      await recoverySearch.execute({
        ...baseInput,
        persona: "lead_coach",
      });

      expect(requests[1]).toEqual({
        url: "http://api.test/api/engine/search-chat-history",
        body: {
          ...baseInput,
          persona: "recovery",
        },
      });
    });

    it("stays enabled while tool rounds remain and disables once exhausted", async () => {
      const agentTools = createAgentCoachTools({
        accessToken: "token-123",
        baseUrl: "http://api.test",
      });
      const searchTool = agentTools.find(
        (candidate) => candidate.name === "search_chat_history",
      ) as FunctionTool<CoachAgentRunContext>;
      const budget = new ToolRoundBudget(1);
      const runContext = new RunContext<CoachAgentRunContext>({
        hasActivityFileAttachment: false,
        toolCalled: false,
        toolRounds: budget,
      });

      const isEnabled = searchTool.isEnabled as unknown as (
        ctx: RunContext<CoachAgentRunContext>,
        agent: unknown,
      ) => Promise<boolean>;

      expect(await isEnabled(runContext, {})).toBe(true);

      budget.noteModelCall();
      budget.noteToolStart("search_chat_history");

      expect(await isEnabled(runContext, {})).toBe(false);
    });
  });
});
