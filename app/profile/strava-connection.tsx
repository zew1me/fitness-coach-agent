"use client";

import Link from "next/link";
import { useEffect, useState } from "react";
import type { ReactNode } from "react";

import {
  ProviderConnectionSection,
  type ProviderConnectionState,
} from "../../components/profile/provider-connection-section";
import {
  ApiError,
  disconnectStrava,
  loadStravaStatus,
  startStravaAuthorization,
  syncStrava,
} from "../../lib/coach-api";
import type { StravaConnectionStatus, StravaSyncCursor } from "../../lib/types";

import styles from "./profile.module.css";

type ProviderAction = "connect" | "disconnect" | "sync";
type StravaSectionProps = {
  action: ProviderAction | null;
  error: string | null;
  notice: string | null;
  onConnect: () => void;
  onDisconnect: () => void;
  onSync: () => void;
  onRetryStatus: (() => void) | undefined;
  status: StravaConnectionStatus | null;
  hasMore: boolean;
};

function stravaMetaLines(status: StravaConnectionStatus): string[] {
  const metaLines: string[] = [];
  const athleteId = status.strava_athlete_id;
  if (athleteId !== undefined && athleteId !== null) {
    metaLines.push(`Athlete ${athleteId}`);
  }
  if (status.scopes.length > 0) {
    metaLines.push(status.scopes.join(", "));
  }
  if (status.last_sync_at) {
    metaLines.push(
      `Last sync ${new Date(status.last_sync_at).toLocaleString()}`,
    );
  }
  return metaLines;
}

function stravaAthleteLabel(status: StravaConnectionStatus): string {
  const athleteId = status.strava_athlete_id;
  const idLabel =
    athleteId !== undefined && athleteId !== null ? String(athleteId) : null;
  return status.strava_athlete_name ?? idLabel ?? "Strava athlete";
}

function toStravaState(
  status: StravaConnectionStatus | null,
): ProviderConnectionState | null {
  if (status === null) return null;
  const disconnectPending = Boolean(status.disconnect_pending);
  if (!status.connected) {
    return {
      athleteLabel: "",
      connected: false,
      disconnectPending,
      metaLines: [],
    };
  }
  return {
    athleteLabel: stravaAthleteLabel(status),
    connected: true,
    disconnectPending,
    pendingMessage:
      "Disconnect is pending — retry to finish removing Strava access and imported activities.",
    syncDisabled: disconnectPending,
    metaLines: stravaMetaLines(status),
  };
}

function StravaDisclosure(): ReactNode {
  return (
    <p className={styles.connectionMeta}>
      Imports activity summaries from Strava. We never request GPS, maps,
      photos, social data, or write access. Disconnecting revokes Strava access
      and deletes imported Strava activities. See our{" "}
      <Link href="/privacy">privacy policy</Link>.
    </p>
  );
}

function StravaSection({
  action,
  error,
  notice,
  onConnect,
  onDisconnect,
  onSync,
  onRetryStatus,
  status,
  hasMore,
}: StravaSectionProps): ReactNode {
  return (
    <ProviderConnectionSection
      action={action}
      connectLabel="Connect with Strava"
      connectingLabel="Connecting..."
      disclosure={<StravaDisclosure />}
      error={error}
      notice={notice}
      onConnect={onConnect}
      onDisconnect={onDisconnect}
      onSync={onSync}
      onRetryStatus={onRetryStatus}
      state={toStravaState(status)}
      title="Strava"
      syncLabel={hasMore ? "Continue sync" : "Sync now"}
    />
  );
}

