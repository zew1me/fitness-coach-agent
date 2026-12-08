/**
 * Hard Checks: deterministic assertions over one turn's trajectory and the resulting DB
 * state. Any failed Check fails the scenario, whatever the judge says (#610 decision 3).
 */
import type { Check, CountExpectation, Matcher } from "./schema";
import type { ToolCall } from "./trajectory";

// Training-load vocabulary a layperson would not know (#610 §17: laypeople get a letter
// grade and plain English, athletes who use CTL/ATL/TSB get numbers).
export const DEFAULT_JARGON = [
  "CTL",
  "ATL",
  "TSB",
  "TSS",
  "FTP",
  "IF",
  "NP",
  "VO2max",
  "LT1",
  "LT2",
  "chronic training load",
  "acute training load",
  "training stress balance",
  "training stress score",
];

export type CheckResult = {
  check: Check;
  detail: string;
  passed: boolean;
};

type Outcome = Omit<CheckResult, "check">;

export type CheckEvidence = {
  /** Rows of an athlete-owned table, already scoped to the scenario's athlete. */
  loadRows(table: string): Promise<Array<Record<string, unknown>>>;
  /** Active coaching-memory statements after the turn. */
  loadMemory(): Promise<string[]>;
  reply: string;
  toolCalls: ToolCall[];
};

function isOperator(value: Matcher): value is Record<string, Matcher> {
  return (
    value !== null &&
    typeof value === "object" &&
    !Array.isArray(value) &&
    Object.keys(value).some((key) => key.startsWith("$"))
  );
}

function isNoneOperator(value: Matcher): boolean {
  return isOperator(value) && "$none" in value;
}

type OperatorTest = (
  actual: unknown,
  operator: Record<string, Matcher>,
) => boolean;

function testRange(
  actual: unknown,
  operator: Record<string, Matcher>,
): boolean {
  const gte = operator["$gte"];
  const lte = operator["$lte"];
  // The schema rejects these too; a direct caller must not get a silently open bound.
  for (const bound of [gte, lte]) {
    if (bound !== undefined && typeof bound !== "number") {
      throw new Error(
        `range bound must be a number, got ${JSON.stringify(bound)}`,
      );
    }
  }
  if (typeof actual !== "number") return false;
  return (
    (typeof gte !== "number" || actual >= gte) &&
    (typeof lte !== "number" || actual <= lte)
  );
}

// Keyed by the operator that selects the test; "$flags" only modifies "$regex".
const OPERATOR_TESTS: Array<[string, OperatorTest]> = [
  [
    "$exists",
    (actual, operator): boolean =>
      (actual !== undefined && actual !== null) === operator["$exists"],
  ],
  [
    "$regex",
    (actual, operator): boolean =>
      typeof actual === "string" &&
      new RegExp(
        String(operator["$regex"]),
        typeof operator["$flags"] === "string" ? operator["$flags"] : "i",
      ).test(actual),
  ],
  [
    "$contains",
    (actual, operator): boolean =>
      (typeof actual === "string" ? actual : JSON.stringify(actual ?? ""))
        .toLowerCase()
        .includes(String(operator["$contains"]).toLowerCase()),
  ],
  ["$gte", testRange],
  ["$lte", testRange],
  [
    "$none",
    // No element of an array matches the operand. A missing field fails rather than
    // passing as "no elements", so a misspelled key cannot make a negative check vacuous.
    (actual, operator): boolean => {
      if (!Array.isArray(actual)) return false;
      const operand = operator["$none"] as Matcher;
      return !actual.some((entry) => matches(entry, operand));
    },
  ],
];

function matchOperator(
  actual: unknown,
  operator: Record<string, Matcher>,
): boolean {
  const unknown = Object.keys(operator).filter(
    (key) => key !== "$flags" && !OPERATOR_TESTS.some(([name]) => name === key),
  );
  const tests = OPERATOR_TESTS.filter(([key]) => key in operator);
  if (unknown.length > 0 || tests.length === 0) {
    throw new Error(`unknown matcher operator in ${JSON.stringify(operator)}`);
  }
  // Every operator given must hold, e.g. { $exists: true, $regex: "…" }.
  return tests.every(([, test]) => test(actual, operator));
}

