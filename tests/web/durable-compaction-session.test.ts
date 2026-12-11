import type { AgentInputItem } from "@openai/agents";
import type OpenAI from "openai";
import { describe, expect, it, vi, type Mock } from "vitest";

import {
  estimateStoredContext,
  historySummary,
} from "../../lib/agent/compaction-history";
import { DurableCompactionSession } from "../../lib/agent/durable-compaction-session";
import type { Logger } from "../../lib/logger";

const summary = {
  athleteGoalsAndIntent: "Train for a half marathon.",
  constraintsAndCorrections:
    "The athlete corrected: 'I use the Limber 11 before lifting.'",
  prescriptionsAndRationale: "",
  openCommitmentsAndFollowUps: "",
  keyNumbersAndDates: "",
  activeThread: "",
  splitTurnPrefix: "",
};
const use = { input_tokens: 160, output_tokens: 80, total_tokens: 240 };

function user(content: string, transcriptMessageId?: string): AgentInputItem {
  const item = { role: "user" as const, content, transcriptMessageId };
  return item;
}

type Parse = (
  body: OpenAI.Responses.ResponseCreateParams,
  options?: { signal: AbortSignal },
) => Promise<unknown>;
type Replace = (
  expectedVersion: number,
  next: AgentInputItem[],
  metadata: unknown,
  memories: unknown[],
) => Promise<void>;
type Harness = {
  store: {
    getCompactionSnapshot: Mock<
      () => Promise<{
        items: AgentInputItem[];
        version: number;
        originalIndex: ReadonlyMap<AgentInputItem, number>;
      }>
    >;
    replaceAfterCompaction: Mock<Replace>;
  };
  parse: Mock<Parse>;
  logger: Logger;
  session: DurableCompactionSession;
};

function setup(
  items: AgentInputItem[],
  options?: { threshold?: number; keep?: number; signal?: AbortSignal },
): Harness {
  const store = {
    getCompactionSnapshot: vi.fn(() =>
      Promise.resolve({
        items,
        version: 3,
        originalIndex: new Map(items.map((item, index) => [item, index])),
      }),
    ),
    replaceAfterCompaction: vi
      .fn<Replace>()
      .mockImplementation((_version, next) => {
        items = next;
        return Promise.resolve();
      }),
  };
  const parse = vi.fn<Parse>().mockResolvedValue({
    status: "completed",
    output_parsed: { summary, memory_ops: [] },
    usage: use,
  });
  const logger = {
    debug: vi.fn(),
    info: vi.fn(),
    warn: vi.fn(),
    error: vi.fn(),
  };
  const session = new DurableCompactionSession({
    underlyingSession: store,
    client: { responses: { parse } } as unknown as OpenAI,
    ...(options?.threshold === undefined
      ? {}
      : { autoCompactTokens: options.threshold }),
    ...(options?.keep === undefined ? {} : { keepRecentTokens: options.keep }),
    ...(options?.signal ? { signal: options.signal } : {}),
    logger,
  });
  return { store, parse, logger, session };
}

async function runCompaction(
  session: DurableCompactionSession,
  incoming?: AgentInputItem[],
): Promise<void> {
  const task = await session.prepare(incoming);
  expect(task).not.toBeNull();
  await task?.();
}

function newMemory(
  source: string,
  key = "routine:limber-11",
): { key: string; category: string; source_refs: string[]; statement: string } {
  return {
    key,
    category: "preference",
    source_refs: [source],
    statement: "Limber 11 is the athlete's warm-up before lifting.",
  };
}

