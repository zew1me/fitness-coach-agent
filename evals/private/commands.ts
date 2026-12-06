/**
 * `bun run eval:private -- pull|push|promote|list` (#612).
 *
 * Exit status: 0 on success, and also when `pull` finds no credentials at all (forks and
 * contributors never have them, so that is a skip, not an error); 1 when anything fails,
 * including a `pull` that has credentials but cannot complete; 2 for a usage error.
 */
import { realpath } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { parseArgs } from "node:util";

import {
  isTrack,
  loadPrivateEnv,
  resolveCredentials,
  TRACKS,
  type Access,
  type StoreCredentials,
  type Track,
} from "./credentials";
import {
  normalizePrefix,
  promoteStore,
  pullStore,
  pushStore,
  readManifest,
  type ObjectStore,
} from "./store";

export const HELP = `Usage: bun run eval:private -- <command> [options]

Moves private eval fixtures (real athlete data) between R2 and .evals-private/, which is
gitignored. Never commit that directory or paste its contents into issues or PRs.

Commands:
  pull      Download a track into .evals-private/ (default track: stable).
            With no credentials configured it prints a skip notice and exits 0.
  push      Upload .evals-private/ to --track stable|candidate|both. Needs write credentials.
  promote   Copy the candidate track into stable. Needs write credentials for stable.
  list      Show the files in a track's manifest (default track: stable).

Options:
  --track <name>   stable | candidate (push also accepts both)
  --prefix <dir>   Folder inside the bucket (default: EVAL_PRIVATE_PREFIX)
  --dir <path>     pull only: destination (default .evals-private/)
  --force          pull only: replace a destination this tool did not create
  -h, --help       Show this help

Environment (shell, or the file named by PRIVATE_FIXTURES_ENV_FILE, default
.env.evals-private; only PRIVATE_FIXTURES_* and EVAL_PRIVATE_PREFIX are read):
  PRIVATE_FIXTURES_R2_ACCOUNT_ID
  PRIVATE_FIXTURES_R2_<TRACK>_BUCKET
  PRIVATE_FIXTURES_R2_<TRACK>_<READ|WRITE>_ACCESS_KEY_ID / _SECRET_ACCESS_KEY
  EVAL_PRIVATE_PREFIX
Provision buckets and credentials with: bun run setup:eval-fixtures
`;

export type CliDeps = {
  createStore(credentials: StoreCredentials): ObjectStore;
  env: Record<string, string | undefined>;
  error(line: string): void;
  now?: Date;
  print(line: string): void;
  repoRoot: string;
};

class UsageError extends Error {}

type Parsed = {
  command: string;
  dir: string | undefined;
  force: boolean;
  help: boolean;
  prefix: string | undefined;
  track: string | undefined;
};

function parse(argv: string[]): Parsed {
  let parsed;
  try {
    parsed = parseArgs({
      allowPositionals: true,
      args: argv,
      options: {
        dir: { type: "string" },
        force: { type: "boolean", default: false },
        help: { type: "boolean", short: "h", default: false },
        prefix: { type: "string" },
        track: { type: "string" },
      },
    });
  } catch (error) {
    throw new UsageError(
      error instanceof Error ? error.message : String(error),
    );
  }
  const { positionals, values } = parsed;
  return {
    command: positionals[0] ?? "",
    dir: values.dir,
    force: values.force,
    help: values.help,
    prefix: values.prefix,
    track: values.track,
  };
}

function requireTrack(
  value: string | undefined,
  fallback: Track | null,
): Track {
  const track = value ?? fallback;
  if (track === null || !isTrack(track)) {
    throw new UsageError(
      `--track must be one of ${TRACKS.join(", ")}${fallback === null ? " (required)" : ""}`,
    );
  }
  return track;
}

function requireCredentials(
  env: Record<string, string | undefined>,
  track: Track,
  access: Access,
): StoreCredentials {
  const credentials = resolveCredentials(env, track, access);
  if (credentials === null) {
    throw new Error(
      `no ${access} credentials for the ${track} store; run \`bun run setup:eval-fixtures\` and check PRIVATE_FIXTURES_ENV_FILE`,
    );
  }
  return credentials;
}

function describe(files: number, bytes: number): string {
  return `${files} file${files === 1 ? "" : "s"}, ${(bytes / 1024).toFixed(1)} KiB`;
}

type Context = {
  deps: CliDeps;
  env: Record<string, string | undefined>;
  parsed: Parsed;
};

function prefixFor(context: Context): string {
  return normalizePrefix(
    context.parsed.prefix ?? context.env["EVAL_PRIVATE_PREFIX"],
  );
}

function isWithin(parent: string, child: string): boolean {
  const relative = path.relative(parent, child);
  return (
    relative !== "" && !relative.startsWith("..") && !path.isAbsolute(relative)
  );
}

/**
 * Resolves symlinks in the longest existing prefix of `target`, so a destination that does
 * not exist yet is still judged by where its existing ancestors really are.
 */
async function resolveExisting(target: string): Promise<string> {
  const pending: string[] = [];
  let current = path.resolve(target);
  for (;;) {
    try {
      // The caller validates the resolved result against the allowed locations.
      // react-doctor-disable-next-line react-doctor/path-traversal-risk
      const real = await realpath(current);
      return path.join(real, ...pending.reverse());
    } catch (error) {
      const parent = path.dirname(current);
      if (
        (error as { code?: string }).code !== "ENOENT" ||
        parent === current
      ) {
        throw error;
      }
      pending.push(path.basename(current));
      current = parent;
    }
  }
}

