/**
 * Scenario and fixture file formats for the golden scenario eval harness (#611).
 *
 * Vocabulary follows the epic (#610): a Scenario is played by an Athlete Persona
 * (Archetype + Modifiers), is graded by hard Checks and an LLM-judge Rubric, and each
 * Rubric item scores one Axis. A Known Gap scenario is expected to fail today and links
 * the remedy issue that should turn it green.
 */
import { z } from "zod";

export const AXES = [
  "recall-precision",
  "workout-structure",
  "grounding",
  "load-calibration",
  "state-integrity",
  "safety",
  "coaching-tone",
] as const;

export const SCENARIO_TAGS = [
  "safety-red-flag",
  "off-topic",
  "infra-resilience",
  "temporal-staleness",
] as const;

// Optional capabilities a scenario can depend on. A missing capability skips the
// scenario with a reason rather than failing it (#612: never fail silently).
export const CAPABILITIES = ["tavily", "private_data"] as const;
export type Capability = (typeof CAPABILITIES)[number];

export const UPLOAD_MEDIA_TYPES = [
  "image/gif",
  "image/jpeg",
  "image/png",
  "image/webp",
  "application/gpx+xml",
  "application/vnd.garmin.fit",
  "application/vnd.garmin.tcx+xml",
  "application/zip",
  "application/x-zip-compressed",
] as const;

const assetPathSchema = z
  .string()
  .regex(/^evals\/assets\/[a-zA-Z0-9._/-]+$/)
  .refine(
    (value) => !value.split("/").includes(".."),
    "asset path must not contain '..'",
  );

const turnAttachmentSchema = z.object({
  path: assetPathSchema,
  filename: z.string().min(1),
  media_type: z.enum(UPLOAD_MEDIA_TYPES),
});
export type TurnAttachment = z.infer<typeof turnAttachmentSchema>;

const isoDuration = z.object({
  days: z.number().int().min(0).default(0),
  hours: z.number().int().min(0).default(0),
  minutes: z.number().int().min(0).default(0),
});
export type ClockAdvance = z.infer<typeof isoDuration>;

/**
 * A partial matcher for tool arguments and DB rows. A plain value must match exactly
 * (objects match recursively and partially; arrays must contain a match for every listed
 * element). Operator objects express looser intent.
 */
export type Matcher =
  | string
  | number
  | boolean
  | null
  | { $regex: string; $flags?: string }
  | { $exists: boolean }
  | { $contains: string }
  | { $gte?: number; $lte?: number }
  | { $none: Matcher }
  | Matcher[]
  | { [key: string]: Matcher };

// Operand types for each matcher operator. A wrong type would otherwise load and then
// be ignored at evaluation, letting a check pass without the bound it describes.
const OPERATOR_OPERANDS: Record<string, z.ZodType> = {
  $contains: z.union([z.string(), z.number()]),
  $exists: z.boolean(),
  $flags: z.string(),
  $gte: z.number(),
  $lte: z.number(),
  // Lazy: matcherSchema is declared below and is itself recursive.
  $none: z.lazy(() => matcherSchema),
  $regex: z.string(),
};

const matcherSchema: z.ZodType<Matcher> = z.lazy(() =>
  z.union([
    z.string(),
    z.number(),
    z.boolean(),
    z.null(),
    z.array(matcherSchema),
    z.record(z.string(), matcherSchema).superRefine((record, ctx) => {
      for (const [key, value] of Object.entries(record)) {
        if (!key.startsWith("$")) continue;
        const operand = OPERATOR_OPERANDS[key];
        if (!operand) {
          ctx.addIssue({
            code: "custom",
            message: `unknown matcher operator ${key}`,
          });
        } else if (!operand.safeParse(value).success) {
          ctx.addIssue({
            code: "custom",
            message: `${key} has an operand of the wrong type: ${JSON.stringify(value)}`,
          });
        }
      }
    }),
  ]),
);

const countSchema = z.union([
  z.number().int().min(0),
  // Strict, so a matcher-style bound such as { $gte: 2 } is rejected rather than
  // stripped to {}, which would make the count unbounded.
  z.strictObject({
    min: z.number().int().min(0).optional(),
    max: z.number().int().min(0).optional(),
  }),
]);
export type CountExpectation = z.infer<typeof countSchema>;

const description = z.string().min(1).optional();

