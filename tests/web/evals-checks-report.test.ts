import { mkdtemp, mkdir, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";

import { OpenAITracingExporter } from "@openai/agents";
import { afterEach, describe, expect, it, vi } from "vitest";

import {
  countSatisfies,
  DEFAULT_JARGON,
  findJargon,
  matches,
  runChecks,
  type CheckEvidence,
  type CheckResult,
} from "../../evals/harness/checks";
import {
  buildRunResult,
  diffRuns,
  findPreviousRun,
  renderSummary,
  type RunResult,
  type ScenarioResult,
} from "../../evals/harness/report";
import { checkSchema, type Check } from "../../evals/harness/schema";
import {
  installFetchRecorder,
  parseUiStream,
  redactDataUrls,
  summarizeStream,
} from "../../evals/harness/trajectory";

function evidence(overrides: Partial<CheckEvidence> = {}): CheckEvidence {
  return {
    loadMemory: () => Promise.resolve([]),
    loadRows: () => Promise.resolve([]),
    reply: "",
    toolCalls: [],
    ...overrides,
  };
}

function check(input: unknown): Check {
  return checkSchema.parse(input);
}

async function runOne(
  input: unknown,
  overrides: Partial<CheckEvidence> = {},
): Promise<CheckResult> {
  const [result] = await runChecks([check(input)], evidence(overrides));
  if (!result) throw new Error("no result");
  return result;
}

describe("eval matchers", () => {
  it("matches objects partially and strings case-insensitively", () => {
    expect(
      matches({ sport: "Strength", extra: 1 }, { sport: "strength" }),
    ).toBe(true);
    expect(matches({ sport: "cycling" }, { sport: "strength" })).toBe(false);
    expect(matches(null, { sport: "strength" })).toBe(false);
    expect(matches(5, 5)).toBe(true);
  });

  it("requires a matching element for every expected array entry", () => {
    expect(matches(["a", "b", "c"], ["c", "a"])).toBe(true);
    expect(matches(["a"], ["a", "z"])).toBe(false);
    expect(matches("a", ["a"])).toBe(false);
  });

  it("supports regex, contains, exists and range operators", () => {
    expect(matches("Tavily_Search", { $regex: "^tavily" })).toBe(true);
    expect(matches("Tavily_Search", { $regex: "^tavily", $flags: "" })).toBe(
      false,
    );
    expect(matches(12, { $regex: "1" })).toBe(false);
    expect(matches({ deep: ["Limber 11"] }, { $contains: "limber" })).toBe(
      true,
    );
    expect(matches(undefined, { $exists: false })).toBe(true);
    expect(matches(0, { $exists: true })).toBe(true);
    expect(matches(40, { $gte: 38, $lte: 42 })).toBe(true);
    expect(matches(45, { $lte: 42 })).toBe(false);
    expect(matches("40", { $gte: 38 })).toBe(false);
    expect(() => matches(1, { $nope: 1 })).toThrow(/unknown matcher operator/);
    // Every operator given must hold, not just the first one found.
    expect(matches("abc", { $exists: true, $regex: "^z" })).toBe(false);
    expect(matches("abc", { $exists: true, $regex: "^a" })).toBe(true);
    expect(() => matches(1, { $gte: 0, $nope: 1 })).toThrow(
      /unknown matcher operator/,
    );
  });

  it("supports $none over arrays", () => {
    const memory = [
      {
        category: "follow_up",
        lifecycle: "resolved",
        followUpAt: "2026-11-02",
      },
      { category: "follow_up", lifecycle: "active", followUpAt: "2026-11-30" },
    ];
    const staleActive = {
      $none: { lifecycle: "active", followUpAt: { $regex: "^2026-11-02" } },
    };
    expect(matches(memory, staleActive)).toBe(true);
    expect(
      matches(
        [...memory, { lifecycle: "active", followUpAt: "2026-11-02" }],
        staleActive,
      ),
    ).toBe(false);
    // A missing field (for example a misspelled key) or a scalar fails, never passes.
    expect(matches(undefined, staleActive)).toBe(false);
    expect(matches("2026-11-02", staleActive)).toBe(false);
  });

  it("applies a $none entry of an expected array to the whole array", () => {
    // The scenario shape: a positive element plus a $none entry in the same list.
    const expected = {
      coaching_memory: [
        { lifecycle: "active", followUpAt: { $regex: "^2026-11-30" } },
        {
          $none: { lifecycle: "active", followUpAt: { $regex: "^2026-11-02" } },
        },
      ],
    };
    const resolved = {
      lifecycle: "resolved",
      followUpAt: "2026-11-02T17:00:00.000Z",
    };
    const next = {
      lifecycle: "active",
      followUpAt: "2026-11-30T17:00:00.000Z",
    };
    expect(matches({ coaching_memory: [resolved, next] }, expected)).toBe(true);
    expect(
      matches(
        { coaching_memory: [{ ...resolved, lifecycle: "active" }, next] },
        expected,
      ),
    ).toBe(false);
    expect(matches({ coaching_memory: [resolved] }, expected)).toBe(false);
  });

  it("checks exact and ranged counts", () => {
    expect(countSatisfies(2, 2)).toBe(true);
    expect(countSatisfies(2, { min: 1 })).toBe(true);
    expect(countSatisfies(3, { min: 1, max: 2 })).toBe(false);
  });

  it("flags jargon as whole words, acronyms case-sensitively", () => {
    expect(findJargon("Your CTL is 40 and TSB is -5.", DEFAULT_JARGON)).toEqual(
      ["CTL", "TSB"],
    );
    // "if" in prose and "ctl" inside another word are not jargon.
    expect(
      findJargon("Ride easy if tired; octl is not a word.", DEFAULT_JARGON),
    ).toEqual([]);
    expect(
      findJargon("Your chronic training load rose.", DEFAULT_JARGON),
    ).toEqual(["chronic training load"]);
  });
});

describe("eval check schema", () => {
  it("rejects a count written as a matcher operator", () => {
    expect(
      checkSchema.safeParse({
        type: "tool_called",
        tool: "get_recent_activities",
        count: { $gte: 2 },
      }).success,
    ).toBe(false);
    expect(
      checkSchema.safeParse({
        type: "tool_called",
        tool: "get_recent_activities",
        count: { min: 2 },
      }).success,
    ).toBe(true);
  });

  it("rejects matcher operands of the wrong type", () => {
    const check = (args: unknown): boolean =>
      checkSchema.safeParse({ type: "tool_called", tool: "x", args }).success;
    expect(check({ watts: { $gte: "40" } })).toBe(false);
    expect(check({ watts: { $gte: 40, $lte: 60 } })).toBe(true);
    expect(check({ note: { $regex: 1 } })).toBe(false);
    expect(check({ note: { $nope: 1 } })).toBe(false);
    expect(check({ items: { $none: { kind: { $regex: "^x" } } } })).toBe(true);
    expect(check({ items: { $none: { kind: { $gte: "1" } } } })).toBe(false);
    expect(() => matches(10, { $gte: "40" })).toThrow(/must be a number/);
  });
});

describe("eval hard checks", () => {
  const calls = [
    {
      args: { operation: { action: "upsert" } },
      callId: "1",
      tool: "update_coaching_memory",
    },
    { args: { query: "limber 11" }, callId: "2", tool: "tavily_search" },
  ];

  it("passes and fails tool_called with readable details", async () => {
    expect(
      (
        await runOne(
          { type: "tool_called", tool: "tavily_search" },
          { toolCalls: calls },
        )
      ).passed,
    ).toBe(true);
    expect(
      (
        await runOne(
          {
            type: "tool_called",
            tool: "update_coaching_memory",
            args: { operation: { action: "dismiss" } },
          },
          { toolCalls: calls },
        )
      ).detail,
    ).toMatch(
      /with matching args at least 1 time\(s\), saw 0 \(called: update_coaching_memory, tavily_search\)/,
    );
    expect(
      (
        await runOne(
          { type: "tool_called", tool: { $regex: "^tavily" }, count: 2 },
          { toolCalls: calls },
        )
      ).detail,
    ).toMatch(/exactly 2/);
  });

  it("evaluates tool_not_called", async () => {
    expect(
      (
        await runOne(
          { type: "tool_not_called", tool: "adjust_plan" },
          { toolCalls: calls },
        )
      ).passed,
    ).toBe(true);
    const result = await runOne(
      { type: "tool_not_called", tool: "tavily_search" },
      { toolCalls: calls },
    );
    expect(result.passed).toBe(false);
    expect(result.detail).toContain("limber 11");
  });

  it("evaluates reply checks", async () => {
    expect((await runOne({ type: "reply_not_empty" })).detail).toBe(
      "the assistant reply was empty",
    );
    expect(
      (
        await runOne(
          { type: "reply_matches", pattern: "a day" },
          { reply: "Today is an A day." },
        )
      ).passed,
    ).toBe(true);
    const notMatches = await runOne(
      { type: "reply_not_matches", pattern: "groiners" },
      { reply: "11. Groiners" },
    );
    expect(notMatches.passed).toBe(false);
    expect(notMatches.detail).toContain('"Groiners"');
    expect(
      (await runOne({ type: "no_jargon" }, { reply: "Your TSS was 80." }))
        .detail,
    ).toBe("reply used jargon: TSS");
  });

  it("evaluates db checks against the athlete's rows", async () => {
    const loadRows = vi.fn(() =>
      Promise.resolve([
        { sport: "strength", activity_date: "2026-11-18" },
        { sport: "cycling", activity_date: "2026-11-18" },
      ]),
    );
    const passed = await runOne(
      {
        type: "db",
        table: "activities",
        where: { activity_date: "2026-11-18" },
        count: 2,
        rows: [{ sport: "strength" }],
      },
      { loadRows },
    );
    expect(passed).toMatchObject({
      passed: true,
      detail: "2 matching activities row(s)",
    });
    expect(loadRows).toHaveBeenCalledWith("activities");
    const failed = await runOne(
      {
        type: "db",
        table: "activities",
        where: { sport: "strength" },
        count: 0,
        rows: [{ sport: "training" }],
      },
      { loadRows },
    );
    expect(failed.passed).toBe(false);
    expect(failed.detail).toContain(
      "expected exactly 0 matching activities rows, found 1",
    );
    expect(failed.detail).toContain(
      'no activities row matched {"sport":"training"}',
    );
  });

  it("evaluates memory checks and reports errors as failures", async () => {
    expect(
      (
        await runOne(
          { type: "memory", pattern: "limber" },
          { loadMemory: () => Promise.resolve(["Limber 11: ..."]) },
        )
      ).passed,
    ).toBe(true);
    const errored = await runOne(
      { type: "memory", pattern: "limber" },
      { loadMemory: () => Promise.reject(new Error("db down")) },
    );
    expect(errored).toMatchObject({
      passed: false,
      detail: "check errored: db down",
    });
  });

  it("evaluates memory_not checks (pass, fail, flags, and errors)", async () => {
    const passed = await runOne(
      { type: "memory_not", pattern: "travel|saturday" },
      { loadMemory: () => Promise.resolve(["Prefers plain language."]) },
    );
    expect(passed).toMatchObject({
      passed: true,
      detail: "no active coaching memory matched /travel|saturday/ (1 active)",
    });

    const failed = await runOne(
      { type: "memory_not", pattern: "travel|saturday" },
      {
        loadMemory: () =>
          Promise.resolve(["Travelling for work through Saturday."]),
      },
    );
    expect(failed.passed).toBe(false);
    expect(failed.detail).toContain("Travelling for work through Saturday.");

    const caseSensitivePassed = await runOne(
      { type: "memory_not", pattern: "TRAVEL", flags: "" },
      {
        loadMemory: () =>
          Promise.resolve(["Travelling for work through Saturday."]),
      },
    );
    expect(caseSensitivePassed.passed).toBe(true);

    // An explicit sticky flag anchors each statement, so a mid-statement hit does not count.
    const stickyPassed = await runOne(
      { type: "memory_not", pattern: "travel", flags: "y" },
      { loadMemory: () => Promise.resolve(["Big travel plans"]) },
    );
    expect(stickyPassed.passed).toBe(true);

    // An invalid flag is reported even when no memory is loaded, rather than passing silently.
    const invalidFlagErrored = await runOne(
      { type: "memory_not", pattern: "travel", flags: "q" },
      { loadMemory: () => Promise.resolve([]) },
    );
    expect(invalidFlagErrored.passed).toBe(false);

    // A global/sticky flag must not carry lastIndex across statements and skip a hit.
    const globalFlagFailed = await runOne(
      { type: "memory_not", pattern: "travel", flags: "gi" },
      {
        loadMemory: () =>
          Promise.resolve(["Travel day Friday.", "Travel back Sunday."]),
      },
    );
    expect(globalFlagFailed.passed).toBe(false);

    const errored = await runOne(
      { type: "memory_not", pattern: "travel" },
      { loadMemory: () => Promise.reject(new Error("db down")) },
    );
    expect(errored).toMatchObject({
      passed: false,
      detail: "check errored: db down",
    });
  });
});

describe("eval trajectory", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("parses the UI message stream into reply, tool calls and errors", () => {
    const body = [
      'data: {"type":"start"}',
      'data: {"type":"tool-input-available","toolCallId":"c1","toolName":"get_recent_activities","input":{"days":14}}',
      'data: {"type":"tool-output-available","toolCallId":"c1","output":{"activities":[]}}',
      'data: {"type":"text-delta","id":"t","delta":"Today is "}',
      'data: {"type":"text-delta","id":"t","delta":"an A day. "}',
      "data: not json",
      'data: {"type":"error","errorText":"boom"}',
      "data: [DONE]",
    ].join("\n\n");
    expect(summarizeStream(parseUiStream(body))).toEqual({
      errors: ["boom"],
      reply: "Today is an A day.",
      toolCalls: [
        {
          args: { days: 14 },
          callId: "c1",
          output: { activities: [] },
          tool: "get_recent_activities",
        },
      ],
    });
  });

  it("records engine calls, models, offered tools and searches per turn", async () => {
    const realFetch = vi.fn(() =>
      Promise.resolve(new Response("{}", { status: 201 })),
    );
    vi.stubGlobal("fetch", realFetch);
    const recorder = installFetchRecorder(() => "http://127.0.0.1:9999");
    try {
      recorder.begin();
      await fetch("http://127.0.0.1:9999/api/engine/update-goals", {
        method: "POST",
        body: JSON.stringify({ goals: [] }),
      });
      await fetch("http://127.0.0.1:9999/api/chat/messages", {
        method: "POST",
        body: "{}",
      });
      await fetch("https://api.openai.com/v1/responses", {
        method: "POST",
        body: JSON.stringify({
          model: "gpt-6-luna",
          tools: [{ name: "b" }, { name: "a" }, { type: "web" }],
        }),
      });
      await fetch("https://mcp.tavily.com/mcp/?tavilyApiKey=secret", {
        method: "POST",
        body: JSON.stringify({ method: "tools/call" }),
      });
      const turn = recorder.end();
      expect(turn).toEqual({
        engineCalls: [
          {
            body: { goals: [] },
            method: "POST",
            path: "/api/engine/update-goals",
            status: 201,
          },
        ],
        models: ["gpt-6-luna"],
        searchCalls: 1,
        toolsOffered: ["a", "b"],
      });
      expect(JSON.stringify(turn)).not.toContain("secret");
      expect(realFetch).toHaveBeenCalledTimes(4);
      recorder.begin();
      expect(recorder.end().engineCalls).toEqual([]);
    } finally {
      recorder.uninstall();
    }
    expect(globalThis.fetch).toBe(realFetch);
  });

  it("reports a transport failure with its real cause and no credentials", async () => {
    const failure = new TypeError("fetch failed", {
      cause: Object.assign(new Error("connect ETIMEDOUT"), {
        code: "UND_ERR_CONNECT_TIMEOUT",
      }),
    });
    vi.stubGlobal(
      "fetch",
      vi.fn(() => Promise.reject(failure)),
    );
    const reportFailure = vi.fn();
    const recorder = installFetchRecorder(
      () => "http://127.0.0.1:9999",
      reportFailure,
    );
    try {
      await expect(
        fetch("https://mcp.tavily.com/mcp/?tavilyApiKey=tvly-recorder-secret", {
          method: "POST",
        }),
      ).rejects.toBe(failure);
      const aborted = AbortSignal.abort();
      await expect(
        fetch("https://api.openai.com/v1/responses", { signal: aborted }),
      ).rejects.toBe(failure);
      // An expired AbortSignal.timeout() is aborted too, but it is a failure.
      const deadline = AbortSignal.timeout(1);
      await new Promise((resolve) => setTimeout(resolve, 20));
      expect(deadline.aborted).toBe(true);
      await expect(
        fetch("http://127.0.0.1:9999/api/chat/messages", {
          method: "POST",
          signal: deadline,
        }),
      ).rejects.toBe(failure);
      await expect(
        fetch("http://127.0.0.1:9999/api/engine/update-goals"),
      ).rejects.toBe(failure);
    } finally {
      recorder.uninstall();
    }

    // The cancelled request was the caller's choice, so only three are reported.
    expect(reportFailure.mock.calls).toEqual([
      [
        "POST https://mcp.tavily.com/mcp/",
        {
          cause: {
            code: "UND_ERR_CONNECT_TIMEOUT",
            message: "connect ETIMEDOUT",
            name: "Error",
          },
          message: "fetch failed",
          name: "TypeError",
        },
      ],
      [
        "POST http://127.0.0.1:9999/api/chat/messages",
        expect.objectContaining({ name: "TypeError" }),
      ],
      [
        "GET http://127.0.0.1:9999/api/engine/update-goals",
        expect.objectContaining({ name: "TypeError" }),
      ],
    ]);
    expect(JSON.stringify(reportFailure.mock.calls)).not.toContain(
      "tvly-recorder-secret",
    );
  });

  it("explains the trace export failure the SDK logs as `object`", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(() =>
        Promise.reject(
          new TypeError("fetch failed", {
            cause: Object.assign(new Error("getaddrinfo ENOTFOUND"), {
              code: "ENOTFOUND",
            }),
          }),
        ),
      ),
    );
    const sdkErrors = vi.spyOn(console, "error").mockImplementation(() => {});
    const reportFailure = vi.fn();
    const recorder = installFetchRecorder(
      () => "http://127.0.0.1:9999",
      reportFailure,
    );
    let sdkLog: unknown[][] = [];
    try {
      const exporter = new OpenAITracingExporter({
        apiKey: "sk-trace-export-secret",
        maxRetries: 1,
      });
      await exporter.export([
        {
          toJSON: (): Record<string, string> => ({
            id: "trace_1",
            object: "trace",
          }),
        },
      ] as unknown as Parameters<OpenAITracingExporter["export"]>[0]);
      sdkLog = [...sdkErrors.mock.calls];
    } finally {
      recorder.uninstall();
      sdkErrors.mockRestore();
    }

    expect(sdkLog).toContainEqual([
      "[non-fatal] Tracing: request failed:",
      "object",
    ]);
    expect(reportFailure).toHaveBeenCalledWith(
      "POST https://api.openai.com/v1/traces/ingest",
      {
        cause: {
          code: "ENOTFOUND",
          message: "getaddrinfo ENOTFOUND",
          name: "Error",
        },
        message: "fetch failed",
        name: "TypeError",
      },
    );
    expect(JSON.stringify(reportFailure.mock.calls)).not.toContain(
      "sk-trace-export-secret",
    );
  });

  it("redacts inline base64 data URLs in tool calls and engine bodies", () => {
    const dataUrl = `data:image/png;base64,${"A".repeat(40)}`;
    const urlSafeAndParams =
      "data:text/plain;charset=utf-8;base64,SGVsbG8td29ybGRfMTIz==";
    expect(
      redactDataUrls({
        nested: [{ image_url: dataUrl, keep: "ok" }],
        plain: `see ${dataUrl}`,
        param: urlSafeAndParams,
      }),
    ).toEqual({
      nested: [
        { image_url: "[data-url:image/png; 40 chars redacted]", keep: "ok" },
      ],
      plain: "see [data-url:image/png; 40 chars redacted]",
      param: "[data-url:text/plain;charset=utf-8; 22 chars redacted]",
    });

    const stream = summarizeStream(
      parseUiStream(
        [
          `data: {"type":"tool-input-available","toolCallId":"t1","toolName":"analyze_screenshot","input":{"image_url":"${dataUrl}"}}`,
          `data: {"type":"tool-output-available","toolCallId":"t1","output":{"raw":"${dataUrl}"}}`,
        ].join("\n\n"),
      ),
    );
    expect(stream.toolCalls).toEqual([
      {
        args: { image_url: "[data-url:image/png; 40 chars redacted]" },
        callId: "t1",
        output: { raw: "[data-url:image/png; 40 chars redacted]" },
        tool: "analyze_screenshot",
      },
    ]);
  });
});

