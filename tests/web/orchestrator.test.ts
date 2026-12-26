import type { AgentInputItem } from "@openai/agents";
import type { UIMessage } from "ai";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { estimateStoredContext } from "../../lib/agent/compaction-history";
import { planSpecialistDelegation } from "../../lib/agent/delegation-planner";
import { DEFAULT_AUTO_COMPACT_TOKENS } from "../../lib/agent/durable-compaction-session";
import { modelCircuitBreaker } from "../../lib/agent/model-circuit-breaker";
import {
  CHAT_TURN_LEASE_RENEW_INTERVAL_MS,
  streamCoachTurn,
} from "../../lib/agent/orchestrator";
import { runSpecialists } from "../../lib/agent/specialists";
import type { SupabaseAgentSession } from "../../lib/agent/supabase-agent-session";
import { buildLeadCoachPrompt } from "../../lib/agent/system-prompt";
import {
  FINAL_RESPONSE_INSTRUCTION,
  ToolRoundBudget,
} from "../../lib/agent/tool-round-budget";
import type { ChatMessage } from "../../lib/types";

import {
  athleteContextFixture,
  dataChangesFixture,
  memoryRecord,
} from "./agent-fixtures";

type AgentEvent = {
  data?: Record<string, unknown>;
  item?: { rawItem?: Record<string, unknown>; output?: unknown };
  name?: string;
  type: string;
};

type CoachToolForTest = {
  isEnabled: (args: {
    runContext: { context: Record<string, unknown> };
  }) => boolean;
  name: string;
};

const sentryMocks = vi.hoisted(() => ({
  captureException: vi.fn(),
  captureMessage: vi.fn(),
  getActiveSpan: vi.fn(() => ({ setAttribute: vi.fn() })),
  logger: { error: vi.fn(), info: vi.fn(), warn: vi.fn() },
  startSpan: vi.fn((_options: unknown, callback: () => Promise<unknown>) =>
    callback(),
  ),
}));

const tavilyMocks = vi.hoisted(() => ({
  close: vi.fn(() => Promise.resolve()),
  connect: vi.fn(() => Promise.resolve()),
  listTools: vi.fn(() => Promise.resolve([])),
  // Options the orchestrator constructed the latest Tavily server with.
  options: undefined as
    | undefined
    | {
        fetch?: (url: string, init?: RequestInit) => Promise<Response>;
        url: string;
      },
}));

const orchestratorMocks = vi.hoisted(() => {
  const agentConfigs: Array<Record<string, unknown>> = [];
  const events: AgentEvent[] = [];
  const runEventSequences: AgentEvent[][] = [];
  const makeRun = (): Promise<{
    [Symbol.asyncIterator](): Generator<AgentEvent, void>;
    completed: Promise<void>;
    finalOutput: string;
    output: Array<{ role: string; content: string }>;
    state: { usage: undefined };
  }> =>
    Promise.resolve({
      completed: Promise.resolve(),
      finalOutput: "Keep tomorrow easy.",
      output: [{ role: "assistant", content: "result output" }],
      state: { usage: undefined },
      *[Symbol.asyncIterator]() {
        const runEvents = runEventSequences.shift() ?? events;
        for (const event of runEvents) yield event;
      },
    });
  const agentsRun = vi.fn(makeRun);
  const toUIMessageStreamResponse = vi.fn(
    () => new Response("legacy stream", { status: 200 }),
  );
  const streamText = vi.fn(() => ({ toUIMessageStreamResponse }));
  const withTrace = vi.fn((_name: string, callback: () => Promise<unknown>) =>
    callback(),
  );

  class Agent {
    name: string;

    constructor(config: Record<string, unknown>) {
      this.name = String(config["name"]);
      agentConfigs.push(config);
    }

    on(): void {}
  }

  class Runner {
    constructor(config: Record<string, unknown>) {
      agentConfigs.push({ runnerConfig: config });
    }

    run = agentsRun;
  }

  // Mirrors the real export so `instanceof` narrowing in the orchestrator's
  // max-turns catch behaves the same way here as it does in production.
  class MaxTurnsExceededError extends Error {}

  const compact = vi.fn<() => Promise<unknown>>(() =>
    Promise.reject(new Error("compaction unavailable")),
  );

  return {
    Agent,
    MaxTurnsExceededError,
    Runner,
    agentConfigs,
    agentsRun,
    compact,
    events,
    makeRun,
    runEventSequences,
    streamText,
    toUIMessageStreamResponse,
    withTrace,
  };
});

vi.mock("@sentry/nextjs", () => sentryMocks);

vi.mock("@openai/agents", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@openai/agents")>();
  return {
    ...actual,
    Agent: orchestratorMocks.Agent,
    MaxTurnsExceededError: orchestratorMocks.MaxTurnsExceededError,
    MCPServerStreamableHttp: class MCPServerStreamableHttp {
      name = "tavily";
      close = tavilyMocks.close;
      connect = tavilyMocks.connect;
      listTools = tavilyMocks.listTools;
      constructor(options: NonNullable<typeof tavilyMocks.options>) {
        tavilyMocks.options = options;
      }
    },
    Runner: orchestratorMocks.Runner,
    tool: vi.fn((definition: Record<string, unknown>) => ({
      ...definition,
      type: "function",
    })),
    withTrace: orchestratorMocks.withTrace,
  };
});

vi.mock("ai", async (importOriginal) => {
  const actual = await importOriginal<typeof import("ai")>();
  return {
    ...actual,
    convertToModelMessages: vi.fn((messages: UIMessage[]) =>
      Promise.resolve(messages),
    ),
    stepCountIs: vi.fn((count: number) => `step-count-${count}`),
    streamText: orchestratorMocks.streamText,
  };
});

vi.mock("../../lib/agent/delegation-planner", () => ({
  planSpecialistDelegation: vi.fn(() => Promise.resolve({ delegations: [] })),
}));

vi.mock("../../lib/agent/context-slices", () => ({
  buildContextSlices: vi.fn(() => ({})),
}));

vi.mock("../../lib/agent/message-context", async (importOriginal) => {
  const actual =
    await importOriginal<typeof import("../../lib/agent/message-context")>();

  return {
    ...actual,
    selectMessagesForModel: vi.fn((messages: UIMessage[]) => messages),
  };
});

vi.mock("../../lib/agent/specialists", () => ({
  runSpecialists: vi.fn(() => Promise.resolve([])),
}));

vi.mock("../../lib/agent/system-prompt", () => ({
  buildLeadCoachPrompt: vi.fn(() => "system prompt"),
}));

// `DurableCompactionSession` builds a real `OpenAI` on its first compaction, and
// the constructor throws without credentials. Stubbing the module keeps this
// suite independent of an ambient OPENAI_API_KEY — which is how the durable
// tests silently ran against the error path on CI rather than the behaviour
// under test (issue #408) — guarantees no test reaches live OpenAI compaction,
// and lets the forced-compaction test reject on demand. `vi.mock` for a given
// path must appear exactly once here: the calls are hoisted and the last one
// silently wins, so a second block would make this one dead code.
vi.mock("openai", () => ({
  default: class OpenAI {
    responses = { parse: orchestratorMocks.compact };
  },
}));

const originalFetch = globalThis.fetch;

function rateLimitError(
  retryAfter: string | null = "0",
): Error & { status: number; headers: Headers } {
  return Object.assign(new Error("rate limit"), {
    status: 429,
    headers:
      retryAfter === null
        ? new Headers()
        : new Headers({ "Retry-After": retryAfter }),
  });
}

function responsesStreamRateLimitError(): Error {
  // The Responses API can emit a provider error inside an otherwise-200 SSE
  // stream. The SDK surfaces that as a plain Error, with the useful retry
  // window only in the message and no numeric 429 status.
  return new Error(
    "Rate limit reached for gpt-5.6-luna in organization org-test on tokens per min: Limit 200000, Used 177605, Requested 37998. Please try again in 4.68s.",
  );
}

function messages(): UIMessage[] {
  return [
    {
      id: "63ff9606-9158-43d7-a82b-d31ef9788b7d",
      parts: [{ text: "How should I train tomorrow?", type: "text" }],
      role: "user",
    },
  ];
}

function messagesWithFitAttachment(): UIMessage[] {
  return [
    {
      id: "d0e12f7d-6d2c-4c1b-8e8d-9c9a2c3d9c9a",
      parts: [
        { text: "Here's my ride from today.", type: "text" },
        {
          filename: "ride.fit",
          mediaType: "application/vnd.garmin.fit",
          type: "file",
          url: "https://cdn.example.com/ride.fit",
        },
      ],
      role: "user",
    },
  ];
}

function messagesWithZipAttachment(): UIMessage[] {
  return [
    {
      id: "e1f23a8e-7e3d-4d2c-9f9e-0d0b3d4e0d0b",
      parts: [
        { text: "Here's my Garmin export.", type: "text" },
        {
          filename: "garmin-export.zip",
          mediaType: "application/zip",
          type: "file",
          url: "https://cdn.example.com/garmin-export.zip",
        },
      ],
      role: "user",
    },
  ];
}

function messagesWithEarlierFitAttachment(): UIMessage[] {
  return [
    ...messagesWithFitAttachment(),
    {
      id: "assistant-after-upload",
      parts: [{ text: "I saved that ride.", type: "text" }],
      role: "assistant",
    },
    {
      id: "latest-user-text-only",
      parts: [{ text: "Add RPE 7 for yesterday.", type: "text" }],
      role: "user",
    },
  ];
}

function saveActivityFromTextTool(): CoachToolForTest | undefined {
  const leadCoachConfig = orchestratorMocks.agentConfigs.find(
    (config) => config["name"] === "Lead coach",
  );
  const tools = leadCoachConfig?.["tools"] as CoachToolForTest[];
  return tools.find(
    (candidate) => candidate.name === "save_activity_from_text",
  );
}

beforeEach(() => {
  orchestratorMocks.agentConfigs.length = 0;
  orchestratorMocks.events.length = 0;
  orchestratorMocks.runEventSequences.length = 0;
  orchestratorMocks.events.push({
    type: "raw_model_stream_event",
    data: { type: "output_text_delta", delta: "Keep tomorrow easy." },
  });
  globalThis.fetch = vi.fn(() =>
    Promise.resolve(new Response("{}", { status: 200 })),
  ) as unknown as typeof fetch;
  modelCircuitBreaker.reset();
  // Reset, not clear: `mockClear` leaves queued `mockImplementationOnce`
  // entries in place, so a test that fails before consuming its queue hands
  // its leftovers to the next test's lead run and turns one regression into a
  // cascade of misleading failures. Vitest's `mockReset` restores the
  // implementation originally passed to `vi.fn(impl)` (unlike Jest's), so the
  // default runner/Sentry stubs survive while the once-queues drain.
  vi.resetAllMocks();
});

afterEach(() => {
  globalThis.fetch = originalFetch;
});

