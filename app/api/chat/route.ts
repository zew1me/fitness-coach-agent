import { isDeepStrictEqual } from "node:util";

import * as Sentry from "@sentry/nextjs";
import { type UIMessage } from "ai";
import { after } from "next/server";

import {
  CHAT_TURN_LEASE_TTL_SECONDS,
  acquireChatTurnLease,
  LeaseAcquisitionError,
  LeaseReleaseError,
  releaseChatTurnLease,
} from "../../../lib/agent/lease-client";
import {
  appendImageExtractionsToMessages,
  convertUnsupportedFilePartsToText,
  selectMessagesForModel,
} from "../../../lib/agent/message-context";
import { streamCoachTurn } from "../../../lib/agent/orchestrator";
import type { AthleteContextBundle } from "../../../lib/agent/types";
import { createLogger, type Logger } from "../../../lib/logger";
import {
  chatMessageSchema,
  chatRequestBodySchema,
  coachDataChangesSchema,
  type ChatRequestBody,
} from "../../../lib/schemas";
import { buildTavilyMcpUrl } from "../../../lib/site";

export const runtime = "nodejs";

type BrowserTokenResponse = {
  access_token: string;
  user_id: string;
};

type LatestUserTurn = {
  id: string;
  parts: UIMessage["parts"];
};

const AUTH_UNAVAILABLE_MESSAGE =
  "Something went wrong. Please refresh and try again.";

const BROWSER_TOKEN_TIMEOUT_MS = 5_000;
const ATHLETE_CONTEXT_TIMEOUT_MS = 20_000;
const PERSIST_MESSAGE_TIMEOUT_MS = 10_000;
const SCREENSHOT_ANALYSIS_TIMEOUT_MS = 180_000;
const COACH_UNAVAILABLE_MESSAGE =
  "Coach is out to lunch. Please try again later.";
// Another turn on this thread still holds the lease. It is renewed while that
// turn streams and lapses CHAT_TURN_LEASE_TTL_SECONDS after it stops, so the
// athlete can retry within about a minute (#346).
const COACH_BUSY_MESSAGE =
  "Coach is deep in contemplation. Please try again in a minute.";

function jsonError(message: string, status: number): Response {
  return Response.json({ error: message }, { status });
}

function requestOrigin(request: Request): string {
  const url = new URL(request.url);
  return `${url.protocol}//${url.host}`;
}

function vercelProtectionBypassHeaders(): Record<string, string> {
  const bypassSecret = process.env["VERCEL_AUTOMATION_BYPASS_SECRET"];
  return bypassSecret ? { "x-vercel-protection-bypass": bypassSecret } : {};
}

function browserTimeZone(request: Request): string | undefined {
  return request.headers.get("x-athlete-timezone") ?? undefined;
}

function safeErrorMessage(error: unknown): string {
  const msg = error instanceof Error ? error.message : String(error);
  return msg.replace(/((?:tavilyApiKey|api[_-]?key|key)=)[^&\s]+/gi, "$1***");
}

async function loadBrowserToken(
  request: Request,
  logger: Logger,
): Promise<BrowserTokenResponse | null> {
  const cookie = request.headers.get("cookie");
  if (!cookie?.includes("coach_browser_session=")) {
    return null;
  }

  const response = await fetch(
    `${requestOrigin(request)}/api/oauth/browser-token`,
    {
      method: "POST",
      headers: { cookie, ...vercelProtectionBypassHeaders() },
      signal: AbortSignal.timeout(BROWSER_TOKEN_TIMEOUT_MS),
    },
  );
  if (!response.ok) {
    logger.error("chat: browser token fetch failed", {
      status: response.status,
    });
    throw new Error(
      `Browser token fetch failed with status ${response.status}`,
    );
  }
  return (await response.json()) as BrowserTokenResponse;
}

async function loadAthleteContext(
  request: Request,
  token: BrowserTokenResponse,
  logger: Logger,
): Promise<AthleteContextBundle> {
  const response = await fetch(
    `${requestOrigin(request)}/api/engine/get-athlete-summary`,
    {
      method: "POST",
      headers: {
        Authorization: `Bearer ${token.access_token}`,
        "Content-Type": "application/json",
        ...vercelProtectionBypassHeaders(),
      },
      body: JSON.stringify({}),
      signal: AbortSignal.timeout(ATHLETE_CONTEXT_TIMEOUT_MS),
    },
  );

  if (!response.ok) {
    logger.error("chat: athlete context load failed", {
      status: response.status,
    });
    throw new Error("Unable to load athlete context.");
  }

  const context = (await response.json()) as AthleteContextBundle;
  // Validate the application event boundary before using it in model instructions or receipts.
  if (context.data_changes !== undefined) {
    context.data_changes = coachDataChangesSchema.parse(context.data_changes);
  }
  return context;
}

