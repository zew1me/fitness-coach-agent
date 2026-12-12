import { Agent, run, type AgentInputItem } from "@openai/agents";
import { describe, expect, it } from "vitest";

import {
  historySummary,
  recentPlannerHistory,
} from "../../lib/agent/compaction-history";
import { planSpecialistDelegation } from "../../lib/agent/delegation-planner";
import { DurableCompactionSession } from "../../lib/agent/durable-compaction-session";
import { buildModelSettings } from "../../lib/agent/model-tiers";

import { athleteContextFixture } from "./agent-fixtures";

const liveDescribe =
  process.env["RUN_OPENAI_INTEGRATION"] === "1" ? describe : describe.skip;

liveDescribe("real OpenAI durable-session continuity", () => {
  it("compacts old turns, reloads, and uses the evicted details for delegation and coaching", async () => {
    const tail: AgentInputItem = {
      role: "user",
      content: "I have intervals on the schedule tomorrow.",
    };
    let items: AgentInputItem[] = [
      {
        role: "user",
        content:
          "My right knee hurts after downhill running. It still hurts when I run downhill.",
      },
      {
        role: "assistant",
        status: "completed",
        content: [
          {
            type: "output_text",
            text: "We decided to substitute flat intervals for steep downhill running until we check the knee again.",
          },
        ],
      },
      {
        role: "user",
        content: "Old notes about an unrelated commute. ".repeat(120),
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
      autoCompactTokens: 500,
      keepRecentTokens: 150,
    });
    const compact = await compacting.prepare();
    expect(compact).not.toBeNull();
    await compact?.();
    expect(items.slice(1)).toEqual([tail]);
    expect(historySummary(items)).toMatch(/right knee/i);
    expect(await compacting.prepare()).toBeNull();

    const latest: AgentInputItem[] = [
      {
        role: "user",
        content: "Given what I told you, should I do tomorrow's intervals?",
      },
    ];
    const tier = {
      model: "gpt-5.6-luna",
      effort: "medium",
      verbosity: "low",
    } as const;
    const plan = await planSpecialistDelegation({
      historySummary: historySummary(items),
      recentHistory: recentPlannerHistory(items),
      latestUserTurn: latest,
      coachingMemory: [],
      athleteContext: athleteContextFixture,
      tier,
    });
    const recovery = plan.delegations.find((item) => item.role === "recovery");
    expect(recovery).toBeDefined();
    expect(JSON.stringify(recovery)).toMatch(/right knee|downhill running/i);

    const lead = new Agent({
      name: "Continuity verifier",
      model: tier.model,
      modelSettings: buildModelSettings(tier),
      instructions:
        "Answer the latest turn and explicitly name the relevant prior issue.",
    });
    const result = await run(lead, [...items, ...latest], { maxTurns: 1 });
    expect(String(result.finalOutput)).toMatch(/knee/i);
  }, 120_000);
});
