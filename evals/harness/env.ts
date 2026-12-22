/**
 * Environment for eval runs.
 *
 * Evals write fixtures and call a real model, so the data targets are pinned to the
 * local Supabase stack and only an allowlist of keys is read from the env file: a
 * developer's `.env.local` normally points at the hosted project, and its Sentry, R2
 * and Intervals credentials must never reach an eval run.
 */
import { randomBytes } from "node:crypto";
import { readFile } from "node:fs/promises";
import { parseEnv } from "node:util";

// `supabase start` always serves these demo credentials on the local stack.
export const LOCAL_SUPABASE_URL = "http://127.0.0.1:54321";
const LOCAL_SERVICE_ROLE_KEY =
  "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJpc3MiOiJzdXBhYmFzZS1kZW1vIiwicm9sZSI6InNlcnZpY2Vfcm9sZSIsImV4cCI6MTk4MzgxMjk5Nn0.EGIM96RAZx35lJzdJsyH-qQwv8Hdp7fsn3W0YpN81IU";

const ALLOWED_ENV_KEYS = /^(OPENAI_[A-Z0-9_]+|TAVILY_API_KEY|EVAL_[A-Z0-9_]+)$/;

export class UnsafeTargetError extends Error {}

const PRIVATE_FIXTURES_KEY = /^PRIVATE_FIXTURES_/;

/**
 * Removes the private fixture store's credentials from the eval process (#612).
 *
 * `--no-env-file` and the env-file allowlist keep them out of files, but a maintainer who
 * exports them in the shell would still hand them to the runner, and to anything it
 * executes. Scenarios only read the pulled `.evals-private/` directory, never R2, so the
 * runner has no use for them. Returns the names removed.
 */
export function scrubPrivateFixtureCredentials(
  env: Record<string, string | undefined> = process.env,
): string[] {
  const names = Object.keys(env).filter((name) =>
    PRIVATE_FIXTURES_KEY.test(name),
  );
  for (const name of names) {
    delete env[name];
  }
  return names;
}

export function isLoopbackUrl(url: string): boolean {
  let hostname: string;
  try {
    hostname = new URL(url).hostname;
  } catch {
    return false;
  }
  return (
    hostname === "localhost" ||
    hostname === "[::1]" ||
    /^127(\.\d{1,3}){3}$/.test(hostname)
  );
}

export function requireLoopback(label: string, url: string): void {
  if (!isLoopbackUrl(url)) {
    throw new UnsafeTargetError(
      `${label} must be a local address (127.0.0.1/localhost); got ${JSON.stringify(url)}. Evals never target preview or production.`,
    );
  }
}

/** Parses dotenv text, keeping only allowlisted keys. */
export function parseAllowedEnv(text: string): Record<string, string> {
  // The runtime's dotenv parser handles quoting, inline comments and `export`.
  return Object.fromEntries(
    Object.entries(parseEnv(text)).filter(
      (entry): entry is [string, string] =>
        ALLOWED_ENV_KEYS.test(entry[0]) && typeof entry[1] === "string",
    ),
  );
}

/**
 * Loads allowlisted keys from `EVAL_ENV_FILE` (default `.env.local`) into
 * process.env without overriding values already set in the shell. A missing file is
 * fine: CI passes keys as environment variables.
 */
export async function loadAllowedEnvFile(file: string): Promise<string[]> {
  let text: string;
  try {
    text = await readFile(file, "utf8");
  } catch {
    return [];
  }
  const loaded: string[] = [];
  for (const [key, value] of Object.entries(parseAllowedEnv(text))) {
    if (process.env[key] === undefined) {
      process.env[key] = value;
      loaded.push(key);
    }
  }
  return loaded;
}

/**
 * Whether an eval run keeps the Agents SDK's trace export off (#674). It is off unless
 * `OPENAI_AGENTS_DISABLE_TRACING` is explicitly `0` or `false`: eval traces would copy
 * seeded, and sometimes private, athlete data into the OpenAI traces dashboard, the
 * harness records its own trajectory, and a key without trace permission turns every
 * export into retried, unreadable stderr noise. Opt in to see a slow turn's spans.
 */
export function evalTraceExportDisabled(
  env: Record<string, string | undefined> = process.env,
): boolean {
  const value = env["OPENAI_AGENTS_DISABLE_TRACING"]?.trim().toLowerCase();
  return value !== "0" && value !== "false";
}

export type EvalBackendEnv = {
  appBaseUrl: string;
  jwtSecret: string;
  supabaseServiceRoleKey: string;
  supabaseUrl: string;
};

/**
 * Settings shared by the harness and the backend it spawns. The JWT secret is
 * generated per run, so eval tokens can never authenticate against another backend.
 */
export function evalBackendEnv(): EvalBackendEnv {
  const supabaseUrl = process.env["EVAL_SUPABASE_URL"] ?? LOCAL_SUPABASE_URL;
  requireLoopback("EVAL_SUPABASE_URL", supabaseUrl);
  return {
    appBaseUrl: "http://eval.localhost",
    jwtSecret: randomBytes(32).toString("hex"),
    supabaseServiceRoleKey:
      process.env["EVAL_SUPABASE_SERVICE_ROLE_KEY"] ?? LOCAL_SERVICE_ROLE_KEY,
    supabaseUrl,
  };
}
