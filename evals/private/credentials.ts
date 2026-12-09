/**
 * Credentials for the private eval fixture store (#612).
 *
 * They are named `PRIVATE_FIXTURES_*`, never `EVAL_*`: the eval harness loads every
 * `EVAL_*` key from its env file into the eval process (`evals/harness/env.ts`), and
 * storage credentials must never reach an eval run. Only `EVAL_PRIVATE_PREFIX`, the
 * folder inside the bucket, is shared with it.
 *
 * `scripts/bootstrap/eval_fixtures.py` writes these names; keep the two in step.
 */
import { readFile } from "node:fs/promises";
import { parseEnv } from "node:util";

import { PrivateStoreError } from "./store";

export const TRACKS = ["stable", "candidate"] as const;
export type Track = (typeof TRACKS)[number];
export type Access = "read" | "write";

export type StoreCredentials = {
  accessKeyId: string;
  accountId: string;
  bucket: string;
  secretAccessKey: string;
};

const ALLOWED_ENV_KEYS = /^(PRIVATE_FIXTURES_[A-Z0-9_]+|EVAL_PRIVATE_PREFIX)$/;

export function isTrack(value: string): value is Track {
  return (TRACKS as readonly string[]).includes(value);
}

function keyNames(track: Track, access: Access): [string, string] {
  const base = `PRIVATE_FIXTURES_R2_${track.toUpperCase()}_${access.toUpperCase()}`;
  return [`${base}_ACCESS_KEY_ID`, `${base}_SECRET_ACCESS_KEY`];
}

/** One key pair from the environment, null when neither half is set. */
function readKeyPair(
  env: Record<string, string | undefined>,
  track: Track,
  access: Access,
): { accessKeyId: string; secretAccessKey: string } | null {
  const [idName, secretName] = keyNames(track, access);
  const accessKeyId = env[idName];
  const secretAccessKey = env[secretName];
  if (!accessKeyId && !secretAccessKey) return null;
  if (!accessKeyId || !secretAccessKey) {
    throw new PrivateStoreError(
      `incomplete credentials: set both ${idName} and ${secretName}, or neither`,
    );
  }
  return { accessKeyId, secretAccessKey };
}

/**
 * The credentials to use for `track`, or null when none are configured at all (so a
 * caller can skip). A half-configured set throws: it is a mistake, not an absence.
 *
 * Reading may fall back to the write credentials; writing never uses read-only ones.
 */
export function resolveCredentials(
  env: Record<string, string | undefined>,
  track: Track,
  access: Access,
): StoreCredentials | null {
  const order: Access[] = access === "read" ? ["read", "write"] : ["write"];
  let pair: ReturnType<typeof readKeyPair> = null;
  for (const candidate of order) {
    pair = readKeyPair(env, track, candidate);
    if (pair !== null) break;
  }
  if (pair === null) return null;
  const bucketName = `PRIVATE_FIXTURES_R2_${track.toUpperCase()}_BUCKET`;
  const accountId = env["PRIVATE_FIXTURES_R2_ACCOUNT_ID"];
  const bucket = env[bucketName];
  if (!accountId || !bucket) {
    throw new PrivateStoreError(
      `credentials for the ${track} store are set, but ${accountId ? bucketName : "PRIVATE_FIXTURES_R2_ACCOUNT_ID"} is missing`,
    );
  }
  return { ...pair, accountId, bucket };
}

/** Parses dotenv text, keeping only the keys this tool and the harness share. */
export function parsePrivateEnv(text: string): Record<string, string> {
  return Object.fromEntries(
    Object.entries(parseEnv(text)).filter(
      (entry): entry is [string, string] =>
        ALLOWED_ENV_KEYS.test(entry[0]) && typeof entry[1] === "string",
    ),
  );
}

/** Merged environment: the env file's allowlisted keys, with the shell taking precedence. */
export async function loadPrivateEnv(
  file: string,
  shell: Record<string, string | undefined>,
): Promise<Record<string, string | undefined>> {
  let text = "";
  try {
    text = await readFile(file, "utf8");
  } catch (error) {
    // A missing file is normal: CI and forks pass nothing, contributors may have none.
    // Anything else (permissions, a directory, I/O) means credentials may exist but cannot
    // be read; treating that as "no credentials" would make `pull` skip and exit 0.
    if ((error as { code?: string }).code !== "ENOENT") {
      throw new PrivateStoreError(
        `cannot read ${file}: ${error instanceof Error ? error.message : String(error)}`,
      );
    }
  }
  return { ...parsePrivateEnv(text), ...shell };
}
