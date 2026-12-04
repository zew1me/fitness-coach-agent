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

// `supabase start` always serves these demo credentials on the local stack.
export const LOCAL_SUPABASE_URL = "http://127.0.0.1:54321";
const LOCAL_SERVICE_ROLE_KEY =
  "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJpc3MiOiJzdXBhYmFzZS1kZW1vIiwicm9sZSI6InNlcnZpY2Vfcm9sZSIsImV4cCI6MTk4MzgxMjk5Nn0.EGIM96RAZx35lJzdJsyH-qQwv8Hdp7fsn3W0YpN81IU";

const ALLOWED_ENV_KEYS = /^(OPENAI_[A-Z0-9_]+|TAVILY_API_KEY|EVAL_[A-Z0-9_]+)$/;

export class UnsafeTargetError extends Error {}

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
  const allowed: Record<string, string> = {};
  for (const line of text.split("\n")) {
    const trimmed = line.trim();
    if (!trimmed || trimmed.startsWith("#")) continue;
    const separator = trimmed.indexOf("=");
    if (separator === -1) continue;
    const key = trimmed
      .slice(0, separator)
      .replace(/^export\s+/, "")
      .trim();
    if (!ALLOWED_ENV_KEYS.test(key)) continue;
    allowed[key] = trimmed
      .slice(separator + 1)
      .trim()
      .replace(/^["']|["']$/g, "");
  }
  return allowed;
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
