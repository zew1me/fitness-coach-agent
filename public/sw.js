// Web Push service worker for workout reminders (#665).
//
// It only shows notifications and routes taps: no fetch handler, no caching, so it never
// changes how the app loads. The backend encrypts each payload for this browser; the JSON
// carries the title, body, a same-origin URL to open, and a tag so a newer reminder replaces
// an older one instead of stacking.

const FALLBACK_TITLE = "Coach Arden";
const ICON_URL = "/brand/coach-arden-logo.svg";

function sameOriginPath(candidate) {
  try {
    const url = new URL(
      typeof candidate === "string" ? candidate : "/",
      self.location.origin,
    );
    // Old notifications included workout details in a query string. Strip those
    // before navigating too, including notifications already displayed by an older worker.
    if (
      url.origin === self.location.origin &&
      url.searchParams.has("reminder")
    ) {
      return "/?reminder=1";
    }
    // A payload can only ever send the athlete somewhere inside this app.
    return url.origin === self.location.origin
      ? `${url.pathname}${url.search}${url.hash}`
      : "/";
  } catch {
    return "/";
  }
}

function readPayload(event) {
  try {
    const data = event.data ? event.data.json() : {};
    return data !== null && typeof data === "object" ? data : {};
  } catch {
    return {};
  }
}

self.addEventListener("install", () => {
  self.skipWaiting();
});

self.addEventListener("activate", (event) => {
  event.waitUntil(self.clients.claim());
});

self.addEventListener("push", (event) => {
  const data = readPayload(event);
  const title =
    typeof data.title === "string" && data.title.length > 0
      ? data.title
      : FALLBACK_TITLE;
  event.waitUntil(
    self.registration.showNotification(title, {
      body: typeof data.body === "string" ? data.body : "",
      data: { url: sameOriginPath(data.url) },
      icon: ICON_URL,
      // A same-tag replacement is silent by default; today's reminder should still alert
      // even if yesterday's was never opened. Requires the non-empty tag below.
      renotify: true,
      tag:
        typeof data.tag === "string" && data.tag.length > 0
          ? data.tag
          : "coach",
    }),
  );
});

async function openApp(path) {
  const target = new URL(path, self.location.origin).href;
  const windows = await self.clients.matchAll({
    includeUncontrolled: true,
    type: "window",
  });
  const existing = windows.find(
    (client) => new URL(client.url).origin === self.location.origin,
  );
  if (existing) {
    try {
      const focused = await existing.focus();
      await focused.navigate(target);
      return;
    } catch {
      // navigate() rejects for a window this worker does not control; open a new one.
    }
  }
  await self.clients.openWindow(target);
}

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  const data = event.notification.data;
  event.waitUntil(
    openApp(
      sameOriginPath(
        data !== null && typeof data === "object" ? data.url : "/",
      ),
    ),
  );
});
