/**
 * Golden scenario eval runner (#611). Usage: `bun run eval --help`.
 *
 * Runs scripted scenarios against the real coach orchestrator and model ladder, with
 * per-scenario athletes seeded into local Supabase, and writes results.json plus a
 * human summary.md under .evals/runs/<run-id>/.
 */
import { execFileSync } from "node:child_process";
import { mkdir, writeFile } from "node:fs/promises";
import path from "node:path";
import { parseArgs } from "node:util";

import { createClient, type SupabaseClient } from "@supabase/supabase-js";

import { installShiftedClock } from "./harness/clock";
import {
  evalBackendEnv,
  evalTraceExportDisabled,
  loadAllowedEnvFile,
  scrubPrivateFixtureCredentials,
  UnsafeTargetError,
  type EvalBackendEnv,
} from "./harness/env";
import {
  createOpenAiJudge,
  JUDGE_PROMPT_VERSION,
  judgeModel,
} from "./harness/judge";
import {
  buildRunResult,
  diffRuns,
  findPreviousRun,
  renderSummary,
  type RunResult,
  type ScenarioResult,
} from "./harness/report";
import { privateDataDirFor, runScenario } from "./harness/run";
import { filterScenarios, loadScenarios } from "./harness/scenarios";
import { type Scenario } from "./harness/schema";
import { installFetchRecorder } from "./harness/trajectory";

const HELP = `Usage: bun run eval [options]

Runs golden coach scenarios against local Supabase and the real model ladder.

Options:
  --scenario <id>   Run this scenario id (or id prefix); repeatable
  --set <name>      Run one golden set; repeatable
  --tag <tag>       Run scenarios with this tag; repeatable
  --list            List matching scenarios and exit
  --no-judge        Run hard checks only (no LLM-judge rubric)
  --keep-data       Keep seeded athletes in local Supabase for debugging
  --out <dir>       Results directory (default .evals/runs)
  --verbose         Echo coach logs
  -h, --help        Show this help

Environment:
  OPENAI_API_KEY    Required. Read from the shell or, allowlisted, from EVAL_ENV_FILE
                    (default .env.local); only OPENAI_*, TAVILY_API_KEY and EVAL_* are read.
  TAVILY_API_KEY    Enables web search; scenarios that require it skip without it.
  OPENAI_AGENTS_DISABLE_TRACING
                    Set to 0 to export Agents SDK traces; eval runs leave it off.
  EVAL_JUDGE_MODEL  Overrides the fixed judge model (scores become incomparable).
`;

const REPO_ROOT = path.resolve(import.meta.dirname, "..");

type Options = {
  judge: boolean;
  keepData: boolean;
  list: boolean;
  out: string;
  scenarioIds: string[];
  sets: string[];
  tags: string[];
  verbose: boolean;
};

function print(line = ""): void {
  process.stdout.write(`${line}\n`);
}

function parseOptions(): Options | null {
  const { values } = parseArgs({
    options: {
      scenario: { type: "string", multiple: true, default: [] },
      set: { type: "string", multiple: true, default: [] },
      tag: { type: "string", multiple: true, default: [] },
      list: { type: "boolean", default: false },
      "no-judge": { type: "boolean", default: false },
      "keep-data": { type: "boolean", default: false },
      out: { type: "string", default: path.join(REPO_ROOT, ".evals", "runs") },
      verbose: { type: "boolean", default: false },
      help: { type: "boolean", short: "h", default: false },
    },
  });
  if (values.help) return null;
  return {
    judge: !values["no-judge"],
    keepData: values["keep-data"],
    list: values.list,
    out: path.resolve(values.out),
    scenarioIds: values.scenario,
    sets: values.set,
    tags: values.tag,
    verbose: values.verbose,
  };
}

function gitInfo(): RunResult["git"] {
  try {
    const run = (args: string[]): string =>
      execFileSync("git", args, { cwd: REPO_ROOT, encoding: "utf8" }).trim();
    return {
      commit: run(["rev-parse", "HEAD"]),
      dirty: run(["status", "--porcelain"]).length > 0,
    };
  } catch {
    return { commit: null, dirty: null };
  }
}

function progressLine(result: ScenarioResult): string {
  const label = result.known_gap ? " (known gap)" : "";
  const reason =
    result.error ??
    result.skipReason ??
    result.checks.find((check) => !check.passed)?.detail ??
    result.rubric.find((grade) => grade.verdict === "fail")?.reason ??
    "";
  return `${result.status.toUpperCase().padEnd(7)} ${result.id}${label}${reason ? ` — ${reason}` : ""}`;
}

function listScenarios(scenarios: Scenario[]): void {
  for (const scenario of scenarios) {
    const gap = scenario.known_gap
      ? `\tknown-gap #${scenario.known_gap.issue}`
      : "";
    print(`${scenario.id}\t${scenario.status}${gap}\t${scenario.title}`);
  }
}

