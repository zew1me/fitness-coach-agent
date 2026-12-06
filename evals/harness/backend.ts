/**
 * Spawns the FastAPI backend on a shifted clock (tools/eval-backend) and stops it.
 *
 * A clock advance between turns restarts the backend at the new instant: the backend is
 * stateless between requests, so a restart is the simplest reliable control channel.
 */
import { spawn, type ChildProcess } from "node:child_process";
import { createServer } from "node:net";

import { requireLoopback, type EvalBackendEnv } from "./env";
import { type LoopbackObjectStoreEnv } from "./object-store";

const READY_TIMEOUT_MS = 60_000;
const READY_POLL_MS = 250;
const STOP_TIMEOUT_MS = 5_000;
const HEALTH_REQUEST_MS = 2_000;

export type RunningBackend = {
  baseUrl: string;
  stop(): Promise<void>;
};

export async function freePort(): Promise<number> {
  return await new Promise((resolve, reject) => {
    const server = createServer();
    server.unref();
    server.on("error", reject);
    server.listen(0, "127.0.0.1", () => {
      const address = server.address();
      server.close(() => {
        if (address !== null && typeof address === "object") {
          resolve(address.port);
        } else {
          reject(new Error("could not allocate a loopback port"));
        }
      });
    });
  });
}

async function waitForHealth(
  baseUrl: string,
  child: ChildProcess,
  output: () => string,
): Promise<void> {
  const deadline = Date.now() + READY_TIMEOUT_MS;
  while (Date.now() < deadline) {
    if (hasExited(child)) {
      throw new Error(
        `eval backend exited (${child.exitCode ?? child.signalCode}):\n${output()}`,
      );
    }
    try {
      // Bounded per request, so a backend that accepts the connection but never
      // answers cannot hold the loop past its deadline or hide a child exit.
      const response = await fetch(`${baseUrl}/health`, {
        signal: AbortSignal.timeout(
          Math.max(1, Math.min(HEALTH_REQUEST_MS, deadline - Date.now())),
        ),
      });
      if (response.ok) return;
    } catch {
      // Not listening yet, or the request timed out.
    }
    await new Promise((resolve) => setTimeout(resolve, READY_POLL_MS));
  }
  throw new Error(`eval backend did not become healthy:\n${output()}`);
}

/**
 * A child killed by a signal has a null exitCode, so both must be checked. A child that
 * never spawned has no pid and will never emit "exit".
 */
function hasExited(child: ChildProcess): boolean {
  return (
    child.pid === undefined ||
    child.exitCode !== null ||
    child.signalCode !== null
  );
}

async function stopChild(child: ChildProcess): Promise<void> {
  if (hasExited(child)) return;
  const exited = new Promise<void>((resolve) =>
    child.once("exit", () => resolve()),
  );
  child.kill("SIGTERM");
  const timeout = new Promise<"timeout">((resolve) =>
    setTimeout(() => resolve("timeout"), STOP_TIMEOUT_MS).unref(),
  );
  if ((await Promise.race([exited, timeout])) === "timeout") {
    child.kill("SIGKILL");
    await exited;
  }
}

/** Returns R2 env overrides that block pydantic-settings from reading .env fallbacks. */
export function objectStoreEnvVars(
  objectStore: LoopbackObjectStoreEnv | undefined,
): Record<string, string> {
  if (!objectStore) {
    return {
      R2_ACCESS_KEY_ID: "",
      R2_ACCOUNT_ID: "",
      R2_BUCKET: "",
      R2_ENDPOINT_URL: "",
      R2_PUBLIC_BASE_URL: "",
      R2_SECRET_ACCESS_KEY: "",
    };
  }
  requireLoopback("R2_ENDPOINT_URL", objectStore.endpointUrl);
  requireLoopback("R2_PUBLIC_BASE_URL", objectStore.publicBaseUrl);
  return {
    R2_ACCESS_KEY_ID: objectStore.accessKeyId,
    R2_ACCOUNT_ID: "",
    R2_BUCKET: objectStore.bucket,
    R2_ENDPOINT_URL: objectStore.endpointUrl,
    R2_PUBLIC_BASE_URL: objectStore.publicBaseUrl,
    R2_SECRET_ACCESS_KEY: objectStore.secretAccessKey,
  };
}

export async function startBackend(options: {
  env: EvalBackendEnv;
  now: Date;
  objectStore?: LoopbackObjectStoreEnv;
  repoRoot: string;
}): Promise<RunningBackend> {
  const port = await freePort();
  const baseUrl = `http://127.0.0.1:${port}`;
  const child = spawn(
    "uv",
    [
      "run",
      "--package",
      "fitness-coach-eval-backend",
      "eval-backend",
      "serve",
      "--port",
      String(port),
      "--now",
      options.now.toISOString(),
      "--app-dir",
      options.repoRoot,
    ],
    {
      cwd: options.repoRoot,
      // A clean environment: only what the backend needs, so no hosted credential in
      // the developer's shell (Sentry, R2, Intervals) reaches an eval run.
      env: {
        PATH: process.env["PATH"] ?? "",
        HOME: process.env["HOME"] ?? "",
        // Required by the repo's ProcessEnv typing; the Python backend ignores it.
        NODE_ENV: "development",
        APP_ENV: "development",
        APP_BASE_URL: options.env.appBaseUrl,
        APP_JWT_SECRET: options.env.jwtSecret,
        SUPABASE_URL: options.env.supabaseUrl,
        SUPABASE_SERVICE_ROLE_KEY: options.env.supabaseServiceRoleKey,
        ...objectStoreEnvVars(options.objectStore),
        ...Object.fromEntries(
          Object.entries(process.env).filter(
            (entry): entry is [string, string] =>
              entry[1] !== undefined && /^OPENAI_[A-Z0-9_]+$/.test(entry[0]),
          ),
        ),
      },
      stdio: ["ignore", "pipe", "pipe"],
    },
  );
  // spawn reports a missing or unrunnable `uv` as an "error" event rather than a
  // throw; unhandled, it would crash the harness before the scenario's cleanup runs.
  const spawned = new Promise<void>((resolve, reject) => {
    child.once("spawn", () => {
      resolve();
    });
    child.once("error", reject);
  });
  // A later error (for example a failed kill) must not crash the harness either.
  child.on("error", () => undefined);
  let output = "";
  const collect = (chunk: Buffer): void => {
    output = (output + chunk.toString()).slice(-8_000);
  };
  child.stdout.on("data", collect);
  child.stderr.on("data", collect);

  try {
    await spawned.catch((error: unknown) => {
      throw new Error(
        `eval backend could not start: ${error instanceof Error ? error.message : String(error)}`,
      );
    });
    await waitForHealth(baseUrl, child, () => output);
  } catch (error) {
    await stopChild(child);
    throw error;
  }
  return { baseUrl, stop: () => stopChild(child) };
}
