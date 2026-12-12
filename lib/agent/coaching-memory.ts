import { z } from "zod";

export const coachingMemoryRecordSchema = z.object({
  id: z.string().min(1),
  category: z.enum([
    "commitment",
    "constraint",
    "follow_up",
    "insight",
    "outcome",
    "preference",
  ]),
  statement: z.string().min(1),
  confidence: z.number().min(0).max(1),
  sourceMessageIds: z.array(z.string().min(1)).min(1),
  effectiveFrom: z.string().optional(),
  effectiveUntil: z.string().optional(),
  lifecycle: z.enum(["active", "superseded", "resolved", "dismissed"]),
  supersededBy: z.string().optional(),
  plannedDate: z.iso.date().optional(),
  followUpAt: z.iso
    .datetime({ offset: true })
    .transform((value) => new Date(value).toISOString())
    .optional(),
  outcome: z.string().optional(),
  // Pinned records are always-relevant facts (name, form of address, pronouns,
  // standing facts the athlete asked the coach to always keep in mind). They
  // are rendered first in the lead prompt's memory block and are never dropped
  // for budget ahead of unpinned records (docs/COMPACTION_DESIGN.md, "Context
  // tiers").
  pinned: z.boolean().optional(),
  extractedByCompaction: z.literal(true).optional(),
});

export type CoachingMemoryRecord = z.infer<typeof coachingMemoryRecordSchema>;

// Strict function calls send null for unused fields. Also accept omission so
// non-strict/parallel model calls can use the same validator.
function unusedAsUndefined<T extends z.ZodType<string>>(
  schema: T,
): z.ZodOptional<
  z.ZodPipe<
    z.ZodNullable<T>,
    z.ZodTransform<string | undefined, z.output<T> | null>
  >
> {
  return schema
    .nullable()
    .transform((value): string | undefined => value ?? undefined)
    .optional();
}

const unusedBooleanAsUndefined = z
  .boolean()
  .nullable()
  .transform((value): boolean | undefined => value ?? undefined)
  .optional();

const newRecordSchema = coachingMemoryRecordSchema
  .omit({ lifecycle: true, extractedByCompaction: true })
  .extend({
    effectiveFrom: unusedAsUndefined(z.string()),
    effectiveUntil: unusedAsUndefined(z.string()),
    supersededBy: unusedAsUndefined(z.string()),
    plannedDate: unusedAsUndefined(z.iso.date()),
    followUpAt: unusedAsUndefined(z.iso.datetime({ offset: true })),
    outcome: unusedAsUndefined(z.string()),
    pinned: unusedBooleanAsUndefined,
  });

const coachingMemoryOperationSchema = z.discriminatedUnion("action", [
  z.object({ action: z.literal("upsert"), record: newRecordSchema }),
  z.object({
    action: z.literal("supersede"),
    id: z.string(),
    replacement: newRecordSchema,
  }),
  z.object({
    action: z.literal("resolve"),
    id: z.string(),
    outcome: newRecordSchema.shape.outcome,
  }),
  z.object({ action: z.literal("dismiss"), id: z.string() }),
]);

export const coachingMemoryToolSchema = z.object({
  operation: coachingMemoryOperationSchema,
});

// Export the constraints directly: the Agents SDK's Zod conversion strips
// bounds such as minItems and the confidence range. All strict-mode keys are
// required on the wire; the unused ones already include null in their schema.
export const coachingMemoryToolParameters = {
  ...z.toJSONSchema(coachingMemoryToolSchema, {
    io: "input",
    target: "draft-7",
    override: ({ jsonSchema }) => {
      if (jsonSchema.oneOf) {
        jsonSchema.anyOf = jsonSchema.oneOf;
        delete jsonSchema.oneOf;
      }
      if (jsonSchema.properties) {
        jsonSchema.required = Object.keys(jsonSchema.properties);
        jsonSchema.additionalProperties = false;
      }
    },
  }),
};
export type CoachingMemoryOperation = z.infer<
  typeof coachingMemoryOperationSchema
