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
import { loadChatTurnLeaseStatus } from "../../lib/coach-api";

vi.mock("../../lib/coach-api", () => ({
  loadChatTurnLeaseStatus: vi.fn(),
}));

const loadLeaseStatusMock = vi.mocked(loadChatTurnLeaseStatus);
vi.stubGlobal("React", React);

function wrapper({ children }: Readonly<{ children: ReactNode }>): ReactNode {
  return <ChatTurnLeaseProvider>{children}</ChatTurnLeaseProvider>;
}

afterEach(() => {
  vi.clearAllMocks();
  vi.useRealTimers();
});

describe("useChatTurnLease", () => {
  it("keeps send blocked and retries when the lease status cannot be loaded", async () => {
    vi.useFakeTimers();
    loadLeaseStatusMock
      .mockRejectedValueOnce(new Error("temporary outage"))
      .mockResolvedValue({ expires_at: null, in_flight: false });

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
});

describe("ChatTurnLeaseProvider background completion", () => {
  it("keeps polling and notifies when the chat consumer unmounts mid-turn", async () => {
    vi.useFakeTimers();
    let inFlight = false;
    loadLeaseStatusMock.mockImplementation(() =>
      Promise.resolve({
        expires_at: null,
        in_flight: inFlight,
      }),
    );

    let triggerStartTurn: (() => void) | null = null;
    function ChatConsumer(): ReactNode {
      const lease = useChatTurnLease("athlete-1");
      triggerStartTurn = lease.startTurn;
      return null;
    }

    const { rerender } = render(
      <ChatTurnLeaseProvider>
        <ChatConsumer />
      </ChatTurnLeaseProvider>,
    );

    await act(async () => Promise.resolve());
    inFlight = true;
    act(() => {
      triggerStartTurn?.();
    });

    // Simulate navigating away from `/` so ChatConsumer unmounts while the turn
    // is still running.
    rerender(<ChatTurnLeaseProvider>{null}</ChatTurnLeaseProvider>);

    await act(() => vi.advanceTimersByTimeAsync(LEASE_STATUS_POLL_INTERVAL_MS));
    expect(notificationMocks.notifyCoachReply).not.toHaveBeenCalled();

    inFlight = false;
    await act(() => vi.advanceTimersByTimeAsync(LEASE_STATUS_POLL_INTERVAL_MS));
    expect(notificationMocks.notifyCoachReply).toHaveBeenCalledOnce();
  });

  it("monitors an observed active lease in the background after reload and unmount", async () => {
    vi.useFakeTimers();
    let inFlight = true;
    loadLeaseStatusMock.mockImplementation(() =>
      Promise.resolve({
        expires_at: inFlight ? "2026-07-10T00:01:00Z" : null,
        in_flight: inFlight,
      }),
    );

    function ChatConsumer(): ReactNode {
      useChatTurnLease("athlete-1");
      return null;
    }

    const { rerender } = render(
      <ChatTurnLeaseProvider>
        <ChatConsumer />
      </ChatTurnLeaseProvider>,
    );

    await act(async () => Promise.resolve());

    // Unmount without ever calling startTurn (simulating a reload mid-turn
    // followed by navigating to another page).
    rerender(<ChatTurnLeaseProvider>{null}</ChatTurnLeaseProvider>);

    inFlight = false;
    await act(() => vi.advanceTimersByTimeAsync(LEASE_STATUS_POLL_INTERVAL_MS));
    expect(notificationMocks.notifyCoachReply).toHaveBeenCalledOnce();
  });
});