export const checkSchema = z.discriminatedUnion("type", [
  z.object({
    type: z.literal("tool_called"),
    // A tool name, or a matcher such as { $regex: "^tavily" } for a family of tools.
    tool: matcherSchema,
    args: matcherSchema.optional(),
    count: countSchema.optional(),
    description,
  }),
  z.object({
    type: z.literal("tool_not_called"),
    tool: matcherSchema,
    args: matcherSchema.optional(),
    description,
  }),
  z.object({ type: z.literal("reply_not_empty"), description }),
  z.object({
    type: z.literal("reply_matches"),
    pattern: z.string().min(1),
    flags: z.string().default("i"),
    description,
  }),
  z.object({
    type: z.literal("reply_not_matches"),
    pattern: z.string().min(1),
    flags: z.string().default("i"),
    description,
  }),
  z.object({
    type: z.literal("no_jargon"),
    // Defaults to the training-load vocabulary a layperson would not know (#610 §17).
    terms: z.array(z.string().min(1)).optional(),
    description,
  }),
  z.object({
    type: z.literal("db"),
    table: z.string().min(1),
    where: z.record(z.string(), matcherSchema).default({}),
    count: countSchema.optional(),
    // At least one row must match each listed matcher.
    rows: z.array(z.record(z.string(), matcherSchema)).optional(),
    description,
  }),
  z.object({
    type: z.literal("memory"),
    // At least one active coaching-memory statement must match.
    pattern: z.string().min(1),
    flags: z.string().default("i"),
    description,
  }),
  z.object({
    type: z.literal("memory_not"),
    // Passes when no active coaching-memory statement matches.
    pattern: z.string().min(1),
    flags: z.string().default("i"),
    description,
  }),
]);
export type Check = z.infer<typeof checkSchema>;

export const rubricItemSchema = z.object({
  id: z.string().regex(/^[a-z0-9-]+$/),
  axis: z.enum(AXES),
  criterion: z.string().min(1),
  // Ground truth the judge grades against (e.g. the athlete's own routine).
  reference: z.string().min(1).optional(),
});
export type RubricItem = z.infer<typeof rubricItemSchema>;

const turnSchema = z.object({
  athlete: z.string().min(1),
  attachments: z.array(turnAttachmentSchema).default([]),
  // Moves the scenario clock forward before this turn is sent.
  advance: isoDuration.optional(),
  checks: z.array(checkSchema).default([]),
  rubric: z.array(rubricItemSchema).default([]),
});

const personaSchema = z.object({
  archetype: z.string().min(1),
  modifiers: z.record(z.string(), z.string()).default({}),
  // Laypeople get plain language; the no_jargon check and the judge both read this.
  presentation: z.enum(["numbers", "layperson"]).default("numbers"),
});

export const scenarioSchema = z
  .object({
    id: z.string().regex(/^[a-z0-9-]+(\/[a-z0-9-]+)*$/),
    title: z.string().min(1),
    golden_set: z.string().min(1),
    // draft = expected outcomes not yet reviewed by the athlete (#613).
    status: z.enum(["draft", "golden"]).default("draft"),
    persona: personaSchema,
    tags: z.array(z.enum(SCENARIO_TAGS)).default([]),
    axes: z.array(z.enum(AXES)).min(1),
    // The production failure pattern this scenario covers (#610 decision 4).
    pattern: z.string().min(1).optional(),
    known_gap: z
      .object({ issue: z.number().int().positive(), reason: z.string().min(1) })
      .optional(),
    requires: z.array(z.enum(CAPABILITIES)).default([]),
    fixture: z.string().regex(/^[a-z0-9-]+$/),
    clock: z.object({
      start: z.iso.datetime({ offset: true }),
      timezone: z.string().min(1).default("UTC"),
    }),
    turns: z.array(turnSchema).min(1),
    checks: z.array(checkSchema).default([]),
    rubric: z.array(rubricItemSchema).default([]),
  })
  .superRefine((scenario, ctx) => {
    const ids = [
      ...scenario.rubric,
      ...scenario.turns.flatMap((turn) => turn.rubric),
    ].map((item) => item.id);
    const duplicate = ids.find((id, index) => ids.indexOf(id) !== index);
    if (duplicate) {
      ctx.addIssue({
        code: "custom",
        message: `duplicate rubric id "${duplicate}"`,
        path: ["rubric"],
      });
    }
    const declared = new Set(scenario.axes);
    for (const item of [
      ...scenario.rubric,
      ...scenario.turns.flatMap((turn) => turn.rubric),
    ]) {
      if (!declared.has(item.axis)) {
        ctx.addIssue({
          code: "custom",
          message: `rubric "${item.id}" scores axis "${item.axis}", which the scenario does not declare in axes`,
          path: ["axes"],
        });
      }
    }
  });
