// @vitest-environment jsdom

import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

// vi.mock calls below are hoisted above these imports, so the component sees the fakes.
import { WorkoutReminderSettings } from "../../components/workout-reminder-settings";
import type { NotificationPreferences } from "../../lib/schemas";

const mocks = vi.hoisted(() => ({
  loadNotificationPreferences: vi.fn(),
  permission: "default" as NotificationPermission,
  pushSupported: true,
  registerPushSubscription: vi.fn(),
  requestPermission: vi.fn(),
  saveNotificationPreferences: vi.fn(),
  subscribeToPush: vi.fn(),
}));

vi.mock("../../lib/coach-api", () => ({
  loadNotificationPreferences: mocks.loadNotificationPreferences,
  registerPushSubscription: mocks.registerPushSubscription,
  saveNotificationPreferences: mocks.saveNotificationPreferences,
}));

vi.mock("../../lib/web-push", () => ({
  browserTimeZone: (): string => "Europe/Berlin",
  isPushSupported: (): boolean => mocks.pushSupported,
  subscribeToPush: mocks.subscribeToPush,
}));

vi.mock("../../components/notifications-provider", () => ({
  useNotifications: (): {
    permission: NotificationPermission;
    requestPermission: typeof mocks.requestPermission;
  } => ({
    permission: mocks.permission,
    requestPermission: mocks.requestPermission,
  }),
}));

const SUBSCRIPTION = {
  endpoint: "https://fcm.googleapis.com/fcm/send/abc",
  keys: { auth: "a".repeat(22), p256dh: "B".repeat(87) },
};

function preferences(
  overrides: Partial<NotificationPreferences> = {},
): NotificationPreferences {
  return {
    push_available: true,
    push_subscription_count: 0,
    time_zone: null,
    vapid_public_key: "BVapidPublicKey",
    workout_reminder_time: "07:00",
    workout_reminders_enabled: false,
    ...overrides,
  };
}

function installNotification(permission: NotificationPermission): void {
  mocks.permission = permission;
  vi.stubGlobal("Notification", {
    get permission(): NotificationPermission {
      return mocks.permission;
    },
  });
}

beforeEach(() => {
  vi.stubGlobal("React", React);
  mocks.pushSupported = true;
  installNotification("default");
  mocks.loadNotificationPreferences.mockResolvedValue(preferences());
  mocks.subscribeToPush.mockResolvedValue(SUBSCRIPTION);
  mocks.registerPushSubscription.mockResolvedValue(undefined);
  mocks.saveNotificationPreferences.mockImplementation(
    (update: {
      time_zone: string;
      workout_reminder_time: string;
      workout_reminders_enabled: boolean;
    }) =>
      Promise.resolve(
        preferences({
          push_subscription_count: 1,
          time_zone: update.time_zone,
          workout_reminder_time: update.workout_reminder_time,
          workout_reminders_enabled: update.workout_reminders_enabled,
        }),
      ),
  );
  mocks.requestPermission.mockImplementation(() => {
    mocks.permission = "granted";
    return Promise.resolve("granted");
  });
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  vi.unstubAllGlobals();
});

async function renderLoaded(userId = "athlete-1"): Promise<void> {
  render(<WorkoutReminderSettings userId={userId} />);
  await screen.findByRole("checkbox");
}

