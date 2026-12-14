import type { AgentInputItem } from "@openai/agents";
import type { ResponseCompactionItemParam } from "openai/resources/responses/responses";

import {
  functionItemInfo,
  unsupportedFileContentToText,
} from "./responses-item-shapes";

export const HISTORY_SUMMARY_BLOCK = "compactedCoachingHistory";
export const KEEP_RECENT_TOKENS = 20_000;
const PLANNER_TAIL_TOKENS = 2_000;
const TOOL_TEXT_CHARS = 2_000;
const encoder = new TextEncoder();

export function estimateStoredContext(value: unknown): number {
  return Math.ceil(encoder.encode(JSON.stringify(value)).byteLength / 4);
}

export function transcriptMessageId(item: AgentInputItem): string | undefined {
  if (
    "transcriptMessageId" in item &&
    typeof item.transcriptMessageId === "string"
  ) {
    return item.transcriptMessageId;
  }
  return undefined;
}

export function historySummaryItem(text: string): AgentInputItem {
  const item: AgentInputItem & { coachHistorySummary: true } = {
    role: "assistant",
    status: "completed",
    content: [{ type: "output_text", text }],
    coachHistorySummary: true,
  };
  return item;
}

function isSummary(item: AgentInputItem): boolean {
  return "coachHistorySummary" in item && item.coachHistorySummary === true;
}

export function historySummary(items: AgentInputItem[]): string | undefined {
  const summary = items.find(isSummary);
  return summary ? messageText(summary) : undefined;
}

function isLegacyCompaction(item: AgentInputItem): boolean {
  return item.type === "compaction";
}

function legacyCompactionItem(
  item: AgentInputItem,
): ResponseCompactionItemParam {
  const encrypted =
    "encrypted_content" in item
      ? item.encrypted_content
      : "encryptedContent" in item
        ? item.encryptedContent
        : undefined;
  if (typeof encrypted !== "string" || !encrypted) {
    throw new Error("Legacy compaction item is missing its encrypted content");
  }
  return { type: "compaction", encrypted_content: encrypted };
}

// The difference array marks every boundary spanned by a call and its output,
// including parallel calls with interleaved results and legacy wire shapes.
function closedToolBoundaries(items: AgentInputItem[]): boolean[] {
  const first = new Map<string, number>();
  const delta = new Int32Array(items.length + 1);
  for (const [index, item] of items.entries()) {
    const callId = functionItemInfo(item)?.callId;
    if (!callId) continue;
    const start = first.get(callId);
    if (start === undefined) first.set(callId, index);
    else {
      delta[start + 1] = (delta[start + 1] ?? 0) + 1;
      delta[index + 1] = (delta[index + 1] ?? 0) - 1;
    }
  }
  let open = 0;
  return Array.from(delta, (change) => (open += change) === 0);
}

function roleIs(item: AgentInputItem | undefined, role: string): boolean {
  return item !== undefined && "role" in item && item.role === role;
}

function lastUserIndex(items: AgentInputItem[], closed?: boolean[]): number {
  for (let index = items.length - 1; index >= 0; index -= 1) {
    if (closed?.[index] !== false && roleIs(items[index], "user")) return index;
  }
  return -1;
}

// Reasoning can come immediately before an assistant preamble in the same
// provider response. Keep that prefix whenever its tool work is kept.
function assistantBoundary(items: AgentInputItem[], index: number): number {
  while (index > 0 && items[index - 1]?.type === "reasoning") index -= 1;
  return index;
}

function splitAssistantBoundary(
  items: AgentInputItem[],
  budgetStart: number,
  closed: boolean[],
): number {
  const latestUser = lastUserIndex(items);
  for (let index = budgetStart; index < items.length; index += 1) {
    if (!roleIs(items[index], "assistant")) continue;
    const boundary = assistantBoundary(items, index);
    if (boundary >= budgetStart && boundary > latestUser && closed[boundary])
      return boundary;
  }
  return -1;
}

function tailStart(items: AgentInputItem[], keepRecentTokens: number): number {
  if (!items.length) return 0;
  let budgetStart = items.length;
  let tokens = 0;
  while (budgetStart > 0) {
    tokens += estimateStoredContext(items[budgetStart - 1]);
    if (tokens > keepRecentTokens) break;
    budgetStart -= 1;
  }
  if (budgetStart === 0) return 0;

  const closed = closedToolBoundaries(items);
  const userStart = items.findIndex(
    (item, index) =>
      index >= budgetStart && closed[index] && roleIs(item, "user"),
  );
  if (userStart !== -1) return userStart;

  // Only split the latest user span, and only at a replayable assistant
  // boundary. If no such suffix fits, keep the whole last safe span.
  const splitStart = splitAssistantBoundary(items, budgetStart, closed);
  if (splitStart !== -1) return splitStart;
  return Math.max(0, lastUserIndex(items, closed));
}

type LegacyCheckpoint = {
  afterEvicted: number;
  input: ResponseCompactionItemParam;
};

function legacyCheckpoints(items: AgentInputItem[]): LegacyCheckpoint[] {
  const checkpoints: LegacyCheckpoint[] = [];
  let seen = 0;
  for (const item of items) {
    if (isLegacyCompaction(item)) {
      checkpoints.push({
        afterEvicted: seen,
        input: legacyCompactionItem(item),
      });
    } else if (!isSummary(item)) {
      seen += 1;
    }
  }
  return checkpoints;
}

