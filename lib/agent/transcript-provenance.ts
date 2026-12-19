import type { AgentInputItem } from "@openai/agents";
import type { UIMessage } from "ai";
import type { z } from "zod";

import { toUiMessage } from "../chat-ui-messages";
import {
  chatMessagePageSchema,
  chatUserMessageSnapshotSchema,
} from "../schemas";

import { toAgentInputItems } from "./agent-input";
import { transcriptText } from "./compaction-history";
import { fetchSignalWithTimeout } from "./fetch-signal";

const PAGE_TIMEOUT_MS = 10_000;
const LEGACY_LOOKUP_TIMEOUT_MS = 8_000;

type TranscriptRequest = {
  accessToken: string;
  baseUrl: string;
  extraHeaders?: Record<string, string>;
  signal?: AbortSignal;
};

type TranscriptPage = { messages: UIMessage[]; next_cursor: string | null };

async function readTranscriptJson<T>(
  request: TranscriptRequest,
  url: string,
  options: { label: string; schema: z.ZodType<T>; timeoutMs: number },
): Promise<T> {
  const response = await fetch(url, {
    headers: {
      Authorization: `Bearer ${request.accessToken}`,
      ...request.extraHeaders,
    },
    signal: fetchSignalWithTimeout(request.signal, options.timeoutMs),
  });
  if (!response.ok)
    throw new Error(`Unable to read ${options.label} (${response.status})`);
  try {
    return options.schema.parse(await response.json());
  } catch {
    throw new Error(`Invalid ${options.label} response`);
  }
}

export async function readTranscriptPage(
  request: TranscriptRequest,
  before: string | null,
): Promise<TranscriptPage> {
  const query = new URLSearchParams({ limit: "100" });
  if (before) query.set("before", before);
  const page = await readTranscriptJson(
    request,
    `${request.baseUrl}/api/chat/messages?${query}`,
    {
      label: "transcript",
      schema: chatMessagePageSchema,
      timeoutMs: PAGE_TIMEOUT_MS,
    },
  );
  return {
    messages: page.messages.map(toUiMessage),
    next_cursor: page.next_cursor,
  };
}

// Uniqueness is only meaningful against one point in time. Cursor pages are
// separate reads, and the transcript POST needs no turn lease, so a message
// committed between page reads could escape the check (#687). The backend
// instead reads every athlete message, and their exact count, in a single
// statement. Null means it could not return all of them within its bounds.
async function readUserMessageSnapshot(
  request: TranscriptRequest,
): Promise<UIMessage[] | null> {
  const snapshot = await readTranscriptJson(
    request,
    `${request.baseUrl}/api/chat/messages/user-snapshot`,
    {
      label: "transcript snapshot",
      schema: chatUserMessageSnapshotSchema,
      timeoutMs: LEGACY_LOOKUP_TIMEOUT_MS,
    },
  );
  return snapshot.complete ? snapshot.messages.map(toUiMessage) : null;
}

function updateMatches(
  messages: UIMessage[],
  candidates: Map<string, string | null>,
  ambiguous: Set<string>,
): void {
  for (const message of messages) {
    if (message.role !== "user") continue;
    const [item] = toAgentInputItems([message]);
    if (!item) continue;
    const text = transcriptText(item);
    if (!candidates.has(text)) continue;
    const previous = candidates.get(text);
    if (previous && previous !== message.id) ambiguous.add(text);
    candidates.set(text, message.id);
  }
}

function duplicateText(
  items: AgentInputItem[],
  candidates: Map<string, string | null>,
): Set<string> {
  const ambiguous = new Set<string>();
  const seen = new Set<string>();
  for (const item of items) {
    const text = transcriptText(item);
    if (!candidates.has(text)) continue;
    if (seen.has(text)) ambiguous.add(text);
    seen.add(text);
  }
  return ambiguous;
}

// Recover legacy provenance only for exact text unique in both the replay
// window and one snapshot of the authenticated athlete's transcript. Without a
// complete snapshot uniqueness is unknown, so leave those items unsourced (the
// summary can still use the text). Compaction read the replay window before
// this lookup and legacy items predate provenance markers, so a message
// committed after the snapshot is a later send, not the one a legacy item came
// from.
export async function lookupLegacyTranscriptSources(
  request: TranscriptRequest,
  items: AgentInputItem[],
  evicted: AgentInputItem[] = items,
): Promise<Map<AgentInputItem, string>> {
  const matches = new Map<AgentInputItem, string>();
  const wanted = evicted.flatMap((item) => {
    if ("transcriptMessageId" in item) return [];
    const text = transcriptText(item);
    return text ? [{ item, text }] : [];
  });
  if (!wanted.length) return matches;

  const messages = await readUserMessageSnapshot(request);
  if (messages === null) return matches;
  const candidates = new Map(
    wanted.map(({ text }) => [text, null as string | null]),
  );
  const ambiguous = duplicateText(items, candidates);
  updateMatches(messages, candidates, ambiguous);
  for (const { item, text } of wanted) {
    const id = candidates.get(text);
    if (id && !ambiguous.has(text)) matches.set(item, id);
  }
  return matches;
}