describe("WorkoutReminderSettings", () => {
  it("starts opted out at 07:00 in the browser's time zone", async () => {
    await renderLoaded();

    expect((screen.getByRole("checkbox") as HTMLInputElement).checked).toBe(
      false,
    );
    expect(
      (screen.getByLabelText("Reminder time") as HTMLInputElement).value,
    ).toBe("07:00");
    expect(screen.getByText("Times are in Europe/Berlin.")).toBeTruthy();
  });

  it("asks permission, subscribes, registers, then saves when turned on", async () => {
    await renderLoaded();

    fireEvent.click(screen.getByRole("checkbox"));
    fireEvent.change(screen.getByLabelText("Reminder time"), {
      target: { value: "06:30" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Save reminders" }));

    await screen.findByText(/At most one reminder a day, around 06:30/);
    expect(mocks.requestPermission).toHaveBeenCalledTimes(1);
    expect(mocks.subscribeToPush).toHaveBeenCalledWith("BVapidPublicKey");
    expect(mocks.registerPushSubscription).toHaveBeenCalledWith(
      SUBSCRIPTION,
      "Europe/Berlin",
      fetch,
      "athlete-1",
    );
    expect(mocks.saveNotificationPreferences).toHaveBeenCalledWith(
      {
        time_zone: "Europe/Berlin",
        workout_reminder_time: "06:30",
        workout_reminders_enabled: true,
      },
      fetch,
      "athlete-1",
    );
    const registered =
      mocks.registerPushSubscription.mock.invocationCallOrder[0] ?? 0;
    const saved =
      mocks.saveNotificationPreferences.mock.invocationCallOrder[0] ?? 0;
    expect(registered).toBeLessThan(saved);
  });

  it("does not ask again when permission is already granted", async () => {
    installNotification("granted");
    await renderLoaded();

    fireEvent.click(screen.getByRole("checkbox"));
    fireEvent.click(screen.getByRole("button", { name: "Save reminders" }));

    await screen.findByText(/At most one reminder a day/);
    expect(mocks.requestPermission).not.toHaveBeenCalled();
    expect(mocks.subscribeToPush).toHaveBeenCalledTimes(1);
  });

  it("keeps reminders off when permission is refused", async () => {
    mocks.requestPermission.mockImplementation(() => {
      mocks.permission = "denied";
      return Promise.resolve("denied");
    });
    await renderLoaded();

    fireEvent.click(screen.getByRole("checkbox"));
    fireEvent.click(screen.getByRole("button", { name: "Save reminders" }));

    await screen.findByText(/Notifications are blocked for this site/);
    expect(mocks.subscribeToPush).not.toHaveBeenCalled();
    expect(mocks.saveNotificationPreferences).not.toHaveBeenCalled();
  });

  it("turns reminders off without touching notification permission", async () => {
    installNotification("granted");
    mocks.loadNotificationPreferences.mockResolvedValue(
      preferences({
        push_subscription_count: 1,
        time_zone: "Europe/Berlin",
        workout_reminders_enabled: true,
      }),
    );
    await renderLoaded();

    fireEvent.click(screen.getByRole("checkbox"));
    fireEvent.click(screen.getByRole("button", { name: "Save reminders" }));

    await screen.findByText("Workout reminders are off.");
    expect(mocks.requestPermission).not.toHaveBeenCalled();
    expect(mocks.subscribeToPush).not.toHaveBeenCalled();
    expect(mocks.saveNotificationPreferences).toHaveBeenCalledWith(
      {
        time_zone: "Europe/Berlin",
        workout_reminder_time: "07:00",
        workout_reminders_enabled: false,
      },
      fetch,
      "athlete-1",
    );
  });

  it("shows why saving failed", async () => {
    installNotification("granted");
    mocks.registerPushSubscription.mockRejectedValue(
      new Error("Invalid push subscription keys."),
    );
    await renderLoaded();

    fireEvent.click(screen.getByRole("checkbox"));
    fireEvent.click(screen.getByRole("button", { name: "Save reminders" }));

    await screen.findByText("Invalid push subscription keys.");
    expect(mocks.saveNotificationPreferences).not.toHaveBeenCalled();
  });

  it("points out a stored time zone that differs from this browser's", async () => {
    mocks.loadNotificationPreferences.mockResolvedValue(
      preferences({
        push_subscription_count: 1,
        time_zone: "America/New_York",
        workout_reminders_enabled: true,
      }),
    );
    await renderLoaded();

    expect(
      screen.getByText(
        "Reminders currently follow America/New_York. Save to switch to Europe/Berlin.",
      ),
    ).toBeTruthy();
  });

  it("asks to re-register when reminders are on but no browser is left", async () => {
    mocks.loadNotificationPreferences.mockResolvedValue(
      preferences({
        push_subscription_count: 0,
        time_zone: "Europe/Berlin",
        workout_reminders_enabled: true,
      }),
    );
    await renderLoaded();

    expect(
      screen.getByText(/No browser is registered for reminders right now/),
    ).toBeTruthy();
  });

  it("stays hidden when the server has no Web Push keys and reminders are off", async () => {
    mocks.loadNotificationPreferences.mockResolvedValue(
      preferences({ push_available: false, vapid_public_key: null }),
    );
    const { container } = render(
      <WorkoutReminderSettings userId="athlete-1" />,
    );

    await waitFor(() => {
      expect(mocks.loadNotificationPreferences).toHaveBeenCalled();
      expect(container.textContent).toBe("");
    });
  });

  it("keeps opting out available when server Web Push keys are unavailable", async () => {
    mocks.loadNotificationPreferences.mockResolvedValue(
      preferences({
        push_available: false,
        push_subscription_count: 1,
        time_zone: "Europe/Berlin",
        vapid_public_key: null,
        workout_reminders_enabled: true,
      }),
    );
    mocks.saveNotificationPreferences.mockResolvedValue(
      preferences({
        push_available: false,
        push_subscription_count: 1,
        time_zone: "Europe/Berlin",
        vapid_public_key: null,
        workout_reminders_enabled: false,
      }),
    );

    render(<WorkoutReminderSettings userId="athlete-1" />);

    const turnOff = await screen.findByRole("button", {
      name: "Turn off reminders",
    });
    expect(screen.queryByRole("checkbox")).toBeNull();
    fireEvent.click(turnOff);

    await screen.findByText("Workout reminders are off.");
    expect(mocks.subscribeToPush).not.toHaveBeenCalled();
    expect(mocks.saveNotificationPreferences).toHaveBeenCalledWith(
      {
        time_zone: "Europe/Berlin",
        workout_reminder_time: "07:00",
        workout_reminders_enabled: false,
      },
      fetch,
      "athlete-1",
    );
  });

  it("explains when the browser cannot receive push and reminders are off", async () => {
    mocks.pushSupported = false;
    render(<WorkoutReminderSettings userId="athlete-1" />);

    expect(
      await screen.findByText(
        /can't receive reminders while the app is closed/,
      ),
    ).toBeTruthy();
    expect(mocks.loadNotificationPreferences).toHaveBeenCalledTimes(1);
    expect(
      screen.queryByRole("button", { name: "Turn off reminders" }),
    ).toBeNull();
    expect(screen.queryByRole("checkbox")).toBeNull();
  });

  it("lets an athlete opt out from an unsupported browser when reminders are on", async () => {
    mocks.pushSupported = false;
    mocks.loadNotificationPreferences.mockResolvedValue(
      preferences({
        push_subscription_count: 1,
        time_zone: "Europe/Berlin",
        workout_reminders_enabled: true,
      }),
    );

    render(<WorkoutReminderSettings userId="athlete-1" />);

    const turnOff = await screen.findByRole("button", {
      name: "Turn off reminders",
    });
    expect(
      screen.getByText(/reminders are currently on for another browser/),
    ).toBeTruthy();
    fireEvent.click(turnOff);

    await screen.findByText("Workout reminders are off.");
    expect(mocks.requestPermission).not.toHaveBeenCalled();
    expect(mocks.subscribeToPush).not.toHaveBeenCalled();
    expect(mocks.saveNotificationPreferences).toHaveBeenCalledWith(
      {
        time_zone: "Europe/Berlin",
        workout_reminder_time: "07:00",
        workout_reminders_enabled: false,
      },
      fetch,
      "athlete-1",
    );
  });

  it("disables turning on reminders when notifications are blocked", async () => {
    installNotification("denied");
    await renderLoaded();

    expect((screen.getByRole("checkbox") as HTMLInputElement).disabled).toBe(
      true,
    );
    expect(
      screen.getByText(/Notifications are blocked for this site/),
    ).toBeTruthy();
  });

  it("stops an in-flight save if the signed-in athlete changes during permission", async () => {
    const pending: {
      resolve: ((_permission: NotificationPermission) => void) | null;
    } = { resolve: null };
    mocks.requestPermission.mockImplementation(
      () =>
        new Promise<NotificationPermission>((resolve) => {
          pending.resolve = resolve;
        }),
    );
    const { rerender } = render(<WorkoutReminderSettings userId="athlete-1" />);
    await screen.findByRole("checkbox");

    fireEvent.click(screen.getByRole("checkbox"));
    fireEvent.click(screen.getByRole("button", { name: "Save reminders" }));

    // Athlete switches while the permission prompt is still open.
    rerender(<WorkoutReminderSettings userId="athlete-2" />);
    await waitFor(() => {
      expect(mocks.loadNotificationPreferences).toHaveBeenCalledWith(
        fetch,
        "athlete-2",
      );
    });

    pending.resolve?.("granted");
    await Promise.resolve();
    await Promise.resolve();

    expect(mocks.subscribeToPush).not.toHaveBeenCalled();
    expect(mocks.registerPushSubscription).not.toHaveBeenCalled();
    expect(mocks.saveNotificationPreferences).not.toHaveBeenCalled();
  });

  it("surfaces a cross-tab athlete switch error without saving preferences", async () => {
    installNotification("granted");
    mocks.registerPushSubscription.mockRejectedValue(
      new Error("The signed-in athlete changed."),
    );
    await renderLoaded("athlete-1");

    fireEvent.click(screen.getByRole("checkbox"));
    fireEvent.click(screen.getByRole("button", { name: "Save reminders" }));

    await screen.findByText("The signed-in athlete changed.");
    expect(mocks.saveNotificationPreferences).not.toHaveBeenCalled();
  });
});
