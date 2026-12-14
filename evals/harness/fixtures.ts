/**
 * Fixture loading: parse a fixture file and seed a fresh, per-scenario athlete into
 * **local** Supabase. Never targets preview or production (#610 decision 9).
 *
 * Fixture values may use relative time tokens so one fixture serves any scenario date:
 *   "@today"           → the scenario's start date (YYYY-MM-DD, scenario time zone)
 *   "@day-3"           → three days before it; "@day+2" → two days after
 *   "@day-3T07:30"     → that local wall time, as an ISO-8601 UTC timestamp
 *   "@ref:<key>"       → the id of an earlier row that declared `key: <key>`
 */
import { createHash, randomUUID } from "node:crypto";
import { readFile, realpath } from "node:fs/promises";
import path from "node:path";

import { type SupabaseClient } from "@supabase/supabase-js";
import { parse as parseYaml } from "yaml";
import { z } from "zod";

import { ATHLETE_SCOPES } from "./auth";
import { addDays, localDate, zonedInstant } from "./clock";
import type { LoopbackObjectStore } from "./object-store";
import {
  fixtureSchema,
  type ActivityFileSeed,
  type CoachingMemorySeed,
  type Fixture,
  type FixtureRow,
  type SeedableTable,
} from "./schema";

// Bounded time-of-day: an out-of-range time is not a token, so it is never rolled over by Date.UTC.
const TOKEN = /^@(?:today|day([+-]\d+))(?:T((?:[01]\d|2[0-3]):[0-5]\d))?$/;
const REF = /^@ref:([a-z0-9-_]+)$/i;
const FOLLOW_UP_AT = z.iso.datetime({ offset: true });

export type FixtureClock = { start: Date; timeZone: string };

export class FixtureError extends Error {}

async function readFixtureFile(
  fixturesDir: string,
  name: string,
): Promise<Fixture> {
  const file = path.join(fixturesDir, `${name}.yaml`);
  const text = await readFile(file, "utf8");
  const parsed = fixtureSchema.safeParse(parseYaml(text));
  if (!parsed.success) {
    throw new FixtureError(
      `${file}: ${parsed.error.issues.map((issue) => `${issue.path.join(".")}: ${issue.message}`).join("; ")}`,
    );
  }
  return parsed.data;
}

function profileRow(fixture: Fixture): FixtureRow {
  return Object.assign(
    {},
    ...fixture.tables
      .filter((entry) => entry.table === "athlete_profiles")
      .flatMap((entry) => entry.rows),
  ) as FixtureRow;
}

/** Layers `child` on `parent`: lists concatenate, the profile row merges. */
export function mergeFixtures(parent: Fixture, child: Fixture): Fixture {
  const profile = { ...profileRow(parent), ...profileRow(child) };
  const otherTables = [...parent.tables, ...child.tables].filter(
    (entry) => entry.table !== "athlete_profiles",
  );
  return {
    ...child,
    tables: [
      ...(Object.keys(profile).length > 0
        ? [{ table: "athlete_profiles" as const, rows: [profile] }]
        : []),
      ...otherTables,
    ],
    activity_files: [...parent.activity_files, ...child.activity_files],
    chat_history: [...parent.chat_history, ...child.chat_history],
    coaching_memory: [...parent.coaching_memory, ...child.coaching_memory],
    model_state_items:
      child.model_state_items.length > 0
        ? child.model_state_items
        : parent.model_state_items,
  };
}

export async function loadFixture(
  fixturesDir: string,
  name: string,
  seen: ReadonlySet<string> = new Set(),
): Promise<Fixture> {
  if (seen.has(name)) {
    throw new FixtureError(
      `fixture "${name}" extends itself through ${[...seen].join(" → ")}`,
    );
  }
  const fixture = await readFixtureFile(fixturesDir, name);
  if (fixture.extends === undefined) return fixture;
  const parent = await loadFixture(
    fixturesDir,
    fixture.extends,
    new Set([...seen, name]),
  );
  return mergeFixtures(parent, fixture);
}

/** Resolves one time token, or returns null when `value` is not a token. */
export function resolveTimeToken(
  value: string,
  clock: FixtureClock,
): string | null {
  const match = TOKEN.exec(value);
  if (!match) return null;
  const date = addDays(
    localDate(clock.start, clock.timeZone),
    Number(match[1] ?? "0"),
  );
  const time = match[2];
  return time ? zonedInstant(date, time, clock.timeZone).toISOString() : date;
}

