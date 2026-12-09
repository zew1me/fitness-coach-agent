/**
 * Adapts Bun's built-in S3 client to the `ObjectStore` the store logic uses, pointed at
 * Cloudflare R2. Bun ships the client, so the tool needs no extra dependency; it must be
 * run with Bun (`bun run eval:private`).
 */
import { type StoreCredentials } from "./credentials";
import { PrivateStoreError, type ObjectStore } from "./store";

type BunS3File = {
  arrayBuffer(): Promise<ArrayBuffer>;
  delete(): Promise<void>;
  exists(): Promise<boolean>;
  write(data: Uint8Array): Promise<number>;
};
type BunS3ClientConstructor = new (options: {
  accessKeyId: string;
  bucket: string;
  endpoint: string;
  region: string;
  secretAccessKey: string;
}) => { file(key: string): BunS3File };

const AUTH_CODES = new Set([
  "AccessDenied",
  "InvalidAccessKeyId",
  "SignatureDoesNotMatch",
]);
// Bun's S3 client words most failures this way; the error `code` is the useful part.
const OPAQUE_MESSAGE = "an unexpected error has occurred";

function errorCode(error: unknown): string {
  return typeof error === "object" && error !== null && "code" in error
    ? String(error.code)
    : "";
}

/**
 * Turns a Bun S3 failure into an error that says what went wrong. The object key is left
 * out on purpose: file names from the private store should not reach shared logs.
 */
export function describeStoreError(
  operation: string,
  error: unknown,
): PrivateStoreError {
  const code = errorCode(error);
  const message = error instanceof Error ? error.message : String(error);
  const parts = [`R2 ${operation} failed`];
  if (code) parts.push(`: ${code}`);
  if (message && message !== OPAQUE_MESSAGE) parts.push(` (${message})`);
  if (AUTH_CODES.has(code)) {
    parts.push(
      ". Check that the credentials are current and belong to this track's bucket",
    );
  }
  return new PrivateStoreError(parts.join(""));
}

async function guarded<T>(
  operation: string,
  run: () => Promise<T>,
): Promise<T> {
  try {
    return await run();
  } catch (error) {
    throw describeStoreError(operation, error);
  }
}

export function createR2ObjectStore(
  credentials: StoreCredentials,
): ObjectStore {
  const S3Client = (
    globalThis as unknown as { Bun?: { S3Client?: BunS3ClientConstructor } }
  ).Bun?.S3Client;
  if (!S3Client) {
    throw new PrivateStoreError(
      "this tool needs Bun's S3 client; run it with `bun run eval:private`",
    );
  }
  const client = new S3Client({
    accessKeyId: credentials.accessKeyId,
    bucket: credentials.bucket,
    endpoint: `https://${credentials.accountId}.r2.cloudflarestorage.com`,
    region: "auto",
    secretAccessKey: credentials.secretAccessKey,
  });
  return {
    delete: (key) =>
      guarded("delete", async () => {
        await client.file(key).delete();
      }),
    get: (key) =>
      guarded("read", async () => {
        // A plain GET, not exists() first: a HEAD response has no body, so a rejected
        // credential would surface as an opaque UnknownError instead of its S3 code.
        try {
          return new Uint8Array(await client.file(key).arrayBuffer());
        } catch (error) {
          if (errorCode(error) === "NoSuchKey") return null;
          throw error;
        }
      }),
    put: (key, data) =>
      guarded("write", async () => {
        await client.file(key).write(data);
      }),
  };
}
