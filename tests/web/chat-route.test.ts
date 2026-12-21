import * as Sentry from "@sentry/nextjs";
import { after } from "next/server";
import { afterEach, describe, expect, it, vi } from "vitest";

vi.mock("next/server", async (importOriginal) => {
  const actual = await importOriginal<typeof import("next/server")>();
  return { ...actual, after: vi.fn() };
});

vi.mock("@sentry/nextjs", () => ({
  flush: vi.fn().mockResolvedValue(true),
  logger: { debug: vi.fn(), info: vi.fn(), warn: vi.fn(), error: vi.fn() },
  captureException: vi.fn(),
  captureRequestError: vi.fn(),
}));

import { POST } from "../../app/api/chat/route";
import { createCoachTools } from "../../lib/agent/coach-tools";
import {
  appendImageExtractionsToMessages,
  convertUnsupportedFilePartsToText,
  selectMessagesForModel,
} from "../../lib/agent/message-context";
import { streamCoachTurn } from "../../lib/agent/orchestrator";

import { athleteContextFixture, dataChangesFixture } from "./agent-fixtures";

vi.mock("../../lib/agent/orchestrator", () => ({
  streamCoachTurn: vi.fn(() =>
    Promise.resolve(
      new Response("coach stream", {
        headers: { "content-type": "text/plain" },
        status: 200,
      }),
    ),
  ),
}));

const originalFetch = globalThis.fetch;
const originalVercelBypassSecret =
  process.env["VERCEL_AUTOMATION_BYPASS_SECRET"];
const originalTavilyApiKey = process.env["TAVILY_API_KEY"];

afterEach(() => {
  globalThis.fetch = originalFetch;
  if (originalVercelBypassSecret === undefined) {
    delete process.env["VERCEL_AUTOMATION_BYPASS_SECRET"];
  } else {
    process.env["VERCEL_AUTOMATION_BYPASS_SECRET"] = originalVercelBypassSecret;
  }
  if (originalTavilyApiKey === undefined) {
    delete process.env["TAVILY_API_KEY"];
  } else {
    process.env["TAVILY_API_KEY"] = originalTavilyApiKey;
  }
  vi.clearAllMocks();
});

