/**
 * The private eval fixture store (#612): real athlete data that must stay out of the
 * public repo lives in R2, and is pulled into the gitignored `.evals-private/` directory.
 *
 * Everything here is pure logic over an injected `ObjectStore`, so it is tested without a
 * network. The Bun/R2 adapter is in `s3.ts`.
 *
 * The remote layout is `<prefix><path>` for each file plus `<prefix>manifest.json`, which
 * is uploaded after them. A reader trusts the manifest and never lists the bucket, so a
 * push that dies before the manifest is written does not change what a pull installs.
 *
 * Known limit, kept on purpose: objects are keyed by path and overwritten in place, so a
 * push that fails after overwriting some files leaves the old manifest describing the old
 * bytes. A pull then fails its checksum check (loudly, installing nothing) until `push`
 * is run again. Immutable per-generation keys would remove that window at the price of a
 * new layout, garbage collection and changes to pull, promote and the tests; for a
 * single-maintainer store whose failure is loud and fixed by re-running push, that is not
 * worth it yet.
 */
import { createHash, randomBytes } from "node:crypto";
import {
  mkdir,
  readdir,
  readFile,
  rename,
  rm,
  stat,
  writeFile,
} from "node:fs/promises";
import path from "node:path";

import { z } from "zod";

export class PrivateStoreError extends Error {}

/** Remote manifest object name, relative to the prefix. */
export const MANIFEST_NAME = "manifest.json";
/** Marks `.evals-private/` as a copy made by this tool; the eval harness gates on it. */
export const LOCAL_MANIFEST_NAME = ".manifest.json";

const CONCURRENCY = 6;
const MACOS_JUNK = ".DS_Store";

export type ObjectStore = {
  /** The object's bytes, or null when it does not exist. Other failures throw. */
  get(key: string): Promise<Uint8Array | null>;
  put(key: string, data: Uint8Array): Promise<void>;
  delete(key: string): Promise<void>;
};

const manifestSchema = z.object({
  version: z.literal(1),
  generated_at: z.string().min(1),
  files: z.array(
    z.object({
      path: z.string().min(1),
      size: z.number().int().min(0),
      sha256: z.string().regex(/^[0-9a-f]{64}$/),
    }),
  ),
  /** Objects a push dropped but could not delete yet; the next push retries them. */
  pending_delete: z.array(z.string().min(1)).optional(),
});
export type Manifest = z.infer<typeof manifestSchema>;
type ManifestEntry = Manifest["files"][number];

type SourceFile = ManifestEntry & { read(): Promise<Uint8Array> };

export function sha256Hex(data: Uint8Array): string {
  return createHash("sha256").update(data).digest("hex");
}

/** Turns a configured prefix into `dir/` form, refusing anything that could escape it. */
export function normalizePrefix(raw: string | undefined): string {
  const trimmed = (raw ?? "").trim().replace(/^\/+/, "");
  if (trimmed === "") {
    throw new PrivateStoreError(
      "EVAL_PRIVATE_PREFIX is not set; it names the folder inside the bucket (for example `v1/`).",
    );
  }
  if (trimmed.split("/").some((segment) => segment === "..")) {
    throw new PrivateStoreError(
      `EVAL_PRIVATE_PREFIX must not contain "..": ${JSON.stringify(raw)}`,
    );
  }
  return trimmed.endsWith("/") ? trimmed : `${trimmed}/`;
}

/** Rejects paths that could write outside the target directory or collide with metadata. */
export function assertSafePath(file: string): void {
  const segments = file.split("/");
  if (
    file.startsWith("/") ||
    file.includes("\\") ||
    file.includes("\0") ||
    segments.some(
      (segment) => segment === "" || segment === "." || segment === "..",
    )
  ) {
    throw new PrivateStoreError(
      `unsafe file path in the store: ${JSON.stringify(file)}`,
    );
  }
  if (file === MANIFEST_NAME || file === LOCAL_MANIFEST_NAME) {
    throw new PrivateStoreError(
      `${JSON.stringify(file)} is reserved for the store's own metadata`,
    );
  }
}