describe("streamCoachTurn setup and attachments", () => {
  it("runs the lead coach with string-only trace metadata", async () => {
    const response = await streamCoachTurn({
      accessToken: "token-1",
      baseUrl: "http://localhost",
      context: athleteContextFixture,
      messages: messages(),
    });
    await response.text();

    expect(orchestratorMocks.agentsRun).toHaveBeenCalledWith(
      expect.anything(),
      expect.any(Array),
      expect.objectContaining({
        maxTurns: 3,
        stream: true,
      }),
    );
    const leadConfig = orchestratorMocks.agentConfigs.find(
      (config) => config["name"] === "Lead coach",
    );
    expect(leadConfig).toMatchObject({
      model: "gpt-6-luna",
      name: "Lead coach",
    });
    // Tavily must never ride in mcpServers: the SDK skips isEnabled for MCP
    // tools, which is how a turn escaped the tool gate (Sentry 7633993901).
    expect(leadConfig?.["mcpServers"]).toBeUndefined();
    const instructions = leadConfig?.["instructions"] as (runContext: {
      context: { toolRounds: ToolRoundBudget };
    }) => string;
    const toolRounds = new ToolRoundBudget(1);
    expect(instructions({ context: { toolRounds } })).toBe("system prompt");
    toolRounds.noteToolStart("update_goals");
    expect(instructions({ context: { toolRounds } })).toBe(
      `system prompt\n\n${FINAL_RESPONSE_INSTRUCTION}`,
    );
    expect(orchestratorMocks.withTrace).toHaveBeenCalledWith(
      "fitness-coach-turn",
      expect.any(Function),
      expect.objectContaining({
        groupId: "athlete-1",
        metadata: {
          fallbackModels: "gpt-6-luna,gpt-5.4-mini,gpt-6.1-terra",
          startingModel: "gpt-6-luna",
        },
      }),
    );
  });

  it("disables save_activity_from_text when the turn carries a fit/gpx/tcx attachment", async () => {
    const response = await streamCoachTurn({
      accessToken: "token-1",
      baseUrl: "http://localhost",
      context: athleteContextFixture,
      messages: messagesWithFitAttachment(),
    });
    await response.text();

    expect(orchestratorMocks.agentsRun).toHaveBeenCalledWith(
      expect.anything(),
      expect.any(Array),
      expect.objectContaining({
        context: expect.objectContaining({ hasActivityFileAttachment: true }),
      }),
    );

    const saveActivityFromText = saveActivityFromTextTool();

    expect(
      saveActivityFromText?.isEnabled({
        runContext: {
          context: {
            hasActivityFileAttachment: true,
            toolCalled: false,
            toolRounds: new ToolRoundBudget(),
          },
        },
      }),
    ).toBe(false);
  });

  it("disables save_activity_from_text when the turn carries a .zip attachment", async () => {
    const response = await streamCoachTurn({
      accessToken: "token-1",
      baseUrl: "http://localhost",
      context: athleteContextFixture,
      messages: messagesWithZipAttachment(),
    });
    await response.text();

    expect(orchestratorMocks.agentsRun).toHaveBeenCalledWith(
      expect.anything(),
      expect.any(Array),
      expect.objectContaining({
        context: expect.objectContaining({ hasActivityFileAttachment: true }),
      }),
    );

    const saveActivityFromText = saveActivityFromTextTool();

    expect(
      saveActivityFromText?.isEnabled({
        runContext: {
          context: {
            hasActivityFileAttachment: true,
            toolCalled: false,
            toolRounds: new ToolRoundBudget(),
          },
        },
      }),
    ).toBe(false);
  });

  it("keeps save_activity_from_text enabled when only an earlier turn has an activity attachment", async () => {
    const response = await streamCoachTurn({
      accessToken: "token-1",
      baseUrl: "http://localhost",
      context: athleteContextFixture,
      messages: messagesWithEarlierFitAttachment(),
    });
    await response.text();

    expect(orchestratorMocks.agentsRun).toHaveBeenCalledWith(
      expect.anything(),
      expect.any(Array),
      expect.objectContaining({
        context: expect.objectContaining({
          hasActivityFileAttachment: false,
        }),
      }),
    );

    const saveActivityFromText = saveActivityFromTextTool();

    expect(
      saveActivityFromText?.isEnabled({
        runContext: {
          context: {
            hasActivityFileAttachment: false,
            toolCalled: false,
            toolRounds: new ToolRoundBudget(),
          },
        },
      }),
    ).toBe(true);
  });

  it("keeps save_activity_from_text enabled when the turn has no file attachment", async () => {
    const response = await streamCoachTurn({
      accessToken: "token-1",
      baseUrl: "http://localhost",
      context: athleteContextFixture,
      messages: messages(),
    });
    await response.text();

    expect(orchestratorMocks.agentsRun).toHaveBeenCalledWith(
      expect.anything(),
      expect.any(Array),
      expect.objectContaining({
        context: expect.objectContaining({
          hasActivityFileAttachment: false,
        }),
      }),
    );

    const saveActivityFromText = saveActivityFromTextTool();

    expect(
      saveActivityFromText?.isEnabled({
        runContext: {
          context: {
            hasActivityFileAttachment: false,
            toolCalled: false,
            toolRounds: new ToolRoundBudget(),
          },
        },
      }),
    ).toBe(true);
  });
});

describe("streamCoachTurn streaming and persistence", () => {
  it("streams text using the existing UI-message protocol", async () => {
    const response = await streamCoachTurn({
      accessToken: "token-1",
      baseUrl: "http://localhost",
      context: athleteContextFixture,
      messages: messages(),
    });

    expect(response.headers.get("x-vercel-ai-ui-message-stream")).toBe("v1");
    await expect(response.text()).resolves.toContain("Keep tomorrow easy.");
  });

  it("persists the completed assistant UI message", async () => {
    const fetchMock = vi.fn(() =>
      Promise.resolve(
        new Response(JSON.stringify({ id: "reply-row" }), { status: 200 }),
      ),
    );
    globalThis.fetch = fetchMock as unknown as typeof fetch;

    const response = await streamCoachTurn({
      accessToken: "token-1",
      baseUrl: "http://localhost",
      context: athleteContextFixture,
      messages: messages(),
    });
    await response.text();

    expect(fetchMock).toHaveBeenCalledWith(
      "http://localhost/api/chat/messages",
      expect.objectContaining({
        body: expect.stringContaining("Keep tomorrow easy."),
        method: "POST",
      }),
    );
  });

  it.each([false, true])(
    "acknowledges only the turn's snapshot (durable=%s)",
    async (durable) => {
      const fetchMock = vi.fn(() => Promise.resolve(Response.json({})));
      globalThis.fetch = fetchMock as unknown as typeof fetch;
      const context = {
        ...athleteContextFixture,
        data_changes: dataChangesFixture,
      };
      const response = streamCoachTurn({
        accessToken: "token-1",
        baseUrl: "http://localhost",
        context,
        messages: messages(),
        // A failed durable setup must still deliver/acknowledge notices via fresh instructions.
        useDurableSession: durable,
      });
      await response.text();
      const call = (
        fetchMock.mock.calls as unknown as [string, RequestInit][]
      ).find(([url]) => url.endsWith("/api/chat/messages"));
      const body = JSON.parse(String(call?.[1].body));
      expect(body.metadata.data_change_event_ids).toEqual(
        dataChangesFixture.event_ids,
      );
      expect(body.metadata.finish_reason).toBe("stop");
      expect(
        vi
          .mocked(buildLeadCoachPrompt)
          .mock.calls.some(([received]) => received === context),
      ).toBe(true);
    },
  );

  it("does not acknowledge imports on a failed model turn", async () => {
    const fetchMock = vi.fn(() => Promise.resolve(Response.json({})));
    globalThis.fetch = fetchMock as unknown as typeof fetch;
    orchestratorMocks.agentsRun.mockRejectedValueOnce(
      new Error("model failure"),
    );
    const response = streamCoachTurn({
      accessToken: "token-1",
      baseUrl: "http://localhost",
      context: { ...athleteContextFixture, data_changes: dataChangesFixture },
      messages: messages(),
    });
    await response.text();
    const call = (
      fetchMock.mock.calls as unknown as [string, RequestInit][]
    ).find(([url]) => url.endsWith("/api/chat/messages"));
    expect(JSON.parse(String(call?.[1].body)).metadata).not.toHaveProperty(
      "data_change_event_ids",
    );
  });

  it("maps Agents SDK tool events into persisted UI tool parts", async () => {
    orchestratorMocks.events.splice(
      0,
      orchestratorMocks.events.length,
      {
        type: "run_item_stream_event",
        name: "tool_called",
        item: {
          rawItem: {
            type: "function_call",
            callId: "call-1",
            name: "get_active_plan",
            arguments: "{}",
          },
        },
      },
      {
        type: "run_item_stream_event",
        name: "tool_output",
        item: {
          rawItem: {
            type: "function_call_result",
            callId: "call-1",
            name: "get_active_plan",
          },
          output: { active_plan: null },
        },
      },
      {
        type: "raw_model_stream_event",
        data: { type: "output_text_delta", delta: "No active plan." },
      },
    );
    const fetchMock = vi.fn(() =>
      Promise.resolve(new Response("{}", { status: 200 })),
    );
    globalThis.fetch = fetchMock as unknown as typeof fetch;

    const response = await streamCoachTurn({
      accessToken: "token-1",
      baseUrl: "http://localhost",
      context: athleteContextFixture,
      messages: messages(),
    });
    await expect(response.text()).resolves.toContain("No active plan.");

    const persistCall = (
      fetchMock.mock.calls as unknown as Array<
        [RequestInfo | URL, RequestInit?]
      >
    ).find(([url]) => String(url).endsWith("/api/chat/messages"));
    const body = JSON.parse(
      String((persistCall?.[1] as RequestInit | undefined)?.body),
    ) as { parts: Array<Record<string, unknown>> };
    expect(body.parts).toEqual(
      expect.arrayContaining([
        expect.objectContaining({
          state: "output-available",
          toolCallId: "call-1",
          type: "tool-get_active_plan",
        }),
      ]),
    );
    expect(body.parts).toEqual(
      expect.arrayContaining([
        expect.objectContaining({
          text: "No active plan.",
          type: "text",
        }),
      ]),
    );
  });
});