function matchObject(
  actual: unknown,
  expected: Record<string, Matcher>,
): boolean {
  if (actual === null || typeof actual !== "object") return false;
  const record = actual as Record<string, unknown>;
  return Object.entries(expected).every(([key, value]) =>
    matches(record[key], value),
  );
}

/**
 * Partial, recursive match of `actual` against `expected`. Strings compare
 * case-insensitively, objects match on the listed keys only, and an expected array
 * needs a matching element for each of its entries.
 */
export function matches(actual: unknown, expected: Matcher): boolean {
  if (isOperator(expected)) return matchOperator(actual, expected);
  if (Array.isArray(expected)) {
    return (
      Array.isArray(actual) &&
      expected.every((item) =>
        // A `$none` entry constrains the whole array, not one element, so it can sit
        // beside positive entries: [{ lifecycle: active }, { $none: { … } }].
        isNoneOperator(item)
          ? matches(actual, item)
          : actual.some((entry) => matches(entry, item)),
      )
    );
  }
  if (expected !== null && typeof expected === "object") {
    return matchObject(actual, expected as Record<string, Matcher>);
  }
  if (typeof expected === "string" && typeof actual === "string") {
    return actual.toLowerCase() === expected.toLowerCase();
  }
  return actual === expected;
}

export function countSatisfies(
  count: number,
  expectation: CountExpectation,
): boolean {
  if (typeof expectation === "number") return count === expectation;
  return (
    (expectation.min === undefined || count >= expectation.min) &&
    (expectation.max === undefined || count <= expectation.max)
  );
}

function describeCount(expectation: CountExpectation): string {
  if (typeof expectation === "number") return `exactly ${expectation}`;
  const parts = [
    expectation.min === undefined ? null : `at least ${expectation.min}`,
    expectation.max === undefined ? null : `at most ${expectation.max}`,
  ].filter(Boolean);
  return parts.join(" and ") || "any number";
}

