import {
  mkdir,
  mkdtemp,
  readdir,
  readFile,
  rm,
  symlink,
  unlink,
  writeFile,
} from "node:fs/promises";
import os, { tmpdir } from "node:os";
import path from "node:path";

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

// Lets one test make the final install `rename` fail, as a full disk or a permissions
// change could, while every other rename behaves normally.
const failures = vi.hoisted(() => ({ renameInto: null as string | null }));
vi.mock("node:fs/promises", async (importOriginal) => {
  const actual = await importOriginal<typeof import("node:fs/promises")>();
  return {
    ...actual,
    rename: async (from: string, to: string): Promise<void> => {
      if (to === failures.renameInto && from.includes(".pull-")) {
        throw new Error("disk full");
      }
      return actual.rename(from, to);
    },
  };
});

import { scrubPrivateFixtureCredentials } from "../../evals/harness/env";
import { runCli, type CliDeps } from "../../evals/private/commands";
import {
  loadPrivateEnv,
  parsePrivateEnv,
  resolveCredentials,
} from "../../evals/private/credentials";
import { describeStoreError } from "../../evals/private/s3";
import {
  assertSafePath,
  normalizePrefix,
  parseManifest,
  pullStore,
  readManifest,
  pushStore,
  promoteStore,
  PrivateStoreError,
  sha256Hex,
  type ObjectStore,
} from "../../evals/private/store";

const encode = (text: string): Uint8Array => new TextEncoder().encode(text);

/** A copy of `env` without the named keys. */
function without<T extends Record<string, string | undefined>>(
  env: T,
  ...keys: string[]
): Record<string, string | undefined> {
  return Object.fromEntries(
    Object.entries(env).filter(([key]) => !keys.includes(key)),
  );
}

/** An in-memory bucket that records writes and can be made to misbehave. */
class MemoryStore implements ObjectStore {
  readonly objects = new Map<string, Uint8Array>();
  readonly puts: string[] = [];
  readonly deletes: string[] = [];
  failGetFor: string | null = null;

  get(key: string): Promise<Uint8Array | null> {
    if (this.failGetFor !== null && key.endsWith(this.failGetFor)) {
      return Promise.reject(new Error("network down"));
    }
    return Promise.resolve(this.objects.get(key) ?? null);
  }
  put(key: string, data: Uint8Array): Promise<void> {
    this.puts.push(key);
    this.objects.set(key, data);
    return Promise.resolve();
  }
  delete(key: string): Promise<void> {
    this.deletes.push(key);
    this.objects.delete(key);
    return Promise.resolve();
  }
}

let root: string;
beforeEach(async () => {
  root = await mkdtemp(path.join(tmpdir(), "eval-private-"));
});
afterEach(async () => {
  failures.renameInto = null;
  await rm(root, { force: true, recursive: true });
  await rm(`${root}-pulled`, { force: true, recursive: true });
});

async function seed(
  dir: string,
  files: Record<string, string>,
): Promise<string> {
  for (const [name, text] of Object.entries(files)) {
    await mkdir(path.dirname(path.join(dir, name)), { recursive: true });
    await writeFile(path.join(dir, name), text);
  }
  return dir;
}

async function pushed(
  files: Record<string, string>,
): Promise<{ store: MemoryStore; source: string }> {
  const store = new MemoryStore();
  const source = await seed(path.join(root, "src"), files);
  await pushStore({ prefix: "v1/", sourceDir: source, store });
  return { source, store };
}

