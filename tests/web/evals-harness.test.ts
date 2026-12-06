import { createHmac } from "node:crypto";
import { mkdtemp, mkdir, readdir, readFile, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";

import { afterEach, describe, expect, it, vi } from "vitest";

import { mintAccessToken } from "../../evals/harness/auth";
import { startBackend } from "../../evals/harness/backend";
import {
  addDays,
  advanceInstant,
  installShiftedClock,
  localDate,
  zonedInstant,
} from "../../evals/harness/clock";
import {
  isLoopbackUrl,
  parseAllowedEnv,
  requireLoopback,
  UnsafeTargetError,
} from "../../evals/harness/env";
import {
  FixtureError,
  loadFixture,
  mergeFixtures,
  prepareRow,
  resolveTimeToken,
  resolveValue,
} from "../../evals/harness/fixtures";
import {
  renderJudgeInput,
  scopedRubric,
  toGrades,
  type RubricGrade,
  type Verdict,
} from "../../evals/harness/judge";
import {
  activeMemoryStatements,
  axisScores,
  missingCapability,
  scenarioStatus,
} from "../../evals/harness/run";
import {
  filterScenarios,
  loadScenarios,
  parseScenario,
} from "../../evals/harness/scenarios";
import { fixtureSchema, type Fixture } from "../../evals/harness/schema";

const REPO_ROOT = path.resolve(import.meta.dirname, "../..");
const LA = "America/Los_Angeles";

function fixture(overrides: Partial<Fixture> = {}): Fixture {
  return fixtureSchema.parse({
    description: "test",
    provenance: "synthetic",
    ...overrides,
  });
}

const MINIMAL_SCENARIO = `
id: test/minimal
title: Minimal
golden_set: test
persona: { archetype: tester }
axes: [grounding]
fixture: base
clock: { start: "2026-11-20T06:00:00-08:00", timezone: ${LA} }
turns:
  - athlete: hello
    rubric:
      - { id: one, axis: grounding, criterion: Says hello }
`;

describe("eval clock", () => {
  it("formats local dates in the scenario time zone", () => {
    // 06:00 UTC on the 21st is still the 20th in Los Angeles.
    expect(localDate(new Date("2026-11-21T06:00:00Z"), LA)).toBe("2026-11-20");
    expect(localDate(new Date("2026-11-21T06:00:00Z"), "UTC")).toBe(
      "2026-11-21",
    );
  });

  it("converts local wall time to UTC across a DST change", () => {
    expect(zonedInstant("2026-11-20", "07:30", LA).toISOString()).toBe(
      "2026-11-20T15:30:00.000Z",
    );
    expect(zonedInstant("2026-07-20", "07:30", LA).toISOString()).toBe(
      "2026-07-20T14:30:00.000Z",
    );
  });

  it("adds calendar days and clock advances", () => {
    expect(addDays("2026-02-27", 2)).toBe("2026-03-01");
    expect(addDays("2026-01-01", -1)).toBe("2025-12-31");
    expect(
      advanceInstant(new Date("2026-11-20T06:00:00Z"), {
        days: 3,
        hours: 1,
        minutes: 30,
      }).toISOString(),
    ).toBe("2026-11-23T07:30:00.000Z");
  });

  it("shifts new Date() and Date.now() but leaves explicit dates alone", () => {
    const clock = installShiftedClock();
    try {
      clock.set(new Date("2020-01-02T03:04:05Z"));
      expect(
        Math.abs(Date.now() - Date.parse("2020-01-02T03:04:05Z")),
      ).toBeLessThan(1_000);
      expect(new Date().getUTCFullYear()).toBe(2020);
      expect(new Date("2026-11-20T00:00:00Z").toISOString()).toBe(
        "2026-11-20T00:00:00.000Z",
      );
      expect(new Date(0).getTime()).toBe(0);
    } finally {
      clock.restore();
    }
    expect(new Date().getUTCFullYear()).toBeGreaterThan(2020);
  });
});

describe("eval fixtures", () => {
  const clock = { start: new Date("2026-11-20T14:00:00Z"), timeZone: LA };

  it("resolves day and time tokens relative to the scenario start", () => {
    expect(resolveTimeToken("@today", clock)).toBe("2026-11-20");
    expect(resolveTimeToken("@day-3", clock)).toBe("2026-11-17");
    expect(resolveTimeToken("@day+2", clock)).toBe("2026-11-22");
    expect(resolveTimeToken("@day-1T06:15", clock)).toBe(
      "2026-11-19T14:15:00.000Z",
    );
    expect(resolveTimeToken("@todayT07:41", clock)).toBe(
      "2026-11-20T15:41:00.000Z",
    );
    expect(resolveTimeToken("today", clock)).toBeNull();
    expect(resolveTimeToken("@day-x", clock)).toBeNull();
  });

  it("resolves nested tokens and row references", () => {
    const refs = new Map([["plan", "plan-uuid"]]);
    expect(
      resolveValue(
        {
          plan_id: "@ref:plan",
          dates: ["@day-1", "plain"],
          nested: { at: "@today" },
        },
        clock,
        refs,
      ),
    ).toEqual({
      plan_id: "plan-uuid",
      dates: ["2026-11-19", "plain"],
      nested: { at: "2026-11-20" },
    });
    expect(() => resolveValue("@ref:missing", clock, refs)).toThrow(
      FixtureError,
    );
  });

  it("injects the user id and strips the row key", () => {
    const refs = new Map<string, string>();
    expect(
      prepareRow(
        { key: "goal", title: "x", workout_date: "@today" },
        "user-1",
        clock,
        refs,
      ),
    ).toEqual({
      key: "goal",
      row: { title: "x", workout_date: "2026-11-20", user_id: "user-1" },
    });
    // A fixture cannot seed rows for another athlete.
    expect(
      prepareRow({ user_id: "someone-else" }, "user-1", clock, refs).row,
    ).toEqual({
      user_id: "user-1",
    });
  });

  it("merges an extending fixture onto its parent", () => {
    const parent = fixture({
      tables: [
        {
          table: "athlete_profiles",
          rows: [{ display_name: "Sam", weight_kg: 78 }],
        },
        { table: "goals", rows: [{ title: "a" }] },
      ],
      chat_history: [{ role: "user", text: "hi", at: "@today" }],
      model_state_items: [{ type: "parent" }],
    });
    const child = fixture({
      tables: [
        { table: "athlete_profiles", rows: [{ weight_kg: 80 }] },
        { table: "activities", rows: [{ sport: "cycling" }] },
      ],
      chat_history: [{ role: "assistant", text: "hello", at: "@today" }],
    });
    const merged = mergeFixtures(parent, child);
    expect(merged.tables).toEqual([
      {
        table: "athlete_profiles",
        rows: [{ display_name: "Sam", weight_kg: 80 }],
      },
      { table: "goals", rows: [{ title: "a" }] },
      { table: "activities", rows: [{ sport: "cycling" }] },
    ]);
    expect(merged.chat_history.map((entry) => entry.text)).toEqual([
      "hi",
      "hello",
    ]);
    expect(merged.model_state_items).toEqual([{ type: "parent" }]);
  });

  it("loads fixtures through extends and rejects cycles", async () => {
    const dir = await mkdtemp(path.join(tmpdir(), "eval-fixtures-"));
    await writeFile(
      path.join(dir, "base.yaml"),
      "description: base\nprovenance: synthetic\ntables:\n  - table: goals\n    rows: [{ title: base }]\n",
    );
    await writeFile(
      path.join(dir, "child.yaml"),
      "description: child\nprovenance: synthetic\nextends: base\n",
    );
    await writeFile(
      path.join(dir, "loop-a.yaml"),
      "description: a\nprovenance: synthetic\nextends: loop-b\n",
    );
    await writeFile(
      path.join(dir, "loop-b.yaml"),
      "description: b\nprovenance: synthetic\nextends: loop-a\n",
    );
    const loaded = await loadFixture(dir, "child");
    expect(loaded.tables).toEqual([
      { table: "goals", rows: [{ title: "base" }] },
    ]);
    await expect(loadFixture(dir, "loop-a")).rejects.toThrow(/extends itself/);
  });

  it("rejects tables outside the seedable allowlist", () => {
    expect(
      fixtureSchema.safeParse({
        description: "x",
        provenance: "synthetic",
        tables: [{ table: "oauth_grants", rows: [{}] }],
      }).success,
    ).toBe(false);
  });
});

describe("eval environment safety", () => {
  it("only treats loopback addresses as local", () => {
    expect(isLoopbackUrl("http://127.0.0.1:54321")).toBe(true);
    expect(isLoopbackUrl("http://localhost:54321")).toBe(true);
    expect(isLoopbackUrl("http://[::1]:54321")).toBe(true);
    expect(isLoopbackUrl("https://abc.supabase.co")).toBe(false);
    expect(isLoopbackUrl("http://127.0.0.1.example.com")).toBe(false);
    expect(isLoopbackUrl("not a url")).toBe(false);
    expect(() => requireLoopback("X", "https://abc.supabase.co")).toThrow(
      UnsafeTargetError,
    );
  });

  it("reads only allowlisted keys from an env file", () => {
    const env = parseAllowedEnv(
      [
        "# comment",
        "OPENAI_API_KEY='sk-test'",
        "export TAVILY_API_KEY=tv",
        "EVAL_JUDGE_MODEL=judge",
        "SUPABASE_URL=https://prod.supabase.co",
        "SENTRY_DSN=https://sentry",
        "R2_SECRET_ACCESS_KEY=secret",
        "OPENAI_ORG=org-1 # inline comment",
        'EVAL_NOTE="keeps # inside quotes"',
      ].join("\n"),
    );
    expect(env).toEqual({
      OPENAI_API_KEY: "sk-test",
      OPENAI_ORG: "org-1",
      TAVILY_API_KEY: "tv",
      EVAL_JUDGE_MODEL: "judge",
      EVAL_NOTE: "keeps # inside quotes",
    });
  });

  it("stops Bun from auto-loading .env files into an eval run", async () => {
    // Bun loads .env.local into process.env by default, and the main checkout's points
    // at a hosted project; only the allowlisted loader may read it.
    const pkg = JSON.parse(
      await readFile(path.join(process.cwd(), "package.json"), "utf8"),
    ) as { scripts: Record<string, string> };
    expect(pkg.scripts["eval"]).toMatch(/^bun --no-env-file /);
  });
});

describe("eval backend process", () => {
  it("rejects, rather than crashing, when the launcher cannot spawn", async () => {
    vi.stubEnv("PATH", "/nonexistent-eval-path");
    try {
      await expect(
        startBackend({
          env: {
            appBaseUrl: "http://eval.localhost",
            jwtSecret: "secret",
            supabaseServiceRoleKey: "key",
            supabaseUrl: "http://127.0.0.1:54321",
          },
          now: new Date("2026-11-20T14:00:00Z"),
          repoRoot: process.cwd(),
        }),
      ).rejects.toThrow(/could not start/);
    } finally {
      vi.unstubAllEnvs();
    }
  });
});

describe("eval access token", () => {
  it("mints an HS256 token the backend's claims check accepts", () => {
    const token = mintAccessToken({
      appBaseUrl: "http://eval.localhost",
      grantId: "grant-1",
      now: new Date("2026-11-20T14:00:00Z"),
      scopes: ["plans:read"],
      secret: "secret",
      userId: "user-1",
    });
    const [header, payload, signature] = token.split(".");
    expect(
      createHmac("sha256", "secret")
        .update(`${header}.${payload}`)
        .digest("base64url"),
    ).toBe(signature);
    const claims = JSON.parse(
      Buffer.from(payload ?? "", "base64url").toString(),
    ) as Record<string, unknown>;
    expect(claims).toMatchObject({
      sub: "user-1",
      aud: "http://eval.localhost/api/mcp",
      jti: "grant-1",
      scope: "plans:read",
    });
    // Backdated so a backend clock a few seconds behind still accepts it.
    expect(claims["iat"]).toBe(Date.parse("2026-11-20T14:00:00Z") / 1000 - 60);
  });
});

describe("eval scenarios", () => {
  it("parses a minimal scenario with defaults", () => {
    const scenario = parseScenario(MINIMAL_SCENARIO, "x.yaml");
    expect(scenario.status).toBe("draft");
    expect(scenario.persona.presentation).toBe("numbers");
    expect(scenario.turns[0]?.checks).toEqual([]);
  });

  it("rejects rubric items on undeclared axes and duplicate ids", () => {
    expect(() =>
      parseScenario(
        MINIMAL_SCENARIO.replace("axes: [grounding]", "axes: [safety]"),
        "x.yaml",
      ),
    ).toThrow(/does not declare/);
    expect(() =>
      parseScenario(
        `${MINIMAL_SCENARIO}rubric:\n  - { id: one, axis: grounding, criterion: again }\n`,
        "x.yaml",
      ),
    ).toThrow(/duplicate rubric id/);
  });

  it("filters by id prefix, golden set and tag", () => {
    const base = parseScenario(MINIMAL_SCENARIO, "x.yaml");
    const tagged = { ...base, id: "test/other", tags: ["off-topic" as const] };
    const scenarios = [base, tagged];
    expect(
      filterScenarios(scenarios, { goldenSets: [], ids: ["test"], tags: [] }),
    ).toHaveLength(2);
    expect(
      filterScenarios(scenarios, {
        goldenSets: [],
        ids: ["test/minimal"],
        tags: [],
      }),
    ).toEqual([base]);
    expect(
      filterScenarios(scenarios, {
        goldenSets: [],
        ids: [],
        tags: ["off-topic"],
      }),
    ).toEqual([tagged]);
    expect(
      filterScenarios(scenarios, { goldenSets: ["other"], ids: [], tags: [] }),
    ).toEqual([]);
  });

  it("keeps every committed scenario and fixture valid", async () => {
    const scenarios = await loadScenarios(
      path.join(REPO_ROOT, "evals/scenarios"),
    );
    expect(scenarios.length).toBeGreaterThan(0);
    for (const scenario of scenarios) {
      await expect(
        loadFixture(path.join(REPO_ROOT, "evals/fixtures"), scenario.fixture),
      ).resolves.toBeDefined();
      // The DB stamps nothing with real time, but seeded chat history must precede
      // the first turn, so a scenario may not start in the future.
      expect(Date.parse(scenario.clock.start)).toBeLessThanOrEqual(Date.now());
    }
    const fixtures = (
      await readdir(path.join(REPO_ROOT, "evals/fixtures"))
    ).filter((file) => file.endsWith(".yaml"));
    for (const file of fixtures) {
      await expect(
        loadFixture(
          path.join(REPO_ROOT, "evals/fixtures"),
          file.replace(/\.yaml$/, ""),
        ),
      ).resolves.toBeDefined();
    }
  });
});

describe("eval judge plumbing", () => {
  const scenario = parseScenario(
    `${MINIMAL_SCENARIO}rubric:\n  - { id: whole, axis: grounding, criterion: Overall, reference: The list }\n`,
    "x.yaml",
  );

  it("scopes turn and scenario rubric items", () => {
    expect(
      scopedRubric(scenario).map(({ item, turn }) => [item.id, turn]),
    ).toEqual([
      ["one", 0],
      ["whole", null],
    ]);
  });

  it("renders references and tool calls into the judge input", () => {
    const input = renderJudgeInput(
      scenario,
      [
        {
          athlete: "hello",
          date: "2026-11-20",
          reply: "",
          toolCalls: [
            {
              args: { q: "x" },
              callId: "1",
              output: "y".repeat(25_000),
              tool: "search",
            },
          ],
        },
      ],
      scopedRubric(scenario),
    );
    expect(input).toContain("reference: The list");
    expect(input).toContain('search({"q":"x"})');
    expect(input).toContain("[truncated]");
    expect(input).toContain("[empty reply]");
  });

  it("fails any rubric item the judge did not grade", () => {
    const grades = toGrades(scopedRubric(scenario), {
      grades: [{ id: "one", verdict: "partial", reason: "half" }],
    });
    expect(grades).toEqual([
      {
        axis: "grounding",
        id: "one",
        reason: "half",
        score: 0.5,
        turn: 0,
        verdict: "partial",
      },
      {
        axis: "grounding",
        id: "whole",
        reason: "the judge returned no grade for this item",
        score: 0,
        turn: null,
        verdict: "fail",
      },
    ]);
  });
});

describe("eval scenario outcome", () => {
  afterEach(() => {
    vi.unstubAllEnvs();
  });

  it("averages rubric scores per axis", () => {
    expect(
      axisScores([
        {
          axis: "grounding",
          id: "a",
          reason: "",
          score: 1,
          turn: 0,
          verdict: "pass",
        },
        {
          axis: "grounding",
          id: "b",
          reason: "",
          score: 0.5,
          turn: 0,
          verdict: "partial",
        },
        {
          axis: "safety",
          id: "c",
          reason: "",
          score: 0,
          turn: 0,
          verdict: "fail",
        },
      ]),
    ).toEqual({ grounding: 0.75, safety: 0 });
  });

  it("fails on any failed check or failed grade, but not on a partial", () => {
    const base = {
      axes: {},
      checks: [],
      durationMs: 0,
      error: null,
      golden_set: "s",
      id: "x",
      known_gap: null,
      rubric: [],
      skipReason: null,
      status: "passed" as const,
      title: "x",
      turns: [],
    };
    const grade = (verdict: Verdict): RubricGrade => ({
      axis: "grounding" as const,
      id: "g",
      reason: "",
      score: 0,
      turn: 0,
      verdict,
    });
    expect(scenarioStatus(base)).toBe("passed");
    expect(scenarioStatus({ ...base, rubric: [grade("partial")] })).toBe(
      "passed",
    );
    expect(scenarioStatus({ ...base, rubric: [grade("fail")] })).toBe("failed");
    expect(
      scenarioStatus({
        ...base,
        rubric: [grade("pass")],
        checks: [
          {
            description: null,
            detail: "",
            passed: false,
            turn: 0,
            type: "reply_not_empty",
          },
        ],
      }),
    ).toBe("failed");
    expect(scenarioStatus({ ...base, error: "boom" })).toBe("error");
    const turn = {
      athlete: "hi",
      date: "2026-11-20",
      durationMs: 0,
      engineCalls: [],
      logs: ["a warning"],
      models: [],
      reply: "ok",
      searchCalls: 0,
      streamErrors: [],
      toolCalls: [],
      toolsOffered: [],
    };
    // Logged warnings are informational; an error chunk in the stream fails the turn.
    expect(scenarioStatus({ ...base, turns: [turn] })).toBe("passed");
    expect(
      scenarioStatus({ ...base, turns: [{ ...turn, streamErrors: ["boom"] }] }),
    ).toBe("failed");
  });

  it("explains which capability a skipped scenario lacks", async () => {
    const dir = await mkdtemp(path.join(tmpdir(), "eval-private-"));
    expect(
      missingCapability(["tavily"], { env: {}, privateDataDir: dir }),
    ).toMatch(/TAVILY_API_KEY/);
    expect(
      missingCapability(["private_data"], { env: {}, privateDataDir: dir }),
    ).toMatch(/#612/);
    const storeDir = path.join(dir, "store");
    await mkdir(storeDir);
    const ready = {
      env: { EVAL_PRIVATE_PREFIX: "p", TAVILY_API_KEY: "k" },
      privateDataDir: storeDir,
    };
    // A directory the pull tool never finished (no marker) is not the store.
    expect(missingCapability(["private_data"], ready)).toMatch(
      /eval:private -- pull/,
    );
    await writeFile(path.join(storeDir, ".manifest.json"), "{}");
    expect(missingCapability(["private_data", "tavily"], ready)).toBeNull();
    expect(
      missingCapability(["private_data"], {
        ...ready,
        env: { TAVILY_API_KEY: "k" },
      }),
    ).toMatch(/EVAL_PRIVATE_PREFIX/);
  });

  it("reads only active coaching-memory statements", () => {
    expect(
      activeMemoryStatements([
        {
          coaching_memory: [
            { statement: "keep", lifecycle: "active" },
            { statement: "old", lifecycle: "superseded" },
            { statement: "implicit" },
            { nope: true },
          ],
        },
        { coaching_memory: null },
      ]),
    ).toEqual(["keep", "implicit"]);
  });
});
