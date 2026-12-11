/**
 * Shared Playwright helpers for hermetic, authenticated chat UI tests.
 *
 * `mockAuthenticatedSession` intercepts every network call the chat surface
 * makes on first paint so specs run without a live Supabase / R2 / OpenAI:
 *   - GET  /api/oauth/browser-token        → a fake browser session token
 *   - GET  /api/chat/thread                → an empty thread (override per-spec)
 *   - GET  /api/chat/model-state/lease     → no active turn lease
 *   - GET  /api/engine/get-athlete-summary → a minimal onboarding profile
 *   - GET  /api/intervals/status           → not connected
 *   - GET  /api/strava/status              → not connected
 *   - POST /api/chat/attachments/presign   → an upload intent (object key only)
 *   - POST /api/chat/attachments/upload    → 200 (hermetic proxy-upload sink)
 *
 * Specs that need a populated thread or a streaming turn should layer
 * additional `page.route(...)` calls AFTER calling this helper — later routes
 * registered for the same URL take precedence in Playwright.
 */
import type { Page } from "@playwright/test";

export const TEST_USER_ID = "test-user-123";

export async function mockAuthenticatedSession(page: Page): Promise<void> {
  await page.route("**/api/oauth/browser-token", (route) =>
    route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        user_id: TEST_USER_ID,
        access_token: "fake-token-for-tests",
      }),
    }),
  );

  await page.route("**/api/chat/thread", (route) =>
    route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        attachments_enabled: true,
        next_cursor: null,
        profile_complete: false,
        thread: {
          id: "thread-test-1",
          messages: [],
          state: {},
          created_at: "2026-01-01T00:00:00Z",
          updated_at: "2026-01-01T00:00:00Z",
          user_id: TEST_USER_ID,
        },
      }),
    }),
  );

  await page.route("**/api/chat/model-state/lease", (route) =>
    route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        expires_at: null,
        in_flight: false,
      }),
    }),
  );

  await page.route("**/api/engine/get-athlete-summary", (route) =>
    route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        profile: {
          user_id: TEST_USER_ID,
          coaching_state: "onboarding",
          primary_sports: [],
        },
      }),
    }),
  );

  // The profile page fetches both provider statuses on first paint. Without
  // these, the requests fall through to the dev server (no PYTHON_API_URL in
  // CI), and every provider panel sits on "Loading connection status..." for
  // as long as dev-mode route resolution takes on a cold runner.
  await page.route("**/api/intervals/status", (route) =>
    route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({ connected: false, scopes: [] }),
    }),
  );

  await page.route("**/api/strava/status", (route) =>
    route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({ connected: false, scopes: [] }),
    }),
  );

  await page.route("**/api/chat/attachments/presign", (route) =>
    route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        // Browsers upload through the backend proxy; no storage URL is issued (#98).
        upload_url: "",
        object_key: "test-file-key",
        public_url: "https://example.com/test-image.png",
        method: "POST",
        headers: {},
      }),
    }),
  );

  // Intercept the proxied file upload so tests are hermetic.
  await page.route("**/api/chat/attachments/upload", (route) =>
    route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        upload_url: "",
        object_key: "test-file-key",
        public_url: "https://example.com/test-image.png",
        method: "POST",
        headers: {},
      }),
    }),
  );
}

/** A real 1×1 transparent PNG, base64-encoded — handy for attachment specs. */
export const ONE_BY_ONE_PNG_BASE64 =
  "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==";

/**
 * Serve a completed-profile thread of `count` alternating user/assistant
 * messages ("Message <i>: keep it steady."), tall enough to overflow a phone.
 * Layer it AFTER `mockAuthenticatedSession` so it overrides the empty thread.
 */
export async function mockLongThread(page: Page, count = 40): Promise<void> {
  await page.route("**/api/chat/thread", (route) =>
    route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        attachments_enabled: true,
        next_cursor: null,
        profile_complete: true,
        thread: {
          id: "thread-test-1",
          user_id: TEST_USER_ID,
          state: {},
          created_at: "2026-01-01T00:00:00Z",
          updated_at: "2026-01-01T00:00:00Z",
          messages: Array.from({ length: count }, (_, i) => ({
            id: `msg-${i}`,
            role: i % 2 === 0 ? "user" : "assistant",
            thread_id: "thread-test-1",
            user_id: TEST_USER_ID,
            created_at: "2026-01-01T00:00:00Z",
            metadata: {},
            attachments: [],
            parts: [{ type: "text", text: `Message ${i}: keep it steady.` }],
          })),
        },
      }),
    }),
  );
}
