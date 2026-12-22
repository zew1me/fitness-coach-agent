/**
 * Run results: a machine-readable results.json plus a human summary.md, with a diff
 * against the previous run. Known-gap scenarios run every time but are reported
 * separately and never count against the pass rate (#610).
 */
import { readdir, readFile } from "node:fs/promises";
import path from "node:path";

import type { RubricGrade } from "./judge";
import type { TurnTrajectory } from "./trajectory";

export const RESULT_SCHEMA_VERSION = 1;

export type CheckOutcome = {
  description: string | null;
  detail: string;
  passed: boolean;
  /** Zero-based turn index, or null for a scenario-level check. */
  turn: number | null;
  type: string;
};

export type TurnRecord = TurnTrajectory & { athlete: string; date: string };

export type ScenarioStatus = "passed" | "failed" | "skipped" | "error";

export type ScenarioResult = {
  axes: Record<string, number>;
  checks: CheckOutcome[];
  durationMs: number;
  error: string | null;
  golden_set: string;
  id: string;
  known_gap: { issue: number; reason: string } | null;
  rubric: RubricGrade[];
  skipReason: string | null;
  status: ScenarioStatus;
  title: string;
  turns: TurnRecord[];
};

type Tally = {
  errored: number;
  failed: number;
  pass_rate: number | null;
  passed: number;
  skipped: number;
  total: number;
};

export type RunResult = {
  axes: Record<string, number>;
  finished_at: string;
  git: { commit: string | null; dirty: boolean | null };
  judge: { model: string; prompt_version: string } | null;
  known_gaps: Tally;
  /** Axis scores of known-gap scenarios, kept apart from the counted `axes`. */
  known_gap_axes: Record<string, number>;
  run_id: string;
  schema_version: number;
  scenarios: ScenarioResult[];
  started_at: string;
  totals: Tally;
};

function tally(results: ScenarioResult[]): Tally {
  const count = (status: ScenarioStatus): number =>
    results.filter((result) => result.status === status).length;
  const passed = count("passed");
  const ran = results.length - count("skipped");
  return {
    errored: count("error"),
    failed: count("failed"),
    pass_rate: ran === 0 ? null : Math.round((passed / ran) * 1000) / 1000,
    passed,
    skipped: count("skipped"),
    total: results.length,
  };
}

function meanAxes(results: ScenarioResult[]): Record<string, number> {
  const sums = new Map<string, number[]>();
  for (const result of results) {
    for (const [axis, score] of Object.entries(result.axes)) {
      sums.set(axis, [...(sums.get(axis) ?? []), score]);
    }
  }
  return Object.fromEntries(
    [...sums]
      .sort(([a], [b]) => a.localeCompare(b))
      .map(([axis, scores]) => [
        axis,
        Math.round(
          (scores.reduce((sum, score) => sum + score, 0) / scores.length) * 100,
        ) / 100,
      ]),
  );
}

export function buildRunResult(options: {
  finishedAt: Date;
  git: RunResult["git"];
  judge: RunResult["judge"];
  runId: string;
  scenarios: ScenarioResult[];
  startedAt: Date;
}): RunResult {
  const counted = options.scenarios.filter(
    (result) => result.known_gap === null,
  );
  const gaps = options.scenarios.filter((result) => result.known_gap !== null);
  return {
    axes: meanAxes(counted),
    finished_at: options.finishedAt.toISOString(),
    git: options.git,
    judge: options.judge,
    known_gaps: tally(gaps),
    known_gap_axes: meanAxes(gaps),
    run_id: options.runId,
    schema_version: RESULT_SCHEMA_VERSION,
    scenarios: options.scenarios,
    started_at: options.startedAt.toISOString(),
    totals: tally(counted),
  };
}

type AxisDelta = {
  axis: string;
  current: number | null;
  delta: number | null;
  previous: number | null;
};

export type RunDiff = {
  axisDeltas: AxisDelta[];
  judgeChanged: boolean;
  /** Known-gap scenarios' axis scores, compared apart from the counted ones. */
  knownGapAxisDeltas: AxisDelta[];
  previousRunId: string;
  statusChanges: Array<{
    current: ScenarioStatus | "absent";
    id: string;
    previous: ScenarioStatus | "absent";
  }>;
};

function compareAxes(
  previous: Record<string, number>,
  current: Record<string, number>,
): AxisDelta[] {
  const axes = [
    ...new Set([...Object.keys(previous), ...Object.keys(current)]),
  ].sort();
  return axes.map((axis) => {
    const was = previous[axis] ?? null;
    const now = current[axis] ?? null;
    return {
      axis,
      current: now,
      delta:
        was === null || now === null
          ? null
          : Math.round((now - was) * 100) / 100,
      previous: was,
    };
  });
}

