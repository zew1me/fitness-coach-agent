import { afterEach, describe, expect, it, vi } from "vitest";

import {
  base64UrlToBytes,
  isPushSupported,
  SERVICE_WORKER_URL,
  subscribeToPush,
  unsubscribeFromPush,
} from "../../lib/web-push";

// A 65-byte uncompressed P-256 point, base64url (the shape of a real VAPID public key).
const VAPID_KEY = `B${"A".repeat(86)}`;
const OTHER_KEY = `B${"Q".repeat(86)}`;

type FakeSubscription = {
  endpoint: string;
  options: { applicationServerKey: ArrayBuffer | null };
  toJSON: () => PushSubscriptionJSON;
  unsubscribe: ReturnType<typeof vi.fn>;
};

function fakeSubscription(
  key: string,
  endpoint = "https://fcm.googleapis.com/fcm/send/abc",
): FakeSubscription {
  return {
    endpoint,
    options: { applicationServerKey: base64UrlToBytes(key).buffer },
    toJSON: () => ({
      endpoint,
      keys: { auth: "auth-secret-1234567", p256dh: "p".repeat(87) },
    }),
    unsubscribe: vi.fn(() => Promise.resolve(true)),
  };
}

function installServiceWorker(existing: FakeSubscription | null): {
  register: ReturnType<typeof vi.fn>;
  subscribe: ReturnType<typeof vi.fn>;
} {
  const subscribe = vi.fn((_options: PushSubscriptionOptionsInit) =>
    Promise.resolve(
      fakeSubscription(VAPID_KEY, "https://fcm.googleapis.com/fcm/send/new"),
    ),
  );
  const registration = {
    pushManager: {
      getSubscription: vi.fn(() => Promise.resolve(existing)),
      subscribe,
    },
  };
  const register = vi.fn(() => Promise.resolve(registration));
  vi.stubGlobal("navigator", {
    serviceWorker: { ready: Promise.resolve(registration), register },
  });
  return { register, subscribe };
}

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("base64UrlToBytes", () => {
  it("decodes unpadded base64url", () => {
    expect(Array.from(base64UrlToBytes("-_8"))).toEqual([251, 255]);
    expect(base64UrlToBytes(VAPID_KEY)).toHaveLength(65);
  });
});

describe("isPushSupported", () => {
  it("needs a service worker, PushManager and the Notification API", () => {
    vi.stubGlobal("window", { PushManager: class {} });
    vi.stubGlobal("Notification", class {});
    vi.stubGlobal("navigator", { serviceWorker: {} });
    expect(isPushSupported()).toBe(true);

    vi.stubGlobal("navigator", {});
    expect(isPushSupported()).toBe(false);
  });

  it("is false outside a browser", () => {
    expect(isPushSupported()).toBe(false);
  });
});

describe("subscribeToPush", () => {
  it("registers the worker and reuses a subscription made for the same key", async () => {
    const existing = fakeSubscription(VAPID_KEY);
    const { register, subscribe } = installServiceWorker(existing);

    const payload = await subscribeToPush(VAPID_KEY);

    expect(register).toHaveBeenCalledWith(SERVICE_WORKER_URL, { scope: "/" });
    expect(subscribe).not.toHaveBeenCalled();
    expect(existing.unsubscribe).not.toHaveBeenCalled();
    expect(payload).toEqual({
      endpoint: "https://fcm.googleapis.com/fcm/send/abc",
      keys: { auth: "auth-secret-1234567", p256dh: "p".repeat(87) },
    });
  });

  it("replaces a subscription made for a previous server key", async () => {
    const stale = fakeSubscription(OTHER_KEY);
    const { subscribe } = installServiceWorker(stale);

    const payload = await subscribeToPush(VAPID_KEY);

    expect(stale.unsubscribe).toHaveBeenCalledTimes(1);
    expect(subscribe).toHaveBeenCalledWith({
      applicationServerKey: base64UrlToBytes(VAPID_KEY),
      userVisibleOnly: true,
    });
    expect(payload.endpoint).toBe("https://fcm.googleapis.com/fcm/send/new");
  });

  it("subscribes when the browser has no subscription yet", async () => {
    const { subscribe } = installServiceWorker(null);

    await subscribeToPush(VAPID_KEY);

    expect(subscribe).toHaveBeenCalledTimes(1);
  });

  it("rejects a subscription without receiver keys", async () => {
    const broken = fakeSubscription(VAPID_KEY);
    broken.toJSON = (): PushSubscriptionJSON => ({ endpoint: "https://x" });
    installServiceWorker(broken);

    await expect(subscribeToPush(VAPID_KEY)).rejects.toThrow(
      "incomplete push subscription",
    );
  });
});

describe("unsubscribeFromPush", () => {
  it("unsubscribes the active browser push subscription and returns its endpoint", async () => {
    const existing = fakeSubscription(VAPID_KEY);
    const getRegistration = vi.fn(() =>
      Promise.resolve({
        pushManager: {
          getSubscription: vi.fn(() => Promise.resolve(existing)),
        },
      }),
    );
    vi.stubGlobal("window", { PushManager: class {} });
    vi.stubGlobal("navigator", { serviceWorker: { getRegistration } });

    const endpoint = await unsubscribeFromPush();

    expect(getRegistration).toHaveBeenCalledWith("/");
    expect(existing.unsubscribe).toHaveBeenCalledTimes(1);
    expect(endpoint).toBe("https://fcm.googleapis.com/fcm/send/abc");
  });

  it("returns null when no registration or subscription exists", async () => {
    const getRegistration = vi.fn(() => Promise.resolve(undefined));
    vi.stubGlobal("window", { PushManager: class {} });
    vi.stubGlobal("navigator", { serviceWorker: { getRegistration } });

    expect(await unsubscribeFromPush()).toBeNull();
  });

  it("still returns the endpoint when local unsubscribe fails", async () => {
    const existing = fakeSubscription(VAPID_KEY);
    existing.unsubscribe.mockRejectedValueOnce(new Error("unsubscribe failed"));
    const getRegistration = vi.fn(() =>
      Promise.resolve({
        pushManager: {
          getSubscription: vi.fn(() => Promise.resolve(existing)),
        },
      }),
    );
    vi.stubGlobal("window", { PushManager: class {} });
    vi.stubGlobal("navigator", { serviceWorker: { getRegistration } });

    expect(await unsubscribeFromPush()).toBe(
      "https://fcm.googleapis.com/fcm/send/abc",
    );
  });

  it("returns the already-discovered endpoint when unsubscribe hangs past timeout", async () => {
    const existing = fakeSubscription(VAPID_KEY);
    existing.unsubscribe.mockReturnValueOnce(new Promise<boolean>(() => {}));
    const getRegistration = vi.fn(() =>
      Promise.resolve({
        pushManager: {
          getSubscription: vi.fn(() => Promise.resolve(existing)),
        },
      }),
    );
    vi.stubGlobal("window", { PushManager: class {} });
    vi.stubGlobal("navigator", { serviceWorker: { getRegistration } });

    expect(await unsubscribeFromPush(10)).toBe(
      "https://fcm.googleapis.com/fcm/send/abc",
    );
  });
});
