import { ModelBehaviorError, tool, type Tool } from "@openai/agents";
import * as Sentry from "@sentry/nextjs";
import { type ToolSet } from "ai";
import { z } from "zod";

import { activityUploadConflictSchema } from "../schemas";

import { athleteLocalDate } from "./athlete-time";
import {
  coachingMemoryToolParameters,
  coachingMemoryToolSchema,
} from "./coaching-memory";
import type { SupabaseAgentSession } from "./supabase-agent-session";
import type { ToolRoundBudgetContext } from "./tool-round-budget";
import { coachToolDefinitions } from "./tools";
import { parseUploadedFileText } from "./uploaded-file-stub";

export type CoachToolContext = {
  accessToken: string;
  baseUrl: string;
  extraHeaders?: Record<string, string>;
  fetchImpl?: typeof fetch;
  modelSession?: SupabaseAgentSession;
  persona?: "lead_coach" | "intake" | "nutrition" | "recovery" | "workout";
  timeZone?: string;
};

const ENGINE_TIMEOUT_MS = 65_000;

class EngineResponseError extends Error {
  constructor(
    message: string,
    readonly status: number,
    readonly body: string,
  ) {
    super(message);
  }
}

async function postEngine<TInput extends object>(
  context: CoachToolContext,
  path: string,
  input: TInput,
): Promise<unknown> {
  const controller = new AbortController();
  const timeoutId = setTimeout(() => controller.abort(), ENGINE_TIMEOUT_MS);

  try {
    const response = await (context.fetchImpl ?? fetch)(
      `${context.baseUrl}${path}`,
      {
        method: "POST",
        headers: {
          Authorization: `Bearer ${context.accessToken}`,
          "Content-Type": "application/json",
          ...(context.extraHeaders ?? {}),
        },
        body: JSON.stringify(input),
        signal: controller.signal,
      },
    );

    if (!response.ok) {
      const body = await response.text().catch(() => "");
      throw new EngineResponseError(
        `Engine request failed for ${path}: HTTP ${response.status} ${response.statusText}${body ? `. ${body}` : ""}`,
        response.status,
        body,
      );
    }

    return await response.json();
  } finally {
    clearTimeout(timeoutId);
  }
}

async function safePostEngine<TInput extends object>(
  context: CoachToolContext,
  path: string,
  input: TInput,
): Promise<unknown> {
  try {
    return await postEngine(context, path, input);
  } catch (error) {
    if (error instanceof EngineResponseError && error.status === 409) {
      const duplicate = parseActivityUploadConflict(error.body);
      if (duplicate)
        return {
          kind: "duplicate_activity",
          status: "duplicate",
          ...duplicate,
        };
    }
    // Deliberately cause-neutral: this catch also covers timeouts and auth
    // failures, so it must not assert why the upload failed. It must also not
    // instruct a retry: a turn has only a small tool-round budget (see
    // ToolRoundBudget), and re-sending the same reference fails the same way, so a
    // retry only spends the round the coach needs for anything else.
    return {
      status: "error",
      detail:
        "This upload could not be processed. Do not retry it in this turn; " +
        "tell the athlete which file did not load.",
    };
  }
}

function parseActivityUploadConflict(
  body: string,
): z.infer<typeof activityUploadConflictSchema>["detail"] | null {
  try {
    const result = activityUploadConflictSchema.safeParse(JSON.parse(body));
    return result.success ? result.data.detail : null;
  } catch {
    return null;
  }
}

async function getAthleteSummary(
  context: CoachToolContext,
): Promise<Record<string, unknown>> {
  const summary = await postEngine(
    context,
    "/api/engine/get-athlete-summary",
    {},
  );

  return summary !== null &&
    typeof summary === "object" &&
    !Array.isArray(summary)
    ? (summary as Record<string, unknown>)
    : {};
}

function engineInput(input: unknown): Record<string, unknown> {
  if (input === null || typeof input !== "object" || Array.isArray(input)) {
    return {};
  }

  // Strip any user_id the LLM might include — the backend derives user identity from the bearer token.
  return Object.fromEntries(
    Object.entries(input as Record<string, unknown>).filter(
      ([key]) => key !== "user_id",
    ),
  );
}

function stringField(
  input: Record<string, unknown>,
  key: string,
): string | null {
  const value = input[key];
  return typeof value === "string" && value.length > 0 ? value : null;
}