describe("paths and prefixes", () => {
  it("normalizes a prefix and refuses an empty or escaping one", () => {
    expect(normalizePrefix("v1")).toBe("v1/");
    expect(normalizePrefix("/a/b/")).toBe("a/b/");
    expect(() => normalizePrefix(undefined)).toThrow(/EVAL_PRIVATE_PREFIX/);
    expect(() => normalizePrefix("  ")).toThrow(/not set/);
    expect(() => normalizePrefix("a/../b")).toThrow(/\.\./);
  });

  it.each([
    "/etc/passwd",
    "../escape.fit",
    "a/../../b",
    "a//b",
    "./a",
    "a\\b",
    "manifest.json",
    ".manifest.json",
  ])("rejects the store path %s", (file) => {
    expect(() => assertSafePath(file)).toThrow(PrivateStoreError);
  });

  it("accepts nested relative paths", () => {
    expect(() => assertSafePath("wellness/2026/hrv.csv")).not.toThrow();
  });

  it("rejects a manifest that lists an unsafe or duplicate path", () => {
    const entry = (file: string): object => ({
      path: file,
      sha256: "a".repeat(64),
      size: 1,
    });
    const manifest = (files: object[]): Uint8Array =>
      encode(JSON.stringify({ files, generated_at: "now", version: 1 }));
    expect(() => parseManifest(manifest([entry("../x")]))).toThrow(/unsafe/);
    expect(() =>
      parseManifest(manifest([entry("a.fit"), entry("a.fit")])),
    ).toThrow(/twice/);
    expect(() => parseManifest(encode("nope"))).toThrow(/not valid JSON/);
    expect(() => parseManifest(encode('{"version":2}'))).toThrow(/malformed/);
  });
});

