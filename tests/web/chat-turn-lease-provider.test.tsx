/** @vitest-environment jsdom */

import { act, render, renderHook } from "@testing-library/react";
import React, { type ReactNode } from "react";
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

function replyMessage(id: string, text: string): ChatMessage {
  return {
    attachments: [],
    created_at: "2026-07-10T00:00:00Z",
    id,
    metadata: { message_kind: "assistant_reply", finish_reason: "stop" },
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

afterEach(() => {
  vi.resetAllMocks();
  vi.useRealTimers();
});

describe("useChatTurnLease", () => {
  it("keeps send blocked and retries when the lease status cannot be loaded", async () => {
    vi.useFakeTimers();
    loadLeaseStatusMock
      .mockRejectedValueOnce(new Error("temporary outage"))
      .mockResolvedValue({ expires_at: null, in_flight: false });

    const { result } = renderHook(() => useChatTurnLease("athlete-1", null), {
      wrapper,
    });

    await act(async () => Promise.resolve());
    expect(loadLeaseStatusMock).toHaveBeenCalledOnce();
    expect(result.current.turnInFlight).toBe(true);

    await act(() => vi.advanceTimersByTimeAsync(LEASE_STATUS_POLL_INTERVAL_MS));

    expect(loadLeaseStatusMock.mock.calls.length).toBeGreaterThanOrEqual(2);
    expect(result.current.turnInFlight).toBe(false);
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

    const { result } = renderHook(() => useChatTurnLease("athlete-1", null), {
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
    let inFlight = false;
    loadLeaseStatusMock.mockImplementation(() =>
      Promise.resolve({
        expires_at: inFlight ? "2026-07-10T00:01:00Z" : null,
        in_flight: inFlight,
      }),
    );

    const { result } = renderHook(() => useChatTurnLease("athlete-1", null), {
      wrapper,
    });
    await act(async () => Promise.resolve());
    expect(result.current.turnInFlight).toBe(false);

    // Another tab acquires the lease right before this tab sends; this tab gets
    // 409 and cancels its local submission, then observes the other tab's lease.
    inFlight = true;
    act(() => {
      result.current.startTurn();
      result.current.cancelTurn();
    });
    await act(() => vi.advanceTimersByTimeAsync(LEASE_STATUS_POLL_INTERVAL_MS));
    expect(result.current.turnInFlight).toBe(true);
    expect(result.current.releaseVersion).toBe(0);

    inFlight = false;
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
      const lease = useChatTurnLease("athlete-1", "prior-reply");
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

  it("waits for a new persisted reply after an observed lease releases away from chat", async () => {
    vi.useFakeTimers();
    let inFlight = true;
    loadLeaseStatusMock.mockImplementation(() =>
      Promise.resolve({
        expires_at: inFlight ? "2026-07-10T00:01:00Z" : null,
        in_flight: inFlight,
      }),
    );

    loadRecentChatMessagesMock.mockResolvedValue({
      messages: [replyMessage("prior-reply", "Yesterday's reply.")],
      next_cursor: null,
    });
    function ChatConsumer(): ReactNode {
      useChatTurnLease("athlete-1", "prior-reply");
      return null;
    }

    const { rerender } = render(wrapper({ children: <ChatConsumer /> }));
    await act(async () => Promise.resolve());

    // Unmount without a local send (e.g. after a full reload mid-turn).
    rerender(wrapper({ children: null }));
    inFlight = false;
    await act(() => vi.advanceTimersByTimeAsync(LEASE_STATUS_POLL_INTERVAL_MS));
    expect(loadRecentChatMessagesMock).toHaveBeenCalled();
    expect(notificationMocks.notifyCoachReply).not.toHaveBeenCalled();

    loadRecentChatMessagesMock.mockResolvedValue({
      messages: [
        replyMessage("prior-reply", "Yesterday's reply."),
        userMessage("user-1", "How did intervals look?"),
        replyMessage("new-reply", "Nice intervals."),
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

  it("finds a completed reply after baseline even when another tab sends a newer user message", async () => {
    vi.useFakeTimers();
    let inFlight = true;
    loadLeaseStatusMock.mockImplementation(() =>
      Promise.resolve({
        expires_at: inFlight ? "2026-07-10T00:01:00Z" : null,
        in_flight: inFlight,
      }),
    );

    loadRecentChatMessagesMock.mockResolvedValue({
      messages: [
        replyMessage("prior-reply", "Yesterday's reply."),
        userMessage("user-1", "Check my intervals."),
        replyMessage("reply-1", "Solid threshold work."),
        userMessage("user-2", "What about tomorrow?"),
      ],
      next_cursor: null,
    });
    function ChatConsumer(): ReactNode {
      useChatTurnLease("athlete-1", "prior-reply");
      return null;
    }

    const { rerender } = render(wrapper({ children: <ChatConsumer /> }));
    await act(async () => Promise.resolve());

    rerender(wrapper({ children: null }));
    inFlight = false;
    await act(() => vi.advanceTimersByTimeAsync(LEASE_STATUS_POLL_INTERVAL_MS));

    expect(notificationMocks.notifyCoachReply).toHaveBeenCalledExactlyOnceWith({
      preview: "Solid threshold work.",
    });
  });

  it("follows older pages to locate the baseline and ignores replies before it", async () => {
    vi.useFakeTimers();
    let inFlight = true;
    loadLeaseStatusMock.mockImplementation(() =>
      Promise.resolve({
        expires_at: inFlight ? "2026-07-10T00:01:00Z" : null,
        in_flight: inFlight,
      }),
    );

    loadRecentChatMessagesMock.mockImplementation(
      (_fetchImpl, _signal, opts) => {
        if (opts?.before === "cursor-1") {
          return Promise.resolve({
            messages: [
              replyMessage("older-reply", "Last week's reply."),
              replyMessage("prior-reply", "Yesterday's reply."),
              userMessage("user-1", "Turn A"),
            ],
            next_cursor: null,
          });
        }
        return Promise.resolve({
          messages: [
            replyMessage("reply-1", "Completed reply A."),
            userMessage("user-2", "Turn B started"),
          ],
          next_cursor: "cursor-1",
        });
      },
    );
    function ChatConsumer(): ReactNode {
      useChatTurnLease("athlete-1", "prior-reply");
      return null;
    }

    const { rerender } = render(wrapper({ children: <ChatConsumer /> }));
    await act(async () => Promise.resolve());

    rerender(wrapper({ children: null }));
    inFlight = false;
    await act(() => vi.advanceTimersByTimeAsync(LEASE_STATUS_POLL_INTERVAL_MS));

    expect(notificationMocks.notifyCoachReply).toHaveBeenCalledExactlyOnceWith({
      preview: "Completed reply A.",
    });
  });

  it("stops monitoring a released lease that never has a successful reply", async () => {
    vi.useFakeTimers();
    loadLeaseStatusMock.mockResolvedValue({
      expires_at: null,
      in_flight: true,
    });
    loadRecentChatMessagesMock.mockResolvedValue({
      messages: [
        replyMessage("older-reply", "Older completed reply."),
        replyMessage("prior-reply", "Yesterday's reply."),
        userMessage("user-1", "Check my run."),
        {
          ...replyMessage("error-reply", "The coach is unavailable."),
          metadata: { finish_reason: "error" },
        },
      ],
      next_cursor: null,
    });
    function ChatConsumer(): ReactNode {
      useChatTurnLease("athlete-1", "prior-reply");
      return null;
    }

    const { rerender } = render(wrapper({ children: <ChatConsumer /> }));
    await act(async () => Promise.resolve());
    rerender(wrapper({ children: null }));
    loadLeaseStatusMock.mockResolvedValue({
      expires_at: null,
      in_flight: false,
    });
    await act(() => vi.advanceTimersByTimeAsync(LEASE_STATUS_POLL_INTERVAL_MS));
    await act(() => vi.advanceTimersByTimeAsync(20_000));
    const numberOfReads = loadRecentChatMessagesMock.mock.calls.length;
    expect(numberOfReads).toBeGreaterThan(0);

    await act(() => vi.advanceTimersByTimeAsync(LEASE_STATUS_POLL_INTERVAL_MS));
    expect(loadRecentChatMessagesMock).toHaveBeenCalledTimes(numberOfReads);
    expect(notificationMocks.notifyCoachReply).not.toHaveBeenCalled();
  });
});
