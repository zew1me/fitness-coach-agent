// @vitest-environment jsdom

import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
} from "@testing-library/react";
import React, { type ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const navigationMocks = vi.hoisted(() => ({
  pathname: "/",
}));

vi.mock("next/navigation", () => ({
  usePathname: (): string => navigationMocks.pathname,
}));

import { AccountMenuButton } from "../../components/account-menu";
import {
  NotificationPromptBanner,
  NotificationsProvider,
  useNotifications,
} from "../../components/notifications-provider";
import {
  NOTIFICATION_PREFERENCE_STORAGE_KEY,
  NOTIFICATION_PROMPT_DISMISSED_STORAGE_KEY,
} from "../../lib/notifications";

import { createLocalStorageMock } from "./test-utils";

const localStorageMock = createLocalStorageMock();

type CreatedNotification = {
  body: string | undefined;
  close: ReturnType<typeof vi.fn>;
  onclick: (() => void) | null;
  title: string;
};

let createdNotifications: CreatedNotification[] = [];
let mockPermission: NotificationPermission = "default";
let requestPermissionMock: ReturnType<typeof vi.fn>;

function installMockNotification(initial: NotificationPermission): void {
  mockPermission = initial;
  createdNotifications = [];
  requestPermissionMock = vi.fn(() => Promise.resolve(mockPermission));

  class MockNotification {
    static get permission(): NotificationPermission {
      return mockPermission;
    }

    static requestPermission = requestPermissionMock;

    close = vi.fn();
    onclick: (() => void) | null = null;

    constructor(title: string, options?: NotificationOptions) {
      const record: CreatedNotification = {
        body: options?.body,
        close: this.close,
        onclick: null,
        title,
      };
      Object.defineProperty(this, "onclick", {
        get: () => record.onclick,
        set: (fn: (() => void) | null) => {
          record.onclick = fn;
        },
      });
      createdNotifications.push(record);
    }
  }

  Object.defineProperty(globalThis, "Notification", {
    configurable: true,
    value: MockNotification,
    writable: true,
  });
}

function setVisibility(state: DocumentVisibilityState): void {
  Object.defineProperty(document, "visibilityState", {
    configurable: true,
    value: state,
  });
}

function Harness(): ReactNode {
  const { notifyCoachReply, requestPermission } = useNotifications();
  return (
    <div>
      <NotificationPromptBanner />
      <AccountMenuButton onOpenProfile={() => {}} profile={null} />
      <button
        onClick={() =>
          notifyCoachReply({ preview: "Tempo intervals look sharp." })
        }
        type="button"
      >
        Trigger reply
      </button>
      <button
        onClick={() => {
          void requestPermission();
        }}
        type="button"
      >
        Request permission only
      </button>
    </div>
  );
}

describe("NotificationsProvider", () => {
  const originalNotification = globalThis.Notification;

  beforeEach(() => {
    // Components use the classic JSX runtime under vitest and reference a global
    // `React`, so this stub is required.
    vi.stubGlobal("React", React);
    vi.stubGlobal("localStorage", localStorageMock);
    localStorageMock.clear();
    Object.defineProperty(window, "matchMedia", {
      configurable: true,
      value: vi.fn(() => ({
        addEventListener: vi.fn(),
        matches: false,
        removeEventListener: vi.fn(),
      })),
      writable: true,
    });
    navigationMocks.pathname = "/";
    setVisibility("visible");
    installMockNotification("default");
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
    setVisibility("visible");
    Object.defineProperty(globalThis, "Notification", {
      configurable: true,
      value: originalNotification,
      writable: true,
    });
  });

  it("shows the prompt when permission is default and hides it on dismiss", () => {
    render(
      <NotificationsProvider>
        <Harness />
      </NotificationsProvider>,
    );

    expect(screen.getByTestId("notification-prompt")).not.toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Not now" }));
    expect(screen.queryByTestId("notification-prompt")).toBeNull();
  });

  it("requests permission when Enable is clicked and notifies when tab is hidden", async () => {
    requestPermissionMock.mockImplementation(() => {
      mockPermission = "granted";
      return Promise.resolve("granted");
    });

    render(
      <NotificationsProvider>
        <Harness />
      </NotificationsProvider>,
    );

    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Enable" }));
      await Promise.resolve();
    });

    expect(requestPermissionMock).toHaveBeenCalledOnce();
    expect(screen.queryByTestId("notification-prompt")).toBeNull();

    // Visible on chat page: no notification or toast.
    fireEvent.click(screen.getByRole("button", { name: "Trigger reply" }));
    expect(createdNotifications).toHaveLength(0);
    expect(screen.queryByTestId("coach-reply-toast")).toBeNull();

    // Hidden tab: fires browser notification with reply preview.
    setVisibility("hidden");
    fireEvent.click(screen.getByRole("button", { name: "Trigger reply" }));
    expect(createdNotifications).toHaveLength(1);
    expect(createdNotifications[0]?.title).toBe("Coach Arden");
    expect(createdNotifications[0]?.body).toBe("Tempo intervals look sharp.");
  });

  it("shows an in-app toast when on another route and clears it on return to chat", () => {
    installMockNotification("granted");
    navigationMocks.pathname = "/calendar";

    const { rerender } = render(
      <NotificationsProvider>
        <Harness />
      </NotificationsProvider>,
    );

    fireEvent.click(screen.getByRole("button", { name: "Trigger reply" }));
    const toast = screen.getByTestId("coach-reply-toast");
    expect(toast.textContent).toContain("Coach Arden replied");
    expect(toast.textContent).toContain("Tempo intervals look sharp.");

    navigationMocks.pathname = "/";
    rerender(
      <NotificationsProvider>
        <Harness />
      </NotificationsProvider>,
    );
    expect(screen.queryByTestId("coach-reply-toast")).toBeNull();
  });

  it("lets the user toggle notifications off in the account menu", () => {
    installMockNotification("granted");
    setVisibility("hidden");

    render(
      <NotificationsProvider>
        <Harness />
      </NotificationsProvider>,
    );

    fireEvent.click(screen.getByRole("button", { name: "Account menu" }));
    const toggle = screen.getByRole("menuitemcheckbox", {
      name: "Notifications: On",
    });
    fireEvent.click(toggle);

    expect(
      screen.getByRole("menuitemcheckbox", { name: "Notifications: Off" }),
    ).not.toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Trigger reply" }));
    expect(createdNotifications).toHaveLength(0);
  });

  it("focuses the window and routes to chat when clicking a browser notification from another page", () => {
    installMockNotification("granted");
    navigationMocks.pathname = "/calendar";
    setVisibility("hidden");
    const focusSpy = vi.spyOn(window, "focus").mockImplementation(() => {});
    const navigateSpy = vi.fn();

    render(
      <NotificationsProvider onNavigateToChat={navigateSpy}>
        <Harness />
      </NotificationsProvider>,
    );

    fireEvent.click(screen.getByRole("button", { name: "Trigger reply" }));
    expect(createdNotifications).toHaveLength(1);
    createdNotifications[0]?.onclick?.();

    expect(focusSpy).toHaveBeenCalledOnce();
    expect(navigateSpy).toHaveBeenCalledOnce();
    expect(createdNotifications[0]?.close).toHaveBeenCalledOnce();
  });

  it("syncs preference changes from another tab via storage events", () => {
    installMockNotification("granted");
    setVisibility("hidden");

    render(
      <NotificationsProvider>
        <Harness />
      </NotificationsProvider>,
    );

    act(() => {
      localStorage.setItem(NOTIFICATION_PREFERENCE_STORAGE_KEY, "disabled");
      window.dispatchEvent(
        new StorageEvent("storage", {
          key: NOTIFICATION_PREFERENCE_STORAGE_KEY,
          newValue: "disabled",
        }),
      );
    });

    fireEvent.click(screen.getByRole("button", { name: "Trigger reply" }));
    expect(createdNotifications).toHaveLength(0);
  });

  it("preserves an in-memory opt-out on focus when localStorage is unreadable", () => {
    installMockNotification("granted");
    setVisibility("hidden");
    const getItemSpy = vi
      .spyOn(localStorageMock, "getItem")
      .mockImplementation(() => {
        throw new Error("storage blocked");
      });

    render(
      <NotificationsProvider>
        <Harness />
      </NotificationsProvider>,
    );

    fireEvent.click(screen.getByRole("button", { name: "Account menu" }));
    fireEvent.click(
      screen.getByRole("menuitemcheckbox", { name: "Notifications: On" }),
    );
    expect(
      screen.getByRole("menuitemcheckbox", { name: "Notifications: Off" }),
    ).not.toBeNull();

    act(() => {
      window.dispatchEvent(new Event("focus"));
    });

    fireEvent.click(screen.getByRole("button", { name: "Trigger reply" }));
    expect(createdNotifications).toHaveLength(0);
    getItemSpy.mockRestore();
  });

  it.each([null, "enabled"])(
    "keeps a failed opt-out when the readable stored preference is %s",
    (storedPreference) => {
      installMockNotification("granted");
      setVisibility("hidden");
      if (storedPreference !== null) {
        localStorage.setItem(
          NOTIFICATION_PREFERENCE_STORAGE_KEY,
          storedPreference,
        );
      }
      const setItemSpy = vi
        .spyOn(localStorageMock, "setItem")
        .mockImplementation(() => {
          throw new Error("storage quota exceeded");
        });

      render(
        <NotificationsProvider>
          <Harness />
        </NotificationsProvider>,
      );
      fireEvent.click(screen.getByRole("button", { name: "Account menu" }));
      fireEvent.click(
        screen.getByRole("menuitemcheckbox", { name: "Notifications: On" }),
      );
      act(() => {
        window.dispatchEvent(new Event("focus"));
      });

      expect(
        screen.getByRole("menuitemcheckbox", { name: "Notifications: Off" }),
      ).not.toBeNull();
      fireEvent.click(screen.getByRole("button", { name: "Trigger reply" }));
      expect(createdNotifications).toHaveLength(0);

      // Once a new local choice is saved, changes from other tabs work again.
      setItemSpy.mockRestore();
      fireEvent.click(
        screen.getByRole("menuitemcheckbox", { name: "Notifications: Off" }),
      );
      expect(localStorage.getItem(NOTIFICATION_PREFERENCE_STORAGE_KEY)).toBe(
        "enabled",
      );
      act(() => {
        localStorage.setItem(NOTIFICATION_PREFERENCE_STORAGE_KEY, "disabled");
        window.dispatchEvent(
          new StorageEvent("storage", {
            key: NOTIFICATION_PREFERENCE_STORAGE_KEY,
            newValue: "disabled",
          }),
        );
      });
      expect(
        screen.getByRole("menuitemcheckbox", { name: "Notifications: Off" }),
      ).not.toBeNull();
    },
  );

  it("keeps a prompt dismissed when the write fails but storage remains readable", () => {
    vi.spyOn(localStorageMock, "setItem").mockImplementationOnce(() => {
      throw new Error("storage quota exceeded");
    });
    render(
      <NotificationsProvider>
        <Harness />
      </NotificationsProvider>,
    );
    fireEvent.click(screen.getByRole("button", { name: "Not now" }));
    expect(
      localStorage.getItem(NOTIFICATION_PROMPT_DISMISSED_STORAGE_KEY),
    ).toBeNull();

    act(() => {
      document.dispatchEvent(new Event("visibilitychange"));
    });
    expect(screen.queryByTestId("notification-prompt")).toBeNull();
  });

  it("preserves an existing coach-reply opt-out when permission is requested for reminders", async () => {
    localStorage.setItem(NOTIFICATION_PREFERENCE_STORAGE_KEY, "disabled");
    setVisibility("hidden");
    requestPermissionMock.mockImplementation(() => {
      mockPermission = "granted";
      return Promise.resolve("granted");
    });

    render(
      <NotificationsProvider>
        <Harness />
      </NotificationsProvider>,
    );

    await act(async () => {
      fireEvent.click(
        screen.getByRole("button", { name: "Request permission only" }),
      );
      await Promise.resolve();
    });

    expect(requestPermissionMock).toHaveBeenCalledOnce();
    expect(localStorage.getItem(NOTIFICATION_PREFERENCE_STORAGE_KEY)).toBe(
      "disabled",
    );

    fireEvent.click(screen.getByRole("button", { name: "Account menu" }));
    expect(
      screen.getByRole("menuitemcheckbox", { name: "Notifications: Off" }),
    ).not.toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Trigger reply" }));
    expect(createdNotifications).toHaveLength(0);
  });

  it.each(["timeout", "pageshow"])(
    "unlocks a stalled logout on %s",
    async (recovery) => {
      vi.useFakeTimers();
      Object.defineProperty(window, "PushManager", {
        configurable: true,
        value: class {},
      });
      Object.defineProperty(navigator, "serviceWorker", {
        configurable: true,
        value: { getRegistration: vi.fn(() => Promise.resolve(undefined)) },
      });
      const submit = vi
        .spyOn(HTMLFormElement.prototype, "submit")
        .mockImplementation(() => {});
      try {
        render(
          <NotificationsProvider>
            <Harness />
          </NotificationsProvider>,
        );
        fireEvent.click(screen.getByRole("button", { name: "Account menu" }));
        const form = screen
          .getByRole("menuitem", { name: "Sign out" })
          .closest("form")!;
        await act(async () => {
          fireEvent.submit(form);
          fireEvent.submit(form);
          await Promise.resolve();
          await Promise.resolve();
          await Promise.resolve();
        });
        expect(submit).toHaveBeenCalledOnce();
        expect(
          (
            screen.getByRole("menuitem", {
              name: "Signing out…",
            }) as HTMLButtonElement
          ).disabled,
        ).toBe(true);
        if (recovery === "timeout") {
          act(() => {
            vi.advanceTimersByTime(15_000);
          });
        } else {
          act(() => {
            window.dispatchEvent(
              new PageTransitionEvent("pageshow", { persisted: true }),
            );
          });
        }
        expect(
          (
            screen.getByRole("menuitem", {
              name: "Sign out",
            }) as HTMLButtonElement
          ).disabled,
        ).toBe(false);
        fireEvent.click(screen.getByRole("button", { name: "Account menu" }));
        expect(screen.queryByRole("menuitem", { name: "Sign out" })).toBeNull();
      } finally {
        vi.useRealTimers();
        Reflect.deleteProperty(window, "PushManager");
        Reflect.deleteProperty(navigator, "serviceWorker");
      }
    },
  );

  it("unsubscribes browser push and includes push_endpoint when signing out", async () => {
    const unsubscribe = vi.fn(() => Promise.resolve(true));
    const getRegistration = vi.fn(() =>
      Promise.resolve({
        pushManager: {
          getSubscription: vi.fn(() =>
            Promise.resolve({
              endpoint: "https://fcm.googleapis.com/fcm/send/shared-browser",
              unsubscribe,
            }),
          ),
        },
      }),
    );
    Object.defineProperty(window, "PushManager", {
      configurable: true,
      value: class {},
      writable: true,
    });
    Object.defineProperty(navigator, "serviceWorker", {
      configurable: true,
      value: { getRegistration },
      writable: true,
    });
    const submitSpy = vi
      .spyOn(HTMLFormElement.prototype, "submit")
      .mockImplementation(() => {});

    try {
      render(
        <NotificationsProvider>
          <Harness />
        </NotificationsProvider>,
      );

      fireEvent.click(screen.getByRole("button", { name: "Account menu" }));
      const signOutButton = screen.getByRole("menuitem", { name: "Sign out" });
      const form = signOutButton.closest("form");
      expect(form).not.toBeNull();

      await act(async () => {
        fireEvent.submit(form as HTMLFormElement);
        // Clicking the account menu toggle while signing out must not unmount the form.
        fireEvent.click(screen.getByRole("button", { name: "Account menu" }));
        await Promise.resolve();
        await Promise.resolve();
      });

      expect(getRegistration).toHaveBeenCalledWith("/");
      expect(unsubscribe).toHaveBeenCalledOnce();
      expect(submitSpy).toHaveBeenCalledOnce();
      expect(form?.isConnected).toBe(true);
      const hidden = (form as HTMLFormElement).elements.namedItem(
        "push_endpoint",
      ) as HTMLInputElement;
      expect(hidden.value).toBe(
        "https://fcm.googleapis.com/fcm/send/shared-browser",
      );
    } finally {
      submitSpy.mockRestore();
      Reflect.deleteProperty(window, "PushManager");
      Reflect.deleteProperty(navigator, "serviceWorker");
    }
  });
});
