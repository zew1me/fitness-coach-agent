import type { AgentInputItem } from "@openai/agents";
import { afterEach, expect, it, vi } from "vitest";

import {
  lookupLegacyTranscriptSources,
  readTranscriptPage,
} from "../../lib/agent/transcript-provenance";
import type { ChatMessage } from "../../lib/types";

const access = { accessToken: "athlete-token", baseUrl: "http://localhost" };
const snapshotUrl = "http://localhost/api/chat/messages/user-snapshot";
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
const snapshot = (messages: ChatMessage[], complete = true): Response =>
  Response.json({ complete, messages });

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
      snapshot([
        row("u3", "Same note"),
        row("u1", "Same note"),
        row("u2", "Limber 11 before lifting"),
        row("u4", "Failed write retried later"),
      ]),
    );
  vi.stubGlobal("fetch", fetch);
  const result = await lookupLegacyTranscriptSources(access, [
    unique,
    duplicate,
    user("Limber 11 after lifting"),
    failedWrite,
  ]);
  expect([...result]).toEqual([[unique, "u2"]]);
  expect(fetch).toHaveBeenCalledTimes(1);
  expect(fetch.mock.calls[0]?.[0]).toBe(snapshotUrl);
  expect(fetch.mock.calls[0]?.[1]).toMatchObject({
    headers: { Authorization: "Bearer athlete-token" },
  });
});

it("judges uniqueness against one transcript snapshot, never cursor pages (#687)", async () => {
  // The transcript POST needs no turn lease, so an athlete can commit a
  // message while compaction runs. Model that writer committing a copy of
  // every candidate after each read. The paginated scan read separate pages at
  // different moments; the lookup must instead make exactly one read, so its
  // verdict describes the transcript at one instant.
  const transcript = [
    row("deep", "Same note"),
    ...Array.from({ length: 149 }, (_, n) => row(`f${n}`, `Filler ${n}`)),
    row("only", "Unique note"),
    row("recent", "Same note"),
  ];
  const fetch = vi.fn((_url: string) => {
    const response = snapshot([...transcript]);
    const count = transcript.length;
    transcript.push(
      row(`late-${count}`, "Same note"),
      row(`late-${count + 1}`, "Unique note"),
    );
    return Promise.resolve(response);
  });
  vi.stubGlobal("fetch", fetch);
  const sameNote = user("Same note");
  const uniqueNote = user("Unique note");

  const result = await lookupLegacyTranscriptSources(access, [
    sameNote,
    uniqueNote,
  ]);

  // Copies far apart in the history, beyond one old 100-message page, are
  // both in the snapshot. The copy committed after the read is a later send,
  // not the message the legacy item came from.
  expect([...result]).toEqual([[uniqueNote, "only"]]);
  expect(fetch).toHaveBeenCalledTimes(1);
  expect(fetch.mock.calls[0]?.[0]).toBe(snapshotUrl);
});

it("leaves legacy items unsourced when the backend cannot return a complete snapshot", async () => {
  const fetch = vi.fn().mockResolvedValue(snapshot([], false));
  vi.stubGlobal("fetch", fetch);
  expect(
    await lookupLegacyTranscriptSources(access, [user("Limber 11 before")]),
  ).toEqual(new Map());
  expect(fetch).toHaveBeenCalledTimes(1);
});

it("does not source an evicted duplicate when the matching occurrence is still in the tail", async () => {
  const duplicate = user("Repeated note");
  const tail = { ...user("Repeated note"), transcriptMessageId: "u1" };
  vi.stubGlobal(
    "fetch",
    vi.fn().mockResolvedValue(snapshot([row("u1", "Repeated note")])),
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

it("rejects a failed or malformed snapshot instead of guessing a source", async () => {
  vi.stubGlobal(
    "fetch",
    vi
      .fn()
      .mockResolvedValueOnce(new Response(null, { status: 503 }))
      .mockResolvedValueOnce(Response.json({ complete: true, messages: null })),
  );
  const items = [user("Limber 11 before")];
  await expect(lookupLegacyTranscriptSources(access, items)).rejects.toThrow(
    "Unable to read transcript snapshot (503)",
  );
  await expect(lookupLegacyTranscriptSources(access, items)).rejects.toThrow(
    "Invalid transcript snapshot response",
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