describe("app/api/chat route", () => {
  it("passes the configured Tavily MCP URL to the Agents SDK orchestrator", async () => {
    process.env["TAVILY_API_KEY"] = "tavily-test-key";
    const fetchMock = vi.fn((url: RequestInfo | URL) => {
      if (String(url).endsWith("/api/oauth/browser-token")) {
        return Promise.resolve(
          new Response(
            JSON.stringify({ access_token: "token-1", user_id: "athlete-1" }),
            { status: 200 },
          ),
        );
      }
      return Promise.resolve(
        new Response(JSON.stringify(athleteContextFixture), { status: 200 }),
      );
    });
    globalThis.fetch = fetchMock as unknown as typeof fetch;

    await POST(
      new Request("http://localhost/api/chat", {
        body: JSON.stringify({ id: "thread-1", messages: [] }),
        headers: { cookie: "coach_browser_session=session-token" },
        method: "POST",
      }),
    );

    expect(streamCoachTurn).toHaveBeenCalledWith(
      expect.objectContaining({
        tavilyMcpUrl:
          "https://mcp.tavily.com/mcp/?tavilyApiKey=tavily-test-key",
      }),
    );
  });

  it("delegates authenticated chat turns to the orchestrator", async () => {
    const messages = [
      {
        id: "message-1",
        parts: [
          { text: "Can you adjust tomorrow's workout?", type: "text" as const },
        ],
        role: "user" as const,
      },
    ];
    const fetchMock = vi.fn((url: RequestInfo | URL) => {
      if (String(url).endsWith("/api/oauth/browser-token")) {
        return Promise.resolve(
          new Response(
            JSON.stringify({ access_token: "token-1", user_id: "athlete-1" }),
            {
              headers: { "content-type": "application/json" },
              status: 200,
            },
          ),
        );
      }

      return Promise.resolve(
        new Response(JSON.stringify(athleteContextFixture), {
          headers: { "content-type": "application/json" },
          status: 200,
        }),
      );
    });
    globalThis.fetch = fetchMock as unknown as typeof fetch;

    const response = await POST(
      new Request("http://localhost/api/chat", {
        body: JSON.stringify({ messages }),
        headers: { cookie: "coach_browser_session=session-token" },
        method: "POST",
      }),
    );

    expect(response.status).toBe(200);
    await expect(response.text()).resolves.toBe("coach stream");
    expect(streamCoachTurn).toHaveBeenCalledWith(
      expect.objectContaining({
        accessToken: "token-1",
        messages,
        messagesAreModelSelected: true,
      }),
    );
  });

  it.each([false, true])(
    "validates change context before model execution (malformed=%s)",
    async (malformed) => {
      const context = {
        ...athleteContextFixture,
        data_changes: malformed
          ? { ...dataChangesFixture, event_ids: ["invalid"] }
          : dataChangesFixture,
      };
      globalThis.fetch = vi.fn((url: RequestInfo | URL) =>
        Promise.resolve(
          Response.json(
            String(url).endsWith("/api/oauth/browser-token")
              ? { access_token: "token-1", user_id: "athlete-1" }
              : context,
          ),
        ),
      ) as unknown as typeof fetch;
      const response = await POST(
        new Request("http://localhost/api/chat", {
          method: "POST",
          headers: { cookie: "coach_browser_session=session-token" },
          body: JSON.stringify({ messages: [] }),
        }),
      );
      expect(response.status).toBe(malformed ? 503 : 200);
      if (malformed) {
        expect(streamCoachTurn).not.toHaveBeenCalled();
      } else {
        expect(streamCoachTurn).toHaveBeenCalledWith(
          expect.objectContaining({ context }),
        );
      }
    },
  );

  it("acquires the durable lease before loading athlete context", async () => {
    const requestedUrls: string[] = [];
    const fetchMock = vi.fn((url: RequestInfo | URL) => {
      const requestedUrl = String(url);
      requestedUrls.push(requestedUrl);
      if (requestedUrl.endsWith("/api/oauth/browser-token")) {
        return Promise.resolve(
          new Response(
            JSON.stringify({ access_token: "token-1", user_id: "athlete-1" }),
            { headers: { "content-type": "application/json" }, status: 200 },
          ),
        );
      }
      if (requestedUrl.endsWith("/api/chat/model-state/lease")) {
        return Promise.resolve(
          new Response(JSON.stringify({ thread_id: "thread-1" }), {
            headers: { "content-type": "application/json" },
            status: 200,
          }),
        );
      }
      return Promise.resolve(
        new Response(JSON.stringify(athleteContextFixture), {
          headers: { "content-type": "application/json" },
          status: 200,
        }),
      );
    });
    globalThis.fetch = fetchMock as unknown as typeof fetch;

    await POST(
      new Request("http://localhost/api/chat", {
        body: JSON.stringify({ messages: [] }),
        headers: { cookie: "coach_browser_session=session-token" },
        method: "POST",
      }),
    );

    const streamOptions = vi.mocked(streamCoachTurn).mock.calls.at(-1)?.[0];
    expect(streamOptions?.acquiredLease).toEqual({ thread_id: "thread-1" });
    expect(
      requestedUrls.indexOf("http://localhost/api/chat/model-state/lease"),
    ).toBeLessThan(
      requestedUrls.indexOf("http://localhost/api/engine/get-athlete-summary"),
    );
  });

  it.each([false, true])(
    "persists the latest user turn before streaming and rejects unrelated receipts (collision=%s)",
    async (collision) => {
      const canonicalId = "63ff9606-9158-43d7-a82b-d31ef9788b7d";
      const clientId = canonicalId.toUpperCase();
      const messages = [
        {
          id: "older-message",
          parts: [{ text: "Earlier reply", type: "text" as const }],
          role: "assistant" as const,
        },
        {
          id: clientId,
          parts: [{ text: "I train ~8 hours/week", type: "text" as const }],
          role: "user" as const,
        },
      ];
      const persistRequests: {
        url: string;
        body: unknown;
        headers: Record<string, string>;
      }[] = [];
      const fetchMock = vi.fn((url: RequestInfo | URL, init?: RequestInit) => {
        const urlStr = String(url);
        if (urlStr.endsWith("/api/oauth/browser-token")) {
          return Promise.resolve(
            new Response(
              JSON.stringify({ access_token: "token-1", user_id: "athlete-1" }),
              {
                headers: { "content-type": "application/json" },
                status: 200,
              },
            ),
          );
        }
        if (urlStr.endsWith("/api/chat/messages")) {
          persistRequests.push({
            url: urlStr,
            body: JSON.parse(String(init?.body ?? "{}")),
            headers: Object.fromEntries(new Headers(init?.headers).entries()),
          });
          return Promise.resolve(
            Response.json({
              attachments: [],
              created_at: "2026-12-11T12:00:00Z",
              id: canonicalId,
              metadata: {},
              role: "user",
              thread_id: "thread-1",
              user_id: "athlete-1",
              parts: [
                {
                  type: "text",
                  text: collision
                    ? "An old message with the same ID"
                    : "I train ~8 hours/week",
                },
              ],
            }),
          );
        }
        return Promise.resolve(
          new Response(JSON.stringify(athleteContextFixture), {
            headers: { "content-type": "application/json" },
            status: 200,
          }),
        );
      });
      globalThis.fetch = fetchMock as unknown as typeof fetch;

      await POST(
        new Request("http://localhost/api/chat", {
          body: JSON.stringify({ messages }),
          headers: { cookie: "coach_browser_session=session-token" },
          method: "POST",
        }),
      );

      expect(persistRequests).toHaveLength(1);
      expect(persistRequests[0]?.body).toEqual({
        id: clientId,
        role: "user",
        parts: [{ text: "I train ~8 hours/week", type: "text" }],
        metadata: {
          message_kind: "user_turn",
          client_message_id: clientId,
        },
      });
      expect(persistRequests[0]?.headers["authorization"]).toBe(
        "Bearer token-1",
      );
      expect(
        vi.mocked(streamCoachTurn).mock.calls.at(-1)?.[0]
          .persistedUserMessageId,
      ).toBe(collision ? undefined : canonicalId);
    },
  );

  it("forwards file parts verbatim on the persisted user turn", async () => {
    const messages = [
      {
        id: "46db0714-d6d8-402b-a421-00b21b3a29f6",
        parts: [
          { text: "Here's my chart", type: "text" as const },
          {
            filename: "fitness.png",
            mediaType: "image/png",
            type: "file" as const,
            url: "https://r2.example.com/users/athlete-1/chat-attachment/2026/04/19/fitness.png",
          },
        ],
        role: "user" as const,
      },
    ];
    const persistBodies: unknown[] = [];
    const fetchMock = vi.fn((url: RequestInfo | URL, init?: RequestInit) => {
      const urlStr = String(url);
      if (urlStr.endsWith("/api/oauth/browser-token")) {
        return Promise.resolve(
          new Response(
            JSON.stringify({ access_token: "token-1", user_id: "athlete-1" }),
            {
              headers: { "content-type": "application/json" },
              status: 200,
            },
          ),
        );
      }
      if (urlStr.endsWith("/api/chat/messages")) {
        persistBodies.push(JSON.parse(String(init?.body ?? "{}")));
        return Promise.resolve(
          new Response(JSON.stringify({ id: "msg-1" }), {
            headers: { "content-type": "application/json" },
            status: 200,
          }),
        );
      }
      return Promise.resolve(
        new Response(JSON.stringify(athleteContextFixture), {
          headers: { "content-type": "application/json" },
          status: 200,
        }),
      );
    });
    globalThis.fetch = fetchMock as unknown as typeof fetch;

    await POST(
      new Request("http://localhost/api/chat", {
        body: JSON.stringify({ messages }),
        headers: { cookie: "coach_browser_session=session-token" },
        method: "POST",
      }),
    );

    expect(persistBodies).toHaveLength(1);
    expect((persistBodies[0] as { id: string }).id).toBe(
      "46db0714-d6d8-402b-a421-00b21b3a29f6",
    );
    expect((persistBodies[0] as { parts: unknown[] }).parts).toEqual([
      { text: "Here's my chart", type: "text" },
      {
        filename: "fitness.png",
        mediaType: "image/png",
        type: "file",
        url: "https://r2.example.com/users/athlete-1/chat-attachment/2026/04/19/fitness.png",
      },
    ]);
  });

  it("still returns a stream when user-message persistence fails", async () => {
    const messages = [
      {
        id: "msg-1",
        parts: [{ text: "Hi coach", type: "text" as const }],
        role: "user" as const,
      },
    ];
    const fetchMock = vi.fn((url: RequestInfo | URL) => {
      const urlStr = String(url);
      if (urlStr.endsWith("/api/oauth/browser-token")) {
        return Promise.resolve(
          new Response(
            JSON.stringify({ access_token: "token-1", user_id: "athlete-1" }),
            {
              headers: { "content-type": "application/json" },
              status: 200,
            },
          ),
        );
      }
      if (urlStr.endsWith("/api/chat/messages")) {
        return Promise.resolve(new Response("kaboom", { status: 503 }));
      }
      return Promise.resolve(
        new Response(JSON.stringify(athleteContextFixture), {
          headers: { "content-type": "application/json" },
          status: 200,
        }),
      );
    });
    globalThis.fetch = fetchMock as unknown as typeof fetch;
    const errorSpy = vi.spyOn(console, "error").mockImplementation(() => {});

    const response = await POST(
      new Request("http://localhost/api/chat", {
        body: JSON.stringify({ messages }),
        headers: { cookie: "coach_browser_session=session-token" },
        method: "POST",
      }),
    );

    expect(response.status).toBe(200);
    expect(
      vi.mocked(streamCoachTurn).mock.calls.at(-1)?.[0].persistedUserMessageId,
    ).toBeUndefined();
    errorSpy.mockRestore();
  });

  it("settles transcript persistence before returning a context setup error, without waiting on screenshot extraction", async () => {
    let finishWrite: (response: Response) => void = () => {};
    const write = new Promise<Response>((resolve) => {
      finishWrite = resolve;
    });
    const pendingImage = new Promise<Response>(() => {});
    const fetchMock = vi.fn((url: RequestInfo | URL): Promise<Response> => {
      const path = String(url);
      if (path.endsWith("/api/oauth/browser-token"))
        return Promise.resolve(
          Response.json({ access_token: "token-1", user_id: "athlete-1" }),
        );
      if (path.endsWith("/api/chat/messages")) return write;
      if (path.endsWith("/api/engine/analyze-screenshot")) return pendingImage;
      if (path.includes("/api/engine/get-athlete-summary"))
        return Promise.resolve(new Response(null, { status: 503 }));
      return Promise.resolve(Response.json({ thread_id: "thread-1" }));
    });
    globalThis.fetch = fetchMock as unknown as typeof fetch;
    const settled = vi.fn();
    const response = POST(
      new Request("http://localhost/api/chat", {
        method: "POST",
        headers: { cookie: "coach_browser_session=session-token" },
        body: JSON.stringify({
          message: {
            id: "63ff9606-9158-43d7-a82b-d31ef9788b7d",
            role: "user",
            parts: [
              {
                type: "file",
                mediaType: "image/png",
                url: "https://example.invalid/chart.png",
              },
            ],
          },
        }),
      }),
    ).then((reply) => {
      settled();
      return reply;
    });
    await vi.waitFor(() =>
      expect(fetchMock).toHaveBeenCalledWith(
        expect.stringContaining("get-athlete-summary"),
        expect.anything(),
      ),
    );
    expect(fetchMock).toHaveBeenCalledWith(
      expect.stringContaining("analyze-screenshot"),
      expect.anything(),
    );
    expect(settled).not.toHaveBeenCalled();
    finishWrite(new Response(null, { status: 503 }));
    expect((await response).status).toBe(503);
    expect(streamCoachTurn).not.toHaveBeenCalled();
  });

  it("uses only the latest message when a legacy client sends full history", async () => {
    const messages = Array.from({ length: 40 }, (_, index) => ({
      id: `message-${index}`,
      parts: [{ text: `Message ${index}`, type: "text" as const }],
      role: index % 2 === 0 ? ("user" as const) : ("assistant" as const),
    }));
    const fetchMock = vi.fn((url: RequestInfo | URL) => {
      if (String(url).endsWith("/api/oauth/browser-token")) {
        return Promise.resolve(
          new Response(
            JSON.stringify({ access_token: "token-1", user_id: "athlete-1" }),
            {
              headers: { "content-type": "application/json" },
              status: 200,
            },
          ),
        );
      }

      return Promise.resolve(
        new Response(JSON.stringify(athleteContextFixture), {
          headers: { "content-type": "application/json" },
          status: 200,
        }),
      );
    });
    globalThis.fetch = fetchMock as unknown as typeof fetch;

    await POST(
      new Request("http://localhost/api/chat", {
        body: JSON.stringify({ messages }),
        headers: { cookie: "coach_browser_session=session-token" },
        method: "POST",
      }),
    );

    expect(streamCoachTurn).toHaveBeenCalledWith(
      expect.objectContaining({
        messages: [messages.at(-1)],
        messagesAreModelSelected: true,
        useDurableSession: true,
      }),
    );
  });

  it("rejects a serialized turn larger than 256 KiB", async () => {
    globalThis.fetch = vi.fn((url: RequestInfo | URL) =>
      Promise.resolve(
        String(url).endsWith("/api/oauth/browser-token")
          ? new Response(
              JSON.stringify({ access_token: "token-1", user_id: "athlete-1" }),
              { status: 200 },
            )
          : new Response("{}", { status: 200 }),
      ),
    ) as unknown as typeof fetch;

    const response = await POST(
      new Request("http://localhost/api/chat", {
        body: JSON.stringify({
          message: {
            id: "large",
            role: "user",
            parts: [{ type: "text", text: "x".repeat(257 * 1024) }],
          },
        }),
        headers: { cookie: "coach_browser_session=session-token" },
        method: "POST",
      }),
    );

    expect(response.status).toBe(413);
    expect(streamCoachTurn).not.toHaveBeenCalled();
  });
});