describe("push and pull", () => {
  it("round-trips nested files and leaves the local marker", async () => {
    const { store } = await pushed({
      "a.fit": "AAA",
      "wellness/2026/hrv.csv": "date,hrv\n1,50\n",
    });
    const dest = path.join(root, "dest");

    const result = await pullStore({ destDir: dest, prefix: "v1/", store });

    expect(result.files).toBe(2);
    expect(await readFile(path.join(dest, "a.fit"), "utf8")).toBe("AAA");
    expect(
      await readFile(path.join(dest, "wellness/2026/hrv.csv"), "utf8"),
    ).toBe("date,hrv\n1,50\n");
    expect(await readdir(dest)).toContain(".manifest.json");
    expect(
      (await readdir(root)).filter((name) => name.includes(".pull-")),
    ).toEqual([]);
  });

  it("uploads the manifest last, so an interrupted push is invisible", async () => {
    const { store } = await pushed({ "a.fit": "A", "b.fit": "B" });
    expect(store.puts.at(-1)).toBe("v1/manifest.json");
    expect(store.puts.slice(0, -1).sort()).toEqual(["v1/a.fit", "v1/b.fit"]);
  });

  it("marks the source directory as a managed copy after a push", async () => {
    const { source } = await pushed({ "a.fit": "A" });
    expect(await readdir(source)).toContain(".manifest.json");
  });

  it("skips macOS junk and the local marker, and refuses symlinks", async () => {
    const store = new MemoryStore();
    const source = await seed(path.join(root, "src"), {
      ".DS_Store": "junk",
      ".manifest.json": "old marker",
      "a.fit": "A",
      "sub/.DS_Store": "junk",
    });
    await pushStore({ prefix: "v1/", sourceDir: source, store });
    expect([...store.objects.keys()].sort()).toEqual([
      "v1/a.fit",
      "v1/manifest.json",
    ]);

    await symlink("/etc/hosts", path.join(source, "link.fit"));
    await expect(
      pushStore({ prefix: "v1/", sourceDir: source, store }),
    ).rejects.toThrow(/symlink/);
  });

  it("refuses to push nothing, which would wipe the store", async () => {
    const empty = path.join(root, "empty");
    await mkdir(empty);
    await expect(
      pushStore({ prefix: "v1/", sourceDir: empty, store: new MemoryStore() }),
    ).rejects.toThrow(/zero files/);
  });

  it("removes objects that the previous manifest listed and the new push dropped", async () => {
    const { source, store } = await pushed({ "a.fit": "A", "old.fit": "O" });
    await rm(path.join(source, "old.fit"));

    const result = await pushStore({ prefix: "v1/", sourceDir: source, store });

    expect(result.deleted).toBe(1);
    expect(store.objects.has("v1/old.fit")).toBe(false);
    expect(store.objects.has("v1/a.fit")).toBe(true);
  });

  describe("stale objects whose deletion fails", () => {
    const manifestOf = (store: MemoryStore): { pending_delete?: string[] } =>
      JSON.parse(
        new TextDecoder().decode(store.objects.get("v1/manifest.json")),
      ) as { pending_delete?: string[] };

    it("keeps them recorded in the manifest so the next push retries them", async () => {
      const { source, store } = await pushed({ "a.fit": "A", "old.fit": "O" });
      await rm(path.join(source, "old.fit"));
      const realDelete = store.delete.bind(store);
      store.delete = (): Promise<void> => Promise.reject(new Error("r2 down"));

      // The new manifest is already committed, so the push says what is left over.
      await expect(
        pushStore({ prefix: "v1/", sourceDir: source, store }),
      ).rejects.toThrow(/could not delete 1 stale object.*r2 down/s);
      expect(store.objects.has("v1/old.fit")).toBe(true);
      expect(manifestOf(store).pending_delete).toEqual(["old.fit"]);

      store.delete = realDelete;
      const retry = await pushStore({
        prefix: "v1/",
        sourceDir: source,
        store,
      });

      expect(retry.deleted).toBe(1);
      expect(store.objects.has("v1/old.fit")).toBe(false);
      expect(manifestOf(store).pending_delete).toBeUndefined();
    });

    it("does not delete a pending object that has been added back", async () => {
      const { source, store } = await pushed({ "a.fit": "A", "old.fit": "O" });
      const realDelete = store.delete.bind(store);
      await rm(path.join(source, "old.fit"));
      store.delete = (): Promise<void> => Promise.reject(new Error("r2 down"));
      await expect(
        pushStore({ prefix: "v1/", sourceDir: source, store }),
      ).rejects.toThrow(/could not delete/);

      store.delete = realDelete;
      await writeFile(path.join(source, "old.fit"), "O2");
      await pushStore({ prefix: "v1/", sourceDir: source, store });

      expect(new TextDecoder().decode(store.objects.get("v1/old.fit"))).toBe(
        "O2",
      );
      expect(manifestOf(store).pending_delete).toBeUndefined();
    });

    it("refuses a manifest whose pending list could point outside the prefix", async () => {
      const { store } = await pushed({ "a.fit": "A" });
      const manifest = JSON.parse(
        new TextDecoder().decode(store.objects.get("v1/manifest.json")),
      ) as Record<string, unknown>;
      manifest["pending_delete"] = ["../other/secret.fit"];
      store.objects.set(
        "v1/manifest.json",
        new TextEncoder().encode(JSON.stringify(manifest)),
      );

      await expect(readManifest(store, "v1/")).rejects.toThrow(/\.\./);
    });
  });

  it("fails when there is no manifest, with no directory left behind", async () => {
    const dest = path.join(root, "dest");
    await expect(
      pullStore({ destDir: dest, prefix: "v1/", store: new MemoryStore() }),
    ).rejects.toThrow(/nothing has been pushed/);
    expect(await readdir(root)).toEqual([]);
  });

  it("fails on a checksum mismatch and keeps the previous copy", async () => {
    const { store } = await pushed({ "a.fit": "AAA" });
    const dest = path.join(root, "dest");
    await pullStore({ destDir: dest, prefix: "v1/", store });
    store.objects.set("v1/a.fit", encode("BBB"));

    await expect(
      pullStore({ destDir: dest, prefix: "v1/", store }),
    ).rejects.toThrow(/checksum/);

    expect(await readFile(path.join(dest, "a.fit"), "utf8")).toBe("AAA");
    expect(
      (await readdir(root)).filter((name) => name.includes(".pull-")),
    ).toEqual([]);
  });

  it("fails on a size mismatch", async () => {
    const { store } = await pushed({ "a.fit": "AAA" });
    store.objects.set("v1/a.fit", encode("AAAA"));
    await expect(
      pullStore({
        destDir: path.join(root, "dest"),
        prefix: "v1/",
        store,
      }),
    ).rejects.toThrow(/expected 3 bytes/);
  });

  it("leaves neither a directory nor a marker when a file is missing", async () => {
    const { store } = await pushed({ "a.fit": "A", "b.fit": "B" });
    store.objects.delete("v1/b.fit");
    const dest = path.join(root, "dest");

    await expect(
      pullStore({ destDir: dest, prefix: "v1/", store }),
    ).rejects.toThrow(/missing from the store/);

    expect(
      (await readdir(root)).filter((name) => name.startsWith("dest")),
    ).toEqual([]);
  });

  it("waits for in-flight downloads before cleaning up, so nothing recreates staging", async () => {
    const { store } = await pushed({ "a.fit": "A", "b.fit": "B" });
    const dest = path.join(root, "dest");
    // b fails at once while a is still downloading; a must not be able to write into a
    // staging directory that cleanup has already removed.
    const slow: ObjectStore = {
      delete: (key) => store.delete(key),
      get: async (key) => {
        if (key.endsWith("b.fit")) throw new Error("b failed");
        if (key.endsWith("a.fit")) await new Promise((r) => setTimeout(r, 80));
        return store.get(key);
      },
      put: (key, data) => store.put(key, data),
    };

    await expect(
      pullStore({ destDir: dest, prefix: "v1/", store: slow }),
    ).rejects.toThrow(/b failed/);
    await new Promise((resolve) => setTimeout(resolve, 200));

    expect(
      (await readdir(root)).filter((name) => name.startsWith("dest")),
    ).toEqual([]);
  });

  it("restores the previous copy when installing the new one fails", async () => {
    const { store } = await pushed({ "a.fit": "OLD" });
    const dest = path.join(root, "dest");
    await pullStore({ destDir: dest, prefix: "v1/", store });
    store.objects.clear();
    const { store: updated } = await pushed({ "a.fit": "NEW" });
    failures.renameInto = dest;

    await expect(
      pullStore({ destDir: dest, prefix: "v1/", store: updated }),
    ).rejects.toThrow(/disk full/);

    expect(await readFile(path.join(dest, "a.fit"), "utf8")).toBe("OLD");
    expect(
      (await readdir(root)).filter((name) => /\.(pull|bak)-/.test(name)),
    ).toEqual([]);
  });

  it("removes the backup after a successful install", async () => {
    const { store } = await pushed({ "a.fit": "A" });
    const dest = path.join(root, "dest");
    await pullStore({ destDir: dest, prefix: "v1/", store });
    await pullStore({ destDir: dest, prefix: "v1/", store });
    expect(
      (await readdir(root)).filter((name) => name.startsWith("dest.")),
    ).toEqual([]);
  });

  it("propagates a network failure instead of reporting success", async () => {
    const { store } = await pushed({ "a.fit": "A" });
    store.failGetFor = "a.fit";
    await expect(
      pullStore({ destDir: path.join(root, "dest"), prefix: "v1/", store }),
    ).rejects.toThrow(/network down/);
  });

  it("refuses to replace a directory it did not create, unless forced", async () => {
    const { store } = await pushed({ "a.fit": "A" });
    const dest = await seed(path.join(root, "dest"), {
      "mine.fit": "unpushed",
    });

    await expect(
      pullStore({ destDir: dest, prefix: "v1/", store }),
    ).rejects.toThrow(/not created by this tool/);
    expect(await readFile(path.join(dest, "mine.fit"), "utf8")).toBe(
      "unpushed",
    );

    await pullStore({ destDir: dest, force: true, prefix: "v1/", store });
    expect(await readdir(dest)).not.toContain("mine.fit");
  });

  it("never writes outside the destination, even for a tampered manifest", async () => {
    const store = new MemoryStore();
    store.objects.set(
      "v1/manifest.json",
      encode(
        JSON.stringify({
          files: [{ path: "../evil", sha256: sha256Hex(encode("x")), size: 1 }],
          generated_at: "now",
          version: 1,
        }),
      ),
    );
    store.objects.set("v1/../evil", encode("x"));
    await expect(
      pullStore({ destDir: path.join(root, "dest"), prefix: "v1/", store }),
    ).rejects.toThrow(/unsafe/);
    expect(await readdir(root)).toEqual([]);
  });
});