>;

export function dueFollowUpAt(
  record: Pick<CoachingMemoryRecord, "plannedDate" | "followUpAt">,
): string | undefined {
  if (record.followUpAt) return record.followUpAt;
  if (!record.plannedDate) return undefined;
  const planned = new Date(`${record.plannedDate}T12:00:00.000Z`);
  planned.setUTCDate(planned.getUTCDate() + 1);
  return planned.toISOString();
}

function activeRecord(
  record: z.infer<typeof newRecordSchema>,
): CoachingMemoryRecord {
  const parsed = newRecordSchema.parse(record);
  return coachingMemoryRecordSchema.parse({
    ...parsed,
    lifecycle: "active",
    followUpAt: dueFollowUpAt(parsed),
  });
}

export function applyMemoryOperation(
  records: CoachingMemoryRecord[],
  rawOperation: CoachingMemoryOperation,
): CoachingMemoryRecord[] {
  const operation = coachingMemoryOperationSchema.parse(rawOperation);
  if (operation.action === "upsert") {
    const record = activeRecord(operation.record);
    return [...records.filter((item) => item.id !== record.id), record];
  }
  if (operation.action === "supersede") {
    if (!records.some((item) => item.id === operation.id)) {
      throw new Error(
        `Cannot supersede missing coaching memory record: ${operation.id}`,
      );
    }
    const replacement = activeRecord(operation.replacement);
    if (records.some((item) => item.id === replacement.id)) {
      throw new Error(
        `Cannot supersede with duplicate coaching memory record: ${replacement.id}`,
      );
    }
    return [
      ...records.map((item) =>
        item.id === operation.id
          ? {
              ...item,
              lifecycle: "superseded" as const,
              supersededBy: replacement.id,
            }
          : item,
      ),
      replacement,
    ];
  }
  if (!records.some((item) => item.id === operation.id)) {
    throw new Error(
      `Cannot ${operation.action} missing coaching memory record: ${operation.id}`,
    );
  }
  return records.map((item) =>
    item.id === operation.id
      ? {
          ...item,
          lifecycle:
            operation.action === "resolve"
              ? ("resolved" as const)
              : ("dismissed" as const),
          ...(operation.action === "resolve" && operation.outcome
            ? { outcome: operation.outcome }
            : {}),
        }
      : item,
  );
}

export function mergeCompactionMemories(
  records: Record<string, unknown>[],
  extracted: CoachingMemoryRecord[],
): Record<string, unknown>[] {
  const newById = new Map(extracted.map((memory) => [memory.id, memory]));
  const merged = records.map((record) => {
    const id = record["id"];
    if (typeof id !== "string") return record;
    const next = newById.get(id);
    newById.delete(id);
    if (
      !next ||
      record["extractedByCompaction"] !== true ||
      record["lifecycle"] !== "active"
    )
      return record;
    const prev = coachingMemoryRecordSchema.safeParse(record);
    if (!prev.success) return record;
    const previousSources = new Set(prev.data.sourceMessageIds);
    if (next.sourceMessageIds.every((ref) => previousSources.has(ref)))
      return record;
    // The new extraction is from a later evicted span. An explicit upsert
    // removes the extraction marker, and resolve/dismiss leaves it inactive.
    return next;
  });
  return [...merged, ...newById.values()];
}

export function oldestDueFollowUp(
  records: CoachingMemoryRecord[],
  now = new Date(),
): CoachingMemoryRecord | undefined {
  return records
    .filter(
      (record) =>
        record.lifecycle === "active" &&
        record.followUpAt &&
        new Date(record.followUpAt) <= now,
    )
    .sort(
      (left, right) =>
        new Date(left.followUpAt ?? 0).getTime() -
        new Date(right.followUpAt ?? 0).getTime(),
    )[0];
}