describe("app/api/chat route model context", () => {
  it("keeps short conversations intact for model context", () => {
    const messages = Array.from({ length: 4 }, (_, index) => ({
      id: `message-${index}`,
      parts: [{ text: `Message ${index}`, type: "text" as const }],
      role: index % 2 === 0 ? ("user" as const) : ("assistant" as const),
    }));

    expect(selectMessagesForModel(messages)).toEqual(messages);
  });

  it("compacts long conversations to a recent model context window", () => {
    const messages = Array.from({ length: 40 }, (_, index) => ({
      id: `message-${index}`,
      parts: [{ text: `Message ${index}`, type: "text" as const }],
      role: index % 2 === 0 ? ("user" as const) : ("assistant" as const),
    }));

    const selected = selectMessagesForModel(messages);

    expect(selected).toHaveLength(25);
    expect(selected[0]).toMatchObject({
      id: "context-window-notice",
      role: "system",
      parts: [
        {
          text: expect.stringContaining("previous 16 chat messages"),
          type: "text",
        },
      ],
    });
    expect(selected.slice(1).map((message) => message.id)).toEqual(
      messages.slice(16).map((message) => message.id),
    );
  });

  it("adds extracted image content to model context as text", async () => {
    const messages = [
      {
        id: "message-with-image",
        parts: [
          { text: "Here is my chart.", type: "text" as const },
          {
            filename: "fitness-chart.png",
            mediaType: "image/png",
            type: "file" as const,
            url: "https://example.com/fitness-chart.png",
          },
        ],
        role: "user" as const,
      },
    ];

    const enriched = await appendImageExtractionsToMessages(
      messages,
      ({ imageUrl }) => {
        expect(imageUrl).toBe("https://example.com/fitness-chart.png");
        return Promise.resolve({
          data: {
            date_range: { end: "2026-04-26", start: "2026-04-20" },
            series: [
              { date: "2026-04-20", metric: "ctl", value: 42 },
              { date: "2026-04-21", metric: "ctl", value: 43 },
            ],
          },
          screenshot_type: "training_load_chart",
        });
      },
    );

    expect(enriched[0]?.parts).toContainEqual({
      type: "text",
      text:
        "Extracted image content from fitness-chart.png (training_load_chart):\n" +
        JSON.stringify(
          {
            date_range: { end: "2026-04-26", start: "2026-04-20" },
            series: [
              { date: "2026-04-20", metric: "ctl", value: 42 },
              { date: "2026-04-21", metric: "ctl", value: 43 },
            ],
          },
          null,
          2,
        ),
    });
  });

  it("includes an engine-validated key but never a client-supplied URL", async () => {
    const image = (
      filename: string,
      url: string,
    ): { filename: string; mediaType: string; type: "file"; url: string } => ({
      filename,
      mediaType: "image/png",
      type: "file" as const,
      url,
    });
    const messages = [
      {
        id: "message-with-images",
        parts: [
          { text: "Save these.", type: "text" as const },
          image(
            "log.png",
            "https://pub.example.r2.dev/users/a/log.png?token=hidden",
          ),
          image("inline.png", "data:image/png;base64,iVBORw0KGgo="),
        ],
        role: "user" as const,
      },
    ];

    const enriched = await appendImageExtractionsToMessages(
      messages,
      ({ filename }) =>
        Promise.resolve({
          data: {},
          screenshot_type: "unknown",
          ...(filename === "log.png"
            ? { image_object_key: "users/a/log.png" }
            : {}),
        }),
    );
    const texts = enriched[0]!.parts.flatMap((part) =>
      part.type === "text" ? [part.text] : [],
    );

    expect(texts).toContain(
      "Extracted image content from log.png (unknown; image_object_key=users/a/log.png):\n{}",
    );
    expect(texts).toContain(
      "Extracted image content from inline.png (unknown):\n{}",
    );
  });

  it("queues images beyond the four-call concurrency limit", async () => {
    // Five images cross the production boundary: four may run while the fifth must wait
    // for a slot. Deferred completions keep the calls meaningfully in flight rather than
    // letting immediately resolved promises hide an unbounded implementation.
    const filenames = ["a.png", "b.png", "c.png", "d.png", "e.png"];
    const messages = [
      {
        id: "message-with-images",
        parts: [
          { text: "Five screenshots.", type: "text" as const },
          ...filenames.map((filename) => ({
            filename,
            mediaType: "image/png",
            type: "file" as const,
            url: `https://example.com/${filename}`,
          })),
        ],
        role: "user" as const,
      },
    ];

    let inflight = 0;
    let peakInflight = 0;
    const started: string[] = [];
    const release: Array<() => void> = [];

    const enrichedPromise = appendImageExtractionsToMessages(
      messages,
      ({ filename }) => {
        started.push(filename);
        inflight += 1;
        peakInflight = Math.max(peakInflight, inflight);
        return new Promise((resolve) => {
          release.push(() => {
            inflight -= 1;
            resolve({ data: { filename }, screenshot_type: "unknown" });
          });
        });
      },
    );

    await vi.waitFor(() => expect(started).toHaveLength(4));
    await new Promise((resolve) => setTimeout(resolve, 10));
    expect(started).toEqual(filenames.slice(0, 4));
    expect(peakInflight).toBe(4);

    const firstDone = release.shift();
    expect(firstDone).toBeDefined();
    firstDone!();

    await vi.waitFor(() => expect(started).toHaveLength(5));
    expect(started).toEqual(filenames);
    expect(peakInflight).toBe(4);

    release.splice(0).forEach((done) => {
      done();
    });
    const enriched = await enrichedPromise;
    const extractedText = enriched[0]!.parts.filter(
      (part) =>
        part.type === "text" && part.text.startsWith("Extracted image content"),
    );
    expect(extractedText).toHaveLength(5);
  });

  it("keeps extracted text in image order across messages", async () => {
    const imagePart = (
      filename: string,
    ): { filename: string; mediaType: string; type: "file"; url: string } => ({
      filename,
      mediaType: "image/png",
      type: "file" as const,
      url: `https://example.com/${filename}`,
    });
    const messages = [
      {
        id: "first",
        parts: [imagePart("a.png"), imagePart("b.png")],
        role: "user" as const,
      },
      { id: "second", parts: [imagePart("c.png")], role: "user" as const },
    ];

    // Resolve out of order: the slowest image is the first one.
    const delays: Record<string, number> = {
      "a.png": 30,
      "b.png": 10,
      "c.png": 0,
    };
    const enriched = await appendImageExtractionsToMessages(
      messages,
      async ({ filename }) => {
        await new Promise((resolve) => setTimeout(resolve, delays[filename]));
        return { data: {}, screenshot_type: "unknown" };
      },
    );

    const textOf = (message: (typeof enriched)[number]): string[] =>
      message.parts
        .filter((part) => part.type === "text")
        .map((part) => (part as { text: string }).text);

    expect(textOf(enriched[0]!)[0]).toContain("a.png");
    expect(textOf(enriched[0]!)[1]).toContain("b.png");
    expect(textOf(enriched[1]!)[0]).toContain("c.png");
  });

  it("returns the original messages untouched when there is nothing to extract", async () => {
    const messages = [
      {
        id: "text-only",
        parts: [{ text: "No images here.", type: "text" as const }],
        role: "user" as const,
      },
    ];

    const extractImage = vi.fn();
    const enriched = await appendImageExtractionsToMessages(
      messages,
      extractImage,
    );

    expect(enriched[0]).toBe(messages[0]);
    expect(extractImage).not.toHaveBeenCalled();
  });

  describe("convertUnsupportedFilePartsToText", () => {
    it("converts a GPX file part to a text descriptor", () => {
      const messages = [
        {
          id: "msg-1",
          role: "user" as const,
          parts: [
            { type: "text" as const, text: "Here is my run" },
            {
              type: "file" as const,
              mediaType: "application/gpx+xml",
              filename: "morning-run.gpx",
              url: "https://pub-abc.r2.dev/users/athlete-1/chat-attachment/2026/06/17/uuid.gpx",
            },
          ],
        },
      ];

      const result = convertUnsupportedFilePartsToText(messages);

      expect(result[0]?.parts).toHaveLength(2);
      expect(result[0]?.parts[0]).toEqual({
        type: "text",
        text: "Here is my run",
      });
      const textPart = result[0]?.parts[1] as { type: string; text: string };
      expect(textPart.type).toBe("text");
      expect(textPart.text).toContain("morning-run.gpx");
      expect(textPart.text).toContain("content_type=application/gpx+xml");
      expect(textPart.text).toContain(
        "public_url=https://pub-abc.r2.dev/users/athlete-1/chat-attachment/2026/06/17/uuid.gpx",
      );
      expect(textPart.text).toContain(
        "object_key=users/athlete-1/chat-attachment/2026/06/17/uuid.gpx",
      );
    });

    it("leaves image file parts unchanged", () => {
      const messages = [
        {
          id: "msg-1",
          role: "user" as const,
          parts: [
            {
              type: "file" as const,
              mediaType: "image/png",
              filename: "chart.png",
              url: "https://example.com/chart.png",
            },
          ],
        },
      ];

      const result = convertUnsupportedFilePartsToText(messages);

      expect(result[0]?.parts).toEqual(messages[0]?.parts);
      expect(result[0]).toBe(messages[0]); // reference equality — unchanged
    });

    it("leaves text parts unchanged", () => {
      const messages = [
        {
          id: "msg-1",
          role: "user" as const,
          parts: [{ type: "text" as const, text: "Hello coach" }],
        },
      ];

      const result = convertUnsupportedFilePartsToText(messages);

      expect(result[0]).toBe(messages[0]);
    });

    it("converts multiple non-image file parts in the same message", () => {
      const messages = [
        {
          id: "msg-1",
          role: "user" as const,
          parts: [
            {
              type: "file" as const,
              mediaType: "application/gpx+xml",
              filename: "run.gpx",
              url: "https://r2.example.com/path/run.gpx",
            },
            {
              type: "file" as const,
              mediaType: "application/vnd.garmin.fit",
              filename: "ride.fit",
              url: "https://r2.example.com/path/ride.fit",
            },
          ],
        },
      ];

      const result = convertUnsupportedFilePartsToText(messages);

      expect(result[0]?.parts).toHaveLength(2);
      expect(result[0]?.parts[0]).toMatchObject({ type: "text" });
      expect(result[0]?.parts[1]).toMatchObject({ type: "text" });
      expect((result[0]?.parts[0] as { text: string }).text).toContain(
        "run.gpx",
      );
      expect((result[0]?.parts[1] as { text: string }).text).toContain(
        "ride.fit",
      );
    });

    it("only modifies messages that contain non-image file parts", () => {
      const textOnlyMessage = {
        id: "msg-1",
        role: "user" as const,
        parts: [{ type: "text" as const, text: "hi" }],
      };
      const gpxMessage = {
        id: "msg-2",
        role: "user" as const,
        parts: [
          {
            type: "file" as const,
            mediaType: "application/gpx+xml",
            filename: "run.gpx",
            url: "https://r2.example.com/path/run.gpx",
          },
        ],
      };

      const result = convertUnsupportedFilePartsToText([
        textOnlyMessage,
        gpxMessage,
      ]);

      expect(result[0]).toBe(textOnlyMessage); // unchanged reference
      expect(result[1]).not.toBe(gpxMessage); // new object
      expect(result[1]?.parts[0]).toMatchObject({ type: "text" });
    });
  });
});