function summarizeLatestUserTurn(messages: UIMessage[]): LatestUserTurn | null {
  for (let i = messages.length - 1; i >= 0; i--) {
    const message = messages[i];
    if (message?.role !== "user") continue;
    return {
      id: message.id,
      parts: message.parts,
    };
  }
  return null;
}

function messagesForContextStrategy(
  parsedBody: ChatRequestBody,
  strategy: string,
): UIMessage[] {
  if (strategy === "full_history") {
    if ("messages" in parsedBody) {
      return parsedBody.messages as UIMessage[];
    }
    return [parsedBody.message] as UIMessage[];
  }
  if ("message" in parsedBody) {
    return [parsedBody.message] as UIMessage[];
  }
  return parsedBody.messages.slice(-1) as UIMessage[];
}

async function persistUserMessage(
  request: Request,
  token: BrowserTokenResponse,
  turn: LatestUserTurn | null,
  logger: Logger,
): Promise<string | undefined> {
  if (!turn || turn.parts.length === 0) return undefined;
  try {
    const response = await fetch(
      `${requestOrigin(request)}/api/chat/messages`,
      {
        method: "POST",
        headers: {
          Authorization: `Bearer ${token.access_token}`,
          "Content-Type": "application/json",
          ...vercelProtectionBypassHeaders(),
        },
        body: JSON.stringify({
          id: turn.id,
          role: "user",
          parts: turn.parts,
          metadata: { message_kind: "user_turn", client_message_id: turn.id },
        }),
        signal: AbortSignal.timeout(PERSIST_MESSAGE_TIMEOUT_MS),
      },
    );
    if (!response.ok) {
      logger.error("chat: persist user message failed", {
        status: response.status,
      });
      return undefined;
    }
    // An idempotent insert can return an older row for the same UUID. Cite
    // only a receipt for these exact parts, using the server's canonical ID.
    const saved = chatMessageSchema.parse(await response.json());
    if (saved.role !== "user" || !isDeepStrictEqual(saved.parts, turn.parts)) {
      logger.warn(
        "chat: saved transcript row does not match the submitted turn",
      );
      return undefined;
    }
    return saved.id;
  } catch (error) {
    logger.error("chat: persist user message error", {
      error: safeErrorMessage(error),
    });
    return undefined;
  }
}

async function extractImageContent(
  request: Request,
  token: BrowserTokenResponse,
  imageUrl: string,
  logger: Logger,
): Promise<{
  data: unknown;
  screenshot_type: string;
  image_object_key?: string;
} | null> {
  try {
    const response = await fetch(
      `${requestOrigin(request)}/api/engine/analyze-screenshot`,
      {
        method: "POST",
        headers: {
          Authorization: `Bearer ${token.access_token}`,
          "Content-Type": "application/json",
          ...vercelProtectionBypassHeaders(),
        },
        body: JSON.stringify({ image_url: imageUrl }),
        signal: AbortSignal.timeout(SCREENSHOT_ANALYSIS_TIMEOUT_MS),
      },
    );

    if (!response.ok) {
      return null;
    }

    const payload = (await response.json()) as {
      data?: unknown;
      screenshot_type?: unknown;
      image_object_key?: unknown;
    };
    return {
      data: payload.data ?? {},
      ...(typeof payload.image_object_key === "string"
        ? { image_object_key: payload.image_object_key }
        : {}),
      screenshot_type:
        typeof payload.screenshot_type === "string"
          ? payload.screenshot_type
          : "unknown",
    };
  } catch (error) {
    logger.warn("chat: screenshot extraction failed", {
      error: safeErrorMessage(error),
    });
    return null;
  }
}

function deferLeaseCleanup(
  lease: Parameters<typeof releaseChatTurnLease>[0],
): (finish: () => Promise<void>) => void {
  let finishAfterResponse: (() => Promise<void>) | undefined;
  let cleanupStarted = false;
  after(async () => {
    cleanupStarted = true;
    // The orchestrator hands off renewal and release with deferred compaction;
    // the fallback release must never race that write.
    if (finishAfterResponse) {
      await finishAfterResponse();
      return;
    }
    try {
      await releaseChatTurnLease(lease);
    } catch (error) {
      if (error instanceof LeaseReleaseError && error.status === 409) return;
      Sentry.captureException(error, {
        tags: { subsystem: "lease-release-after" },
        extra: { leaseId: lease.leaseId },
      });
    }
  });
  return (finish) => {
    if (cleanupStarted)
      throw new Error("Chat response cleanup already started");
    finishAfterResponse = finish;
  };
}