describe("DurableCompactionSession", () => {
  it("breaks the 60k user-only floor, preserving the exact tail and writing only cited memory", async () => {
    const old = user(
      "I use the Limber 11 before lifting. " + "Old notes. ".repeat(17_000),
      "source-1",
    );
    const tail = user(
      "Tail-only text. " + "Recent notes. ".repeat(4_000),
      "source-2",
    );
    const original = [old, tail];
    const { store, parse, logger, session } = setup(original);
    parse.mockResolvedValueOnce({
      status: "completed",
      output_parsed: {
        summary,
        memory_ops: [
          newMemory("s1"),
          newMemory("s2", "tail-only"),
          newMemory("invented", "hallucinated"),
        ],
      },
      usage: use,
    });
    // A deduped legacy row can have had another item before the kept one.
    store.getCompactionSnapshot.mockResolvedValueOnce({
      items: original,
      version: 3,
      originalIndex: new Map([
        [old, 0],
        [tail, 2],
      ]),
    });
    const task = await session.prepare();
    expect(parse).not.toHaveBeenCalled();
    expect(task).not.toBeNull();
    await task?.();

    const [request] = parse.mock.calls[0]!;
    expect(request).toMatchObject({ model: "gpt-6-luna", store: false });
    const wire = JSON.stringify(request.input);
    expect(wire).toContain("[Athlete]: [source s1]");
    expect(wire).not.toContain("source-1");
    expect(wire).not.toContain("Tail-only text");
    const [version, next, metadata, memories] =
      store.replaceAfterCompaction.mock.calls[0]!;
    expect(version).toBe(3);
    expect(next[1]).toBe(tail);
    expect(historySummary(next)).toContain("Limber 11 before lifting");
    expect(estimateStoredContext(next)).toBeLessThan(30_000);
    expect(metadata).toMatchObject({
      format: "head_tail_v1",
      trigger: "post_turn",
      tokensBefore: estimateStoredContext(original),
      firstKeptItem: { previousIndex: 2, messageId: "source-2" },
      usage: use,
    });
    expect(memories).toEqual([
      expect.objectContaining({
        id: "compaction:routine:limber-11",
        sourceMessageIds: ["source-1"],
      }),
    ]);
    expect(logger.info).toHaveBeenCalledWith(
      "coach compaction complete",
      expect.objectContaining({ input_tokens: 160 }),
    );
    expect(await session.prepare([user("Follow-up")])).toBeNull();
    expect(parse).toHaveBeenCalledTimes(1);
  });

  it("uses the projected turn for triggering but never summarizes incoming messages", async () => {
    const old = user("Old commute. ".repeat(250));
    const keep = user("Still recent.");
    const incoming = user("NEW TURN. ".repeat(200));
    const threshold = estimateStoredContext([old, keep, incoming]);
    const { parse, session, store } = setup([old, keep], {
      threshold,
      keep: 100,
    });
    expect(await session.prepare()).toBeNull();
    await runCompaction(session, [incoming]);
    expect(JSON.stringify(parse.mock.calls[0]?.[0].input)).not.toContain(
      "NEW TURN",
    );
    expect(store.replaceAfterCompaction.mock.calls[0]?.[2]).toMatchObject({
      trigger: "pre_turn",
    });
  });

  it("merges the previous summary with only the next evicted span", async () => {
    const newTail = user("Next tail.");
    const oldTail = user("Recent at first. ".repeat(240));
    const first = user("First label. ".repeat(270));
    const { parse, session, store } = setup([first, oldTail], {
      threshold: 1,
      keep: 1_000,
    });
    await runCompaction(session);
    const [, compacted] = store.replaceAfterCompaction.mock.calls[0]!;
    store.getCompactionSnapshot.mockResolvedValueOnce({
      version: 4,
      items: [...compacted, newTail, user("Most recent. ".repeat(290))],
      originalIndex: new Map(),
    });
    await runCompaction(session);
    const browserIndependentInput = JSON.stringify(
      parse.mock.calls[1]?.[0].input,
    );
    expect(browserIndependentInput).toContain("previousSummary");
    expect(browserIndependentInput).toContain("half marathon");
    expect(browserIndependentInput).toContain("Recent at first");
    expect(browserIndependentInput).not.toContain("First label");
    expect(browserIndependentInput).not.toContain("Most recent");
    const [, next] = store.replaceAfterCompaction.mock.calls[1]!;
    expect(next.filter((item) => "coachHistorySummary" in item)).toHaveLength(
      1,
    );
  });

  it("preserves chronology around legacy ciphertext without sending the kept tail", async () => {
    const opaque = {
      type: "compaction",
      encrypted_content: "LEGACY_CIPHERTEXT",
    } as unknown as AgentInputItem;
    const { session, parse } = setup(
      [
        user("OLDER. ".repeat(400)),
        opaque,
        user("CORRECTION. ".repeat(20)),
        user("KEPT NOTE"),
      ],
      { threshold: 1, keep: 50 },
    );
    await runCompaction(session);
    const wire = JSON.stringify(parse.mock.calls[0]?.[0].input);
    expect(wire).toMatch(/OLDER[\s\S]*LEGACY_CIPHERTEXT[\s\S]*CORRECTION/);
    expect(wire).not.toContain("KEPT NOTE");
  });

  it.each(["incomplete", "empty", "malformed", "too large", "unavailable"])(
    "keeps all items and memory untouched when the summary is %s",
    async (failure) => {
      const { parse, session, store } = setup(
        [user("History. ".repeat(300), "source-1"), user("Recent")],
        { threshold: 1, keep: 100 },
      );
      const blank = Object.fromEntries(
        Object.keys(summary).map((key) => [key, ""]),
      );
      if (failure === "unavailable")
        parse.mockRejectedValueOnce(new Error("Model unavailable"));
      else
        parse.mockResolvedValueOnce({
          status: failure === "incomplete" ? "incomplete" : "completed",
          output_parsed: {
            summary:
              failure === "malformed"
                ? null
                : failure === "empty"
                  ? blank
                  : failure === "too large"
                    ? { ...summary, activeThread: "x".repeat(11_000) }
                    : summary,
            memory_ops: [newMemory("s1")],
          },
        });
      const messages = {
        incomplete: "complete coaching summary",
        empty: "complete coaching summary",
        malformed: "complete coaching summary",
        "too large": "exceeded its replay budget",
        unavailable: "summary request failed",
      };
      const task = await session.prepare();
      expect(task).not.toBeNull();
      await expect(task?.()).rejects.toThrow(
        messages[failure as keyof typeof messages],
      );
      expect(parse).toHaveBeenCalledOnce();
      expect(JSON.stringify(parse.mock.calls[0]?.[0].input)).toContain(
        "[source s1]",
      );
      expect(store.replaceAfterCompaction).not.toHaveBeenCalled();
    },
  );

  it("does not write a response that completes after the lease aborts", async () => {
    const controller = new AbortController();
    const { parse, session, store } = setup(
      [user("History. ".repeat(300)), user("Recent")],
      {
        threshold: 1,
        keep: 100,
        signal: controller.signal,
      },
    );
    parse.mockImplementationOnce((_body, options) => {
      controller.abort(new Error("lost lease"));
      expect(options?.signal.aborted).toBe(true);
      return Promise.resolve({
        status: "completed",
        output_parsed: { summary, memory_ops: [] },
      });
    });
    await expect(runCompaction(session)).rejects.toThrow("lost lease");
    expect(store.replaceAfterCompaction).not.toHaveBeenCalled();
  });

  it("does not call the model when even the smallest summary makes replay larger", async () => {
    const tail = user("Recent. ".repeat(9_900));
    const { parse, session, store } = setup([user("OK"), tail]);
    const incoming = [user("Incoming. ".repeat(17_000))];
    expect(await session.prepare(incoming)).toBeNull();
    expect(parse).not.toHaveBeenCalled();
    expect(store.replaceAfterCompaction).not.toHaveBeenCalled();
  });

  it("skips an indivisible oversized latest message rather than dropping it", async () => {
    const { parse, session, store } = setup([
      user("Big request. ".repeat(25_000)),
    ]);
    expect(await session.prepare()).toBeNull();
    expect(parse).not.toHaveBeenCalled();
    expect(store.replaceAfterCompaction).not.toHaveBeenCalled();
  });
});