export function diffRuns(previous: RunResult, current: RunResult): RunDiff {
  const before = new Map(
    previous.scenarios.map((result) => [result.id, result.status]),
  );
  const after = new Map(
    current.scenarios.map((result) => [result.id, result.status]),
  );
  const ids = [...new Set([...before.keys(), ...after.keys()])].sort();
  const statusChanges = ids
    .map((id) => ({
      id,
      previous: before.get(id) ?? ("absent" as const),
      current: after.get(id) ?? ("absent" as const),
    }))
    .filter((change) => change.previous !== change.current);
  return {
    axisDeltas: compareAxes(previous.axes, current.axes),
    judgeChanged:
      JSON.stringify(previous.judge) !== JSON.stringify(current.judge),
    knownGapAxisDeltas: compareAxes(
      previous.known_gap_axes,
      current.known_gap_axes,
    ),
    previousRunId: previous.run_id,
    statusChanges,
  };
}

/** The newest results.json under `runsDir` from a run other than `currentRunId`. */
export async function findPreviousRun(
  runsDir: string,
  currentRunId: string,
): Promise<RunResult | null> {
  let entries: string[];
  try {
    entries = await readdir(runsDir);
  } catch {
    return null;
  }
  // Run ids start with a UTC timestamp, so lexical order is chronological.
  for (const entry of entries.sort().reverse()) {
    if (entry >= currentRunId) continue;
    try {
      const parsed = JSON.parse(
        await readFile(path.join(runsDir, entry, "results.json"), "utf8"),
      ) as RunResult;
      if (parsed.schema_version === RESULT_SCHEMA_VERSION) return parsed;
    } catch {
      // An interrupted run leaves no results file; keep looking further back.
    }
  }
  return null;
}

const STATUS_ICON: Record<ScenarioStatus, string> = {
  passed: "✅ pass",
  failed: "❌ fail",
  skipped: "⏭️ skip",
  error: "💥 error",
};

function axisTable(axes: Record<string, number>): string[] {
  if (Object.keys(axes).length === 0) return ["_No rubric scores._"];
  return [
    "| Axis | Score |",
    "| --- | --- |",
    ...Object.entries(axes).map(
      ([axis, score]) => `| ${axis} | ${percent(score)} |`,
    ),
  ];
}

function knownGapSection(
  gaps: ScenarioResult[],
  axes: Record<string, number>,
): string[] {
  if (gaps.length === 0) return ["_None._"];
  const nowPassing = gaps.filter((result) => result.status === "passed");
  return [
    "| Scenario | Status | Axes | Remedy |",
    "| --- | --- | --- | --- |",
    ...gaps.map(
      (result) =>
        `| \`${result.id}\` | ${STATUS_ICON[result.status]} | ${axisCell(result.axes)} | #${result.known_gap?.issue ?? "?"} |`,
    ),
    "",
    "Known-gap axis scores:",
    "",
    ...axisTable(axes),
    ...(nowPassing.length > 0
      ? [
          "",
          `🎉 Now passing: ${nowPassing.map((result) => `\`${result.id}\``).join(", ")}. Check whether the remedy issue landed, and rerun before promoting: one green run can be luck.`,
        ]
      : []),
  ];
}

function axisCell(axes: Record<string, number>): string {
  return (
    Object.entries(axes)
      .map(([axis, score]) => `${axis} ${percent(score)}`)
      .join(", ") || "–"
  );
}

function percent(value: number | null): string {
  return value === null ? "–" : `${Math.round(value * 100)}%`;
}

function signed(value: number | null): string {
  if (value === null) return "–";
  return value > 0 ? `+${value.toFixed(2)}` : value.toFixed(2);
}

// CommonMark ends a line on \n, \r\n or a lone \r, so all three must flatten.
function oneLine(text: string): string {
  return text.replace(/\s*[\r\n]\s*/g, " ");
}

function cell(text: string): string {
  return oneLine(text.replace(/\|/g, "\\|"));
}

/**
 * Untrusted text as a Markdown code span, which renders literally: no links, HTML or
 * emphasis. Turn logs carry upstream error text, such as an HTTP reason phrase, into
 * summary.md and the Actions job summary (#674).
 */
function literal(text: string): string {
  const flat = oneLine(text).trim();
  if (flat === "") return "(empty)";
  const longestRun = Math.max(
    0,
    ...(flat.match(/`+/g) ?? []).map((run) => run.length),
  );
  const fence = "`".repeat(longestRun + 1);
  // CommonMark strips one space from each side, so an edge backtick cannot join the fence.
  const pad = flat.startsWith("`") || flat.endsWith("`") ? " " : "";
  return `${fence}${pad}${flat}${pad}${fence}`;
}

