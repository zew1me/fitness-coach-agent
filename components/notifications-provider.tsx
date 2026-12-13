"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";
import {
  createContext,
  type ReactNode,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
  useSyncExternalStore,
} from "react";

import {
  getNotificationPermission,
  isNotificationsEnabled,
  isNotificationSupported,
  type NotificationPermissionState,
  type NotificationPreference,
  readNotificationPreference,
  readNotificationPromptDismissed,
  shouldShowNotificationPrompt,
  showBrowserNotification,
  writeNotificationPreference,
  writeNotificationPromptDismissed,
} from "../lib/notifications";
import { siteConfig } from "../lib/site";

import styles from "./notifications.module.css";

type CoachReplyToastState = {
  body: string;
  id: number;
  title: string;
};

export type NotifyCoachReplyOptions = {
  preview?: string | undefined;
};

export type NotificationsContextValue = {
  disable: () => void;
  dismissPrompt: () => void;
  enabled: boolean;
  notifyCoachReply: (_options?: NotifyCoachReplyOptions) => void;
  permission: NotificationPermissionState;
  requestEnable: () => Promise<NotificationPermissionState>;
  showPrompt: boolean;
};

const FALLBACK_CONTEXT: NotificationsContextValue = {
  disable: (): void => {},
  dismissPrompt: (): void => {},
  enabled: false,
  notifyCoachReply: (): void => {},
  permission: "unsupported",
  requestEnable: (): Promise<NotificationPermissionState> =>
    Promise.resolve("unsupported"),
  showPrompt: false,
};

function isDocumentHidden(): boolean {
  return (
    typeof document !== "undefined" && document.visibilityState !== "visible"
  );
}

function notificationBodyFor(preview?: string): string {
  const trimmed = preview?.trim();
  return trimmed && trimmed.length > 0 ? trimmed : "Your coach replied.";
}

const NotificationsContext =
  createContext<NotificationsContextValue>(FALLBACK_CONTEXT);

function BellIcon(): ReactNode {
  return (
    <svg aria-hidden="true" className={styles.bellIcon} viewBox="0 0 24 24">
      <path
        d="M15 17H5.5a1 1 0 0 1-.8-1.6l1.3-1.73V10a6 6 0 1 1 12 0v3.67l1.3 1.73a1 1 0 0 1-.8 1.6H15Zm0 0a3 3 0 0 1-6 0"
        fill="none"
        stroke="currentColor"
        strokeLinecap="round"
        strokeLinejoin="round"
        strokeWidth="1.8"
      />
    </svg>
  );
}

function CoachReplyToast({
  toast,
  onDismiss,
}: Readonly<{
  toast: CoachReplyToastState;
  onDismiss: () => void;
}>): ReactNode {
  return (
    <div
      aria-live="polite"
      className={styles.toastRegion}
      data-testid="coach-reply-toast"
      role="status"
    >
      <div className={styles.toastCard}>
        <BellIcon />
        <div className={styles.toastBody}>
          <p className={styles.toastTitle}>{toast.title}</p>
          <p className={styles.toastMessage}>{toast.body}</p>
          <div className={styles.toastFooter}>
            <Link className={styles.toastAction} href="/" onClick={onDismiss}>
              View chat
            </Link>
          </div>
        </div>
        <button
          aria-label="Dismiss notification"
          className={styles.toastClose}
          onClick={onDismiss}
          type="button"
        >
          ×
        </button>
      </div>
    </div>
  );
}

export function NotificationPromptBanner(): ReactNode {
  const { dismissPrompt, requestEnable, showPrompt } = useNotifications();
  if (!showPrompt) return null;

  return (
    <div
      aria-label="Enable notifications"
      className={styles.promptBanner}
      data-testid="notification-prompt"
      role="region"
    >
      <div className={styles.promptContent}>
        <BellIcon />
        <p className={styles.promptText}>
          Get notified when {siteConfig.appName} replies while you&apos;re in
          another tab or page.
        </p>
      </div>
      <div className={styles.promptActions}>
        <button
          className={styles.enableButton}
          onClick={() => {
            void requestEnable();
          }}
          type="button"
        >
          Enable
        </button>
        <button
          className={styles.dismissButton}
          onClick={dismissPrompt}
          type="button"
        >
          Not now
        </button>
      </div>
    </div>
  );
}

type NotificationsProviderProps = Readonly<{
  children: ReactNode;
  onNavigateToChat?: () => void;
}>;

function defaultNavigateToChat(): void {
  window.location.assign("/");
}

function emptySubscribe(): () => void {
  return () => {};
}