describe("streamCoachTurn silent-turn fallbacks", () => {
  it("runs a tool-free acknowledgement turn when the lead tool turn streams no text", async () => {
    orchestratorMocks.runEventSequences.push(
      [
        {
          type: "run_item_stream_event",
          name: "tool_called",
          item: {
            rawItem: {
              type: "function_call",
              callId: "call-1",
              name: "update_athlete_profile",
              arguments: "{}",
            },
          },
        },
        {
          type: "run_item_stream_event",
          name: "tool_output",
          item: {
            rawItem: {
              type: "function_call_result",
              callId: "call-1",
              name: "update_athlete_profile",
            },
            output: { user_id: "athlete-1", coaching_state: "onboarding" },
          },
        },
      ],
      [
        {
          type: "raw_model_stream_event",
          data: {
            type: "output_text_delta",
            delta: "I've updated your profile. Want to adjust anything else?",
          },
        },
      ],
    );
    const fetchMock = vi.fn(() =>
      Promise.resolve(new Response("{}", { status: 200 })),
    );
    globalThis.fetch = fetchMock as unknown as typeof fetch;

    const response = await streamCoachTurn({
      accessToken: "token-1",
      baseUrl: "http://localhost",
      context: athleteContextFixture,
      messages: messages(),
    });

    await expect(response.text()).resolves.toContain(
      "I've updated your profile. Want to adjust anything else?",
    );
    expect(orchestratorMocks.agentsRun).toHaveBeenCalledTimes(2);
    expect(
      orchestratorMocks.agentConfigs.find(
        (config) => config["name"] === "Coach acknowledgement",
      ),
    ).toMatchObject({
      mcpServers: [],
      tools: [],
    });

    const persistCall = (
      fetchMock.mock.calls as unknown as Array<
        [RequestInfo | URL, RequestInit?]
      >
    ).find(([url]) => String(url).endsWith("/api/chat/messages"));
    expect(String(persistCall?.[1]?.body)).toContain(
      "I've updated your profile. Want to adjust anything else?",
    );
  });

  it.each([
    {
      tool: "update_athlete_profile",
      output: { user_id: "athlete-1", coaching_state: "onboarding" },
      acknowledgement:
        "Thanks, I'll keep track of that information. Anything else you'd like to share with me at this time?",
    },
    {
      tool: "analyze_hrv_baseline",
      output: { status: "insufficient_data", baseline_established: false },
      acknowledgement: "I checked your HRV readings for a trend.",
    },
  ])(
    "acknowledges $tool when the follow-up turn is silent",
    async ({ tool, output, acknowledgement }) => {
      orchestratorMocks.runEventSequences.push(
        [
          {
            type: "run_item_stream_event",
            name: "tool_called",
            item: {
              rawItem: {
                type: "function_call",
                callId: "call-1",
                name: tool,
                arguments: "{}",
              },
            },
          },
          {
            type: "run_item_stream_event",
            name: "tool_output",
            item: {
              rawItem: {
                type: "function_call_result",
                callId: "call-1",
                name: tool,
              },
              output,
            },
          },
        ],
        [],
      );
      const fetchMock = vi.fn(() =>
        Promise.resolve(new Response("{}", { status: 200 })),
      );
      globalThis.fetch = fetchMock as unknown as typeof fetch;

      const response = await streamCoachTurn({
        accessToken: "token-1",
        baseUrl: "http://localhost",
        context: athleteContextFixture,
        messages: messages(),
      });

      await expect(response.text()).resolves.toContain(acknowledgement);
      expect(orchestratorMocks.agentsRun).toHaveBeenCalledTimes(2);

      const persistCall = (
        fetchMock.mock.calls as unknown as Array<
          [RequestInfo | URL, RequestInit?]
        >
      ).find(([url]) => String(url).endsWith("/api/chat/messages"));
      expect(String(persistCall?.[1]?.body)).toContain(acknowledgement);
    },
  );

  it("does not imply recalibrate_thresholds applied threshold changes in deterministic fallback", async () => {
    orchestratorMocks.runEventSequences.push(
      [
        {
          type: "run_item_stream_event",
          name: "tool_called",
          item: {
            rawItem: {
              type: "function_call",
              callId: "call-1",
              name: "recalibrate_thresholds",
              arguments: "{}",
            },
          },
        },
        {
          type: "run_item_stream_event",
          name: "tool_output",
          item: {
            rawItem: {
              type: "function_call_result",
              callId: "call-1",
              name: "recalibrate_thresholds",
            },
            output: {
              results: [
                {
                  sport: "running",
                  status: "candidate_queued",
                },
              ],
            },
          },
        },
      ],
      [],
    );
    const fetchMock = vi.fn(() =>
      Promise.resolve(new Response("{}", { status: 200 })),
    );
    globalThis.fetch = fetchMock as unknown as typeof fetch;

    const response = await streamCoachTurn({
      accessToken: "token-1",
      baseUrl: "http://localhost",
      context: athleteContextFixture,
      messages: messages(),
    });

    const text = await response.text();
    expect(text).toContain(
      "I checked your thresholds against recent efforts and noted the result.",
    );
    expect(text).not.toContain("made some adjustments");

    const persistCall = (
      fetchMock.mock.calls as unknown as Array<
        [RequestInfo | URL, RequestInit?]
      >
    ).find(([url]) => String(url).endsWith("/api/chat/messages"));
    expect(String(persistCall?.[1]?.body)).toContain(
      "I checked your thresholds against recent efforts and noted the result.",
    );
  });

  it("writes the generic fallback when a no-tool turn is silent", async () => {
    orchestratorMocks.runEventSequences.push([]);
    const fetchMock = vi.fn(() =>
      Promise.resolve(new Response("{}", { status: 200 })),
    );
    globalThis.fetch = fetchMock as unknown as typeof fetch;

    const response = await streamCoachTurn({
      accessToken: "token-1",
      baseUrl: "http://localhost",
      context: athleteContextFixture,
      messages: messages(),
    });

    await expect(response.text()).resolves.toContain(
      "Hey, can you remind me of where we are at?",
    );
    expect(orchestratorMocks.agentsRun).toHaveBeenCalledTimes(1);

    const persistCall = (
      fetchMock.mock.calls as unknown as Array<
        [RequestInfo | URL, RequestInit?]
      >
    ).find(([url]) => String(url).endsWith("/api/chat/messages"));
    expect(String(persistCall?.[1]?.body)).toContain(
      "Hey, can you remind me of where we are at?",
    );
  });

  it("writes a visible fallback text part when the model errors before streaming text", async () => {
    orchestratorMocks.agentsRun.mockRejectedValueOnce(new Error("rate limit"));
    const fetchMock = vi.fn(() =>
      Promise.resolve(new Response("{}", { status: 200 })),
    );
    globalThis.fetch = fetchMock as unknown as typeof fetch;

    const response = await streamCoachTurn({
      accessToken: "token-1",
      baseUrl: "http://localhost",
      context: athleteContextFixture,
      messages: messages(),
      streamErrorMessage: "Coach is unavailable right now. Please try again.",
    });

    await response.text();

    const persistCall = (
      fetchMock.mock.calls as unknown as Array<
        [RequestInfo | URL, RequestInit?]
      >
    ).find(([url]) => String(url).endsWith("/api/chat/messages"));
    const body = JSON.parse(String(persistCall?.[1]?.body)) as {
      parts: Array<Record<string, unknown>>;
    };
    expect(body.parts).toEqual(
      expect.arrayContaining([
        expect.objectContaining({
          text: "Coach is unavailable right now. Please try again.",
          type: "text",
        }),
      ]),
    );
    expect(sentryMocks.captureMessage).not.toHaveBeenCalled();
    expect(sentryMocks.captureException).toHaveBeenCalledTimes(1);
  });
});