describe("app/api/chat route activity file conversion", () => {
  it("converts GPX file parts to text before passing messages to the model", async () => {
    const gpxUrl =
      "https://pub-abc.r2.dev/users/athlete-1/chat-attachment/2026/06/17/uuid.gpx";
    const messages = [
      {
        id: "msg-with-gpx",
        role: "user" as const,
        parts: [
          { type: "text" as const, text: "Here is my run file" },
          {
            type: "file" as const,
            mediaType: "application/gpx+xml",
            filename: "morning-run.gpx",
            url: gpxUrl,
          },
        ],
      },
    ];
    const fetchMock = vi.fn((url: RequestInfo | URL) => {
      if (String(url).endsWith("/api/oauth/browser-token")) {
        return Promise.resolve(
          new Response(
            JSON.stringify({ access_token: "token-1", user_id: "athlete-1" }),
            { headers: { "content-type": "application/json" }, status: 200 },
          ),
        );
      }
      return Promise.resolve(
        new Response(JSON.stringify(athleteContextFixture), {
          headers: { "content-type": "application/json" },
          status: 200,
        }),
      );
    });
    globalThis.fetch = fetchMock as unknown as typeof fetch;

    await POST(
      new Request("http://localhost/api/chat", {
        body: JSON.stringify({ messages }),
        headers: { cookie: "coach_browser_session=session-token" },
        method: "POST",
      }),
    );

    expect(streamCoachTurn).toHaveBeenCalledWith(
      expect.objectContaining({
        messages: [
          expect.objectContaining({
            id: "msg-with-gpx",
            parts: [
              { type: "text", text: "Here is my run file" },
              expect.objectContaining({
                type: "text",
                text: expect.stringContaining("morning-run.gpx"),
              }),
            ],
          }),
        ],
      }),
    );

    // The raw GPX file part must NOT reach the model
    const calledMessages = (streamCoachTurn as ReturnType<typeof vi.fn>).mock
      .calls[0]?.[0]?.messages as Array<{ parts: unknown[] }>;
    const allParts = calledMessages.flatMap((m) => m.parts);
    expect(allParts).not.toContainEqual(
      expect.objectContaining({
        type: "file",
        mediaType: "application/gpx+xml",
      }),
    );
  });
});

