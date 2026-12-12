import {
  oldestDueFollowUp,
  type CoachingMemoryRecord,
} from "./coaching-memory";

/**
 * The lead coach's view of coaching memory, rebuilt every turn from
 * `chat_model_states.coaching_memory` and rendered into the lead instructions.
 *
 * The instructions live outside the compactable `items` replay log, so this
 * block survives compaction by construction. See "Context tiers" in
 * docs/COMPACTION_DESIGN.md for what belongs in each tier and why.
 */

// Character budgets stand in for tokens (roughly four characters per token
// for this mostly-English JSON). The whole memory block is capped near 2k
// tokens; pinned records may use up to a quarter of it before the rest are
// admitted. Production threads hold few records today (#563), so these caps
// are a guard against unbounded growth rather than a routine limit.
export const MEMORY_PROMPT_CHAR_BUDGET = 8_000;
export const PINNED_MEMORY_CHAR_BUDGET = 2_000;

export type MemoryPromptEntry = {
  id: string;
  category: CoachingMemoryRecord["category"];
  statement: string;
  effectiveFrom?: string;
  effectiveUntil?: string;
  plannedDate?: string;
  followUpAt?: string;
};

export type CoachingMemoryView = {
  /** Always-relevant facts, admitted first. */
  pinned: MemoryPromptEntry[];
  /** Other in-force records, newest first. */
  active: MemoryPromptEntry[];
  /** Active records whose effectiveUntil date is before today. */
  expired: MemoryPromptEntry[];
  /** The oldest due follow-up, "omitted" if over budget, or undefined if none is due. */
  dueFollowUp: MemoryPromptEntry | "omitted" | undefined;
  /** Active records left out because the budget was exhausted. */
  omittedCount: number;
};

const ISO_DATE_PREFIX = /^(\d{4}-\d{2}-\d{2})/;

/**
 * True when the record's end date is strictly before `today` (YYYY-MM-DD in
 * the athlete's timezone). effectiveUntil is inclusive: a trip "through
 * Saturday" is still in force on Saturday. An unparseable value is never
 * classified as expired, so a free-text date can't silently retire a record.
 */
export function isMemoryExpired(
  record: Pick<CoachingMemoryRecord, "effectiveUntil">,
  today: string,
): boolean {
  const until = ISO_DATE_PREFIX.exec(record.effectiveUntil ?? "")?.[1];
  return until !== undefined && until < today;
}

function toEntry(record: CoachingMemoryRecord): MemoryPromptEntry {
  return {
    id: record.id,
    category: record.category,
    statement: record.statement,
    ...(record.effectiveFrom ? { effectiveFrom: record.effectiveFrom } : {}),
    ...(record.effectiveUntil ? { effectiveUntil: record.effectiveUntil } : {}),
    ...(record.plannedDate ? { plannedDate: record.plannedDate } : {}),
    ...(record.followUpAt ? { followUpAt: record.followUpAt } : {}),
  };
}

function entryCost(entry: MemoryPromptEntry): number {
  return JSON.stringify(entry).length;
}

/**
 * Selects which active coaching-memory records reach the lead prompt.
 *
 * Admission order under the budget: pinned (up to the pinned budget), then
 * expired records (they need an action this turn), then the due follow-up,
 * then everything else newest first. Records are appended on write, so array
 * order is recency order. Statements are never truncated: a cut-off routine or
 * identity fact is worse than an omitted one the coach knows is missing.
 */
export function selectCoachingMemoryForPrompt(
  records: readonly CoachingMemoryRecord[],
  options: { today: string; now?: Date; charBudget?: number },
): CoachingMemoryView {
  const charBudget = options.charBudget ?? MEMORY_PROMPT_CHAR_BUDGET;
  const active = records.filter((record) => record.lifecycle === "active");
  const newestFirst = [...active].reverse();
  const expired = newestFirst.filter((record) =>
    isMemoryExpired(record, options.today),
  );
  const inForce = newestFirst.filter(
    (record) => !isMemoryExpired(record, options.today),
  );
  const due = oldestDueFollowUp(inForce, options.now ?? new Date());

  const budget = new MemoryBudget();
  const pinned = budget.admitAll(
    inForce.filter((record) => record.pinned === true),
    Math.min(PINNED_MEMORY_CHAR_BUDGET, charBudget),
  );
  const expiredEntries = budget.admitAll(expired, charBudget);
  const activeEntries = budget.admitAll(
    due ? [due, ...inForce] : inForce,
    charBudget,
  );
  return {
    pinned,
    active: activeEntries,
    expired: expiredEntries,
    dueFollowUp: due && (budget.has(due.id) ? toEntry(due) : "omitted"),
    omittedCount: active.filter((record) => !budget.has(record.id)).length,
  };
}

// Admits each record at most once while the running total stays under a limit.
class MemoryBudget {
  private readonly admitted = new Set<string>();
  private used = 0;

  has(id: string): boolean {
    return this.admitted.has(id);
  }

  admitAll(
    records: readonly CoachingMemoryRecord[],
    limit: number,
  ): MemoryPromptEntry[] {
    const entries: MemoryPromptEntry[] = [];
    for (const record of records) {
      if (this.admitted.has(record.id)) continue;
      const entry = toEntry(record);
      const cost = entryCost(entry);
      if (this.used + cost > limit) continue;
      this.used += cost;
      this.admitted.add(record.id);
      entries.push(entry);
    }
    return entries;
  }
}

/**
 * Marks records whose end date has passed, for model stages that receive raw
 * records (the delegation planner and specialists), so an expired constraint
 * is not briefed as if it were still in force.
 */
export function annotateMemoryExpiry(
  records: readonly CoachingMemoryRecord[],
  today: string,
): Array<CoachingMemoryRecord & { expired?: true }> {
  return records.map((record) =>
    record.lifecycle === "active" && isMemoryExpired(record, today)
      ? { ...record, expired: true as const }
      : record,
  );
}
