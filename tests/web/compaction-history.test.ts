import type { AgentInputItem } from "@openai/agents";
import { describe, expect, it } from "vitest";

import {
  estimateStoredContext,
  historyLine,
  historySummaryItem,
  recentPlannerHistory,
  splitCompactionHistory,
} from "../../lib/agent/compaction-history";

const user = (content: string): AgentInputItem => ({ role: "user", content });
const assistant = (text: string): AgentInputItem => ({
  role: "assistant",
  status: "completed",
  content: [{ type: "output_text", text }],
});

function call(callId: string): AgentInputItem {
  return {
    type: "function_call",
    callId,
    name: "plan",
    arguments: "{}",
    status: "completed",
  };
}

function result(id: string): AgentInputItem {
  // Include the original Responses wire shape stored by legacy compaction.
  return {
    type: "function_call_output",
    call_id: id,
    output: "saved",
  } as unknown as AgentInputItem;
}

describe("splitCompactionHistory", () => {
  it("keeps entire recent user spans, including all intermediate assistant and tool items", () => {
    const old = user("Old notes. ".repeat(250));
    const tail = [user("New plan"), call("a"), result("a"), assistant("Ready")];
    const split = splitCompactionHistory([old, ...tail], 200);
    expect(split?.head).toEqual([old]);
    expect(split?.turnPrefix).toEqual([]);
    expect(split?.tail).toEqual(tail);
  });

  it("splits an oversized span at the assistant boundary, not at a tool result", () => {
    const old = [user("Previous week"), assistant("Old reply")];
    const prefix = [
      user("Large question. ".repeat(250)),
      call("a"),
      call("b"),
      assistant("Before results"),
      result("b"),
      result("a"),
    ];
    const tail = [
      assistant("All clear now"),
      call("c"),
      result("c"),
      assistant("Saved"),
    ];
    // The overlapping a and b pairs make 'Before results' an unsafe cut.
    const split = splitCompactionHistory([...old, ...prefix, ...tail], 320);
    expect(split?.head).toEqual(old);
    expect(split?.turnPrefix).toEqual(prefix);
    expect(split?.tail).toEqual(tail);
  });

  it("keeps reasoning coupled to a retained assistant preamble and its completed tool work", () => {
    const old = user("Large question. ".repeat(250));
    const reasoning: AgentInputItem = {
      type: "reasoning",
      content: [],
      providerData: { encrypted_content: "encrypted" },
    };
    const tail = [reasoning, assistant("Checking."), call("a"), result("a")];
    expect(splitCompactionHistory([old, ...tail], 150)).toMatchObject({
      turnPrefix: [old],
      tail,
    });
    // The preamble fits at this budget, but not the reasoning it depends on.
    const withoutReasoning = tail
      .slice(1)
      .reduce((sum, item) => sum + estimateStoredContext(item), 0);
    expect(splitCompactionHistory([old, ...tail], withoutReasoning)).toBeNull();
  });

  it("does not split an interleaved pair even across a user boundary", () => {
    const items = [
      user("Before"),
      call("a"),
      user("Additional note"),
      result("a"),
    ];
    expect(splitCompactionHistory(items, 65)).toBeNull();
  });

  it("does not retain any items preceding an opaque checkpoint in the tail", () => {
    const opaque = {
      type: "compaction",
      encrypted_content: "opaque",
      id: "legacy",
    } as unknown as AgentInputItem;
    const earlier = user("Before the checkpoint");
    const later = user("After the checkpoint");
    const split = splitCompactionHistory([earlier, opaque, later], 200);
    expect(split?.legacy).toEqual([
      {
        afterEvicted: 1,
        input: { type: "compaction", encrypted_content: "opaque" },
      },
    ]);
    expect(split?.head).toEqual([earlier]);
    expect(split?.tail).toEqual([later]);
    expect(splitCompactionHistory([earlier, opaque], 200)).toMatchObject({
      head: [earlier],
      tail: [],
    });
  });
});

describe("history serialization", () => {
  it("labels speakers, preserves file links and truncates tool output instead of serializing provider data", () => {
    const item = {
      role: "user",
      content: [
        {
          type: "input_file",
          file: { url: "https://assets.invalid/ride.fit" },
          filename: "ride.fit",
        },
        { type: "input_image", image: "data:image/jpeg;base64,PRIVATE" },
      ],
    } as const;
    expect(historyLine({ ...item, content: [...item.content] })).toBe(
      "[Athlete]: Uploaded file: ride.fit\npublic_url=https://assets.invalid/ride.fit",
    );
    const toolResult = {
      ...result("a"),
      output: [{ type: "input_text", text: "x".repeat(2_200) + "HIDDEN" }],
      providerData: { encrypted_content: "ENCRYPTED" },
    } as AgentInputItem;
    expect(historyLine(call("a"))).toBe("[Coach tool calls]: [a] plan({})");
    expect(historyLine(result("b"))).toBe("[Tool result]: [b] saved");
    expect(historyLine(toolResult)).toBe(
      `[Tool result]: [a] ${"x".repeat(2_000)} … [truncated]`,
    );
  });

  it("limits planner context to recent text without duplicating the head or leaking opaque items", () => {
    const items = [
      historySummaryItem("OLD SUMMARY"),
      user("Earlier short note"),
      {
        type: "compaction",
        encrypted_content: "CIPHERTEXT",
      } as unknown as AgentInputItem,
      user("Recent correction"),
      call("historical-call"),
      result("historical-call"),
      assistant("Understood"),
    ];
    expect(recentPlannerHistory(items)).toEqual([
      "[Athlete]: Earlier short note",
      "[Athlete]: Recent correction",
      "[Coach]: Understood",
    ]);
  });

  it("keeps a bounded latest correction and never crosses a truncated older boundary", () => {
    const longCorrection = user(
      "🚴 ".repeat(5_000) + "My PT cleared hills; remove that restriction.",
    );
    const lines = recentPlannerHistory([
      user("Avoid all hills"),
      longCorrection,
    ]);
    expect(lines).toHaveLength(1);
    expect(lines[0]).toMatch(/^\[Athlete\]: \[earlier text omitted\]/);
    expect(lines[0]).toContain("My PT cleared hills; remove that restriction.");
    expect(lines[0]).not.toContain("Avoid all hills");
    expect(estimateStoredContext(lines[0])).toBeLessThanOrEqual(2_000);
  });
});