export function isActivityFile(
  contentType: string | null,
  filename: string | null,
): boolean {
  const lowerFilename = filename?.toLowerCase() ?? "";
  return (
    contentType === "application/gpx+xml" ||
    contentType === "application/vnd.garmin.fit" ||
    contentType === "application/vnd.garmin.tcx+xml" ||
    lowerFilename.endsWith(".gpx") ||
    lowerFilename.endsWith(".fit") ||
    lowerFilename.endsWith(".tcx")
  );
}

export function isZipUpload(
  contentType: string | null,
  filename: string | null,
): boolean {
  const lowerFilename = filename?.toLowerCase() ?? "";
  return (
    contentType === "application/zip" ||
    contentType === "application/x-zip-compressed" ||
    lowerFilename.endsWith(".zip")
  );
}

function inferActivityContentType(filename: string | null): string | null {
  const lowerFilename = filename?.toLowerCase() ?? "";

  if (lowerFilename.endsWith(".gpx")) {
    return "application/gpx+xml";
  }

  if (lowerFilename.endsWith(".fit")) {
    return "application/vnd.garmin.fit";
  }

  if (lowerFilename.endsWith(".tcx")) {
    return "application/vnd.garmin.tcx+xml";
  }

  return null;
}

function isGenericOrInvalidContentType(contentType: string | null): boolean {
  if (contentType === null) {
    return true;
  }

  const normalizedContentType = contentType.trim().toLowerCase();

  return (
    normalizedContentType.length === 0 ||
    normalizedContentType === "application/octet-stream" ||
    !normalizedContentType.includes("/")
  );
}

function resolveContentType(
  contentType: string | null,
  filename: string | null,
): string | null {
  if (contentType !== null && !isGenericOrInvalidContentType(contentType)) {
    return contentType;
  }

  return inferActivityContentType(filename) ?? contentType;
}

function shouldAnalyzeScreenshot(
  contentType: string | null,
  publicUrl: string | null,
): boolean {
  return publicUrl !== null && contentType?.startsWith("image/") === true;
}

function isValidActivityUpload(
  contentType: string | null,
  filename: string | null,
  objectKey: string | null,
): boolean {
  return (
    contentType !== null &&
    filename !== null &&
    objectKey !== null &&
    isActivityFile(contentType, filename)
  );
}

function routeSaveActivityFromText(
  input: unknown,
  context: CoachToolContext,
): unknown {
  const payload = engineInput(input);
  if (payload["activity_id"] != null) {
    return invalidToolInputResult("save_activity_from_text", [
      "use update_activity to correct an existing activity by id",
    ]);
  }
  const text = stringField(payload, "text");
  const stub = text !== null ? parseUploadedFileText(text) : null;
  if (
    stub !== null &&
    (isActivityFile(stub.contentType, stub.filename) ||
      isZipUpload(stub.contentType, stub.filename))
  ) {
    // The model attached a GPX/FIT/TCX or .zip upload stub as free text instead
    // of calling process_uploaded_file. Redirect to process_uploaded_file so the
    // file is parsed deterministically (activities) or unpacked (.zip archives),
    // never parsed as plain text where numeric fields would be LLM-guessed.
    return processUploadedFile(
      {
        content_type: stub.contentType,
        filename: stub.filename,
        object_key: stub.objectKey,
        public_url: stub.publicUrl,
      },
      context,
    );
  }
  return postEngine(context, "/api/engine/save-activity-from-text", payload);
}

function processUploadedFile(
  input: unknown,
  context: CoachToolContext,
): unknown {
  const payload = engineInput(input);
  const contentType = stringField(payload, "content_type");
  const filename = stringField(payload, "filename");
  const objectKey = stringField(payload, "object_key");
  const publicUrl = stringField(payload, "public_url");

  const resolvedContentType = resolveContentType(contentType, filename);

  if (shouldAnalyzeScreenshot(resolvedContentType, publicUrl)) {
    return postEngine(context, "/api/engine/analyze-screenshot", {
      image_url: publicUrl,
    });
  }

  if (isZipUpload(resolvedContentType, filename) && objectKey !== null) {
    return safePostEngine(context, "/api/engine/process-uploaded-zip", {
      content_type: resolvedContentType,
      filename,
      object_key: objectKey,
      public_url: publicUrl,
    });
  }

  if (isValidActivityUpload(resolvedContentType, filename, objectKey)) {
    return safePostEngine(context, "/api/engine/process-uploaded-file", {
      content_type: resolvedContentType,
      filename,
      object_key: objectKey,
      public_url: publicUrl,
    });
  }

  return null;
}