describe("streamCoachTurn model ladder and rate limits", () => {
  it("falls back to tier two when a 429 occurs before streaming", async () => {
    orchestratorMocks.agentsRun.mockRejectedValueOnce(rateLimitError());

    const response = await streamCoachTurn({
      accessToken: "token-1",
      baseUrl: "http://localhost",
      context: athleteContextFixture,
      messages: messages(),
    });

    await expect(response.text()).resolves.toContain("Keep tomorrow easy.");
    const leadModels = orchestratorMocks.agentConfigs
      .filter((config) => config["name"] === "Lead coach")
      .map((config) => config["model"]);
    expect(leadModels).toEqual(["gpt-6-luna", "gpt-5.4-mini"]);
    expect(orchestratorMocks.withTrace).toHaveBeenCalledWith(
      "fitness-coach-tier-attempt",
      expect.any(Function),
      expect.objectContaining({ metadata: { model: "gpt-5.4-mini" } }),
    );
    expect(sentryMocks.captureMessage).toHaveBeenCalledWith(
      "OpenAI rate limit hit",
      expect.objectContaining({
        tags: expect.objectContaining({ outcome: "falling_back" }),
        extra: expect.objectContaining({ fallbackModel: "gpt-5.4-mini" }),
      }),
    );
    expect(sentryMocks.captureException).not.toHaveBeenCalled();
  });

  it("does not replay the turn when a 429 occurs after text starts", async () => {
    orchestratorMocks.agentsRun.mockResolvedValueOnce({
      completed: Promise.resolve(),
      finalOutput: null,
      output: [],
      state: { usage: undefined },
      async *[Symbol.asyncIterator]() {
        await Promise.resolve();
        yield {
          type: "raw_model_stream_event",
          data: { type: "output_text_delta", delta: "Partial response." },
        };
        throw rateLimitError();
      },
    } as never);

    const response = await streamCoachTurn({
      accessToken: "token-1",
      baseUrl: "http://localhost",
      context: athleteContextFixture,
      messages: messages(),
    });
    const text = await response.text();

    expect(text.match(/Partial response\./g)).toHaveLength(1);
    expect(orchestratorMocks.agentsRun).toHaveBeenCalledTimes(1);
    expect(sentryMocks.captureException).toHaveBeenCalledTimes(1);
  });

  it.each([
    {
      scenario: "profile update",
      tool: "update_athlete_profile",
      output: { user_id: "athlete-1", coaching_state: "onboarding" },
      outputCallId: "call-1",
      expected: "Thanks, I'll keep track of that information.",
    },
    {
      scenario: "failed profile update",
      tool: "update_athlete_profile",
      output: "An error occurred while running the tool. Please try again.",
      outputCallId: "call-1",
      expected: "I couldn't confirm whether your profile was updated.",
    },
    {
      scenario: "pending profile update",
      tool: "update_athlete_profile",
      output: undefined,
      outputCallId: "call-1",
      expected: "I couldn't confirm whether your profile was updated.",
    },
    {
      scenario: "failed activity save",
      tool: "save_activity_from_text",
      output: { status: "not_saved" },
      outputCallId: "call-1",
      expected: "I couldn't confirm the result of that action.",
    },
    {
      scenario: "partial image workout save",
      tool: "save_activities_from_image",
      output: {
        status: "processed",
        saved_count: 3,
        duplicate_count: 1,
        invalid_count: 2,
        failed_count: 1,
      },
      outputCallId: "call-1",
      expected:
        "In the latest image batch, I saved 3 workouts; 1 workout was already logged; 2 workouts could not be saved; I couldn't confirm 1 workout. This does not summarize any earlier batches.",
    },
    {
      scenario: "image workouts that were all logged already",
      tool: "save_activities_from_image",
      output: {
        status: "processed",
        saved_count: 0,
        duplicate_count: 2,
        invalid_count: 0,
        failed_count: 0,
      },
      outputCallId: "call-1",
      expected:
        "In the latest image batch, I saved 0 workouts; 2 workouts were already logged. This does not summarize any earlier batches.",
    },
    {
      scenario: "image workout held back for confirmation",
      tool: "save_activities_from_image",
      output: {
        status: "processed",
        saved_count: 0,
        duplicate_count: 0,
        invalid_count: 0,
        failed_count: 0,
        needs_confirmation_count: 1,
      },
      outputCallId: "call-1",
      expected:
        "In the latest image batch, I saved 0 workouts. This does not summarize any earlier batches. I held back 1 workout that might already be logged. Please identify each additional workout you want saved, including its date and sport, so I can check them individually.",
    },
    {
      scenario: "failed image workout save",
      tool: "save_activities_from_image",
      output:
        "An error occurred while running the tool. Please try again. Error: HTTP 503",
      outputCallId: "call-1",
      expected:
        "I couldn't confirm whether the workouts from your image were saved.",
    },
    {
      scenario: "pending activity correction",
      tool: "update_activity",
      output: undefined,
      outputCallId: "call-1",
      expected:
        "I couldn't finish reporting the result of your activity correction.",
    },
    {
      scenario: "failed W' balance call",
      tool: "analyze_w_prime_balance",
      output:
        "An error occurred while running the tool. Please try again. Error: critical power is out of range",
      outputCallId: "call-1",
      expected: "I couldn't finish the reply to your W' balance request.",
    },
    {
      scenario: "successful Banister call",
      tool: "model_banister_performance",
      output: { history_days: 30 },
      outputCallId: "call-1",
      expected: "I modeled your fitness, fatigue, and taper trajectory",
    },
    {
      scenario: "failed Banister call",
      tool: "model_banister_performance",
      output: "An error occurred while running the tool. Please try again.",
      outputCallId: "call-1",
      expected: "I couldn't confirm a fitness, fatigue, and taper projection.",
    },
    {
      scenario: "result from an earlier Banister call",
      tool: "model_banister_performance",
      output: { history_days: 30 },
      outputCallId: "earlier-call",
      expected: "I couldn't confirm a fitness, fatigue, and taper projection.",
    },
    {
      scenario: "failed aerobic decoupling call",
      tool: "analyze_aerobic_decoupling",
      output:
        "Request failed (422): Segment analysis needs at least two segments.",
      outputCallId: "call-1",
      expected: "I couldn't provide an aerobic decoupling summary.",
    },
    {
      scenario: "pending aerobic decoupling call",
      tool: "analyze_aerobic_decoupling",
      output: undefined,
      outputCallId: "call-1",
      expected: "I couldn't provide an aerobic decoupling summary.",
    },
    {
      scenario: "successful chat history search",
      tool: "search_chat_history",
      output: { matches: [], returned_count: 0 },
      outputCallId: "call-1",
      expected:
        "I searched your conversation history, but couldn't finish replying with the details.",
    },
    {
      scenario: "failed chat history search",
      tool: "search_chat_history",
      output: "An error occurred while running the tool. Please try again.",
      outputCallId: "call-1",
      expected:
        "I couldn't confirm whether your conversation history search completed.",
    },
    {
      scenario: "pending chat history search",
      tool: "search_chat_history",
      output: undefined,
      outputCallId: "call-1",
      expected:
        "I couldn't confirm whether your conversation history search completed.",
    },
  ])(
    "acknowledges a $scenario after a wrapped post-tool 429",
    async ({ tool, output, outputCallId, expected }) => {
      orchestratorMocks.agentsRun.mockResolvedValueOnce({
        completed: Promise.resolve(),
        finalOutput: null,
        output: [],
        state: { usage: undefined },
        async *[Symbol.asyncIterator]() {
          await Promise.resolve();
          const callIds =
            outputCallId === "call-1" ? ["call-1"] : [outputCallId, "call-1"];
          for (const callId of callIds) {
            yield {
              type: "run_item_stream_event",
              name: "tool_called",
              item: {
                rawItem: {
                  type: "function_call",
                  callId,
                  name: tool,
                  arguments: "{}",
                },
              },
            };
          }
          if (output !== undefined) {
            yield {
              type: "run_item_stream_event",
              name: "tool_output",
              item: {
                rawItem: {
                  type: "function_call_result",
                  callId: outputCallId,
                  name: tool,
                },
                output,
              },
            };
          }
          throw new Error("stream failed", { cause: rateLimitError("120") });
        },
      } as never);

      const response = await streamCoachTurn({
        accessToken: "token-1",
        baseUrl: "http://localhost",
        context: athleteContextFixture,
        messages: messages(),
      });
      const text = await response.text();

      expect(text).toContain(expected);
      if (
        tool === "update_athlete_profile" &&
        expected.startsWith("I couldn't")
      ) {
        expect(text).not.toContain("I'll keep track of that information");
      } else if (tool === "analyze_aerobic_decoupling") {
        expect(text).not.toContain("I've analyzed the aerobic decoupling data");
      } else if (tool === "save_activities_from_image") {
        expect(text.includes("I saved")).toBe(
          !expected.startsWith("I couldn't"),
        );
      } else if (expected.startsWith("I couldn't")) {
        expect(text).not.toContain("I modeled your fitness");
      }
      expect(text).toContain("Please try again in about 2 minutes.");
      expect(orchestratorMocks.agentsRun).toHaveBeenCalledTimes(1);
      expect(sentryMocks.captureException).not.toHaveBeenCalled();
    },
  );

  it("handles a status-less Responses stream rate limit after a tool", async () => {
    orchestratorMocks.agentsRun.mockResolvedValueOnce({
      completed: Promise.resolve(),
      finalOutput: null,
      output: [],
      state: { usage: undefined },
      async *[Symbol.asyncIterator]() {
        await Promise.resolve();
        yield {
          type: "run_item_stream_event",
          name: "tool_called",
          item: {
            rawItem: {
              type: "function_call",
              callId: "call-1",
              name: "update_goals",
              arguments: "{}",
            },
          },
        };
        yield {
          type: "run_item_stream_event",
          name: "tool_output",
          item: {
            rawItem: {
              type: "function_call_result",
              callId: "call-1",
              name: "update_goals",
            },
            output: { id: "goal-1", status: "active" },
          },
        };
        throw responsesStreamRateLimitError();
      },
    } as never);

    const response = await streamCoachTurn({
      accessToken: "token-1",
      baseUrl: "http://localhost",
      context: athleteContextFixture,
      messages: messages(),
    });
    const text = await response.text();

    expect(text).toContain("Your goal was updated.");
    expect(text).toContain("Please try again in about 5 seconds.");
    expect(orchestratorMocks.agentsRun).toHaveBeenCalledTimes(1);
    expect(sentryMocks.captureException).not.toHaveBeenCalled();
    expect(sentryMocks.captureMessage).toHaveBeenCalledWith(
      "OpenAI rate limit hit",
      expect.objectContaining({
        tags: expect.objectContaining({ outcome: "exhausted" }),
      }),
    );
  });

  it("records an acknowledgement 429 without closing the model circuit", async () => {
    orchestratorMocks.runEventSequences.push([
      {
        type: "run_item_stream_event",
        name: "tool_called",
        item: {
          rawItem: {
            type: "function_call",
            callId: "call-1",
            name: "update_athlete_profile",
            arguments: "{}",
          },
        },
      },
      {
        type: "run_item_stream_event",
        name: "tool_output",
        item: {
          rawItem: {
            type: "function_call_result",
            callId: "call-1",
            name: "update_athlete_profile",
          },
          output: { user_id: "athlete-1", coaching_state: "onboarding" },
        },
      },
    ]);
    orchestratorMocks.agentsRun.mockReset();
    orchestratorMocks.agentsRun
      .mockResolvedValueOnce({
        completed: Promise.resolve(),
        finalOutput: null,
        output: [{ role: "assistant", content: "tool result" }],
        state: { usage: undefined },
        async *[Symbol.asyncIterator]() {
          await Promise.resolve();
          for (const event of orchestratorMocks.runEventSequences.shift() ??
            []) {
            yield event;
          }
        },
      } as never)
      .mockRejectedValueOnce(rateLimitError("120"));

    const response = await streamCoachTurn({
      accessToken: "token-1",
      baseUrl: "http://localhost",
      context: athleteContextFixture,
      messages: messages(),
    });
    const text = await response.text();

    expect(text).toContain("Thanks, I'll keep track of that information.");
    expect(text).toContain("Please try again in about 2 minutes.");
    expect(modelCircuitBreaker.snapshot("gpt-6-luna")).toMatchObject({
      consecutiveFailures: 1,
      state: "closed",
    });
    expect(sentryMocks.captureException).not.toHaveBeenCalled();
    expect(sentryMocks.captureMessage).toHaveBeenCalledWith(
      "OpenAI rate limit hit",
      expect.objectContaining({
        tags: expect.objectContaining({ outcome: "exhausted" }),
      }),
    );
  });

  it("counts parallel auxiliary 429s once for the model turn", async () => {
    vi.mocked(runSpecialists).mockImplementationOnce((options) => {
      options.onRateLimit?.(options.tier, rateLimitError());
      options.onRateLimit?.(options.tier, rateLimitError());
      return Promise.resolve([]);
    });

    const response = await streamCoachTurn({
      accessToken: "token-1",
      baseUrl: "http://localhost",
      context: athleteContextFixture,
      messages: messages(),
    });
    await response.text();

    expect(modelCircuitBreaker.snapshot("gpt-6-luna")).toMatchObject({
      consecutiveFailures: 1,
      state: "closed",
    });
  });

  it("starts on tier two while the tier-one circuit is open", async () => {
    for (let turn = 0; turn < 3; turn += 1) {
      modelCircuitBreaker.recordFailure({
        tier: {
          model: "gpt-6-luna",
          effort: "medium",
          verbosity: "low",
        },
      });
    }

    const response = await streamCoachTurn({
      accessToken: "token-1",
      baseUrl: "http://localhost",
      context: athleteContextFixture,
      messages: messages(),
    });
    await response.text();

    const lead = orchestratorMocks.agentConfigs.find(
      (config) => config["name"] === "Lead coach",
    );
    expect(lead?.["model"]).toBe("gpt-5.4-mini");
    expect(sentryMocks.startSpan).toHaveBeenCalledWith(
      expect.objectContaining({
        attributes: expect.objectContaining({
          "gen_ai.request.model": "gpt-5.4-mini",
          "coach.model_tier": 2,
        }),
      }),
      expect.any(Function),
    );
  });

  it("captures one exception only after every model tier is exhausted", async () => {
    orchestratorMocks.agentsRun.mockRejectedValueOnce(rateLimitError());
    orchestratorMocks.agentsRun.mockRejectedValueOnce(rateLimitError());
    orchestratorMocks.agentsRun.mockRejectedValueOnce(rateLimitError());

    const response = await streamCoachTurn({
      accessToken: "token-1",
      baseUrl: "http://localhost",
      context: athleteContextFixture,
      messages: messages(),
    });
    await response.text();

    expect(sentryMocks.captureException).toHaveBeenCalledTimes(1);
    expect(sentryMocks.captureMessage).toHaveBeenCalledTimes(3);
    expect(sentryMocks.captureMessage).toHaveBeenLastCalledWith(
      "OpenAI rate limit hit",
      expect.objectContaining({
        tags: expect.objectContaining({ outcome: "exhausted" }),
      }),
    );
  });

  it("preserves the longest retry wait across fallback tiers", async () => {
    orchestratorMocks.agentsRun.mockRejectedValueOnce(rateLimitError("300"));
    orchestratorMocks.agentsRun.mockRejectedValueOnce(rateLimitError("30"));
    orchestratorMocks.agentsRun.mockRejectedValueOnce(rateLimitError(null));

    const response = await streamCoachTurn({
      accessToken: "token-1",
      baseUrl: "http://localhost",
      context: athleteContextFixture,
      messages: messages(),
    });

    await expect(response.text()).resolves.toContain(
      "Please try again in about 5 minutes.",
    );
    expect(orchestratorMocks.agentsRun).toHaveBeenCalledTimes(3);
  });
});

