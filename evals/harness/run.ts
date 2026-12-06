/**
 * Runs one scenario end to end: seed the athlete, start the backend on the scenario
 * clock, play the scripted turns, run hard Checks after each turn and the judge once at
 * the end, then clean up.
 */
import { randomUUID } from "node:crypto";
import { existsSync } from "node:fs";
import path from "node:path";

import { type SupabaseClient } from "@supabase/supabase-js";

import { buildTavilyMcpUrl } from "../../lib/site";
import { LOCAL_MANIFEST_NAME } from "../private/store";

import { ATHLETE_SCOPES, mintAccessToken } from "./auth";
import { startBackend, type RunningBackend } from "./backend";
import { runChecks, type CheckEvidence } from "./checks";
import {
  advanceInstant,
  installShiftedClock,
  isZeroAdvance,
  localDate,
} from "./clock";
import { type EvalBackendEnv } from "./env";
import {
  deleteAthlete,
  loadFixture,
  seedAthlete,
  type SeededAthlete,
} from "./fixtures";
import { type Judge, type TranscriptTurn } from "./judge";
import {
  startLoopbackObjectStore,
  type LoopbackObjectStore,
} from "./object-store";
import {
  type CheckOutcome,
  type ScenarioResult,
  type TurnRecord,
} from "./report";
import { type Capability, type Fixture, type Scenario } from "./schema";
import { runCoachTurn, type TurnDependencies } from "./turn";

export type RunContext = {
  backendEnv: EvalBackendEnv;
  clock: ReturnType<typeof installShiftedClock>;
  db: SupabaseClient;
  fixturesDir: string;
  judge: Judge | null;
  keepData: boolean;
  /** Tells the fetch recorder which origin is the backend's engine API. */
  onBackend(origin: string): void;
  privateDataDir: string;
  repoRoot: string;
  turnDeps: TurnDependencies;
};

/** Returns why a scenario cannot run here, or null when it can. */
export function missingCapability(
  requires: Capability[],
  environment: {
    env: Record<string, string | undefined>;
    privateDataDir: string;
  },
): string | null {
  for (const capability of requires) {
    if (capability === "tavily" && !environment.env["TAVILY_API_KEY"]) {
      return "requires web search: set TAVILY_API_KEY";
    }
    if (
      capability === "private_data" &&
      !(
        environment.env["EVAL_PRIVATE_PREFIX"] &&
        // The marker is written last by `eval:private pull|push`, so a directory that
        // was only partly downloaded, or never came from the store, does not count.
        existsSync(path.join(environment.privateDataDir, LOCAL_MANIFEST_NAME))
      )
    ) {
      return `requires the private eval fixture store (#612): set EVAL_PRIVATE_PREFIX and run \`bun run eval:private -- pull\` to fill ${environment.privateDataDir}`;
    }
  }
  return null;
}

function evidenceFor(
  db: SupabaseClient,
  athlete: SeededAthlete,
  reply: string,
  toolCalls: CheckEvidence["toolCalls"],
): CheckEvidence {
  return {
    reply,
    toolCalls,
    async loadRows(table): Promise<Array<Record<string, unknown>>> {
      const { data, error } = await db
        .from(table)
        .select("*")
        .eq("user_id", athlete.userId);
      if (error) throw new Error(`reading ${table}: ${error.message}`);
      return data as Array<Record<string, unknown>>;
    },
    async loadMemory(): Promise<string[]> {
      const { data, error } = await db
        .from("chat_model_states")
        .select("coaching_memory")
        .eq("user_id", athlete.userId);
      if (error) throw new Error(`reading coaching memory: ${error.message}`);
      return activeMemoryStatements(
        data as Array<{ coaching_memory: unknown }>,
      );
    },
  };
}

/** Statements of active coaching-memory records across model-state rows. */
export function activeMemoryStatements(
  rows: Array<{ coaching_memory: unknown }>,
): string[] {
  return rows
    .flatMap((row): unknown[] =>
      Array.isArray(row.coaching_memory) ? row.coaching_memory : [],
    )
    .filter(
      (record): record is { lifecycle?: string; statement: string } =>
        typeof record === "object" &&
        record !== null &&
        typeof (record as { statement?: unknown }).statement === "string",
    )
    .filter((record) => (record.lifecycle ?? "active") === "active")
    .map((record) => record.statement);
}

