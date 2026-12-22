// @vitest-environment jsdom

import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { WorkoutReminderCard } from "../../components/workout-reminder-card";
import { athleteLocalDate } from "../../lib/agent/athlete-time";
import { browserTimeZone } from "../../lib/web-push";
import {
  parseWorkoutReminderLink,
  reminderQuickReplies,
  useWorkoutReminderLink,
  withoutWorkoutReminderParams,
} from "../../lib/workout-reminder-link";

beforeEach(() => {
  vi.stubGlobal("React", React);
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  window.history.replaceState(null, "", "/");
});

describe("parseWorkoutReminderLink", () => {
  it("reads today's reminder", () => {
    expect(
      parseWorkoutReminderLink(
        "?reminder=2026-12-21&workout=Tempo+run",
        "2026-12-21",
      ),
    ).toEqual({ date: "2026-12-21", workout: "Tempo run" });
  });

  it("ignores a stale or missing reminder date", () => {
    expect(
      parseWorkoutReminderLink("?reminder=2026-12-20&workout=x", "2026-12-21"),
    ).toBeNull();
    expect(parseWorkoutReminderLink("?workout=x", "2026-12-21")).toBeNull();
    expect(parseWorkoutReminderLink("", "2026-12-21")).toBeNull();
  });

  it("normalizes and bounds the workout title", () => {
    const long = `${"Intervals ".repeat(30)}`;
    const parsed = parseWorkoutReminderLink(
      `?reminder=2026-12-21&workout=${encodeURIComponent(long)}`,
      "2026-12-21",
    );
    expect(parsed?.workout.length).toBeLessThanOrEqual(120);
    expect(parsed?.workout).not.toMatch(/\s{2}/);
    expect(
      parseWorkoutReminderLink("?reminder=2026-12-21", "2026-12-21")?.workout,
    ).toBe("workout");
  });
});

describe("withoutWorkoutReminderParams", () => {
  it("drops only the reminder parameters", () => {
    expect(
      withoutWorkoutReminderParams(
        "https://coach.test/?reminder=2026-12-21&workout=Run&keep=1#end",
      ),
    ).toBe("/?keep=1#end");
    expect(withoutWorkoutReminderParams("https://coach.test/?keep=1")).toBe(
      null,
    );
  });
});

describe("reminderQuickReplies", () => {
  it("offers the four replies from the issue, naming the workout", () => {
    const replies = reminderQuickReplies("Tempo run");
    expect(replies.map((reply) => reply.label)).toEqual([
      "I'm in",
      "I need a change",
      "Can we do more?",
      "Move it",
    ]);
    for (const reply of replies) {
      expect(reply.prompt).toContain("today's Tempo run");
    }
  });
});

function LinkProbe(): React.ReactNode {
  const { reminder, dismiss } = useWorkoutReminderLink();
  return (
    <button onClick={dismiss} type="button">
      {reminder === null ? "none" : reminder.workout}
    </button>
  );
}

describe("useWorkoutReminderLink", () => {
  it("reads the link once and clears it from the address bar", () => {
    const today = athleteLocalDate(browserTimeZone());
    window.history.replaceState(
      null,
      "",
      `/?reminder=${today}&workout=Long+ride&tab=chat`,
    );

    render(<LinkProbe />);

    expect(screen.getByRole("button").textContent).toBe("Long ride");
    expect(window.location.search).toBe("?tab=chat");
    fireEvent.click(screen.getByRole("button"));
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
