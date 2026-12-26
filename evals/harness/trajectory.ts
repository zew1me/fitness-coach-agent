/**
 * Records what a coach turn did: the reply, the tool-call trajectory, backend writes and
 * which model served it.
 *
 * Two sources are combined. The UI message stream (what the athlete's browser sees)
 * carries the lead coach's tool calls and reply text. A global fetch recorder sees every
 * HTTP call the turn makes, including engine calls from specialists that never reach the
 * lead stream, and the model named in each OpenAI request.
 */
import { describeError, type ErrorDetails } from "../../lib/error-details";

export type ToolCall = {
  args: unknown;
  callId: string;
  output?: unknown;
  tool: string;
};

export type HttpCall = {
  body: unknown;
  method: string;
  path: string;
  status: number | null;
};

export type TurnAttachmentRecord = {
  filename: string;
  mediaType: string;
};

export type TurnTrajectory = {
  attachments?: TurnAttachmentRecord[];
  durationMs: number;
  engineCalls: HttpCall[];
  /** Warnings and errors the orchestrator logged; informational, they do not fail a turn. */
  logs: string[];
  models: string[];
  reply: string;
  searchCalls: number;
  /** Error chunks in the UI stream: the turn failed, whatever the checks say. */
  streamErrors: string[];
  toolCalls: ToolCall[];
  /** Tool names offered to the model, so "never offered" and "not chosen" differ. */
  toolsOffered: string[];
};

const DATA_URL_PATTERN =
  /data:([^,;]+(?:;[^,;]+)*);base64,([A-Za-z0-9+/=_-]+)/g;

/** Replaces inline base64 data URLs with a compact marker before storing trajectories. */
export function redactDataUrls(value: unknown): unknown {
  if (typeof value === "string") {
    return value.replace(
      DATA_URL_PATTERN,
      (_match, mime: string, payload: string) =>
        `[data-url:${mime}; ${payload.length} chars redacted]`,
    );
  }
  if (Array.isArray(value)) {
    return value.map((item) => redactDataUrls(item));
  }
  if (value !== null && typeof value === "object") {
    return Object.fromEntries(
      Object.entries(value).map(([key, item]) => [key, redactDataUrls(item)]),
    );
  }
  return value;
}

type StreamChunk = Record<string, unknown> & { type?: unknown };

/** Splits a UI message stream (server-sent events) into its JSON chunks. */
export function parseUiStream(text: string): StreamChunk[] {
  const chunks: StreamChunk[] = [];
  for (const event of text.split("\n\n")) {
    for (const line of event.split("\n")) {
      if (!line.startsWith("data:")) continue;
      const data = line.slice("data:".length).trim();
      if (!data || data === "[DONE]") continue;
      try {
        const parsed: unknown = JSON.parse(data);
        if (parsed !== null && typeof parsed === "object") {
          chunks.push(parsed as StreamChunk);
        }
      } catch {
        // A malformed line is reported through the missing reply, not here.
      }
    }
  }
  return chunks;
}

type StreamSummary = {
  errors: string[];
  reply: string;
  toolCalls: Map<string, ToolCall>;
};

const CHUNK_HANDLERS: Record<
  string,
  (chunk: StreamChunk, summary: StreamSummary) => void
> = {
  "text-delta"(chunk, summary) {
    if (typeof chunk["delta"] === "string") summary.reply += chunk["delta"];
  },
  "tool-input-available"(chunk, summary) {
    const callId = String(chunk["toolCallId"] ?? summary.toolCalls.size);
    summary.toolCalls.set(callId, {
      args: redactDataUrls(chunk["input"]),
      callId,
      tool: String(chunk["toolName"] ?? "unknown"),
    });
  },
  "tool-output-available"(chunk, summary) {
    const call = summary.toolCalls.get(String(chunk["toolCallId"]));
    if (call) call.output = redactDataUrls(chunk["output"]);
  },
  error(chunk, summary) {
    summary.errors.push(String(chunk["errorText"] ?? "stream error"));
  },
};

export function summarizeStream(chunks: StreamChunk[]): {
  errors: string[];
  reply: string;
  toolCalls: ToolCall[];
} {
  const summary: StreamSummary = {
    errors: [],
    reply: "",
    toolCalls: new Map(),
  };
  for (const chunk of chunks) {
    if (typeof chunk.type === "string") {
      CHUNK_HANDLERS[chunk.type]?.(chunk, summary);
    }
  }
  return {
    errors: summary.errors,
    reply: summary.reply.trim(),
    toolCalls: [...summary.toolCalls.values()],
  };
}

function parseBody(body: unknown): unknown {
  if (typeof body !== "string") return null;
  try {
    return JSON.parse(body);
  } catch {
    return null;
  }
}

type RecordedTurn = {
  engineCalls: HttpCall[];
  models: string[];
  searchCalls: number;
  toolsOffered: string[];
};

