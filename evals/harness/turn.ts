/**
 * Runs one athlete turn through the coach orchestrator directly (not the HTTP chat
 * route), mirroring what app/api/chat/route.ts does around `streamCoachTurn`: persist the
 * user message, load the athlete context, run the durable-session turn on the real model
 * ladder, then drain the stream so the assistant reply is persisted before checks read
 * the database.
 */
import { randomUUID } from "node:crypto";

import type { UIMessage } from "ai";

import type { streamCoachTurn as StreamCoachTurn } from "../../lib/agent/orchestrator";
import type { AthleteContextBundle } from "../../lib/agent/types";
import type { Logger, LogAttributes } from "../../lib/logger";
import { coachDataChangesSchema } from "../../lib/schemas";

import {
  parseUiStream,
  summarizeStream,
  type installFetchRecorder,
  type TurnTrajectory,
} from "./trajectory";

const REQUEST_TIMEOUT_MS = 20_000;
// A distinctive stream error text lets the report separate a crashed turn from a
// coach reply that merely says it is unavailable.
const STREAM_ERROR_MESSAGE = "[eval] coach turn failed";

export type TurnDependencies = {
  recorder: ReturnType<typeof installFetchRecorder>;
  streamCoachTurn: typeof StreamCoachTurn;
  verbose: boolean;
};

export type TurnRequest = {
  accessToken: string;
  baseUrl: string;
  tavilyMcpUrl?: string;
  text: string;
  timeZone: string;
};

async function postJson(
  url: string,
  accessToken: string,
  body: unknown,
): Promise<unknown> {
  const response = await fetch(url, {
    method: "POST",
    headers: {
      Authorization: `Bearer ${accessToken}`,
      "Content-Type": "application/json",
    },
    body: JSON.stringify(body),
    signal: AbortSignal.timeout(REQUEST_TIMEOUT_MS),
  });
  if (!response.ok) {
    const detail = await response.text().catch(() => "");
    throw new Error(
      `POST ${new URL(url).pathname} failed: HTTP ${response.status} ${detail.slice(0, 500)}`,
    );
  }
  return await response.json();
}

async function loadAthleteContext(
  request: TurnRequest,
): Promise<AthleteContextBundle> {
  const context = (await postJson(
    `${request.baseUrl}/api/engine/get-athlete-summary`,
    request.accessToken,
    {},
  )) as AthleteContextBundle;
  if (context.data_changes !== undefined) {
    context.data_changes = coachDataChangesSchema.parse(context.data_changes);
  }
  return context;
}

/** Keeps warnings and errors as readable failure reasons; echoes them when verbose. */
function capturingLogger(sink: string[], verbose: boolean): Logger {
  const write =
    (level: "debug" | "info" | "warn" | "error") =>
    (message: string, attributes?: LogAttributes): void => {
      if (level === "warn" || level === "error") {
        sink.push(
          `${level}: ${message}${attributes ? ` ${JSON.stringify(attributes)}` : ""}`,
        );
      }
      if (verbose)
        console.error(`[coach ${level}] ${message}`, attributes ?? "");
    };
  return {
    debug: write("debug"),
    info: write("info"),
    warn: write("warn"),
    error: write("error"),
  };
}

export async function runCoachTurn(
  request: TurnRequest,
  deps: TurnDependencies,
): Promise<TurnTrajectory> {
  const messageId = randomUUID();
  const message: UIMessage = {
    id: messageId,
    role: "user",
    parts: [{ type: "text", text: request.text }],
  };
  await postJson(`${request.baseUrl}/api/chat/messages`, request.accessToken, {
    id: messageId,
    role: "user",
    parts: message.parts,
    metadata: { message_kind: "user_turn", client_message_id: messageId },
  });
  const context = await loadAthleteContext(request);

  const logs: string[] = [];
  deps.recorder.begin();
  const started = performance.now();
  const response = deps.streamCoachTurn({
    accessToken: request.accessToken,
    baseUrl: request.baseUrl,
    context,
    logger: capturingLogger(logs, deps.verbose),
    messages: [message],
    streamErrorMessage: STREAM_ERROR_MESSAGE,
    timeZone: request.timeZone,
    useDurableSession: true,
    ...(request.tavilyMcpUrl ? { tavilyMcpUrl: request.tavilyMcpUrl } : {}),
  });
  const body = await response.text();
  const durationMs = Math.round(performance.now() - started);
  const recorded = deps.recorder.end();
  const stream = summarizeStream(parseUiStream(body));

  return {
    durationMs,
    engineCalls: recorded.engineCalls,
    errors: [...stream.errors, ...logs],
    models: recorded.models,
    reply: stream.reply,
    searchCalls: recorded.searchCalls,
    toolCalls: stream.toolCalls,
    toolsOffered: recorded.toolsOffered,
  };
}
