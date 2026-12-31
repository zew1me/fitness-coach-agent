import { describe, expect, it, vi } from "vitest";

import {
  loadNotificationPreferences,
  registerPushSubscription,
  saveNotificationPreferences,
} from "../../lib/coach-api";

vi.mock("@sentry/nextjs", () => ({
  logger: { debug: vi.fn(), info: vi.fn(), warn: vi.fn() },
}));

const PREFERENCES = {
  push_available: true,
  push_subscription_count: 1,
  time_zone: "Europe/Berlin",
  vapid_public_key: "BPublicKey",
  workout_reminder_time: "07:00",
  workout_reminders_enabled: true,
};

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    headers: { "Content-Type": "application/json" },
    status,
  });
}

function fetchWith(...responses: Response[]): ReturnType<typeof vi.fn> {
  const fetchMock = vi
    .fn<typeof fetch>()
    .mockResolvedValueOnce(
      jsonResponse({ access_token: "token", user_id: "athlete-1" }),
    );
  for (const response of responses) fetchMock.mockResolvedValueOnce(response);
  return fetchMock;
}

describe("notification preferences API", () => {
  it("loads and validates the preferences", async () => {
    const fetchMock = fetchWith(jsonResponse(PREFERENCES));

    await expect(loadNotificationPreferences(fetchMock)).resolves.toEqual(
      PREFERENCES,
    );
    expect(fetchMock.mock.calls[1]?.[0]).toBe("/api/notifications/preferences");
    const init = fetchMock.mock.calls[1]?.[1] as RequestInit;
    expect(init.method).toBe("GET");
    expect(new Headers(init.headers).get("Authorization")).toBe("Bearer token");
  });

  it("rejects a malformed reminder time from the server", async () => {
    const fetchMock = fetchWith(
      jsonResponse({ ...PREFERENCES, workout_reminder_time: "7am" }),
    );

    await expect(loadNotificationPreferences(fetchMock)).rejects.toThrow();
  });

  it("saves the full preference with PUT", async () => {
    const fetchMock = fetchWith(jsonResponse(PREFERENCES));

    await saveNotificationPreferences(
      {
        time_zone: "Europe/Berlin",
        workout_reminder_time: "06:30",
        workout_reminders_enabled: true,
      },
      fetchMock,
    );

    const init = fetchMock.mock.calls[1]?.[1] as RequestInit;
    expect(init.method).toBe("PUT");
    expect(JSON.parse(init.body as string)).toEqual({
      time_zone: "Europe/Berlin",
      workout_reminder_time: "06:30",
      workout_reminders_enabled: true,
    });
  });

  it("refuses a reminder time after 21:00 before calling the server", async () => {
    const fetchMock = fetchWith(jsonResponse(PREFERENCES));

    await expect(
      saveNotificationPreferences(
        {
          time_zone: "UTC",
          workout_reminder_time: "21:30",
          workout_reminders_enabled: true,
        },
        fetchMock,
      ),
    ).rejects.toThrow("21:00 or earlier");
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("surfaces the server's reason when enabling is refused", async () => {
    const fetchMock = fetchWith(
      jsonResponse(
        {
          detail:
            "Allow notifications in this browser before turning on workout reminders.",
        },
        409,
      ),
    );

    await expect(
      saveNotificationPreferences(
        {
          time_zone: "UTC",
          workout_reminder_time: "07:00",
          workout_reminders_enabled: true,
        },
        fetchMock,
      ),
    ).rejects.toThrow("Allow notifications in this browser");
  });

  it("registers the browser subscription with its time zone", async () => {
    const fetchMock = fetchWith(jsonResponse({ registered: true }));
    const subscription = {
      endpoint: "https://fcm.googleapis.com/fcm/send/abc",
      keys: { auth: "a".repeat(22), p256dh: "B".repeat(87) },
    };

    await registerPushSubscription(subscription, "America/Denver", fetchMock);

    expect(fetchMock.mock.calls[1]?.[0]).toBe(
      "/api/notifications/push-subscriptions",
    );
    const init = fetchMock.mock.calls[1]?.[1] as RequestInit;
    expect(init.method).toBe("POST");
    expect(JSON.parse(init.body as string)).toEqual({
      ...subscription,
      time_zone: "America/Denver",
    });
  });

  it("refuses to send a non-https endpoint", async () => {
    const fetchMock = fetchWith(jsonResponse({ registered: true }));

    await expect(
      registerPushSubscription(
        {
          endpoint: "http://push.example.test/abc",
          keys: { auth: "a".repeat(22), p256dh: "B".repeat(87) },
        },
        "UTC",
        fetchMock,
      ),
    ).rejects.toThrow();
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("aborts load, registration and save when the signed-in athlete changed", async () => {
    const subscription = {
      endpoint: "https://fcm.googleapis.com/fcm/send/abc",
      keys: { auth: "a".repeat(22), p256dh: "B".repeat(87) },
    };

    const loadFetch = fetchWith(jsonResponse(PREFERENCES));
    await expect(
      loadNotificationPreferences(loadFetch, "athlete-2"),
    ).rejects.toThrow("The signed-in athlete changed.");
    expect(loadFetch).toHaveBeenCalledTimes(1);

    const registerFetch = fetchWith(jsonResponse({ registered: true }));
    await expect(
      registerPushSubscription(
        subscription,
        "America/Denver",
        registerFetch,
        "athlete-2",
      ),
    ).rejects.toThrow("The signed-in athlete changed.");
    expect(registerFetch).toHaveBeenCalledTimes(1);

    const saveFetch = fetchWith(jsonResponse(PREFERENCES));
    await expect(
      saveNotificationPreferences(
        {
          time_zone: "Europe/Berlin",
          workout_reminder_time: "07:00",
          workout_reminders_enabled: true,
        },
        saveFetch,
        "athlete-2",
      ),
    ).rejects.toThrow("The signed-in athlete changed.");
    expect(saveFetch).toHaveBeenCalledTimes(1);
  });
});
