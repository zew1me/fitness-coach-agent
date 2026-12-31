/**
 * Browser side of Web Push for workout reminders (#665): register the service worker in
 * `public/sw.js` and hand the backend a push subscription for the server's VAPID key.
 *
 * In-tab "coach replied" notifications (#222) need only the Notification API; reminders
 * arrive while the app is closed, so they also need a service worker and a PushManager.
 */

export const SERVICE_WORKER_URL = "/sw.js";
const UNSUBSCRIBE_TIMEOUT_MS = 1500;

export type PushSubscriptionPayload = {
  endpoint: string;
  keys: { auth: string; p256dh: string };
};

export function isPushSupported(): boolean {
  return (
    typeof window !== "undefined" &&
    typeof Notification !== "undefined" &&
    "serviceWorker" in navigator &&
    "PushManager" in window
  );
}

export function browserTimeZone(): string {
  return Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC";
}

/** Decode the server's base64url VAPID key into the bytes `subscribe()` expects. */
export function base64UrlToBytes(value: string): Uint8Array<ArrayBuffer> {
  const base64 = value.replace(/-/g, "+").replace(/_/g, "/");
  const padded = base64.padEnd(Math.ceil(base64.length / 4) * 4, "=");
  const binary = atob(padded);
  const bytes = new Uint8Array(new ArrayBuffer(binary.length));
  for (let index = 0; index < binary.length; index += 1) {
    bytes[index] = binary.charCodeAt(index);
  }
  return bytes;
}

function sameKey(
  current: ArrayBuffer | null | undefined,
  expected: Uint8Array,
): boolean {
  if (current === null || current === undefined) return false;
  const actual = new Uint8Array(current);
  return (
    actual.length === expected.length &&
    actual.every((byte, index) => byte === expected[index])
  );
}

function toPayload(subscription: PushSubscription): PushSubscriptionPayload {
  const json = subscription.toJSON();
  const auth = json.keys?.["auth"];
  const p256dh = json.keys?.["p256dh"];
  if (json.endpoint === undefined || !auth || !p256dh) {
    throw new Error("This browser returned an incomplete push subscription.");
  }
  return { endpoint: json.endpoint, keys: { auth, p256dh } };
}

/**
 * Subscribe this browser for the given VAPID key, reusing an existing subscription when it
 * was made for the same key. Notification permission must already be granted.
 */
export async function subscribeToPush(
  vapidPublicKey: string,
): Promise<PushSubscriptionPayload> {
  await navigator.serviceWorker.register(SERVICE_WORKER_URL, { scope: "/" });
  const registration = await navigator.serviceWorker.ready;
  const applicationServerKey = base64UrlToBytes(vapidPublicKey);
  const existing = await registration.pushManager.getSubscription();
  if (existing !== null) {
    if (sameKey(existing.options.applicationServerKey, applicationServerKey)) {
      return toPayload(existing);
    }
    // Made for a previous server key: the push service would refuse our signature.
    await existing.unsubscribe();
  }
  const subscription = await registration.pushManager.subscribe({
    applicationServerKey,
    userVisibleOnly: true,
  });
  return toPayload(subscription);
}

/**
 * Unsubscribe this browser from Web Push on sign-out so a shared browser stops receiving
 * alerts for the former athlete. Returns the endpoint (even if local `unsubscribe()` throws)
 * so the logout request can delete it server-side too. Best-effort and bounded in time so
 * sign-out never hangs or fails.
 */
export async function unsubscribeFromPush(
  timeoutMs = UNSUBSCRIBE_TIMEOUT_MS,
): Promise<string | null> {
  if (
    typeof window === "undefined" ||
    !("serviceWorker" in navigator) ||
    !("PushManager" in window)
  ) {
    return null;
  }
  let discoveredEndpoint: string | null = null;
  const work = (async (): Promise<string | null> => {
    try {
      const registration = await navigator.serviceWorker.getRegistration("/");
      const subscription = await registration?.pushManager.getSubscription();
      if (!subscription) return null;
      discoveredEndpoint = subscription.endpoint || null;
      try {
        await subscription.unsubscribe();
      } catch {
        // Still return the endpoint so the server deletes this browser's subscription row.
      }
      return discoveredEndpoint;
    } catch {
      return discoveredEndpoint;
    }
  })();
  let timer: ReturnType<typeof setTimeout> | undefined;
  const timeout = new Promise<string | null>((resolve) => {
    timer = setTimeout(() => resolve(discoveredEndpoint), timeoutMs);
  });
  try {
    return await Promise.race([work, timeout]);
  } finally {
    if (timer !== undefined) clearTimeout(timer);
  }
}
