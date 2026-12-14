"use client";

import { QueryClientContext } from "@tanstack/react-query";
import {
  createContext,
  type ReactNode,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";

import { chatThreadQueryKey } from "../lib/chat-thread-pages";
import {
  loadChatTurnLeaseStatus,
  loadRecentChatMessages,
} from "../lib/coach-api";
import { extractAssistantReplyPreview } from "../lib/notifications";
import type { ChatMessage } from "../lib/types";

import { useNotifications } from "./notifications-provider";

export const LEASE_STATUS_POLL_INTERVAL_MS = 750;
// The lease can clear just before the assistant row is persisted. Give that
// write time to land, but don't poll forever after an abandoned/failed turn.
const RELEASED_REPLY_WAIT_MS = 10_000;
const RECENT_REPLY_PAGE_SIZE = 20;
const MAX_REPLY_LOOKUP_PAGES = 5;

type ObservedTurn = {
  kind: "observed";
  previousAssistantId: string | null;
  releasedAt: number | null;
};

type PendingTurn = ObservedTurn | { kind: "submitted" };

function isCompletedAssistantReply(
  reply: ChatMessage,
  userId: string,
): boolean {
  return (
    reply.user_id === userId &&
    reply.role === "assistant" &&
    reply.metadata["finish_reason"] === "stop"
  );
}

function newestCompletedReply(
  messages: readonly ChatMessage[],
  userId: string,
): ChatMessage | undefined {
  for (let i = messages.length - 1; i >= 0; i -= 1) {
    const message = messages[i];
    if (message !== undefined && isCompletedAssistantReply(message, userId)) {
      return message;
    }
  }
  return undefined;
}

function replyInPageAfterBaseline(
  messages: readonly ChatMessage[],
  userId: string,
  previousAssistantId: string | null,
): { baselineFound: boolean; reply: ChatMessage | undefined } {
  if (previousAssistantId === null) {
    return {
      baselineFound: true,
      reply: newestCompletedReply(messages, userId),
    };
  }
  const baselineIndex = messages.findIndex(
    (message) => message.id === previousAssistantId,
  );
  if (baselineIndex === -1) {
    return { baselineFound: false, reply: undefined };
  }
  // Messages are ascending oldest-first; only entries after baselineIndex
  // belong to the observed turn.
  return {
    baselineFound: true,
    reply: newestCompletedReply(messages.slice(baselineIndex + 1), userId),
  };
}

async function findReplyAfterBaseline(
  userId: string,
  turn: ObservedTurn,
  signal: AbortSignal,
): Promise<ChatMessage | undefined> {
  let before: string | undefined;
  let candidateFromNewerPages: ChatMessage | undefined;

  for (let pageIndex = 0; pageIndex < MAX_REPLY_LOOKUP_PAGES; pageIndex += 1) {
    if (signal.aborted) return undefined;
    const page = await loadRecentChatMessages(fetch, signal, {
      ...(before !== undefined ? { before } : {}),
      limit: RECENT_REPLY_PAGE_SIZE,
    });
    const matched = replyInPageAfterBaseline(
      page.messages,
      userId,
      turn.previousAssistantId,
    );
    if (matched.baselineFound) {
      return candidateFromNewerPages ?? matched.reply;
    }
    candidateFromNewerPages ??= newestCompletedReply(page.messages, userId);
    if (page.next_cursor === null) return candidateFromNewerPages;
    before = page.next_cursor;
  }

  return candidateFromNewerPages;
}

type ChatTurnLeaseContextValue = {
  finishSubmission: (_userId: string, _reply: ChatMessage | null) => void;
  observeLease: (_userId: string, _previousAssistantId: string | null) => void;
  pendingTurns: ReadonlyMap<string, PendingTurn>;
  recordRelease: (_userId: string, _turn: ObservedTurn) => void;
  registerConsumer: (_userId: string) => () => void;
  startSubmission: (_userId: string) => void;
};

type ChatTurnLeaseProviderProps = Readonly<{
  children: ReactNode;
}>;

type ChatTurnLease = {
  cancelTurn: () => void;
  finishTurn: (_reply: ChatMessage | null) => void;
  releaseVersion: number;
  startTurn: () => void;
  turnInFlight: boolean;
};

const ChatTurnLeaseContext = createContext<ChatTurnLeaseContextValue | null>(
  null,
);

export function ChatTurnLeaseProvider({
  children,
}: ChatTurnLeaseProviderProps): ReactNode {
  const queryClient = useContext(QueryClientContext);
  const { notifyCoachReply } = useNotifications();
  const [pendingTurns, setPendingTurns] = useState<
    ReadonlyMap<string, PendingTurn>
  >(new Map());
  const pendingTurnsRef = useRef(pendingTurns);
  const lastReplyIdsRef = useRef(new Map<string, string>());
  const [consumerCounts, setConsumerCounts] = useState<
    ReadonlyMap<string, number>
  >(new Map());

  // Claim completion synchronously: a poll or a send can settle before React
  // commits, and an old observer must not clear a newer submission.
  const updatePendingTurn = useCallback(
    (
      userId: string,
      update: (_current: PendingTurn | undefined) => PendingTurn | undefined,
    ): boolean => {
      const current = pendingTurnsRef.current.get(userId);
      const next = update(current);
      if (next === current) return false;
      const turns = new Map(pendingTurnsRef.current);
      if (next === undefined) turns.delete(userId);
      else turns.set(userId, next);
      pendingTurnsRef.current = turns;
      setPendingTurns(turns);
      return true;
    },
    [],
  );
  const announceReply = useCallback(
    (userId: string, reply: ChatMessage): void => {
      if (lastReplyIdsRef.current.get(userId) === reply.id) return;
      lastReplyIdsRef.current.set(userId, reply.id);
      notifyCoachReply({ preview: extractAssistantReplyPreview(reply) });
    },
    [notifyCoachReply],
  );
  const startSubmission = useCallback(
    (userId: string): void => {
      updatePendingTurn(userId, () => ({ kind: "submitted" }));
    },
    [updatePendingTurn],
  );
  const finishSubmission = useCallback(
    (userId: string, reply: ChatMessage | null): void => {
      const finished = updatePendingTurn(userId, (turn) =>
        turn?.kind === "submitted" ? undefined : turn,
      );
      if (!finished || reply === null) return;
      // The send path refreshes the thread itself; also mark cached data stale
      // if the originating view unmounted during the turn.
      void queryClient?.invalidateQueries({
        queryKey: chatThreadQueryKey(userId),
        refetchType: "none",
      });
      announceReply(userId, reply);
    },
    [announceReply, queryClient, updatePendingTurn],
  );
  const observeLease = useCallback(
    (userId: string, previousAssistantId: string | null): void => {
      updatePendingTurn(
        userId,
        (turn) =>
          turn ?? { kind: "observed", previousAssistantId, releasedAt: null },
      );
    },
    [updatePendingTurn],
  );
  const recordRelease = useCallback(
    (userId: string, turn: ObservedTurn): void => {
      updatePendingTurn(userId, (current) =>
        current === turn && turn.releasedAt === null
          ? { ...turn, releasedAt: Date.now() }
          : current,
      );
    },
    [updatePendingTurn],
  );
  const registerConsumer = useCallback((userId: string): (() => void) => {
    setConsumerCounts((current) => {
      const next = new Map(current);
      next.set(userId, (next.get(userId) ?? 0) + 1);
      return next;
    });
    return (): void => {
      setConsumerCounts((current) => {
        const count = current.get(userId) ?? 0;
        if (count <= 0) return current;
        const next = new Map(current);
        if (count === 1) {
          next.delete(userId);
        } else {
          next.set(userId, count - 1);
        }
        return next;
      });
    };
  }, []);

  const observedTurnsToPoll = useMemo(() => {
    const turns: Array<[string, ObservedTurn]> = [];
    for (const [userId, turn] of pendingTurns) {
      if (
        turn.kind === "observed" &&
        (turn.releasedAt !== null || !consumerCounts.has(userId))
      ) {
        turns.push([userId, turn]);
      }
    }
    return turns;
  }, [consumerCounts, pendingTurns]);

  // Local sends use the stream's finish event, even after the chat view
  // unmounts. If we discovered a turn by its active lease (e.g. after a reload),
  // keep watching it after navigation and verify a newly persisted reply.
  useEffect(() => {
    if (observedTurnsToPoll.length === 0) return;

    const controller = new AbortController();
    const { signal } = controller;
    const finishObservedTurn = (
      userId: string,
      turn: ObservedTurn,
      reply?: ChatMessage,
    ): void => {
      const finished = updatePendingTurn(userId, (current) =>
        current === turn ? undefined : current,
      );
      if (!finished || reply === undefined) return;
      void queryClient?.invalidateQueries({
        queryKey: chatThreadQueryKey(userId),
      });
      announceReply(userId, reply);
    };
    const checkTurn = async (
      userId: string,
      turn: ObservedTurn,
    ): Promise<void> => {
      // Treat transient read failures like missing evidence and retry on the interval.
      if (turn.releasedAt === null) {
        const status = await loadChatTurnLeaseStatus(fetch, signal).catch(
          () => undefined,
        );
        if (!signal.aborted && status?.in_flight === false)
          recordRelease(userId, turn);
        return;
      }
      const reply = await findReplyAfterBaseline(userId, turn, signal).catch(
        () => undefined,
      );
      if (signal.aborted) return;
      if (reply !== undefined) {
        finishObservedTurn(userId, turn, reply);
      } else if (Date.now() - turn.releasedAt >= RELEASED_REPLY_WAIT_MS) {
        finishObservedTurn(userId, turn);
      }
    };

    let polling = false;
    const poll = async (): Promise<void> => {
      if (polling) return;
      polling = true;
      await Promise.all(
        observedTurnsToPoll.map(([userId, turn]) => checkTurn(userId, turn)),
      );
      polling = false;
    };

    void poll();
    const intervalId = window.setInterval(() => {
      void poll();
    }, LEASE_STATUS_POLL_INTERVAL_MS);

    return (): void => {
      controller.abort();
      window.clearInterval(intervalId);
    };
  }, [
    announceReply,
    observedTurnsToPoll,
    queryClient,
    recordRelease,
    updatePendingTurn,
  ]);

  const value = useMemo(
    () => ({
      finishSubmission,
      observeLease,
      pendingTurns,
      recordRelease,
      registerConsumer,
      startSubmission,
    }),
    [
      finishSubmission,
      observeLease,
      pendingTurns,
      recordRelease,
      registerConsumer,
      startSubmission,
    ],
  );

  return (
    <ChatTurnLeaseContext.Provider value={value}>
      {children}
    </ChatTurnLeaseContext.Provider>
  );
}

export function useChatTurnLease(
  userId: string,
  latestAssistantId: string | null,
): ChatTurnLease {
  const context = useContext(ChatTurnLeaseContext);
  const registerConsumer = context?.registerConsumer;
  const [leaseActive, setLeaseActive] = useState(false);
  const [releaseVersion, setReleaseVersion] = useState(0);
  const [statusKnown, setStatusKnown] = useState(context === null);
  const pendingTurn = context?.pendingTurns.get(userId);
  const submitting = pendingTurn?.kind === "submitted";
  const unreleasedTurn =
    pendingTurn?.kind === "observed" && pendingTurn.releasedAt === null
      ? pendingTurn
      : undefined;
  const latestAssistantIdRef = useRef(latestAssistantId);
  // A status poll can resolve between a refused send and React committing its
  // cancellation. Don't let that poll's refresh clear the send error.
  const turnCancelledRef = useRef(false);

  useEffect(() => {
    latestAssistantIdRef.current = latestAssistantId;
  }, [latestAssistantId]);
  useEffect(() => registerConsumer?.(userId), [registerConsumer, userId]);

  // The poll interval is created conditionally, but the cleanup below always
  // aborts the fetch and clears the interval when one was started. The rule
  // does not follow the nullable interval id.
  // react-doctor-disable-next-line react-doctor/effect-needs-cleanup
  useEffect(() => {
    if (context === null) return;

    const controller = new AbortController();
    let cancelled = false;
    const refresh = async (): Promise<void> => {
      const previousAssistantId = latestAssistantIdRef.current;
      try {
        const status = await loadChatTurnLeaseStatus(fetch, controller.signal);
        if (cancelled) return;

        setLeaseActive(status.in_flight);
        setStatusKnown(true);
        if (status.in_flight) {
          context.observeLease(userId, previousAssistantId);
        } else {
          if (unreleasedTurn) context.recordRelease(userId, unreleasedTurn);
          // An idle lease is not a completed local submission: the POST may
          // not have acquired a lease yet, or it may finish between polls.
          if (leaseActive || (unreleasedTurn && !turnCancelledRef.current)) {
            setReleaseVersion((current) => current + 1);
          }
        }
      } catch {
        // Keep the composer blocked until status can be verified. Failing open
        // here can race an active turn and produce another lease-acquire 409.
      }
    };

    void refresh();
    const intervalId =
      !statusKnown || submitting || leaseActive
        ? window.setInterval(() => {
            void refresh();
          }, LEASE_STATUS_POLL_INTERVAL_MS)
        : null;

    return (): void => {
      cancelled = true;
      controller.abort();
      if (intervalId !== null) window.clearInterval(intervalId);
    };
  }, [context, leaseActive, statusKnown, submitting, unreleasedTurn, userId]);

  return {
    cancelTurn: (): void => {
      turnCancelledRef.current = true;
      context?.finishSubmission(userId, null);
    },
    finishTurn: (reply): void => context?.finishSubmission(userId, reply),
    releaseVersion,
    startTurn: (): void => {
      if (context === null) return;
      turnCancelledRef.current = false;
      setStatusKnown(false);
      context.startSubmission(userId);
    },
    turnInFlight: !statusKnown || submitting || leaseActive,
  };
}
