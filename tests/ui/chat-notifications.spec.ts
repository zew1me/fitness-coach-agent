import { expect, test, type Page } from "@playwright/test";

import { mockAuthenticatedSession } from "./helpers/session";

const ASSISTANT_REPLY = "Great work on those intervals—keep tomorrow easy.";

function uiMessageStream(text: string): string {
  const chunks = [
    { type: "start", messageId: "assistant-notify-1" },
    { type: "start-step" },
    { type: "text-start", id: "text-1" },
    { type: "text-delta", id: "text-1", delta: text },
    { type: "text-end", id: "text-1" },
    { type: "finish-step" },
    { type: "finish" },
  ];
  return (
    chunks.map((chunk) => `data: ${JSON.stringify(chunk)}\n\n`).join("") +
    "data: [DONE]\n\n"
  );
}

async function installNotificationSpy(
  page: Page,
  initialPermission: NotificationPermission = "default",
): Promise<void> {
  await page.addInitScript((initial) => {
    let permission = initial;
    const sent: Array<{
      body?: string | undefined;
      tag?: string | undefined;
      title: string;
    }> = [];
    const globalWindow = window as unknown as {
      __notificationsSent: typeof sent;
      __setVisibility: (_state: DocumentVisibilityState) => void;
    };
    globalWindow.__notificationsSent = sent;
    globalWindow.__setVisibility = (state: DocumentVisibilityState) => {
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

test.describe("coach reply notifications (#222)", () => {
  test("asks for permission and fires a browser notification when a reply completes while the tab is hidden", async ({
    page,
  }) => {
    await installNotificationSpy(page, "default");
    await mockAuthenticatedSession(page);

    let replyPersisted = false;
    let chatRequests = 0;
    let releaseChat!: () => void;
    const chatReleaseGate = new Promise<void>((resolve) => {
      releaseChat = resolve;
    });

    await page.route("**/api/chat/thread**", async (route) => {
      const messages = replyPersisted
        ? [
            {
              attachments: [],
              created_at: "2026-07-10T00:00:00Z",
              id: "user-1",
              metadata: {},
              parts: [{ text: "I finished my intervals.", type: "text" }],
              role: "user",
              thread_id: "thread-1",
              user_id: "athlete-1",
            },
            {
              attachments: [],
              created_at: "2026-07-10T00:00:05Z",
              id: "assistant-notify-1",
              metadata: {},
              parts: [{ text: ASSISTANT_REPLY, type: "text" }],
              role: "assistant",
              thread_id: "thread-1",
              user_id: "athlete-1",
            },
          ]
        : [];
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          athlete_profile: {
            display_name: "Test Athlete",
            primary_sport: "running",
          },
          attachments_enabled: true,
          has_more: false,
          next_cursor: null,
          profile_complete: true,
          thread: {
            created_at: "2026-07-10T00:00:00Z",
            id: "thread-1",
            messages,
            state: {},
            updated_at: "2026-07-10T00:00:00Z",
            user_id: "athlete-1",
          },
        }),
      });
    });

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

    await page.goto("/");

    // Prompt appears when permission is default.
    const prompt = page.getByTestId("notification-prompt");
    await expect(prompt).toBeVisible();
    await prompt.getByRole("button", { name: "Enable" }).click();
    await expect(prompt).toHaveCount(0);

    // Send a message, wait for the chat request to start, then switch away from
    // the tab before the reply completes.
    await page.locator("textarea").fill("I finished my intervals.");
    await page.getByRole("button", { name: "Send" }).click();
    await expect.poll(() => chatRequests).toBe(1);

    await page.evaluate(() => {
      (
        window as unknown as {
          __setVisibility: (_state: DocumentVisibilityState) => void;
        }
      ).__setVisibility("hidden");
    });

    releaseChat();

    await expect(page.getByText(ASSISTANT_REPLY)).toBeVisible();
    await expect
      .poll(() =>
        page.evaluate(
          () =>
            (
              window as unknown as {
                __notificationsSent: Array<{ body?: string; title: string }>;
              }
            ).__notificationsSent,
        ),
      )
      .toEqual([
        {
          body: ASSISTANT_REPLY,
          tag: "coach-reply",
          title: "Coach Arden",
        },
      ]);
  });

  test("shows an in-app toast when the reply finishes after navigating to the calendar", async ({
    page,
  }) => {
    await installNotificationSpy(page, "granted");
    await mockAuthenticatedSession(page);

    let activeLease = false;
    let chatRequests = 0;

    await page.route("**/api/calendar**", (route) =>
      route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          activities: [],
          end: "2026-08-30",
          planned_workouts: [],
          start: "2026-05-18",
        }),
      }),
    );
    await page.route("**/api/chat/model-state/lease", (route) =>
      route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          expires_at: activeLease ? "2026-07-10T00:01:00Z" : null,
          in_flight: activeLease,
        }),
      }),
    );
    await page.route("**/api/chat", async () => {
      chatRequests += 1;
      activeLease = true;
      // Keep the response open until navigation unmounts chat.
      await new Promise(() => {});
    });

    await page.goto("/");
    await page.locator("textarea").fill("Plan my next week.");
    await page.getByRole("button", { name: "Send" }).click();
    await expect.poll(() => chatRequests).toBe(1);

    await page.getByTestId("chat-open-calendar").click();
    await expect(page).toHaveURL(/\/calendar$/);
    await expect(page.getByTestId("coach-reply-toast")).toHaveCount(0);

    // Backend finishes the turn while the athlete is still on /calendar.
    activeLease = false;

    const toast = page.getByTestId("coach-reply-toast");
    await expect(toast).toBeVisible();
    await expect(toast).toContainText("Coach Arden replied");

    await toast.getByRole("link", { name: "View chat" }).click();
    await expect(page).toHaveURL(/\/$/);
    await expect(page.getByTestId("coach-reply-toast")).toHaveCount(0);
  });
});
