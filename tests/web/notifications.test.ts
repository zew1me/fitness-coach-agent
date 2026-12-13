// @vitest-environment jsdom

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  extractAssistantReplyPreview,
  getNotificationPermission,
  isNotificationsEnabled,
  isNotificationSupported,
  latestAssistantMessage,
  NOTIFICATION_PREFERENCE_STORAGE_KEY,
  NOTIFICATION_PROMPT_DISMISSED_STORAGE_KEY,
  readNotificationPreference,
  readNotificationPromptDismissed,
  shouldShowNotificationPrompt,
  showBrowserNotification,
  writeNotificationPreference,
  writeNotificationPromptDismissed,
} from "../../lib/notifications";
import type { ChatMessage } from "../../lib/types";

import { createLocalStorageMock } from "./test-utils";

const localStorageMock = createLocalStorageMock();

function makeMessage(
  id: string,
  role: "assistant" | "user",
  text: string,
): ChatMessage {
  return {
    attachments: [],
    created_at: "2026-12-13T12:00:00Z",
    id,
    metadata: {},
    parts: [{ type: "text", text }],
    role,
    thread_id: "thread-1",
    user_id: "athlete-1",
  };
}

describe("lib/notifications", () => {
  const originalNotification = globalThis.Notification;

  beforeEach(() => {
    vi.stubGlobal("localStorage", localStorageMock);
    localStorageMock.clear();
  });

  afterEach(() => {
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
    Object.defineProperty(globalThis, "Notification", {
      configurable: true,
      value: originalNotification,
      writable: true,
    });
  });

  it("reports unsupported when Notification API is unavailable", () => {
    Object.defineProperty(globalThis, "Notification", {
      configurable: true,
      value: undefined,
      writable: true,
    });
    expect(isNotificationSupported()).toBe(false);
    expect(getNotificationPermission()).toBe("unsupported");
  });

  it("reads and writes preference and prompt dismissal in localStorage", () => {
    expect(readNotificationPreference()).toBeNull();
    expect(readNotificationPromptDismissed()).toBe(false);

    writeNotificationPreference("enabled");
    expect(localStorage.getItem(NOTIFICATION_PREFERENCE_STORAGE_KEY)).toBe(
      "enabled",
    );
    expect(readNotificationPreference()).toBe("enabled");

    writeNotificationPreference("disabled");
    expect(readNotificationPreference()).toBe("disabled");

    writeNotificationPromptDismissed();
    expect(
      localStorage.getItem(NOTIFICATION_PROMPT_DISMISSED_STORAGE_KEY),
    ).toBe("true");
    expect(readNotificationPromptDismissed()).toBe(true);
  });

  it("computes enabled and prompt visibility states accurately", () => {
    expect(isNotificationsEnabled("granted", null)).toBe(true);
    expect(isNotificationsEnabled("granted", "enabled")).toBe(true);
    expect(isNotificationsEnabled("granted", "disabled")).toBe(false);
    expect(isNotificationsEnabled("default", "enabled")).toBe(false);
    expect(isNotificationsEnabled("denied", "enabled")).toBe(false);
    expect(isNotificationsEnabled("unsupported", "enabled")).toBe(false);

    expect(shouldShowNotificationPrompt("default", null, false)).toBe(true);
    expect(shouldShowNotificationPrompt("default", null, true)).toBe(false);
    expect(shouldShowNotificationPrompt("default", "disabled", false)).toBe(
      false,
    );
    expect(shouldShowNotificationPrompt("granted", null, false)).toBe(false);
    expect(shouldShowNotificationPrompt("denied", null, false)).toBe(false);
    expect(shouldShowNotificationPrompt("unsupported", null, false)).toBe(
      false,
    );
  });

  it("finds the latest assistant message and truncates long previews cleanly", () => {
    const messages = [
      makeMessage("m1", "assistant", "Welcome!"),
      makeMessage("m2", "user", "How was my ride?"),
      makeMessage("m3", "assistant", "Great   aerobic\n\nsession today!"),
      makeMessage("m4", "user", "Thanks"),
    ];
    const latest = latestAssistantMessage(messages);
    expect(latest?.id).toBe("m3");
    expect(extractAssistantReplyPreview(latest)).toBe(
      "Great aerobic session today!",
    );

    const longText = "a".repeat(200);
    const preview = extractAssistantReplyPreview(
      makeMessage("m5", "assistant", longText),
    );
    expect(preview).toBe(`${"a".repeat(139)}…`);
    expect(extractAssistantReplyPreview(null)).toBeUndefined();
  });

  it("creates a browser notification and focuses/closes on click", () => {
    const closeSpy = vi.fn();
    const focusSpy = vi.spyOn(window, "focus").mockImplementation(() => {});
    const onClick = vi.fn();
    let createdOptions: NotificationOptions | undefined;
    let createdTitle = "";
    const created: Array<{
      close: () => void;
      onclick: (() => void) | null;
    }> = [];

    class MockNotification {
      static permission: NotificationPermission = "granted";
      onclick: (() => void) | null = null;
      close = closeSpy;

      constructor(title: string, options?: NotificationOptions) {
        createdTitle = title;
        createdOptions = options;
        created.push(this);
      }
    }

    Object.defineProperty(globalThis, "Notification", {
      configurable: true,
      value: MockNotification,
      writable: true,
    });

    const notification = showBrowserNotification({
      body: "Nice tempo run!",
      onClick,
      tag: "coach-reply",
      title: "Coach Arden",
    });

    expect(notification).not.toBeNull();
    expect(createdTitle).toBe("Coach Arden");
    expect(createdOptions).toEqual({
      body: "Nice tempo run!",
      icon: "/brand/coach-arden-logo.svg",
      tag: "coach-reply",
    });

    created[0]?.onclick?.();
    expect(focusSpy).toHaveBeenCalledOnce();
    expect(onClick).toHaveBeenCalledOnce();
    expect(closeSpy).toHaveBeenCalledOnce();
  });

  it("returns null gracefully when browser rejects Notification constructor", () => {
    class ThrowingNotification {
      static permission: NotificationPermission = "granted";
      constructor() {
        throw new TypeError("Illegal constructor");
      }
    }

    Object.defineProperty(globalThis, "Notification", {
      configurable: true,
      value: ThrowingNotification,
      writable: true,
    });

    expect(
      showBrowserNotification({ body: "Reply", title: "Coach Arden" }),
    ).toBeNull();
  });
});
