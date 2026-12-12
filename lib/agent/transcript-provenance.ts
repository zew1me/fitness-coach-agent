import type { AgentInputItem } from "@openai/agents";
import type { UIMessage } from "ai";

import { toUiMessage } from "../chat-ui-messages";
import { chatMessagePageSchema } from "../schemas";

import { toAgentInputItems } from "./agent-input";
import { transcriptText } from "./compaction-history";
import { fetchSignalWithTimeout } from "./fetch-signal";

const PAGE_TIMEOUT_MS = 10_000;
const LEGACY_LOOKUP_TIMEOUT_MS = 8_000;
const MAX_LEGACY_PAGES = 10;

type TranscriptRequest = {
  accessToken: string;
  baseUrl: string;
  extraHeaders?: Record<string, string>;
  signal?: AbortSignal;
};

type TranscriptPage = { messages: UIMessage[]; next_cursor: string | null };

export async function readTranscriptPage(
  request: TranscriptRequest,
  before: string | null,
): Promise<TranscriptPage> {
  const query = new URLSearchParams({ limit: "100" });
  if (before) query.set("before", before);
  const response = await fetch(
    `${request.baseUrl}/api/chat/messages?${query}`,
    {
      headers: {
        Authorization: `Bearer ${request.accessToken}`,
        ...request.extraHeaders,
      },
      signal: fetchSignalWithTimeout(request.signal, PAGE_TIMEOUT_MS),
    },
  );
  if (!response.ok)
    throw new Error(`Unable to read transcript (${response.status})`);
  try {
    const page = chatMessagePageSchema.parse(await response.json());
    return {
      messages: page.messages.map(toUiMessage),
      next_cursor: page.next_cursor,
    };
  } catch {
    throw new Error("Invalid transcript response");
  }
}

function updateMatches(
  page: TranscriptPage,
  candidates: Map<string, string | null>,
  ambiguous: Set<string>,
): void {
  for (const message of page.messages) {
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

// Recover legacy provenance only for exact, unique text in the authenticated
// athlete's transcript. An incomplete scan cannot establish uniqueness, so
// leave those items unsourced (the summary can still use the text).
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

  const candidates = new Map(
    wanted.map(({ text }) => [text, null as string | null]),
  );
  const ambiguous = duplicateText(items, candidates);
  const lookup = {
    ...request,
    signal: fetchSignalWithTimeout(request.signal, LEGACY_LOOKUP_TIMEOUT_MS),
  };
  let before: string | null = null;
  for (let n = 0; n < MAX_LEGACY_PAGES; n += 1) {
    // Pagination is ordered by the cursor returned by the preceding page.
    // react-doctor-disable-next-line react-doctor/async-await-in-loop
    const page = await readTranscriptPage(lookup, before);
    updateMatches(page, candidates, ambiguous);
    before = page.next_cursor;
    if (before === null) break;
  }
  if (before !== null) return matches;
  for (const { item, text } of wanted) {
    const id = candidates.get(text);
    if (id && !ambiguous.has(text)) matches.set(item, id);
  }
  return matches;
}
