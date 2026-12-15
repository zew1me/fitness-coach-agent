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
import type { ParsedChatTurnLeaseStatus } from "../lib/schemas";
import type { ChatMessage } from "../lib/types";

import { useNotifications } from "./notifications-provider";

export const LEASE_STATUS_POLL_INTERVAL_MS = 750;
// The lease can clear just before the assistant row is persisted. Give that
// write time to land, but don't poll forever after an abandoned/failed turn.
const RELEASED_REPLY_WAIT_MS = 10_000;
const REPLY_LOOKUP_TIMEOUT_MS = 3_000;
const RECENT_REPLY_PAGE_SIZE = 20;
const MAX_REPLY_LOOKUP_PAGES = 5;

type ObservedTurn = {
  kind: "observed";
  turnId: string;
  releasedAt: number | null;
};

type PendingTurn =
  | ObservedTurn
  | { kind: "submitted"; observedTurnIds: readonly string[] };

type UserTurns = {
  active: PendingTurn | undefined;
  released: readonly ObservedTurn[];
};

const NO_PENDING_TURNS: UserTurns = { active: undefined, released: [] };

function hasObservedTurn(
  { active, released }: UserTurns,
  turnId: string,
): boolean {
  return (
    (active?.kind === "submitted"
      ? active.observedTurnIds.includes(turnId)
      : active?.turnId === turnId) ||
    released.some((turn) => turn.turnId === turnId)
  );
}

function settleSubmission(turns: UserTurns, leaseConflict: boolean): UserTurns {
  const { active, released } = turns;
  if (active?.kind !== "submitted") return turns;
  // Only a lease conflict proves none of these leases belonged to the POST.
  const turnId = active.observedTurnIds.at(-1);
  if (!leaseConflict || turnId === undefined) {
    return { ...turns, active: undefined };
  }

  // Start predecessor lookup windows now, when they can first be checked.
  const releasedAt = Date.now();
  return {
    active: { kind: "observed", turnId, releasedAt: null },
    released: [
      ...released,
      ...active.observedTurnIds.slice(0, -1).map<ObservedTurn>((id) => ({
        kind: "observed",
        turnId: id,
        releasedAt,
      })),
    ],
  };
}

function hasLeaseReleased(
  status: ParsedChatTurnLeaseStatus,
  turn: ObservedTurn,
): boolean {
  // A newer lease can take over entirely between polls.
  return !status.in_flight || (status.turn_id ?? turn.turnId) !== turn.turnId;
}

async function findReplyForTurn(
  userId: string,
  turnId: string,
  signal: AbortSignal,
): Promise<ChatMessage | undefined> {
  let before: string | undefined;
  for (let pageIndex = 0; pageIndex < MAX_REPLY_LOOKUP_PAGES; pageIndex += 1) {
    if (signal.aborted) return undefined;
    const page = await loadRecentChatMessages(fetch, signal, {
      ...(before !== undefined ? { before } : {}),
      limit: RECENT_REPLY_PAGE_SIZE,
    });
    // Transcript order is not evidence: cached history can omit intervening
    // replies, and a later turn can write messages before this poll lands.
    const reply = page.messages.find(
      (message) =>
        message.user_id === userId &&
        message.role === "assistant" &&
        message.metadata["finish_reason"] === "stop" &&
        message.metadata["turn_id"] === turnId,
    );
    if (reply !== undefined || page.next_cursor === null) return reply;
    before = page.next_cursor;
  }
  return undefined;
}

async function findReplyWithDeadline(
  userId: string,
  turnId: string,
  signal: AbortSignal,
): Promise<ChatMessage | undefined> {
  const lookup = new AbortController();
  const abortLookup = (): void => lookup.abort();
  signal.addEventListener("abort", abortLookup, { once: true });
  const timeoutId = window.setTimeout(abortLookup, REPLY_LOOKUP_TIMEOUT_MS);
  try {
    const reply = await findReplyForTurn(userId, turnId, lookup.signal);
    return lookup.signal.aborted ? undefined : reply;
  } finally {
    window.clearTimeout(timeoutId);
    signal.removeEventListener("abort", abortLookup);
  }
}