describe("app/api/chat route error handling", () => {
  it("returns 401 when the browser session cookie is absent", async () => {
    const response = await POST(
      new Request("http://localhost/api/chat", {
        method: "POST",
        body: JSON.stringify({ messages: [] }),
      }),
    );

    expect(response.status).toBe(401);
    await expect(response.json()).resolves.toEqual({
      error: "Missing browser session cookie.",
    });
  });

  it("returns a bounded 503 when the browser token proxy connection resets", async () => {
    process.env["VERCEL_AUTOMATION_BYPASS_SECRET"] = "preview-bypass";
    const error = Object.assign(new Error("socket hang up"), {
      code: "ECONNRESET",
    });
    const fetchMock = vi.fn(() => Promise.reject(error));
    globalThis.fetch = fetchMock as unknown as typeof fetch;

    const response = await POST(
      new Request("http://localhost/api/chat", {
        method: "POST",
        headers: { cookie: "coach_browser_session=session-token" },
        body: JSON.stringify({ messages: [] }),
      }),
    );

    expect(response.status).toBe(503);
    await expect(response.json()).resolves.toEqual({
      error: "Something went wrong. Please refresh and try again.",
    });
    expect(fetchMock).toHaveBeenCalledWith(
      "http://localhost/api/oauth/browser-token",
      expect.objectContaining({
        headers: expect.objectContaining({
          cookie: "coach_browser_session=session-token",
          "x-vercel-protection-bypass": "preview-bypass",
        }),
        method: "POST",
      }),
    );
  });

  it("returns a bounded 503 when coach streaming setup fails", async () => {
    vi.mocked(streamCoachTurn).mockRejectedValueOnce(
      new Error("Invalid schema for response_format"),
    );
    const fetchMock = vi.fn((url: RequestInfo | URL) => {
      if (String(url).endsWith("/api/oauth/browser-token")) {
        return Promise.resolve(
          new Response(
            JSON.stringify({ access_token: "token-1", user_id: "athlete-1" }),
            {
              headers: { "content-type": "application/json" },
              status: 200,
            },
          ),
        );
      }

      return Promise.resolve(
        new Response(JSON.stringify(athleteContextFixture), {
          headers: { "content-type": "application/json" },
          status: 200,
        }),
      );
    });
    globalThis.fetch = fetchMock as unknown as typeof fetch;

    const response = await POST(
      new Request("http://localhost/api/chat", {
        method: "POST",
        headers: { cookie: "coach_browser_session=session-token" },
        body: JSON.stringify({ messages: [] }),
      }),
    );

    expect(response.status).toBe(503);
    await expect(response.text()).resolves.toBe(
      "Coach is out to lunch. Please try again later.",
    );
  });

  it("answers a held turn lease with a retry-soon 409 instead of the generic 503 (#346)", async () => {
    const requestedUrls: string[] = [];
    const fetchMock = vi.fn((url: RequestInfo | URL) => {
      const requestedUrl = String(url);
      requestedUrls.push(requestedUrl);
      if (requestedUrl.endsWith("/api/oauth/browser-token")) {
        return Promise.resolve(
          new Response(
            JSON.stringify({ access_token: "token-1", user_id: "athlete-1" }),
            { headers: { "content-type": "application/json" }, status: 200 },
          ),
        );
      }
      if (requestedUrl.endsWith("/api/chat/model-state/lease")) {
        return Promise.resolve(new Response("conflict", { status: 409 }));
      }
      return Promise.resolve(
        new Response(JSON.stringify(athleteContextFixture), {
          headers: { "content-type": "application/json" },
          status: 200,
        }),
      );
    });
    globalThis.fetch = fetchMock as unknown as typeof fetch;

    const response = await POST(
      new Request("http://localhost/api/chat", {
        method: "POST",
        headers: { cookie: "coach_browser_session=session-token" },
        body: JSON.stringify({ messages: [] }),
      }),
    );

    expect(response.status).toBe(409);
    expect(streamCoachTurn).not.toHaveBeenCalled();
    expect(requestedUrls).not.toContain(
      "http://localhost/api/engine/get-athlete-summary",
    );
  });
});

