/** @vitest-environment jsdom */

import { act, render, renderHook } from "@testing-library/react";
import React, { type ReactNode } from "react";
import { flushSync } from "react-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

const notificationMocks = vi.hoisted(() => ({
  notifyCoachReply: vi.fn(),
}));

vi.mock("../../components/notifications-provider", () => ({
  useNotifications: (): {
    notifyCoachReply: typeof notificationMocks.notifyCoachReply;
  } => ({
    notifyCoachReply: notificationMocks.notifyCoachReply,
  }),
}));

import {
  ChatTurnLeaseProvider,
  LEASE_STATUS_POLL_INTERVAL_MS,
  useChatTurnLease,
} from "../../components/chat-turn-lease-provider";
import {
  loadChatTurnLeaseStatus,
  loadRecentChatMessages,
} from "../../lib/coach-api";
import type { ChatMessage } from "../../lib/types";

vi.mock("../../lib/coach-api", () => ({
  loadChatTurnLeaseStatus: vi.fn(),
  loadRecentChatMessages: vi.fn(),
}));

const loadLeaseStatusMock = vi.mocked(loadChatTurnLeaseStatus);
const loadRecentChatMessagesMock = vi.mocked(loadRecentChatMessages);

function userMessage(id: string, text: string): ChatMessage {
  return {
    attachments: [],
    created_at: "2026-07-10T00:00:00Z",
    id,
    metadata: {},
    parts: [{ type: "text", text }],
    role: "user",
    thread_id: "thread-1",
    user_id: "athlete-1",
  };
}

function replyMessage(id: string, text: string, turnId = id): ChatMessage {
  return {
    attachments: [],
    created_at: "2026-07-10T00:00:00Z",
    id,
    metadata: {
      message_kind: "assistant_reply",
      finish_reason: "stop",
      turn_id: turnId,
    },
    parts: [{ type: "text", text }],
    role: "assistant",
    thread_id: "thread-1",
    user_id: "athlete-1",
  };
}
vi.stubGlobal("React", React);

function wrapper({ children }: Readonly<{ children: ReactNode }>): ReactNode {
  return <ChatTurnLeaseProvider>{children}</ChatTurnLeaseProvider>;
}

const idleStatus = { expires_at: null, in_flight: false };

function activeStatus(turnId: string): {
  expires_at: string;
  in_flight: boolean;
  turn_id: string;
} {
  return {
    expires_at: "2026-07-10T00:01:00Z",
    in_flight: true,
    turn_id: turnId,
  };
}

function ObservedChatConsumer(): ReactNode {
  useChatTurnLease("athlete-1");
  return null;
}

async function leaveChatDuringObservedTurn(): Promise<void> {
  const { rerender } = render(wrapper({ children: <ObservedChatConsumer /> }));
  await act(async () => Promise.resolve());
  rerender(wrapper({ children: null }));
}

afterEach(() => {
  vi.resetAllMocks();
  vi.useRealTimers();
});