function legacyAwareCut(
  items: AgentInputItem[],
  preferred: number,
  afterCheckpoint: number,
): number {
  if (preferred >= afterCheckpoint) return preferred;
  // Nothing before an opaque checkpoint may reappear after the new head.
  // If the checkpoint divides a turn/pair, advance to the next safe user
  // boundary, or summarize the old window in full when no suffix is safe.
  const closed = closedToolBoundaries(items);
  const safe = items.findIndex(
    (item, index) =>
      index >= afterCheckpoint && closed[index] && roleIs(item, "user"),
  );
  return safe === -1 ? items.length : safe;
}

type HistorySplit = {
  previousSummary: string | undefined;
  legacy: LegacyCheckpoint[];
  head: AgentInputItem[];
  turnPrefix: AgentInputItem[];
  tail: AgentInputItem[];
};

export function splitCompactionHistory(
  items: AgentInputItem[],
  keepRecentTokens: number,
): HistorySplit | null {
  const conversation = items.filter(
    (item) => !isSummary(item) && !isLegacyCompaction(item),
  );
  const legacy = legacyCheckpoints(items);
  const preferred = tailStart(conversation, keepRecentTokens);
  const cut = legacyAwareCut(
    conversation,
    preferred,
    legacy.at(-1)?.afterEvicted ?? 0,
  );
  if (cut === 0 && legacy.length === 0) return null;

  // For a split turn the model summarizes the in-progress prefix separately
  // from the rolling history, so the tail is not treated as a new athlete turn.
  const prefix = conversation.slice(0, cut);
  const openTurn =
    cut === conversation.length || roleIs(conversation[cut], "user")
      ? cut
      : Math.max(0, lastUserIndex(prefix));
  return {
    previousSummary: historySummary(items),
    legacy,
    head: prefix.slice(0, openTurn),
    turnPrefix: prefix.slice(openTurn),
    tail: conversation.slice(cut),
  };
}

function textParts(value: unknown): string {
  if (typeof value === "string") return value;
  const parts: unknown[] = Array.isArray(value) ? value : [value];
  return parts
    .flatMap((part) => {
      if (!part || typeof part !== "object" || !("type" in part)) return [];
      if (part.type === "input_file")
        return [
          unsupportedFileContentToText({ ...part, type: part.type }).text,
        ];
      if ("text" in part && typeof part.text === "string") return [part.text];
      if ("refusal" in part && typeof part.refusal === "string")
        return [part.refusal];
      return [];
    })
    .join("\n");
}

function messageText(item: AgentInputItem): string {
  return "role" in item ? textParts(item.content) : "";
}

function boundedToolText(text: string): string {
  return text.length <= TOOL_TEXT_CHARS
    ? text
    : `${text.slice(0, TOOL_TEXT_CHARS)} … [truncated]`;
}

function toolLine(
  tool: NonNullable<ReturnType<typeof functionItemInfo>>,
): string {
  if (tool.kind === "call") {
    return `[Coach tool calls]: [${tool.callId}] ${tool.name}(${boundedToolText(tool.arguments)})`;
  }
  const output = boundedToolText(textParts(tool.output));
  return output ? `[Tool result]: [${tool.callId}] ${output}` : "";
}

function visibleHistoryLine(item: AgentInputItem, source?: string): string {
  const role = roleIs(item, "user")
    ? "Athlete"
    : roleIs(item, "assistant")
      ? "Coach"
      : null;
  const text = role ? messageText(item) : "";
  return text ? `[${role}]: ${source ? `[source ${source}] ` : ""}${text}` : "";
}

export function historyLine(item: AgentInputItem, source?: string): string {
  const tool = functionItemInfo(item);
  return tool ? toolLine(tool) : visibleHistoryLine(item, source);
}

export function transcriptText(item: AgentInputItem): string {
  // Legacy provenance lookup only uses exact user text, never provider IDs or
  // model-inferred references. It deliberately ignores unmatchable items.
  return roleIs(item, "user") ? messageText(item) : "";
}

function plannerExcerpt(line: string, budget: number): string | undefined {
  const labelEnd = line.indexOf(": ") + 2;
  const prefix = `${line.slice(0, labelEnd)}[earlier text omitted] `;
  if (estimateStoredContext(prefix) >= budget) return undefined;
  // Keep the end where athletes often append a correction. Bound by the
  // same UTF-8/JSON estimate as the rest of the planner tail.
  let low = 1;
  let high = line.length - labelEnd;
  while (low <= high) {
    const middle = Math.floor((low + high) / 2);
    if (estimateStoredContext(prefix + line.slice(-middle)) <= budget)
      low = middle + 1;
    else high = middle - 1;
  }
  return high > 0 ? prefix + line.slice(-high).trimStart() : undefined;
}

export function recentPlannerHistory(items: AgentInputItem[]): string[] {
  const recent: string[] = [];
  let remaining = PLANNER_TAIL_TOKENS;
  for (let index = items.length - 1; index >= 0 && remaining > 0; index -= 1) {
    const item = items[index];
    if (!item || isSummary(item)) continue;
    const line = visibleHistoryLine(item);
    if (!line) continue;
    const cost = estimateStoredContext(line);
    if (cost > remaining) {
      const excerpt = plannerExcerpt(line, remaining);
      if (excerpt) recent.push(excerpt);
      break;
    }
    recent.push(line);
    remaining -= cost;
  }
  return recent.reverse();
}
