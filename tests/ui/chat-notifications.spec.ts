import { expect, test, type Page } from "@playwright/test";

import { mockAuthenticatedSession, TEST_USER_ID } from "./helpers/session";

const USER_MESSAGE = "I finished my intervals.";
const ASSISTANT_REPLY = "Great work on those intervals—keep tomorrow easy.";
const SENT_REPLY = {
  body: ASSISTANT_REPLY,
  tag: "coach-reply",
  title: "Coach Arden",
};

function uiMessageStream(text: string): string {
  const chunks = [
    { type: "start", messageId: "assistant-notify-1" },
    { type: "start-step" },
    { type: "text-start", id: "text-1" },
    { type: "text-delta", id: "text-1", delta: text },
    { type: "text-end", id: "text-1" },
    { type: "finish-step" },
    { type: "finish", finishReason: "stop" },
  ];
  return (
    chunks.map((chunk) => `data: ${JSON.stringify(chunk)}\n\n`).join("") +
    "data: [DONE]\n\n"
  );
}

type NotificationRecord = {
  body?: string | undefined;
  tag?: string | undefined;
  title: string;
};
type NotificationTestWindow = Window & {
  __notificationsSent: NotificationRecord[];
  __setVisibility: (_state: DocumentVisibilityState) => void;
};

async function installNotificationSpy(
  page: Page,
  initialPermission: NotificationPermission = "default",
): Promise<void> {
  await page.addInitScript((initial) => {
    let permission = initial;
    const sent: NotificationRecord[] = [];
    const globalWindow = window as unknown as NotificationTestWindow;
    globalWindow.__notificationsSent = sent;
    globalWindow.__setVisibility = (state) => {
      Object.defineProperty(document, "visibilityState", {
        configurable: true,
        value: state,
      });
      document.dispatchEvent(new Event("visibilitychange"));
    };

    class FakeNotification {
      static get permission(): NotificationPermission {
        return permission;
      }

      static async requestPermission(): Promise<NotificationPermission> {
        permission = "granted";
        return "granted";
      }

      onclick: (() => void) | null = null;
      close(): void {}

      constructor(title: string, options?: NotificationOptions) {
        sent.push({
          body: options?.body,
          tag: options?.tag,
          title,
        });
      }
    }

    Object.defineProperty(window, "Notification", {
      configurable: true,
      value: FakeNotification,
      writable: true,
    });
  }, initialPermission);
}

function hideTab(page: Page): Promise<void> {
  return page.evaluate(() => {
    (window as unknown as NotificationTestWindow).__setVisibility("hidden");
  });
}

function notificationsSent(page: Page): Promise<NotificationRecord[]> {
  return page.evaluate(
    () => (window as unknown as NotificationTestWindow).__notificationsSent,
  );
}

async function mockDelayedReply(page: Page): Promise<{
  requests: () => number;
  releaseChat: () => void;
}> {
  let replyPersisted = false;
  let chatRequests = 0;
  let releaseChat!: () => void;
  const chatReleaseGate = new Promise<void>((resolve) => {
    releaseChat = resolve;
  });
  const userMessage = {
    attachments: [],
    created_at: "2026-07-10T00:00:00Z",
    id: "user-1",
    metadata: {},
    parts: [{ text: USER_MESSAGE, type: "text" }],
    role: "user",
    thread_id: "thread-1",
    user_id: TEST_USER_ID,
  };
  const assistantMessage = {
    ...userMessage,
    created_at: "2026-07-10T00:00:05Z",
    id: "assistant-notify-1",
    metadata: { message_kind: "assistant_reply", finish_reason: "stop" },
    parts: [{ text: ASSISTANT_REPLY, type: "text" }],
    role: "assistant",
  };
  await page.route("**/api/chat/thread", (route) =>
    route.fulfill({
      json: {
        attachments_enabled: true,
        next_cursor: null,
        profile_complete: true,
        thread: {
          created_at: "2026-07-10T00:00:00Z",
          id: "thread-1",
          messages: replyPersisted ? [userMessage, assistantMessage] : [],
          state: {},
          updated_at: "2026-07-10T00:00:00Z",
          user_id: TEST_USER_ID,
        },
      },
    }),
  );
  await page.route("**/api/chat/messages?*", (route) =>
    route.fulfill({
      json: {
        messages: replyPersisted ? [userMessage, assistantMessage] : [],
        next_cursor: null,
      },
    }),
  );
  await page.route("**/api/chat", async (route) => {
    chatRequests += 1;
    await chatReleaseGate;
    replyPersisted = true;
    await route.fulfill({
      status: 200,
      headers: {
        "cache-control": "no-cache",
        "content-type": "text/event-stream",
        "x-vercel-ai-ui-message-stream": "v1",
      },
      body: uiMessageStream(ASSISTANT_REPLY),
    });
  });
  return { requests: () => chatRequests, releaseChat };
}

async function mockCalendar(page: Page): Promise<void> {
  await page.route("**/api/calendar**", (route) =>
    route.fulfill({
      json: {
        activities: [],
        end: "2026-08-30",
        planned_workouts: [],
        start: "2026-05-18",
      },
    }),
  );
}

async function sendMessage(page: Page): Promise<void> {
  await page.locator("textarea").fill(USER_MESSAGE);
  await page.getByRole("button", { name: "Send" }).click();
}