describe("useChatTurnLease", () => {
  it("keeps send blocked and retries when the lease status cannot be loaded", async () => {
    vi.useFakeTimers();
    loadLeaseStatusMock
      .mockRejectedValueOnce(new Error("temporary outage"))
      .mockResolvedValue(idleStatus);

    const { result } = renderHook(() => useChatTurnLease("athlete-1"), {
      wrapper,
    });

    await act(async () => Promise.resolve());
    expect(loadLeaseStatusMock).toHaveBeenCalledOnce();
    expect(result.current.turnInFlight).toBe(true);

    await act(() => vi.advanceTimersByTimeAsync(LEASE_STATUS_POLL_INTERVAL_MS));

    expect(loadLeaseStatusMock.mock.calls.length).toBeGreaterThanOrEqual(2);
    expect(result.current.turnInFlight).toBe(false);
  });

  it("ignores an older status response after a newer request applied", async () => {
    vi.useFakeTimers();
    const pending: Array<(_status: ReturnType<typeof activeStatus>) => void> =
      [];
    loadLeaseStatusMock.mockImplementation(
      () => new Promise((resolve) => pending.push(resolve)),
    );
    const { result } = renderHook(() => useChatTurnLease("athlete-1"), {
      wrapper,
    });
    await act(() => vi.advanceTimersByTimeAsync(LEASE_STATUS_POLL_INTERVAL_MS));
    expect(pending).toHaveLength(2);
    await act(async () => {
      pending[1]?.(activeStatus("turn-c"));
      await Promise.resolve();
      pending[0]?.(activeStatus("turn-b"));
      await Promise.resolve();
    });
    expect(result.current.turnInFlight).toBe(true);
    loadLeaseStatusMock.mockResolvedValue(idleStatus);
    loadRecentChatMessagesMock.mockResolvedValue({
      messages: [replyMessage("reply-c", "Reply C", "turn-c")],
      next_cursor: null,
    });
    await act(() => vi.advanceTimersByTimeAsync(LEASE_STATUS_POLL_INTERVAL_MS));
    expect(notificationMocks.notifyCoachReply).toHaveBeenCalledExactlyOnceWith({
      preview: "Reply C",
    });
  });

  it("uses a legacy lease status for send gating but not completion evidence", async () => {
    vi.useFakeTimers();
    loadLeaseStatusMock.mockResolvedValue({
      expires_at: "2026-07-10T00:01:00Z",
      in_flight: true,
    });

    const { result } = renderHook(() => useChatTurnLease("athlete-1"), {
      wrapper,
    });
    await act(async () => Promise.resolve());
    expect(result.current.turnInFlight).toBe(true);

    loadLeaseStatusMock.mockResolvedValue(idleStatus);
    await act(() => vi.advanceTimersByTimeAsync(LEASE_STATUS_POLL_INTERVAL_MS));

    expect(result.current.turnInFlight).toBe(false);
    expect(result.current.releaseVersion).toBe(1);
    expect(loadRecentChatMessagesMock).not.toHaveBeenCalled();
  });
});

describe("useChatTurnLease cancelTurn", () => {
  it("does not schedule a release refresh from a poll that lands after a refused send", async () => {
    const pendingPolls: Array<
      (_value: { expires_at: null; in_flight: boolean }) => void
    > = [];
    loadLeaseStatusMock
      .mockResolvedValueOnce({ expires_at: null, in_flight: false })
      .mockImplementation(
        () =>
          new Promise((resolve) => {
            pendingPolls.push(resolve);
          }),
      );

    const { result } = renderHook(() => useChatTurnLease("athlete-1"), {
      wrapper,
    });
    await act(async () => Promise.resolve());
    expect(result.current.turnInFlight).toBe(false);

    act(() => {
      result.current.startTurn();
    });
    expect(pendingPolls.length).toBeGreaterThan(0);

    // The send is refused and cancelled while the turn's status poll is still
    // in flight; the poll resolves before React commits the cleared flag.
    await act(async () => {
      result.current.cancelTurn();
      for (const resolve of pendingPolls.splice(0)) {
        resolve({ expires_at: null, in_flight: false });
      }
      await Promise.resolve();
    });

    expect(result.current.releaseVersion).toBe(0);
  });

  it("still bumps releaseVersion when a later observed active lease releases after cancelTurn", async () => {
    vi.useFakeTimers();
    loadRecentChatMessagesMock.mockResolvedValue({
      messages: [],
      next_cursor: null,
    });
    loadLeaseStatusMock.mockResolvedValue(idleStatus);

    const { result } = renderHook(() => useChatTurnLease("athlete-1"), {
      wrapper,
    });
    await act(async () => Promise.resolve());
    expect(result.current.turnInFlight).toBe(false);

    // Another tab acquires the lease right before this tab sends; this tab gets
    // 409 and cancels its local submission, then observes the other tab's lease.
    loadLeaseStatusMock.mockResolvedValue(activeStatus("other-tab-turn"));
    act(() => {
      result.current.startTurn();
      result.current.cancelTurn();
    });
    await act(() => vi.advanceTimersByTimeAsync(LEASE_STATUS_POLL_INTERVAL_MS));
    expect(result.current.turnInFlight).toBe(true);
    expect(result.current.releaseVersion).toBe(0);

    loadLeaseStatusMock.mockResolvedValue(idleStatus);
    await act(() => vi.advanceTimersByTimeAsync(LEASE_STATUS_POLL_INTERVAL_MS));
    expect(result.current.turnInFlight).toBe(false);
    expect(result.current.releaseVersion).toBe(1);
  });
});

