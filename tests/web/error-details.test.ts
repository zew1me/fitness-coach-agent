import { describe, expect, it } from "vitest";

import { describeError, redactCredentials } from "../../lib/error-details";

describe("describeError", () => {
  it("keeps the name, message, code, status and cause chain", () => {
    const syscall = Object.assign(new Error("connect ECONNRESET 1.2.3.4:443"), {
      code: "ECONNRESET",
    });
    const fetchError = new TypeError("fetch failed", { cause: syscall });
    const httpError = Object.assign(new Error("upstream said no"), {
      cause: fetchError,
      code: -32001,
      status: 503,
    });

    expect(describeError(httpError)).toEqual({
      cause: {
        cause: {
          code: "ECONNRESET",
          message: "connect ECONNRESET 1.2.3.4:443",
          name: "Error",
        },
        message: "fetch failed",
        name: "TypeError",
      },
      code: -32001,
      message: "upstream said no",
      name: "Error",
      status: 503,
    });
  });

  it("describes thrown non-errors instead of printing `object`", () => {
    expect(describeError("plain text")).toEqual({
      message: "plain text",
      name: "string",
    });
    expect(describeError(undefined)).toEqual({
      message: "undefined",
      name: "undefined",
    });
    expect(describeError({ message: "shaped like an error" })).toEqual({
      message: "shaped like an error",
      name: "Object",
    });
    expect(describeError(Object.create(null) as object)).toEqual({
      message: "",
      name: "Object",
    });
  });

  it("redacts credentials from every field, including nested causes", () => {
    const key = "tvly-abcdef123456";
    const cause = Object.assign(
      new Error(`GET https://mcp.tavily.com/mcp/?tavilyApiKey=${key} failed`),
      { code: `bad key ${key}` },
    );
    const error = new Error("Authorization: Bearer sk-proj-abc123def456", {
      cause,
    });

    const details = describeError(error);

    expect(details.message).toBe("Authorization: Bearer [redacted]");
    expect(details.cause?.message).toBe(
      "GET https://mcp.tavily.com/mcp/?[redacted] failed",
    );
    expect(details.cause?.code).toBe("bad key [redacted]");
    expect(JSON.stringify(details)).not.toContain(key);
    expect(JSON.stringify(details)).not.toContain("sk-proj");
  });

  it("redacts exact secrets passed by the caller", () => {
    const details = describeError(new Error("rejected key opaque-secret-42"), {
      secrets: ["opaque-secret-42", undefined, "abc"],
    });
    expect(details.message).toBe("rejected key [redacted]");
  });

  it("survives cyclic causes, throwing getters and very long messages", () => {
    const cyclic = new Error("loop");
    (cyclic as { cause?: unknown }).cause = cyclic;
    expect(describeError(cyclic)).toEqual({ message: "loop", name: "Error" });

    const hostile = new Error("getter");
    Object.defineProperty(hostile, "code", {
      get(): never {
        throw new Error("no code for you");
      },
    });
    expect(describeError(hostile)).toEqual({
      message: "getter",
      name: "Error",
    });

    const long = describeError(new Error("x".repeat(2_000)));
    expect(long.message.length).toBeLessThan(600);
    expect(long.message).toMatch(/1500 more chars\)$/);
  });
});

describe("redactCredentials", () => {
  it("strips URL userinfo, query strings and key-value credentials", () => {
    expect(
      redactCredentials(
        "https://user:pass@example.com/path?x=1#frag and api_key=abc123&next=1 token=t0k",
      ),
    ).toBe(
      "https://[redacted]@example.com/path?[redacted] and api_key=[redacted]&next=1 token=[redacted]",
    );
  });

  it("redacts userinfo through its last `@` and never past the authority", () => {
    expect(
      redactCredentials("GET https://user:pa@ss@example.com/path failed"),
    ).toBe("GET https://[redacted]@example.com/path failed");
    expect(
      redactCredentials("https://example.com?email=user@example.net&k=1"),
    ).toBe("https://example.com?[redacted]");
    expect(redactCredentials("https://example.com/users/@me#a@b")).toBe(
      "https://example.com/users/@me?[redacted]",
    );
  });

  it("leaves text without credentials unchanged", () => {
    const text =
      "MCP streamable HTTP connect failed for https://mcp.tavily.com/mcp/; risk-adjusted task-list";
    expect(redactCredentials(text)).toBe(text);
  });
});
