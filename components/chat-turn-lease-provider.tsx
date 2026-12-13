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
import { loadChatTurnLeaseStatus } from "../lib/coach-api";

import { useNotifications } from "./notifications-provider";

export const LEASE_STATUS_POLL_INTERVAL_MS = 750;

type ChatTurnLeaseContextValue = {
  clearPendingTurn: (_userId: string) => void;
  pendingUserIds: ReadonlySet<string>;
  registerConsumer: (_userId: string) => () => void;
  startPendingTurn: (_userId: string) => void;
};

type ChatTurnLeaseProviderProps = Readonly<{
  children: ReactNode;
}>;

type ChatTurnLease = {
  cancelTurn: () => void;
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
  const [pendingUserIds, setPendingUserIds] = useState<ReadonlySet<string>>(
    new Set(),
  );
  const [consumerCounts, setConsumerCounts] = useState<
    ReadonlyMap<string, number>
  >(new Map());
  const startPendingTurn = useCallback((userId: string): void => {
    setPendingUserIds((current) => {
      if (current.has(userId)) return current;
      return new Set(current).add(userId);
    });
  }, []);
  const clearPendingTurn = useCallback((userId: string): void => {
    setPendingUserIds((current) => {
      if (!current.has(userId)) return current;
      const next = new Set(current);
      next.delete(userId);
      return next;
    });
  }, []);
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

  const unobservedPendingUserIds = useMemo(() => {
    const ids: string[] = [];
    for (const userId of pendingUserIds) {
      if ((consumerCounts.get(userId) ?? 0) === 0) {
        ids.push(userId);
      }
    }
    return ids;
  }, [consumerCounts, pendingUserIds]);

  // When a turn is still in flight after the user navigates away from the chat
  // page, CoachChatBody (and its useChatTurnLease hook) unmounts. Continue
  // watching the lease at the app-shell level so we can notify the user and
  // mark the thread stale as soon as the coach finishes replying.
  useEffect(() => {
    if (unobservedPendingUserIds.length === 0) return;

    const controller = new AbortController();
    let cancelled = false;
    let completed = false;
    const poll = async (): Promise<void> => {
      try {
        const status = await loadChatTurnLeaseStatus(fetch, controller.signal);
        if (cancelled || completed || status.in_flight) return;
        completed = true;

        for (const userId of unobservedPendingUserIds) {
          clearPendingTurn(userId);
          if (queryClient !== undefined) {
            void queryClient.invalidateQueries({
              queryKey: chatThreadQueryKey(userId),
            });
          }
        }
        notifyCoachReply();
      } catch {
        // Retry on the next interval while the user remains away.
      }
    };

    void poll();
    const intervalId = window.setInterval(() => {
      void poll();
    }, LEASE_STATUS_POLL_INTERVAL_MS);

    return (): void => {
      cancelled = true;
      controller.abort();
      window.clearInterval(intervalId);
    };
  }, [
    clearPendingTurn,
    notifyCoachReply,
    queryClient,
    unobservedPendingUserIds,
  ]);

  const value = useMemo(
    () => ({
      clearPendingTurn,
      pendingUserIds,
      registerConsumer,
      startPendingTurn,
    }),
    [clearPendingTurn, pendingUserIds, registerConsumer, startPendingTurn],
  );

  return (
    <ChatTurnLeaseContext.Provider value={value}>
      {children}
    </ChatTurnLeaseContext.Provider>
  );
}

export function useChatTurnLease(userId: string): ChatTurnLease {
  const context = useContext(ChatTurnLeaseContext);
  const [leaseActive, setLeaseActive] = useState(false);
  const [releaseVersion, setReleaseVersion] = useState(0);
  const [statusKnown, setStatusKnown] = useState(context === null);
  const pendingTurn = context?.pendingUserIds.has(userId) ?? false;
  // Set synchronously by cancelTurn. A status poll can resolve after a refused
  // send but before React commits the cleared pending flag; its closure still
  // sees pendingTurn, so without this it would bump releaseVersion and the
  // release refresh would clear the send error being shown.
  const turnCancelledRef = useRef(false);

  // Register this chat view as an active consumer of the lease so the provider
  // only runs its background completion poller after the user navigates away.
  useEffect(() => {
    if (context === null) return;
    return context.registerConsumer(userId);
  }, [context, userId]);

  // The poll interval is created conditionally, but the cleanup below always
  // aborts the fetch and clears the interval when one was started. The rule
  // does not follow the nullable interval id.
  // react-doctor-disable-next-line react-doctor/effect-needs-cleanup
  useEffect(() => {
    if (context === null) return;

    const controller = new AbortController();
    let cancelled = false;
    const refresh = async (): Promise<void> => {
      try {
        const status = await loadChatTurnLeaseStatus(fetch, controller.signal);
        if (cancelled) return;

        const hadTurnInFlight =
          (pendingTurn && !turnCancelledRef.current) || leaseActive;
        setLeaseActive(status.in_flight);
        setStatusKnown(true);
        if (status.in_flight) {
          // Record observed active leases in shared provider state so
          // background completion monitoring still works if the user reloaded
          // mid-turn and then navigates away from chat.
          context.startPendingTurn(userId);
        } else {
          context.clearPendingTurn(userId);
          if (hadTurnInFlight) {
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
      !statusKnown || pendingTurn || leaseActive
        ? window.setInterval(() => {
            void refresh();
          }, LEASE_STATUS_POLL_INTERVAL_MS)
        : null;

    return (): void => {
      cancelled = true;
      controller.abort();
      if (intervalId !== null) window.clearInterval(intervalId);
    };
  }, [context, leaseActive, pendingTurn, statusKnown, userId]);

  if (context === null) {
    return {
      cancelTurn: (): void => {},
      releaseVersion: 0,
      startTurn: (): void => {},
      turnInFlight: false,
    };
  }

  return {
    // The chat POST was refused before any turn started, so there is no turn
    // to wait out. Dropping the pending flag skips the post-release thread
    // refresh, which would otherwise clear the send error it is showing. The
    // next status poll still blocks the composer if another turn holds the
    // lease.
    cancelTurn: (): void => {
      turnCancelledRef.current = true;
      context.clearPendingTurn(userId);
    },
    releaseVersion,
    startTurn: (): void => {
      turnCancelledRef.current = false;
      setStatusKnown(false);
      context.startPendingTurn(userId);
    },
    turnInFlight: !statusKnown || pendingTurn || leaseActive,
  };
}