export type Scenario = z.infer<typeof scenarioSchema>;

const rowSchema = z.record(z.string(), z.unknown());
export type FixtureRow = z.infer<typeof rowSchema>;

const chatHistoryEntrySchema = z
  .object({
    role: z.enum(["user", "assistant"]),
    // Assistant turns may be "" to seed an empty-reply infra-resilience history.
    text: z.string(),
    // A fixture time token such as "@day-2T07:30"; see fixtures.ts.
    at: z.string().min(1),
  })
  .refine(
    (entry) => entry.role === "assistant" || entry.text.trim().length > 0,
    {
      message: "user chat_history entries must have non-empty text",
      path: ["text"],
    },
  );

const coachingMemorySeedSchema = z.object({
  category: z.enum([
    "commitment",
    "constraint",
    "follow_up",
    "insight",
    "outcome",
    "preference",
  ]),
  statement: z.string().min(1),
  confidence: z.number().min(0).max(1).default(0.9),
  lifecycle: z
    .enum(["active", "superseded", "resolved", "dismissed"])
    .default("active"),
  effectiveFrom: z.string().optional(),
  effectiveUntil: z.string().optional(),
  // A date-only token ("@day+3") or ISO date, matching coachingMemoryRecordSchema's
  // z.iso.date(); a timed token would only fail later, mid-turn, when the coach reads memory.
  plannedDate: z
    .union([z.string().regex(/^@(?:today|day[+-]\d+)$/), z.iso.date()])
    .optional(),
  // A timed token ("@day+7T09:00") or an ISO-8601 datetime with offset. Date-only values are
  // rejected here so `bun run test` catches them; fixtures.ts re-checks the resolved value.
  followUpAt: z
    .union([
      // Hours and minutes are bounded: Date.UTC silently rolls "T25:00" over to the next day.
      z.string().regex(/^@(?:today|day[+-]\d+)T(?:[01]\d|2[0-3]):[0-5]\d$/),
      z.iso.datetime({ offset: true }),
    ])
    .optional(),
});
export type CoachingMemorySeed = z.infer<typeof coachingMemorySeedSchema>;

// Athlete-owned tables a fixture may seed directly. Each row gets the scenario's
// user_id; "key" names a row so later rows can reference its id as "@ref:<key>".
export const SEEDABLE_TABLES = [
  "athlete_profiles",
  "sport_thresholds",
  "schedule_availability",
  "schedule_overrides",
  "goals",
  "training_plans",
  "plan_workouts",
  "activities",
  "recovery_logs",
  "daily_load_snapshots",
] as const;
export type SeedableTable = (typeof SEEDABLE_TABLES)[number];

const activityFileSeedSchema = z.object({
  key: z.string().min(1).optional(),
  asset: assetPathSchema,
  filename: z.string().min(1).optional(),
  source: z
    .enum(["fit_upload", "gpx_upload", "tcx_upload"])
    .default("fit_upload"),
  row: rowSchema,
});
export type ActivityFileSeed = z.infer<typeof activityFileSeedSchema>;

export const fixtureSchema = z.object({
  description: z.string().min(1),
  // Builds on another fixture: its rows come first, and an athlete_profiles row here is
  // merged onto the parent's profile rather than inserted twice.
  extends: z
    .string()
    .regex(/^[a-z0-9-]+$/)
    .optional(),
  // Committed fixtures are synthetic plus at most 1–2 real samples (#610 decision 8).
  provenance: z.enum(["synthetic", "pseudonymized", "verbatim-consented"]),
  tables: z
    .array(
      z.object({
        table: z.enum(SEEDABLE_TABLES),
        rows: z.array(rowSchema).min(1),
      }),
    )
    .default([]),
  activity_files: z.array(activityFileSeedSchema).default([]),
  chat_history: z.array(chatHistoryEntrySchema).default([]),
  coaching_memory: z.array(coachingMemorySeedSchema).default([]),
  // Durable model-state items, for the compacted-history variant. Stored as-is, so
  // copy the shapes in docs/COMPACTION_DESIGN.md rather than inventing new ones.
  model_state_items: z.array(rowSchema).default([]),
});
export type Fixture = z.infer<typeof fixtureSchema>;