type ChatTurnLeaseContextValue = {
  finishSubmission: (
    _userId: string,
    _reply: ChatMessage | null,
    _leaseConflict?: boolean,
  ) => void;
  observeLease: (_userId: string, _turnId: string | null | undefined) => void;
  pendingTurns: ReadonlyMap<string, UserTurns>;
  recordRelease: (_userId: string, _turn: ObservedTurn) => void;
  registerConsumer: (_userId: string) => () => void;
  startSubmission: (_userId: string) => void;
};

type ChatTurnLeaseProviderProps = Readonly<{
  children: ReactNode;
}>;

type ChatTurnLease = {
  cancelTurn: (_leaseConflict?: boolean) => void;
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
    ReadonlyMap<string, UserTurns>
  >(new Map());
  const pendingTurnsRef = useRef(pendingTurns);
  const announcedReplyIdsRef = useRef(new Map<string, Set<string>>());
  const [consumerCounts, setConsumerCounts] = useState<
    ReadonlyMap<string, number>
  >(new Map());

  // Claim completion synchronously: a poll or a send can settle before React
  // commits, and an old observer must not clear a newer submission.
  const updatePendingTurns = useCallback(
    (userId: string, update: (_current: UserTurns) => UserTurns): boolean => {
      const current = pendingTurnsRef.current.get(userId) ?? NO_PENDING_TURNS;
      const next = update(current);
      if (next === current) return false;
      const turns = new Map(pendingTurnsRef.current);
      if (next.active === undefined && next.released.length === 0) {
        turns.delete(userId);
      } else {
        turns.set(userId, next);
      }
      pendingTurnsRef.current = turns;
      setPendingTurns(turns);
      return true;
    },
    [],
  );
  const announceReply = useCallback(
    (userId: string, reply: ChatMessage): void => {
      let announced = announcedReplyIdsRef.current.get(userId);
      if (announced?.has(reply.id)) return;
      if (!announced) {
        announced = new Set();
        announcedReplyIdsRef.current.set(userId, announced);
      }
      announced.add(reply.id);
      notifyCoachReply({ preview: extractAssistantReplyPreview(reply) });
    },
    [notifyCoachReply],
  );
  const startSubmission = useCallback(
    (userId: string): void => {
      updatePendingTurns(userId, (turns) => ({
        ...turns,
        active: { kind: "submitted", observedTurnIds: [] },
      }));
    },
    [updatePendingTurns],
  );
  const finishSubmission = useCallback(
    (
      userId: string,
      reply: ChatMessage | null,
      leaseConflict = false,
    ): void => {
      const finished = updatePendingTurns(userId, (turns) =>
        settleSubmission(turns, leaseConflict),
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
    [announceReply, queryClient, updatePendingTurns],
  );
  const observeLease = useCallback(
    (
      userId: string,
      turnId: string | null | undefined,
      expectedActive?: ObservedTurn,
    ): void => {
      if (!turnId) return;
      updatePendingTurns(userId, (turns) => {
        const { active, released } = turns;
        if (
          // A background poll can settle after a consumer observes a newer
          // lease but before React aborts the poll in the effect cleanup.
          (expectedActive !== undefined && active !== expectedActive) ||
          hasObservedTurn(turns, turnId)
        ) {
          return turns;
        }
        if (active?.kind === "submitted") {
          // Keep each observation tentative until we know who acquired the lease.
          return {
            ...turns,
            active: {
              kind: "submitted",
              observedTurnIds: [...active.observedTurnIds, turnId],
            },
          };
        }
        // A successor lease implies release of the previous one, but not
        // that its matching assistant reply has been persisted yet.
        return {
          active: { kind: "observed", turnId, releasedAt: null },
          released: active
            ? [...released, { ...active, releasedAt: Date.now() }]
            : released,
        };
      });
    },
    [updatePendingTurns],
  );
  const recordRelease = useCallback(
    (userId: string, turn: ObservedTurn): void => {
      updatePendingTurns(userId, (turns) =>
        turns.active === turn
          ? {
              active: undefined,
              released: [
                ...turns.released,
                { ...turn, releasedAt: Date.now() },
              ],
            }
          : turns,
      );
    },
    [updatePendingTurns],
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
    for (const [userId, { active, released }] of pendingTurns) {
      if (active?.kind === "observed" && !consumerCounts.has(userId)) {
        turns.push([userId, active]);
      }
      for (const turn of released) turns.push([userId, turn]);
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
      const finished = updatePendingTurns(userId, (turns) =>
        turns.released.includes(turn)
          ? {
              ...turns,
              released: turns.released.filter((entry) => entry !== turn),
            }
          : turns,
      );
      if (!finished || reply === undefined) return;
      void queryClient?.invalidateQueries({
        queryKey: chatThreadQueryKey(userId),
      });
      announceReply(userId, reply);
    };
    const checkActiveTurn = async (
      userId: string,
      turn: ObservedTurn,
    ): Promise<void> => {
      const status = await loadChatTurnLeaseStatus(fetch, signal).catch(
        () => undefined,
      );
      if (signal.aborted || !status || !hasLeaseReleased(status, turn)) return;
      if (status.in_flight && status.turn_id) {
        observeLease(userId, status.turn_id, turn);
      } else {
        recordRelease(userId, turn);
      }
    };
    const checkTurn = async (
      userId: string,
      turn: ObservedTurn,
    ): Promise<void> => {
      // Treat transient read failures like missing evidence and retry on the interval.
      if (turn.releasedAt === null) {
        await checkActiveTurn(userId, turn);
        return;
      }
      const reply = await findReplyWithDeadline(
        userId,
        turn.turnId,
        signal,
      ).catch(() => undefined);
      if (signal.aborted) return;
      if (reply !== undefined) {
        finishObservedTurn(userId, turn, reply);
      } else if (Date.now() - turn.releasedAt >= RELEASED_REPLY_WAIT_MS) {
        finishObservedTurn(userId, turn);
      }
    };

    const inFlightTurns = new Set<ObservedTurn>();
    const poll = (): void => {
      for (const [userId, turn] of observedTurnsToPoll) {
        if (
          turn.releasedAt !== null &&
          Date.now() - turn.releasedAt >= RELEASED_REPLY_WAIT_MS
        ) {
          finishObservedTurn(userId, turn);
          continue;
        }
        if (inFlightTurns.has(turn)) continue;
        inFlightTurns.add(turn);
        void checkTurn(userId, turn).finally(() => {
          inFlightTurns.delete(turn);
        });
      }
    };

    poll();
    const intervalId = window.setInterval(poll, LEASE_STATUS_POLL_INTERVAL_MS);

    return (): void => {
      controller.abort();
      window.clearInterval(intervalId);
    };
  }, [
    announceReply,
    observeLease,
    observedTurnsToPoll,
    queryClient,
    recordRelease,
    updatePendingTurns,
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

export function useChatTurnLease(userId: string): ChatTurnLease {
  const context = useContext(ChatTurnLeaseContext);
  const registerConsumer = context?.registerConsumer;
  const [leaseActive, setLeaseActive] = useState(false);
  const [releaseVersion, setReleaseVersion] = useState(0);
  const [statusKnown, setStatusKnown] = useState(context === null);
  const pendingTurn = context?.pendingTurns.get(userId)?.active;
  const submitting = pendingTurn?.kind === "submitted";
  const unreleasedTurn =
    pendingTurn?.kind === "observed" ? pendingTurn : undefined;
  // A status poll can resolve between a refused send and React committing its
  // cancellation. Don't let that poll's refresh clear the send error.
  const turnCancelledRef = useRef(false);

  useEffect(() => registerConsumer?.(userId), [registerConsumer, userId]);

  // The poll interval is created conditionally, but the cleanup below always
  // aborts the fetch and clears the interval when one was started. The rule
  // does not follow the nullable interval id.
  // react-doctor-disable-next-line react-doctor/effect-needs-cleanup
  useEffect(() => {
    if (context === null) return;

    const controller = new AbortController();
    let cancelled = false;
    let issued = 0;
    let applied = 0;
    const refresh = async (): Promise<void> => {
      const request = ++issued;
      try {
        const status = await loadChatTurnLeaseStatus(fetch, controller.signal);
        if (cancelled || request < applied) return;
        applied = request;

        setLeaseActive(status.in_flight);
        setStatusKnown(true);
        if (status.in_flight) {
          context.observeLease(userId, status.turn_id);
          return;
        }
        if (unreleasedTurn) context.recordRelease(userId, unreleasedTurn);
        if (leaseActive || (unreleasedTurn && !turnCancelledRef.current)) {
          // An idle lease is not a completed local submission: the POST may
          // not have acquired a lease yet, or it may finish between polls.
          setReleaseVersion((current) => current + 1);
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
    cancelTurn: (leaseConflict): void => {
      turnCancelledRef.current = true;
      context?.finishSubmission(userId, null, leaseConflict);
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