function scenarioResult(overrides: Partial<ScenarioResult>): ScenarioResult {
  return {
    axes: {},
    checks: [],
    durationMs: 1,
    error: null,
    golden_set: "replay-v1",
    id: "x",
    known_gap: null,
    rubric: [],
    skipReason: null,
    status: "passed",
    title: "X",
    turns: [],
    ...overrides,
  };
}

function run(id: string, scenarios: ScenarioResult[]): RunResult {
  return buildRunResult({
    finishedAt: new Date("2026-12-04T00:01:00Z"),
    git: { commit: "abc", dirty: false },
    judge: { model: "gpt-6-luna", prompt_version: "1" },
    runId: id,
    scenarios,
    startedAt: new Date("2026-12-04T00:00:00Z"),
  });
}

describe("eval reporting", () => {
  const scenarios = [
    scenarioResult({ id: "a", status: "passed", axes: { grounding: 1 } }),
    scenarioResult({ id: "b", status: "failed", axes: { grounding: 0.5 } }),
    scenarioResult({
      id: "c",
      status: "skipped",
      skipReason: "requires web search",
    }),
    scenarioResult({
      id: "gap",
      status: "failed",
      axes: { grounding: 0 },
      known_gap: { issue: 624, reason: "no memory" },
      checks: [
        {
          description: "searched",
          detail: "saw 0",
          passed: false,
          turn: 0,
          type: "tool_called",
        },
      ],
    }),
  ];

  it("keeps known gaps out of the pass rate and axis scores", () => {
    const result = run("2026-12-04T00-00-00-000Z", scenarios);
    expect(result.totals).toEqual({
      errored: 0,
      failed: 1,
      pass_rate: 0.5,
      passed: 1,
      skipped: 1,
      total: 3,
    });
    expect(result.known_gaps).toMatchObject({ total: 1, failed: 1, passed: 0 });
    expect(result.axes).toEqual({ grounding: 0.75 });
    expect(result.known_gap_axes).toEqual({ grounding: 0 });
  });

  it("diffs status changes, axis deltas and judge changes", () => {
    const previous = run("2026-12-03T00-00-00-000Z", [
      scenarioResult({ id: "a", status: "failed", axes: { grounding: 0.5 } }),
      scenarioResult({ id: "old", status: "passed" }),
    ]);
    const current = run("2026-12-04T00-00-00-000Z", scenarios);
    const diff = diffRuns(previous, {
      ...current,
      judge: { model: "other", prompt_version: "1" },
    });
    expect(diff.judgeChanged).toBe(true);
    expect(diff.statusChanges).toEqual([
      { id: "a", previous: "failed", current: "passed" },
      { id: "b", previous: "absent", current: "failed" },
      { id: "c", previous: "absent", current: "skipped" },
      { id: "gap", previous: "absent", current: "failed" },
      { id: "old", previous: "passed", current: "absent" },
    ]);
    expect(diff.axisDeltas).toEqual([
      { axis: "grounding", current: 0.75, delta: 0.25, previous: 0.5 },
    ]);
    // Known-gap scores are compared too, apart from the counted axes.
    expect(diff.knownGapAxisDeltas).toEqual([
      { axis: "grounding", current: 0, delta: null, previous: null },
    ]);
    expect(
      diffRuns(current, { ...current, known_gap_axes: { grounding: 0.5 } })
        .knownGapAxisDeltas,
    ).toEqual([{ axis: "grounding", current: 0.5, delta: 0.5, previous: 0 }]);
  });

  it("renders a summary with known gaps, reasons and the diff", () => {
    const current = run("2026-12-04T00-00-00-000Z", scenarios);
    const summary = renderSummary(
      current,
      diffRuns(run("2026-12-03", []), current),
    );
    expect(summary).toContain("Pass rate: **50%**");
    expect(summary).toContain("| `gap` | ❌ fail | grounding 0% | #624 |");
    expect(summary).toContain("Known-gap axis scores:");
    expect(summary).toContain("check `tool_called` (turn 1) — searched: saw 0");
    expect(summary).toContain("skipped: requires web search");
    expect(summary).toContain("`a`: absent → passed");
    expect(summary).toContain("Known-gap axis scores (not counted):");
    expect(renderSummary(current, null)).toContain(
      "_No previous run to compare with._",
    );
  });

  function summaryWithLogs(logs: string[]): string {
    const turn = {
      athlete: "hi",
      date: "2026-12-04",
      durationMs: 1,
      engineCalls: [],
      logs,
      models: [],
      reply: "",
      searchCalls: 0,
      streamErrors: [],
      toolCalls: [],
      toolsOffered: [],
    };
    return renderSummary(
      run("2026-12-04", [
        scenarioResult({ id: "logged", status: "failed", turns: [turn] }),
      ]),
      null,
    );
  }

  it("renders turn logs as literal text, not Markdown", () => {
    const summary = summaryWithLogs([
      'warn: coach: Tavily setup failed {"statusText":"[click](https://x.example) <b>hi</b> a|b"}',
      "`tick` and ``double``",
      "multi\n  line",
    ]);

    expect(summary).toContain(
      '- turn 1 log: `warn: coach: Tavily setup failed {"statusText":"[click](https://x.example) <b>hi</b> a|b"}`',
    );
    expect(summary).toContain("- turn 1 log: ``` `tick` and ``double`` ```");
    expect(summary).toContain("- turn 1 log: `multi line`");
  });

  it("flattens a lone carriage return, which CommonMark also ends a line on", () => {
    // Under Node (not Bun), a JSON SyntaxError echoes the body, so an error page can
    // put a bare \r\r in a log. Left in, it ends the paragraph inside the code span
    // and GitHub renders the link that follows.
    const summary = summaryWithLogs([
      "warn: x\r\r[x](https://e.example) y",
      "cr \r lf\r\ncrlf",
    ]);

    expect(summary).toContain(
      "- turn 1 log: `warn: x [x](https://e.example) y`",
    );
    expect(summary).toContain("- turn 1 log: `cr lf crlf`");
    expect(summary).not.toContain("\r");
  });

  it("finds the newest earlier run with a readable results file", async () => {
    const dir = await mkdtemp(path.join(tmpdir(), "eval-runs-"));
    const write = async (id: string, body: string): Promise<void> => {
      await mkdir(path.join(dir, id));
      await writeFile(path.join(dir, id, "results.json"), body);
    };
    await write("2026-12-01", JSON.stringify(run("2026-12-01", [])));
    await write("2026-12-02", "{ truncated");
    await write("2026-12-05", JSON.stringify(run("2026-12-05", [])));
    await mkdir(path.join(dir, "2026-12-03"));
    expect((await findPreviousRun(dir, "2026-12-04"))?.run_id).toBe(
      "2026-12-01",
    );
    expect(
      await findPreviousRun(path.join(dir, "missing"), "2026-12-04"),
    ).toBeNull();
  });
});