describe("promote", () => {
  it("copies the candidate track into stable and replaces stable's file set", async () => {
    const { store: candidate } = await pushed({
      "a.fit": "A2",
      "new.fit": "N",
    });
    const stable = new MemoryStore();
    stable.objects.set("v1/old.fit", encode("O"));
    stable.objects.set(
      "v1/manifest.json",
      encode(
        JSON.stringify({
          files: [{ path: "old.fit", sha256: sha256Hex(encode("O")), size: 1 }],
          generated_at: "then",
          version: 1,
        }),
      ),
    );

    const result = await promoteStore({
      from: candidate,
      prefix: "v1/",
      to: stable,
    });

    expect(result).toMatchObject({ deleted: 1, uploaded: 2 });
    expect([...stable.objects.keys()].sort()).toEqual([
      "v1/a.fit",
      "v1/manifest.json",
      "v1/new.fit",
    ]);
    expect(stable.puts.at(-1)).toBe("v1/manifest.json");
  });

  it("stops before touching stable's manifest when a source object is corrupt", async () => {
    const { store: candidate } = await pushed({ "a.fit": "A" });
    candidate.objects.set("v1/a.fit", encode("X"));
    const stable = new MemoryStore();

    await expect(
      promoteStore({ from: candidate, prefix: "v1/", to: stable }),
    ).rejects.toThrow(/checksum/);

    expect(stable.objects.has("v1/manifest.json")).toBe(false);
  });

  it("fails when the source has nothing to promote", async () => {
    await expect(
      promoteStore({
        from: new MemoryStore(),
        prefix: "v1/",
        to: new MemoryStore(),
      }),
    ).rejects.toThrow(/nothing to promote/);
  });
});