describe("app/api/chat route tool execution", () => {
  it("executes get_athlete_context by calling the engine summary endpoint", async () => {
    const fetchMock = vi.fn(() =>
      Promise.resolve(
        new Response(JSON.stringify({ profile: { user_id: "athlete-1" } }), {
          status: 200,
          headers: { "content-type": "application/json" },
        }),
      ),
    );
    const tools = createCoachTools({
      accessToken: "token-1",
      baseUrl: "http://localhost",
      fetchImpl: fetchMock as unknown as typeof fetch,
    });

    const getAthleteContext = tools["get_athlete_context"] as {
      execute: (...args: unknown[]) => Promise<unknown>;
    };

    await expect(
      getAthleteContext.execute({ user_id: "athlete-1" }),
    ).resolves.toEqual({
      profile: { user_id: "athlete-1" },
    });
    expect(fetchMock).toHaveBeenCalledWith(
      "http://localhost/api/engine/get-athlete-summary",
      expect.objectContaining({
        method: "POST",
      }),
    );
  });

  it("executes get_active_plan by reading it from the athlete summary", async () => {
    const fetchMock = vi.fn(() =>
      Promise.resolve(
        new Response(
          JSON.stringify({
            active_plan: { id: "plan-1", title: "Base build" },
          }),
          {
            status: 200,
            headers: { "content-type": "application/json" },
          },
        ),
      ),
    );
    const tools = createCoachTools({
      accessToken: "token-1",
      baseUrl: "http://localhost",
      fetchImpl: fetchMock as unknown as typeof fetch,
    });

    const getActivePlan = tools["get_active_plan"] as {
      execute: (...args: unknown[]) => Promise<unknown>;
    };

    await expect(
      getActivePlan.execute({ user_id: "athlete-1" }),
    ).resolves.toEqual({
      active_plan: { id: "plan-1", title: "Base build" },
    });
    expect(fetchMock).toHaveBeenCalledWith(
      "http://localhost/api/engine/get-athlete-summary",
      expect.objectContaining({
        method: "POST",
      }),
    );
  });

  it("executes get_recent_activities by calling the engine activities endpoint", async () => {
    const fetchMock = vi.fn(() =>
      Promise.resolve(
        new Response(
          JSON.stringify({
            activities: [{ id: "activity-1", sport: "running" }],
          }),
          {
            status: 200,
            headers: { "content-type": "application/json" },
          },
        ),
      ),
    );
    const tools = createCoachTools({
      accessToken: "token-1",
      baseUrl: "http://localhost",
      fetchImpl: fetchMock as unknown as typeof fetch,
    });

    const getRecentActivities = tools["get_recent_activities"] as {
      execute: (...args: unknown[]) => Promise<unknown>;
    };

    await expect(
      getRecentActivities.execute({
        limit: 3,
        sport: "running",
        user_id: "athlete-1",
      }),
    ).resolves.toEqual({
      activities: [{ id: "activity-1", sport: "running" }],
    });
    expect(fetchMock).toHaveBeenCalledWith(
      "http://localhost/api/engine/get-recent-activities",
      expect.objectContaining({
        body: JSON.stringify({
          limit: 3,
          sport: "running",
        }),
        method: "POST",
      }),
    );
  });
});

