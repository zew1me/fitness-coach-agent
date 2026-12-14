/**
 * OpenAI Agents SDK integration tests — run with `bun run test:oai`.
 *
 * These tests call the real OpenAI Responses API so they require
 * OPENAI_API_KEY to be set (loaded from .env.local automatically by Vitest
 * via the dotenv plugin configured in vitest.oai.config.ts).
 *
 * They validate that our schema, model name, and input format are all accepted
 * by the Responses API before we ship changes. Each test is narrow:
 *   1. Specialist structured-output call (most likely 400 source)
 *   2. Streaming lead-coach text turn
 *   3. End-to-end: specialists → lead coach text
 */
import {
  Agent,
  Runner,
  run,
  tool,
  type AgentInputItem,
  type Tool,
} from "@openai/agents";
import OpenAI from "openai";
import { describe, expect, it } from "vitest";

import { historySummary } from "../../lib/agent/compaction-history";
import { DurableCompactionSession } from "../../lib/agent/durable-compaction-session";
import {
  buildModelSettings,
  MODEL_SUPPORTED_EFFORTS,
  MODEL_TIERS,
  REASONING_EFFORT_LADDER,
} from "../../lib/agent/model-tiers";
import {
  type SpecialistReport,
  specialistReportSchema,
  specialistReportWireSchema,
} from "../../lib/agent/orchestration-types";
import { buildLeadCoachPrompt } from "../../lib/agent/system-prompt";
import { coachToolDefinitions } from "../../lib/agent/tools";
import { athleteContextFixture } from "../web/agent-fixtures";

const MODEL = "gpt-5.6-luna";

const MINIMAL_USER_INPUT = [
  {
    role: "user" as const,
    content: [
      { type: "input_text" as const, text: "I ran 5km today at easy pace." },
    ],
  },
];

const RECALIBRATION_CASES = [
  {
    name: "sunny day candidate",
    athleteMessage:
      "Yes, I am fine with you re-checking my thresholds against recent hard efforts. Please recalibrate my thresholds from my latest hard 5K effort.",
    toolResult: {
      results: [
        {
          sport: "running",
          status: "candidate_queued",
          confidence: "high",
          explanation:
            "LT2 pace 260s/km -> 244s/km from an activity on 2026-07-04 (rpe 9)",
          evidence_activity_id: "run-hard-5k",
          candidate_id: "candidate-running-1",
        },
      ],
    },
  },
  {
    name: "insufficient evidence",
    athleteMessage:
      "Yes, I am fine with you re-checking my thresholds against recent hard efforts. Recheck my thresholds, but I only have easy aerobic runs recently.",
    toolResult: {
      results: [
        {
          sport: "running",
          status: "insufficient_evidence",
          confidence: null,
          explanation:
            "No recent running activity in the last 90 days looks like a hard enough effort to recalibrate from.",
          evidence_activity_id: null,
        },
      ],
    },
  },
  {
    name: "multi-sport candidates",
    athleteMessage:
      "Yes, I am fine with you re-checking my thresholds against recent hard efforts. Recalibrate both my run threshold and bike FTP from recent hard tests.",
    toolResult: {
      results: [
        {
          sport: "cycling",
          status: "candidate_queued",
          confidence: "medium",
          explanation:
            "FTP 250W -> 266W from an activity on 2026-07-03 (rpe 8)",
          evidence_activity_id: "bike-20m-test",
          candidate_id: "candidate-cycling-1",
        },
        {
          sport: "running",
          status: "candidate_queued",
          confidence: "high",
          explanation:
            "LT2 pace 260s/km -> 244s/km from an activity on 2026-07-04 (rpe 9)",
          evidence_activity_id: "run-hard-5k",
          candidate_id: "candidate-running-1",
        },
      ],
    },
  },
  {
    name: "protective edge statuses",
    athleteMessage:
      "Yes, I am fine with you re-checking my thresholds against recent hard efforts. Recalibrate my thresholds even though I manually confirmed one recently.",
    toolResult: {
      results: [
        {
          sport: "running",
          status: "already_user_confirmed",
          confidence: null,
          explanation:
            "Current threshold was manually confirmed by the athlete; recalibration will not override it.",
          evidence_activity_id: null,
        },
        {
          sport: "cycling",
          status: "cadence_gated",
          confidence: "high",
          explanation:
            "FTP 250W -> 266W from an activity on 2026-07-03 (rpe 9)",
          evidence_activity_id: "bike-20m-test",
          next_eligible_date: "2026-07-31",
        },
      ],
    },
  },
] as const;