// The engine checks each image row against the training log before writing. Two calls
// started in one round would each check before the other wrote, so image saves on one
// tool context run one at a time and a repeated row comes back as a duplicate.
const imageSaveQueues = new WeakMap<CoachToolContext, Promise<unknown>>();
const unconfirmedImageSaves = new WeakSet<CoachToolContext>();

function isConfirmedNoWriteError(error: unknown): boolean {
  return (
    error instanceof EngineResponseError &&
    error.status >= 400 &&
    error.status < 500 &&
    error.status !== 408
  );
}

function saveActivitiesFromImage(
  input: unknown,
  context: CoachToolContext,
): Promise<unknown> {
  const previous = imageSaveQueues.get(context) ?? Promise.resolve();
  const save = previous.then(() => {
    if (unconfirmedImageSaves.has(context)) {
      // A timeout, network error or 5xx can leave writes running server-side. Do not
      // start another batch against an unknown outcome in the same turn.
      throw new Error(
        "This image batch was not attempted because an earlier save could not be confirmed.",
      );
    }
    return postEngine(
      context,
      "/api/engine/save-activities-from-image",
      engineInput(input),
    ).catch((error: unknown) => {
      if (!isConfirmedNoWriteError(error)) {
        unconfirmedImageSaves.add(context);
      }
      throw error;
    });
  });
  imageSaveQueues.set(
    context,
    save.catch(() => undefined),
  );
  return save;
}

function updateAthleteProfile(
  input: unknown,
  context: CoachToolContext,
): unknown {
  const payload = engineInput(input);
  const inputFields = payload["fields"];
  const fields =
    inputFields !== null &&
    typeof inputFields === "object" &&
    !Array.isArray(inputFields)
      ? (inputFields as Record<string, unknown>)
      : payload;

  return postEngine(context, "/api/engine/update-athlete-profile", {
    fields,
  });
}

function executeDeterministicEngineTool(
  name: string,
  input: unknown,
  context: CoachToolContext,
): unknown {
  if (name === "save_activities_from_image") {
    return saveActivitiesFromImage(input, context);
  }

  if (name === "record_cycling_ftp") {
    const payload = engineInput(input);
    return postEngine(context, "/api/engine/record-cycling-ftp", {
      ...payload,
      effective_from:
        payload["effective_from"] ?? athleteLocalDate(context.timeZone),
    });
  }

  if (name === "search_chat_history") {
    // Persona is bound server-side to the calling agent; ignore any model-supplied override.
    return postEngine(context, "/api/engine/search-chat-history", {
      ...engineInput(input),
      persona: context.persona ?? "lead_coach",
    });
  }

  const paths: Record<string, string> = {
    adjust_plan: "/api/engine/adjust-plan",
    analyze_aerobic_decoupling: "/api/engine/analyze-aerobic-decoupling",
    analyze_hrv_baseline: "/api/engine/analyze-hrv-baseline",
    analyze_w_prime_balance: "/api/engine/analyze-w-prime-balance",
    calculate_zones: "/api/engine/calculate-zones",
    estimate_thresholds: "/api/engine/estimate-thresholds",
    find_plan_workout: "/api/engine/find-plan-workout",
    generate_training_plan: "/api/engine/generate-plan-structure",
    get_compliance_summary: "/api/engine/get-compliance-summary",
    model_banister_performance: "/api/engine/model-banister",
    recalibrate_thresholds: "/api/engine/recalibrate-thresholds",
    resolve_plan_workout: "/api/engine/resolve-plan-workout",
    save_recovery_data: "/api/engine/save-recovery-data",
    update_activity: "/api/engine/update-activity",
    update_goals: "/api/engine/update-goals",
    update_schedule: "/api/engine/update-schedule",
  };
  const path = paths[name];
  if (path) {
    // The coach agent is the caller: the engine maps source "coach" to the
    // persisted completion_source "coach_confirmed".
    const payload =
      name === "resolve_plan_workout"
        ? { ...engineInput(input), source: "coach" }
        : engineInput(input);
    return postEngine(context, path, payload);
  }

  return null;
}