describe("app/api/chat route engine tool execution", () => {
  it("executes calculate_zones by calling the engine zones endpoint", async () => {
    const fetchMock = vi.fn(() =>
      Promise.resolve(
        new Response(
          JSON.stringify({ zones: [{ name: "Endurance", zone: 2 }] }),
          {
            status: 200,
            headers: { "content-type": "application/json" },
          },
        ),
      ),
    );
    const tools = createCoachTools({
      accessToken: "token-1",
      baseUrl: "http://localhost",
      fetchImpl: fetchMock as unknown as typeof fetch,
    });

    const calculateZones = tools["calculate_zones"] as {
      execute: (...args: unknown[]) => Promise<unknown>;
    };

    await expect(
      calculateZones.execute({
        ftp_watts: 300,
        sport: "cycling",
        user_id: "athlete-1",
      }),
    ).resolves.toEqual({ zones: [{ name: "Endurance", zone: 2 }] });
    expect(fetchMock).toHaveBeenCalledWith(
      "http://localhost/api/engine/calculate-zones",
      expect.objectContaining({
        body: JSON.stringify({
          ftp_watts: 300,
          sport: "cycling",
        }),
        method: "POST",
      }),
    );
  });

  it("records an undated FTP using the athlete's browser day, not the UTC day", async () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date("2026-12-13T01:00:00Z"));
    try {
      const fetchMock = vi.fn(() =>
        Promise.resolve(Response.json({ sport: "cycling" })),
      );
      const tools = createCoachTools({
        accessToken: "token-1",
        baseUrl: "http://localhost",
        fetchImpl: fetchMock as unknown as typeof fetch,
        timeZone: "America/Los_Angeles",
      });
      const record = tools["record_cycling_ftp"] as {
        execute: (input: unknown) => Promise<unknown>;
      };
      await record.execute({ ftp_watts: 250, effective_from: null });
      await record.execute({ ftp_watts: 250, effective_from: "2026-12-01" });
      expect(fetchMock).toHaveBeenNthCalledWith(
        1,
        "http://localhost/api/engine/record-cycling-ftp",
        expect.objectContaining({
          body: JSON.stringify({
            ftp_watts: 250,
            effective_from: "2026-12-12",
          }),
        }),
      );
      expect(fetchMock).toHaveBeenNthCalledWith(
        2,
        "http://localhost/api/engine/record-cycling-ftp",
        expect.objectContaining({
          body: JSON.stringify({
            ftp_watts: 250,
            effective_from: "2026-12-01",
          }),
        }),
      );
    } finally {
      vi.useRealTimers();
    }
  });

  it("executes estimate_thresholds by calling the engine thresholds endpoint", async () => {
    const fetchMock = vi.fn(() =>
      Promise.resolve(
        new Response(
          JSON.stringify({ ftp_watts: 285, lt1_watts: 214, sport: "cycling" }),
          {
            status: 200,
            headers: { "content-type": "application/json" },
          },
        ),
      ),
    );
    const tools = createCoachTools({
      accessToken: "token-1",
      baseUrl: "http://localhost",
      fetchImpl: fetchMock as unknown as typeof fetch,
    });

    const estimateThresholds = tools["estimate_thresholds"] as {
      execute: (...args: unknown[]) => Promise<unknown>;
    };

    await expect(
      estimateThresholds.execute({
        sport: "cycling",
        test_duration_minutes: 20,
        test_power_watts: 300,
        user_id: "athlete-1",
      }),
    ).resolves.toEqual({ ftp_watts: 285, lt1_watts: 214, sport: "cycling" });
    expect(fetchMock).toHaveBeenCalledWith(
      "http://localhost/api/engine/estimate-thresholds",
      expect.objectContaining({
        body: JSON.stringify({
          sport: "cycling",
          test_duration_minutes: 20,
          test_power_watts: 300,
        }),
        method: "POST",
      }),
    );
  });

  it("forwards maximal efforts from estimate_thresholds to the engine", async () => {
    const fit = { cp_watts: 280, ftp_watts: 280, sport: "cycling" };
    const fetchMock = vi.fn(() => Promise.resolve(Response.json(fit)));
    const tools = createCoachTools({
      accessToken: "token-1",
      baseUrl: "http://localhost",
      fetchImpl: fetchMock as unknown as typeof fetch,
    });
    const estimateThresholds = tools["estimate_thresholds"] as {
      execute: (...args: unknown[]) => Promise<unknown>;
    };
    const input = {
      efforts: [
        { duration_seconds: 300, power_watts: 345 },
        { duration_seconds: 1200, power_watts: 297 },
      ],
      sport: "cycling",
    };

    await expect(estimateThresholds.execute(input)).resolves.toEqual(fit);
    expect(fetchMock).toHaveBeenCalledWith(
      "http://localhost/api/engine/estimate-thresholds",
      expect.objectContaining({ body: JSON.stringify(input), method: "POST" }),
    );
  });

  it("executes generate_training_plan by calling the engine plan structure endpoint", async () => {
    const fetchMock = vi.fn(() =>
      Promise.resolve(
        new Response(
          JSON.stringify({ phases: [{ name: "Base" }], total_weeks: 8 }),
          {
            status: 200,
            headers: { "content-type": "application/json" },
          },
        ),
      ),
    );
    const tools = createCoachTools({
      accessToken: "token-1",
      baseUrl: "http://localhost",
      fetchImpl: fetchMock as unknown as typeof fetch,
    });

    const generateTrainingPlan = tools["generate_training_plan"] as {
      execute: (...args: unknown[]) => Promise<unknown>;
    };

    await expect(
      generateTrainingPlan.execute({
        goal_id: "goal-1",
        training_model: "performance",
        user_id: "athlete-1",
      }),
    ).resolves.toEqual({ phases: [{ name: "Base" }], total_weeks: 8 });
    expect(fetchMock).toHaveBeenCalledWith(
      "http://localhost/api/engine/generate-plan-structure",
      expect.objectContaining({
        body: JSON.stringify({
          goal_id: "goal-1",
          training_model: "performance",
        }),
        method: "POST",
      }),
    );
  });

  it("executes process_uploaded_file for screenshots by calling the screenshot analyzer", async () => {
    const fetchMock = vi.fn(() =>
      Promise.resolve(
        new Response(
          JSON.stringify({
            data: { sport: "running" },
            screenshot_type: "activity_single",
          }),
          {
            status: 200,
            headers: { "content-type": "application/json" },
          },
        ),
      ),
    );
    const tools = createCoachTools({
      accessToken: "token-1",
      baseUrl: "http://localhost",
      fetchImpl: fetchMock as unknown as typeof fetch,
    });

    const processUploadedFile = tools["process_uploaded_file"] as {
      execute: (...args: unknown[]) => Promise<unknown>;
    };

    await expect(
      processUploadedFile.execute({
        content_type: "image/png",
        filename: "activity.png",
        object_key: "uploads/activity.png",
        public_url: "https://example.com/activity.png",
        user_id: "athlete-1",
      }),
    ).resolves.toEqual({
      data: { sport: "running" },
      screenshot_type: "activity_single",
    });
    expect(fetchMock).toHaveBeenCalledWith(
      "http://localhost/api/engine/analyze-screenshot",
      expect.objectContaining({
        body: JSON.stringify({
          image_url: "https://example.com/activity.png",
        }),
        method: "POST",
      }),
    );
  });

  it("executes process_uploaded_file for activity files by calling the activity parser", async () => {
    const fetchMock = vi.fn(() =>
      Promise.resolve(
        new Response(
          JSON.stringify({
            activity: { sport: "running", distance_meters: 5000 },
          }),
          {
            status: 200,
            headers: { "content-type": "application/json" },
          },
        ),
      ),
    );
    const tools = createCoachTools({
      accessToken: "token-1",
      baseUrl: "http://localhost",
      fetchImpl: fetchMock as unknown as typeof fetch,
    });

    const processUploadedFile = tools["process_uploaded_file"] as {
      execute: (...args: unknown[]) => Promise<unknown>;
    };

    const result = processUploadedFile.execute({
      content_type: "application/gpx+xml",
      filename: "morning-run.gpx",
      object_key: "users/athlete-1/chat-attachment/2026/04/19/morning-run.gpx",
      public_url: "https://example.com/morning-run.gpx",
      user_id: "attacker-controlled-user",
    });

    await expect(Promise.resolve(result)).resolves.toEqual({
      activity: { sport: "running", distance_meters: 5000 },
    });
    expect(fetchMock).toHaveBeenCalledWith(
      "http://localhost/api/engine/process-uploaded-file",
      expect.objectContaining({
        body: JSON.stringify({
          content_type: "application/gpx+xml",
          filename: "morning-run.gpx",
          object_key:
            "users/athlete-1/chat-attachment/2026/04/19/morning-run.gpx",
          public_url: "https://example.com/morning-run.gpx",
        }),
        method: "POST",
      }),
    );
  });

  it("falls back to filename inference when content_type is missing for activity files", async () => {
    const fetchMock = vi.fn(() =>
      Promise.resolve(
        new Response(
          JSON.stringify({
            activity: { sport: "running", distance_meters: 5000 },
          }),
          {
            status: 200,
            headers: { "content-type": "application/json" },
          },
        ),
      ),
    );
    const tools = createCoachTools({
      accessToken: "token-1",
      baseUrl: "http://localhost",
      fetchImpl: fetchMock as unknown as typeof fetch,
    });

    const processUploadedFile = tools["process_uploaded_file"] as {
      execute: (...args: unknown[]) => Promise<unknown>;
    };

    const result = processUploadedFile.execute({
      filename: "morning-run.gpx",
      object_key: "users/athlete-1/chat-attachment/2026/04/19/morning-run.gpx",
      public_url: "https://example.com/morning-run.gpx",
      user_id: "attacker-controlled-user",
    });

    await expect(Promise.resolve(result)).resolves.toEqual({
      activity: { sport: "running", distance_meters: 5000 },
    });
    expect(fetchMock).toHaveBeenCalledWith(
      "http://localhost/api/engine/process-uploaded-file",
      expect.objectContaining({
        body: JSON.stringify({
          content_type: "application/gpx+xml",
          filename: "morning-run.gpx",
          object_key:
            "users/athlete-1/chat-attachment/2026/04/19/morning-run.gpx",
          public_url: "https://example.com/morning-run.gpx",
        }),
        method: "POST",
      }),
    );
  });

  it("prefers filename inference when content_type is a generic fallback", async () => {
    const fetchMock = vi.fn(() =>
      Promise.resolve(
        new Response(
          JSON.stringify({
            activity: { sport: "running", distance_meters: 5000 },
          }),
          {
            status: 200,
            headers: { "content-type": "application/json" },
          },
        ),
      ),
    );
    const tools = createCoachTools({
      accessToken: "token-1",
      baseUrl: "http://localhost",
      fetchImpl: fetchMock as unknown as typeof fetch,
    });

    const processUploadedFile = tools["process_uploaded_file"] as {
      execute: (...args: unknown[]) => Promise<unknown>;
    };

    const result = processUploadedFile.execute({
      content_type: "application/octet-stream",
      filename: "morning-run.gpx",
      object_key: "users/athlete-1/chat-attachment/2026/04/19/morning-run.gpx",
      public_url: "https://example.com/morning-run.gpx",
      user_id: "attacker-controlled-user",
    });

    await expect(Promise.resolve(result)).resolves.toEqual({
      activity: { sport: "running", distance_meters: 5000 },
    });
    expect(fetchMock).toHaveBeenCalledWith(
      "http://localhost/api/engine/process-uploaded-file",
      expect.objectContaining({
        body: JSON.stringify({
          content_type: "application/gpx+xml",
          filename: "morning-run.gpx",
          object_key:
            "users/athlete-1/chat-attachment/2026/04/19/morning-run.gpx",
          public_url: "https://example.com/morning-run.gpx",
        }),
        method: "POST",
      }),
    );
  });

  it("routes .zip uploads to the process-uploaded-zip endpoint", async () => {
    const fetchMock = vi.fn(() =>
      Promise.resolve(
        new Response(
          JSON.stringify({
            processed: [{ kind: "activity", activity: { sport: "running" } }],
            skipped_count: 1,
            status: "ok",
          }),
          {
            status: 200,
            headers: { "content-type": "application/json" },
          },
        ),
      ),
    );
    const tools = createCoachTools({
      accessToken: "token-1",
      baseUrl: "http://localhost",
      fetchImpl: fetchMock as unknown as typeof fetch,
    });

    const processUploadedFile = tools["process_uploaded_file"] as {
      execute: (...args: unknown[]) => Promise<unknown>;
    };

    const result = processUploadedFile.execute({
      content_type: "application/zip",
      filename: "garmin-export.zip",
      object_key:
        "users/athlete-1/chat-attachment/2026/04/19/garmin-export.zip",
      public_url: "https://example.com/garmin-export.zip",
      user_id: "attacker-controlled-user",
    });

    await expect(Promise.resolve(result)).resolves.toEqual({
      processed: [{ kind: "activity", activity: { sport: "running" } }],
      skipped_count: 1,
      status: "ok",
    });
    expect(fetchMock).toHaveBeenCalledWith(
      "http://localhost/api/engine/process-uploaded-zip",
      expect.objectContaining({
        body: JSON.stringify({
          content_type: "application/zip",
          filename: "garmin-export.zip",
          object_key:
            "users/athlete-1/chat-attachment/2026/04/19/garmin-export.zip",
          public_url: "https://example.com/garmin-export.zip",
        }),
        method: "POST",
      }),
    );
  });
});