describe("streamCoachTurn durable rollback, max turns and cold seeding", () => {
  it("rolls back a failed durable attempt before persisting the fallback input", async () => {
    let state = {
      thread_id: "thread-1",
      version: 1,
      items: [] as unknown[],
      coaching_memory: [],
      compaction_metadata: {},
    };
    const fetchMock = vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url === "http://localhost/api/chat/model-state/lease") {
        if (init?.method === "POST") {
          return Promise.resolve(
            new Response(JSON.stringify(state), { status: 200 }),
          );
        }
        return Promise.resolve(new Response("{}", { status: 200 }));
      }
      if (url === "http://localhost/api/chat/model-state") {
        if (init?.method === "PUT") {
          const body = JSON.parse(String(init.body)) as { items: unknown[] };
          state = { ...state, items: body.items, version: state.version + 1 };
        }
        return Promise.resolve(
          new Response(JSON.stringify(state), { status: 200 }),
        );
      }
      if (url === "http://localhost/api/chat/messages?limit=100") {
        return Promise.resolve(
          new Response(JSON.stringify({ messages: [], next_cursor: null }), {
            status: 200,
          }),
        );
      }
      if (url === "http://localhost/api/chat/messages") {
        return Promise.resolve(new Response("{}", { status: 200 }));
      }
      return Promise.reject(new Error(`Unexpected fetch to ${url}`));
    });
    globalThis.fetch = fetchMock as unknown as typeof fetch;

    type RunOptions = {
      session?: { addItems: (items: unknown[]) => Promise<void> };
    };
    orchestratorMocks.agentsRun
      .mockImplementationOnce((async (
        _agent: unknown,
        input: unknown[],
        options: RunOptions,
      ) => {
        await options.session?.addItems([input[0]]);
        throw rateLimitError();
      }) as never)
      .mockImplementationOnce((async (
        _agent: unknown,
        input: unknown[],
        options: RunOptions,
      ) => {
        await options.session?.addItems([input[0]]);
        return {
          completed: Promise.resolve(),
          finalOutput: "Keep tomorrow easy.",
          output: [],
          state: { usage: undefined },
          async *[Symbol.asyncIterator](): AsyncGenerator<
            AgentEvent,
            void,
            unknown
          > {
            await Promise.resolve();
            yield {
              type: "raw_model_stream_event",
              data: {
                type: "output_text_delta",
                delta: "Keep tomorrow easy.",
              },
            };
          },
        };
      }) as never);

    const response = await streamCoachTurn({
      accessToken: "token-1",
      baseUrl: "http://localhost",
      context: athleteContextFixture,
      messages: messages(),
      useDurableSession: true,
    });
    await response.text();

    // The durable session must actually have been built for this assertion to
    // mean anything; without it the run is stateless and every count below is
    // trivially zero.
    expect(orchestratorMocks.agentsRun).toHaveBeenCalledTimes(2);
    expect(state.items).toHaveLength(1);
    const putBodies = fetchMock.mock.calls
      .filter(
        ([url, init]) =>
          String(url) === "http://localhost/api/chat/model-state" &&
          init?.method === "PUT",
      )
      .map(
        ([, init]) => JSON.parse(String(init?.body)) as { items: unknown[] },
      );
    expect(putBodies.map((body) => body.items.length)).toEqual([1, 0, 1]);
  });

  it("reports completed tool work instead of the error message when max turns is exceeded", async () => {
    // Sentry 7633993901: 12 process_uploaded_file calls ran and 11 succeeded,
    // then the runner threw MaxTurnsExceededError. The throw skipped both the
    // acknowledgement follow-up and the deterministic fallback, so the athlete
    // saw "Coach is unavailable" and every processed file was discarded.
    const maxTurns = new orchestratorMocks.MaxTurnsExceededError(
      "Max turns (4) exceeded",
    );
    // Mirrors StreamedRunResult._raiseError (@openai/agents-core result.js:252):
    // it errors the readable controller *and* rejects `completed`, then attaches
    // its own catch so the rejection is already observed. Reproducing all three
    // matters — the orchestrator swallows the iterator throw and never awaits
    // `completed`, so an unguarded rejection here would be unhandled. It isn't,
    // because the SDK guards it at the source.
    const completed = Promise.reject(maxTurns);
    completed.catch(() => {});
    const leadOutput = [{ role: "assistant", content: "processed 11 files" }];
    orchestratorMocks.agentsRun.mockImplementationOnce(() =>
      Promise.resolve({
        completed,
        finalOutput: "",
        output: leadOutput,
        state: { usage: undefined },
        *[Symbol.asyncIterator](): Generator<AgentEvent, void, unknown> {
          // A tool ran to completion before the runner hit the turn limit —
          // this is what makes `ranTool` true and routes the salvage through
          // the acknowledgement follow-up rather than the generic fallback.
          yield {
            type: "run_item_stream_event",
            name: "tool_called",
            item: {
              rawItem: {
                callId: "call-1",
                name: "process_uploaded_file",
                arguments: "{}",
              },
            },
          } as unknown as AgentEvent;
          throw maxTurns;
        },
      }),
    );
    // The acknowledgement follow-up is the second `run` call; it summarises the
    // lead's completed tool work.
    orchestratorMocks.runEventSequences.push([
      {
        type: "raw_model_stream_event",
        data: {
          type: "output_text_delta",
          delta: "I processed 11 files from your upload.",
        },
      } as unknown as AgentEvent,
    ]);
    const fetchMock = vi.fn(() =>
      Promise.resolve(new Response("{}", { status: 200 })),
    );
    globalThis.fetch = fetchMock as unknown as typeof fetch;

    const response = await streamCoachTurn({
      accessToken: "token-1",
      baseUrl: "http://localhost",
      context: athleteContextFixture,
      messages: messages(),
      streamErrorMessage: "Coach is unavailable right now. Please try again.",
    });

    await response.text();

    const persistCall = (
      fetchMock.mock.calls as unknown as Array<
        [RequestInfo | URL, RequestInit?]
      >
    ).find(([url]) => String(url).endsWith("/api/chat/messages"));
    const body = JSON.parse(String(persistCall?.[1]?.body)) as {
      parts: Array<Record<string, unknown>>;
    };
    const text = body.parts
      .filter((part) => part["type"] === "text")
      .map((part) => String(part["text"]))
      .join(" ");

    expect(text).not.toContain("Coach is unavailable");
    expect(text).toContain("I processed 11 files from your upload.");
    // The follow-up must be handed the lead's completed output so the salvaged
    // tool work is what gets summarised.
    expect(orchestratorMocks.agentsRun).toHaveBeenCalledTimes(2);
    const followupCall = (
      orchestratorMocks.agentsRun.mock.calls as unknown as unknown[][]
    )[1];
    expect(followupCall?.[1]).toEqual(leadOutput);
    // The tool-round budget should make this unreachable, so reaching it is an
    // error — reported under its own fingerprint, apart from pre-budget events.
    expect(sentryMocks.captureException).toHaveBeenCalledWith(
      maxTurns,
      expect.objectContaining({
        fingerprint: ["coach-max-turns-salvaged"],
        level: "error",
        tags: { subsystem: "coach-max-turns" },
      }),
    );
  });

  it("still propagates non-max-turns errors from the lead run", async () => {
    // The error has to surface from the streamed result, not from `run` itself:
    // only that path reaches the try/catch that swallows MaxTurnsExceededError,
    // so this is what proves every other error is still rethrown.
    const generic = new Error("rate limit");
    const completed = Promise.reject(generic);
    completed.catch(() => {});
    orchestratorMocks.agentsRun.mockImplementationOnce(() =>
      Promise.resolve({
        completed,
        finalOutput: "",
        output: [],
        state: { usage: undefined },
        // This test intentionally throws before the iterator can yield any values.
        // eslint-disable-next-line require-yield
        *[Symbol.asyncIterator](): Generator<AgentEvent, void, unknown> {
          throw generic;
        },
      }),
    );
    const fetchMock = vi.fn(() =>
      Promise.resolve(new Response("{}", { status: 200 })),
    );
    globalThis.fetch = fetchMock as unknown as typeof fetch;

    const response = await streamCoachTurn({
      accessToken: "token-1",
      baseUrl: "http://localhost",
      context: athleteContextFixture,
      messages: messages(),
      streamErrorMessage: "Coach is unavailable right now. Please try again.",
    });

    await response.text();

    const persistCall = (
      fetchMock.mock.calls as unknown as Array<
        [RequestInfo | URL, RequestInit?]
      >
    ).find(([url]) => String(url).endsWith("/api/chat/messages"));
    expect(String(persistCall?.[1]?.body)).toContain("Coach is unavailable");
  });

  it("degrades to a run without Tavily when its setup fails", async () => {
    const outage = new Error("tavily unreachable");
    tavilyMocks.connect.mockRejectedValueOnce(outage);
    tavilyMocks.close.mockRejectedValueOnce(new Error("never connected"));
    const fetchMock = vi.fn(() =>
      Promise.resolve(new Response("{}", { status: 200 })),
    );
    globalThis.fetch = fetchMock as unknown as typeof fetch;

    const response = await streamCoachTurn({
      accessToken: "token-1",
      baseUrl: "http://localhost",
      context: athleteContextFixture,
      messages: messages(),
      streamErrorMessage: "Coach is unavailable right now. Please try again.",
      tavilyMcpUrl: "https://tavily.example/mcp",
    });

    await response.text();

    expect(orchestratorMocks.agentsRun).toHaveBeenCalled();
    expect(sentryMocks.captureException).toHaveBeenCalledWith(
      outage,
      expect.objectContaining({
        tags: { subsystem: "tavily-setup", degrading: "true" },
      }),
    );
    // A failing close in the finally block must not undo the degraded success.
    const persistCall = (
      fetchMock.mock.calls as unknown as Array<
        [RequestInfo | URL, RequestInit?]
      >
    ).find(([url]) => String(url).endsWith("/api/chat/messages"));
    expect(persistCall).toBeDefined();
    expect(String(persistCall?.[1]?.body)).not.toContain(
      "Coach is unavailable",
    );
  });

  it("routes turn logs through an injected logger instead of Sentry", async () => {
    tavilyMocks.connect.mockRejectedValueOnce(new Error("tavily unreachable"));
    tavilyMocks.close.mockRejectedValueOnce(new Error("never connected"));
    const logger = {
      debug: vi.fn(),
      error: vi.fn(),
      info: vi.fn(),
      warn: vi.fn(),
    };

    const response = await streamCoachTurn({
      accessToken: "token-1",
      baseUrl: "http://localhost",
      context: athleteContextFixture,
      logger,
      messages: messages(),
      tavilyMcpUrl: "https://tavily.example/mcp",
    });
    await response.text();

    expect(logger.warn).toHaveBeenCalledWith(
      "coach: Tavily setup failed; continuing without it",
      {
        elapsedMs: expect.any(Number) as number,
        error: { message: "tavily unreachable", name: "Error" },
      },
    );
    expect(logger.warn).toHaveBeenCalledWith("coach: Tavily close failed", {
      error: { message: "never connected", name: "Error" },
    });
    expect(logger.info).toHaveBeenCalledWith("coach turn complete", {
      textStarted: true,
      user_id: "athlete-1",
    });
    // Modules outside #267's scope (e.g. agent-stream) still log to Sentry
    // directly, so only the orchestrator's own lines are asserted absent.
    expect(sentryMocks.logger.warn).not.toHaveBeenCalled();
    expect(sentryMocks.logger.info).not.toHaveBeenCalledWith(
      "coach turn complete",
      expect.anything(),
    );
  });

  it("logs the transport cause the SDK drops from a Tavily setup failure, key redacted", async () => {
    const apiKey = "tvly-test-secret-674";
    const tavilyUrl = `https://mcp.tavily.com/mcp/?tavilyApiKey=${apiKey}`;
    globalThis.fetch = vi.fn((input: RequestInfo | URL) =>
      String(input).startsWith("https://mcp.tavily.com/")
        ? Promise.reject(
            new TypeError(`fetch failed for ${String(input)}`, {
              cause: Object.assign(
                new Error("getaddrinfo ENOTFOUND mcp.tavily.com"),
                { code: "ENOTFOUND" },
              ),
            }),
          )
        : Promise.resolve(new Response("{}", { status: 200 })),
    ) as unknown as typeof fetch;
    // As the SDK does for a URL with a query string: the transport error is
    // replaced by a summary that has no cause.
    tavilyMocks.connect.mockImplementationOnce(async () => {
      const options = tavilyMocks.options;
      try {
        await options?.fetch?.(options.url, { method: "POST" });
      } catch {
        const sanitized = new Error(
          "MCP streamable HTTP connect failed for https://mcp.tavily.com/mcp/; configured endpoint credentials were redacted.",
        );
        sanitized.name = "MCPTransportError";
        throw sanitized;
      }
    });
    const logger = {
      debug: vi.fn(),
      error: vi.fn(),
      info: vi.fn(),
      warn: vi.fn(),
    };

    const response = await streamCoachTurn({
      accessToken: "token-1",
      baseUrl: "http://localhost",
      context: athleteContextFixture,
      logger,
      messages: messages(),
      tavilyMcpUrl: tavilyUrl,
    });
    await response.text();

    expect(tavilyMocks.options?.url).toBe(tavilyUrl);
    expect(logger.warn).toHaveBeenCalledWith(
      "coach: Tavily setup failed; continuing without it",
      {
        elapsedMs: expect.any(Number) as number,
        error: {
          cause: {
            cause: {
              code: "ENOTFOUND",
              message: "getaddrinfo ENOTFOUND mcp.tavily.com",
              name: "Error",
            },
            message: "fetch failed for https://mcp.tavily.com/mcp/?[redacted]",
            name: "TypeError",
          },
          message:
            "MCP streamable HTTP connect failed for https://mcp.tavily.com/mcp/; configured endpoint credentials were redacted.",
          name: "MCPTransportError",
        },
      },
    );
    expect(JSON.stringify(logger.warn.mock.calls)).not.toContain(apiKey);
  });

  it("bounds a partial cold seed to the compaction token threshold", async () => {
    const historyMessages = Array.from({ length: 60 }, (_, index) => ({
      attachments: [],
      created_at: "2026-12-11T12:00:00Z",
      metadata: {},
      thread_id: "thread-1",
      user_id: "athlete-1",
      id: `history-${index}`,
      parts: [{ type: "text", text: "x".repeat(20_000) }],
      role: index % 2 === 0 ? "user" : "assistant",
    }));
    const fetchMock = vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url === "http://localhost/api/chat/model-state/lease") {
        if (init?.method === "POST") {
          return Promise.resolve(
            new Response(
              JSON.stringify({
                thread_id: "thread-1",
                version: 1,
                items: [],
                coaching_memory: [],
                compaction_metadata: {},
              }),
              { status: 200 },
            ),
          );
        }
        return Promise.resolve(new Response("{}", { status: 200 }));
      }
      if (url === "http://localhost/api/chat/model-state") {
        if (init?.method === "PUT") {
          const body = JSON.parse(String(init.body)) as {
            items: unknown[];
          };
          return Promise.resolve(
            new Response(
              JSON.stringify({
                thread_id: "thread-1",
                version: 2,
                items: body.items,
                coaching_memory: [],
                compaction_metadata: {},
              }),
              { status: 200 },
            ),
          );
        }
        return Promise.resolve(
          new Response(
            JSON.stringify({
              thread_id: "thread-1",
              version: 1,
              items: [],
              coaching_memory: [],
              compaction_metadata: {},
            }),
            { status: 200 },
          ),
        );
      }
      if (url === "http://localhost/api/chat/messages?limit=100") {
        return Promise.resolve(
          new Response(
            JSON.stringify({ messages: historyMessages, next_cursor: null }),
            { status: 200 },
          ),
        );
      }
      if (url === "http://localhost/api/chat/messages") {
        return Promise.resolve(new Response("{}", { status: 200 }));
      }
      return Promise.reject(new Error(`Unexpected fetch to ${url}`));
    });
    globalThis.fetch = fetchMock as unknown as typeof fetch;

    const response = await streamCoachTurn({
      accessToken: "token-1",
      baseUrl: "http://localhost",
      context: athleteContextFixture,
      messages: messages(),
      useDurableSession: true,
    });
    await response.text();

    const modelStatePut = fetchMock.mock.calls.find(
      ([url, init]) =>
        String(url) === "http://localhost/api/chat/model-state" &&
        init?.method === "PUT",
    );
    const modelStatePutBody = modelStatePut?.[1]?.body;
    expect(modelStatePutBody).toEqual(expect.any(String));
    const body = JSON.parse(String(modelStatePutBody)) as {
      items: unknown[];
    };
    expect(body.items.length).toBeGreaterThan(0);
    expect(body.items.length).toBeLessThan(historyMessages.length);
    // The seed is stored history only. The lead-coach system prompt plus tool
    // definitions measure ~10.4k tokens and land on top of it before the athlete's
    // message, while planCompaction's size trigger fires at >= DEFAULT_AUTO_COMPACT_TOKENS.
    // So "at or under the threshold" is not enough — the seed has to leave at least
    // that overhead as headroom, or a fresh session compacts on its very first turn.
    const PER_TURN_OVERHEAD_TOKENS = 10_400;
    expect(
      estimateStoredContext(body.items as AgentInputItem[]),
    ).toBeLessThanOrEqual(
      DEFAULT_AUTO_COMPACT_TOKENS - PER_TURN_OVERHEAD_TOKENS,
    );
  });
});