async function handleChatRequest(
  request: Request,
  token: BrowserTokenResponse,
  logger: Logger,
): Promise<Response> {
  let parsedBody: ChatRequestBody;
  try {
    const serialized = await request.text();
    if (new TextEncoder().encode(serialized).byteLength > 256 * 1024) {
      return jsonError("Turn exceeds the 256 KiB request limit.", 413);
    }
    parsedBody = chatRequestBodySchema.parse(JSON.parse(serialized));
  } catch {
    return jsonError("Invalid request body.", 400);
  }
  const strategy = process.env["COACH_CONTEXT_STRATEGY"] ?? "session";
  const messages = messagesForContextStrategy(parsedBody, strategy);
  const baseUrl = requestOrigin(request);
  // The browser supplies an IANA timezone so coach dates and clock times agree
  // with what the athlete sees; prompt construction validates it before use.
  const timeZone = browserTimeZone(request);
  const extraHeaders = vercelProtectionBypassHeaders();
  const leaseId = crypto.randomUUID();
  const deferTurnCompletion = deferLeaseCleanup({
    accessToken: token.access_token,
    baseUrl,
    extraHeaders,
    leaseId,
  });
  const acquiredLease =
    strategy === "full_history"
      ? undefined
      : await acquireChatTurnLease({
          accessToken: token.access_token,
          baseUrl,
          extraHeaders,
          leaseId,
          signal: request.signal,
          ttlSeconds: CHAT_TURN_LEASE_TTL_SECONDS,
        });
  logger.info("chat turn start", {
    user_id: token.user_id,
    message_count: messages.length,
    context_strategy: strategy,
  });
  const persistence = persistUserMessage(
    request,
    token,
    summarizeLatestUserTurn(messages),
    logger,
  );
  const [modelMessages, persistedUserMessageId, context] = await Promise.all([
    appendImageExtractionsToMessages(
      convertUnsupportedFilePartsToText(selectMessagesForModel(messages)),
      ({ imageUrl }) => extractImageContent(request, token, imageUrl, logger),
    ),
    persistence,
    loadAthleteContext(request, token, logger),
  ]).catch(async (error: unknown) => {
    // The draft write started under this lease. Let its bounded attempt settle
    // before releasing the lease, without waiting for a pending screenshot.
    await persistence;
    throw error;
  });

  const tavilyApiKey = process.env["TAVILY_API_KEY"];
  const tavilyMcpUrl = tavilyApiKey
    ? buildTavilyMcpUrl(tavilyApiKey)
    : undefined;

  return streamCoachTurn({
    accessToken: token.access_token,
    ...(acquiredLease ? { acquiredLease } : {}),
    baseUrl,
    context,
    deferTurnCompletion,
    extraHeaders,
    leaseId,
    logger,
    messages: modelMessages,
    messagesAreModelSelected: true,
    ...(persistedUserMessageId ? { persistedUserMessageId } : {}),
    useDurableSession: strategy !== "full_history",
    signal: request.signal,
    streamErrorMessage: COACH_UNAVAILABLE_MESSAGE,
    timeZone,
    ...(tavilyMcpUrl ? { tavilyMcpUrl } : {}),
  });
}

export async function POST(request: Request): Promise<Response> {
  // Route handlers cannot take extra arguments, so the default Sentry + console
  // logger is built here and passed down; every helper below receives it.
  const logger = createLogger();
  after(async () => {
    try {
      const flushed = await Sentry.flush(5000);
      if (!flushed) {
        // The console sink is what still reaches Vercel when this fires.
        logger.warn("chat: Sentry.flush timed out; some spans may be lost");
      }
    } catch (error) {
      logger.error("chat: Sentry.flush threw unexpectedly", {
        error: String(error),
      });
    }
  });

  let token: BrowserTokenResponse | null;
  try {
    token = await loadBrowserToken(request, logger);
  } catch (error) {
    logger.error("chat: loadBrowserToken failed", {
      error: safeErrorMessage(error),
      stack: error instanceof Error ? error.stack : undefined,
    });
    return jsonError(AUTH_UNAVAILABLE_MESSAGE, 503);
  }

  if (token === null) {
    logger.warn("chat: missing browser session cookie");
    return jsonError("Missing browser session cookie.", 401);
  }

  try {
    return await handleChatRequest(request, token, logger);
  } catch (error) {
    if (error instanceof LeaseAcquisitionError && error.status === 409) {
      logger.info("chat: turn lease already held");
      return new Response(COACH_BUSY_MESSAGE, { status: 409 });
    }
    logger.error("chat: POST error", { error: safeErrorMessage(error) });
    return new Response(COACH_UNAVAILABLE_MESSAGE, { status: 503 });
  }
}