describe("app/api/chat route deferred cleanup", () => {
  it("schedules Sentry flush and lease cleanup via after() on every successful chat request", async () => {
    const fetchMock = vi.fn((url: RequestInfo | URL) => {
      if (String(url).endsWith("/api/oauth/browser-token")) {
        return Promise.resolve(
          new Response(
            JSON.stringify({ access_token: "token-1", user_id: "athlete-1" }),
            { headers: { "content-type": "application/json" }, status: 200 },
          ),
        );
      }
      return Promise.resolve(
        new Response(JSON.stringify(athleteContextFixture), {
          headers: { "content-type": "application/json" },
          status: 200,
        }),
      );
    });
    globalThis.fetch = fetchMock as unknown as typeof fetch;

    await POST(
      new Request("http://localhost/api/chat", {
        body: JSON.stringify({ messages: [] }),
        headers: { cookie: "coach_browser_session=session-token" },
        method: "POST",
      }),
    );

    expect(vi.mocked(after)).toHaveBeenCalledTimes(2);
  });

  it.each([false, true])(
    "runs the fallback release only without a deferred turn task (%s)",
    async (deferred) => {
      const fetchMock = vi.fn((url: RequestInfo | URL) => {
        if (String(url).endsWith("/api/oauth/browser-token")) {
          return Promise.resolve(
            new Response(
              JSON.stringify({ access_token: "token-1", user_id: "athlete-1" }),
              { headers: { "content-type": "application/json" }, status: 200 },
            ),
          );
        }
        return Promise.resolve(
          new Response(JSON.stringify(athleteContextFixture), {
            headers: { "content-type": "application/json" },
            status: 200,
          }),
        );
      });
      globalThis.fetch = fetchMock as unknown as typeof fetch;

      await POST(
        new Request("http://localhost/api/chat", {
          body: JSON.stringify({ messages: [] }),
          headers: { cookie: "coach_browser_session=session-token" },
          method: "POST",
        }),
      );

      const options = vi.mocked(streamCoachTurn).mock.calls.at(-1)?.[0];
      const finish = vi.fn(() => Promise.resolve());
      if (deferred) options?.deferTurnCompletion?.(finish);
      const cleanup = vi.mocked(after).mock.calls[1]?.[0];
      expect(typeof cleanup).toBe("function");
      await (cleanup as () => Promise<void>)();
      expect(() => options?.deferTurnCompletion?.(finish)).toThrow(
        "cleanup already started",
      );

      expect(options?.leaseId).toEqual(expect.any(String));
      const calls = fetchMock.mock.calls as unknown as Array<
        [RequestInfo | URL, RequestInit?]
      >;
      const releases = calls.filter(
        ([url, init]) =>
          String(url).endsWith("/api/chat/model-state/lease") &&
          init?.method === "DELETE",
      );
      if (deferred) {
        expect(releases).toEqual([]);
        expect(finish).toHaveBeenCalledOnce();
      } else {
        expect(releases).toEqual([
          [
            expect.anything(),
            expect.objectContaining({
              body: JSON.stringify({ lease_id: options?.leaseId }),
            }),
          ],
        ]);
        expect(finish).not.toHaveBeenCalled();
      }
    },
  );

  it("logs a warning when Sentry.flush times out after streaming", async () => {
    vi.mocked(Sentry.flush).mockResolvedValueOnce(false);
    const consoleSpy = vi.spyOn(console, "warn").mockImplementation(() => {});

    const fetchMock = vi.fn((url: RequestInfo | URL) => {
      if (String(url).endsWith("/api/oauth/browser-token")) {
        return Promise.resolve(
          new Response(
            JSON.stringify({ access_token: "token-1", user_id: "athlete-1" }),
            { headers: { "content-type": "application/json" }, status: 200 },
          ),
        );
      }
      return Promise.resolve(
        new Response(JSON.stringify(athleteContextFixture), {
          headers: { "content-type": "application/json" },
          status: 200,
        }),
      );
    });
    globalThis.fetch = fetchMock as unknown as typeof fetch;

    await POST(
      new Request("http://localhost/api/chat", {
        body: JSON.stringify({ messages: [] }),
        headers: { cookie: "coach_browser_session=session-token" },
        method: "POST",
      }),
    );

    // Extract and invoke the after() callback to exercise the flush path.
    const afterCallback = vi.mocked(after).mock.calls[0]?.[0];
    expect(typeof afterCallback).toBe("function");
    await (afterCallback as () => Promise<void>)();

    expect(Sentry.logger.warn).toHaveBeenCalledWith(
      "chat: Sentry.flush timed out; some spans may be lost",
    );
    // The facade sends the same line to both channels (issue #267).
    expect(consoleSpy).toHaveBeenCalledWith(
      "chat: Sentry.flush timed out; some spans may be lost",
    );
    consoleSpy.mockRestore();
  });
});
