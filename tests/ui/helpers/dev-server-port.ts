import { createHash } from "node:crypto";
import { statSync } from "node:fs";
import path from "node:path";

/** Port the primary checkout's dev server uses, matching `next dev`'s default. */
export const DEFAULT_DEV_SERVER_PORT = 3000;

/**
 * Linked worktrees get a port from this range so they never land on the primary
 * checkout's 3000. 900 slots keep a collision between two worktrees unlikely
 * while staying clear of the backend's 8001 used by `dev:local`.
 */
const WORKTREE_PORT_BASE = 3100;
const WORKTREE_PORT_SPAN = 900;

/**
 * Ports `next dev` refuses to bind ("Bad port: ... is reserved for ..."): the
 * WHATWG fetch spec's blocked ports. Mirrored from `KNOWN_RESERVED_PORTS` in
 * `next/dist/lib/helpers/get-reserved-port.js` (Next.js 15.5.19) rather than
 * imported, because that file is an internal build artifact, not a public
 * entry point. `tests/web/dev-server-port.test.ts` asserts this copy matches
 * the installed Next.js list, so an upgrade cannot silently diverge.
 */
export const NEXT_RESERVED_PORTS: ReadonlySet<number> = new Set([
  1, 7, 9, 11, 13, 15, 17, 19, 20, 21, 22, 23, 25, 37, 42, 43, 53, 69, 77, 79,
  87, 95, 101, 102, 103, 104, 109, 110, 111, 113, 115, 117, 119, 123, 135, 137,
  139, 143, 161, 179, 389, 427, 465, 512, 513, 514, 515, 526, 530, 531, 532,
  540, 548, 554, 556, 563, 587, 601, 636, 989, 990, 993, 995, 1719, 1720, 1723,
  2049, 3659, 4045, 5060, 5061, 6000, 6566, 6665, 6666, 6667, 6668, 6669, 6697,
  10080,
]);

interface ResolveDevServerOptions {
  /** Explicit override, normally `process.env["PLAYWRIGHT_PORT"]`. */
  override?: string | undefined;
  /** Repository root the Playwright config lives in. */
  rootDir: string;
  /** Injected for tests; defaults to checking whether `<rootDir>/.git` is a file. */
  isLinkedWorktree?: (rootDir: string) => boolean;
}

/**
 * A linked worktree (`git worktree add`) has a `.git` *file* pointing at the
 * shared git dir; the primary checkout has a `.git` directory.
 */
function defaultIsLinkedWorktree(rootDir: string): boolean {
  try {
    return statSync(path.join(rootDir, ".git")).isFile();
  } catch {
    return false;
  }
}

/**
 * Map a path hash to a worktree port, stepping forward (wrapping within the
 * worktree range) past any port `next dev` rejects as reserved, e.g. 3659
 * (apple-sasl). Deterministic, so a worktree always gets the same port.
 */
export function worktreePortFromHash(hash: number): number {
  for (let step = 0; step < WORKTREE_PORT_SPAN; step += 1) {
    const port = WORKTREE_PORT_BASE + ((hash + step) % WORKTREE_PORT_SPAN);
    if (!NEXT_RESERVED_PORTS.has(port)) return port;
  }
  throw new Error("Every worktree dev-server port is reserved by Next.js");
}

function worktreePort(rootDir: string): number {
  const digest = createHash("sha256").update(path.resolve(rootDir)).digest();
  return worktreePortFromHash(digest.readUInt32BE(0));
}

interface DevServerTarget {
  port: number;
  /**
   * Whether Playwright may reuse a server already listening on `port`. False
   * for hash-derived worktree ports: two worktrees can hash to the same port,
   * and reusing would silently test the other worktree's branch, so a
   * collision must fail loudly ("port already used") instead.
   */
  reuseExistingServer: boolean;
}

/**
 * Pick the port Playwright's dev server listens on, and whether an existing
 * server on that port may be reused.
 *
 * Every checkout used to share port 3000, and `reuseExistingServer` meant a
 * Playwright run in one worktree silently tested another worktree's dev server
 * (issue #202). Resolution order:
 *
 * 1. `PLAYWRIGHT_PORT`, when set, always wins; reuse stays on because the
 *    caller chose the port deliberately.
 * 2. A linked worktree gets a stable port derived from its absolute path
 *    (skipping ports Next.js reserves), so concurrent runs in different
 *    worktrees use different servers. Reuse is
 *    off so a rare hash collision fails instead of crossing worktrees.
 * 3. The primary checkout keeps 3000 with reuse, so CI and an already-running
 *    `bun dev` behave exactly as before.
 */
export function resolveDevServer({
  override,
  rootDir,
  isLinkedWorktree = defaultIsLinkedWorktree,
}: ResolveDevServerOptions): DevServerTarget {
  const trimmed = override?.trim();
  if (trimmed) {
    const port = Number(trimmed);
    if (!Number.isInteger(port) || port < 1 || port > 65_535) {
      throw new Error(
        `PLAYWRIGHT_PORT must be an integer between 1 and 65535, got "${override}"`,
      );
    }
    if (NEXT_RESERVED_PORTS.has(port)) {
      throw new Error(
        `PLAYWRIGHT_PORT ${port} is reserved by Next.js, so \`next dev\` would refuse it ` +
          "(https://nextjs.org/docs/messages/reserved-port); pick another port",
      );
    }
    return { port, reuseExistingServer: true };
  }
  return isLinkedWorktree(rootDir)
    ? { port: worktreePort(rootDir), reuseExistingServer: false }
    : { port: DEFAULT_DEV_SERVER_PORT, reuseExistingServer: true };
}