type FetchRecorder = {
  /** Starts a fresh log for the next turn. */
  begin(): void;
  end(): RecordedTurn;
  uninstall(): void;
};

function requestUrl(input: Parameters<typeof fetch>[0]): URL {
  return new URL(
    typeof input === "string" || input instanceof URL ? input : input.url,
  );
}

function requestMethod(
  input: Parameters<typeof fetch>[0],
  init: Parameters<typeof fetch>[1],
): string {
  return (
    init?.method ?? (input instanceof Request ? input.method : "GET")
  ).toUpperCase();
}

/** Receives each request that failed in transport: `METHOD origin/path`, never a query. */
export type TransportFailureReporter = (
  request: string,
  details: ErrorDetails,
) => void;

// stderr, next to the SDK lines this explains.
const reportToStderr: TransportFailureReporter = (request, details) => {
  console.error(`[eval] ${request} failed:`, JSON.stringify(details));
};

/**
 * Whether the caller deliberately cancelled the request. An `AbortSignal.timeout()`
 * deadline also aborts the signal, but with a `TimeoutError` reason, and a timeout is
 * a failure worth reporting.
 */
function cancelledByCaller(
  input: Parameters<typeof fetch>[0],
  init: Parameters<typeof fetch>[1],
): boolean {
  const signal =
    init?.signal ?? (input instanceof Request ? input.signal : undefined);
  if (!signal?.aborted) return false;
  // Any value can be an abort reason; only a TimeoutError marks an expired deadline.
  const reason = signal.reason as { name?: unknown } | null | undefined;
  return reason?.name !== "TimeoutError";
}

function offeredToolNames(tools: unknown): string[] {
  if (!Array.isArray(tools)) return [];
  return tools
    .map((entry: unknown) => (entry as { name?: unknown } | null)?.name)
    .filter((name): name is string => typeof name === "string");
}

/** Notes the model of an OpenAI Responses call and Tavily MCP tool calls. */
function noteThirdPartyCall(
  log: RecordedTurn,
  url: URL,
  method: string,
  body: unknown,
): void {
  const fields = (body ?? {}) as {
    method?: unknown;
    model?: unknown;
    tools?: unknown;
  };
  if (
    url.hostname === "api.openai.com" &&
    url.pathname.endsWith("/responses") &&
    typeof fields.model === "string"
  ) {
    log.models.push(fields.model);
    log.toolsOffered.push(...offeredToolNames(fields.tools));
  }
  if (
    url.hostname.endsWith("tavily.com") &&
    method === "POST" &&
    fields.method === "tools/call"
  ) {
    log.searchCalls += 1;
  }
}

/**
 * Wraps global fetch for the duration of a run. Only request metadata and JSON bodies
 * are kept; authorization headers and Tavily URLs (which embed the API key) are not.
 *
 * A request that fails in transport is reported with its real error, redacted (#674).
 * The Agents SDK logs a failed trace export or MCP connect only as `object`, and the
 * recorder sees the request before the SDK swallows the error. A request the caller
 * cancelled is not a failure and is not reported; one that timed out is.
 */
export function installFetchRecorder(
  backendOrigin: () => string,
  reportFailure: TransportFailureReporter = reportToStderr,
): FetchRecorder {
  const realFetch = globalThis.fetch;
  const send: typeof fetch = async (input, init) => {
    try {
      return await realFetch(input, init);
    } catch (error) {
      if (!cancelledByCaller(input, init)) {
        const url = requestUrl(input);
        reportFailure(
          `${requestMethod(input, init)} ${url.origin}${url.pathname}`,
          describeError(error, {
            secrets: [
              process.env["OPENAI_API_KEY"],
              process.env["TAVILY_API_KEY"],
            ],
          }),
        );
      }
      throw error;
    }
  };
  let log: RecordedTurn = {
    engineCalls: [],
    models: [],
    searchCalls: 0,
    toolsOffered: [],
  };

  const recording: typeof fetch = async (input, init) => {
    const url = requestUrl(input);
    const method = requestMethod(input, init);
    const body = parseBody(init?.body);
    if (
      url.origin !== backendOrigin() ||
      !url.pathname.startsWith("/api/engine/")
    ) {
      noteThirdPartyCall(log, url, method, body);
      return await send(input, init);
    }
    const call: HttpCall = {
      body: redactDataUrls(body),
      method,
      path: url.pathname,
      status: null,
    };
    log.engineCalls.push(call);
    const response = await send(input, init);
    call.status = response.status;
    return response;
  };

  globalThis.fetch = Object.assign(recording, realFetch);
  return {
    begin(): void {
      log = { engineCalls: [], models: [], searchCalls: 0, toolsOffered: [] };
    },
    end(): RecordedTurn {
      return {
        ...log,
        models: [...new Set(log.models)],
        toolsOffered: [...new Set(log.toolsOffered)].sort(),
      };
    },
    uninstall(): void {
      globalThis.fetch = realFetch;
    },
  };
}