describe("streamCoachTurn durable-session leases", () => {
  it("releases a durable-session lease when the acquired lease response has malformed JSON", async () => {
    const fetchMock = vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url === "http://localhost/api/chat/model-state/lease") {
        if (init?.method === "POST") {
          return Promise.resolve(new Response("{", { status: 200 }));
        }
        return Promise.resolve(new Response("{}", { status: 200 }));
      }
      if (url === "http://localhost/api/chat/messages") {
        return Promise.resolve(new Response("{}", { status: 200 }));
      }
      return Promise.reject(new Error(`Unexpected fetch to ${url}`));
    });
    globalThis.fetch = fetchMock as unknown as typeof fetch;

    const response = await streamCoachTurn({
      accessToken: "token-1",
      baseUrl: "http://localhost",
      context: athleteContextFixture,
      messages: messages(),
      useDurableSession: true,
    });
    await response.text();

    expect(fetchMock).toHaveBeenCalledWith(
      "http://localhost/api/chat/model-state/lease",
      expect.objectContaining({
        body: expect.stringContaining('"lease_id"'),
        method: "DELETE",
      }),
    );
  });

  it("does not fall back to stateless execution when another turn owns the lease", async () => {
    const fetchMock = vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (
        url === "http://localhost/api/chat/model-state/lease" &&
        init?.method === "POST"
      ) {
        return Promise.resolve(new Response("conflict", { status: 409 }));
      }
      if (url === "http://localhost/api/chat/messages") {
        return Promise.resolve(new Response("{}", { status: 200 }));
      }
      return Promise.reject(new Error(`Unexpected fetch to ${url}`));
    });
    globalThis.fetch = fetchMock as unknown as typeof fetch;

    const response = await streamCoachTurn({
      accessToken: "token-1",
      baseUrl: "http://localhost",
      context: athleteContextFixture,
      messages: messages(),
      useDurableSession: true,
    });
    await response.text();

    expect(orchestratorMocks.agentsRun).not.toHaveBeenCalled();
    expect(fetchMock).not.toHaveBeenCalledWith(
      "http://localhost/api/chat/model-state/lease",
      expect.objectContaining({ method: "DELETE" }),
    );
  });
});