describe("storage errors", () => {
  it("names the S3 error code and hints at credentials for auth failures", () => {
    const error = Object.assign(new Error("an unexpected error has occurred"), {
      code: "SignatureDoesNotMatch",
    });
    const described = describeStoreError("read", error);
    expect(described).toBeInstanceOf(PrivateStoreError);
    expect(described.message).toMatch(/R2 read failed: SignatureDoesNotMatch/);
    expect(described.message).toMatch(/credentials are current/);
    expect(described.message).not.toMatch(/unexpected error/);
  });

  it("keeps a specific message and does not hint for other failures", () => {
    const described = describeStoreError("write", new Error("socket closed"));
    expect(described.message).toBe("R2 write failed (socket closed)");
  });
});

describe("credentials", () => {
  const env = {
    PRIVATE_FIXTURES_R2_ACCOUNT_ID: "acct",
    PRIVATE_FIXTURES_R2_STABLE_BUCKET: "coach-eval-fixtures-stable",
    PRIVATE_FIXTURES_R2_STABLE_READ_ACCESS_KEY_ID: "rid",
    PRIVATE_FIXTURES_R2_STABLE_READ_SECRET_ACCESS_KEY: "rsecret",
  };

  it("is null (a skip) when nothing is configured", () => {
    expect(resolveCredentials({}, "stable", "read")).toBeNull();
  });

  it("resolves a read pair, and does not let read-only keys write", () => {
    expect(resolveCredentials(env, "stable", "read")).toEqual({
      accessKeyId: "rid",
      accountId: "acct",
      bucket: "coach-eval-fixtures-stable",
      secretAccessKey: "rsecret",
    });
    expect(resolveCredentials(env, "stable", "write")).toBeNull();
  });

  it("lets reading fall back to write keys", () => {
    const writeOnly = {
      PRIVATE_FIXTURES_R2_ACCOUNT_ID: "acct",
      PRIVATE_FIXTURES_R2_CANDIDATE_BUCKET: "b",
      PRIVATE_FIXTURES_R2_CANDIDATE_WRITE_ACCESS_KEY_ID: "wid",
      PRIVATE_FIXTURES_R2_CANDIDATE_WRITE_SECRET_ACCESS_KEY: "wsecret",
    };
    expect(
      resolveCredentials(writeOnly, "candidate", "read")?.accessKeyId,
    ).toBe("wid");
  });

  it("treats half-configured credentials as an error, not an absence", () => {
    expect(() =>
      resolveCredentials(
        { PRIVATE_FIXTURES_R2_STABLE_READ_ACCESS_KEY_ID: "rid" },
        "stable",
        "read",
      ),
    ).toThrow(/incomplete credentials/);
    const noAccount = without(env, "PRIVATE_FIXTURES_R2_ACCOUNT_ID");
    expect(() => resolveCredentials(noAccount, "stable", "read")).toThrow(
      /PRIVATE_FIXTURES_R2_ACCOUNT_ID/,
    );
    const noBucket = without(env, "PRIVATE_FIXTURES_R2_STABLE_BUCKET");
    expect(() => resolveCredentials(noBucket, "stable", "read")).toThrow(
      /PRIVATE_FIXTURES_R2_STABLE_BUCKET/,
    );
  });

  it("treats a missing credentials file as absent but an unreadable one as an error", async () => {
    const shell = { EVAL_PRIVATE_PREFIX: "v1/" };
    expect(await loadPrivateEnv(path.join(root, "absent.env"), shell)).toEqual(
      shell,
    );
    // A directory where the file should be fails with EISDIR, not ENOENT.
    await expect(loadPrivateEnv(root, shell)).rejects.toThrow(/cannot read/);
  });

  it("reads only the allowlisted keys from an env file", () => {
    expect(
      parsePrivateEnv(
        [
          "PRIVATE_FIXTURES_R2_ACCOUNT_ID=acct",
          "EVAL_PRIVATE_PREFIX=v1/",
          "OPENAI_API_KEY=sk-nope",
          "SUPABASE_SERVICE_ROLE_KEY=nope",
          "EVAL_OTHER=nope",
        ].join("\n"),
      ),
    ).toEqual({
      EVAL_PRIVATE_PREFIX: "v1/",
      PRIVATE_FIXTURES_R2_ACCOUNT_ID: "acct",
    });
  });
});

