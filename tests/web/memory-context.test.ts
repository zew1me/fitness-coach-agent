import { describe, expect, it } from "vitest";

import {
  annotateMemoryExpiry,
  isMemoryExpired,
  selectCoachingMemoryForPrompt,
} from "../../lib/agent/memory-context";

import { memoryRecord } from "./agent-fixtures";

const TODAY = "2026-11-23";
const NOW = new Date("2026-11-23T15:00:00Z");

describe("isMemoryExpired", () => {
  it.each([
    ["2026-11-22", true],
    ["2026-11-22T23:59:00-08:00", true],
    // effectiveUntil is inclusive: the end day itself is still in force.
    ["2026-11-23", false],
    ["2026-11-24", false],
    // Unparseable free text is never treated as expired.
    ["next Saturday", false],
    [undefined, false],
  ])("effectiveUntil %s → %s", (effectiveUntil, expected) => {
    expect(
      isMemoryExpired(
        effectiveUntil === undefined ? {} : { effectiveUntil },
        TODAY,
      ),
    ).toBe(expected);
  });
});

describe("selectCoachingMemoryForPrompt", () => {
  it("skips non-active records and sorts active ones newest first", () => {
    const view = selectCoachingMemoryForPrompt(
      [
        memoryRecord({ id: "oldest" }),
        memoryRecord({ id: "resolved", lifecycle: "resolved" }),
        memoryRecord({ id: "superseded", lifecycle: "superseded" }),
        memoryRecord({ id: "newest" }),
      ],
      { today: TODAY, now: NOW },
    );

    expect(view.active.map((entry) => entry.id)).toEqual(["newest", "oldest"]);
    expect(view.omittedCount).toBe(0);
  });

  it("puts pinned records first, separates expired ones and keeps open-ended ones active", () => {
    const view = selectCoachingMemoryForPrompt(
      [
        memoryRecord({ id: "identity", pinned: true }),
        memoryRecord({
          id: "trip",
          category: "constraint",
          effectiveUntil: "2026-11-21",
        }),
        memoryRecord({ id: "knee", category: "constraint" }),
        memoryRecord({
          id: "expired-pin",
          pinned: true,
          effectiveUntil: "2026-11-01",
        }),
      ],
      { today: TODAY, now: NOW },
    );

    expect(view.pinned.map((entry) => entry.id)).toEqual(["identity"]);
    expect(view.expired.map((entry) => entry.id)).toEqual([
      "expired-pin",
      "trip",
    ]);
    expect(view.active.map((entry) => entry.id)).toEqual(["knee"]);
  });

  it("renders the internal fields the coach needs and nothing else", () => {
    const view = selectCoachingMemoryForPrompt(
      [
        memoryRecord({
          id: "trip",
          category: "constraint",
          statement: "Away",
          effectiveFrom: "2026-11-17",
          effectiveUntil: "2026-11-30",
          outcome: "n/a",
        }),
      ],
      { today: TODAY, now: NOW },
    );

    expect(view.active).toEqual([
      {
        id: "trip",
        category: "constraint",
        statement: "Away",
        effectiveFrom: "2026-11-17",
        effectiveUntil: "2026-11-30",
      },
    ]);
  });

  it("admits the due follow-up ahead of newer records and reports it", () => {
    const view = selectCoachingMemoryForPrompt(
      [
        memoryRecord({
          id: "due",
          category: "follow_up",
          followUpAt: "2026-11-22T12:00:00.000Z",
        }),
        memoryRecord({ id: "newer" }),
      ],
      { today: TODAY, now: NOW },
    );

    expect(view.dueFollowUp).toMatchObject({ id: "due" });
    expect(view.active.map((entry) => entry.id)).toEqual(["due", "newer"]);
  });

  it("omits whole records past the budget, oldest first, and counts them", () => {
    const statement = "x".repeat(200);
    const records = Array.from({ length: 10 }, (_, index) =>
      memoryRecord({ id: `r${index}`, statement }),
    );
    const view = selectCoachingMemoryForPrompt(records, {
      today: TODAY,
      now: NOW,
      charBudget: 1_000,
    });

    expect(view.active.length).toBeGreaterThan(0);
    expect(view.active[0]?.id).toBe("r9");
    expect(view.active.every((entry) => entry.statement === statement)).toBe(
      true,
    );
    expect(view.active.length + view.omittedCount).toBe(10);
    expect(view.omittedCount).toBeGreaterThan(0);
  });

  it("caps pinned records at the pinned budget and lets the overflow compete as active", () => {
    const statement = "p".repeat(600);
    const records = Array.from({ length: 5 }, (_, index) =>
      memoryRecord({ id: `p${index}`, pinned: true, statement }),
    );
    const view = selectCoachingMemoryForPrompt(records, {
      today: TODAY,
      now: NOW,
    });

    expect(view.pinned.length).toBeLessThan(5);
    expect(view.pinned.length + view.active.length).toBe(5);
  });
});

describe("annotateMemoryExpiry", () => {
  it("flags only active records whose end date has passed", () => {
    const annotated = annotateMemoryExpiry(
      [
        memoryRecord({ id: "trip", effectiveUntil: "2026-11-21" }),
        memoryRecord({
          id: "closed",
          lifecycle: "resolved",
          effectiveUntil: "2026-11-21",
        }),
        memoryRecord({ id: "open" }),
      ],
      TODAY,
    );

    expect(annotated.map((record) => "expired" in record)).toEqual([
      true,
      false,
      false,
    ]);
  });
});
