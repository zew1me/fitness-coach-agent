// @vitest-environment jsdom

import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
} from "@testing-library/react";
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { WorkoutReminderCard } from "../../components/workout-reminder-card";
import { athleteLocalDate } from "../../lib/agent/athlete-time";
import type { CalendarResponse } from "../../lib/schemas";
import { browserTimeZone } from "../../lib/web-push";
import {
  isWorkoutReminderLink,
  reminderQuickReplies,
  useWorkoutReminderLink,
  withoutWorkoutReminderParams,
} from "../../lib/workout-reminder-link";

const mockCalendar = vi.hoisted(() => vi.fn());
vi.mock("../../lib/coach-api", () => ({ loadCalendar: mockCalendar }));

function calendar(today: string, title = "Long ride"): CalendarResponse {
  return {
    active_plan_id: "active",
    start: today,
    end: today,
    activities: [],
    planned_workouts: [
      {
        id: "workout-1",
        sport: "cycling",
        plan_id: "active",
        workout_date: today,
        workout_type: "tempo",
        status: "scheduled",
        title,
      },
    ],
  };
}

beforeEach(() => {
  vi.stubGlobal("React", React);
  mockCalendar.mockReset();
  mockCalendar.mockImplementation((today: string) =>
    Promise.resolve(calendar(today)),
  );
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
  window.history.replaceState(null, "", "/");
});

describe("reminder navigation", () => {
  it("accepts the data-free marker and only today's legacy links", () => {
    expect(isWorkoutReminderLink("?reminder=1", "2026-12-21")).toBe(true);
    expect(
      isWorkoutReminderLink(
        "?reminder=2026-12-21&workout=private",
        "2026-12-21",
      ),
    ).toBe(true);
    expect(
      isWorkoutReminderLink(
        "?reminder=2026-12-20&workout=private",
        "2026-12-21",
      ),
    ).toBe(false);
    expect(
      withoutWorkoutReminderParams(
        "https://coach.test/?reminder=2026-12-21&workout=private&keep=1#end",
      ),
    ).toBe("/?keep=1#end");
    expect(
      withoutWorkoutReminderParams("https://coach.test/?keep=1&reminder=1"),
    ).toBe("/?keep=1");
  });

  it("offers the four prefilling replies", () => {
    const replies = reminderQuickReplies("Tempo run");
    expect(replies.map((reply) => reply.label)).toEqual([
      "I'm in",
      "I need a change",
      "Can we do more?",
      "Move it",
    ]);
    for (const reply of replies)
      expect(reply.prompt).toContain("today's Tempo run");
  });
});

function LinkProbe({
  userId = "athlete-a",
}: {
  userId?: string;
}): React.ReactNode {
  const { reminder, dismiss } = useWorkoutReminderLink(userId);
  return (
    <button onClick={dismiss} type="button">
      {reminder === null ? "none" : reminder.workout}
    </button>
  );
}