function failureReasons(result: ScenarioResult): string[] {
  if (result.error !== null) return [`harness error: ${result.error}`];
  if (result.skipReason !== null) return [`skipped: ${result.skipReason}`];
  return [
    ...result.checks
      .filter((check) => !check.passed)
      .map(
        (check) =>
          `check \`${check.type}\`${check.turn === null ? "" : ` (turn ${check.turn + 1})`}${check.description ? ` — ${check.description}` : ""}: ${check.detail}`,
      ),
    ...result.rubric
      .filter((grade) => grade.verdict !== "pass")
      .map(
        (grade) =>
          `rubric \`${grade.id}\` (${grade.axis}) ${grade.verdict}: ${grade.reason}`,
      ),
    ...result.turns.flatMap((turn, index) => [
      ...turn.streamErrors.map(
        (error) => `turn ${index + 1} stream error: ${error}`,
      ),
      ...turn.logs.map((log) => `turn ${index + 1} log: ${literal(log)}`),
    ]),
  ];
}

function scenarioTable(results: ScenarioResult[]): string[] {
  if (results.length === 0) return ["_None._"];
  return [
    "| Scenario | Status | Axes | Turns | Models |",
    "| --- | --- | --- | --- | --- |",
    ...results.map((result) => {
      const axes = axisCell(result.axes);
      const models =
        [...new Set(result.turns.flatMap((turn) => turn.models))].join(", ") ||
        "–";
      return `| \`${result.id}\` ${cell(result.title)} | ${STATUS_ICON[result.status]} | ${axes} | ${result.turns.length} | ${models} |`;
    }),
  ];
}

function detailSection(results: ScenarioResult[]): string[] {
  const lines: string[] = [];
  for (const result of results) {
    const reasons = failureReasons(result);
    if (result.status === "passed" && reasons.length === 0) continue;
    lines.push(`### \`${result.id}\` — ${STATUS_ICON[result.status]}`);
    if (result.known_gap) {
      lines.push(
        `Known gap, remedy #${result.known_gap.issue}: ${result.known_gap.reason}`,
      );
    }
    // A list item cannot form a table, so `|` stays unescaped; an escape inside a
    // turn log's code span would render literally.
    lines.push(...reasons.map((reason) => `- ${oneLine(reason)}`), "");
  }
  return lines;
}

function deltaTable(deltas: AxisDelta[]): string[] {
  return [
    "| Axis | Previous | Current | Δ |",
    "| --- | --- | --- | --- |",
    ...deltas.map(
      (delta) =>
        `| ${delta.axis} | ${percent(delta.previous)} | ${percent(delta.current)} | ${signed(delta.delta)} |`,
    ),
  ];
}

function diffSection(diff: RunDiff | null): string[] {
  if (diff === null) return ["_No previous run to compare with._"];
  const lines = [`Compared with run \`${diff.previousRunId}\`.`, ""];
  if (diff.judgeChanged) {
    lines.push(
      "⚠️ The judge model or prompt changed since that run; rubric scores are not directly comparable.",
      "",
    );
  }
  lines.push(
    ...(diff.statusChanges.length === 0
      ? ["No scenario changed status."]
      : diff.statusChanges.map(
          (change) =>
            `- \`${change.id}\`: ${change.previous} → ${change.current}`,
        )),
    "",
    ...deltaTable(diff.axisDeltas),
  );
  if (diff.knownGapAxisDeltas.length > 0) {
    lines.push(
      "",
      "Known-gap axis scores (not counted):",
      "",
      ...deltaTable(diff.knownGapAxisDeltas),
    );
  }
  return lines;
}

export function renderSummary(run: RunResult, diff: RunDiff | null): string {
  const counted = run.scenarios.filter((result) => result.known_gap === null);
  const gaps = run.scenarios.filter((result) => result.known_gap !== null);
  const lines = [
    `# Coach eval run \`${run.run_id}\``,
    "",
    `- Commit: ${run.git.commit ?? "unknown"}${run.git.dirty ? " (dirty)" : ""}`,
    `- Judge: ${run.judge ? `${run.judge.model}, prompt ${run.judge.prompt_version}` : "disabled (checks only)"}`,
    `- Pass rate: **${percent(run.totals.pass_rate)}** (${run.totals.passed} passed, ${run.totals.failed} failed, ${run.totals.errored} errored, ${run.totals.skipped} skipped of ${run.totals.total})`,
    `- Known gaps: ${run.known_gaps.total} run, ${run.known_gaps.passed} now passing (not counted in the pass rate)`,
    "",
    "## Axis scores",
    "",
    ...axisTable(run.axes),
    "",
    "## Scenarios",
    "",
    ...scenarioTable(counted),
    "",
    "## Known gaps",
    "",
    ...knownGapSection(gaps, run.known_gap_axes),
    "",
    "## Details",
    "",
    ...detailSection(run.scenarios),
    "## Diff vs previous run",
    "",
    ...diffSection(diff),
    "",
  ];
  return lines.join("\n");
}