test.describe("coach reply notifications (#222)", () => {
  test("asks for permission and fires a browser notification when a reply completes while the tab is hidden", async ({
    page,
  }) => {
    await installNotificationSpy(page);
    await mockAuthenticatedSession(page);
    const { requests, releaseChat } = await mockDelayedReply(page);

    await page.goto("/");
    const prompt = page.getByTestId("notification-prompt");
    await expect(prompt).toBeVisible();
    await prompt.getByRole("button", { name: "Enable" }).click();
    await expect(prompt).toHaveCount(0);

    await sendMessage(page);
    await expect.poll(requests).toBe(1);
    await hideTab(page);
    releaseChat();

    await expect(page.getByText(ASSISTANT_REPLY)).toBeVisible();
    await expect.poll(() => notificationsSent(page)).toEqual([SENT_REPLY]);
  });

  test("shows a calendar toast only once a short turn has actually replied", async ({
    page,
  }) => {
    await installNotificationSpy(page, "granted");
    await mockAuthenticatedSession(page);
    await mockCalendar(page);
    const { requests, releaseChat } = await mockDelayedReply(page);
    let idlePollsAfterSend = 0;
    await page.route("**/api/chat/model-state/lease", (route) => {
      if (requests() > 0) idlePollsAfterSend += 1;
      return route.fulfill({ json: { expires_at: null, in_flight: false } });
    });

    await page.goto("/");
    await sendMessage(page);
    await expect.poll(requests).toBe(1);
    await expect.poll(() => idlePollsAfterSend).toBeGreaterThan(0);

    await page.getByTestId("chat-open-calendar").click();
    await expect(page).toHaveURL(/\/calendar$/);
    await expect(page.getByTestId("calendar-grid")).toBeVisible();
    const toast = page.getByTestId("coach-reply-toast");
    await expect(toast).toHaveCount(0);

    // The entire turn fits between polls: no status response says active.
    releaseChat();
    await expect(toast).toContainText("Coach Arden replied");
    await expect(toast).toContainText(ASSISTANT_REPLY);

    await toast.getByRole("link", { name: "View chat" }).click();
    await expect(page).toHaveURL(/\/$/);
    await expect(toast).toHaveCount(0);
  });

  test("notifies on calendar for a competing lease observed before a delayed 409", async ({
    page,
  }) => {
    await installNotificationSpy(page, "granted");
    await mockAuthenticatedSession(page);
    await mockCalendar(page);

    const turnId = "other-tab-turn";
    let activeLease = false;
    let activePolls = 0;
    let replyPersisted = false;
    let rejectPost!: () => void;
    const postGate = new Promise<void>((resolve) => {
      rejectPost = resolve;
    });
    await page.route("**/api/chat", async (route) => {
      activeLease = true;
      await postGate;
      await route.fulfill({ status: 409, body: "The turn lease is held." });
    });
    await page.route("**/api/chat/model-state/lease", (route) => {
      if (activeLease) activePolls += 1;
      return route.fulfill({
        json: activeLease
          ? {
              expires_at: "2026-07-10T00:01:00Z",
              in_flight: true,
              turn_id: turnId,
            }
          : { expires_at: null, in_flight: false },
      });
    });
    await page.route("**/api/chat/messages?*", (route) =>
      route.fulfill({
        json: {
          messages: replyPersisted
            ? [
                {
                  attachments: [],
                  created_at: "2026-07-10T00:00:05Z",
                  id: "other-tab-reply",
                  metadata: { finish_reason: "stop", turn_id: turnId },
                  parts: [{ text: ASSISTANT_REPLY, type: "text" }],
                  role: "assistant",
                  thread_id: "thread-test-1",
                  user_id: TEST_USER_ID,
                },
              ]
            : [],
          next_cursor: null,
        },
      }),
    );

    await page.goto("/");
    await sendMessage(page);
    // Let chat process an active-lease response while the POST is still held.
    await expect.poll(() => activePolls).toBeGreaterThanOrEqual(2);
    await page.getByTestId("chat-open-calendar").click();
    await expect(page.getByTestId("calendar-grid")).toBeVisible();
    const conflict = page.waitForResponse(
      (response) =>
        response.url().endsWith("/api/chat") && response.status() === 409,
    );
    rejectPost();
    await conflict;

    const toast = page.getByTestId("coach-reply-toast");
    await expect(toast).toHaveCount(0);
    activeLease = false;
    replyPersisted = true;
    await expect(toast).toContainText(ASSISTANT_REPLY);
  });

  test("notifies once after returning to chat even when a refresh shows the reply before lease release", async ({
    page,
  }) => {
    await installNotificationSpy(page, "granted");
    await mockAuthenticatedSession(page);
    await mockCalendar(page);
    const { requests, releaseChat } = await mockDelayedReply(page);
    let activeLease = false;
    await page.route("**/api/chat/model-state/lease", (route) =>
      route.fulfill({
        json: {
          expires_at: activeLease ? "2026-07-10T00:01:00Z" : null,
          in_flight: activeLease,
        },
      }),
    );

    await page.goto("/");
    await sendMessage(page);
    await expect.poll(requests).toBe(1);
    activeLease = true;
    await page.getByTestId("chat-open-calendar").click();
    await expect(page).toHaveURL(/\/calendar$/);
    await page.getByTestId("calendar-open-chat").click();
    await expect(page).toHaveURL(/\/$/);
    const busy = page.getByText("Coach is finishing your previous message...");
    await expect(busy).toBeVisible();

    await hideTab(page);
    releaseChat();
    await expect(page.getByText(ASSISTANT_REPLY)).toBeVisible();
    // Simulate a lease held briefly after the response (e.g. for maintenance).
    activeLease = false;
    await expect(busy).toHaveCount(0);
    await expect.poll(() => notificationsSent(page)).toEqual([SENT_REPLY]);
  });
});
