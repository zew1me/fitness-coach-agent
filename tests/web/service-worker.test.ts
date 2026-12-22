import { readFileSync } from "node:fs";

import { beforeEach, describe, expect, it, vi } from "vitest";

// public/sw.js is a classic script the browser runs in a ServiceWorkerGlobalScope. Running
// it against a fake `self` exercises the real file without a browser.
const SOURCE = readFileSync(
  new URL("../../public/sw.js", import.meta.url),
  "utf8",
);
const ORIGIN = "https://coach.example.test";

type Listener = (event: Record<string, unknown>) => void;

type FakeClient = {
  focus: ReturnType<typeof vi.fn>;
  navigate: ReturnType<typeof vi.fn>;
  url: string;
};

function loadWorker(windows: FakeClient[] = []): {
  dispatch: (type: string, event: Record<string, unknown>) => Promise<void>;
  openWindow: ReturnType<typeof vi.fn>;
  showNotification: ReturnType<typeof vi.fn>;
} {
  const listeners = new Map<string, Listener>();
  const showNotification = vi.fn(() => Promise.resolve());
  const openWindow = vi.fn(() => Promise.resolve(null));
  const self = {
    addEventListener: (type: string, listener: Listener): void => {
      listeners.set(type, listener);
    },
    clients: {
      claim: vi.fn(() => Promise.resolve()),
      matchAll: vi.fn(() => Promise.resolve(windows)),
      openWindow,
    },
    location: { origin: ORIGIN },
    registration: { showNotification },
    skipWaiting: vi.fn(),
  };
  // The source is the checked-in worker, evaluated with `self` bound to the fake scope.
  new Function("self", SOURCE)(self);

  return {
    dispatch: async (type, event): Promise<void> => {
      const pending: Promise<unknown>[] = [];
      listeners.get(type)?.({
        ...event,
        waitUntil: (promise: Promise<unknown>) => pending.push(promise),
      });
      await Promise.all(pending);
    },
    openWindow,
    showNotification,
  };
}

function pushEvent(payload: unknown): Record<string, unknown> {
  return {
    data: {
      json: (): unknown => {
        if (typeof payload === "string") return JSON.parse(payload);
        return payload;
      },
    },
  };
}

function clickEvent(data: unknown): {
  close: ReturnType<typeof vi.fn>;
  event: Record<string, unknown>;
} {
  const close = vi.fn();
  return { close, event: { notification: { close, data } } };
}

function windowClient(url: string): FakeClient {
  const client: FakeClient = {
    focus: vi.fn(() => Promise.resolve(client)),
    navigate: vi.fn(() => Promise.resolve(client)),
    url,
  };
  return client;
}

describe("service worker push", () => {
  let worker: ReturnType<typeof loadWorker>;

  beforeEach(() => {
    worker = loadWorker();
  });

  it("shows the reminder with its body, tag and in-app link", async () => {
    await worker.dispatch(
      "push",
      pushEvent({
        body: "45 min run. Ready?",
        tag: "workout-reminder",
        title: "Today: Tempo run",
        url: "/?reminder=2026-12-21&workout=Tempo+run",
      }),
    );

    expect(worker.showNotification).toHaveBeenCalledWith("Today: Tempo run", {
      body: "45 min run. Ready?",
      data: { url: "/?reminder=2026-12-21&workout=Tempo+run" },
      icon: "/brand/coach-arden-logo.svg",
      renotify: true,
      tag: "workout-reminder",
    });
  });

  it("never links outside the app", async () => {
    await worker.dispatch(
      "push",
      pushEvent({ title: "Hi", url: "https://evil.example.test/phish" }),
    );

    expect(worker.showNotification).toHaveBeenCalledWith(
      "Hi",
      expect.objectContaining({ data: { url: "/" } }),
    );
  });

  it("still shows something for an unreadable payload", async () => {
    await worker.dispatch("push", pushEvent("{not json"));

    expect(worker.showNotification).toHaveBeenCalledWith(
      "Coach Arden",
      expect.objectContaining({
        body: "",
        data: { url: "/" },
        renotify: true,
        tag: "coach",
      }),
    );
  });
});

describe("service worker notification click", () => {
  it("focuses an open app window and navigates it to the chat link", async () => {
    const open = windowClient(`${ORIGIN}/calendar`);
    const worker = loadWorker([open]);
    const { close, event } = clickEvent({ url: "/?reminder=2026-12-21" });

    await worker.dispatch("notificationclick", event);

    expect(close).toHaveBeenCalledTimes(1);
    expect(open.focus).toHaveBeenCalledTimes(1);
    expect(open.navigate).toHaveBeenCalledWith(
      `${ORIGIN}/?reminder=2026-12-21`,
    );
    expect(worker.openWindow).not.toHaveBeenCalled();
  });

  it("opens a new window when navigating the open one is not allowed", async () => {
    const open = windowClient(`${ORIGIN}/`);
    open.navigate.mockRejectedValue(new TypeError("not controlled"));
    const worker = loadWorker([open]);

    await worker.dispatch(
      "notificationclick",
      clickEvent({ url: "/?reminder=2026-12-21" }).event,
    );

    expect(worker.openWindow).toHaveBeenCalledWith(
      `${ORIGIN}/?reminder=2026-12-21`,
    );
  });

  it("opens the app when no window is open, ignoring other origins", async () => {
    const worker = loadWorker([windowClient("https://other.example.test/")]);

    await worker.dispatch("notificationclick", clickEvent(null).event);

    expect(worker.openWindow).toHaveBeenCalledWith(`${ORIGIN}/`);
  });
});