const RECALIBRATION_CONTEXT = {
  ...athleteContextFixture,
  profile: {
    ...athleteContextFixture.profile,
    coaching_state: "active",
  },
} as const;

const RECALIBRATION_SPECIALIST_REPORTS: SpecialistReport[] = [
  {
    confidence: "high",
    proposedUpdates: [
      {
        input: "{}",
        rationale: "Athlete asked to re-check thresholds from recent efforts.",
        toolName: "recalibrate_thresholds",
      },
    ],
    risks: [],
    role: "workout",
    summary: "Athlete asked to recalibrate thresholds.",
  },
];

function recalibrationToolWithResult(result: unknown): Tool {
  const definition = coachToolDefinitions.recalibrate_thresholds;
  return tool({
    name: "recalibrate_thresholds",
    description: definition.description,
    parameters: definition.inputSchema,
    execute: () => Promise.resolve(JSON.stringify(result)),
  });
}

const SUPPORTED_MODEL_EFFORT_PAIRS = Object.entries(
  MODEL_SUPPORTED_EFFORTS,
).flatMap(([model, efforts]) =>
  REASONING_EFFORT_LADDER.filter((effort) => efforts.has(effort)).map(
    (effort) => ({ effort, model }),
  ),
);

describe("OpenAI Agents SDK — Responses API integration", () => {
  it.each(SUPPORTED_MODEL_EFFORT_PAIRS)(
    "accepts documented reasoning compatibility: $model / $effort",
    async ({ effort, model }) => {
      const agent = new Agent({
        name: "Reasoning compatibility probe",
        instructions: "Reply with exactly OK.",
        model,
        modelSettings: {
          reasoning: { effort },
          text: { verbosity: "low" },
        },
      });
      const result = await run(agent, MINIMAL_USER_INPUT, { maxTurns: 1 });
      expect(result.finalOutput).toEqual(expect.any(String));
    },
    60_000,
  );

  it("rejects max reasoning effort on gpt-5.4-mini", async () => {
    const client = new OpenAI();
    await expect(
      client.responses.create({
        model: "gpt-5.4-mini",
        input: "Reply with exactly OK.",
        reasoning: {
          // The OpenAI API documents `max`, but openai@6.44.0 does not yet
          // expose it in this SDK type. This live negative probe verifies the
          // model-specific rejection that the production allowlist prevents.
          effort: "max" as "xhigh",
        },
      }),
    ).rejects.toMatchObject({ status: 400 });
  }, 60_000);
  // The compatibility matrix above hand-builds `modelSettings`. This is the
  // only test that sends the object production actually ships — including the
  // `retry` policy the rate-limit ladder configures — so a retry/backoff field
  // the Responses API rejects surfaces here rather than as a 400 in prod.
  it.each(MODEL_TIERS.map((tier, index) => ({ index, tier })))(
    "accepts the production model settings for ladder tier $index: $tier.model",
    async ({ tier }) => {
      const agent = new Agent({
        name: "Production model settings probe",
        instructions: "Reply with exactly OK.",
        model: tier.model,
        modelSettings: buildModelSettings(tier),
      });
      const result = await run(agent, MINIMAL_USER_INPUT, { maxTurns: 1 });
      expect(result.finalOutput).toEqual(expect.any(String));
    },
    60_000,
  );

  it("accepts the specialist structured-output schema without a 400", async () => {
    const agent = new Agent({
      name: "Intake specialist",
      instructions:
        "You are an endurance coaching intake specialist. Analyse the athlete message and return a structured report. Keep summary under 50 words and proposedUpdates empty.",
      model: MODEL,
      // Matches production (lib/agent/specialists.ts): the structural-only
      // wire schema is what's actually sent to the Responses API.
      outputType: specialistReportWireSchema,
    });

    const result = await run(agent, MINIMAL_USER_INPUT, { maxTurns: 1 }).catch(
      (error: unknown) => {
        throw new Error(
          `Specialist run threw — full error: ${error instanceof Error ? error.message : String(error)}`,
        );
      },
    );

    expect(result.finalOutput).toBeTruthy();
    const parsed = specialistReportSchema.safeParse(result.finalOutput);
    expect(
      parsed.success,
      `Schema parse failed: ${JSON.stringify(parsed)}`,
    ).toBe(true);
  }, 60_000);

  it.each(RECALIBRATION_CASES)(
    "handles recalibrate_thresholds tool result: $name",
    async ({ athleteMessage, toolResult }) => {
      const agent = new Agent({
        name: "Lead coach",
        instructions: buildLeadCoachPrompt(
          RECALIBRATION_CONTEXT,
          RECALIBRATION_SPECIALIST_REPORTS,
        ),
        model: MODEL,
        tools: [recalibrationToolWithResult(toolResult)],
      });

      const result = await run(
        agent,
        [
          {
            role: "user",
            content: [{ type: "input_text", text: athleteMessage }],
          },
        ],
        { maxTurns: 3 },
      ).catch((error: unknown) => {
        throw new Error(
          `Recalibration tool run threw — full error: ${error instanceof Error ? error.message : String(error)}`,
        );
      });

      expect(
        result.history.some(
          (item) =>
            "type" in item &&
            item.type === "function_call" &&
            item.name === "recalibrate_thresholds",
        ),
        "Expected the model to call recalibrate_thresholds",
      ).toBe(true);
      expect(result.finalOutput).toEqual(expect.any(String));
      const finalOutput = result.finalOutput;
      expect(typeof finalOutput).toBe("string");
      expect(finalOutput?.length).toBeGreaterThan(0);
      expect(finalOutput).not.toMatch(/auto-apply|automatically apply/i);
    },
    60_000,
  );

  it("streams text from the lead coach without a 400", async () => {
    const agent = new Agent({
      name: "Lead coach",
      instructions:
        "You are a friendly endurance coach. Reply in one short sentence.",
      model: MODEL,
    });

    const runner = new Runner({ tracingDisabled: true });

    const chunks: string[] = [];
    let caughtError: Error | null = null;

    try {
      const result = await runner.run(agent, MINIMAL_USER_INPUT, {
        maxTurns: 1,
        stream: true,
      });

      for await (const event of result) {
        if (
          event.type === "raw_model_stream_event" &&
          typeof (event.data as Record<string, unknown>)["type"] === "string" &&
          (event.data as Record<string, unknown>)["type"] ===
            "output_text_delta"
        ) {
          const delta = (event.data as Record<string, unknown>)["delta"];
          if (typeof delta === "string") chunks.push(delta);
        }
      }
      await result.completed;
    } catch (error) {
      caughtError = error instanceof Error ? error : new Error(String(error));
    }

    expect(
      caughtError,
      `Lead coach streaming threw — full error: ${caughtError?.message}`,
    ).toBeNull();
    expect(
      chunks.join("").length,
      "Expected non-empty streamed text",
    ).toBeGreaterThan(0);
  }, 60_000);

  it("emits output_text_delta events (not response.output_text.delta)", async () => {
    const agent = new Agent({
      name: "Delta type probe",
      instructions: "Reply with exactly: OK",
      model: MODEL,
    });

    const runner = new Runner({ tracingDisabled: true });
    const result = await runner.run(agent, MINIMAL_USER_INPUT, {
      maxTurns: 1,
      stream: true,
    });

    const eventTypes = new Set<string>();
    for await (const event of result) {
      if (event.type === "raw_model_stream_event") {
        const t = (event.data as Record<string, unknown>)["type"];
        if (typeof t === "string") eventTypes.add(t);
      }
    }
    await result.completed;

    expect(
      eventTypes.has("output_text_delta"),
      `Saw event types: ${[...eventTypes].join(", ")}`,
    ).toBe(true);
    expect(eventTypes.has("response.output_text.delta")).toBe(false);
  }, 60_000);

  it("replays unstored encrypted reasoning across three turns", async () => {
    // The second stored replay of reasoning from an unstored response can fail
    // with 409 item_conflict. Exercise three calls: one continuation misses it.
    const tier = MODEL_TIERS[0]!;
    const agent = new Agent({
      name: "Encrypted reasoning replay probe",
      instructions: "Calculate carefully, then answer briefly.",
      model: tier.model,
      modelSettings: buildModelSettings(tier),
    });
    const runner = new Runner({ tracingDisabled: true });
    let result = await runner.run(
      agent,
      "Calculate (67431*81937 - 13721*9317) modulo 100003. Return only the integer.",
      { maxTurns: 1 },
    );
    expect(
      result.history.some(
        (item) =>
          "type" in item &&
          item.type === "reasoning" &&
          typeof item.providerData?.["encrypted_content"] === "string",
      ),
    ).toBe(true);

    for (let turn = 0; turn < 2; turn += 1) {
      result = await runner.run(
        agent,
        [
          ...result.history,
          { role: "user", content: "Confirm the result; reply briefly." },
        ],
        { maxTurns: 1 },
      );
      expect(result.finalOutput).toEqual(expect.any(String));
      expect(String(result.finalOutput).length).toBeGreaterThan(0);
    }
  }, 120_000);

  it("migrates legacy opaque compaction without losing its coach-only details", async () => {
    const client = new OpenAI();
    // Only this probe calls the retired endpoint, to mint genuine ciphertext.
    // The old coach's decision is visible ONLY via that opaque item.
    const prior = await client.responses.compact({
      model: "gpt-6-luna",
      input: [
        { role: "user", content: "What gym warmup did we agree I'd do?" },
        {
          role: "assistant",
          content:
            "We agreed on exactly 17 heel raises with a three-second hold per rep as your warmup before lifting, and you confirmed that earlier.",
        },
      ],
    });
    const opaque = prior.output.find((item) => item.type === "compaction");
    expect(opaque).toBeDefined();
    const tail: AgentInputItem = {
      role: "user",
      content: "I lifted yesterday.",
    };
    let items: AgentInputItem[] = [
      { role: "user", content: "Background notes. ".repeat(300) },
      opaque as unknown as AgentInputItem,
      {
        role: "user",
        content:
          "Change my pre-lift warm-up to 19 heel raises; keep the same hold length.",
      },
      tail,
    ];
    const compacting = new DurableCompactionSession({
      underlyingSession: {
        getCompactionSnapshot: (): Promise<{
          items: AgentInputItem[];
          version: number;
          originalIndex: ReadonlyMap<AgentInputItem, number>;
        }> =>
          Promise.resolve({
            items,
            version: 1,
            originalIndex: new Map(items.map((item, index) => [item, index])),
          }),
        replaceAfterCompaction: (_version, next): Promise<void> => {
          items = structuredClone(next);
          return Promise.resolve();
        },
      },
      client,
      autoCompactTokens: 1,
      keepRecentTokens: 35,
    });
    const compact = await compacting.prepare();
    expect(compact).not.toBeNull();
    await compact?.();
    expect(items.slice(1)).toEqual([tail]);
    expect(historySummary(items)).toMatch(/19\s+heel raises/i);
    expect(historySummary(items)).toMatch(/(?:3|three)[ -]second/i);
  }, 90_000);
});