export function parseManifest(raw: Uint8Array): Manifest {
  let json: unknown;
  try {
    json = JSON.parse(new TextDecoder().decode(raw));
  } catch {
    throw new PrivateStoreError(`${MANIFEST_NAME} is not valid JSON`);
  }
  const parsed = manifestSchema.safeParse(json);
  if (!parsed.success) {
    throw new PrivateStoreError(
      `${MANIFEST_NAME} is malformed: ${parsed.error.issues.map((issue) => `${issue.path.join(".") || "(root)"}: ${issue.message}`).join("; ")}`,
    );
  }
  const seen = new Set<string>();
  for (const entry of parsed.data.files) {
    assertSafePath(entry.path);
    if (seen.has(entry.path)) {
      throw new PrivateStoreError(`${MANIFEST_NAME} lists ${entry.path} twice`);
    }
    seen.add(entry.path);
  }
  // These are deleted as `prefix + path`, so they must not be able to leave the prefix.
  for (const pending of parsed.data.pending_delete ?? [])
    assertSafePath(pending);
  return parsed.data;
}

function verifyEntry(entry: ManifestEntry, data: Uint8Array): void {
  if (data.byteLength !== entry.size) {
    throw new PrivateStoreError(
      `${entry.path}: expected ${entry.size} bytes, got ${data.byteLength}`,
    );
  }
  if (sha256Hex(data) !== entry.sha256) {
    throw new PrivateStoreError(
      `${entry.path}: checksum does not match the manifest`,
    );
  }
}

/**
 * Runs `fn` over `items` with at most `limit` in flight. After the first failure no new
 * item is started, and the failure is rethrown only once every in-flight call has
 * settled, so callers can clean up without a straggler recreating what they removed.
 */
async function mapPool<T, R>(
  items: T[],
  limit: number,
  fn: (item: T) => Promise<R>,
): Promise<R[]> {
  const results = new Array<R>(items.length);
  let next = 0;
  const errors: unknown[] = [];
  async function worker(): Promise<void> {
    while (errors.length === 0 && next < items.length) {
      const index = next++;
      try {
        // Workers share one cursor, so each item is handled exactly once; the await keeps
        // the number of in-flight requests at `limit`.
        // react-doctor-disable-next-line react-doctor/async-await-in-loop
        results[index] = await fn(items[index] as T);
      } catch (error) {
        errors.push(error);
      }
    }
  }
  await Promise.all(
    Array.from({ length: Math.min(limit, items.length) }, worker),
  );
  if (errors.length > 0) throw errors[0];
  return results;
}

async function exists(file: string): Promise<boolean> {
  try {
    await stat(file);
    return true;
  } catch {
    return false;
  }
}

export async function readManifest(
  store: ObjectStore,
  prefix: string,
): Promise<Manifest | null> {
  const raw = await store.get(prefix + MANIFEST_NAME);
  return raw === null ? null : parseManifest(raw);
}

/**
 * Moves `staging` to `destDir`, keeping the previous `destDir` until the move succeeds.
 * The old copy is renamed aside, restored if installing fails, and deleted only after.
 */
async function installDirectory(
  staging: string,
  destDir: string,
): Promise<void> {
  if (!(await exists(destDir))) {
    await rename(staging, destDir);
    return;
  }
  const backup = `${destDir}.bak-${randomBytes(4).toString("hex")}`;
  await rename(destDir, backup);
  try {
    await rename(staging, destDir);
  } catch (error) {
    try {
      await rename(backup, destDir);
    } catch {
      throw new PrivateStoreError(
        `could not install the new copy, and could not restore the previous one; it is at ${backup}`,
      );
    }
    throw error;
  }
  await rm(backup, { recursive: true, force: true });
}

export type PullResult = { bytes: number; files: number };

/**
 * Downloads the store into `destDir`: into a staging directory first, verifying every
 * file against the manifest, then swapped into place with the local marker written last.
 * Any failure leaves the previous `destDir` untouched and no staging directory behind.
 */