describe("streamCoachTurn durable-session setup degradation", () => {
  // Issue #408: durable-session setup is an optimisation. Lease acquisition
  // already degraded to a stateless turn on failure, but every step after it
  // killed the turn, so a transient 5xx reached the athlete as
  // "Coach is unavailable". Each case below asserts the turn still reaches the
  // model rather than the stream error path.
  type DegradingDurableOptions = {
    modelStateStatus?: number;
    modelStateWriteStatus?: number;
    acceptWrites?: boolean;
    transcriptStatus?: number;
    storedItems?: unknown[];
    historyMessages?: ChatMessage[];
    onModelStateRead?: () => void;
  };

  function modelStateResponse(
    options: DegradingDurableOptions,
    init?: RequestInit,
  ): Response {
    if (init?.method === "PUT" && options.modelStateWriteStatus !== undefined) {
      return new Response("write rejected", {
        status: options.modelStateWriteStatus,
      });
    }
    if (init?.method === "PUT" && options.acceptWrites) {
      options.storedItems = (
        JSON.parse(String(init.body)) as { items: unknown[] }
      ).items;
    }
    options.onModelStateRead?.();
    if (options.modelStateStatus !== undefined) {
      return new Response("upstream failure", {
        status: options.modelStateStatus,
      });
    }
    return new Response(
      JSON.stringify({
        thread_id: "thread-1",
        version: 1,
        items: options.storedItems ?? [],
        coaching_memory: [],
        compaction_metadata: {},
      }),
      { status: 200 },
    );
  }

  function transcriptResponse(options: DegradingDurableOptions): Response {
    if (options.transcriptStatus !== undefined) {
      return new Response("upstream failure", {
        status: options.transcriptStatus,
      });
    }
    return new Response(
      JSON.stringify({
        messages: options.historyMessages ?? [],
        next_cursor: null,
      }),
      { status: 200 },
    );
  }

  function degradingDurableFetch(
    options: DegradingDurableOptions,
  ): ReturnType<typeof vi.fn<typeof fetch>> {
    return vi.fn<typeof fetch>((input, init) => {
      const url = String(input);
      if (url === "http://localhost/api/chat/model-state/lease") {
        return Promise.resolve(
          new Response(JSON.stringify({ thread_id: "thread-1" }), {
            status: 200,
          }),
        );
      }
      if (url === "http://localhost/api/chat/model-state") {
        return Promise.resolve(modelStateResponse(options, init));
      }
      if (url === "http://localhost/api/chat/messages?limit=100") {
        return Promise.resolve(transcriptResponse(options));
      }
      if (url === "http://localhost/api/chat/messages") {
        return Promise.resolve(new Response("{}", { status: 200 }));
      }
      return Promise.reject(new Error(`Unexpected fetch to ${url}`));
    });
  }

  async function runDurableTurn(
    fetchMock: ReturnType<typeof degradingDurableFetch>,
    signal?: AbortSignal,
  ): Promise<string> {
    globalThis.fetch = fetchMock as unknown as typeof fetch;
    const response = await streamCoachTurn({
      accessToken: "token-1",
      baseUrl: "http://localhost",
      context: athleteContextFixture,
      messages: messages(),
      ...(signal ? { signal } : {}),
      useDurableSession: true,
    });
    return response.text();
  }

  const needsCompaction: AgentInputItem[] = [
    { role: "user", content: "History ".repeat(32_000) },
    { role: "user", content: "Recent question" },
  ];

  it("degrades to stateless when required pre-run compaction fails", async () => {
    const storedItems = needsCompaction;
    const body = await runDurableTurn(degradingDurableFetch({ storedItems }));

    expect(orchestratorMocks.compact).toHaveBeenCalledTimes(1);
    expect(orchestratorMocks.agentsRun).toHaveBeenCalledWith(
      expect.anything(),
      expect.any(Array),
      expect.not.objectContaining({ session: expect.anything() }),
    );
    expect(body).not.toContain("Coach is unavailable");
    expect(sentryMocks.captureException).toHaveBeenCalledWith(
      expect.any(Error),
      expect.objectContaining({
        tags: expect.objectContaining({ step: "compact" }),
      }),
    );
  });

  it("degrades to a stateless turn when the model state is unreadable", async () => {
    const body = await runDurableTurn(
      degradingDurableFetch({ modelStateStatus: 503 }),
    );

    expect(orchestratorMocks.agentsRun).toHaveBeenCalled();
    expect(body).not.toContain("Coach is unavailable");
  });

  it("degrades to a stateless turn when the transcript cannot be fetched", async () => {
    const body = await runDurableTurn(
      degradingDurableFetch({ transcriptStatus: 503 }),
    );

    expect(orchestratorMocks.agentsRun).toHaveBeenCalled();
    expect(body).not.toContain("Coach is unavailable");
  });

  it.each(["accepts", "rejects"])(
    "finishes the reply and releases the lease when the deferred scheduler %s a task",
    async (scheduling) => {
      const fetchMock = degradingDurableFetch({
        storedItems: needsCompaction.slice(1),
        acceptWrites: true,
      });
      globalThis.fetch = fetchMock as unknown as typeof fetch;
      orchestratorMocks.agentsRun.mockImplementationOnce(
        async (...args: unknown[]) => {
          const { session } = args[2] as { session: SupabaseAgentSession };
          await session.addItems(needsCompaction);
          return orchestratorMocks.makeRun();
        },
      );
      let finish: (() => Promise<void>) | undefined;
      const response = streamCoachTurn({
        accessToken: "token-1",
        baseUrl: "http://localhost",
        context: athleteContextFixture,
        messages: messages(),
        leaseId: "lease-1",
        useDurableSession: true,
        deferTurnCompletion: (task) => {
          if (scheduling === "rejects")
            throw new Error("Cleanup already started");
          finish = task;
        },
      });
      const body = await response.text();
      expect(body).toContain('"finishReason":"stop"');
      expect(body).not.toContain('"type":"error"');
      expect(orchestratorMocks.compact).not.toHaveBeenCalled();
      const replyWrite = fetchMock.mock.calls.find(
        ([url, init]) =>
          String(url) === "http://localhost/api/chat/messages" &&
          init?.method === "POST",
      );
      expect(JSON.parse(String(replyWrite?.[1]?.body))).toMatchObject({
        role: "assistant",
        metadata: {
          finish_reason: "stop",
          turn_id:
            "62347e78440f09d723a76daa7b7f9302d5308d46dea28d67628bee7247a42812",
        },
      });
      const leaseUrl = "http://localhost/api/chat/model-state/lease";
      if (scheduling === "accepts") {
        expect(finish).toBeDefined();
        expect(fetchMock).not.toHaveBeenCalledWith(
          leaseUrl,
          expect.objectContaining({ method: "DELETE" }),
        );
        await finish?.();
        expect(orchestratorMocks.compact).toHaveBeenCalledOnce();
      } else {
        expect(finish).toBeUndefined();
      }
      expect(fetchMock).toHaveBeenCalledWith(
        leaseUrl,
        expect.objectContaining({ method: "DELETE" }),
      );
      expect(sentryMocks.captureException).toHaveBeenCalledWith(
        expect.any(Error),
        {
          tags: { subsystem: "post-turn-compaction" },
        },
      );
    },
  );

  it("skips pre-run compaction that cannot shrink an oversized window", async () => {
    // One large unfinished turn has no valid cut point.
    const body = await runDurableTurn(
      degradingDurableFetch({
        storedItems: [
          {
            role: "user",
            content: [{ type: "input_text", text: "x".repeat(1_100_000) }],
          },
        ],
      }),
    );

    expect(orchestratorMocks.compact).not.toHaveBeenCalled();
    expect(orchestratorMocks.agentsRun).toHaveBeenCalledWith(
      expect.anything(),
      expect.any(Array),
      expect.objectContaining({ session: expect.anything() }),
    );
    expect(sentryMocks.captureException).not.toHaveBeenCalled();
    expect(body).not.toContain("Coach is unavailable");
  });

  function contextOverflowError(): Error {
    return Object.assign(
      new Error("Your input exceeds the context window of this model."),
      { status: 400, code: "context_length_exceeded" },
    );
  }

  const oversizedUserWindow = [
    {
      role: "user",
      content: [{ type: "input_text", text: "x".repeat(1_100_000) }],
    },
  ];

  it("retries the lead once without stored history when it exceeds the context window", async () => {
    // A skipped or successful no-op compaction cannot guarantee the window
    // fits. Before the progress guard, only a failing compact request reached
    // the stateless fallback; the lead now recovers on its own.
    orchestratorMocks.agentsRun.mockRejectedValueOnce(contextOverflowError());

    const body = await runDurableTurn(
      degradingDurableFetch({ storedItems: oversizedUserWindow }),
    );

    expect(orchestratorMocks.agentsRun).toHaveBeenCalledTimes(2);
    expect(orchestratorMocks.agentsRun).toHaveBeenNthCalledWith(
      1,
      expect.anything(),
      expect.any(Array),
      expect.objectContaining({ session: expect.anything() }),
    );
    expect(orchestratorMocks.agentsRun).toHaveBeenNthCalledWith(
      2,
      expect.anything(),
      expect.any(Array),
      expect.not.objectContaining({ session: expect.anything() }),
    );
    const leadModels = orchestratorMocks.agentConfigs
      .filter((config) => config["name"] === "Lead coach")
      .map((config) => config["model"]);
    expect(leadModels).toEqual(["gpt-6-luna", "gpt-6-luna"]);
    expect(sentryMocks.captureException).toHaveBeenCalledWith(
      expect.any(Error),
      expect.objectContaining({
        tags: expect.objectContaining({ subsystem: "lead-context-overflow" }),
      }),
    );
    expect(body).toContain("Keep tomorrow easy.");
  });

  it("does not retry a context-window failure more than once", async () => {
    orchestratorMocks.agentsRun
      .mockRejectedValueOnce(contextOverflowError())
      .mockRejectedValueOnce(contextOverflowError());

    await runDurableTurn(
      degradingDurableFetch({ storedItems: oversizedUserWindow }),
    );

    expect(orchestratorMocks.agentsRun).toHaveBeenCalledTimes(2);
  });

  it("does not degrade to stateless execution when the turn is aborted during setup", async () => {
    const controller = new AbortController();
    await runDurableTurn(
      degradingDurableFetch({
        modelStateStatus: 503,
        onModelStateRead: () => controller.abort(),
      }),
      controller.signal,
    );

    expect(orchestratorMocks.agentsRun).not.toHaveBeenCalled();
  });

  // One older message so seeding actually writes (`addItems` → PUT model-state);
  // it must not be in the current turn or `initializeSessionFromTranscript`
  // filters it out and seeds nothing.
  function priorHistoryMessages(): ChatMessage[] {
    return [
      {
        attachments: [],
        created_at: "2026-12-11T12:00:00Z",
        metadata: {},
        thread_id: "thread-1",
        user_id: "athlete-1",
        id: "0f1e2d3c-4b5a-4968-8776-655443332211",
        parts: [{ text: "Yesterday's ride felt easy.", type: "text" }],
        role: "user",
      },
    ];
  }

  it("does not degrade to stateless execution when a durable setup write hits a lease conflict", async () => {
    // A 409 survives the CAS retries only when the lease check itself rejects
    // the write — another turn owns this chat's durable state, so this turn
    // must end rather than carry on statelessly.
    await runDurableTurn(
      degradingDurableFetch({
        historyMessages: priorHistoryMessages(),
        modelStateWriteStatus: 409,
      }),
    );

    expect(orchestratorMocks.agentsRun).not.toHaveBeenCalled();
  });

  it("degrades to a stateless turn when a durable setup write fails for a non-conflict reason", async () => {
    const body = await runDurableTurn(
      degradingDurableFetch({
        historyMessages: priorHistoryMessages(),
        modelStateWriteStatus: 503,
      }),
    );

    expect(orchestratorMocks.agentsRun).toHaveBeenCalled();
    expect(body).not.toContain("Coach is unavailable");
  });

  it("passes an abort signal to durable pre-run fetches", async () => {
    const controller = new AbortController();
    let leaseSignal: AbortSignal | undefined;
    let historySignal: AbortSignal | undefined;
    const fetchMock = vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url === "http://localhost/api/chat/model-state/lease") {
        if (init?.method === "POST") {
          leaseSignal = init.signal ?? undefined;
          return Promise.resolve(
            new Response(
              JSON.stringify({
                thread_id: "thread-1",
                version: 1,
                items: [],
                coaching_memory: [],
                compaction_metadata: {},
              }),
              { status: 200 },
            ),
          );
        }
        return Promise.resolve(new Response("{}", { status: 200 }));
      }
      if (url === "http://localhost/api/chat/model-state") {
        return Promise.resolve(
          new Response(
            JSON.stringify({
              thread_id: "thread-1",
              version: 1,
              items: [],
              coaching_memory: [],
              compaction_metadata: {},
            }),
            { status: 200 },
          ),
        );
      }
      if (url === "http://localhost/api/chat/messages?limit=100") {
        historySignal = init?.signal ?? undefined;
        return Promise.resolve(
          new Response(JSON.stringify({ messages: [], next_cursor: null }), {
            status: 200,
          }),
        );
      }
      if (url === "http://localhost/api/chat/messages") {
        return Promise.resolve(new Response("{}", { status: 200 }));
      }
      return Promise.reject(new Error(`Unexpected fetch to ${url}`));
    });
    globalThis.fetch = fetchMock as unknown as typeof fetch;

    const response = await streamCoachTurn({
      accessToken: "token-1",
      baseUrl: "http://localhost",
      context: athleteContextFixture,
      messages: messages(),
      signal: controller.signal,
      useDurableSession: true,
    });
    await response.text();

    expect(leaseSignal).toBeInstanceOf(AbortSignal);
    expect(historySignal).toBeInstanceOf(AbortSignal);
    controller.abort();
    expect(leaseSignal?.aborted).toBe(true);
    expect(historySignal?.aborted).toBe(true);
  });
});