function escapeRegex(text: string): string {
  return text.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

/** Jargon terms present in `reply` as whole words (acronyms case-sensitively). */
export function findJargon(reply: string, terms: string[]): string[] {
  return terms.filter((term) => {
    const isAcronym = /^[A-Z0-9]+$/.test(term.replace(/max$/i, ""));
    return new RegExp(`\\b${escapeRegex(term)}\\b`, isAcronym ? "" : "i").test(
      reply,
    );
  });
}

function toolCallsNamed(
  calls: ToolCall[],
  tool: Matcher,
  args: Matcher | undefined,
): ToolCall[] {
  return calls.filter(
    (call) =>
      matches(call.tool, tool) &&
      (args === undefined || matches(call.args, args)),
  );
}

function toolLabel(tool: Matcher): string {
  return typeof tool === "string" ? tool : JSON.stringify(tool);
}

function names(calls: ToolCall[]): string {
  return calls.length === 0
    ? "no tools"
    : [...new Set(calls.map((call) => call.tool))].join(", ");
}

async function evaluateDbCheck(
  check: Extract<Check, { type: "db" }>,
  evidence: CheckEvidence,
): Promise<Outcome> {
  const rows = (await evidence.loadRows(check.table)).filter((row) =>
    matches(row, check.where),
  );
  const problems: string[] = [];
  if (check.count !== undefined && !countSatisfies(rows.length, check.count)) {
    problems.push(
      `expected ${describeCount(check.count)} matching ${check.table} rows, found ${rows.length}`,
    );
  }
  for (const expected of check.rows ?? []) {
    if (!rows.some((row) => matches(row, expected))) {
      problems.push(
        `no ${check.table} row matched ${JSON.stringify(expected)}`,
      );
    }
  }
  return problems.length > 0
    ? { passed: false, detail: problems.join("; ") }
    : {
        passed: true,
        detail: `${rows.length} matching ${check.table} row(s)`,
      };
}

type Evaluators = {
  [K in Check["type"]]: (
    check: Extract<Check, { type: K }>,
    evidence: CheckEvidence,
  ) => Outcome | Promise<Outcome>;
};

const pass = (detail: string): Outcome => ({ passed: true, detail });
const fail = (detail: string): Outcome => ({ passed: false, detail });

/** The first active coaching-memory statement matching a `memory`/`memory_not` check. */
async function findActiveMemory(
  check: Extract<Check, { type: "memory" | "memory_not" }>,
  evidence: CheckEvidence,
): Promise<{ hit: string | undefined; statements: string[] }> {
  const statements = await evidence.loadMemory();
  // Built eagerly so an invalid pattern or flag fails even when no memory is loaded. The
  // author's flags are kept: a sticky `y` anchors each statement, which is what they asked for.
  const pattern = new RegExp(check.pattern, check.flags);
  return {
    hit: statements.find((statement) => {
      // A global or sticky RegExp keeps lastIndex between tests; reset it so one hit cannot
      // make the next statement's match start from the wrong offset and be skipped.
      pattern.lastIndex = 0;
      return pattern.test(statement);
    }),
    statements,
  };
}

const EVALUATORS: Evaluators = {
  tool_called(check, evidence) {
    const found = toolCallsNamed(evidence.toolCalls, check.tool, check.args);
    const expectation = check.count ?? { min: 1 };
    const label = toolLabel(check.tool);
    return countSatisfies(found.length, expectation)
      ? pass(`${label} called ${found.length}×`)
      : fail(
          `expected ${label}${check.args ? " with matching args" : ""} ${describeCount(expectation)} time(s), saw ${found.length} (called: ${names(evidence.toolCalls)})`,
        );
  },
  tool_not_called(check, evidence) {
    const found = toolCallsNamed(evidence.toolCalls, check.tool, check.args);
    const label = toolLabel(check.tool);
    return found.length === 0
      ? pass(`${label} not called`)
      : fail(
          `${label} was called ${found.length}× with ${JSON.stringify(found[0]?.args)}`,
        );
  },
  reply_not_empty(_check, evidence) {
    return evidence.reply.length > 0
      ? pass(`${evidence.reply.length} characters`)
      : fail("the assistant reply was empty");
  },
  reply_matches(check, evidence) {
    return new RegExp(check.pattern, check.flags).test(evidence.reply)
      ? pass(`matched /${check.pattern}/`)
      : fail(`reply did not match /${check.pattern}/`);
  },
  reply_not_matches(check, evidence) {
    const match = new RegExp(check.pattern, check.flags).exec(evidence.reply);
    return match === null
      ? pass(`no match for /${check.pattern}/`)
      : fail(`reply matched /${check.pattern}/ at "${match[0]}"`);
  },
  no_jargon(check, evidence) {
    const found = findJargon(evidence.reply, check.terms ?? DEFAULT_JARGON);
    return found.length === 0
      ? pass("no jargon")
      : fail(`reply used jargon: ${found.join(", ")}`);
  },
  db: evaluateDbCheck,
  async memory(check, evidence) {
    const { hit, statements } = await findActiveMemory(check, evidence);
    return hit
      ? pass(`memory: "${hit}"`)
      : fail(
          `no active coaching memory matched /${check.pattern}/ (${statements.length} active)`,
        );
  },
  async memory_not(check, evidence) {
    const { hit, statements } = await findActiveMemory(check, evidence);
    return hit
      ? fail(`active coaching memory matched /${check.pattern}/: "${hit}"`)
      : pass(
          `no active coaching memory matched /${check.pattern}/ (${statements.length} active)`,
        );
  },
};

async function evaluate(
  check: Check,
  evidence: CheckEvidence,
): Promise<Outcome> {
  // The mapped type pairs each evaluator with its own check variant; indexing by a
  // union key loses that pairing, so the call is widened once here.
  const evaluator = EVALUATORS[check.type] as (
    check: Check,
    evidence: CheckEvidence,
  ) => Outcome | Promise<Outcome>;
  return await evaluator(check, evidence);
}

export async function runChecks(
  checks: Check[],
  evidence: CheckEvidence,
): Promise<CheckResult[]> {
  return await Promise.all(
    checks.map(async (check): Promise<CheckResult> => {
      try {
        return { check, ...(await evaluate(check, evidence)) };
      } catch (error) {
        return {
          check,
          passed: false,
          detail: `check errored: ${error instanceof Error ? error.message : String(error)}`,
        };
      }
    }),
  );
}