describe("cli", () => {
  const SECRET = "super-secret-value";
  const credentialsEnv = {
    EVAL_PRIVATE_PREFIX: "v1/",
    PRIVATE_FIXTURES_ENV_FILE: "/nonexistent/.env",
    PRIVATE_FIXTURES_R2_ACCOUNT_ID: "acct",
    PRIVATE_FIXTURES_R2_CANDIDATE_BUCKET: "c",
    PRIVATE_FIXTURES_R2_CANDIDATE_WRITE_ACCESS_KEY_ID: "cid",
    PRIVATE_FIXTURES_R2_CANDIDATE_WRITE_SECRET_ACCESS_KEY: SECRET,
    PRIVATE_FIXTURES_R2_STABLE_BUCKET: "s",
    PRIVATE_FIXTURES_R2_STABLE_READ_ACCESS_KEY_ID: "sid",
    PRIVATE_FIXTURES_R2_STABLE_READ_SECRET_ACCESS_KEY: SECRET,
    PRIVATE_FIXTURES_R2_STABLE_WRITE_ACCESS_KEY_ID: "swid",
    PRIVATE_FIXTURES_R2_STABLE_WRITE_SECRET_ACCESS_KEY: SECRET,
  };

  function harness(
    env: Record<string, string | undefined>,
    buckets: Record<string, MemoryStore> = {},
  ): { deps: CliDeps; out: string[]; err: string[]; created: string[] } {
    const out: string[] = [];
    const err: string[] = [];
    const created: string[] = [];
    return {
      created,
      deps: {
        createStore: (credentials): ObjectStore => {
          created.push(credentials.bucket);
          buckets[credentials.bucket] ??= new MemoryStore();
          return buckets[credentials.bucket] as MemoryStore;
        },
        env: { PRIVATE_FIXTURES_ENV_FILE: "/nonexistent/.env", ...env },
        error: (line) => err.push(line),
        print: (line) => out.push(line),
        repoRoot: root,
      },
      err,
      out,
    };
  }

  it("skips with exit 0 and a clear message when no credentials exist", async () => {
    const { deps, out, created } = harness({});
    expect(await runCli(["pull"], deps)).toBe(0);
    expect(out.join("\n")).toMatch(/skipped: no credentials/);
    expect(created).toEqual([]);
  });

  it("fails with exit 1 when credentials exist but the pull cannot complete", async () => {
    const buckets = { s: new MemoryStore() };
    const { deps, err, out } = harness(credentialsEnv, buckets);
    // Credentials are present but the store is empty: loud failure, never a skip.
    expect(await runCli(["pull"], deps)).toBe(1);
    expect(err.join("\n")).toMatch(/nothing has been pushed/);
    expect(out.join("\n")).not.toMatch(/skipped/);

    buckets.s.failGetFor = "manifest.json";
    const second = harness(credentialsEnv, buckets);
    expect(await runCli(["pull"], second.deps)).toBe(1);
    expect(second.err.join("\n")).toMatch(/network down/);
  });

  it("fails, not skips, when the credentials file exists but cannot be read", async () => {
    const { deps, err, out } = harness({ PRIVATE_FIXTURES_ENV_FILE: root });
    expect(await runCli(["pull"], deps)).toBe(1);
    expect(err.join("\n")).toMatch(/cannot read/);
    expect(out.join("\n")).not.toMatch(/skipped/);
  });

  it("fails, not skips, when credentials are present but the prefix is not", async () => {
    const noPrefix = without(credentialsEnv, "EVAL_PRIVATE_PREFIX");
    const { deps, err } = harness(noPrefix);
    expect(await runCli(["pull"], deps)).toBe(1);
    expect(err.join("\n")).toMatch(/EVAL_PRIVATE_PREFIX/);
  });

  it("pushes to both tracks, promotes, and pulls back with read credentials", async () => {
    await seed(path.join(root, ".evals-private"), { "a.fit": "AAA" });
    const buckets: Record<string, MemoryStore> = {};

    const both = harness(credentialsEnv, buckets);
    expect(await runCli(["push", "--track", "both"], both.deps)).toBe(0);
    expect(buckets["s"]?.objects.has("v1/manifest.json")).toBe(true);
    expect(buckets["c"]?.objects.has("v1/manifest.json")).toBe(true);

    buckets["s"]?.objects.clear();
    const promote = harness(credentialsEnv, buckets);
    expect(await runCli(["promote"], promote.deps)).toBe(0);
    expect(buckets["s"]?.objects.has("v1/a.fit")).toBe(true);

    // A sibling of the fake repo root: --dir may not sit inside the repository.
    const dest = `${root}-pulled`;
    const pull = harness(credentialsEnv, buckets);
    expect(await runCli(["pull", "--dir", dest], pull.deps)).toBe(0);
    expect(await readFile(path.join(dest, "a.fit"), "utf8")).toBe("AAA");

    const listing = harness(credentialsEnv, buckets);
    expect(await runCli(["list"], listing.deps)).toBe(0);
    expect(listing.out.join("\n")).toMatch(/a\.fit/);

    // Credentials must never reach any output.
    const everything = [both, promote, pull, listing].flatMap((h) => [
      ...h.out,
      ...h.err,
    ]);
    expect(everything.join("\n")).not.toContain(SECRET);
  });

  it("will not push with read-only credentials", async () => {
    await seed(path.join(root, ".evals-private"), { "a.fit": "A" });
    const readOnly = without(
      credentialsEnv,
      "PRIVATE_FIXTURES_R2_STABLE_WRITE_ACCESS_KEY_ID",
      "PRIVATE_FIXTURES_R2_STABLE_WRITE_SECRET_ACCESS_KEY",
    );
    const { deps, err } = harness(readOnly);
    expect(await runCli(["push", "--track", "stable"], deps)).toBe(1);
    expect(err.join("\n")).toMatch(/no write credentials/);
  });

  it("refuses a --dir that pull could destroy", async () => {
    for (const dir of [
      "/",
      os.homedir(),
      root,
      path.join(root, ".git"),
      path.join(root, "src"),
      "..",
      os.tmpdir(),
    ]) {
      const { deps, err, created } = harness(credentialsEnv);
      // Run from a real repo-like root so a relative dir resolves against it.
      expect(await runCli(["pull", "--force", "--dir", dir], deps)).toBe(2);
      expect(err.join("\n")).toMatch(/--dir must be/);
      expect(created).toEqual([]);
    }
  });

  it("refuses a --dir that reaches the repository through a symlink", async () => {
    await mkdir(path.join(root, "src"));
    const link = path.join(os.tmpdir(), `eval-link-${path.basename(root)}`);
    await symlink(root, link);
    try {
      for (const dir of [
        link,
        path.join(link, "src"),
        path.join(link, "new"),
      ]) {
        const { deps, err, created } = harness(credentialsEnv);
        expect(await runCli(["pull", "--force", "--dir", dir], deps)).toBe(2);
        expect(err.join("\n")).toMatch(/--dir must be/);
        expect(created).toEqual([]);
      }
      expect(await readdir(path.join(root, "src"))).toEqual([]);
    } finally {
      await unlink(link);
    }
  });

  it("allows the default directory and folders under the temp directory", async () => {
    const buckets = { s: new MemoryStore() };
    await seed(path.join(root, ".evals-private-src"), { "a.fit": "A" });
    await pushStore({
      prefix: "v1/",
      sourceDir: path.join(root, ".evals-private-src"),
      store: buckets.s,
    });
    for (const args of [
      [],
      ["--dir", path.join(os.tmpdir(), `ok-${path.basename(root)}`)],
    ]) {
      const { deps } = harness(credentialsEnv, buckets);
      expect(await runCli(["pull", ...args], deps)).toBe(0);
    }
    await rm(path.join(os.tmpdir(), `ok-${path.basename(root)}`), {
      force: true,
      recursive: true,
    });
  });

  it("returns 2 for usage errors", async () => {
    expect(await runCli([], harness({}).deps)).toBe(2);
    expect(await runCli(["bogus"], harness({}).deps)).toBe(2);
    expect(await runCli(["push"], harness(credentialsEnv).deps)).toBe(2);
    expect(
      await runCli(["pull", "--track", "prod"], harness(credentialsEnv).deps),
    ).toBe(2);
    expect(await runCli(["--help"], harness({}).deps)).toBe(0);
  });

  it("reads credentials from the env file, with the shell taking precedence", async () => {
    const file = path.join(root, ".env.evals-private");
    await writeFile(
      file,
      [
        "EVAL_PRIVATE_PREFIX=from-file/",
        "PRIVATE_FIXTURES_R2_ACCOUNT_ID=acct",
        "PRIVATE_FIXTURES_R2_STABLE_BUCKET=s",
        "PRIVATE_FIXTURES_R2_STABLE_READ_ACCESS_KEY_ID=sid",
        "PRIVATE_FIXTURES_R2_STABLE_READ_SECRET_ACCESS_KEY=x",
      ].join("\n"),
    );
    const buckets = { s: new MemoryStore() };
    const { deps, err } = harness(
      { EVAL_PRIVATE_PREFIX: "from-shell/", PRIVATE_FIXTURES_ENV_FILE: file },
      buckets,
    );
    await runCli(["pull"], deps);
    // The store is empty, so the failure message names the prefix that was used.
    expect(err.join("\n")).toContain("from-shell/");
  });
});

describe("eval runner isolation", () => {
  it("removes PRIVATE_FIXTURES_* from the process environment and nothing else", () => {
    const env: Record<string, string | undefined> = {
      EVAL_PRIVATE_PREFIX: "v1/",
      OPENAI_API_KEY: "sk-keep",
      PRIVATE_FIXTURES_R2_ACCOUNT_ID: "acct",
      PRIVATE_FIXTURES_R2_STABLE_READ_SECRET_ACCESS_KEY: "secret",
    };

    const removed = scrubPrivateFixtureCredentials(env);

    expect(removed.sort()).toEqual([
      "PRIVATE_FIXTURES_R2_ACCOUNT_ID",
      "PRIVATE_FIXTURES_R2_STABLE_READ_SECRET_ACCESS_KEY",
    ]);
    expect(env).toEqual({
      EVAL_PRIVATE_PREFIX: "v1/",
      OPENAI_API_KEY: "sk-keep",
    });
  });
});
