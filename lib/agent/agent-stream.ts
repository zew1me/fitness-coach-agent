import type { RunStreamEvent } from "@openai/agents";
import type { UIMessageStreamWriter } from "ai";

import { defaultLogger, type Logger } from "../logger";

export type StreamTextState = {
  lastToolCall?: { name: string; callId: string; output?: unknown };
  textId: string;
  textStarted: boolean;
};

function record(value: unknown): Record<string, unknown> | null {
  return value !== null && typeof value === "object" && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : null;
}

// Non-string values are already parsed JS objects — pass through as-is.
// Strings are JSON-decoded; unparseable strings fall back to {}.
function parseToolInput(value: unknown): unknown {
  if (typeof value !== "string") return value;
  try {
    return JSON.parse(value) as unknown;
  } catch {
    return {};
  }
}

function callIdentity(rawItem: Record<string, unknown>): {
  callId: string;
  name: string;
} | null {
  const callId = rawItem["callId"] ?? rawItem["id"];
  const name = rawItem["name"];
  return typeof callId === "string" && typeof name === "string"
    ? { callId, name }
    : null;
}

function warnUnhandledTextLikeType(
  data: Record<string, unknown> | null,
  logger: Logger,
): void {
  const t = data?.["type"];
  if (typeof t === "string" && (t.includes("text") || t.includes("delta"))) {
    logger.warn("coach-stream: unhandled text-like event type", {
      type: t,
    });
  }
}

function handleModelDelta(
  event: Extract<RunStreamEvent, { type: "raw_model_stream_event" }>,
  writer: UIMessageStreamWriter,
  state: StreamTextState,
  logger: Logger,
): void {
  const data = record(event.data);
  if (data?.["type"] !== "output_text_delta") {
    warnUnhandledTextLikeType(data, logger);
    return;
  }
  const delta = data["delta"];
  if (typeof delta !== "string" || delta.length === 0) return;
  if (!state.textStarted) {
    logger.info("coach-stream: text streaming started", {
      id: state.textId,
    });
    writer.write({ type: "text-start", id: state.textId });
    state.textStarted = true;
  }
  writer.write({ type: "text-delta", id: state.textId, delta });
}

function handleRunItem(
  event: Extract<RunStreamEvent, { type: "run_item_stream_event" }>,
  writer: UIMessageStreamWriter,
  state: StreamTextState,
): void {
  const rawItem = record(event.item.rawItem);
  if (rawItem === null) return;
  const identity = callIdentity(rawItem);
  if (identity === null) return;

  if (event.name === "tool_called") {
    state.lastToolCall = identity;
    writer.write({
      type: "tool-input-available",
      toolCallId: identity.callId,
      toolName: identity.name,
      input: parseToolInput(rawItem["arguments"]),
    });
  } else if (event.name === "tool_output") {
    const output = record(event.item)?.["output"] ?? null;
    if (state.lastToolCall?.callId === identity.callId) {
      state.lastToolCall.output = output;
    }
    writer.write({
      type: "tool-output-available",
      toolCallId: identity.callId,
      output,
    });
  }
}

export function writeAgentStreamEvent(
  event: RunStreamEvent,
  writer: UIMessageStreamWriter,
  state: StreamTextState,
  logger: Logger = defaultLogger,
): void {
  if (event.type === "raw_model_stream_event") {
    handleModelDelta(event, writer, state, logger);
  } else if (event.type === "run_item_stream_event") {
    handleRunItem(event, writer, state);
  }
}

export function finishAgentText(
  writer: UIMessageStreamWriter,
  state: StreamTextState,
): void {
  if (!state.textStarted) return;
  writer.write({ type: "text-end", id: state.textId });
}
