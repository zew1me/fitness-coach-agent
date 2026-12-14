import type { ChatMessage } from "./types";

export type NotificationPermissionState =
  | NotificationPermission
  | "unsupported";

export type NotificationPreference = "enabled" | "disabled" | null;

export const NOTIFICATION_PREFERENCE_STORAGE_KEY =
  "coach-notifications-preference";
export const NOTIFICATION_PROMPT_DISMISSED_STORAGE_KEY =
  "coach-notifications-prompt-dismissed";

const MAX_PREVIEW_LENGTH = 140;
const NOTIFICATION_ICON_URL = "/brand/coach-arden-logo.svg";

export function isNotificationSupported(): boolean {
  return typeof window !== "undefined" && typeof Notification !== "undefined";
}

export function getNotificationPermission(): NotificationPermissionState {
  if (!isNotificationSupported()) return "unsupported";
  return Notification.permission;
}

/**
 * Returns `"enabled"` or `"disabled"` when stored, `null` when absent, or
 * `undefined` when `localStorage` cannot be read (SSR, private browsing).
 */
export function readNotificationPreference():
  | NotificationPreference
  | undefined {
  try {
    const saved = localStorage.getItem(NOTIFICATION_PREFERENCE_STORAGE_KEY);
    if (saved === "enabled" || saved === "disabled") return saved;
    return null;
  } catch {
    return undefined;
  }
}

export function writeNotificationPreference(
  value: "enabled" | "disabled",
): boolean {
  try {
    localStorage.setItem(NOTIFICATION_PREFERENCE_STORAGE_KEY, value);
    return true;
  } catch {
    return false;
  }
}

/**
 * Returns whether the prompt was dismissed, or `undefined` when `localStorage`
 * cannot be read so callers can preserve in-memory state.
 */
export function readNotificationPromptDismissed(): boolean | undefined {
  try {
    return (
      localStorage.getItem(NOTIFICATION_PROMPT_DISMISSED_STORAGE_KEY) === "true"
    );
  } catch {
    return undefined;
  }
}

export function writeNotificationPromptDismissed(): boolean {
  try {
    localStorage.setItem(NOTIFICATION_PROMPT_DISMISSED_STORAGE_KEY, "true");
    return true;
  } catch {
    return false;
  }
}

export function isNotificationsEnabled(
  permission: NotificationPermissionState,
  preference: NotificationPreference,
): boolean {
  return permission === "granted" && preference !== "disabled";
}

export function shouldShowNotificationPrompt(
  permission: NotificationPermissionState,
  preference: NotificationPreference,
  promptDismissed: boolean,
): boolean {
  return (
    permission === "default" && preference !== "disabled" && !promptDismissed
  );
}

export function latestAssistantMessage(
  messages: readonly ChatMessage[],
): ChatMessage | null {
  for (let i = messages.length - 1; i >= 0; i -= 1) {
    const message = messages[i];
    if (message?.role === "assistant") return message;
  }
  return null;
}

export function extractAssistantReplyPreview(
  message: ChatMessage | null,
): string | undefined {
  if (message === null) return undefined;
  const text = message.parts
    .filter(
      (part): part is { text: string; type: "text" } =>
        part.type === "text" && typeof part["text"] === "string",
    )
    .map((part) => part.text)
    .join(" ")
    .replace(/\s+/g, " ")
    .trim();
  if (text.length === 0) return undefined;
  if (text.length <= MAX_PREVIEW_LENGTH) return text;
  return `${text.slice(0, MAX_PREVIEW_LENGTH - 1).trimEnd()}…`;
}

export function showBrowserNotification(options: {
  title: string;
  body: string;
  tag?: string;
  onClick?: () => void;
}): Notification | null {
  if (!isNotificationSupported() || Notification.permission !== "granted") {
    return null;
  }
  try {
    const notification = new Notification(options.title, {
      body: options.body,
      icon: NOTIFICATION_ICON_URL,
      ...(options.tag ? { tag: options.tag } : {}),
    });
    notification.onclick = (): void => {
      window.focus();
      options.onClick?.();
      notification.close();
    };
    return notification;
  } catch {
    // Some mobile WebViews expose Notification but reject direct construction.
    return null;
  }
}
