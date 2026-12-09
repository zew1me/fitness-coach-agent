import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";

// Internal Next.js module (no public export): imported only here, as the
// source of truth the mirrored NEXT_RESERVED_PORTS copy is checked against.
import { KNOWN_RESERVED_PORTS } from "next/dist/lib/helpers/get-reserved-port";
import { afterEach, describe, expect, it } from "vitest";

import {
  DEFAULT_DEV_SERVER_PORT,
  NEXT_RESERVED_PORTS,
  resolveDevServer,
  worktreePortFromHash,
} from "../ui/helpers/dev-server-port";

const linked = (): boolean => true;
const primary = (): boolean => false;

function resolveDevServerPort(
  options: Parameters<typeof resolveDevServer>[0],
): number {
  return resolveDevServer(options).port;
}

describe("resolveDevServer", () => {
  it("keeps 3000 for the primary checkout", () => {
    expect(
      resolveDevServerPort({ rootDir: "/repo", isLinkedWorktree: primary }),
    ).toBe(DEFAULT_DEV_SERVER_PORT);
  });

  it("gives a linked worktree a stable port off 3000", () => {
    const first = resolveDevServerPort({
      rootDir: "/repo/.worktrees/a",
      isLinkedWorktree: linked,
    });
    const again = resolveDevServerPort({
      rootDir: "/repo/.worktrees/a",
      isLinkedWorktree: linked,
    });
    expect(first).toBe(again);
    expect(first).toBeGreaterThanOrEqual(3100);
    expect(first).toBeLessThan(4000);
  });

  it("gives different worktrees different ports", () => {
    const ports = new Set(
      ["a", "b", "c", "d"].map((name) =>
        resolveDevServerPort({
          rootDir: `/repo/.worktrees/${name}`,
          isLinkedWorktree: linked,
        }),
      ),
    );
    expect(ports.size).toBe(4);
  });

  it("lets PLAYWRIGHT_PORT override both defaults", () => {
    expect(
      resolveDevServerPort({
        override: " 4321 ",
        rootDir: "/repo/.worktrees/a",
        isLinkedWorktree: linked,
      }),
    ).toBe(4321);
    expect(
      resolveDevServerPort({
        override: "4321",
        rootDir: "/repo",
        isLinkedWorktree: primary,
      }),
    ).toBe(4321);
  });

  it("never reuses an existing server on a hash-derived worktree port", () => {
    // Two worktrees can hash to the same port; reusing would silently test the
    // other worktree's branch, so Playwright must fail on an occupied port.
    expect(
      resolveDevServer({
        rootDir: "/repo/.worktrees/a",
        isLinkedWorktree: linked,
      }).reuseExistingServer,
    ).toBe(false);
  });

  it("keeps reuse for the primary checkout and an explicit PLAYWRIGHT_PORT", () => {
    expect(
      resolveDevServer({ rootDir: "/repo", isLinkedWorktree: primary })
        .reuseExistingServer,
    ).toBe(true);
    expect(
      resolveDevServer({
        override: "4321",
        rootDir: "/repo/.worktrees/a",
        isLinkedWorktree: linked,
      }).reuseExistingServer,
    ).toBe(true);
  });

  it("ignores an empty PLAYWRIGHT_PORT", () => {
    expect(
      resolveDevServerPort({
        override: "",
        rootDir: "/repo",
        isLinkedWorktree: primary,
      }),
    ).toBe(DEFAULT_DEV_SERVER_PORT);
  });

  it.each(["abc", "0", "70000", "30.5"])(
    "rejects an invalid PLAYWRIGHT_PORT (%s)",
    (override) => {
      expect(() =>
        resolveDevServerPort({ override, rootDir: "/repo" }),
      ).toThrow(/PLAYWRIGHT_PORT/);
    },
  );
});

describe("Next.js reserved ports", () => {
  it("mirrors the installed Next.js reserved-port list exactly", () => {
    // Fails after a Next.js upgrade that changes the list: update
    // NEXT_RESERVED_PORTS (and its version comment) to match.
    const installed = Object.keys(KNOWN_RESERVED_PORTS)
      .map(Number)
      .sort((a, b) => a - b);
    expect([...NEXT_RESERVED_PORTS].sort((a, b) => a - b)).toEqual(installed);
  });

  it("moves a hash landing on a reserved port (3659, apple-sasl) to the next free one", () => {
    // 3100 + 559 = 3659, the port a worktree named fitness-coach-agent-215 hit.
    expect(NEXT_RESERVED_PORTS.has(3659)).toBe(true);
    expect(worktreePortFromHash(559)).toBe(3660);
    expect(worktreePortFromHash(559 + 900 * 7)).toBe(3660);
  });

  it("leaves non-reserved ports untouched", () => {
    expect(worktreePortFromHash(0)).toBe(3100);
    expect(worktreePortFromHash(558)).toBe(3658);
    expect(worktreePortFromHash(899)).toBe(3999);
    expect(worktreePortFromHash(900)).toBe(3100);
  });

  it("never yields a reserved port for any hash in the range", () => {
    for (let hash = 0; hash < 900; hash += 1) {
      const port = worktreePortFromHash(hash);
      expect(NEXT_RESERVED_PORTS.has(port)).toBe(false);
      expect(worktreePortFromHash(hash)).toBe(port);
    }
  });

  it("rejects a reserved PLAYWRIGHT_PORT with a clear message", () => {
    expect(() =>
      resolveDevServer({ override: "3659", rootDir: "/repo" }),
    ).toThrow(/PLAYWRIGHT_PORT 3659 is reserved by Next\.js/);
  });
});

describe("resolveDevServer linked-worktree detection", () => {
  let dir: string | undefined;

  afterEach(() => {
    if (dir) rmSync(dir, { recursive: true, force: true });
    dir = undefined;
  });

  it("treats a .git file as a linked worktree", () => {
    dir = mkdtempSync(path.join(tmpdir(), "pw-port-"));
    writeFileSync(path.join(dir, ".git"), "gitdir: /repo/.git/worktrees/x\n");
    expect(resolveDevServerPort({ rootDir: dir })).not.toBe(
      DEFAULT_DEV_SERVER_PORT,
    );
  });

  it("treats a .git directory as the primary checkout", () => {
    dir = mkdtempSync(path.join(tmpdir(), "pw-port-"));
    mkdirSync(path.join(dir, ".git"));
    expect(resolveDevServerPort({ rootDir: dir })).toBe(
      DEFAULT_DEV_SERVER_PORT,
    );
  });

  it("falls back to 3000 when there is no .git at all", () => {
    dir = mkdtempSync(path.join(tmpdir(), "pw-port-"));
    expect(resolveDevServerPort({ rootDir: dir })).toBe(
      DEFAULT_DEV_SERVER_PORT,
    );
  });
});