function toOutcomes(
  turn: number | null,
  results: Awaited<ReturnType<typeof runChecks>>,
): CheckOutcome[] {
  return results.map((result) => ({
    description: result.check.description ?? null,
    detail: result.detail,
    passed: result.passed,
    turn,
    type: result.check.type,
  }));
}

function emptyResult(scenario: Scenario): ScenarioResult {
  return {
    axes: {},
    checks: [],
    durationMs: 0,
    error: null,
    golden_set: scenario.golden_set,
    id: scenario.id,
    known_gap: scenario.known_gap ?? null,
    rubric: [],
    skipReason: null,
    status: "passed",
    title: scenario.title,
    turns: [],
  };
}

export function axisScores(
  grades: ScenarioResult["rubric"],
): ScenarioResult["axes"] {
  const sums = new Map<string, { count: number; total: number }>();
  for (const grade of grades) {
    const entry = sums.get(grade.axis) ?? { count: 0, total: 0 };
    entry.count += 1;
    entry.total += grade.score;
    sums.set(grade.axis, entry);
  }
  return Object.fromEntries(
    [...sums].map(([axis, { count, total }]) => [
      axis,
      Math.round((total / count) * 100) / 100,
    ]),
  );
}

/** Any failed Check fails the scenario; a "fail" grade does too, "partial" does not. */
export function scenarioStatus(
  result: ScenarioResult,
): ScenarioResult["status"] {
  if (result.error !== null) return "error";
  if (result.turns.some((turn) => turn.streamErrors.length > 0))
    return "failed";
  if (result.checks.some((check) => !check.passed)) return "failed";
  if (result.rubric.some((grade) => grade.verdict === "fail")) return "failed";
  return "passed";
}

async function restartBackend(
  context: RunContext,
  current: RunningBackend | null,
  now: Date,
  objectStore?: LoopbackObjectStore,
): Promise<RunningBackend> {
  await current?.stop();
  const backend = await startBackend({
    env: context.backendEnv,
    now,
    ...(objectStore ? { objectStore } : {}),
    repoRoot: context.repoRoot,
  });
  context.onBackend(backend.baseUrl);
  return backend;
}

type TurnSession = {
  athlete: SeededAthlete;
  context: RunContext;
  objectStore?: LoopbackObjectStore;
  result: ScenarioResult;
  scenario: Scenario;
  tavilyMcpUrl: string | undefined;
};

async function playTurn(
  session: TurnSession,
  baseUrl: string,
  index: number,
): Promise<TranscriptTurn> {
  const { athlete, context, result, scenario } = session;
  const turn = scenario.turns[index];
  if (turn === undefined) throw new Error(`scenario has no turn ${index + 1}`);
  const accessToken = mintAccessToken({
    appBaseUrl: context.backendEnv.appBaseUrl,
    grantId: athlete.grantId,
    // The shifted clock is installed, so this is scenario time: the same instant the
    // backend validates against under time-machine.
    now: new Date(),
    scopes: ATHLETE_SCOPES,
    secret: context.backendEnv.jwtSecret,
    userId: athlete.userId,
  });
  const trajectory = await runCoachTurn(
    {
      accessToken,
      ...(turn.attachments.length > 0 ? { attachments: turn.attachments } : {}),
      baseUrl,
      repoRoot: context.repoRoot,
      text: turn.athlete,
      timeZone: scenario.clock.timezone,
      ...(session.tavilyMcpUrl ? { tavilyMcpUrl: session.tavilyMcpUrl } : {}),
    },
    context.turnDeps,
  );
  const date = localDate(new Date(), scenario.clock.timezone);
  const record: TurnRecord = { athlete: turn.athlete, date, ...trajectory };
  result.turns.push(record);
  const checks = await runChecks(
    turn.checks,
    evidenceFor(context.db, athlete, trajectory.reply, trajectory.toolCalls),
  );
  result.checks.push(...toOutcomes(index, checks));
  return {
    athlete: turn.athlete,
    date,
    reply: trajectory.reply,
    toolCalls: trajectory.toolCalls,
  };
}