/** Deep-resolves time tokens and row references in a fixture value. */
export function resolveValue(
  value: unknown,
  clock: FixtureClock,
  refs: ReadonlyMap<string, string>,
): unknown {
  if (typeof value === "string") {
    const ref = REF.exec(value);
    if (ref) {
      const id = refs.get(ref[1] ?? "");
      if (id === undefined) {
        throw new FixtureError(
          `unknown row reference ${value}; declare key on a row in an earlier table entry (rows inserted in the same batch cannot reference each other)`,
        );
      }
      return id;
    }
    return resolveTimeToken(value, clock) ?? value;
  }
  if (Array.isArray(value)) {
    return value.map((item) => resolveValue(item, clock, refs));
  }
  if (value !== null && typeof value === "object") {
    return Object.fromEntries(
      Object.entries(value).map(([key, item]) => [
        key,
        resolveValue(item, clock, refs),
      ]),
    );
  }
  return value;
}

type PreparedRow = { key: string | null; row: FixtureRow };

export function prepareRow(
  row: FixtureRow,
  userId: string,
  clock: FixtureClock,
  refs: Map<string, string>,
): PreparedRow {
  const { key, ...rest } = row;
  if (key !== undefined && typeof key !== "string") {
    throw new FixtureError("row key must be a string");
  }
  const resolved = resolveValue(rest, clock, refs) as FixtureRow;
  return { key: key ?? null, row: { ...resolved, user_id: userId } };
}

function memoryRecord(
  seed: CoachingMemorySeed,
  index: number,
  clock: FixtureClock,
): Record<string, unknown> {
  const resolve = (value: string | undefined): string | undefined =>
    value === undefined ? undefined : (resolveTimeToken(value, clock) ?? value);
  const record: Record<string, unknown> = {
    id: `fixture-memory-${index + 1}`,
    category: seed.category,
    statement: seed.statement,
    confidence: seed.confidence,
    sourceMessageIds: ["fixture"],
    lifecycle: seed.lifecycle,
  };
  const effectiveFrom = resolve(seed.effectiveFrom);
  const effectiveUntil = resolve(seed.effectiveUntil);
  const plannedDate = resolve(seed.plannedDate);
  const followUpAt = resolve(seed.followUpAt);
  if (effectiveFrom) record["effectiveFrom"] = effectiveFrom;
  if (effectiveUntil) record["effectiveUntil"] = effectiveUntil;
  if (plannedDate) record["plannedDate"] = plannedDate;
  if (followUpAt !== undefined) {
    // Matches coachingMemoryRecordSchema in lib/agent/coaching-memory.ts: date-only tokens
    // such as "@day+7" are rejected so followUpAt always carries an explicit time and offset.
    const parsed = FOLLOW_UP_AT.safeParse(followUpAt);
    if (!parsed.success) {
      throw new FixtureError(
        `coaching_memory[${index}].followUpAt must resolve to an ISO-8601 datetime with offset (e.g. "@day+7T09:00"), got ${JSON.stringify(followUpAt)}`,
      );
    }
    record["followUpAt"] = new Date(parsed.data).toISOString();
  }
  return record;
}

export type SeededAthlete = {
  grantId: string;
  threadId: string | null;
  userId: string;
};

const CONTENT_TYPE_FOR_SOURCE: Record<ActivityFileSeed["source"], string> = {
  fit_upload: "application/vnd.garmin.fit",
  gpx_upload: "application/gpx+xml",
  tcx_upload: "application/vnd.garmin.tcx+xml",
};

/** Reads a committed fixture or turn asset, refusing any path outside evals/assets/. */
export async function readEvalAsset(
  repoRoot: string,
  assetPath: string,
): Promise<Buffer> {
  const assetsRoot = path.resolve(repoRoot, "evals", "assets");
  const resolved = path.resolve(repoRoot, assetPath);
  const relative = path.relative(assetsRoot, resolved);
  if (
    relative === "" ||
    relative.startsWith("..") ||
    path.isAbsolute(relative)
  ) {
    throw new FixtureError(
      `asset path ${JSON.stringify(assetPath)} escapes evals/assets`,
    );
  }
  const [realRoot, realResolved] = await Promise.all([
    realpath(assetsRoot),
    realpath(resolved),
  ]);
  const realRelative = path.relative(realRoot, realResolved);
  if (
    realRelative === "" ||
    realRelative.startsWith("..") ||
    path.isAbsolute(realRelative)
  ) {
    throw new FixtureError(
      `asset path ${JSON.stringify(assetPath)} escapes evals/assets`,
    );
  }
  return await readFile(realResolved);
}

