/**
 * In-process loopback S3-compatible object store for eval scenarios (#613).
 *
 * Lets the FastAPI backend's R2Service upload and download activity files during an
 * eval run without touching Cloudflare R2 or requiring external local storage daemons.
 */
import { createHash } from "node:crypto";
import {
  createServer,
  type IncomingMessage,
  type Server,
  type ServerResponse,
} from "node:http";

type StoredObject = {
  body: Buffer;
  contentType: string;
  etag: string;
};

export type LoopbackObjectStoreEnv = {
  accessKeyId: string;
  bucket: string;
  endpointUrl: string;
  publicBaseUrl: string;
  secretAccessKey: string;
};

export type LoopbackObjectStore = LoopbackObjectStoreEnv & {
  keys(): string[];
  put(objectKey: string, body: Buffer, contentType: string): void;
  stop(): Promise<void>;
};

async function readBody(req: IncomingMessage): Promise<Buffer> {
  const chunks: Buffer[] = [];
  for await (const chunk of req) {
    chunks.push(Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk));
  }
  return Buffer.concat(chunks);
}

function objectKeyFromPath(
  rawUrl: string | undefined,
  bucket: string,
  allowDirectUsersPath: boolean,
): string | null {
  let pathname: string;
  try {
    pathname = new URL(rawUrl ?? "/", "http://127.0.0.1").pathname;
  } catch {
    return null;
  }
  const bucketPrefix = `/${bucket}/`;
  let encodedKey: string | null = null;
  if (pathname.startsWith(bucketPrefix)) {
    encodedKey = pathname.slice(bucketPrefix.length);
  } else if (allowDirectUsersPath && pathname.startsWith("/users/")) {
    encodedKey = pathname.slice(1);
  }
  if (encodedKey === null) return null;
  try {
    const key = decodeURIComponent(encodedKey);
    return key.length > 0 ? key : null;
  } catch {
    return null;
  }
}

function sendNotFound(res: ServerResponse, key: string | null): void {
  const xml =
    `<?xml version="1.0" encoding="UTF-8"?>` +
    `<Error><Code>NoSuchKey</Code><Message>The specified key does not exist.</Message>` +
    `<Key>${(key ?? "").replace(/[<>&]/g, "")}</Key></Error>`;
  res.writeHead(404, {
    "Content-Length": Buffer.byteLength(xml),
    "Content-Type": "application/xml",
  });
  res.end(xml);
}

async function handlePut(
  req: IncomingMessage,
  res: ServerResponse,
  key: string,
  put: (objectKey: string, body: Buffer, contentType: string) => StoredObject,
): Promise<void> {
  const body = await readBody(req);
  const contentType =
    typeof req.headers["content-type"] === "string"
      ? req.headers["content-type"]
      : "application/octet-stream";
  const stored = put(key, body, contentType);
  res.writeHead(200, { "Content-Length": "0", ETag: stored.etag });
  res.end();
}

function handleRead(
  method: "GET" | "HEAD",
  res: ServerResponse,
  key: string,
  objects: Map<string, StoredObject>,
): void {
  const stored = objects.get(key);
  if (!stored) {
    sendNotFound(res, key);
    return;
  }
  res.writeHead(200, {
    "Content-Length": String(stored.body.byteLength),
    "Content-Type": stored.contentType,
    ETag: stored.etag,
  });
  res.end(method === "HEAD" ? undefined : stored.body);
}

function createStoreHandler(
  bucket: string,
  objects: Map<string, StoredObject>,
  put: (objectKey: string, body: Buffer, contentType: string) => StoredObject,
) {
  return async (req: IncomingMessage, res: ServerResponse): Promise<void> => {
    const method = (req.method ?? "GET").toUpperCase();
    const key = objectKeyFromPath(
      req.url,
      bucket,
      method === "GET" || method === "HEAD",
    );
    if (key === null) {
      sendNotFound(res, key);
      return;
    }
    if (method === "PUT") {
      await handlePut(req, res, key, put);
      return;
    }
    if (method === "DELETE") {
      objects.delete(key);
      res.writeHead(204, { "Content-Length": "0" });
      res.end();
      return;
    }
    if (method === "HEAD" || method === "GET") {
      handleRead(method, res, key, objects);
      return;
    }
    res.writeHead(405, { "Content-Length": "0" });
    res.end();
  };
}

export async function startLoopbackObjectStore(
  bucket = "eval-uploads",
): Promise<LoopbackObjectStore> {
  const objects = new Map<string, StoredObject>();

  const storeObject = (
    objectKey: string,
    body: Buffer,
    contentType: string,
  ): StoredObject => {
    const etag = `"${createHash("md5").update(body).digest("hex")}"`;
    const entry = { body, contentType, etag };
    objects.set(objectKey, entry);
    return entry;
  };

  const handler = createStoreHandler(bucket, objects, storeObject);
  const server: Server = createServer((req, res) => {
    void handler(req, res).catch((error: unknown) => {
      if (!res.headersSent) {
        res.writeHead(500, { "Content-Type": "text/plain" });
        res.end(error instanceof Error ? error.message : String(error));
      } else {
        res.destroy();
      }
    });
  });

  await new Promise<void>((resolve, reject) => {
    server.once("error", reject);
    server.listen(0, "127.0.0.1", () => resolve());
  });

  const address = server.address();
  if (address === null || typeof address !== "object") {
    server.close();
    throw new Error("could not allocate a loopback object-store port");
  }

  const endpointUrl = `http://127.0.0.1:${address.port}`;
  return {
    accessKeyId: "eval-local-key",
    bucket,
    endpointUrl,
    publicBaseUrl: endpointUrl,
    secretAccessKey: "eval-local-secret",
    keys: (): string[] => [...objects.keys()].sort(),
    put(objectKey: string, body: Buffer, contentType: string): void {
      storeObject(objectKey, body, contentType);
    },
    stop: async (): Promise<void> => {
      await new Promise<void>((resolve, reject) => {
        server.close((error) => {
          if (error) reject(error);
          else resolve();
        });
        server.closeAllConnections();
      });
    },
  };
}