async function playTurns(session: TurnSession): Promise<TranscriptTurn[]> {
  const { context, scenario } = session;
  let instant = new Date(scenario.clock.start);
  context.clock.set(instant);
  let backend = await restartBackend(
    context,
    null,
    instant,
    session.objectStore,
  );
  const transcript: TranscriptTurn[] = [];
  try {
    for (const [index, turn] of scenario.turns.entries()) {
      if (turn.advance !== undefined && !isZeroAdvance(turn.advance)) {
        instant = advanceInstant(instant, turn.advance);
        context.clock.set(instant);
        backend = await restartBackend(
          context,
          backend,
          instant,
          session.objectStore,
        );
      }
      transcript.push(await playTurn(session, backend.baseUrl, index));
    }
  } finally {
    await backend.stop();
  }
  return transcript;
}

async function gradeScenario(
  session: TurnSession,
  transcript: TranscriptTurn[],
): Promise<void> {
  const { athlete, context, result, scenario } = session;
  const lastReply = transcript.at(-1)?.reply ?? "";
  const allCalls = result.turns.flatMap((turn) => turn.toolCalls);
  const checks = await runChecks(
    scenario.checks,
    evidenceFor(context.db, athlete, lastReply, allCalls),
  );
  result.checks.push(...toOutcomes(null, checks));
  if (context.judge !== null) {
    result.rubric = await context.judge(scenario, transcript);
    result.axes = axisScores(result.rubric);
  }
}

async function cleanUp(
  context: RunContext,
  scenario: Scenario,
  userId: string,
): Promise<void> {
  if (context.keepData) return;
  const failures = await deleteAthlete(context.db, userId);
  if (failures.length > 0) {
    console.error(
      `cleanup for ${scenario.id} left rows: ${failures.join("; ")}`,
    );
  }
}

function needsObjectStore(fixture: Fixture, scenario: Scenario): boolean {
  return (
    fixture.activity_files.length > 0 ||
    scenario.turns.some((turn) =>
      turn.attachments.some((att) => !att.media_type.startsWith("image/")),
    )
  );
}

export async function runScenario(
  scenario: Scenario,
  context: RunContext,
): Promise<ScenarioResult> {
  const result = emptyResult(scenario);
  const missing = missingCapability(scenario.requires, {
    env: process.env,
    privateDataDir: context.privateDataDir,
  });
  if (missing !== null) {
    return { ...result, skipReason: missing, status: "skipped" };
  }

  const started = performance.now();
  const userId = randomUUID();
  let objectStore: LoopbackObjectStore | undefined;
  try {
    const fixture = await loadFixture(context.fixturesDir, scenario.fixture);
    if (needsObjectStore(fixture, scenario)) {
      objectStore = await startLoopbackObjectStore();
    }
    const athlete = await seedAthlete(context.db, fixture, {
      appBaseUrl: context.backendEnv.appBaseUrl,
      clock: {
        start: new Date(scenario.clock.start),
        timeZone: scenario.clock.timezone,
      },
      ...(objectStore ? { objectStore } : {}),
      repoRoot: context.repoRoot,
      userId,
    });
    const tavilyKey = process.env["TAVILY_API_KEY"];
    const session: TurnSession = {
      athlete,
      context,
      ...(objectStore ? { objectStore } : {}),
      result,
      scenario,
      tavilyMcpUrl: tavilyKey ? buildTavilyMcpUrl(tavilyKey) : undefined,
    };
    await gradeScenario(session, await playTurns(session));
  } catch (error) {
    result.error = error instanceof Error ? error.message : String(error);
  } finally {
    await objectStore?.stop();
    await cleanUp(context, scenario, userId);
  }
  result.durationMs = Math.round(performance.now() - started);
  result.status = scenarioStatus(result);
  return result;
}

export function privateDataDirFor(repoRoot: string): string {
  return path.join(repoRoot, ".evals-private");
}