async function insertActivityViaRpc(
  client: SupabaseClient,
  userId: string,
  row: FixtureRow,
  source: Record<string, string>,
): Promise<string> {
  const activity = {
    ...row,
    id: typeof row["id"] === "string" ? row["id"] : randomUUID(),
    source: typeof row["source"] === "string" ? row["source"] : "manual",
    user_id: userId,
  };
  const { data, error } = await client.rpc("create_activity_with_source", {
    p_activity: activity,
    p_source: source,
    p_user_id: userId,
  });
  if (error) {
    throw new FixtureError(
      `seeding activities failed: ${error.message}${error.details ? ` (${error.details})` : ""}`,
    );
  }
  const record = (Array.isArray(data) ? data[0] : data) as
    | { id?: unknown }
    | null
    | undefined;
  if (!record || typeof record.id !== "string") {
    throw new FixtureError("seeding activities via RPC returned no id");
  }
  return record.id;
}

async function insertRows(
  client: SupabaseClient,
  table: string,
  rows: FixtureRow[],
): Promise<Array<{ id?: string }>> {
  const { data, error } = await client.from(table).insert(rows).select();
  if (error) {
    throw new FixtureError(
      `seeding ${table} failed: ${error.message}${error.details ? ` (${error.details})` : ""}`,
    );
  }
  return data as Array<{ id?: string }>;
}

async function seedTable(
  client: SupabaseClient,
  table: SeedableTable,
  rows: FixtureRow[],
  context: { clock: FixtureClock; refs: Map<string, string>; userId: string },
): Promise<void> {
  const prepared = rows.map((row) =>
    prepareRow(row, context.userId, context.clock, context.refs),
  );
  if (table === "activities") {
    const ids = await Promise.all(
      prepared.map((item) =>
        insertActivityViaRpc(client, context.userId, item.row, {}),
      ),
    );
    prepared.forEach((item, index) => {
      const id = ids[index];
      if (item.key !== null && id !== undefined) context.refs.set(item.key, id);
    });
    return;
  }
  const inserted = await insertRows(
    client,
    table,
    prepared.map((item) => item.row),
  );
  prepared.forEach((item, index) => {
    const id = inserted[index]?.id;
    if (item.key !== null && id !== undefined) context.refs.set(item.key, id);
  });
}

async function seedActivityFiles(
  client: SupabaseClient,
  entries: ActivityFileSeed[],
  options: {
    clock: FixtureClock;
    objectStore: LoopbackObjectStore | undefined;
    refs: Map<string, string>;
    repoRoot: string | undefined;
    userId: string;
  },
): Promise<void> {
  if (entries.length === 0) return;
  if (!options.repoRoot) {
    throw new FixtureError(
      "repoRoot is required to seed activity_files fixtures",
    );
  }
  const repoRoot = options.repoRoot;
  const datePrefix = localDate(
    options.clock.start,
    options.clock.timeZone,
  ).replace(/-/g, "/");

  const seeded = await Promise.all(
    entries.map(async (entry) => {
      const bytes = await readEvalAsset(repoRoot, entry.asset);
      const contentHash = createHash("sha256").update(bytes).digest("hex");
      const prepared = prepareRow(
        entry.row,
        options.userId,
        options.clock,
        options.refs,
      );
      const ext = path
        .extname(entry.filename ?? entry.asset)
        .trim()
        .toLowerCase();
      const objectKey =
        typeof prepared.row["source_file_key"] === "string"
          ? prepared.row["source_file_key"]
          : `users/${options.userId}/chat-attachment/${datePrefix}/${randomUUID()}${ext}`;
      if (options.objectStore) {
        options.objectStore.put(
          objectKey,
          bytes,
          CONTENT_TYPE_FOR_SOURCE[entry.source],
        );
      }
      const id = await insertActivityViaRpc(
        client,
        options.userId,
        {
          ...prepared.row,
          source: entry.source,
          source_file_key: objectKey,
        },
        { content_hash: contentHash },
      );
      return { id, key: entry.key ?? prepared.key };
    }),
  );
  for (const item of seeded) {
    if (item.key !== null) options.refs.set(item.key, item.id);
  }
}