export function NotificationsProvider({
  children,
  onNavigateToChat = defaultNavigateToChat,
}: NotificationsProviderProps): ReactNode {
  const pathname: string | null = usePathname();
  const hydrated = useSyncExternalStore(
    emptySubscribe,
    () => true,
    () => false,
  );
  const [permission, setPermission] = useState<NotificationPermissionState>(
    getNotificationPermission,
  );
  const [preference, setPreference] = useState<NotificationPreference>(
    () => readNotificationPreference() ?? null,
  );
  const [promptDismissed, setPromptDismissed] = useState<boolean>(
    () => readNotificationPromptDismissed() ?? false,
  );
  const [toast, setToast] = useState<CoachReplyToastState | null>(null);
  const toastIdRef = useRef(0);
  const pathnameRef = useRef<string | null>(pathname);
  const preferenceRef = useRef<NotificationPreference>(preference);

  const enabled = isNotificationsEnabled(permission, preference);
  const enabledRef = useRef(enabled);

  useEffect(() => {
    pathnameRef.current = pathname;
    preferenceRef.current = preference;
    enabledRef.current = enabled;
  }, [enabled, pathname, preference]);

  useEffect(() => {
    const syncState = (): void => {
      const nextPermission = getNotificationPermission();
      const storedPreference = readNotificationPreference();
      const storedDismissed = readNotificationPromptDismissed();
      const nextPreference =
        storedPreference === undefined
          ? preferenceRef.current
          : storedPreference;
      setPermission(nextPermission);
      if (storedPreference !== undefined) {
        setPreference(storedPreference);
      }
      if (storedDismissed !== undefined) {
        setPromptDismissed(storedDismissed);
      }
      enabledRef.current = isNotificationsEnabled(
        nextPermission,
        nextPreference,
      );
      if (!enabledRef.current) {
        setToast(null);
      }
    };
    window.addEventListener("focus", syncState);
    window.addEventListener("storage", syncState);
    document.addEventListener("visibilitychange", syncState);
    return (): void => {
      window.removeEventListener("focus", syncState);
      window.removeEventListener("storage", syncState);
      document.removeEventListener("visibilitychange", syncState);
    };
  }, []);

  useEffect(() => {
    if (pathname === "/") {
      setToast(null);
    }
  }, [pathname]);

  const requestEnable =
    useCallback(async (): Promise<NotificationPermissionState> => {
      if (!isNotificationSupported()) {
        setPermission("unsupported");
        return "unsupported";
      }

      const current = Notification.permission;
      if (current === "granted") {
        writeNotificationPreference("enabled");
        writeNotificationPromptDismissed();
        setPermission("granted");
        setPreference("enabled");
        setPromptDismissed(true);
        return "granted";
      }

      if (current === "denied") {
        writeNotificationPreference("disabled");
        writeNotificationPromptDismissed();
        setPermission("denied");
        setPreference("disabled");
        setPromptDismissed(true);
        return "denied";
      }

      try {
        const result = await Notification.requestPermission();
        setPermission(result);
        if (result === "granted") {
          writeNotificationPreference("enabled");
          writeNotificationPromptDismissed();
          setPreference("enabled");
          setPromptDismissed(true);
        } else if (result === "denied") {
          writeNotificationPreference("disabled");
          writeNotificationPromptDismissed();
          setPreference("disabled");
          setPromptDismissed(true);
        }
        return result;
      } catch {
        const fallback = getNotificationPermission();
        setPermission(fallback);
        return fallback;
      }
    }, []);

  const disable = useCallback((): void => {
    writeNotificationPreference("disabled");
    writeNotificationPromptDismissed();
    setPreference("disabled");
    setPromptDismissed(true);
    setToast(null);
  }, []);

  const dismissPrompt = useCallback((): void => {
    writeNotificationPromptDismissed();
    setPromptDismissed(true);
  }, []);

  const notifyCoachReply = useCallback(
    (options?: NotifyCoachReplyOptions): void => {
      if (!enabledRef.current) return;

      const isTabHidden = isDocumentHidden();
      const isAwayFromChat =
        pathnameRef.current !== null && pathnameRef.current !== "/";
      if (!isTabHidden && !isAwayFromChat) return;

      const body = notificationBodyFor(options?.preview);
      if (isTabHidden) {
        showBrowserNotification({
          body,
          onClick: () => {
            if (pathnameRef.current !== null && pathnameRef.current !== "/") {
              onNavigateToChat();
            }
          },
          tag: "coach-reply",
          title: siteConfig.appName,
        });
      }
      if (isAwayFromChat) {
        toastIdRef.current += 1;
        setToast({
          body,
          id: toastIdRef.current,
          title: `${siteConfig.appName} replied`,
        });
      }
    },
    [onNavigateToChat],
  );

  const showPrompt =
    hydrated &&
    shouldShowNotificationPrompt(permission, preference, promptDismissed);

  const value = useMemo<NotificationsContextValue>(
    () => ({
      disable,
      dismissPrompt,
      enabled,
      notifyCoachReply,
      permission,
      requestEnable,
      showPrompt,
    }),
    [
      disable,
      dismissPrompt,
      enabled,
      notifyCoachReply,
      permission,
      requestEnable,
      showPrompt,
    ],
  );

  return (
    <NotificationsContext.Provider value={value}>
      {children}
      {toast !== null ? (
        <CoachReplyToast onDismiss={() => setToast(null)} toast={toast} />
      ) : null}
    </NotificationsContext.Provider>
  );
}

export function useNotifications(): NotificationsContextValue {
  return useContext(NotificationsContext);
}