function executeCoachTool(
  name: string,
  input: unknown,
  context: CoachToolContext,
): unknown {
  if (name === "get_athlete_context") {
    return getAthleteSummary(context);
  }

  if (name === "get_active_plan") {
    return getAthleteSummary(context).then((summary) => ({
      active_plan: summary["active_plan"] ?? null,
    }));
  }

  if (name === "get_recent_activities") {
    return postEngine(
      context,
      "/api/engine/get-recent-activities",
      engineInput(input),
    );
  }

  if (name === "save_activity_from_text") {
    return routeSaveActivityFromText(input, context);
  }

  if (name === "update_athlete_profile") {
    return updateAthleteProfile(input, context);
  }

  if (name === "process_uploaded_file") {
    const result = processUploadedFile(input, context);
    if (result !== null) {
      return result;
    }
    return {
      message:
        "Unsupported file type. Upload a screenshot (PNG/JPEG) or an activity file (GPX/FIT/TCX).",
      status: "unsupported_file_type",
      tool: name,
    };
  }

  const engineResult = executeDeterministicEngineTool(name, input, context);
  if (engineResult !== null) {
    return engineResult;
  }

  throw new Error(`Unknown coach tool: ${name}`);
}

export type CoachAgentRunContext = ToolRoundBudgetContext & {
  // True once any tool has started this turn. Drives the post-run recovery paths
  // (acknowledgement follow-up, no tier fallback after a write); availability of
  // tools is governed by toolRounds, not by this flag.
  toolCalled: boolean;
  // True when this turn's messages include a gpx/fit/tcx activity file or a .zip
  // archive attachment. Gates both activity creation tools so the model can't route a
  // file upload to the LLM-guessing text-extraction path even if it doesn't pass
  // the stub text through verbatim (see parseUploadedFileText for the verbatim
  // case). Zip archives belong to process_uploaded_file, which unpacks them.
  hasActivityFileAttachment: boolean;
};

function formatIssuePath(path: ReadonlyArray<PropertyKey>): string {
  return path.reduce<string>((formatted, segment) => {
    if (typeof segment === "number") {
      return `${formatted}[${segment}]`;
    }
    const key = String(segment);
    return formatted ? `${formatted}.${key}` : key;
  }, "");
}

// The SDK wraps an argument-parsing failure in InvalidToolInputError (not
// exported, so matched via its exported ModelBehaviorError base and its
// toolInvocation field) whose originalError is the ZodError from the tool's
// schema, or a SyntaxError for malformed JSON.
function invalidToolInputIssues(error: unknown): string[] | null {
  if (!(error instanceof ModelBehaviorError) || !("toolInvocation" in error)) {
    return null;
  }
  const cause = (error as { originalError?: unknown }).originalError;
  if (cause instanceof z.ZodError) {
    return cause.issues.map((issue) => {
      const path = formatIssuePath(issue.path);
      return path ? `${path}: ${issue.message}` : issue.message;
    });
  }
  // The SDK redacts parser details by default. Do not mislabel a schema
  // rejection as malformed JSON when its cause is gone.
  if (cause === undefined)
    return ["arguments did not match the tool input schema"];
  // Never echo the parser message: JSON.parse errors can quote the raw input,
  // which would carry athlete text into Sentry.
  return ["arguments are not valid JSON"];
}

// Replaces the SDK default, which answers every schema rejection with a generic
// "Invalid JSON input for tool".
function coachToolErrorFunction(name: string) {
  return (_runContext: unknown, error: unknown): string => {
    const issues = invalidToolInputIssues(error);
    if (issues === null) {
      const details = error instanceof Error ? error.toString() : String(error);
      return `An error occurred while running the tool. Please try again. Error: ${details}`;
    }
    // Issue paths and messages only: the raw arguments can be large and carry
    // athlete data.
    Sentry.captureException(error, {
      level: "error",
      fingerprint: ["coach-tool-input-invalid", name],
      tags: { subsystem: "coach-tools", tool: name },
      extra: { issues },
    });
    return invalidToolInputResult(name, issues);
  };
}