async function seedChat(
  client: SupabaseClient,
  fixture: Fixture,
  userId: string,
  clock: FixtureClock,
): Promise<string | null> {
  const needsThread =
    fixture.chat_history.length > 0 ||
    fixture.coaching_memory.length > 0 ||
    fixture.model_state_items.length > 0;
  if (!needsThread) return null;

  // Like oauth_grants, chat_threads.id has no column default.
  const [thread] = await insertRows(client, "chat_threads", [
    { id: randomUUID(), user_id: userId, state: {} },
  ]);
  const threadId = thread?.id;
  if (!threadId) throw new FixtureError("seeding chat_threads returned no id");

  if (fixture.chat_history.length > 0) {
    await insertRows(
      client,
      "chat_messages",
      fixture.chat_history.map((entry) => {
        const id = randomUUID();
        return {
          id,
          thread_id: threadId,
          user_id: userId,
          role: entry.role,
          parts:
            entry.text.trim().length === 0
              ? []
              : [{ type: "text", text: entry.text }],
          metadata: {
            message_kind:
              entry.role === "user" ? "user_turn" : "assistant_reply",
            client_message_id: id,
            eval_fixture: true,
          },
          created_at: resolveTimeToken(entry.at, clock) ?? entry.at,
        };
      }),
    );
  }

  if (
    fixture.coaching_memory.length > 0 ||
    fixture.model_state_items.length > 0
  ) {
    await insertRows(client, "chat_model_states", [
      {
        thread_id: threadId,
        user_id: userId,
        items: resolveValue(fixture.model_state_items, clock, new Map()),
        coaching_memory: fixture.coaching_memory.map((seed, index) =>
          memoryRecord(seed, index, clock),
        ),
      },
    ]);
  }
  return threadId;
}

/**
 * Seeds a brand-new athlete under `userId`. The caller picks a fresh random id per
 * scenario, which keeps runs isolated from each other and from anyone else sharing the
 * local stack, and deletes by that id even when seeding fails partway.
 */
export async function seedAthlete(
  client: SupabaseClient,
  fixture: Fixture,
  options: {
    appBaseUrl: string;
    clock: FixtureClock;
    objectStore?: LoopbackObjectStore;
    repoRoot?: string;
    userId: string;
  },
): Promise<SeededAthlete> {
  const { userId } = options;
  const refs = new Map<string, string>();
  const context = { clock: options.clock, refs, userId };

  // Every athlete table foreign-keys athlete_profiles, so it goes first.
  const profileRows = fixture.tables
    .filter((entry) => entry.table === "athlete_profiles")
    .flatMap((entry) => entry.rows);
  await seedTable(
    client,
    "athlete_profiles",
    profileRows.length > 0 ? profileRows : [{ coaching_state: "active" }],
    context,
  );
  for (const entry of fixture.tables) {
    if (entry.table === "athlete_profiles") continue;
    // In file order: a later table's @ref values point at ids an earlier insert returned
    // (plan_workouts → training_plans).
    // react-doctor-disable-next-line react-doctor/async-await-in-loop
    await seedTable(client, entry.table, entry.rows, context);
  }
  await seedActivityFiles(client, fixture.activity_files, {
    clock: options.clock,
    objectStore: options.objectStore,
    refs,
    repoRoot: options.repoRoot,
    userId,
  });

  // Fixture rows describe the starting state, not live imports. Preserve their supplied
  // snapshots (or intentional absence) until the scenario itself changes an activity.
  if (
    fixture.activity_files.length > 0 ||
    fixture.tables.some((entry) => entry.table === "activities")
  ) {
    const { error } = await client
      .from("load_rebuild_pending")
      .delete()
      .eq("user_id", userId);
    if (error) {
      throw new FixtureError(
        `clearing fixture load rebuilds failed: ${error.message}`,
      );
    }
  }

  const [grant] = await insertRows(client, "oauth_grants", [
    {
      // oauth_grants.id has no column default; the backend always supplies one.
      id: randomUUID(),
      user_id: userId,
      client_id: options.appBaseUrl,
      redirect_uri: options.appBaseUrl,
      scopes: ATHLETE_SCOPES,
    },
  ]);
  if (!grant?.id) throw new FixtureError("seeding oauth_grants returned no id");

  const threadId = await seedChat(client, fixture, userId, options.clock);
  return { grantId: grant.id, threadId, userId };
}

/** Removes a seeded athlete; every other athlete table cascades from these three. */
export async function deleteAthlete(
  client: SupabaseClient,
  userId: string,
): Promise<string[]> {
  const tables = ["chat_threads", "oauth_grants", "athlete_profiles"];
  const results = await Promise.all(
    tables.map((table) => client.from(table).delete().eq("user_id", userId)),
  );
  return results.flatMap(({ error }, index) =>
    error ? [`${tables[index] ?? "?"}: ${error.message}`] : [],
  );
}