/** Fails fast, with the fix, when a run cannot start. */
async function prepareEnvironment(): Promise<{
  backendEnv: EvalBackendEnv;
  db: SupabaseClient;
}> {
  await loadAllowedEnvFile(
    process.env["EVAL_ENV_FILE"] ?? path.join(REPO_ROOT, ".env.local"),
  );
  if (!process.env["OPENAI_API_KEY"]) {
    throw new UnsafeTargetError(
      "OPENAI_API_KEY is not set. Export it or point EVAL_ENV_FILE at a file that has it.",
    );
  }
  const backendEnv = evalBackendEnv();
  const db = createClient(
    backendEnv.supabaseUrl,
    backendEnv.supabaseServiceRoleKey,
    { auth: { autoRefreshToken: false, persistSession: false } },
  );
  const ping = await db.from("athlete_profiles").select("user_id").limit(1);
  if (ping.error) {
    throw new UnsafeTargetError(
      `Local Supabase is not reachable at ${backendEnv.supabaseUrl} (${ping.error.message}). Run \`bun run db:start\`.`,
    );
  }
  return { backendEnv, db };
}

async function runAll(
  scenarios: Scenario[],
  options: Options,
): Promise<ScenarioResult[]> {
  const { backendEnv, db } = await prepareEnvironment();
  // Both are installed before the orchestrator is imported: model tiers read OPENAI_*
  // at module load, and the OpenAI client must pick up the recording fetch.
  let backendOrigin = "";
  const recorder = installFetchRecorder(() => backendOrigin);
  const clock = installShiftedClock();
  const results: ScenarioResult[] = [];
  try {
    const { streamCoachTurn } = await import("../lib/agent/orchestrator");
    // Set on the SDK's trace provider, which the coach's `tracingDisabled: false`
    // runners cannot override; production tracing is untouched.
    const { setTracingDisabled } = await import("@openai/agents");
    setTracingDisabled(evalTraceExportDisabled());
    for (const scenario of scenarios) {
      // Scenarios share one shifted clock, one fetch recorder and one backend process,
      // so they cannot overlap.
      // react-doctor-disable-next-line react-doctor/async-await-in-loop
      const result = await runScenario(scenario, {
        backendEnv,
        clock,
        db,
        fixturesDir: path.join(REPO_ROOT, "evals", "fixtures"),
        judge: options.judge ? createOpenAiJudge() : null,
        keepData: options.keepData,
        onBackend: (origin) => {
          backendOrigin = origin;
        },
        privateDataDir: privateDataDirFor(REPO_ROOT),
        repoRoot: REPO_ROOT,
        turnDeps: { recorder, streamCoachTurn, verbose: options.verbose },
      });
      results.push(result);
      print(progressLine(result));
    }
  } finally {
    clock.restore();
    recorder.uninstall();
  }
  return results;
}

async function writeRun(run: RunResult, outDir: string): Promise<void> {
  const previous = await findPreviousRun(outDir, run.run_id);
  const summary = renderSummary(run, previous ? diffRuns(previous, run) : null);
  const runDir = path.join(outDir, run.run_id);
  await mkdir(runDir, { recursive: true });
  await writeFile(
    path.join(runDir, "results.json"),
    `${JSON.stringify(run, null, 2)}\n`,
  );
  await writeFile(path.join(runDir, "summary.md"), summary);
  const rate = run.totals.pass_rate;
  print();
  print(`Results: ${path.join(runDir, "results.json")}`);
  print(`Summary: ${path.join(runDir, "summary.md")}`);
  print(
    `Pass rate ${rate === null ? "–" : `${Math.round(rate * 100)}%`}; known gaps ${run.known_gaps.passed}/${run.known_gaps.total} passing.`,
  );
}

async function main(): Promise<number> {
  // First, before anything reads or spawns with the environment (#612).
  scrubPrivateFixtureCredentials();
  const options = parseOptions();
  if (options === null) {
    print(HELP);
    return 0;
  }
  const scenarios = filterScenarios(
    await loadScenarios(path.join(REPO_ROOT, "evals", "scenarios")),
    { goldenSets: options.sets, ids: options.scenarioIds, tags: options.tags },
  );
  if (options.list) {
    listScenarios(scenarios);
    return 0;
  }
  if (scenarios.length === 0) {
    console.error("No scenarios matched.");
    return 2;
  }

  // Captured before the shifted clock is installed, so run ids sort by real time.
  const startedAt = new Date();
  const results = await runAll(scenarios, options);
  const run = buildRunResult({
    finishedAt: new Date(),
    git: gitInfo(),
    judge: options.judge
      ? { model: judgeModel(), prompt_version: JUDGE_PROMPT_VERSION }
      : null,
    runId: startedAt.toISOString().replace(/[:.]/g, "-"),
    scenarios: results,
    startedAt,
  });
  await writeRun(run, options.out);
  // Known gaps are expected to fail and never fail the run.
  return run.totals.failed + run.totals.errored > 0 ? 1 : 0;
}

main().then(
  (code) => {
    process.exitCode = code;
  },
  (error: unknown) => {
    console.error(
      error instanceof UnsafeTargetError
        ? error.message
        : error instanceof Error
          ? (error.stack ?? error.message)
          : String(error),
    );
    process.exitCode = 2;
  },
);