function invalidToolInputResult(name: string, issues: string[]): string {
  // A corrected call requires a tool round left this turn (ToolRoundBudget).
  return (
    `Invalid input for ${name}: ${issues.join("; ")}. Nothing was saved. ` +
    `Fix those fields before calling ${name} again; if you cannot call it ` +
    "again this turn, tell the athlete this save did not go through."
  );
}

function activityCreationEnabled(
  name: string,
  context: CoachAgentRunContext,
): boolean {
  return (
    !context.hasActivityFileAttachment &&
    (name === "save_activities_from_image" ||
      context.toolRounds.roundsUsed === 0)
  );
}

function isCoachToolEnabled(
  name: string,
  context: CoachAgentRunContext,
): boolean {
  const { toolRounds, hasActivityFileAttachment } = context;
  if (!toolRounds.hasRoundsLeft()) return false;

  // Recordings must be parsed, not transcribed as text or an image. For mixed
  // image/recording turns, import the image on a separate turn. Text saves are
  // limited to the first round to avoid repeating a non-idempotent write.
  if (
    name === "save_activity_from_text" ||
    name === "save_activities_from_image"
  ) {
    return activityCreationEnabled(name, context);
  }
  if (name === "process_uploaded_file" && toolRounds.roundsUsed > 0) {
    // FTP is a prerequisite for scoring the attached FIT, not an upload.
    return (
      hasActivityFileAttachment &&
      toolRounds.roundsUsed === 1 &&
      toolRounds.toolNames.every((name) => name === "record_cycling_ftp")
    );
  }
  return true;
}

export function createAgentCoachTools(
  context: CoachToolContext,
): Tool<CoachAgentRunContext>[] {
  const tools: Tool<CoachAgentRunContext>[] = Object.entries(
    coachToolDefinitions,
  ).map(([name, definition]) =>
    tool<typeof definition.inputSchema, CoachAgentRunContext>({
      name,
      description: definition.description,
      parameters: definition.inputSchema,
      isEnabled: ({ runContext }) =>
        isCoachToolEnabled(name, runContext.context),
      execute: (input: unknown) => executeCoachTool(name, input, context),
      errorFunction: coachToolErrorFunction(name),
    }),
  );
  const { modelSession } = context;
  if (modelSession) {
    const name = "update_coaching_memory";
    tools.push(
      tool<typeof coachingMemoryToolParameters, CoachAgentRunContext>({
        name,
        description:
          "Maintain non-authoritative coaching commitments, preferences, follow-ups, insights, and outcomes. Never duplicate profile, goal, schedule, plan, threshold, load, or recovery data.",
        parameters: coachingMemoryToolParameters,
        isEnabled: ({ runContext }) =>
          runContext.context.toolRounds.hasRoundsLeft(),
        errorFunction: coachToolErrorFunction(name),
        execute: async (input) => {
          // Plain JSON Schema preserves the provider contract. Validate again
          // before writing so even non-conforming model calls fail closed.
          const parsed = coachingMemoryToolSchema.safeParse(input);
          if (!parsed.success) {
            const issues = parsed.error.issues.map((issue) => ({
              path: formatIssuePath(issue.path),
              code: issue.code,
              message: issue.message,
            }));
            // Unlike the SDK's redacted error, this identifies the field while
            // never sending the arguments or the original ZodError to Sentry.
            Sentry.captureException(
              new Error("Invalid coaching memory input"),
              {
                level: "error",
                fingerprint: ["coach-tool-input-invalid", name],
                tags: { subsystem: "coach-tools", tool: name },
                extra: {
                  issues: issues.map(({ path, code }) => ({ path, code })),
                },
              },
            );
            return invalidToolInputResult(
              name,
              issues.map(({ path, message }) =>
                path ? `${path}: ${message}` : message,
              ),
            );
          }
          await modelSession.updateCoachingMemory(parsed.data.operation);
          return { status: "updated" };
        },
      }),
    );
  }
  return tools;
}

export function createCoachTools(context: CoachToolContext): ToolSet {
  return Object.fromEntries(
    Object.entries(coachToolDefinitions).map(([name, definition]) => [
      name,
      {
        description: definition.description,
        inputSchema: definition.inputSchema,
        execute: (input: unknown): unknown =>
          executeCoachTool(name, input, context),
      },
    ]),
  ) as ToolSet;
}
