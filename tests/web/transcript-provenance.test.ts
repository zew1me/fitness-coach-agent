import type { AgentInputItem } from "@openai/agents";
import { afterEach, expect, it, vi } from "vitest";

import {
  lookupLegacyTranscriptSources,
  readTranscriptPage,
} from "../../lib/agent/transcript-provenance";
import type { ChatMessage } from "../../lib/types";

const access = { accessToken: "athlete-token", baseUrl: "http://localhost" };
const user = (content: string): AgentInputItem => ({ role: "user", content });
const row = (id: string, text: string): ChatMessage => ({
  id,
  attachments: [],
  created_at: "2026-12-11T12:00:00Z",
  metadata: {},
  thread_id: "thread-1",
  user_id: "athlete-1",
  role: "user",
  parts: [{ type: "text", text }],
});

afterEach(() => vi.unstubAllGlobals());

it("cites only exact, unique matches in the authenticated transcript", async () => {
  const unique = user("Limber 11 before lifting");
  const duplicate = user("Same note");
  const failedWrite = {
    ...user("Failed write retried later"),
    transcriptMessageId: null,
  };
  const fetch = vi
    .fn()
    .mockResolvedValueOnce(
      Response.json({
        messages: [
          row("u1", "Same note"),
          row("u2", "Limber 11 before lifting"),
          row("u4", "Failed write retried later"),
        ],
        next_cursor: "older",
      }),
    )
    .mockResolvedValueOnce(
      Response.json({ messages: [row("u3", "Same note")], next_cursor: null }),
    );
  vi.stubGlobal("fetch", fetch);
  const result = await lookupLegacyTranscriptSources(access, [
    unique,
    duplicate,
    user("Limber 11 after lifting"),
    failedWrite,
  ]);
  expect([...result]).toEqual([[unique, "u2"]]);
  expect(fetch).toHaveBeenCalledTimes(2);
  expect(fetch.mock.calls[1]?.[0].toString()).toContain("before=older");
  expect(fetch.mock.calls[0]?.[1]).toMatchObject({
    headers: { Authorization: "Bearer athlete-token" },
  });
});

it("does not source an evicted duplicate when the matching occurrence is still in the tail", async () => {
  const duplicate = user("Repeated note");
  const tail = { ...user("Repeated note"), transcriptMessageId: "u1" };
  vi.stubGlobal(
    "fetch",
    vi.fn().mockResolvedValue(
      Response.json({
        messages: [row("u1", "Repeated note")],
        next_cursor: null,
      }),
    ),
  );
  expect(
    await lookupLegacyTranscriptSources(access, [duplicate, tail], [duplicate]),
  ).toEqual(new Map());
});

it("rejects a malformed successful transcript response at the boundary", async () => {
  vi.stubGlobal(
    "fetch",
    vi
      .fn()
      .mockResolvedValue(Response.json({ messages: null, next_cursor: null })),
  );
  await expect(readTranscriptPage(access, null)).rejects.toThrow(
    "Invalid transcript response",
  );
});

it("does not scan the transcript when the evicted sources are already known", async () => {
  const fetch = vi.fn();
  vi.stubGlobal("fetch", fetch);
  const sourced = {
    ...user("From a saved message"),
    transcriptMessageId: "u1",
  };
  expect(await lookupLegacyTranscriptSources(access, [sourced])).toEqual(
    new Map(),
  );
  expect(fetch).not.toHaveBeenCalled();
});