export async function pullStore(options: {
  destDir: string;
  force?: boolean;
  prefix: string;
  store: ObjectStore;
}): Promise<PullResult> {
  const { destDir, prefix, store } = options;
  // A directory without the marker was not made by this tool, so it may hold data that
  // has not been pushed yet; replacing it would destroy that work.
  if (
    !options.force &&
    (await exists(destDir)) &&
    !(await exists(path.join(destDir, LOCAL_MANIFEST_NAME)))
  ) {
    throw new PrivateStoreError(
      `${destDir} exists but was not created by this tool, so pulling would replace files that may not be pushed. Push them first, move them aside, or pass --force.`,
    );
  }
  const raw = await store.get(prefix + MANIFEST_NAME);
  if (raw === null) {
    throw new PrivateStoreError(
      `no ${MANIFEST_NAME} under ${prefix}: nothing has been pushed to this store yet`,
    );
  }
  const manifest = parseManifest(raw);

  const staging = `${destDir}.pull-${randomBytes(4).toString("hex")}`;
  await mkdir(staging, { recursive: true });
  try {
    await mapPool(manifest.files, CONCURRENCY, async (entry) => {
      const data = await store.get(prefix + entry.path);
      if (data === null) {
        throw new PrivateStoreError(
          `${entry.path} is listed in the manifest but missing from the store`,
        );
      }
      verifyEntry(entry, data);
      const target = path.join(staging, entry.path);
      await mkdir(path.dirname(target), { recursive: true });
      await writeFile(target, data);
    });
    await writeFile(path.join(staging, LOCAL_MANIFEST_NAME), raw);
    await installDirectory(staging, destDir);
  } catch (error) {
    await rm(staging, { recursive: true, force: true });
    throw error;
  }
  return {
    bytes: manifest.files.reduce((sum, entry) => sum + entry.size, 0),
    files: manifest.files.length,
  };
}

export type PublishResult = {
  deleted: number;
  manifest: Uint8Array;
  uploaded: number;
};

/**
 * Uploads `files`, then commits the manifest, then deletes objects that the previous
 * manifest listed and this one drops. Deletions that fail stay recorded in the manifest
 * (`pending_delete`) so the next push retries them instead of forgetting them.
 */
async function publish(options: {
  files: SourceFile[];
  now: Date;
  prefix: string;
  store: ObjectStore;
}): Promise<PublishResult> {
  const { now, prefix, store } = options;
  if (options.files.length === 0) {
    // An empty publish would wipe the store; make that an explicit decision elsewhere.
    throw new PrivateStoreError("refusing to publish zero files");
  }
  const files = [...options.files].sort((a, b) => a.path.localeCompare(b.path));
  const previous = await readPreviousManifest(store, prefix);

  await mapPool(files, CONCURRENCY, async (file) => {
    const data = await file.read();
    verifyEntry(file, data);
    await store.put(prefix + file.path, data);
  });
  const pending = pathsToDelete(previous, files);

  // Committing the manifest first records the pending deletions durably: a crash or a
  // failed delete below leaves them listed for the next push to retry.
  let manifestBytes = encodeManifest(files, now, pending);
  await store.put(prefix + MANIFEST_NAME, manifestBytes);

  const { failed, firstError } = await deleteAll(store, prefix, pending);
  if (pending.length > 0 && failed.length < pending.length) {
    manifestBytes = encodeManifest(files, now, failed);
    await store.put(prefix + MANIFEST_NAME, manifestBytes);
  }
  if (failed.length > 0) {
    throw new PrivateStoreError(
      `the new files and manifest are published, but could not delete ${failed.length} stale object${failed.length === 1 ? "" : "s"}: ${firstError}. They stay listed under pending_delete in the manifest, and the next push retries them.`,
    );
  }
  return {
    deleted: pending.length,
    manifest: manifestBytes,
    uploaded: files.length,
  };
}

/** A corrupt old manifest only means stale objects cannot be cleaned up. */
async function readPreviousManifest(
  store: ObjectStore,
  prefix: string,
): Promise<Manifest | null> {
  try {
    return await readManifest(store, prefix);
  } catch (error) {
    if (!(error instanceof PrivateStoreError)) throw error;
    return null;
  }
}

/**
 * Objects to remove: those the old manifest listed and this one drops, plus any an
 * earlier push could not delete. A path that is being published again is kept.
 */