describe("ChatTurnLeaseProvider background completion", () => {
  it("keeps tracking a short turn that finishes without an observed active lease", async () => {
    vi.useFakeTimers();
    loadLeaseStatusMock.mockResolvedValue({
      expires_at: null,
      in_flight: false,
    });

    let takeTurn: (() => void) | undefined;
    let finishTurn: ((_reply: ChatMessage | null) => void) | undefined;
    let turnInFlight = false;
    function ChatConsumer(): ReactNode {
      const lease = useChatTurnLease("athlete-1");
      takeTurn = lease.startTurn;
      finishTurn = lease.finishTurn;
      turnInFlight = lease.turnInFlight;
      return null;
    }

    const { rerender } = render(wrapper({ children: <ChatConsumer /> }));
    await act(async () => Promise.resolve());
    act(() => takeTurn?.());

    // The idle status is ambiguous: the POST hasn't acquired its lease yet.
    await act(() => vi.advanceTimersByTimeAsync(LEASE_STATUS_POLL_INTERVAL_MS));
    expect(turnInFlight).toBe(true);
    rerender(wrapper({ children: null }));
    await act(() => vi.advanceTimersByTimeAsync(LEASE_STATUS_POLL_INTERVAL_MS));
    expect(notificationMocks.notifyCoachReply).not.toHaveBeenCalled();

    act(() => finishTurn?.(replyMessage("new-reply", "Keep tomorrow easy.")));
    expect(notificationMocks.notifyCoachReply).toHaveBeenCalledExactlyOnceWith({
      preview: "Keep tomorrow easy.",
    });
  });

  it("tracks both competing leases observed before a delayed conflict", async () => {
    vi.useFakeTimers();
    loadLeaseStatusMock.mockResolvedValue(idleStatus);

    let lease: ReturnType<typeof useChatTurnLease> | undefined;
    function ChatConsumer(): ReactNode {
      lease = useChatTurnLease("athlete-1");
      return null;
    }

    const { rerender } = render(wrapper({ children: <ChatConsumer /> }));
    await act(async () => Promise.resolve());
    loadLeaseStatusMock.mockResolvedValue(activeStatus("turn-b"));
    act(() => lease?.startTurn());
    await act(async () => Promise.resolve());

    loadLeaseStatusMock.mockResolvedValue(activeStatus("turn-c"));
    loadRecentChatMessagesMock.mockResolvedValue({
      messages: [
        replyMessage("reply-b", "Reply B", "turn-b"),
        replyMessage("reply-c", "Reply C", "turn-c"),
      ],
      next_cursor: null,
    });
    await act(() => vi.advanceTimersByTimeAsync(LEASE_STATUS_POLL_INTERVAL_MS));
    rerender(wrapper({ children: null }));

    // The predecessor must not be checked or expire before the 409 arrives.
    await act(() => vi.advanceTimersByTimeAsync(12_000));
    expect(loadRecentChatMessagesMock).not.toHaveBeenCalled();
    act(() => lease?.cancelTurn(true));
    await act(async () => Promise.resolve());
    expect(notificationMocks.notifyCoachReply).toHaveBeenCalledExactlyOnceWith({
      preview: "Reply B",
    });

    // C already has a receipt, but it stays active until its lease releases.
    loadLeaseStatusMock.mockResolvedValue(idleStatus);
    await act(() =>
      vi.advanceTimersByTimeAsync(2 * LEASE_STATUS_POLL_INTERVAL_MS),
    );
    expect(notificationMocks.notifyCoachReply.mock.calls).toEqual([
      [{ preview: "Reply B" }],
      [{ preview: "Reply C" }],
    ]);
  });

  it("does not promote tentative leases after an incomplete local stream", async () => {
    vi.useFakeTimers();
    loadLeaseStatusMock.mockResolvedValue(idleStatus);

    let startTurn: (() => void) | undefined;
    let finishTurn: ((_reply: ChatMessage | null) => void) | undefined;
    function ChatConsumer(): ReactNode {
      const lease = useChatTurnLease("athlete-1");
      startTurn = lease.startTurn;
      finishTurn = lease.finishTurn;
      return null;
    }

    const { rerender } = render(wrapper({ children: <ChatConsumer /> }));
    await act(async () => Promise.resolve());
    loadLeaseStatusMock.mockResolvedValue(activeStatus("local-turn"));
    act(() => startTurn?.());
    await act(async () => Promise.resolve());
    loadLeaseStatusMock.mockResolvedValue(activeStatus("successor-turn"));
    await act(() => vi.advanceTimersByTimeAsync(LEASE_STATUS_POLL_INTERVAL_MS));
    rerender(wrapper({ children: null }));

    // Persisted replies don't prove the local stream finished successfully.
    // Unlike a 409, an incomplete stream doesn't prove the observed leases
    // belonged to somebody else.
    loadLeaseStatusMock.mockResolvedValue(idleStatus);
    loadRecentChatMessagesMock.mockResolvedValue({
      messages: [
        replyMessage("local-reply", "Easy tomorrow.", "local-turn"),
        replyMessage("successor-reply", "Keep it easy.", "successor-turn"),
      ],
      next_cursor: null,
    });
    act(() => finishTurn?.(null));
    await act(() => vi.advanceTimersByTimeAsync(LEASE_STATUS_POLL_INTERVAL_MS));
    expect(loadRecentChatMessagesMock).not.toHaveBeenCalled();
    expect(notificationMocks.notifyCoachReply).not.toHaveBeenCalled();
  });

  it("waits for a new persisted reply after an observed lease releases away from chat", async () => {
    vi.useFakeTimers();
    loadLeaseStatusMock.mockResolvedValue(activeStatus("observed-turn"));
    loadRecentChatMessagesMock.mockResolvedValue({
      messages: [replyMessage("prior-reply", "Yesterday's reply.")],
      next_cursor: null,
    });

    // Unmount without a local send (e.g. after a full reload mid-turn).
    await leaveChatDuringObservedTurn();
    loadLeaseStatusMock.mockResolvedValue(idleStatus);
    await act(() => vi.advanceTimersByTimeAsync(LEASE_STATUS_POLL_INTERVAL_MS));
    expect(loadRecentChatMessagesMock).toHaveBeenCalled();
    expect(notificationMocks.notifyCoachReply).not.toHaveBeenCalled();

    loadRecentChatMessagesMock.mockResolvedValue({
      messages: [
        replyMessage("prior-reply", "Yesterday's reply."),
        userMessage("user-1", "How did intervals look?"),
        replyMessage("new-reply", "Nice intervals.", "observed-turn"),
      ],
      next_cursor: null,
    });
    await act(() =>
      vi.advanceTimersByTimeAsync(2 * LEASE_STATUS_POLL_INTERVAL_MS),
    );
    expect(notificationMocks.notifyCoachReply).toHaveBeenCalledExactlyOnceWith({
      preview: "Nice intervals.",
    });
  });

  it("finds the completed reply when a newer user message and lease arrive before the next poll", async () => {
    vi.useFakeTimers();
    loadLeaseStatusMock.mockResolvedValue(activeStatus("observed-turn"));
    await leaveChatDuringObservedTurn();

    loadRecentChatMessagesMock.mockResolvedValue({
      messages: [
        replyMessage("prior-reply", "Yesterday's reply."),
        userMessage("user-1", "Check my intervals."),
        replyMessage("reply-1", "Solid threshold work.", "observed-turn"),
        userMessage("user-2", "What about tomorrow?"),
      ],
      next_cursor: null,
    });
    loadLeaseStatusMock.mockResolvedValue(activeStatus("newer-turn"));
    await act(() => vi.advanceTimersByTimeAsync(LEASE_STATUS_POLL_INTERVAL_MS));

    expect(notificationMocks.notifyCoachReply).toHaveBeenCalledExactlyOnceWith({
      preview: "Solid threshold work.",
    });
  });

  it("announces a reply only once when another receipt arrives between its two paths", async () => {
    vi.useFakeTimers();
    loadLeaseStatusMock.mockResolvedValue(activeStatus("turn-b"));
    loadRecentChatMessagesMock.mockResolvedValue({
      messages: [],
      next_cursor: null,
    });
    const { result } = renderHook(() => useChatTurnLease("athlete-1"), {
      wrapper,
    });
    await act(async () => Promise.resolve());
    loadLeaseStatusMock.mockResolvedValue(idleStatus);
    await act(() => vi.advanceTimersByTimeAsync(LEASE_STATUS_POLL_INTERVAL_MS));
    loadLeaseStatusMock.mockResolvedValue(activeStatus("turn-a"));
    act(() => result.current.startTurn());
    await act(async () => Promise.resolve());
    const replyA = replyMessage("reply-a", "Reply A", "turn-a");
    act(() => result.current.finishTurn(replyA));
    await act(async () => Promise.resolve());
    loadRecentChatMessagesMock.mockResolvedValue({
      messages: [replyMessage("reply-b", "Reply B", "turn-b")],
      next_cursor: null,
    });
    await act(() => vi.advanceTimersByTimeAsync(LEASE_STATUS_POLL_INTERVAL_MS));
    loadLeaseStatusMock.mockResolvedValue(idleStatus);
    loadRecentChatMessagesMock.mockResolvedValue({
      messages: [replyA],
      next_cursor: null,
    });
    await act(() =>
      vi.advanceTimersByTimeAsync(2 * LEASE_STATUS_POLL_INTERVAL_MS),
    );
    expect(notificationMocks.notifyCoachReply.mock.calls).toEqual([
      [{ preview: "Reply A" }],
      [{ preview: "Reply B" }],
    ]);
  });

  it("keeps both observed turns when leaving chat before the first receipt appears", async () => {
    vi.useFakeTimers();
    loadLeaseStatusMock.mockResolvedValue(activeStatus("turn-a"));
    loadRecentChatMessagesMock.mockResolvedValue({
      messages: [],
      next_cursor: null,
    });
    const { rerender } = render(
      wrapper({ children: <ObservedChatConsumer /> }),
    );
    await act(async () => Promise.resolve());

    // Another tab takes over before A's reply is visible in the transcript.
    loadLeaseStatusMock.mockResolvedValue(activeStatus("turn-b"));
    await act(() => vi.advanceTimersByTimeAsync(LEASE_STATUS_POLL_INTERVAL_MS));
    expect(loadRecentChatMessagesMock).toHaveBeenCalled();
    expect(notificationMocks.notifyCoachReply).not.toHaveBeenCalled();
    rerender(wrapper({ children: null }));

    const replyA = replyMessage("reply-a", "Completed reply A.", "turn-a");
    loadRecentChatMessagesMock.mockResolvedValue({
      messages: [replyA],
      next_cursor: null,
    });
    await act(() => vi.advanceTimersByTimeAsync(LEASE_STATUS_POLL_INTERVAL_MS));
    expect(notificationMocks.notifyCoachReply).toHaveBeenCalledExactlyOnceWith({
      preview: "Completed reply A.",
    });

    // Releasing B must not reuse A's receipt while B's write is still pending.
    loadLeaseStatusMock.mockResolvedValue(idleStatus);
    await act(() => vi.advanceTimersByTimeAsync(LEASE_STATUS_POLL_INTERVAL_MS));
    expect(notificationMocks.notifyCoachReply).toHaveBeenCalledTimes(1);

    loadRecentChatMessagesMock.mockResolvedValue({
      messages: [
        replyA,
        replyMessage("reply-b", "Completed reply B.", "turn-b"),
      ],
      next_cursor: null,
    });
    await act(() => vi.advanceTimersByTimeAsync(LEASE_STATUS_POLL_INTERVAL_MS));
    expect(notificationMocks.notifyCoachReply.mock.calls).toEqual([
      [{ preview: "Completed reply A." }],
      [{ preview: "Completed reply B." }],
    ]);
  });

  it("tracks a successor lease discovered while polling away from chat", async () => {
    vi.useFakeTimers();
    loadLeaseStatusMock.mockResolvedValue(activeStatus("turn-a"));
    loadRecentChatMessagesMock.mockResolvedValue({
      messages: [],
      next_cursor: null,
    });
    await leaveChatDuringObservedTurn();

    // Turn B takes over after chat unmounted; A's release and B's lease are
    // both discovered by the background poll.
    loadLeaseStatusMock.mockResolvedValue(activeStatus("turn-b"));
    await act(() => vi.advanceTimersByTimeAsync(LEASE_STATUS_POLL_INTERVAL_MS));

    const replyA = replyMessage("reply-a", "Completed reply A.", "turn-a");
    loadRecentChatMessagesMock.mockResolvedValue({
      messages: [replyA],
      next_cursor: null,
    });
    await act(() => vi.advanceTimersByTimeAsync(LEASE_STATUS_POLL_INTERVAL_MS));
    expect(notificationMocks.notifyCoachReply).toHaveBeenCalledExactlyOnceWith({
      preview: "Completed reply A.",
    });

    loadLeaseStatusMock.mockResolvedValue(idleStatus);
    loadRecentChatMessagesMock.mockResolvedValue({
      messages: [
        replyA,
        replyMessage("reply-b", "Completed reply B.", "turn-b"),
      ],
      next_cursor: null,
    });
    await act(() => vi.advanceTimersByTimeAsync(LEASE_STATUS_POLL_INTERVAL_MS));
    expect(notificationMocks.notifyCoachReply.mock.calls).toEqual([
      [{ preview: "Completed reply A." }],
      [{ preview: "Completed reply B." }],
    ]);
  });

  it("does not release a newer consumer lease from a stale background poll", async () => {
    vi.useFakeTimers();
    loadLeaseStatusMock.mockResolvedValue(activeStatus("turn-a"));
    const replyA = replyMessage("reply-a", "Completed reply A.", "turn-a");
    loadRecentChatMessagesMock.mockResolvedValue({
      messages: [replyA],
      next_cursor: null,
    });
    const { rerender } = render(
      wrapper({ children: <ObservedChatConsumer /> }),
    );
    await act(async () => Promise.resolve());

    let resolveBackgroundPoll!: (
      _status: ReturnType<typeof activeStatus>,
    ) => void;
    loadLeaseStatusMock.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolveBackgroundPoll = resolve;
        }),
    );
    rerender(wrapper({ children: null }));
    const backgroundSignal = loadLeaseStatusMock.mock.lastCall?.[1];

    loadLeaseStatusMock.mockResolvedValue(activeStatus("turn-c"));
    await act(async () => {
      // Mount the consumer but keep its registration update batched. Its
      // refresh observes C before the old poll for A returns B, and before
      // the provider's next effect cleanup can abort that old poll.
      flushSync(() =>
        rerender(wrapper({ children: <ObservedChatConsumer /> })),
      );
      await Promise.resolve();
      expect(loadLeaseStatusMock.mock.lastCall?.[1]).not.toBe(backgroundSignal);
      expect(backgroundSignal?.aborted).toBe(false);
      resolveBackgroundPoll(activeStatus("turn-b"));
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(notificationMocks.notifyCoachReply).toHaveBeenCalledExactlyOnceWith({
      preview: "Completed reply A.",
    });

    // A is complete; C is still active and must not start checking for a reply.
    loadRecentChatMessagesMock.mockClear();
    await act(() => vi.advanceTimersByTimeAsync(LEASE_STATUS_POLL_INTERVAL_MS));
    expect(loadRecentChatMessagesMock).not.toHaveBeenCalled();

    loadLeaseStatusMock.mockResolvedValue(idleStatus);
    loadRecentChatMessagesMock.mockResolvedValue({
      messages: [replyMessage("reply-c", "Completed reply C.", "turn-c")],
      next_cursor: null,
    });
    await act(() => vi.advanceTimersByTimeAsync(LEASE_STATUS_POLL_INTERVAL_MS));
    expect(notificationMocks.notifyCoachReply.mock.calls).toEqual([
      [{ preview: "Completed reply A." }],
      [{ preview: "Completed reply C." }],
    ]);
  });

  it("retries a released turn independently while another turn check stays pending", async () => {
    vi.useFakeTimers();
    loadLeaseStatusMock.mockResolvedValue(activeStatus("turn-a"));
    loadRecentChatMessagesMock.mockResolvedValue({
      messages: [],
      next_cursor: null,
    });
    const { rerender } = render(
      wrapper({ children: <ObservedChatConsumer /> }),
    );
    await act(async () => Promise.resolve());

    // Release turn A via successor turn B, then release turn B while away.
    loadLeaseStatusMock.mockResolvedValue(activeStatus("turn-b"));
    await act(() => vi.advanceTimersByTimeAsync(LEASE_STATUS_POLL_INTERVAL_MS));
    rerender(wrapper({ children: null }));

    loadLeaseStatusMock.mockResolvedValue(idleStatus);
    await act(() => vi.advanceTimersByTimeAsync(LEASE_STATUS_POLL_INTERVAL_MS));

    // Both turns are now released and idle between intervals. Hold turn A's
    // next receipt request open while turn B's requests settle normally.
    const pendingA = new Promise<{
      messages: ChatMessage[];
      next_cursor: string | null;
    }>(() => {});
    const replyB = replyMessage("reply-b", "Completed reply B.", "turn-b");
    loadRecentChatMessagesMock.mockReset();
    loadRecentChatMessagesMock
      .mockReturnValueOnce(pendingA)
      .mockResolvedValueOnce({ messages: [], next_cursor: null })
      .mockResolvedValueOnce({ messages: [], next_cursor: null })
      .mockResolvedValue({ messages: [replyB], next_cursor: null });

    await act(() => vi.advanceTimersByTimeAsync(LEASE_STATUS_POLL_INTERVAL_MS));
    expect(loadRecentChatMessagesMock).toHaveBeenCalledTimes(2);

    // Next interval: turn A is still in flight (no overlap), while turn B retries.
    await act(() => vi.advanceTimersByTimeAsync(LEASE_STATUS_POLL_INTERVAL_MS));
    expect(loadRecentChatMessagesMock).toHaveBeenCalledTimes(3);
    expect(notificationMocks.notifyCoachReply).not.toHaveBeenCalled();

    // Following interval: turn B retries again and notifies despite turn A hanging.
    await act(() => vi.advanceTimersByTimeAsync(LEASE_STATUS_POLL_INTERVAL_MS));
    expect(notificationMocks.notifyCoachReply).toHaveBeenCalledExactlyOnceWith({
      preview: "Completed reply B.",
    });
  });

  it("expires a released turn even if its receipt lookup never settles", async () => {
    vi.useFakeTimers();
    loadLeaseStatusMock.mockResolvedValue(activeStatus("turn-a"));
    await leaveChatDuringObservedTurn();
    loadLeaseStatusMock.mockResolvedValue(idleStatus);
    loadRecentChatMessagesMock.mockImplementation(() => new Promise(() => {}));
    await act(() => vi.advanceTimersByTimeAsync(LEASE_STATUS_POLL_INTERVAL_MS));
    const lookupSignal = loadRecentChatMessagesMock.mock.lastCall?.[1];
    expect(lookupSignal?.aborted).toBe(false);
    await act(() => vi.advanceTimersByTimeAsync(12_000));
    expect(lookupSignal?.aborted).toBe(true);
    const count = loadRecentChatMessagesMock.mock.calls.length;
    await act(() => vi.advanceTimersByTimeAsync(2_000));
    expect(loadRecentChatMessagesMock).toHaveBeenCalledTimes(count);
    expect(notificationMocks.notifyCoachReply).not.toHaveBeenCalled();
  });

  it("pages past newer replies to find the receipt for the observed turn", async () => {
    vi.useFakeTimers();
    loadLeaseStatusMock.mockResolvedValue(activeStatus("observed-turn"));
    loadRecentChatMessagesMock.mockImplementation((_fetchImpl, _signal, opts) =>
      Promise.resolve(
        opts?.before === "cursor-1"
          ? {
              messages: [
                userMessage("user-1", "Turn A"),
                replyMessage("reply-1", "Completed reply A.", "observed-turn"),
              ],
              next_cursor: null,
            }
          : {
              messages: [
                userMessage("user-2", "Turn B"),
                replyMessage("reply-2", "Completed reply B.", "newer-turn"),
              ],
              next_cursor: "cursor-1",
            },
      ),
    );

    await leaveChatDuringObservedTurn();
    loadLeaseStatusMock.mockResolvedValue(idleStatus);
    await act(() => vi.advanceTimersByTimeAsync(LEASE_STATUS_POLL_INTERVAL_MS));

    expect(notificationMocks.notifyCoachReply).toHaveBeenCalledExactlyOnceWith({
      preview: "Completed reply A.",
    });
  });

  it("does not announce a reply missing from the cache when a later observed turn fails", async () => {
    vi.useFakeTimers();
    loadLeaseStatusMock.mockResolvedValue(activeStatus("failed-turn"));
    loadRecentChatMessagesMock.mockResolvedValue({
      messages: [
        // The localhost cache can end at A even though the server has B and C.
        replyMessage("cached-reply", "Yesterday's reply.", "cached-turn"),
        userMessage("user-b", "How did intervals look?"),
        replyMessage("reply-b", "Nice intervals.", "intervening-turn"),
        userMessage("user-c", "What about tomorrow?"),
      ],
      next_cursor: null,
    });

    await leaveChatDuringObservedTurn();
    loadLeaseStatusMock.mockResolvedValue(idleStatus);
    await act(() => vi.advanceTimersByTimeAsync(LEASE_STATUS_POLL_INTERVAL_MS));

    expect(loadRecentChatMessagesMock).toHaveBeenCalled();
    expect(notificationMocks.notifyCoachReply).not.toHaveBeenCalled();
  });

  it("stops monitoring a released lease that never has a successful reply", async () => {
    vi.useFakeTimers();
    loadLeaseStatusMock.mockResolvedValue(activeStatus("error-turn"));
    loadRecentChatMessagesMock.mockResolvedValue({
      messages: [
        replyMessage("older-reply", "Older completed reply."),
        replyMessage("prior-reply", "Yesterday's reply."),
        userMessage("user-1", "Check my run."),
        {
          ...replyMessage("error-reply", "The coach is unavailable."),
          metadata: { finish_reason: "error", turn_id: "error-turn" },
        },
      ],
      next_cursor: null,
    });

    await leaveChatDuringObservedTurn();
    loadLeaseStatusMock.mockResolvedValue(idleStatus);
    await act(() => vi.advanceTimersByTimeAsync(LEASE_STATUS_POLL_INTERVAL_MS));
    await act(() => vi.advanceTimersByTimeAsync(20_000));
    const numberOfReads = loadRecentChatMessagesMock.mock.calls.length;
    expect(numberOfReads).toBeGreaterThan(0);

    await act(() => vi.advanceTimersByTimeAsync(LEASE_STATUS_POLL_INTERVAL_MS));
    expect(loadRecentChatMessagesMock).toHaveBeenCalledTimes(numberOfReads);
    expect(notificationMocks.notifyCoachReply).not.toHaveBeenCalled();
  });
});
