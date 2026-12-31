"""Supabase persistence for workout reminders (#665).

Every query is scoped by ``user_id`` (or a batch of them). The scheduler's batch reads are
chunked so a long ``in.(...)`` filter never outgrows PostgREST's URL limit.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import UTC, date, datetime, time
from typing import Any, cast
from uuid import uuid4

from postgrest import CountMethod
from postgrest.types import ReturnMethod

from backend.config import settings
from backend.models.notifications import (
    MAX_PUSH_SUBSCRIPTIONS_PER_ATHLETE,
    ClaimDayResult,
    NotificationPreferences,
    PushSubscriptionRecord,
    ReminderClaim,
    ReminderOutcome,
)
from backend.models.training import PlanWorkout
from supabase import AsyncClient as SupabaseAsyncClient

_IN_FILTER_CHUNK = 100
_PREFERENCE_COLUMNS = "user_id,workout_reminders_enabled,workout_reminder_time,time_zone"
_SUBSCRIPTION_COLUMNS = "id,user_id,endpoint,p256dh,auth,failure_count"


class NotificationsRepositoryNotConfiguredError(RuntimeError):
    """Raised when reminder persistence is requested without Supabase config."""


def _chunks(values: Sequence[str]) -> Iterable[list[str]]:
    for start in range(0, len(values), _IN_FILTER_CHUNK):
        yield list(values[start : start + _IN_FILTER_CHUNK])


def _rows(response: Any) -> list[dict[str, Any]]:
    data = response.data or []
    return [row for row in data if isinstance(row, dict)]


class NotificationsRepository:
    def __init__(self, client: Any | None = None) -> None:
        self._client = client or self._build_client()

    async def aclose(self) -> None:
        """Close the PostgREST pool; unconfigured repositories have nothing to close."""
        if self._client is not None:
            await self._client.postgrest.aclose()

    # ── Athlete-facing preferences and subscriptions ─────────────

    async def get_preferences(self, user_id: str) -> NotificationPreferences:
        response = await (
            self._require_client()
            .table("notification_preferences")
            .select(_PREFERENCE_COLUMNS)
            .eq("user_id", user_id)
            .limit(1)
            .execute()
        )
        rows = _rows(response)
        if not rows:
            return NotificationPreferences(user_id=user_id)
        return NotificationPreferences.model_validate(rows[0])

    async def upsert_preferences(
        self, user_id: str, fields: dict[str, Any]
    ) -> NotificationPreferences:
        """Merge only the given columns; a first write fills the rest from column defaults."""
        response = await (
            self._require_client()
            .table("notification_preferences")
            .upsert({**fields, "user_id": user_id}, on_conflict="user_id")
            .execute()
        )
        rows = _rows(response)
        if not rows:
            raise RuntimeError("Supabase did not return the notification preferences row.")
        return NotificationPreferences.model_validate(rows[0])

    async def enable_reminders(
        self, user_id: str, fields: dict[str, Any]
    ) -> tuple[str, NotificationPreferences | None]:
        """Lock an owned browser and enable in one transaction, or report why not."""
        response = (
            await self._require_client()
            .rpc(
                "enable_workout_reminders",
                {
                    "p_user_id": user_id,
                    "p_time_zone": fields.get("time_zone"),
                    "p_reminder_time": fields.get("workout_reminder_time"),
                },
            )
            .execute()
        )
        # PostgREST returns a JSON object for this scalar RPC, despite its list annotation.
        data = cast(dict[str, Any], cast(object, response.data))
        if not isinstance(data, dict) or data.get("status") not in {
            "enabled",
            "no_subscription",
            "missing_zone",
        }:
            raise RuntimeError("Supabase did not return a reminder opt-in result.")
        status = str(data["status"])
        preferences = (
            NotificationPreferences.model_validate(data["preferences"])
            if status == "enabled"
            else None
        )
        return status, preferences

    async def ensure_athlete_profile(self, user_id: str) -> None:
        """Create the stub profile row the reminder tables reference, if it is missing.

        Athletes still onboarding may have no ``athlete_profiles`` row yet; without one the
        foreign keys turn a first reminder write into an opaque 422. The stub carries only
        column defaults (``coaching_state='onboarding'``), as ``record_cycling_ftp`` does.
        """
        await (
            self._require_client()
            .table("athlete_profiles")
            .upsert(
                {"user_id": user_id},
                on_conflict="user_id",
                ignore_duplicates=True,
                returning=ReturnMethod.minimal,
            )
            .execute()
        )

    async def count_push_subscriptions(self, user_id: str) -> int:
        response = await (
            self._require_client()
            .table("push_subscriptions")
            .select("id", count=CountMethod.exact, head=True)
            .eq("user_id", user_id)
            .execute()
        )
        return int(response.count or 0)

    async def upsert_push_subscription(
        self, user_id: str, endpoint: str, p256dh: str, auth: str
    ) -> None:
        """Register a browser; re-registering the same endpoint moves it to this athlete.

        Rotating ``id`` on every registration invalidates earlier snapshots, so an in-flight
        scheduler send cannot record failures against or delete a refreshed or transferred
        registration. Keeps at most ``MAX_PUSH_SUBSCRIPTIONS_PER_ATHLETE`` per athlete,
        dropping the least recently registered (tracked in ``registered_at``).
        """
        client = self._require_client()
        await (
            client.table("push_subscriptions")
            .upsert(
                {
                    "id": str(uuid4()),
                    "user_id": user_id,
                    "endpoint": endpoint,
                    "p256dh": p256dh,
                    "auth": auth,
                    "failure_count": 0,
                    "last_success_at": None,
                    "last_failure_at": None,
                    "registered_at": datetime.now(UTC).isoformat(),
                },
                on_conflict="endpoint",
                returning=ReturnMethod.minimal,
            )
            .execute()
        )
        response = await (
            client.table("push_subscriptions")
            .select("id")
            .eq("user_id", user_id)
            .order("registered_at", desc=True)
            .order("id", desc=True)
            .execute()
        )
        stale = [str(row["id"]) for row in _rows(response)[MAX_PUSH_SUBSCRIPTIONS_PER_ATHLETE:]]
        if stale:
            await (
                client.table("push_subscriptions")
                .delete()
                .eq("user_id", user_id)
                .in_("id", stale)
                .execute()
            )

    # ── Scheduler reads ───────────────────────────────────────

    async def count_enabled_preferences(self) -> int:
        response = await (
            self._require_client()
            .table("notification_preferences")
            .select("user_id", count=CountMethod.exact, head=True)
            .eq("workout_reminders_enabled", True)
            .not_.is_("time_zone", "null")
            .execute()
        )
        if response.count is None:
            raise RuntimeError("Supabase did not return the enabled preference count.")
        return response.count

    async def list_enabled_preferences(
        self, limit: int, *, offset: int = 0
    ) -> list[NotificationPreferences]:
        response = await (
            self._require_client()
            .table("notification_preferences")
            .select(_PREFERENCE_COLUMNS)
            .eq("workout_reminders_enabled", True)
            .not_.is_("time_zone", "null")
            .order("user_id")
            .range(offset, offset + limit - 1)
            .execute()
        )
        return [NotificationPreferences.model_validate(row) for row in _rows(response)]

    async def list_claimed_days(
        self, user_ids: Sequence[str], dates: Sequence[date]
    ) -> set[tuple[str, date]]:
        claimed: set[tuple[str, date]] = set()
        iso_dates = sorted({value.isoformat() for value in dates})
        for chunk in _chunks(user_ids):
            response = await (
                self._require_client()
                .table("workout_reminder_deliveries")
                .select("user_id,local_date")
                .in_("user_id", chunk)
                .in_("local_date", iso_dates)
                .execute()
            )
            claimed.update(
                (str(row["user_id"]), date.fromisoformat(str(row["local_date"])))
                for row in _rows(response)
            )
        return claimed

    async def list_push_subscriptions(
        self, user_ids: Sequence[str]
    ) -> list[PushSubscriptionRecord]:
        records: list[PushSubscriptionRecord] = []
        for chunk in _chunks(user_ids):
            response = await (
                self._require_client()
                .table("push_subscriptions")
                .select(_SUBSCRIPTION_COLUMNS)
                .in_("user_id", chunk)
                .execute()
            )
            records.extend(PushSubscriptionRecord.model_validate(row) for row in _rows(response))
        return records

    async def list_active_plan_workouts_between(
        self, user_ids: Sequence[str], *, start: date, end: date
    ) -> tuple[dict[str, str], list[PlanWorkout]]:
        """Read each athlete's active plan and its workouts in one snapshot per chunk."""
        active: dict[str, str] = {}
        workouts: list[PlanWorkout] = []
        for chunk in _chunks(user_ids):
            # A scalar JSON result is one PostgREST row, not a paginated table result.
            # Each chunk resolves active plans and their workouts in one SQL statement
            # and therefore one MVCC snapshot.
            response = (
                await self._require_client()
                .rpc(
                    "reminder_active_plan_workout_snapshot",
                    {"p_user_ids": chunk, "p_start": start.isoformat(), "p_end": end.isoformat()},
                )
                .execute()
            )
            data = cast(dict[str, Any], cast(object, response.data))
            if (
                not isinstance(data, dict)
                or not isinstance(data.get("active_plans"), dict)
                or not isinstance(data.get("workouts"), list)
            ):
                raise TypeError("Supabase did not return a reminder workout snapshot.")
            for user_id, plan_id in data["active_plans"].items():
                active[str(user_id)] = str(plan_id)
            workouts.extend(
                PlanWorkout.model_validate(row) for row in data["workouts"] if isinstance(row, dict)
            )
        return active, workouts

    # ── Scheduler writes ──────────────────────────────────────

    async def claim_day(
        self,
        claim: ReminderClaim,
        *,
        expected_active_plan_id: str | None = None,
        expected_reminder_time: time,
        expected_time_zone: str,
    ) -> ClaimDayResult:
        """Atomically recheck consent, schedule, owned browsers and active plan, then claim.

        Runs in one Postgres transaction with ``ON CONFLICT DO NOTHING`` on the ledger row,
        so only one concurrent caller wins ``claimed`` and dispatch uses only the live
        subscriptions owned by this athlete at claim time.
        """
        response = (
            await self._require_client()
            .rpc(
                "claim_workout_reminder_day",
                {
                    "p_user_id": claim.user_id,
                    "p_local_date": claim.local_date.isoformat(),
                    "p_outcome": claim.outcome,
                    "p_plan_workout_ids": claim.plan_workout_ids,
                    "p_max_subscriptions": MAX_PUSH_SUBSCRIPTIONS_PER_ATHLETE,
                    "p_expected_active_plan_id": expected_active_plan_id,
                    "p_expected_reminder_time": expected_reminder_time.isoformat(),
                    "p_expected_time_zone": expected_time_zone,
                },
            )
            .execute()
        )
        data = cast(dict[str, Any], cast(object, response.data))
        if not isinstance(data, dict):
            raise TypeError("Supabase did not return a reminder claim result.")
        return ClaimDayResult.model_validate(data)

    async def finish_day(
        self, user_id: str, local_date: date, outcome: ReminderOutcome, delivered_count: int
    ) -> None:
        await (
            self._require_client()
            .table("workout_reminder_deliveries")
            .update({"outcome": outcome, "delivered_count": delivered_count})
            .eq("user_id", user_id)
            .eq("local_date", local_date.isoformat())
            .execute()
        )

    async def record_push_success(self, subscription_id: str) -> None:
        await (
            self._require_client()
            .table("push_subscriptions")
            .update({"failure_count": 0, "last_success_at": datetime.now(UTC).isoformat()})
            .eq("id", subscription_id)
            .execute()
        )

    async def record_push_failure(self, subscription: PushSubscriptionRecord) -> None:
        await (
            self._require_client()
            .table("push_subscriptions")
            .update(
                {
                    "failure_count": subscription.failure_count + 1,
                    "last_failure_at": datetime.now(UTC).isoformat(),
                }
            )
            .eq("id", subscription.id)
            .execute()
        )

    async def delete_push_subscription(self, subscription_id: str) -> None:
        await (
            self._require_client()
            .table("push_subscriptions")
            .delete()
            .eq("id", subscription_id)
            .execute()
        )

    async def delete_push_subscription_for_user_endpoint(self, user_id: str, endpoint: str) -> None:
        """Delete one browser's push subscription for this athlete on sign-out."""
        await (
            self._require_client()
            .table("push_subscriptions")
            .delete()
            .eq("user_id", user_id)
            .eq("endpoint", endpoint)
            .execute()
        )

    async def prune_days_before(self, cutoff: date) -> None:
        await (
            self._require_client()
            .table("workout_reminder_deliveries")
            .delete()
            .lt("local_date", cutoff.isoformat())
            .execute()
        )

    def _build_client(self) -> SupabaseAsyncClient | None:
        if not settings.supabase_url or not settings.supabase_service_role_key:
            return None
        return SupabaseAsyncClient(settings.supabase_url, settings.supabase_service_role_key)

    def _require_client(self) -> SupabaseAsyncClient:
        if self._client is None:
            raise NotificationsRepositoryNotConfiguredError(
                "Supabase is not configured. Set SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY."
            )
        return self._client
