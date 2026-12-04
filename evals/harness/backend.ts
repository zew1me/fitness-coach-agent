/**
 * Spawns the FastAPI backend on a shifted clock (tools/eval-backend) and stops it.
 *
 * A clock advance between turns restarts the backend at the new instant: the backend is
 * stateless between requests, so a restart is the simplest reliable control channel.
 */
import { spawn, type ChildProcess } from "node:child_process";
import { createServer } from "node:net";

import { type EvalBackendEnv } from "./env";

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

/** A child killed by a signal has a null exitCode, so both must be checked. */
function hasExited(child: ChildProcess): boolean {
  return child.exitCode !== null || child.signalCode !== null;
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

export async function startBackend(options: {
  env: EvalBackendEnv;
  now: Date;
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
  let output = "";
  const collect = (chunk: Buffer): void => {
    output = (output + chunk.toString()).slice(-8_000);
  };
  child.stdout.on("data", collect);
  child.stderr.on("data", collect);

  try {
    await waitForHealth(baseUrl, child, () => output);
  } catch (error) {
    await stopChild(child);
    throw error;
  }
  return { baseUrl, stop: () => stopChild(child) };
}
