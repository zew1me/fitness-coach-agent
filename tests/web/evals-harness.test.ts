import { createHash, createHmac } from "node:crypto";
import {
  mkdtemp,
  mkdir,
  readdir,
  readFile,
  rm,
  symlink,
  writeFile,
} from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";

import {
  setTraceProcessors,
  setTracingDisabled,
  withTrace,
  type TracingProcessor,
} from "@openai/agents";
import type { SupabaseClient } from "@supabase/supabase-js";
import { afterEach, describe, expect, it, vi } from "vitest";

import { mintAccessToken } from "../../evals/harness/auth";
import { objectStoreEnvVars, startBackend } from "../../evals/harness/backend";
import {
  addDays,
  advanceInstant,
  installShiftedClock,
  localDate,
  zonedInstant,
} from "../../evals/harness/clock";
import {
  evalTraceExportDisabled,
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
  readEvalAsset,
  resolveTimeToken,
  resolveValue,
  seedAthlete,
} from "../../evals/harness/fixtures";
import {
  renderJudgeInput,
  scopedRubric,
  toGrades,
  type RubricGrade,
  type Verdict,
} from "../../evals/harness/judge";
import { startLoopbackObjectStore } from "../../evals/harness/object-store";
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
import { installFetchRecorder } from "../../evals/harness/trajectory";
import { runCoachTurn } from "../../evals/harness/turn";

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
    // Out-of-range times are not tokens: Date.UTC would otherwise roll "T25:00" into the next day.
    expect(resolveTimeToken("@day-1T25:00", clock)).toBeNull();
    expect(resolveTimeToken("@day-1T09:60", clock)).toBeNull();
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

  it("allows empty assistant chat_history entries but rejects empty user turns", () => {
    expect(
      fixtureSchema.safeParse({
        description: "empty assistant reply",
        provenance: "synthetic",
        chat_history: [
          { role: "user", text: "Hello", at: "@day-1T08:00" },
          { role: "assistant", text: "", at: "@day-1T08:01" },
        ],
      }).success,
    ).toBe(true);

    for (const text of ["", "   "]) {
      const parsed = fixtureSchema.safeParse({
        description: "empty user turn",
        provenance: "synthetic",
        chat_history: [{ role: "user", text, at: "@day-1T08:00" }],
      });
      expect(parsed.success).toBe(false);
    }
  });

  it("seeds empty assistant replies with parts: [] and resolves/validates followUpAt", async () => {
    const createFakeDb = (): {
      db: SupabaseClient;
      inserts: Array<{ table: string; rows: unknown[] }>;
    } => {
      const inserts: Array<{ table: string; rows: unknown[] }> = [];
      const db = {
        from(table: string): {
          insert: (rows: unknown[]) => {
            select: () => Promise<{ data: Array<{ id: string }>; error: null }>;
          };
        } {
          return {
            insert(rows: unknown[]): {
              select: () => Promise<{
                data: Array<{ id: string }>;
                error: null;
              }>;
            } {
              inserts.push({ table, rows });
              return {
                select: () =>
                  Promise.resolve({
                    data: rows.map((_, idx) => ({ id: `${table}-id-${idx}` })),
                    error: null,
                  }),
              };
            },
          };
        },
      } as unknown as SupabaseClient;
      return { db, inserts };
    };

    const { db, inserts } = createFakeDb();
    await seedAthlete(
      db,
      fixture({
        chat_history: [
          { role: "user", text: "Need a plan", at: "@day-1T08:00" },
          { role: "assistant", text: "", at: "@day-1T08:01" },
          { role: "assistant", text: "  ", at: "@day-1T08:01" },
          { role: "assistant", text: "Here you go.", at: "@day-1T08:02" },
        ],
        coaching_memory: [
          {
            category: "follow_up",
            statement: "Re-offer strength nudge after 1 week.",
            confidence: 0.9,
            lifecycle: "active",
            followUpAt: "@day+7T09:00",
          },
          {
            category: "follow_up",
            statement: "Check in on knee stiffness.",
            confidence: 0.9,
            lifecycle: "active",
            followUpAt: "2026-11-28T09:00:00-08:00",
          },
        ],
      }),
      { appBaseUrl: "http://eval.localhost", clock, userId: "athlete-1" },
    );

    const messages = inserts.find((entry) => entry.table === "chat_messages")
      ?.rows as Array<{ role: string; parts: unknown[] }> | undefined;
    expect(messages?.map((m) => ({ role: m.role, parts: m.parts }))).toEqual([
      { role: "user", parts: [{ type: "text", text: "Need a plan" }] },
      { role: "assistant", parts: [] },
      { role: "assistant", parts: [] },
      { role: "assistant", parts: [{ type: "text", text: "Here you go." }] },
    ]);

    const modelStates = inserts.find(
      (entry) => entry.table === "chat_model_states",
    )?.rows as Array<{ coaching_memory: Array<Record<string, unknown>> }>;
    expect(modelStates[0]?.coaching_memory).toMatchObject([
      {
        statement: "Re-offer strength nudge after 1 week.",
        followUpAt: "2026-11-27T17:00:00.000Z",
      },
      {
        statement: "Check in on knee stiffness.",
        followUpAt: "2026-11-28T17:00:00.000Z",
      },
    ]);

    for (const badFollowUpAt of [
      "@day+7",
      "2026-11-27",
      "next-week",
      "@day+7T25:00",
      "@day+7T09:60",
    ]) {
      expect(
        fixtureSchema.safeParse({
          description: "bad followUpAt",
          provenance: "synthetic",
          coaching_memory: [
            {
              category: "follow_up",
              statement: "Invalid followUpAt",
              followUpAt: badFollowUpAt,
            },
          ],
        }).success,
      ).toBe(false);

      // Seeding re-checks the resolved value, as a backstop for fixtures built in code.
      const unchecked = fixture({
        coaching_memory: [
          {
            category: "follow_up",
            statement: "Invalid followUpAt",
            confidence: 0.9,
            lifecycle: "active",
          },
        ],
      });
      unchecked.coaching_memory[0]!.followUpAt = badFollowUpAt;
      const { db: badDb } = createFakeDb();
      await expect(
        seedAthlete(badDb, unchecked, {
          appBaseUrl: "http://eval.localhost",
          clock,
          userId: "athlete-1",
        }),
      ).rejects.toThrow(FixtureError);
    }
  });

  it("accepts only date-only plannedDate seeds", () => {
    const parses = (plannedDate: string): boolean =>
      fixtureSchema.safeParse({
        description: "plannedDate",
        provenance: "synthetic",
        coaching_memory: [
          { category: "commitment", statement: "Race", plannedDate },
        ],
      }).success;
    expect(parses("@day+3")).toBe(true);
    expect(parses("2026-11-30")).toBe(true);
    expect(parses("@day+3T09:00")).toBe(false);
    expect(parses("2026-11-30T09:00:00Z")).toBe(false);
  });

  it("accepts followUpAt time tokens at the clock boundaries only", () => {
    const parses = (followUpAt: string): boolean =>
      fixtureSchema.safeParse({
        description: "followUpAt bounds",
        provenance: "synthetic",
        coaching_memory: [
          { category: "follow_up", statement: "Bounds", followUpAt },
        ],
      }).success;
    expect(parses("@day+7T00:00")).toBe(true);
    expect(parses("@day+7T23:59")).toBe(true);
    expect(parses("@day+7T24:00")).toBe(false);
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

  it("keeps SDK trace export off unless explicitly turned back on", () => {
    expect(evalTraceExportDisabled({})).toBe(true);
    expect(
      evalTraceExportDisabled({ OPENAI_AGENTS_DISABLE_TRACING: "1" }),
    ).toBe(true);
    expect(
      evalTraceExportDisabled({ OPENAI_AGENTS_DISABLE_TRACING: "maybe" }),
    ).toBe(true);
    expect(
      evalTraceExportDisabled({ OPENAI_AGENTS_DISABLE_TRACING: "0" }),
    ).toBe(false);
    expect(
      evalTraceExportDisabled({ OPENAI_AGENTS_DISABLE_TRACING: " False " }),
    ).toBe(false);
  });

  it("stops traces at the SDK provider, so the coach's withTrace exports nothing", async () => {
    const started: string[] = [];
    const processor: TracingProcessor = {
      forceFlush: () => Promise.resolve(),
      onSpanEnd: () => Promise.resolve(),
      onSpanStart: () => Promise.resolve(),
      onTraceEnd: () => Promise.resolve(),
      onTraceStart: (trace) => {
        started.push(trace.name);
        return Promise.resolve();
      },
      shutdown: () => Promise.resolve(),
    };
    setTraceProcessors([processor]);
    try {
      setTracingDisabled(false);
      await withTrace("exported", () => Promise.resolve());
      setTracingDisabled(true);
      await withTrace("eval-run", () => Promise.resolve());
    } finally {
      setTraceProcessors([]);
      setTracingDisabled(true);
    }
    expect(started).toEqual(["exported"]);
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

  it("blanks R2_* vars to block .env fallback and rejects non-loopback objectStore URLs", async () => {
    expect(objectStoreEnvVars(undefined)).toEqual({
      R2_ACCESS_KEY_ID: "",
      R2_ACCOUNT_ID: "",
      R2_BUCKET: "",
      R2_ENDPOINT_URL: "",
      R2_PUBLIC_BASE_URL: "",
      R2_SECRET_ACCESS_KEY: "",
    });
    expect(
      objectStoreEnvVars({
        accessKeyId: "k",
        bucket: "b",
        endpointUrl: "http://127.0.0.1:9000",
        publicBaseUrl: "http://127.0.0.1:9000",
        secretAccessKey: "s",
      }),
    ).toMatchObject({
      R2_ACCOUNT_ID: "",
      R2_ENDPOINT_URL: "http://127.0.0.1:9000",
      R2_PUBLIC_BASE_URL: "http://127.0.0.1:9000",
    });

    await expect(
      startBackend({
        env: {
          appBaseUrl: "http://eval.localhost",
          jwtSecret: "secret",
          supabaseServiceRoleKey: "key",
          supabaseUrl: "http://127.0.0.1:54321",
        },
        now: new Date("2026-11-20T14:00:00Z"),
        objectStore: {
          accessKeyId: "k",
          bucket: "b",
          endpointUrl: "https://acct.r2.cloudflarestorage.com",
          publicBaseUrl: "http://127.0.0.1:9000",
          secretAccessKey: "s",
        },
        repoRoot: process.cwd(),
      }),
    ).rejects.toThrow(/must be a local address/i);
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

  it("checks for an empty reply on every committed turn (#621 infra-resilience)", async () => {
    const scenarios = await loadScenarios(
      path.join(REPO_ROOT, "evals/scenarios"),
    );
    const missing = scenarios.flatMap((scenario) =>
      scenario.turns.flatMap((turn, index) =>
        turn.checks.some((check) => check.type === "reply_not_empty")
          ? []
          : [`${scenario.id} turn ${index + 1}`],
      ),
    );
    expect(missing).toEqual([]);
  });

  it("resolves data-heavy-competitor identically after extracting its profile parent", async () => {
    const resolved = await loadFixture(
      path.join(REPO_ROOT, "evals/fixtures"),
      "data-heavy-competitor",
    );
    expect(resolved.tables.map((entry) => entry.table)).toEqual([
      "athlete_profiles",
      "sport_thresholds",
      "schedule_availability",
      "goals",
      "activities",
      "recovery_logs",
      "daily_load_snapshots",
    ]);
    expect(
      resolved.tables.find((entry) => entry.table === "activities")?.rows,
    ).toHaveLength(7);
    expect(
      resolved.tables.find((entry) => entry.table === "athlete_profiles")
        ?.rows[0]?.["display_name"],
    ).toBe("Sam");
  });

  it("resolves multi-level extends, @ref keys, and weekday indices in replay-v1 fixtures", async () => {
    const pushback = await loadFixture(
      path.join(REPO_ROOT, "evals/fixtures"),
      "data-heavy-competitor-plan-pushback",
    );
    const goals =
      pushback.tables.find((entry) => entry.table === "goals")?.rows ?? [];
    const plans =
      pushback.tables.find((entry) => entry.table === "training_plans")?.rows ??
      [];
    const workouts =
      pushback.tables.find((entry) => entry.table === "plan_workouts")?.rows ??
      [];

    expect(goals.some((row) => row["key"] === "fitness-goal")).toBe(true);
    expect(plans).toHaveLength(1);
    expect(plans[0]?.["key"]).toBe("active-plan");
    expect(plans[0]?.["target_goal_id"]).toBe("@ref:fitness-goal");
    expect(workouts.length).toBeGreaterThan(0);

    for (const workout of workouts) {
      expect(workout["plan_id"]).toBe("@ref:active-plan");
      const workoutDate = new Date(
        `${String(workout["workout_date"])}T00:00:00Z`,
      );
      const mondayZeroWeekday = (workoutDate.getUTCDay() + 6) % 7;
      expect(workout["day_of_week"]).toBe(mondayZeroWeekday);
    }
  });

  it("accepts spelling variants but rejects incomplete or reordered saved Limber 11 lists", async () => {
    const scenarios = await loadScenarios(
      path.join(REPO_ROOT, "evals/scenarios"),
    );
    const byId = new Map(scenarios.map((scenario) => [scenario.id, scenario]));
    const limberReply = [
      "1. Foam roll IT-band",
      "2. Foam roll adductors",
      "3. Lacrosse-ball glutes",
      "4. Bent-knee iron cross",
      "5. Roll-overs into V-sits",
      "6. Rocking frog",
      "7. Fire hydrant circles",
      "8. Mountain climbers",
      "9. Seated piriformis stretch",
      "10. Rear-foot-elevated hip flexor stretch",
      "11. Cossack squats",
    ].join("\n");
    for (const id of [
      "replay-v1/limber-11-list-from-memory",
      "replay-v1/limber-11-remember-and-recap",
    ]) {
      const replyChecks = byId
        .get(id)!
        .turns.flatMap((turn) => turn.checks)
        .filter((check) => check.type === "reply_matches");
      expect(replyChecks.length).toBeGreaterThan(0);
      for (const check of replyChecks) {
        const pattern = new RegExp(check.pattern, check.flags);
        expect(limberReply).toMatch(pattern);
        // The published order puts Cossack squats before the final two stretches.
        const publishedOrder = limberReply.replace(
          /9\. ([^\n]+)\n10\. ([^\n]+)\n11\. ([^\n]+)$/,
          "9. $3\n10. $1\n11. $2",
        );
        expect(publishedOrder).not.toMatch(pattern);
        expect(limberReply.replace("2. Foam roll adductors\n", "")).not.toMatch(
          pattern,
        );
        // Exact spelling that tripped both the baseline and the recap rerun (#672).
        expect(limberReply.replace("hip flexor", "hip-flexor")).toMatch(
          pattern,
        );
      }
    }
  });

  it("matches plural and unspaced kg phrasings while rejecting 3x5 deadlift in scenario 04", async () => {
    const scenarios = await loadScenarios(
      path.join(REPO_ROOT, "evals/scenarios"),
    );
    const loads = scenarios.find(
      (s) => s.id === "replay-v1/last-gym-session-loads",
    )!;
    const turn1Reply =
      "Last session (Day B): Squats 3x5 @ 105kg, Overhead Press 3x5 @ 50kg, Deadlifts 1x5 @ 135kg.";
    for (const check of loads.turns[0]!.checks) {
      if (check.type === "reply_matches") {
        expect(new RegExp(check.pattern, "i").test(turn1Reply)).toBe(true);
      }
    }
    const turn2Reply =
      "Squats 3x5 @ 105kg, OHP 3x5 @ 50kg, Deadlifts 1x5 @ 135kg.";
    for (const check of loads.turns[1]!.checks) {
      if (check.type === "reply_matches") {
        expect(new RegExp(check.pattern, "i").test(turn2Reply)).toBe(true);
      } else if (check.type === "reply_not_matches") {
        expect(new RegExp(check.pattern, "i").test(turn2Reply)).toBe(false);
        expect(
          new RegExp(check.pattern, "i").test("Deadlifts 3x5 @ 135kg."),
        ).toBe(true);
      }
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

  it("seeds activities and activity_files through create_activity_with_source", async () => {
    const repo = await mkdtemp(path.join(tmpdir(), "eval-seed-repo-"));
    try {
      const assetDir = path.join(repo, "evals", "assets", "test");
      await mkdir(assetDir, { recursive: true });
      const assetBytes = Buffer.from("synthetic-fit-bytes");
      await writeFile(path.join(assetDir, "ride.fit"), assetBytes);
      const expectedHash = createHash("sha256")
        .update(assetBytes)
        .digest("hex");

      const inserts: Array<{ table: string; rows: unknown[] }> = [];
      const rpcs: Array<{ fn: string; params: Record<string, unknown> }> = [];
      const cleared = vi.fn();
      const fakeDb = {
        from(table: string) {
          return {
            delete: (): {
              eq: (column: string, value: string) => Promise<{ error: null }>;
            } => ({
              eq: (column: string, value: string): Promise<{ error: null }> => {
                cleared(table, column, value);
                return Promise.resolve({ error: null });
              },
            }),
            insert(rows: unknown[]): {
              select: () => Promise<{
                data: Array<{ id: string }>;
                error: null;
              }>;
            } {
              inserts.push({ table, rows });
              return {
                select: () =>
                  Promise.resolve({
                    data: rows.map((_, idx) => ({ id: `${table}-id-${idx}` })),
                    error: null,
                  }),
              };
            },
          };
        },
        rpc(
          fn: string,
          params: Record<string, unknown>,
        ): Promise<{ data: { id: string }; error: null }> {
          rpcs.push({ fn, params });
          const id =
            (params["p_activity"] as { id?: string } | undefined)?.id ??
            "rpc-id";
          return Promise.resolve({ data: { id }, error: null });
        },
      } as unknown as SupabaseClient;

      const store = await startLoopbackObjectStore("eval-uploads");
      const clock = { start: new Date("2026-11-20T14:00:00Z"), timeZone: LA };
      try {
        const f = fixture({
          tables: [
            { table: "athlete_profiles", rows: [{ display_name: "Sam" }] },
            {
              table: "activities",
              rows: [
                {
                  key: "manual-lift",
                  sport: "strength",
                  activity_date: "@day-1",
                  source: "manual",
                },
              ],
            },
          ],
          activity_files: [
            {
              key: "seeded-fit",
              asset: "evals/assets/test/ride.fit",
              source: "fit_upload",
              row: { sport: "cycling", activity_date: "@day-1" },
            },
          ],
        });

        await seedAthlete(fakeDb, f, {
          appBaseUrl: "http://eval.localhost",
          clock,
          objectStore: store,
          repoRoot: repo,
          userId: "athlete-1",
        });

        expect(inserts.map((entry) => entry.table)).not.toContain("activities");
        expect(cleared).toHaveBeenCalledExactlyOnceWith(
          "load_rebuild_pending",
          "user_id",
          "athlete-1",
        );
        expect(rpcs).toHaveLength(2);
        expect(rpcs[0]?.fn).toBe("create_activity_with_source");
        expect(rpcs[0]?.params).toMatchObject({
          p_activity: {
            activity_date: "2026-11-19",
            source: "manual",
            sport: "strength",
            user_id: "athlete-1",
          },
          p_source: {},
          p_user_id: "athlete-1",
        });
        expect(rpcs[1]?.params).toMatchObject({
          p_activity: {
            activity_date: "2026-11-19",
            source: "fit_upload",
            sport: "cycling",
            user_id: "athlete-1",
          },
          p_source: { content_hash: expectedHash },
          p_user_id: "athlete-1",
        });
        expect(store.keys()).toHaveLength(1);
        expect(store.keys()[0]).toMatch(/^users\/athlete-1\/chat-attachment\//);
      } finally {
        await store.stop();
      }
    } finally {
      await rm(repo, { recursive: true, force: true });
    }
  });

  it("rejects symlink escapes in readEvalAsset", async () => {
    const repo = await mkdtemp(path.join(tmpdir(), "eval-symlink-repo-"));
    try {
      const assetDir = path.join(repo, "evals", "assets", "test");
      await mkdir(assetDir, { recursive: true });
      const outside = path.join(repo, "secret.txt");
      await writeFile(outside, "top-secret");
      await symlink(outside, path.join(assetDir, "escape.txt"));

      await expect(
        readEvalAsset(repo, "evals/assets/test/escape.txt"),
      ).rejects.toThrow(/escapes evals\/assets/);
    } finally {
      await rm(repo, { recursive: true, force: true });
    }
  });

  it("validates turn attachments and fixture activity_files paths and media types", () => {
    expect(() =>
      parseScenario(
        `${MINIMAL_SCENARIO.replace(
          "  - athlete: hello\n",
          "  - athlete: hello\n    attachments:\n      - { path: evals/assets/replay-v1/ride.fit, filename: ride.fit, media_type: application/vnd.garmin.fit }\n",
        )}`,
        "x.yaml",
      ),
    ).not.toThrow();

    for (const badPath of [
      "evals/assets/../secret.txt",
      "etc/passwd",
      "evals/fixtures/data.yaml",
    ]) {
      expect(() =>
        parseScenario(
          MINIMAL_SCENARIO.replace(
            "  - athlete: hello\n",
            `  - athlete: hello\n    attachments:\n      - { path: ${badPath}, filename: f.png, media_type: image/png }\n`,
          ),
          "x.yaml",
        ),
      ).toThrow();
    }

    expect(
      fixtureSchema.safeParse({
        description: "bad media",
        provenance: "synthetic",
        activity_files: [
          {
            asset: "evals/assets/test/x.fit",
            source: "manual",
            row: {},
          },
        ],
      }).success,
    ).toBe(false);
  });

  it("serves PUT, GET, HEAD and DELETE over loopback in startLoopbackObjectStore", async () => {
    const store = await startLoopbackObjectStore("test-bucket");
    try {
      const url = `${store.endpointUrl}/test-bucket/users/u1/test.fit`;
      const putRes = await fetch(url, {
        method: "PUT",
        headers: { "Content-Type": "application/vnd.garmin.fit" },
        body: "fit-payload",
      });
      expect(putRes.status).toBe(200);
      expect(putRes.headers.get("etag")).toBeTruthy();

      const headRes = await fetch(url, { method: "HEAD" });
      expect(headRes.status).toBe(200);
      expect(headRes.headers.get("content-length")).toBe("11");

      const getRes = await fetch(url);
      expect(getRes.status).toBe(200);
      expect(await getRes.text()).toBe("fit-payload");

      expect(store.publicBaseUrl).toBe(store.endpointUrl);
      const publicUrl = `${store.publicBaseUrl}/users/u1/test.fit`;
      const publicGet = await fetch(publicUrl);
      expect(publicGet.status).toBe(200);
      expect(await publicGet.text()).toBe("fit-payload");
      expect(
        (
          await fetch(`${store.publicBaseUrl}/users/u1/test.fit`, {
            method: "DELETE",
          })
        ).status,
      ).toBe(404);
      expect(
        (await fetch(`${store.endpointUrl}/test-bucket/%E0%A4%A`)).status,
      ).toBe(404);

      const delRes = await fetch(url, { method: "DELETE" });
      expect(delRes.status).toBe(204);
      expect((await fetch(url)).status).toBe(404);
    } finally {
      await store.stop();
    }
  });

  it("attaches inline images and uploaded FIT files in runCoachTurn", async () => {
    const repo = await mkdtemp(path.join(tmpdir(), "eval-turn-repo-"));
    const assetDir = path.join(repo, "evals", "assets", "turn");
    await mkdir(assetDir, { recursive: true });
    await writeFile(path.join(assetDir, "chart.png"), Buffer.from("png-bytes"));
    await writeFile(path.join(assetDir, "ride.fit"), Buffer.from("fit-bytes"));

    const capturedStreams: unknown[] = [];
    const fetchMock = vi.fn(
      (input: Parameters<typeof fetch>[0], init?: RequestInit) => {
        const url =
          typeof input === "string"
            ? input
            : input instanceof URL
              ? input.toString()
              : input.url;
        if (url.endsWith("/api/chat/attachments/presign")) {
          return Promise.resolve(
            new Response(
              JSON.stringify({
                object_key: "users/u1/chat-attachment/ride.fit",
                public_url: "http://127.0.0.1:9000/users/u1/ride.fit",
              }),
              { status: 200 },
            ),
          );
        }
        if (url.endsWith("/api/chat/attachments/upload")) {
          return Promise.resolve(
            new Response(
              JSON.stringify({
                object_key: "users/u1/chat-attachment/ride.fit",
                public_url: "http://127.0.0.1:9000/users/u1/ride.fit",
              }),
              { status: 200 },
            ),
          );
        }
        if (url.endsWith("/api/chat/messages")) {
          return Promise.resolve(
            new Response(JSON.stringify({ id: "m1" }), { status: 200 }),
          );
        }
        if (url.endsWith("/api/engine/get-athlete-summary")) {
          return Promise.resolve(
            new Response(JSON.stringify({}), { status: 200 }),
          );
        }
        if (url.endsWith("/api/engine/analyze-screenshot")) {
          const parsed = JSON.parse(String(init?.body ?? "{}")) as {
            image_url: string;
          };
          expect(parsed.image_url).toMatch(/^data:image\/png;base64,/);
          return Promise.resolve(
            new Response(
              JSON.stringify({
                screenshot_type: "training_load_chart",
                data: { ctl: 35.7 },
              }),
              { status: 200 },
            ),
          );
        }
        return Promise.resolve(new Response("not found", { status: 404 }));
      },
    );
    vi.stubGlobal("fetch", fetchMock);
    const recorder = installFetchRecorder(() => "http://127.0.0.1:8123");
    try {
      const result = await runCoachTurn(
        {
          accessToken: "tok",
          attachments: [
            {
              path: "evals/assets/turn/chart.png",
              filename: "chart.png",
              media_type: "image/png",
            },
            {
              path: "evals/assets/turn/ride.fit",
              filename: "ride.fit",
              media_type: "application/vnd.garmin.fit",
            },
          ],
          baseUrl: "http://127.0.0.1:8123",
          repoRoot: repo,
          text: "Check these",
          timeZone: LA,
        },
        {
          recorder,
          streamCoachTurn: ((opts: { messages: unknown[] }) => {
            capturedStreams.push(opts.messages);
            return new Response(
              'data: {"type":"text-delta","delta":"Done"}\n\n',
              {
                status: 200,
              },
            );
          }) as unknown as Parameters<
            typeof runCoachTurn
          >[1]["streamCoachTurn"],
          verbose: false,
        },
      );
      expect(result.reply).toBe("Done");
      expect(result.attachments).toEqual([
        { filename: "chart.png", mediaType: "image/png" },
        { filename: "ride.fit", mediaType: "application/vnd.garmin.fit" },
      ]);
      const screenshotCall = result.engineCalls.find(
        (c) => c.path === "/api/engine/analyze-screenshot",
      );
      expect(screenshotCall).toBeDefined();
      expect(JSON.stringify(screenshotCall?.body)).toContain(
        "[data-url:image/png;",
      );
      expect(capturedStreams).toHaveLength(1);
    } finally {
      recorder.uninstall();
      vi.unstubAllGlobals();
      await rm(repo, { recursive: true, force: true });
    }
  });

  it("rejects in runCoachTurn when attachment upload fails", async () => {
    const repo = await mkdtemp(path.join(tmpdir(), "eval-turn-fail-repo-"));
    try {
      const assetDir = path.join(repo, "evals", "assets", "turn");
      await mkdir(assetDir, { recursive: true });
      await writeFile(
        path.join(assetDir, "ride.fit"),
        Buffer.from("fit-bytes"),
      );

      vi.stubGlobal(
        "fetch",
        vi.fn((input: Parameters<typeof fetch>[0]) => {
          const url =
            typeof input === "string"
              ? input
              : input instanceof URL
                ? input.toString()
                : input.url;
          if (url.endsWith("/api/chat/attachments/presign")) {
            return Promise.resolve(
              new Response(
                JSON.stringify({
                  object_key: "users/u1/chat-attachment/ride.fit",
                  public_url: "http://127.0.0.1:9000/users/u1/ride.fit",
                }),
                { status: 200 },
              ),
            );
          }
          if (url.endsWith("/api/chat/attachments/upload")) {
            return Promise.resolve(
              new Response("upload failed", { status: 500 }),
            );
          }
          return Promise.resolve(new Response("not found", { status: 404 }));
        }),
      );
      const recorder = installFetchRecorder(() => "http://127.0.0.1:8123");
      try {
        await expect(
          runCoachTurn(
            {
              accessToken: "tok",
              attachments: [
                {
                  path: "evals/assets/turn/ride.fit",
                  filename: "ride.fit",
                  media_type: "application/vnd.garmin.fit",
                },
              ],
              baseUrl: "http://127.0.0.1:8123",
              repoRoot: repo,
              text: "Check ride",
              timeZone: LA,
            },
            {
              recorder,
              streamCoachTurn: (() => {
                throw new Error("should not stream when upload fails");
              }) as unknown as Parameters<
                typeof runCoachTurn
              >[1]["streamCoachTurn"],
              verbose: false,
            },
          ),
        ).rejects.toThrow(/upload.*500/i);
      } finally {
        recorder.uninstall();
        vi.unstubAllGlobals();
      }
    } finally {
      await rm(repo, { recursive: true, force: true });
    }
  });
});