describe("streamCoachTurn specialist delegation and lease renewal", () => {
  it("degrades to lead-only when runSpecialists rejects", async () => {
    // runSpecialists() itself handles per-specialist failures internally
    // (see lib/agent/specialists.ts) and should never reject in practice,
    // but if it somehow does, the turn must still survive and run the lead
    // coach rather than killing the turn and surfacing an empty assistant
    // bubble.
    vi.mocked(runSpecialists).mockRejectedValueOnce(
      new Error("Specialist run crashed unexpectedly"),
    );

    const response = await streamCoachTurn({
      accessToken: "token-1",
      baseUrl: "http://localhost",
      context: athleteContextFixture,
      messages: messages(),
    });

    // Turn survives: lead coach still runs and streams a response.
    await expect(response.text()).resolves.toContain("Keep tomorrow easy.");
    expect(orchestratorMocks.agentsRun).toHaveBeenCalled();
    expect(
      orchestratorMocks.agentConfigs.find(
        (config) => config["name"] === "Lead coach",
      ),
    ).toBeDefined();
  });

  it("passes the specialist reports runSpecialists returns through to the lead coach prompt", async () => {
    // runSpecialists() is trusted to return already-valid reports (schema
    // validation and per-specialist repair happen inside it), so the
    // orchestrator should pass them through to buildLeadCoachPrompt as-is.
    vi.mocked(runSpecialists).mockResolvedValueOnce([
      {
        confidence: "low",
        proposedUpdates: [],
        role: "workout",
        risks: [],
        summary: "Recalibrate thresholds.",
      },
    ] as unknown as Awaited<ReturnType<typeof runSpecialists>>);

    const response = await streamCoachTurn({
      accessToken: "token-1",
      baseUrl: "http://localhost",
      context: athleteContextFixture,
      messages: messages(),
    });

    await expect(response.text()).resolves.toContain("Keep tomorrow easy.");
    // buildLeadCoachPrompt is mocked to a static string in this file, so
    // assert on what it was called with rather than the rendered prompt.
    const reportsPassedToLeadCoach =
      vi.mocked(buildLeadCoachPrompt).mock.calls[0]?.[1];
    expect(reportsPassedToLeadCoach).toEqual([
      expect.objectContaining({ summary: "Recalibrate thresholds." }),
    ]);
  });

  it("no longer validates runSpecialists' return value against a schema before use", async () => {
    // Regression guard: the orchestrator used to run
    // specialistReportsSchema.parse() over runSpecialists' return value and
    // would throw (degrading to lead-only) on any malformed report. That
    // validation moved inside runSpecialists itself (see specialists.ts),
    // so the orchestrator must now trust and forward whatever array
    // runSpecialists resolves with, even a structurally invalid one, rather
    // than re-validating or discarding it.
    const malformedReports = [{ notAValidSpecialistReportShape: true }];
    vi.mocked(runSpecialists).mockResolvedValueOnce(
      malformedReports as unknown as Awaited<ReturnType<typeof runSpecialists>>,
    );

    const response = await streamCoachTurn({
      accessToken: "token-1",
      baseUrl: "http://localhost",
      context: athleteContextFixture,
      messages: messages(),
    });

    // The turn does not throw or degrade to an empty reports list — the
    // malformed value is passed straight through.
    await expect(response.text()).resolves.toContain("Keep tomorrow easy.");
    const reportsPassedToLeadCoach =
      vi.mocked(buildLeadCoachPrompt).mock.calls[0]?.[1];
    expect(reportsPassedToLeadCoach).toEqual(malformedReports);
  });

  it("aborts the run and skips release when a lease renewal reports the lease was lost (409)", async () => {
    vi.useFakeTimers();
    try {
      const renewCalls: Array<RequestInit | undefined> = [];
      const fetchMock = vi.fn(
        (input: RequestInfo | URL, init?: RequestInit) => {
          const url = String(input);
          if (url === "http://localhost/api/chat/model-state/lease") {
            if (init?.method === "PATCH") {
              renewCalls.push(init);
              return Promise.resolve(new Response("conflict", { status: 409 }));
            }
            return Promise.resolve(new Response("{}", { status: 200 }));
          }
          if (url === "http://localhost/api/chat/messages") {
            return Promise.resolve(new Response("{}", { status: 200 }));
          }
          return Promise.reject(new Error(`Unexpected fetch to ${url}`));
        },
      );
      globalThis.fetch = fetchMock as unknown as typeof fetch;

      // Simulate a lead-coach run that hangs (as a real streamed run would)
      // until the internal abort signal fires, then rejects — this is how
      // the real Runner behaves when its AbortSignal fires mid-stream.
      orchestratorMocks.agentsRun.mockImplementationOnce(
        (...args: unknown[]) => {
          const options = args[2] as { signal: AbortSignal };
          return Promise.resolve({
            completed: new Promise((_resolve, reject) => {
              options.signal.addEventListener("abort", () => {
                reject(new Error("run aborted: lease lost"));
              });
            }),
            state: { usage: undefined },
            [Symbol.asyncIterator]: () => ({
              next: (): Promise<IteratorResult<unknown>> =>
                Promise.resolve({ done: true, value: undefined }),
            }),
          }) as unknown as ReturnType<typeof orchestratorMocks.agentsRun>;
        },
      );

      const response = streamCoachTurn({
        accessToken: "token-1",
        acquiredLease: { thread_id: "thread-1" },
        baseUrl: "http://localhost",
        context: athleteContextFixture,
        leaseId: "lease-1",
        messages: messages(),
      });
      const textPromise = response.text();

      // Fire one lease-renewal tick; the mocked fetch answers it with 409.
      await vi.advanceTimersByTimeAsync(CHAT_TURN_LEASE_RENEW_INTERVAL_MS);

      const text = await textPromise;

      expect(renewCalls).toHaveLength(1);
      expect(text).toContain("Coach is unavailable");
      expect(fetchMock).not.toHaveBeenCalledWith(
        "http://localhost/api/chat/model-state/lease",
        expect.objectContaining({ method: "DELETE" }),
      );
    } finally {
      vi.useRealTimers();
    }
  });
});

describe("streamCoachTurn aborts during delegation and specialists", () => {
  function capturedSubsystems(): unknown[] {
    return sentryMocks.captureException.mock.calls.map(
      (call) =>
        (call as unknown[] as [unknown, { tags?: { subsystem?: string } }])[1]
          .tags?.subsystem,
    );
  }

  function warnMessages(): unknown[] {
    return sentryMocks.logger.warn.mock.calls.map(
      (call) => (call as unknown[])[0],
    );
  }

  async function runAbortableTurn(signal: AbortSignal): Promise<string> {
    const response = await streamCoachTurn({
      accessToken: "token-1",
      baseUrl: "http://localhost",
      context: athleteContextFixture,
      messages: messages(),
      signal,
    });
    return response.text();
  }

  it("hands the turn's signal to the delegation planner and specialists", async () => {
    const controller = new AbortController();

    await runAbortableTurn(controller.signal);

    const plannerSignal = vi.mocked(planSpecialistDelegation).mock.calls[0]?.[0]
      .signal;
    const specialistSignal =
      vi.mocked(runSpecialists).mock.calls[0]?.[0].signal;
    // The turn combines the request signal with its lease abort, so the
    // callee sees a derived signal that follows the request's.
    expect(plannerSignal).toBeInstanceOf(AbortSignal);
    expect(specialistSignal).toBe(plannerSignal);
    expect(plannerSignal?.aborted).toBe(false);
    controller.abort();
    expect(plannerSignal?.aborted).toBe(true);
  });

  it("ends the turn when it aborts during delegation planning", async () => {
    const controller = new AbortController();
    vi.mocked(planSpecialistDelegation).mockImplementationOnce(() => {
      controller.abort();
      return Promise.reject(new Error("The operation was aborted."));
    });

    await runAbortableTurn(controller.signal);

    expect(runSpecialists).not.toHaveBeenCalled();
    expect(orchestratorMocks.agentsRun).not.toHaveBeenCalled();
    expect(capturedSubsystems()).not.toContain("delegation-planner");
    expect(warnMessages()).not.toContain(
      "coach: delegation failed; continuing lead-only",
    );
  });

  it("ends the turn when it aborts during the specialist runs", async () => {
    const controller = new AbortController();
    vi.mocked(runSpecialists).mockImplementationOnce(() => {
      controller.abort();
      return Promise.reject(new Error("The operation was aborted."));
    });

    await runAbortableTurn(controller.signal);

    expect(orchestratorMocks.agentsRun).not.toHaveBeenCalled();
    expect(capturedSubsystems()).not.toContain("specialists");
    expect(warnMessages()).not.toContain(
      "coach: specialist run failed; continuing lead-only",
    );
  });

  it("still flushes a specialist 429 to the breaker when the turn aborts", async () => {
    const controller = new AbortController();
    vi.mocked(runSpecialists).mockImplementationOnce((options) => {
      options.onRateLimit?.(options.tier, rateLimitError());
      controller.abort();
      return Promise.reject(new Error("The operation was aborted."));
    });

    await runAbortableTurn(controller.signal);

    expect(modelCircuitBreaker.snapshot("gpt-6-luna")).toMatchObject({
      consecutiveFailures: 1,
    });
  });

  it("strips stored input_image payloads before delegation planning", async () => {
    let state = {
      thread_id: "thread-1",
      version: 1,
      items: [
        {
          type: "message",
          role: "user",
          content: [
            { type: "input_text", text: "Check screenshot" },
            {
              type: "input_image",
              image: "http://127.0.0.1:9000/users/u1/chart.png",
            },
          ],
        },
      ] as unknown[],
      coaching_memory: [],
      compaction_metadata: {},
    };
    globalThis.fetch = vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url === "http://localhost/api/chat/model-state/lease") {
        if (init?.method === "POST") {
          return Promise.resolve(
            new Response(JSON.stringify(state), { status: 200 }),
          );
        }
        return Promise.resolve(new Response("{}", { status: 200 }));
      }
      if (url === "http://localhost/api/chat/model-state") {
        if (init?.method === "PUT") {
          const body = JSON.parse(String(init.body)) as { items: unknown[] };
          state = { ...state, items: body.items, version: state.version + 1 };
        }
        return Promise.resolve(
          new Response(JSON.stringify(state), { status: 200 }),
        );
      }
      if (url === "http://localhost/api/chat/messages?limit=100") {
        return Promise.resolve(
          new Response(JSON.stringify({ messages: [], next_cursor: null }), {
            status: 200,
          }),
        );
      }
      if (url === "http://localhost/api/chat/messages") {
        return Promise.resolve(new Response("{}", { status: 200 }));
      }
      return Promise.reject(new Error(`Unexpected fetch to ${url}`));
    }) as unknown as typeof fetch;

    const response = streamCoachTurn({
      accessToken: "token-1",
      acquiredLease: { thread_id: "thread-1" },
      baseUrl: "http://localhost",
      context: athleteContextFixture,
      leaseId: "lease-1",
      messages: messages(),
      useDurableSession: true,
    });
    await response.text();

    const plannerArgs = vi.mocked(planSpecialistDelegation).mock.calls[0]?.[0];
    expect(plannerArgs?.recentHistory).toBeDefined();
    const serialized = JSON.stringify(plannerArgs?.recentHistory);
    expect(serialized).toContain("Check screenshot");
    expect(serialized).not.toContain("input_image");
    expect(serialized).not.toContain(
      "http://127.0.0.1:9000/users/u1/chart.png",
    );
  });

  it("hands durable coaching memory to the lead prompt and flags expired records for the planner", async () => {
    const identity = memoryRecord({
      id: "identity",
      statement: "Athlete's name is Maya and her pronouns are she/her.",
    });
    const trip = memoryRecord({
      id: "trip",
      category: "constraint",
      effectiveUntil: "2000-01-01",
    });
    const state = {
      thread_id: "thread-1",
      version: 1,
      items: [] as unknown[],
      coaching_memory: [identity, trip],
      compaction_metadata: {},
    };
    globalThis.fetch = vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url === "http://localhost/api/chat/model-state/lease") {
        return Promise.resolve(
          new Response(init?.method === "POST" ? JSON.stringify(state) : "{}", {
            status: 200,
          }),
        );
      }
      if (url === "http://localhost/api/chat/model-state") {
        return Promise.resolve(
          new Response(JSON.stringify(state), { status: 200 }),
        );
      }
      if (url === "http://localhost/api/chat/messages?limit=100") {
        return Promise.resolve(
          new Response(JSON.stringify({ messages: [], next_cursor: null }), {
            status: 200,
          }),
        );
      }
      if (url === "http://localhost/api/chat/messages") {
        return Promise.resolve(new Response("{}", { status: 200 }));
      }
      return Promise.reject(new Error(`Unexpected fetch to ${url}`));
    }) as unknown as typeof fetch;

    const response = streamCoachTurn({
      accessToken: "token-1",
      acquiredLease: { thread_id: "thread-1" },
      baseUrl: "http://localhost",
      context: athleteContextFixture,
      leaseId: "lease-1",
      messages: messages(),
      useDurableSession: true,
    });
    await response.text();

    expect(vi.mocked(buildLeadCoachPrompt).mock.calls[0]?.[2]).toEqual([
      identity,
      trip,
    ]);
    expect(
      vi.mocked(planSpecialistDelegation).mock.calls[0]?.[0].coachingMemory,
    ).toEqual([identity, { ...trip, expired: true }]);
  });
});