/**
 * `pull` deletes its destination before swapping the download in, so `--dir` is limited
 * to places that are safe to delete: `.evals-private/` itself, or somewhere under the
 * system temp directory (for checking a pull in isolation). It must never be the
 * repository, anything inside it (such as `.git`), an ancestor of it, a home directory,
 * or the filesystem root. Every path is compared after resolving symlinks, so a link under
 * the temp directory that points into the repository cannot get past the check.
 */
async function resolvePullDestination(
  repoRoot: string,
  requested: string | undefined,
): Promise<string> {
  const defaultDir = path.resolve(repoRoot, ".evals-private");
  if (requested === undefined) return defaultDir;
  // The destination is validated against the allowed locations just below.
  // react-doctor-disable-next-line react-doctor/path-traversal-risk
  const destination = path.resolve(repoRoot, requested);
  if (destination === defaultDir) return destination;
  const [root, temp, real] = await Promise.all([
    resolveExisting(repoRoot),
    resolveExisting(tmpdir()),
    resolveExisting(destination),
  ]);
  const touchesRepo =
    real === root || isWithin(root, real) || isWithin(real, root);
  if (touchesRepo || !isWithin(temp, real)) {
    throw new UsageError(
      `--dir must be ${defaultDir} or a folder under ${tmpdir()} that does not contain or sit inside the repository, not ${destination}`,
    );
  }
  return destination;
}

async function pull({ deps, env, parsed }: Context): Promise<number> {
  const track = requireTrack(parsed.track, "stable");
  const credentials = resolveCredentials(env, track, "read");
  if (credentials === null) {
    deps.print(
      `Private fixtures skipped: no credentials for the ${track} store, so nothing was pulled. Scenarios that require private_data still skip unless an earlier pull left fixtures in .evals-private/ and EVAL_PRIVATE_PREFIX is set.`,
    );
    return 0;
  }
  const prefix = prefixFor({ deps, env, parsed });
  const destDir = await resolvePullDestination(deps.repoRoot, parsed.dir);
  const result = await pullStore({
    destDir,
    force: parsed.force,
    prefix,
    store: deps.createStore(credentials),
  });
  deps.print(
    `Pulled ${describe(result.files, result.bytes)} from the ${track} store (${prefix}) into ${destDir}.`,
  );
  return 0;
}

async function push({ deps, env, parsed }: Context): Promise<number> {
  const choice =
    parsed.track === "both" ? [...TRACKS] : [requireTrack(parsed.track, null)];
  const prefix = prefixFor({ deps, env, parsed });
  const sourceDir = path.join(deps.repoRoot, ".evals-private");
  for (const track of choice) {
    const credentials = requireCredentials(env, track, "write");
    // Tracks are pushed one after another so a failure stops before the next bucket.
    // react-doctor-disable-next-line react-doctor/async-await-in-loop
    const result = await pushStore({
      ...(deps.now ? { now: deps.now } : {}),
      prefix,
      sourceDir,
      store: deps.createStore(credentials),
    });
    deps.print(
      `Pushed ${result.uploaded} file(s) to the ${track} store (${prefix}); removed ${result.deleted} stale.`,
    );
  }
  return 0;
}

async function promote({ deps, env, parsed }: Context): Promise<number> {
  const prefix = prefixFor({ deps, env, parsed });
  const result = await promoteStore({
    from: deps.createStore(requireCredentials(env, "candidate", "read")),
    ...(deps.now ? { now: deps.now } : {}),
    prefix,
    to: deps.createStore(requireCredentials(env, "stable", "write")),
  });
  deps.print(
    `Promoted ${result.uploaded} file(s) from candidate to stable (${prefix}); removed ${result.deleted} stale.`,
  );
  return 0;
}

async function list({ deps, env, parsed }: Context): Promise<number> {
  const track = requireTrack(parsed.track, "stable");
  const prefix = prefixFor({ deps, env, parsed });
  const manifest = await readManifest(
    deps.createStore(requireCredentials(env, track, "read")),
    prefix,
  );
  if (manifest === null) {
    deps.print(
      `The ${track} store has no manifest under ${prefix}: it is empty.`,
    );
    return 0;
  }
  deps.print(`${track} store, ${prefix} (generated ${manifest.generated_at})`);
  for (const file of manifest.files) {
    deps.print(
      `${String(file.size).padStart(10)}  ${file.sha256.slice(0, 12)}  ${file.path}`,
    );
  }
  return 0;
}

const COMMANDS: Record<string, (context: Context) => Promise<number>> = {
  list,
  promote,
  pull,
  push,
};

export async function runCli(argv: string[], deps: CliDeps): Promise<number> {
  try {
    const parsed = parse(argv);
    if (parsed.help || parsed.command === "") {
      deps.print(HELP);
      return parsed.help ? 0 : 2;
    }
    const handler = COMMANDS[parsed.command];
    if (!handler)
      throw new UsageError(`unknown command ${JSON.stringify(parsed.command)}`);
    const envFile =
      deps.env["PRIVATE_FIXTURES_ENV_FILE"] ??
      path.join(deps.repoRoot, ".env.evals-private");
    const env = await loadPrivateEnv(envFile, deps.env);
    return await handler({ deps, env, parsed });
  } catch (error) {
    deps.error(error instanceof Error ? error.message : String(error));
    return error instanceof UsageError ? 2 : 1;
  }
}
