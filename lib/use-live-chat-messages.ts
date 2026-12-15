import { useChat, type UseChatHelpers } from "@ai-sdk/react";
import { DefaultChatTransport, type UIMessage } from "ai";
import { type RefObject, useCallback, useEffect, useMemo, useRef } from "react";

import {
  ChatRequestError,
  chatRequestErrorFromResponse,
} from "./chat-request-error";
import { toLiveChatMessage, toUiMessage } from "./chat-ui-messages";
import type { ChatMessage } from "./types";

type LiveChatMessages = Pick<UseChatHelpers<UIMessage>, "setMessages"> & {
  displayedMessages: ChatMessage[];
  sendMessage: (
    ..._args: Parameters<UseChatHelpers<UIMessage>["sendMessage"]>
  ) => Promise<ChatMessage | null>;
};

// Read and clear values filled by send callbacks. A function call also keeps
// TypeScript from narrowing the ref to `null` across the awaited send.
function takeRefValue<T>(ref: RefObject<T | null>): T | null {
  const value = ref.current;
  ref.current = null;
  return value;
}

function browserTimeZone(): string {
  return Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC";
}

/**
 * Bridges the persisted thread into the AI SDK chat and merges the SDK's live
 * (streaming or optimistic) messages back onto the persisted rows.
 */
export function useLiveChatMessages(
  persistedMessages: ChatMessage[],
  threadId: string,
  userId: string,
): LiveChatMessages {
  const knownPersistedMessageIdsRef = useRef<Set<string>>(new Set());
  const chatMessages = useMemo<UIMessage[]>(
    () => persistedMessages.map(toUiMessage),
    [persistedMessages],
  );
  // useChat keeps its own initial message state after thread refreshes. Track
  // loaded DB ids so rows that page out of a refreshed slice are not replayed
  // later as if they were new live messages.
  const persistedMessageIds = useMemo(() => {
    const ids = new Set<string>();
    for (const message of persistedMessages) {
      ids.add(message.id);
    }
    return ids;
  }, [persistedMessages]);
  useEffect(() => {
    for (const message of persistedMessages) {
      knownPersistedMessageIdsRef.current.add(message.id);
    }
  }, [persistedMessages]);
  // The AI SDK's sendMessage resolves (it only records an error status) when
  // the POST itself fails, e.g. a lease-conflict 409 or the route's 503. Record
  // those pre-stream failures here so sendMessage can rethrow them to the
  // caller, which restores the draft and shows the message (#346). Errors
  // inside an already-started stream are not recorded: the assistant has
  // replied with its own error text by then and the turn is persisted.
  const requestFailureRef = useRef<ChatRequestError | null>(null);
  const completedReplyRef = useRef<UIMessage | null>(null);
  const {
    messages: liveMessages,
    sendMessage: sdkSendMessage,
    setMessages,
  } = useChat({
    id: threadId,
    messages: chatMessages,
    onFinish: ({ message, isAbort, isError, finishReason }) => {
      // Resolution alone isn't a receipt: the SDK can also resolve on abort,
      // stream error, or EOF without the server's explicit successful finish.
      if (
        !isAbort &&
        !isError &&
        finishReason === "stop" &&
        message.role === "assistant" &&
        message.parts.some((part) => part.type !== "step-start")
      ) {
        completedReplyRef.current = message;
      }
    },
    transport: new DefaultChatTransport({
      api: "/api/chat",
      credentials: "include",
      fetch: async (input, init): Promise<Response> => {
        let response: Response;
        try {
          response = await fetch(input, init);
        } catch (error) {
          if (!init?.signal?.aborted) {
            requestFailureRef.current = new ChatRequestError(
              "Unable to reach the coach. Check your connection and try again.",
            );
          }
          throw error;
        }
        if (!response.ok) {
          requestFailureRef.current = await chatRequestErrorFromResponse(
            response.clone(),
          );
        }
        return response;
      },
      headers: (): Record<string, string> => ({
        "X-Athlete-Timezone": browserTimeZone(),
      }),
      prepareSendMessagesRequest: ({
        messages,
      }): { body: Record<string, unknown> } => ({
        body:
          process.env["NEXT_PUBLIC_COACH_CONTEXT_STRATEGY"] === "full_history"
            ? { messages }
            : { message: messages.at(-1) },
      }),
    }),
  });
  const displayedMessages = useMemo<ChatMessage[]>(() => {
    const knownPersistedMessageIds = knownPersistedMessageIdsRef.current;
    const additional = liveMessages
      .filter(
        (m) =>
          !persistedMessageIds.has(m.id) && !knownPersistedMessageIds.has(m.id),
      )
      .map((m) => toLiveChatMessage(m, threadId, userId))
      .filter((m): m is ChatMessage => m !== null && m.parts.length > 0);
    return [...persistedMessages, ...additional];
  }, [liveMessages, persistedMessageIds, persistedMessages, threadId, userId]);

  const sendMessage = useCallback<LiveChatMessages["sendMessage"]>(
    async (...args) => {
      takeRefValue(requestFailureRef);
      takeRefValue(completedReplyRef);
      await sdkSendMessage(...args);
      const failure = takeRefValue(requestFailureRef);
      if (failure !== null) throw failure;
      const reply = takeRefValue(completedReplyRef);
      return reply === null ? null : toLiveChatMessage(reply, threadId, userId);
    },
    [sdkSendMessage, threadId, userId],
  );

  return { displayedMessages, sendMessage, setMessages };
}
