import { MCPServerStreamableHttp } from "@openai/agents";
import { afterEach, describe, expect, it, vi } from "vitest";

import { createMcpTransportDiagnostics } from "../../lib/agent/mcp-transport-diagnostics";

const API_KEY = "tvly-diagnostics-secret";
const TAVILY_URL = `https://mcp.tavily.com/mcp/?tavilyApiKey=${API_KEY}`;
const originalFetch = globalThis.fetch;

afterEach(() => {
  globalThis.fetch = originalFetch;
  vi.restoreAllMocks();
});

/** Connects a real SDK server through the diagnostics fetch and returns what it threw. */
async function failedConnect(
  fetchImpl: (
    input: RequestInfo | URL,
    init?: RequestInit,
  ) => Promise<Response>,
): Promise<{
  diagnostics: ReturnType<typeof createMcpTransportDiagnostics>;
  error: unknown;
  sdkLog: unknown[][];
}> {
  const consoleError = vi.spyOn(console, "error").mockImplementation(() => {});
  globalThis.fetch = vi.fn(fetchImpl) as unknown as typeof fetch;
  const diagnostics = createMcpTransportDiagnostics(TAVILY_URL);
  const server = new MCPServerStreamableHttp({
    fetch: diagnostics.fetch,
    name: "tavily",
    url: TAVILY_URL,
  });
  let error: unknown;
  try {
    await server.connect();
  } catch (caught) {
    error = caught;
  }
  const sdkLog = consoleError.mock.calls.filter(
    ([message]) => message === "Error initializing MCP server:",
  );
  return { diagnostics, error, sdkLog };
}

describe("createMcpTransportDiagnostics", () => {
  it("restores the network cause the SDK drops for a URL with a key", async () => {
    const { diagnostics, error, sdkLog } = await failedConnect(() =>
      Promise.reject(
        new TypeError("fetch failed", {
          cause: Object.assign(new Error("getaddrinfo ENOTFOUND"), {
            code: "ENOTFOUND",
          }),
        }),
      ),
    );

    // The SDK's own view: no cause, and a log line that only says `object`.
    expect(error).toBeInstanceOf(Error);
    expect((error as Error).cause).toBeUndefined();
    expect(sdkLog).toEqual([["Error initializing MCP server:", "object"]]);

    const details = diagnostics.describe(error);
    expect(details).toEqual({
      cause: {
        cause: {
          code: "ENOTFOUND",
          message: "getaddrinfo ENOTFOUND",
          name: "Error",
        },
        message: "fetch failed",
        name: "TypeError",
      },
      message:
        "MCP streamable HTTP connect failed for https://mcp.tavily.com/mcp/; configured endpoint credentials were redacted.",
      name: "MCPTransportError",
    });
  });

  it("restores an HTTP error status as the cause", async () => {
    const { diagnostics, error } = await failedConnect(() =>
      Promise.resolve(
        new Response(`{"error":"invalid key ${API_KEY}"}`, {
          headers: { "content-type": "application/json" },
          status: 401,
          statusText: "Unauthorized",
        }),
      ),
    );

    const details = diagnostics.describe(error);
    expect(details.cause).toEqual({
      message: "POST returned HTTP 401 Unauthorized",
      name: "McpHttpStatusError",
      status: 401,
    });
    expect(JSON.stringify(details)).not.toContain(API_KEY);
  });

  it("redacts the endpoint's key from an observed failure", async () => {
    const { diagnostics, error } = await failedConnect((input) =>
      Promise.reject(
        new Error(`could not reach ${String(input)} (${API_KEY})`),
      ),
    );

    const details = diagnostics.describe(error);
    expect(details.cause?.message).toBe(
      "could not reach https://mcp.tavily.com/mcp/?[redacted] ([redacted])",
    );
    expect(JSON.stringify(details)).not.toContain(API_KEY);
  });

  it("does not treat a refused optional GET stream as a cause", async () => {
    globalThis.fetch = vi.fn(() =>
      Promise.resolve(new Response(null, { status: 405 })),
    ) as unknown as typeof fetch;
    const diagnostics = createMcpTransportDiagnostics(TAVILY_URL);

    const response = await diagnostics.fetch(TAVILY_URL, { method: "GET" });

    expect(response.status).toBe(405);
    expect(diagnostics.describe(new Error("later timeout"))).toEqual({
      message: "later timeout",
      name: "Error",
    });
  });

  it("keeps an error's own cause and passes responses through untouched", async () => {
    const ok = new Response("ok", { status: 200 });
    globalThis.fetch = vi.fn(() =>
      Promise.resolve(ok),
    ) as unknown as typeof fetch;
    const diagnostics = createMcpTransportDiagnostics("not a url");

    await expect(diagnostics.fetch("https://example.com")).resolves.toBe(ok);
    const own = new Error("outer", { cause: new Error("inner") });
    expect(diagnostics.describe(own)).toEqual({
      cause: { message: "inner", name: "Error" },
      message: "outer",
      name: "Error",
    });
  });
});