describe("useWorkoutReminderLink", () => {
  it("loads the signed-in athlete's active workout and clears the marker", async () => {
    window.history.replaceState(null, "", "/?tab=chat&reminder=1");
    await act(async () => {
      render(<LinkProbe />);
      await Promise.resolve();
    });
    expect(screen.getByRole("button").textContent).toBe("Long ride");
    expect(window.location.search).toBe("?tab=chat");
    expect(window.location.hash).toBe("");
    expect(mockCalendar).toHaveBeenCalledWith(
      expect.any(String),
      expect.any(String),
      fetch,
      expect.any(AbortSignal),
      "athlete-a",
    );
    fireEvent.click(screen.getByRole("button"));
    expect(screen.getByRole("button").textContent).toBe("none");
  });

  it("does not show a workout from a different athlete after an account switch", async () => {
    let resolveA!: (value: ReturnType<typeof calendar>) => void;
    mockCalendar.mockImplementation(
      (
        today: string,
        _end: string,
        _fetch: unknown,
        _signal: unknown,
        user: string,
      ) =>
        user === "athlete-a"
          ? new Promise((resolve) => {
              resolveA = resolve;
            })
          : Promise.resolve(calendar(today, "B workout")),
    );
    window.history.replaceState(null, "", "/?reminder=1");
    const view = render(<LinkProbe userId="athlete-a" />);
    await act(async () => {
      view.rerender(<LinkProbe userId="athlete-b" />);
      await Promise.resolve();
    });
    expect(screen.getByRole("button").textContent).toBe("B workout");
    await act(async () => {
      resolveA(
        calendar(athleteLocalDate(browserTimeZone()), "A private workout"),
      );
      await Promise.resolve();
    });
    expect(screen.getByRole("button").textContent).toBe("B workout");
  });

  it("bounds the full workout title including the extra count", async () => {
    mockCalendar.mockImplementation((today: string) => {
      const value = calendar(today, "Long ride ".repeat(30));
      const first = value.planned_workouts[0];
      if (first === undefined) throw new Error("fixture missing workout");
      value.planned_workouts.push({ ...first, id: "second" });
      return Promise.resolve(value);
    });
    window.history.replaceState(null, "", "/?reminder=1");
    await act(async () => {
      render(<LinkProbe />);
      await Promise.resolve();
    });
    const text = screen.getByRole("button").textContent;
    expect(text.length).toBeLessThanOrEqual(120);
    expect(text).toContain(" + 1 more");
  });

  it("ignores stale or superseded workouts", async () => {
    mockCalendar.mockImplementation((today: string) =>
      Promise.resolve({
        ...calendar(today),
        active_plan_id: "new-plan",
      }),
    );
    window.history.replaceState(null, "", "/?reminder=1");
    await act(async () => {
      render(<LinkProbe />);
      await Promise.resolve();
    });
    expect(screen.getByRole("button").textContent).toBe("none");
  });

  it("expires on focus after sleep or a visible clock change", async () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date(2026, 11, 21, 8, 0, 0));
    window.history.replaceState(null, "", "/?reminder=1");
    await act(async () => {
      render(<LinkProbe />);
      await Promise.resolve();
    });
    expect(screen.getByRole("button").textContent).toBe("Long ride");
    vi.setSystemTime(new Date(2026, 11, 22, 8, 0, 0));
    act(() => {
      window.dispatchEvent(new Event("focus"));
    });
    expect(screen.getByRole("button").textContent).toBe("none");
  });

  it("expires on the periodic check when the clock moves forward", async () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date(2026, 11, 21, 8, 0, 0));
    window.history.replaceState(null, "", "/?reminder=1");
    await act(async () => {
      render(<LinkProbe />);
      await Promise.resolve();
    });
    vi.setSystemTime(new Date(2026, 11, 22, 8, 0, 0));
    act(() => {
      vi.advanceTimersByTime(60_000);
    });
    expect(screen.getByRole("button").textContent).toBe("none");
  });

  it("expires a retained reminder when the local day changes", async () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date(2026, 11, 21, 23, 59, 0));
    window.history.replaceState(null, "", "/?reminder=1");
    await act(async () => {
      render(<LinkProbe />);
      await Promise.resolve();
    });
    expect(screen.getByRole("button").textContent).toBe("Long ride");
    act(() => {
      vi.advanceTimersByTime(65_000);
    });
    expect(screen.getByRole("button").textContent).toBe("none");
  });
});

describe("WorkoutReminderCard", () => {
  it("prefills a reply, dismisses, and links to reminder settings", () => {
    const onPick = vi.fn();
    const onDismiss = vi.fn();
    const onManage = vi.fn();
    render(
      <WorkoutReminderCard
        onDismiss={onDismiss}
        onManage={onManage}
        onPick={onPick}
        reminder={{ date: "2026-12-21", workout: "Tempo run" }}
      />,
    );

    expect(
      screen.getByRole("region", { name: "Today's workout" }),
    ).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Move it" }));
    expect(onPick).toHaveBeenCalledWith(
      "Can we move today's Tempo run to another day?",
    );
    fireEvent.click(screen.getByRole("button", { name: "Reminder settings" }));
    expect(onManage).toHaveBeenCalledTimes(1);
    fireEvent.click(
      screen.getByRole("button", { name: "Dismiss today's workout" }),
    );
    expect(onDismiss).toHaveBeenCalledTimes(1);
  });
});