export function StravaConnection(): ReactNode {
  const [stravaStatus, setStravaStatus] =
    useState<StravaConnectionStatus | null>(null);
  const [stravaAction, setStravaAction] = useState<ProviderAction | null>(null);
  const [stravaError, setStravaError] = useState<string | null>(null);
  const [stravaNotice, setStravaNotice] = useState<string | null>(null);
  const [statusError, setStatusError] = useState<string | null>(null);
  const [statusAttempt, setStatusAttempt] = useState(0);
  const [cursor, setCursor] = useState<StravaSyncCursor | null>(null);
  useEffect(() => {
    let cancelled = false;
    const isCancelled = (): boolean => cancelled;
    const stravaResult = new URLSearchParams(window.location.search).get(
      "strava",
    );
    if (stravaResult === "connected") {
      setStravaNotice("Strava connected.");
    } else if (stravaResult === "scope_error") {
      setStravaError(
        "Strava did not grant activity access. Reconnect and allow activity read access.",
      );
    } else if (stravaResult === "error") {
      setStravaError("Strava authorization was not completed.");
    }
    if (stravaResult !== null) {
      const nextUrl = new URL(window.location.href);
      nextUrl.searchParams.delete("strava");
      window.history.replaceState(
        {},
        "",
        `${nextUrl.pathname}${nextUrl.search}${nextUrl.hash}`,
      );
    }
    async function loadStravaData(): Promise<void> {
      try {
        const nextStatus = await loadStravaStatus();
        if (!isCancelled()) {
          setStravaStatus(nextStatus);
        }
      } catch (err: unknown) {
        if (!isCancelled()) {
          setStatusError(
            err instanceof Error
              ? err.message
              : "Failed to load Strava connection status.",
          );
        }
      }
    }

    void loadStravaData();
    return (): void => {
      cancelled = true;
    };
  }, [statusAttempt]);
  const retryStatus = (): void => {
    setStatusError(null);
    setStatusAttempt((attempt) => attempt + 1);
  };
  const connectStrava = (): void => {
    setStravaAction("connect");
    setStravaError(null);
    startStravaAuthorization()
      .then((redirectUrl) => {
        window.location.assign(redirectUrl);
      })
      .catch((err: unknown) => {
        setStravaError(
          err instanceof Error
            ? err.message
            : "Failed to start Strava authorization.",
        );
      })
      .finally((): void => {
        setStravaAction(null);
      });
  };

  const disconnectStravaConnection = (): void => {
    setStravaAction("disconnect");
    setStravaError(null);
    setStravaNotice(null);
    disconnectStrava()
      .then((status) => {
        setStravaStatus(status);
        if (!status.disconnect_pending) {
          setCursor(null);
          setStravaNotice(
            `Disconnected from Strava. Deleted ${status.deleted_activities} imported ${status.deleted_activities === 1 ? "activity" : "activities"}.`,
          );
        }
      })
      .catch((err: unknown) => {
        setStravaError(
          err instanceof Error ? err.message : "Failed to disconnect Strava.",
        );
      })
      .finally((): void => {
        setStravaAction(null);
      });
  };

  const syncStravaActivities = (): void => {
    setStravaAction("sync");
    setStravaError(null);
    setStravaNotice(null);
    const validCursor =
      cursor && cursor.before > Date.now() / 1000 - 86400 ? cursor : undefined;
    syncStrava(14, fetch, validCursor)
      .then(({ skipped_duplicates, skipped_invalid, synced, next_cursor }) => {
        setCursor(next_cursor);
        const details = [`${skipped_duplicates} already imported`];
        if (skipped_invalid > 0) {
          details.push(`${skipped_invalid} couldn't be imported`);
        }
        setStravaNotice(
          `Synced ${synced} (${details.join("; ")}).${next_cursor ? " More activities are available." : ""}`,
        );
      })
      .catch((err: unknown) => {
        // The server owns cursor validity (expiry and the connection generation).
        if (err instanceof ApiError && err.status === 410) {
          setCursor(null);
        }
        setStravaError(
          err instanceof Error
            ? err.message
            : "Failed to sync Strava activities.",
        );
      })
      .finally((): void => {
        setStravaAction(null);
      });
  };

  return (
    <StravaSection
      action={stravaAction}
      error={statusError ?? stravaError}
      notice={stravaNotice}
      onConnect={connectStrava}
      onDisconnect={disconnectStravaConnection}
      onSync={syncStravaActivities}
      onRetryStatus={statusError === null ? undefined : retryStatus}
      status={stravaStatus}
      hasMore={cursor != null}
    />
  );
}