function pathsToDelete(
  previous: Manifest | null,
  files: SourceFile[],
): string[] {
  const keep = new Set(files.map((file) => file.path));
  const candidates = new Set([
    ...(previous?.files ?? []).map((entry) => entry.path),
    ...(previous?.pending_delete ?? []),
  ]);
  return [...candidates].filter((entry) => !keep.has(entry));
}

function encodeManifest(
  files: SourceFile[],
  now: Date,
  pendingDelete: string[],
): Uint8Array {
  const manifest: Manifest = {
    version: 1,
    generated_at: now.toISOString(),
    files: files.map(({ path: file, sha256, size }) => ({
      path: file,
      sha256,
      size,
    })),
    ...(pendingDelete.length > 0 ? { pending_delete: pendingDelete } : {}),
  };
  return new TextEncoder().encode(`${JSON.stringify(manifest, null, 2)}\n`);
}

/** Deletes every path, never stopping early; returns the ones that could not be deleted. */
async function deleteAll(
  store: ObjectStore,
  prefix: string,
  paths: string[],
): Promise<{ failed: string[]; firstError: string }> {
  const failed: string[] = [];
  let firstError = "";
  await mapPool(paths, CONCURRENCY, async (entry) => {
    try {
      await store.delete(prefix + entry);
    } catch (error) {
      failed.push(entry);
      firstError ||= error instanceof Error ? error.message : String(error);
    }
  });
  return { failed: failed.sort(), firstError };
}

async function collectLocalFiles(root: string): Promise<SourceFile[]> {
  const found: SourceFile[] = [];
  async function walk(dir: string, relative: string): Promise<void> {
    for (const entry of await readdir(dir, { withFileTypes: true })) {
      const rel = relative === "" ? entry.name : `${relative}/${entry.name}`;
      if (entry.name === MACOS_JUNK) continue;
      if (relative === "" && entry.name === LOCAL_MANIFEST_NAME) continue;
      if (entry.isSymbolicLink()) {
        throw new PrivateStoreError(
          `${rel} is a symlink; symlinks are not pushed because they could point outside ${root}`,
        );
      }
      const full = path.join(dir, entry.name);
      if (entry.isDirectory()) {
        // react-doctor-disable-next-line react-doctor/async-await-in-loop
        await walk(full, rel);
      } else if (entry.isFile()) {
        assertSafePath(rel);
        // react-doctor-disable-next-line react-doctor/async-await-in-loop
        const data = await readFile(full);
        found.push({
          path: rel,
          read: () => readFile(full),
          sha256: sha256Hex(data),
          size: data.byteLength,
        });
      }
    }
  }
  await walk(root, "");
  return found;
}

/** Uploads everything under `sourceDir` and marks it as a managed copy. */
export async function pushStore(options: {
  now?: Date;
  prefix: string;
  sourceDir: string;
  store: ObjectStore;
}): Promise<PublishResult> {
  if (!(await exists(options.sourceDir))) {
    throw new PrivateStoreError(
      `${options.sourceDir} does not exist; put the fixtures there first`,
    );
  }
  const result = await publish({
    files: await collectLocalFiles(options.sourceDir),
    now: options.now ?? new Date(),
    prefix: options.prefix,
    store: options.store,
  });
  await writeFile(
    path.join(options.sourceDir, LOCAL_MANIFEST_NAME),
    result.manifest,
  );
  return result;
}

/** Copies one store's current contents into another, verifying checksums on the way. */
export async function promoteStore(options: {
  from: ObjectStore;
  now?: Date;
  prefix: string;
  to: ObjectStore;
}): Promise<PublishResult> {
  const { from, prefix } = options;
  const manifest = await readManifest(from, prefix);
  if (manifest === null) {
    throw new PrivateStoreError(
      `no ${MANIFEST_NAME} under ${prefix} in the source store: nothing to promote`,
    );
  }
  return publish({
    files: manifest.files.map((entry) => ({
      ...entry,
      read: async (): Promise<Uint8Array> => {
        const data = await from.get(prefix + entry.path);
        if (data === null) {
          throw new PrivateStoreError(
            `${entry.path} is listed in the source manifest but missing from it`,
          );
        }
        return data;
      },
    })),
    now: options.now ?? new Date(),
    prefix,
    store: options.to,
  });
}
