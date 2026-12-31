import asyncio
import re
from collections.abc import Awaitable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from postgrest.exceptions import APIError as PostgRESTAPIError

from backend.models.athlete import (
    AthleteProfile,
    RecoveryLog,
    SportThreshold,
    ThresholdRecalibrationCandidate,
)
from backend.models.chat import ChatModelStateReplaceRequest, ChatThread
from backend.models.training import Activity, ActivitySource, Goal, PlanWorkout, TrainingPlan
from backend.repos import supabase_repo
from backend.repos.supabase_repo import (
    ActivityUpdateConflictError,
    DuplicateActivityUploadError,
    RecordNotFoundError,
    RepositoryNotConfiguredError,
    SupabaseRepository,
    TrainingLoadUnavailableError,
)
from backend.services.load_rebuild import LoadRebuildResult


class FakeResponse:
    def __init__(self, data: list[dict[str, object]], count: int | None = None) -> None:
        self.data = data
        self.count = count


class FakeTableQuery:
    def __init__(self, rows: list[dict[str, object]]) -> None:
        self._rows = rows
        self._filters: dict[str, object] = {}
        self._neq_filters: dict[str, object] = {}
        self._is_null: set[str] = set()
        self._inserted_payload: dict[str, object] | None = None
        self._inserted_payloads: list[dict[str, object]] | None = None
        self._upserted_payloads: list[dict[str, object]] | None = None
        self._upsert_conflict: str | None = None
        self._ignore_duplicates = False
        self._update_payload: dict[str, object] | None = None
        self._delete = False
        self._limit: int | None = None
        self._in_filters: dict[str, set[object]] = {}
        self._gt_filters: dict[str, object] = {}
        self._gte_filters: dict[str, object] = {}
        self._lte_filters: dict[str, object] = {}
        self._cursor_before: tuple[str, str] | None = None
        self._orders: list[tuple[str, bool]] = []
        self._count: object = None

    def select(self, *_columns: str, count: object = None) -> "FakeTableQuery":
        # Like PostgREST, an exact count covers every matching row, before any limit.
        self._count = count
        return self

    def eq(self, column: str, value: object) -> "FakeTableQuery":
        self._filters[column] = value
        return self

    def neq(self, column: str, value: object) -> "FakeTableQuery":
        self._neq_filters[column] = value
        return self

    def in_(self, column: str, values: list[object]) -> "FakeTableQuery":
        self._in_filters[column] = set(values)
        return self

    def gt(self, column: str, value: object) -> "FakeTableQuery":
        self._gt_filters[column] = value
        return self

    def gte(self, column: str, value: object) -> "FakeTableQuery":
        self._gte_filters[column] = value
        return self

    def lte(self, column: str, value: object) -> "FakeTableQuery":
        self._lte_filters[column] = value
        return self

    def delete(self) -> "FakeTableQuery":
        self._delete = True
        return self

    def is_(self, column: str, value: object) -> "FakeTableQuery":
        assert value == "null"
        self._is_null.add(column)
        return self

    def or_(self, expression: str) -> "FakeTableQuery":
        match = re.fullmatch(
            r"created_at\.lt\.(.+),and\(created_at\.eq\.(.+),id\.lt\.(.+)\)", expression
        )
        assert match is not None and match.group(1) == match.group(2)
        self._cursor_before = (match.group(1), match.group(3))
        return self

    def order(self, column: str, *, desc: bool = False) -> "FakeTableQuery":
        self._orders.append((column, desc))
        return self

    def limit(self, count: int) -> "FakeTableQuery":
        self._limit = count
        return self

    def insert(self, payload: dict[str, object] | list[dict[str, object]]) -> "FakeTableQuery":
        if isinstance(payload, list):
            self._inserted_payloads = payload
        else:
            self._inserted_payload = payload
        return self

    def upsert(
        self,
        payload: dict[str, object] | list[dict[str, object]],
        on_conflict: str,
        *,
        ignore_duplicates: bool = False,
    ) -> "FakeTableQuery":
        assert on_conflict
        self._upserted_payloads = payload if isinstance(payload, list) else [payload]
        self._upsert_conflict = on_conflict
        self._ignore_duplicates = ignore_duplicates
        return self

    def update(self, payload: dict[str, object]) -> "FakeTableQuery":
        self._update_payload = payload
        return self

    # This fake emulates the PostgREST query builder's filter, insert, update and
    # ordering semantics in one place; splitting it would obscure the emulation.
    async def execute(self) -> FakeResponse:  # noqa: C901, PLR0912
        if self._inserted_payload is not None:
            self._rows.append(self._inserted_payload)
            return FakeResponse([self._inserted_payload])
        if self._inserted_payloads is not None:
            self._rows.extend(self._inserted_payloads)
            return FakeResponse(self._inserted_payloads)
        if self._upserted_payloads is not None:
            conflict_columns = [
                column.strip()
                for column in (self._upsert_conflict or "").split(",")
                if column.strip()
            ]
            assert conflict_columns
            upserted_rows: list[dict[str, object]] = []
            for payload in self._upserted_payloads:
                for index, row in enumerate(self._rows):
                    if any(
                        self._conflict_value(row, column) != self._conflict_value(payload, column)
                        for column in conflict_columns
                    ):
                        continue
                    if self._ignore_duplicates:
                        break
                    merged = {**row, **payload}
                    self._rows[index] = merged
                    upserted_rows.append(merged)
                    break
                else:
                    self._rows.append(payload)
                    upserted_rows.append(payload)
            return FakeResponse(upserted_rows)
        if self._update_payload is not None:
            updated = []
            for row in self._matching_rows():
                row.update(self._update_payload)
                updated.append(row)
            return FakeResponse(updated)
        if self._delete:
            removed = self._matching_rows()
            for row in removed:
                self._rows.remove(row)
            return FakeResponse(removed)

        rows = self._matching_rows()
        for column, desc in reversed(self._orders):
            rows.sort(
                key=lambda row: (row.get(column) is None, row.get(column)),
                reverse=desc,
            )
        count = len(rows) if self._count is not None else None
        if self._limit is not None:
            rows = rows[: self._limit]
        return FakeResponse(rows, count)

    @staticmethod
    def _conflict_value(row: dict[str, object], column: str) -> object:
        if column == "intervals_source_file_key":
            return row.get("source_file_key") if row.get("source") == "intervals_sync" else None
        return row.get(column)

    def _matching_rows(self) -> list[dict[str, object]]:
        return [
            row
            for row in self._rows
            if all(row.get(column) == value for column, value in self._filters.items())
            and all(row.get(column) != value for column, value in self._neq_filters.items())
            and all(row.get(column) in values for column, values in self._in_filters.items())
            and all(row.get(column) is None for column in self._is_null)
            and all(
                row.get(column) is not None and str(row[column]) > str(value)
                for column, value in self._gt_filters.items()
            )
            and all(
                row.get(column) is not None and str(row[column]) >= str(value)
                for column, value in self._gte_filters.items()
            )
            and all(
                row.get(column) is not None and str(row[column]) <= str(value)
                for column, value in self._lte_filters.items()
            )
            and (
                self._cursor_before is None
                or str(row.get("created_at")) < self._cursor_before[0]
                or (
                    str(row.get("created_at")) == self._cursor_before[0]
                    and str(row.get("id")) < self._cursor_before[1]
                )
            )
        ]


class FakeSupabaseClient:
    def __init__(
        self,
        *,
        athlete_rows: list[dict[str, object]] | None = None,
        threshold_rows: list[dict[str, object]] | None = None,
        activity_rows: list[dict[str, object]] | None = None,
        activity_source_rows: list[dict[str, object]] | None = None,
        chat_thread_rows: list[dict[str, object]] | None = None,
        chat_message_rows: list[dict[str, object]] | None = None,
        chat_model_state_rows: list[dict[str, object]] | None = None,
        daily_load_snapshot_rows: list[dict[str, object]] | None = None,
        goal_rows: list[dict[str, object]] | None = None,
        plan_workout_rows: list[dict[str, object]] | None = None,
        recovery_rows: list[dict[str, object]] | None = None,
        training_plan_rows: list[dict[str, object]] | None = None,
        schedule_override_rows: list[dict[str, object]] | None = None,
        threshold_recalibration_candidate_rows: list[dict[str, object]] | None = None,
    ) -> None:
        self._tables = {
            "athlete_profiles": FakeTableQuery(athlete_rows or []),
            "sport_thresholds": FakeTableQuery(threshold_rows or []),
            "activities": FakeTableQuery(activity_rows or []),
            "activity_sources": FakeTableQuery(activity_source_rows or []),
            "daily_load_snapshots": FakeTableQuery(daily_load_snapshot_rows or []),
            "load_rebuild_pending": FakeTableQuery([]),
            "chat_threads": FakeTableQuery(chat_thread_rows or []),
            "chat_messages": FakeTableQuery(chat_message_rows or []),
            "chat_model_states": FakeTableQuery(chat_model_state_rows or []),
            "goals": FakeTableQuery(goal_rows or []),
            "plan_workouts": FakeTableQuery(plan_workout_rows or []),
            "recovery_logs": FakeTableQuery(recovery_rows or []),
            "training_plans": FakeTableQuery(training_plan_rows or []),
            "schedule_overrides": FakeTableQuery(schedule_override_rows or []),
            "schedule_availability": FakeTableQuery([]),
            "threshold_recalibration_candidates": FakeTableQuery(
                threshold_recalibration_candidate_rows or []
            ),
        }

    def table(self, table_name: str) -> FakeTableQuery:
        # The real Supabase client returns a fresh query builder for each call.
        return FakeTableQuery(self._tables[table_name]._rows)

    def rpc(self, function_name: str, params: dict[str, object]) -> "FakeRpcQuery":
        if function_name == "create_training_plan_atomic":
            # `create_training_plan_atomic` is declared `returns public.training_plans`
            # (a single composite row), so PostgREST hands back a JSON object, not an
            # array. Mirror that shape — a list-wrapped fake is what let the `rows[0]`
            # `KeyError: 0` regression ship unnoticed.
            return FakeRpcQuery(self._create_training_plan_atomic(params))
        if function_name == "create_recalibration_candidate_atomic":
            # Single-composite return → dict, not array (see note above).
            return FakeRpcQuery(self._create_recalibration_candidate_atomic(params))
        if function_name == "decide_recalibration_candidate_atomic":
            return FakeRpcQuery(self._decide_recalibration_candidate_atomic(params))
        if function_name == "create_activity_with_source":
            return FakeRpcQuery(self._create_activity_with_source(params))
        raise AssertionError(f"Unexpected RPC call: {function_name}")

    def _create_activity_with_source(self, params: dict[str, object]) -> dict[str, object] | None:
        # Mirrors the SQL contract: `returns public.activities` is one composite row, and an
        # Intervals duplicate on (user_id, intervals_source_file_key) returns NULL.
        payload = params["p_activity"]
        assert isinstance(payload, dict)
        row = dict(payload)
        rows = self._tables["activities"]._rows
        if row.get("source") == "intervals_sync" and any(
            existing.get("user_id") == row["user_id"]
            and existing.get("source") == "intervals_sync"
            and existing.get("source_file_key") == row.get("source_file_key")
            for existing in rows
        ):
            return None
        rows.append(row)
        return row

    def _create_training_plan_atomic(self, params: dict[str, object]) -> dict[str, object]:
        payload = params["p_plan"]
        assert isinstance(payload, dict)
        row = dict(payload)
        if not row.get("id"):
            row["id"] = str(uuid4())
        row["status"] = "active"

        user_id = row["user_id"]
        for existing in self._tables["training_plans"]._rows:
            if existing.get("user_id") == user_id and existing.get("status") == "active":
                existing["status"] = "superseded"
        self._tables["training_plans"]._rows.append(row)
        return row

    def _create_recalibration_candidate_atomic(
        self, params: dict[str, object]
    ) -> dict[str, object]:
        payload = params["p_candidate"]
        assert isinstance(payload, dict)
        row = dict(payload)
        if not row.get("id"):
            row["id"] = str(uuid4())
        row["status"] = "pending"

        user_id, sport = row["user_id"], row["sport"]
        for existing in self._tables["threshold_recalibration_candidates"]._rows:
            if (
                existing.get("user_id") == user_id
                and existing.get("sport") == sport
                and existing.get("status") == "pending"
            ):
                existing["status"] = "superseded"
        self._tables["threshold_recalibration_candidates"]._rows.append(row)
        return row

    def _decide_recalibration_candidate_atomic(
        self, params: dict[str, object]
    ) -> dict[str, object] | None:
        user_id = params["p_user_id"]
        candidate_id = params["p_candidate_id"]
        status = params["p_status"]
        threshold = params["p_threshold"]
        if status == "manual_entered" and threshold is None:
            raise ValueError("A threshold is required for recalibration status manual_entered")
        candidate = next(
            (
                row
                for row in self._tables["threshold_recalibration_candidates"]._rows
                if row.get("id") == candidate_id
                and row.get("user_id") == user_id
                and row.get("status") == "pending"
            ),
            None,
        )
        if candidate is None:
            return None

        saved_threshold = None
        if threshold is not None:
            assert isinstance(threshold, dict)
            saved_threshold = dict(threshold)
            saved_threshold["id"] = saved_threshold.get("id") or str(uuid4())
            for existing in self._tables["sport_thresholds"]._rows:
                if (
                    existing.get("user_id") == user_id
                    and existing.get("sport") == candidate["sport"]
                    and existing.get("superseded_at") is None
                ):
                    existing["superseded_at"] = "2026-07-15T00:00:00+00:00"
            self._tables["sport_thresholds"]._rows.append(saved_threshold)

        candidate["status"] = status
        candidate["decided_at"] = "2026-07-15T00:00:00+00:00"
        candidate["manual_threshold"] = saved_threshold if status == "manual_entered" else None
        return {"candidate": candidate, "threshold": saved_threshold}


class FakeRpcQuery:
    def __init__(self, data: object) -> None:
        self._data = data

    async def execute(self) -> FakeResponse:
        # RPC fakes return a single row object or None as well as row lists, which is wider than
        # FakeResponse's row-list annotation.
        return FakeResponse(self._data)  # type: ignore[arg-type]


class FakeRpcClient:
    def __init__(self, data: object) -> None:
        self.data = data
        self.calls: list[tuple[str, dict[str, object]]] = []

    def rpc(self, function_name: str, params: dict[str, object]) -> FakeRpcQuery:
        self.calls.append((function_name, params))
        return FakeRpcQuery(self.data)


@pytest.mark.parametrize("thread_id", [None, "00000000-0000-0000-0000-000000000041"])
async def test_coach_data_changes_reader_uses_authenticated_owner_and_current_thread(
    monkeypatch,
    thread_id: str | None,
) -> None:
    snapshot = {"event_ids": [], "summaries": [], "has_more": False}
    client = FakeRpcClient(snapshot)
    repo = SupabaseRepository()
    monkeypatch.setattr(repo, "_require_client", lambda: client)
    lookup = AsyncMock(
        return_value=(
            ChatThread(id=thread_id, user_id="athlete-1", created_at=datetime.now(UTC))
            if thread_id
            else None
        )
    )
    monkeypatch.setattr(repo, "get_chat_thread", lookup)
    assert await repo.get_coach_data_changes("athlete-1") == snapshot
    lookup.assert_awaited_once_with("athlete-1")
    assert client.calls == [
        (
            "get_coach_data_changes",
            {"p_user_id": "athlete-1", "p_thread_id": thread_id},
        )
    ]


def _plan_workout_row(**overrides: object) -> dict[str, object]:
    row: dict[str, object] = {
        "id": "00000000-0000-0000-0000-000000000011",
        "plan_id": "00000000-0000-0000-0000-000000000010",
        "user_id": "athlete-1",
        "workout_date": "2026-07-03",
        "day_of_week": 4,
        "week_number": 1,
        "sport": "cycling",
        "title": "Endurance ride",
        "workout_type": "endurance",
        "status": "completed",
        "actual_activity_id": "00000000-0000-0000-0000-000000000012",
        "completion_source": "auto_matched",
    }
    row.update(overrides)
    return row


async def test_workout_date_range_can_target_one_plan_without_filtering_calendar_history() -> None:
    repo = SupabaseRepository(
        FakeSupabaseClient(
            plan_workout_rows=[
                _plan_workout_row(id="historical", plan_id="old"),
                _plan_workout_row(id="current", plan_id="active"),
                _plan_workout_row(id="outside-window", plan_id="active", workout_date="2026-07-04"),
                _plan_workout_row(id="other-athlete", plan_id="active", user_id="athlete-2"),
            ]
        )
    )
    day = date(2026, 7, 3)
    scoped = await repo.list_plan_workouts_between(
        "athlete-1", start=day, end=day, plan_id="active"
    )
    unscoped = await repo.list_plan_workouts_between("athlete-1", start=day, end=day)
    assert [workout.id for workout in scoped] == ["current"]
    assert {workout.id for workout in unscoped} == {"current", "historical"}


def _recovery_log_row(**overrides: object) -> dict[str, object]:
    row: dict[str, object] = {
        "id": "recovery-log-1",
        "user_id": "athlete-1",
        "log_date": "2026-07-03",
        "sleep_duration_hours": 7.5,
        "sleep_score": 82,
        "sleep_consistency_pct": 91.0,
        "hrv_ms": 47.0,
        "resting_hr_bpm": 52,
        "body_battery": 61,
        "stress_score": 22,
        "subjective_energy": 4,
        "notes": "seeded from watch",
        "source": "garmin_api",
    }
    row.update(overrides)
    return row


def _daily_load_snapshot_row(**overrides: object) -> dict[str, object]:
    row: dict[str, object] = {
        "id": "load-1",
        "user_id": "athlete-1",
        "snapshot_date": "2026-07-03",
        "sport": None,
        "daily_tss": 50.0,
        "ctl": 20.0,
        "atl": 25.0,
        "tsb": -5.0,
    }
    row.update(overrides)
    return row


@pytest.mark.asyncio
async def test_update_activity_rejects_stale_snapshot_without_clobbering_other_fields() -> None:
    row: dict[str, object] = {
        "id": "activity-1",
        "user_id": "athlete-1",
        "sport": "cycling",
        "activity_date": "2026-07-01",
        "updated_at": "2026-07-03T00:00:00+00:00",
    }
    repo = SupabaseRepository(FakeSupabaseClient(activity_rows=[row]))
    stale = await repo.get_activity("athlete-1", "activity-1")
    # Simulate a concurrent note edit with the new DB-triggered revision.
    row.update(athlete_notes="Save this note", updated_at="2026-07-03T00:00:01+00:00")
    with pytest.raises(ActivityUpdateConflictError):
        await repo.update_activity(stale.model_copy(update={"sport": "strength"}))
    fresh = await repo.get_activity("athlete-1", "activity-1")
    result = await repo.update_activity(fresh.model_copy(update={"sport": "strength"}))
    assert result.sport == "strength"
    assert result.athlete_notes == "Save this note"


@pytest.mark.asyncio
async def test_date_filtered_activities_can_find_a_row_older_than_the_recent_limit() -> None:
    older: dict[str, object] = {
        "id": "older",
        "user_id": "athlete-1",
        "sport": "strength",
        "activity_date": "2026-07-01",
    }
    newer: list[dict[str, object]] = [
        dict(older, id=f"new-{i}", activity_date="2026-07-02") for i in range(101)
    ]
    repo = SupabaseRepository(FakeSupabaseClient(activity_rows=[older, *newer]))
    activities = await repo.list_activities("athlete-1", activity_date=date(2026, 7, 1))
    assert [a.id for a in activities] == ["older"]


@pytest.mark.asyncio
async def test_unlink_plan_workout_from_activity_uses_atomic_rpc() -> None:
    activity_row: dict[str, object] = {
        "id": "00000000-0000-0000-0000-000000000012",
        "user_id": "athlete-1",
        "sport": "cycling",
        "activity_date": "2026-07-03",
        "source": "fit_upload",
        "planned_workout_id": None,
    }
    client = FakeRpcClient(activity_row)
    repo = SupabaseRepository(client=client)

    updated = await repo.unlink_plan_workout_from_activity(
        user_id="athlete-1",
        workout_id="00000000-0000-0000-0000-000000000011",
        activity_id="00000000-0000-0000-0000-000000000012",
        expected_activity_updated_at=None,
    )

    assert isinstance(updated, Activity)
    assert updated.planned_workout_id is None
    assert client.calls == [
        (
            "unlink_plan_workout_at_activity_revision",
            {
                "p_user_id": "athlete-1",
                "p_plan_workout_id": "00000000-0000-0000-0000-000000000011",
                "p_activity_id": "00000000-0000-0000-0000-000000000012",
                "p_expected_activity_updated_at": None,
            },
        )
    ]


@pytest.mark.asyncio
async def test_match_plan_workout_to_activity_uses_atomic_rpc() -> None:
    client = FakeRpcClient([_plan_workout_row()])
    repo = SupabaseRepository(client=client)

    updated = await repo.match_plan_workout_to_activity(
        user_id="athlete-1",
        workout_id="00000000-0000-0000-0000-000000000011",
        activity_id="00000000-0000-0000-0000-000000000012",
        completion_source="auto_matched",
    )

    assert isinstance(updated, PlanWorkout)
    assert updated.actual_activity_id == "00000000-0000-0000-0000-000000000012"
    assert client.calls == [
        (
            "match_plan_workout_to_activity",
            {
                "p_user_id": "athlete-1",
                "p_plan_workout_id": "00000000-0000-0000-0000-000000000011",
                "p_activity_id": "00000000-0000-0000-0000-000000000012",
                "p_completion_source": "auto_matched",
            },
        )
    ]


@pytest.mark.asyncio
async def test_correction_rematch_sends_activity_revision_to_guarded_rpc() -> None:
    client = FakeRpcClient([_plan_workout_row()])
    repo = SupabaseRepository(client=client)
    revision = datetime(2026, 7, 3, 8, 15, 24, 123456, tzinfo=UTC)

    await repo.match_plan_workout_to_activity(
        user_id="athlete-1",
        workout_id="00000000-0000-0000-0000-000000000011",
        activity_id="00000000-0000-0000-0000-000000000012",
        completion_source="auto_matched",
        expected_activity_updated_at=revision,
    )

    assert client.calls[0][0] == "match_plan_workout_at_activity_revision"
    assert client.calls[0][1]["p_expected_activity_updated_at"] == revision.isoformat()


@pytest.mark.asyncio
async def test_resolve_plan_workout_uses_atomic_rpc() -> None:
    client = FakeRpcClient(
        [
            _plan_workout_row(
                status="skipped",
                actual_activity_id=None,
                completion_source="athlete_confirmed",
            )
        ]
    )
    repo = SupabaseRepository(client=client)

    updated = await repo.resolve_plan_workout_atomic(
        user_id="athlete-1",
        workout_id="00000000-0000-0000-0000-000000000011",
        outcome="skipped",
        activity_id=None,
        source="athlete",
    )

    assert updated.status == "skipped"
    assert updated.actual_activity_id is None
    assert client.calls == [
        (
            "resolve_plan_workout",
            {
                "p_user_id": "athlete-1",
                "p_plan_workout_id": "00000000-0000-0000-0000-000000000011",
                "p_outcome": "skipped",
                "p_activity_id": None,
                "p_source": "athlete",
            },
        )
    ]


@pytest.mark.asyncio
async def test_fake_table_upsert_replaces_existing_conflict_row() -> None:
    rows: list[dict[str, object]] = [
        {"external_id": "activity-1", "name": "Old"},
        {"external_id": "activity-2", "name": "Keep"},
    ]

    response = await (
        FakeTableQuery(rows)
        .upsert(
            {"external_id": "activity-1", "name": "New"},
            on_conflict="external_id",
        )
        .execute()
    )

    assert response.data == [{"external_id": "activity-1", "name": "New"}]
    assert rows == [
        {"external_id": "activity-1", "name": "New"},
        {"external_id": "activity-2", "name": "Keep"},
    ]


@pytest.mark.asyncio
async def test_fake_table_upsert_matches_composite_conflict_key() -> None:
    rows: list[dict[str, object]] = [
        {"user_id": "athlete-1", "snapshot_date": "2026-06-28", "sport": "run", "ctl": 10},
        {"user_id": "athlete-1", "snapshot_date": "2026-06-28", "sport": "bike", "ctl": 20},
    ]

    response = await (
        FakeTableQuery(rows)
        .upsert(
            {
                "user_id": "athlete-1",
                "snapshot_date": "2026-06-28",
                "sport": "run",
                "ctl": 11,
            },
            on_conflict="user_id,snapshot_date,sport",
        )
        .execute()
    )

    assert response.data == [
        {"user_id": "athlete-1", "snapshot_date": "2026-06-28", "sport": "run", "ctl": 11}
    ]
    assert rows == [
        {"user_id": "athlete-1", "snapshot_date": "2026-06-28", "sport": "run", "ctl": 11},
        {"user_id": "athlete-1", "snapshot_date": "2026-06-28", "sport": "bike", "ctl": 20},
    ]


@pytest.mark.asyncio
async def test_fake_table_upsert_handles_batch_payloads() -> None:
    rows: list[dict[str, object]] = [
        {"user_id": "athlete-1", "snapshot_date": "2026-06-28", "sport": "run", "ctl": 10},
    ]

    response = await (
        FakeTableQuery(rows)
        .upsert(
            [
                {
                    "user_id": "athlete-1",
                    "snapshot_date": "2026-06-28",
                    "sport": "run",
                    "ctl": 11,
                },
                {
                    "user_id": "athlete-1",
                    "snapshot_date": "2026-06-29",
                    "sport": "run",
                    "ctl": 12,
                },
            ],
            on_conflict="user_id,snapshot_date,sport",
        )
        .execute()
    )

    assert response.data == [
        {"user_id": "athlete-1", "snapshot_date": "2026-06-28", "sport": "run", "ctl": 11},
        {"user_id": "athlete-1", "snapshot_date": "2026-06-29", "sport": "run", "ctl": 12},
    ]
    assert rows == response.data


@pytest.mark.asyncio
async def test_upsert_load_snapshots_handles_batch_payloads() -> None:
    client = FakeSupabaseClient()
    repo = SupabaseRepository(client=client)

    await repo.upsert_load_snapshots(
        "athlete-1",
        [
            {"snapshot_date": date(2026, 6, 28), "daily_tss": 50, "ctl": 10, "atl": 12, "tsb": -2},
            {"snapshot_date": date(2026, 6, 29), "daily_tss": 60, "ctl": 11, "atl": 13, "tsb": -2},
        ],
        sport="cycling",
    )

    rows = client._tables["daily_load_snapshots"]._rows
    assert len(rows) == 2
    assert [row["snapshot_date"] for row in rows] == ["2026-06-28", "2026-06-29"]
    assert all(row["user_id"] == "athlete-1" for row in rows)
    assert all(row["sport"] == "cycling" for row in rows)


@pytest.mark.asyncio
@pytest.mark.parametrize("rebuild_error", [None, TimeoutError("refresh timed out")])
async def test_get_latest_load_rejects_stale_snapshot_when_refresh_is_incomplete(
    monkeypatch, rebuild_error: TimeoutError | None
) -> None:
    client = FakeSupabaseClient(daily_load_snapshot_rows=[_daily_load_snapshot_row(ctl=60)])
    pending_from = date.today() - timedelta(days=100)
    client._tables["load_rebuild_pending"]._rows.append(
        {
            "user_id": "athlete-1",
            "sport": None,
            "pending_from": pending_from.isoformat(),
            "generation": str(uuid4()),
        }
    )
    repo = SupabaseRepository(client=client)
    rebuild = AsyncMock(
        return_value=LoadRebuildResult(pending_from, None, [], published=True, complete=False),
        side_effect=rebuild_error,
    )
    monkeypatch.setattr(supabase_repo, "rebuild_load", rebuild)

    with pytest.raises(TrainingLoadUnavailableError):
        await repo.get_latest_load("athlete-1")

    rebuild.assert_awaited_once()


class _MissingGenerationColumnQuery(FakeTableQuery):
    """The pending-marker read on a database without `20261212201630` (#703)."""

    async def execute(self) -> FakeResponse:
        raise PostgRESTAPIError(
            {
                "message": "column load_rebuild_pending.generation does not exist",
                "code": "42703",
                "hint": None,
                "details": None,
            }
        )


@pytest.mark.asyncio
async def test_get_latest_load_reports_unavailable_when_rebuild_schema_is_missing(
    monkeypatch,
) -> None:
    # A raw PostgRESTAPIError would 503 the whole athlete summary; unavailable load lets
    # the summary degrade to `current_load: null` instead.
    client = FakeSupabaseClient(daily_load_snapshot_rows=[_daily_load_snapshot_row(ctl=60)])
    table = client.table
    monkeypatch.setattr(
        client,
        "table",
        lambda name: (
            _MissingGenerationColumnQuery([]) if name == "load_rebuild_pending" else table(name)
        ),
    )
    repo = SupabaseRepository(client=client)

    with pytest.raises(TrainingLoadUnavailableError) as error:
        await repo.get_latest_load("athlete-1")

    assert isinstance(error.value.__cause__, PostgRESTAPIError)
    assert error.value.__cause__.code == "42703"


@pytest.mark.asyncio
async def test_get_latest_load_returns_none_when_no_history_or_pending_work() -> None:
    repo = SupabaseRepository(client=FakeSupabaseClient())

    assert await repo.get_latest_load("athlete-1") is None


@pytest.mark.asyncio
async def test_get_load_snapshot_on_or_before_returns_exact_date() -> None:
    repo = SupabaseRepository(
        client=FakeSupabaseClient(
            daily_load_snapshot_rows=[
                _daily_load_snapshot_row(snapshot_date="2026-07-02", ctl=19.0),
                _daily_load_snapshot_row(id="load-2", snapshot_date="2026-07-03", ctl=20.0),
            ]
        )
    )

    snapshot = await repo.get_load_snapshot_on_or_before("athlete-1", date(2026, 7, 3))

    assert snapshot is not None
    assert snapshot.snapshot_date == date(2026, 7, 3)
    assert snapshot.ctl == 20.0


@pytest.mark.asyncio
async def test_get_load_snapshot_on_or_before_returns_nearest_earlier_date() -> None:
    repo = SupabaseRepository(
        client=FakeSupabaseClient(
            daily_load_snapshot_rows=[
                _daily_load_snapshot_row(snapshot_date="2026-07-01", ctl=18.0),
                _daily_load_snapshot_row(id="load-2", snapshot_date="2026-07-03", ctl=20.0),
            ]
        )
    )

    snapshot = await repo.get_load_snapshot_on_or_before("athlete-1", date(2026, 7, 2))

    assert snapshot is not None
    assert snapshot.snapshot_date == date(2026, 7, 1)
    assert snapshot.ctl == 18.0


@pytest.mark.asyncio
async def test_get_load_snapshot_on_or_before_returns_none_when_all_rows_are_later() -> None:
    repo = SupabaseRepository(
        client=FakeSupabaseClient(
            daily_load_snapshot_rows=[_daily_load_snapshot_row(snapshot_date="2026-07-03")]
        )
    )

    snapshot = await repo.get_load_snapshot_on_or_before("athlete-1", date(2026, 7, 2))

    assert snapshot is None


@pytest.mark.asyncio
async def test_get_load_snapshot_on_or_before_aggregate_excludes_sport_rows() -> None:
    repo = SupabaseRepository(
        client=FakeSupabaseClient(
            daily_load_snapshot_rows=[
                _daily_load_snapshot_row(snapshot_date="2026-07-02", ctl=19.0),
                _daily_load_snapshot_row(
                    id="cycling-load",
                    snapshot_date="2026-07-03",
                    sport="cycling",
                    ctl=40.0,
                ),
            ]
        )
    )

    snapshot = await repo.get_load_snapshot_on_or_before("athlete-1", date(2026, 7, 3))

    assert snapshot is not None
    assert snapshot.sport is None
    assert snapshot.snapshot_date == date(2026, 7, 2)
    assert snapshot.ctl == 19.0


@pytest.mark.asyncio
async def test_upsert_recovery_log_preserves_existing_fields_on_second_partial_write() -> None:
    client = FakeSupabaseClient()
    repo = SupabaseRepository(client=client)

    first = await repo.upsert_recovery_log(
        RecoveryLog(user_id="athlete-1", log_date=date(2026, 7, 3), hrv_ms=48.0)
    )
    second = await repo.upsert_recovery_log(
        RecoveryLog(user_id="athlete-1", log_date=date(2026, 7, 3), notes="slept badly")
    )

    assert first.hrv_ms == 48.0
    assert second.hrv_ms == 48.0
    assert second.notes == "slept badly"


@pytest.mark.asyncio
async def test_upsert_recovery_log_preserves_seeded_source_and_metrics() -> None:
    client = FakeSupabaseClient(recovery_rows=[_recovery_log_row()])
    repo = SupabaseRepository(client=client)

    updated = await repo.upsert_recovery_log(
        RecoveryLog(user_id="athlete-1", log_date=date(2026, 7, 3), notes="sleep got worse")
    )

    assert updated.source == "garmin_api"
    assert updated.hrv_ms == 47.0
    assert updated.sleep_duration_hours == 7.5
    assert updated.notes == "sleep got worse"


@pytest.mark.asyncio
async def test_upsert_recovery_log_persists_an_explicit_source_update() -> None:
    client = FakeSupabaseClient(recovery_rows=[_recovery_log_row(source="manual")])
    repo = SupabaseRepository(client=client)

    updated = await repo.upsert_recovery_log(
        RecoveryLog(
            user_id="athlete-1",
            log_date=date(2026, 7, 3),
            source="apple_health",
            notes="imported from Apple Health",
        )
    )

    assert updated.source == "apple_health"
    assert updated.notes == "imported from Apple Health"


@pytest.mark.asyncio
async def test_get_athlete_profile_reads_supabase_row() -> None:
    repo = SupabaseRepository(
        client=FakeSupabaseClient(
            athlete_rows=[
                {
                    "user_id": "athlete-1",
                    "display_name": "Athlete One",
                    "primary_sports": ["running"],
                    "weekly_available_hours": 6.5,
                    "coaching_state": "active",
                }
            ]
        )
    )

    profile = await repo.get_athlete_profile("athlete-1")

    assert profile.user_id == "athlete-1"
    assert profile.primary_sports == ["running"]
    assert profile.weekly_available_hours == 6.5


@pytest.mark.asyncio
async def test_get_athlete_profile_allows_null_onboarding_collected_values() -> None:
    repo = SupabaseRepository(
        client=FakeSupabaseClient(
            athlete_rows=[
                {
                    "user_id": "athlete-1",
                    "onboarding_collected": {"nutrition": None},
                    "coaching_state": "onboarding",
                }
            ]
        )
    )

    profile = await repo.get_athlete_profile("athlete-1")

    assert profile.onboarding_collected == {"nutrition": None}


@pytest.mark.asyncio
async def test_get_athlete_profile_raises_for_missing_row() -> None:
    repo = SupabaseRepository(client=FakeSupabaseClient())

    with pytest.raises(RecordNotFoundError):
        await repo.get_athlete_profile("missing-user")


@pytest.mark.asyncio
async def test_upsert_athlete_profile_persists_new_profile_shape() -> None:
    repo = SupabaseRepository(client=FakeSupabaseClient())

    profile = await repo.upsert_athlete_profile(
        AthleteProfile(
            user_id="athlete-1",
            display_name="Athlete One",
            birth_date=date(1990, 4, 1),
            primary_sports=["cycling", "running"],
            constraints=["No Wednesdays"],
        )
    )

    assert profile.user_id == "athlete-1"
    assert profile.birth_date == date(1990, 4, 1)
    assert profile.primary_sports == ["cycling", "running"]


@pytest.mark.asyncio
async def test_dated_threshold_honors_backdated_replacement_and_keeps_history() -> None:
    # A candidate accepted Dec 13 was effective Dec 8, before the Dec 10 FTP it retired.
    rows = [
        ("original", "2026-12-01", "2026-12-10T12:00:00Z", 260),
        ("retired", "2026-12-10", "2026-12-13T12:00:00Z", 300),
        ("accepted", "2026-12-08", None, 280),
    ]
    threshold_rows: list[dict[str, object]] = [
        {
            "id": identifier,
            "user_id": "athlete-1",
            "sport": "cycling",
            "effective_from": effective,
            "superseded_at": retired,
            "lt2_power_watts": watts,
        }
        for identifier, effective, retired, watts in rows
    ]
    repo = SupabaseRepository(client=FakeSupabaseClient(threshold_rows=threshold_rows))

    async def dated(day: int) -> SportThreshold | None:
        return await repo.get_sport_threshold_on_or_before(
            "athlete-1", "cycling", date(2026, 12, day)
        )

    assert await dated(13) == (await repo.get_active_thresholds("athlete-1"))[0]
    original = await dated(7)
    assert original is not None and original.lt2_power_watts == 260

    # A subsequent FTP save must not bring the Dec 10 version back into historical scoring.
    threshold_rows[2]["superseded_at"] = "2026-12-20T12:00:00Z"
    threshold_rows.append(
        {
            **threshold_rows[2],
            "id": "newest",
            "effective_from": "2026-12-20",
            "superseded_at": None,
            "lt2_power_watts": 290,
        }
    )
    historical = await dated(13)
    assert historical is not None and historical.lt2_power_watts == 280
    assert await dated(20) == (await repo.get_active_thresholds("athlete-1"))[0]


@pytest.mark.asyncio
async def test_upsert_sport_threshold_supersedes_active_threshold() -> None:
    client = FakeSupabaseClient(
        threshold_rows=[
            {
                "id": "old-threshold",
                "user_id": "athlete-1",
                "sport": "cycling",
                "lt2_power_watts": 240,
                "zones": [],
                "estimation_method": "manual",
                "confidence": "medium",
                "effective_from": "2026-01-01",
                "superseded_at": None,
            }
        ]
    )
    repo = SupabaseRepository(client=client)

    threshold = await repo.upsert_sport_threshold(
        SportThreshold(
            user_id="athlete-1",
            sport="cycling",
            lt2_power_watts=260,
            zones=[{"zone": 4, "power_low": 237}],
            confidence="high",
        )
    )

    assert threshold.user_id == "athlete-1"
    assert threshold.lt2_power_watts == 260
    assert threshold.id is not None


@pytest.mark.asyncio
async def test_create_recalibration_candidate_supersedes_existing_pending_candidate() -> None:
    existing = {
        "id": "candidate-old",
        "user_id": "athlete-1",
        "sport": "running",
        "status": "pending",
        "confidence": "high",
        "evidence_activity_id": "activity-old",
        "explanation": "Older proposal",
        "candidate_threshold": SportThreshold(
            user_id="athlete-1",
            sport="running",
            lt2_pace_sec_per_km=270,
            source="file",
        ).model_dump(mode="json"),
        "generated_at": "2026-07-01T00:00:00+00:00",
    }
    client = FakeSupabaseClient(threshold_recalibration_candidate_rows=[existing])
    repo = SupabaseRepository(client=client)

    saved = await repo.create_recalibration_candidate(
        ThresholdRecalibrationCandidate(
            user_id="athlete-1",
            sport="running",
            confidence="high",
            evidence_activity_id="activity-new",
            explanation="New proposal",
            candidate_threshold=SportThreshold(
                user_id="athlete-1",
                sport="running",
                lt2_pace_sec_per_km=250,
                source="file",
            ),
            generated_at=datetime(2026, 7, 7, tzinfo=UTC),
        )
    )

    rows = client._tables["threshold_recalibration_candidates"]._rows
    assert existing["status"] == "superseded"
    assert saved.id is not None
    assert saved.candidate_threshold.lt2_pace_sec_per_km == 250
    assert len(rows) == 2


@pytest.mark.asyncio
async def test_get_latest_recalibration_candidate_returns_newest_for_sport() -> None:
    older = {
        "id": "candidate-old",
        "user_id": "athlete-1",
        "sport": "running",
        "status": "kept_current",
        "confidence": "medium",
        "evidence_activity_id": "activity-old",
        "explanation": "Older proposal",
        "candidate_threshold": SportThreshold(user_id="athlete-1", sport="running").model_dump(
            mode="json"
        ),
        "generated_at": "2026-07-01T00:00:00+00:00",
    }
    newer = {
        **older,
        "id": "candidate-new",
        "status": "pending",
        "generated_at": "2026-07-07T00:00:00+00:00",
    }
    repo = SupabaseRepository(
        client=FakeSupabaseClient(threshold_recalibration_candidate_rows=[older, newer])
    )

    latest = await repo.get_latest_recalibration_candidate("athlete-1", "running")

    assert latest is not None
    assert latest.id == "candidate-new"


@pytest.mark.asyncio
async def test_decide_recalibration_candidate_records_manual_threshold() -> None:
    row = {
        "id": "candidate-1",
        "user_id": "athlete-1",
        "sport": "running",
        "status": "pending",
        "confidence": "high",
        "evidence_activity_id": "activity-1",
        "explanation": "Proposal",
        "candidate_threshold": SportThreshold(user_id="athlete-1", sport="running").model_dump(
            mode="json"
        ),
        "generated_at": "2026-07-07T00:00:00+00:00",
    }
    repo = SupabaseRepository(
        client=FakeSupabaseClient(threshold_recalibration_candidate_rows=[row])
    )
    manual = SportThreshold(
        user_id="athlete-1",
        sport="running",
        lt2_pace_sec_per_km=260,
        source="user",
        confidence="high",
        estimation_method="manual",
    )

    decided, saved_threshold = await repo.decide_recalibration_candidate(
        user_id="athlete-1",
        candidate_id="candidate-1",
        status="manual_entered",
        threshold=manual,
    )

    assert decided.status == "manual_entered"
    assert decided.manual_threshold is not None
    assert decided.manual_threshold.lt2_pace_sec_per_km == 260
    assert decided.decided_at is not None
    assert saved_threshold is not None
    assert saved_threshold.lt2_pace_sec_per_km == 260


@pytest.mark.asyncio
async def test_accept_recalibration_candidate_atomically_replaces_active_threshold() -> None:
    candidate_row: dict[str, object] = {
        "id": "candidate-1",
        "user_id": "athlete-1",
        "sport": "running",
        "status": "pending",
        "confidence": "high",
        "evidence_activity_id": "activity-1",
        "explanation": "Proposal",
        "candidate_threshold": SportThreshold(
            user_id="athlete-1", sport="running", source="file"
        ).model_dump(mode="json"),
        "generated_at": "2026-07-07T00:00:00+00:00",
    }
    active_threshold: dict[str, object] = SportThreshold(
        id="threshold-old",
        user_id="athlete-1",
        sport="running",
        lt2_pace_sec_per_km=270,
    ).model_dump(mode="json")
    client = FakeSupabaseClient(
        threshold_rows=[active_threshold],
        threshold_recalibration_candidate_rows=[candidate_row],
    )
    repo = SupabaseRepository(client=client)
    replacement = SportThreshold(
        user_id="athlete-1",
        sport="running",
        lt2_pace_sec_per_km=250,
        source="file",
    )

    decided, saved = await repo.decide_recalibration_candidate(
        user_id="athlete-1",
        candidate_id="candidate-1",
        status="accepted",
        threshold=replacement,
    )

    assert decided.status == "accepted"
    assert saved is not None
    assert saved.lt2_pace_sec_per_km == 250
    assert active_threshold["superseded_at"] is not None
    assert len(client._tables["sport_thresholds"]._rows) == 2


@pytest.mark.asyncio
async def test_decide_recalibration_candidate_rejects_already_decided_candidate() -> None:
    row = {
        "id": "candidate-1",
        "user_id": "athlete-1",
        "sport": "running",
        "status": "kept_current",
        "confidence": "high",
        "evidence_activity_id": "activity-1",
        "explanation": "Proposal",
        "candidate_threshold": SportThreshold(user_id="athlete-1", sport="running").model_dump(
            mode="json"
        ),
        "generated_at": "2026-07-07T00:00:00+00:00",
        "decided_at": "2026-07-07T00:05:00+00:00",
    }
    repo = SupabaseRepository(
        client=FakeSupabaseClient(threshold_recalibration_candidate_rows=[row])
    )

    with pytest.raises(RecordNotFoundError):
        await repo.decide_recalibration_candidate(
            user_id="athlete-1",
            candidate_id="candidate-1",
            status="kept_current",
            threshold=None,
        )


@pytest.mark.asyncio
async def test_create_activity_persists_structured_activity() -> None:
    repo = SupabaseRepository(client=FakeSupabaseClient())

    activity = await repo.create_activity(
        Activity(
            user_id="athlete-1",
            sport="running",
            activity_date=date(2026, 4, 1),
            duration_seconds=3600,
            distance_meters=10_000,
            tss=75.5,
            fueling_notes="Took one gel at 30 minutes",
            source="manual",
            activity_summary={
                "schema": "activity_summary_v1",
                "load": {"primary_load": 75.5},
            },
        )
    )

    assert activity.user_id == "athlete-1"
    assert activity.sport == "running"
    assert activity.tss == 75.5
    assert activity.fueling_notes == "Took one gel at 30 minutes"
    assert activity.activity_summary["load"]["primary_load"] == 75.5
    assert activity.id is not None


@pytest.mark.asyncio
async def test_create_intervals_activity_ignores_a_duplicate_source_key() -> None:
    repo = SupabaseRepository(client=FakeSupabaseClient())
    activity = Activity(
        user_id="athlete-1",
        sport="running",
        activity_date=date(2026, 4, 1),
        source="intervals_sync",
        source_file_key="intervals:i100",
    )

    created = await repo.create_intervals_activity(activity)
    duplicate = await repo.create_intervals_activity(activity)

    assert created is not None
    assert duplicate is None


def _rpc_activity_row(**overrides: object) -> dict[str, object]:
    row: dict[str, object] = {
        "id": "00000000-0000-0000-0000-0000000000a1",
        "user_id": "athlete-1",
        "sport": "running",
        "activity_date": "2026-04-01",
        "source": "manual",
        "source_file_key": None,
    }
    row.update(overrides)
    return row


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("activity", "expected_source"),
    [
        pytest.param(
            Activity(
                id="00000000-0000-0000-0000-0000000000a1",
                user_id="athlete-1",
                sport="running",
                activity_date=date(2026, 4, 1),
                source="manual",
            ),
            {"object_key": None, "external_id": None},
            id="manual",
        ),
        pytest.param(
            Activity(
                id="00000000-0000-0000-0000-0000000000a1",
                user_id="athlete-1",
                sport="cycling",
                activity_date=date(2026, 4, 1),
                source="fit_upload",
                source_file_key="uploads/athlete-1/ride.fit",
            ),
            {"object_key": "uploads/athlete-1/ride.fit", "external_id": None},
            id="file",
        ),
        pytest.param(
            Activity(
                id="00000000-0000-0000-0000-0000000000a1",
                user_id="athlete-1",
                sport="cycling",
                activity_date=date(2026, 4, 1),
                source="intervals_sync",
                source_file_key="intervals:i100",
            ),
            {"object_key": "intervals:i100", "external_id": "i100"},
            id="intervals",
        ),
    ],
)
async def test_create_activity_uses_shadow_writer_rpc(
    activity: Activity, expected_source: dict[str, object]
) -> None:
    client = FakeRpcClient(_rpc_activity_row(source=activity.source))
    repo = SupabaseRepository(client=client)

    created = await repo.create_activity(activity)

    assert created.id == "00000000-0000-0000-0000-0000000000a1"
    assert [name for name, _ in client.calls] == ["create_activity_with_source"]
    params = client.calls[0][1]
    assert set(params) == {"p_user_id", "p_activity", "p_source"}
    assert params["p_user_id"] == "athlete-1"
    assert params["p_source"] == expected_source
    payload = cast(dict[str, Any], params["p_activity"])
    assert payload["id"] == "00000000-0000-0000-0000-0000000000a1"
    assert payload["user_id"] == "athlete-1"
    assert payload["source"] == activity.source
    assert payload["source_file_key"] == activity.source_file_key
    assert payload["summary_schema_version"] == 1
    assert payload["activity_summary"]["schema"] == "activity_summary_v1"


@pytest.mark.asyncio
@pytest.mark.parametrize("constraint", ["activity_sources_content_hash_idx", "activities_pkey"])
async def test_create_activity_recovers_only_from_upload_hash_race(
    monkeypatch, constraint: str
) -> None:
    digest = "a" * 64
    rows: list[dict[str, object]] = []
    client = FakeSupabaseClient()
    monkeypatch.setattr(client, "table", lambda name: FakeTableQuery(rows))
    repo = SupabaseRepository(client=client)
    error = PostgRESTAPIError(
        {
            "code": "23505",
            "message": f'duplicate key value violates unique constraint "{constraint}"',
        }
    )

    def lose_race(name: str, params: dict[str, Any]) -> None:
        assert name == "create_activity_with_source"
        assert params["p_source"]["content_hash"] == digest
        rows.append(
            {
                "user_id": "athlete-1",
                "activity_id": "winner",
                "content_hash": digest,
                "retired_at": None,
            }
        )
        raise error

    monkeypatch.setattr(client, "rpc", lose_race)
    activity = Activity(
        user_id="athlete-1", sport="running", activity_date=date(2026, 4, 1), source="fit_upload"
    )
    if constraint == "activity_sources_content_hash_idx":
        with pytest.raises(DuplicateActivityUploadError) as duplicate:
            await repo.create_activity(activity, content_hash=digest)
        assert duplicate.value.activity_id == "winner"
    else:
        with pytest.raises(PostgRESTAPIError) as unchanged:
            await repo.create_activity(activity, content_hash=digest)
        assert unchanged.value is error


@pytest.mark.asyncio
async def test_create_intervals_activity_uses_shadow_writer_rpc_and_maps_null_to_none() -> None:
    activity = Activity(
        id="00000000-0000-0000-0000-0000000000a1",
        user_id="athlete-1",
        sport="running",
        activity_date=date(2026, 4, 1),
        source="intervals_sync",
        source_file_key="intervals:i100",
    )
    repo = SupabaseRepository(client=FakeRpcClient(None))
    assert await repo.create_intervals_activity(activity) is None

    # PostgREST renders a NULL `returns public.activities` as an all-null object.
    client = FakeRpcClient({"id": None, "user_id": None, "sport": None, "source_count": None})
    repo = SupabaseRepository(client=client)

    assert await repo.create_intervals_activity(activity) is None
    assert client.calls[0][0] == "create_activity_with_source"
    assert client.calls[0][1]["p_source"] == {
        "object_key": "intervals:i100",
        "external_id": "i100",
    }


@pytest.mark.asyncio
async def test_create_activity_generates_an_id_when_missing() -> None:
    client = FakeRpcClient(_rpc_activity_row())
    repo = SupabaseRepository(client=client)

    await repo.create_activity(
        Activity(user_id="athlete-1", sport="running", activity_date=date(2026, 4, 1))
    )

    payload = cast(dict[str, Any], client.calls[0][1]["p_activity"])
    assert payload["id"]


@pytest.mark.asyncio
async def test_create_activity_is_idempotent_for_an_already_synced_intervals_activity() -> None:
    """Overlapping or repeated syncs offer one Intervals activity twice; that is no error."""
    repo = SupabaseRepository(client=FakeSupabaseClient())

    def intervals_activity(user_id: str) -> Activity:
        return Activity(
            user_id=user_id,
            sport="running",
            activity_date=date(2026, 4, 1),
            source="intervals_sync",
            source_file_key="intervals:i100",
        )

    first = await repo.create_activity(intervals_activity("athlete-1"))
    second = await repo.create_activity(intervals_activity("athlete-1"))
    other_athlete = await repo.create_activity(intervals_activity("athlete-2"))

    assert second.id == first.id
    assert other_athlete.id != first.id


@pytest.mark.asyncio
async def test_create_activity_raises_when_the_rpc_returns_nothing() -> None:
    repo = SupabaseRepository(client=FakeRpcClient(None))

    with pytest.raises(RuntimeError, match="did not return"):
        await repo.create_activity(
            Activity(user_id="athlete-1", sport="running", activity_date=date(2026, 4, 1))
        )


def test_activity_payload_never_writes_projection_metadata() -> None:
    """A plain update must not reset RPC-owned columns to the model defaults."""
    payload = supabase_repo._activity_payload(
        Activity(
            user_id="athlete-1",
            sport="running",
            activity_date=date(2026, 4, 1),
            presentation_state="superseded",
            source_count=3,
        )
    )

    for column in (
        "source_count",
        "field_provenance",
        "presentation_state",
        "superseded_by_activity_id",
        "materialized_at",
    ):
        assert column not in payload


@pytest.mark.asyncio
async def test_list_live_activity_sources_returns_only_live_sources_for_the_owner() -> None:
    def source_row(source_id: str, **overrides: object) -> dict[str, object]:
        row: dict[str, object] = {
            "id": source_id,
            "user_id": "athlete-1",
            "activity_id": "activity-1",
            "origin_activity_id": "activity-1",
            "provider": "unknown",
            "ingest_format": "fit",
            "retired_at": None,
            "created_at": "2026-04-01T00:00:00+00:00",
        }
        row.update(overrides)
        return row

    repo = SupabaseRepository(
        client=FakeSupabaseClient(
            activity_source_rows=[
                source_row("live"),
                source_row("retired", retired_at="2026-04-02T00:00:00+00:00"),
                source_row("other-activity", activity_id="activity-2"),
                source_row("other-user", user_id="athlete-2"),
            ]
        )
    )

    sources = await repo.list_live_activity_sources("athlete-1", "activity-1")

    assert [source.id for source in sources] == ["live"]
    assert isinstance(sources[0], ActivitySource)
    assert sources[0].ingest_format == "fit"


@pytest.mark.asyncio
async def test_create_activity_builds_summary_when_activity_has_default_summary() -> None:
    repo = SupabaseRepository(client=FakeSupabaseClient())

    activity = await repo.create_activity(
        Activity(
            user_id="athlete-1",
            sport="running",
            activity_date=date(2026, 4, 1),
            duration_seconds=3600,
            distance_meters=10_000,
            avg_hr_bpm=145,
            source="gpx_upload",
            raw_extraction={"rr_interval_count": 12},
        )
    )

    assert activity.summary_schema_version == 1
    assert activity.activity_summary["schema"] == "activity_summary_v1"
    assert activity.activity_summary["session"]["sport"] == "running"
    assert activity.activity_summary["session"]["duration_moving_s"] == 3600
    assert activity.activity_summary["heart_rate"]["avg_bpm"] == 145
    assert activity.activity_summary["data_quality"]["has_gps"] is True
    assert activity.activity_summary["data_quality"]["has_rr_intervals"] is True


@pytest.mark.asyncio
async def test_list_synced_intervals_keys_is_user_and_source_scoped() -> None:
    repo = SupabaseRepository(
        client=FakeSupabaseClient(
            activity_rows=[
                {
                    "user_id": "athlete-1",
                    "source": "intervals_sync",
                    "source_file_key": "intervals:i100",
                },
                {
                    "user_id": "athlete-1",
                    "source": "manual",
                    "source_file_key": "intervals:i200",
                },
                {
                    "user_id": "athlete-2",
                    "source": "intervals_sync",
                    "source_file_key": "intervals:i300",
                },
                {
                    "user_id": "athlete-1",
                    "source": "intervals_sync",
                    "source_file_key": None,
                },
            ]
        )
    )

    keys = await repo.list_synced_intervals_keys("athlete-1")

    assert keys == {"intervals:i100"}


@pytest.mark.asyncio
async def test_list_synced_intervals_keys_reads_every_page() -> None:
    activity_rows: list[dict[str, object]] = [
        {
            "user_id": "athlete-1",
            "source": "intervals_sync",
            "source_file_key": f"intervals:i{index:04d}",
        }
        for index in range(1001)
    ]
    repo = SupabaseRepository(client=FakeSupabaseClient(activity_rows=activity_rows))

    keys = await repo.list_synced_intervals_keys("athlete-1")

    assert len(keys) == 1001
    assert "intervals:i0000" in keys
    assert "intervals:i1000" in keys


@pytest.mark.asyncio
async def test_upsert_athlete_profile_persists_dietary_restrictions() -> None:
    repo = SupabaseRepository(client=FakeSupabaseClient())

    profile = await repo.upsert_athlete_profile(
        AthleteProfile(
            user_id="athlete-2",
            dietary_restrictions=["vegetarian", "lactose intolerant"],
            nutrition_notes="Prefers gels over real food during races",
        )
    )

    assert profile.dietary_restrictions == ["vegetarian", "lactose intolerant"]
    assert profile.nutrition_notes == "Prefers gels over real food during races"


@pytest.mark.asyncio
async def test_update_athlete_profile_fields_allows_nutrition_fields() -> None:
    repo = SupabaseRepository(client=FakeSupabaseClient())

    profile = await repo.update_athlete_profile_fields(
        "athlete-3",
        {
            "dietary_restrictions": ["vegan"],
            "nutrition_notes": "Whole food plant-based",
        },
    )

    assert profile.dietary_restrictions == ["vegan"]
    assert profile.nutrition_notes == "Whole food plant-based"


@pytest.mark.asyncio
async def test_update_athlete_profile_fields_normalizes_not_provided_hormone_status() -> None:
    repo = SupabaseRepository(client=FakeSupabaseClient())

    profile = await repo.update_athlete_profile_fields(
        "athlete-4",
        {
            "dietary_restrictions": ["mostly vegetarian with some seafood"],
            "hormone_status": "not_provided",
            "nutrition_notes": "mostly vegetarian with some seafood",
        },
    )

    assert profile.hormone_status == "not_specified"
    assert profile.dietary_restrictions == ["mostly vegetarian with some seafood"]
    assert profile.nutrition_notes == "mostly vegetarian with some seafood"


@pytest.mark.asyncio
async def test_update_athlete_profile_fields_drops_unknown_optional_profile_enums() -> None:
    repo = SupabaseRepository(client=FakeSupabaseClient())

    profile = await repo.update_athlete_profile_fields(
        "athlete-5",
        {
            "hormone_status": "irrelevant",
            "nutrition_notes": "Still save the valid sibling field",
        },
    )

    assert profile.hormone_status is None
    assert profile.nutrition_notes == "Still save the valid sibling field"


@pytest.mark.asyncio
async def test_update_athlete_profile_fields_drops_unknown_threshold_sources() -> None:
    repo = SupabaseRepository(client=FakeSupabaseClient())

    profile = await repo.update_athlete_profile_fields(
        "athlete-6",
        {
            "max_hr_source": "watch_guess",
            "weight_source": "scale",
            "nutrition_notes": "Still save the valid sibling field",
        },
    )

    assert profile.max_hr_source is None
    assert profile.weight_source is None
    assert profile.nutrition_notes == "Still save the valid sibling field"


@pytest.mark.asyncio
async def test_create_goal_persists_row_with_generated_id() -> None:
    from backend.models.training import Goal

    client = FakeSupabaseClient()
    repo = SupabaseRepository(client=client)

    created = await repo.create_goal(
        Goal(user_id="athlete-1", goal_type="event", title="A race", sport="cycling")
    )

    assert created.id is not None
    assert created.user_id == "athlete-1"
    assert created.title == "A race"


@pytest.mark.asyncio
async def test_create_training_plan_uses_atomic_rpc() -> None:
    returned_row = {
        "id": "00000000-0000-0000-0000-000000000101",
        "user_id": "athlete-1",
        "title": "Race build",
        "plan_type": "full_cycle",
        "status": "active",
        "start_date": "2026-07-06",
        "end_date": "2026-08-03",
        "target_goal_id": "00000000-0000-0000-0000-000000000201",
        "phases": [{"name": "base"}],
        "generation_context": {"source": "test"},
        "weekly_tss_target": 420.0,
        "weekly_hours_target": 7.5,
    }
    # PostgREST returns a `returns public.training_plans` RPC result as a single JSON
    # object, not an array. The fake must mirror that shape or it hides the very bug
    # that shipped: a list-shaped fake makes `rows[0]` pass while production raises
    # `KeyError: 0` on the real dict.
    client = FakeRpcClient(returned_row)
    repo = SupabaseRepository(client=client)
    plan = TrainingPlan(
        id=returned_row["id"],
        user_id="athlete-1",
        title="Race build",
        plan_type="full_cycle",
        start_date=date(2026, 7, 6),
        end_date=date(2026, 8, 3),
        target_goal_id="00000000-0000-0000-0000-000000000201",
        phases=[{"name": "base"}],
        generation_context={"source": "test"},
        weekly_tss_target=420.0,
        weekly_hours_target=7.5,
    )

    created = await repo.create_training_plan(plan)

    assert created == TrainingPlan.model_validate(returned_row)
    assert client.calls == [
        (
            "create_training_plan_atomic",
            {
                "p_plan": {
                    "id": returned_row["id"],
                    "user_id": "athlete-1",
                    "title": "Race build",
                    "plan_type": "full_cycle",
                    "status": "active",
                    "start_date": "2026-07-06",
                    "end_date": "2026-08-03",
                    "target_goal_id": "00000000-0000-0000-0000-000000000201",
                    "phases": [{"name": "base"}],
                    "generation_context": {"source": "test"},
                    "weekly_tss_target": 420.0,
                    "weekly_hours_target": 7.5,
                }
            },
        )
    ]


@pytest.mark.asyncio
async def test_get_goal_is_scoped_to_owning_user() -> None:
    client = FakeSupabaseClient(
        goal_rows=[
            {
                "id": "goal-1",
                "user_id": "athlete-1",
                "goal_type": "event",
                "title": "Other athlete goal",
            },
            {
                "id": "goal-1",
                "user_id": "athlete-2",
                "goal_type": "event",
                "title": "Own goal",
                "course_profile": {"terrain": "trail"},
            },
        ]
    )
    repo = SupabaseRepository(client=client)

    goal = await repo.get_goal("goal-1", "athlete-2")

    assert goal.user_id == "athlete-2"
    assert goal.title == "Own goal"
    assert goal.course_profile == {"terrain": "trail"}


@pytest.mark.asyncio
async def test_update_goal_is_scoped_to_owning_user() -> None:
    """A caller cannot mutate another athlete's goal by passing its id."""
    from backend.models.training import Goal

    client = FakeSupabaseClient(
        goal_rows=[
            {
                "id": "goal-1",
                "user_id": "athlete-2",
                "goal_type": "event",
                "title": "Someone else's race",
                "status": "active",
            }
        ]
    )
    repo = SupabaseRepository(client=client)

    with pytest.raises(RecordNotFoundError):
        await repo.update_goal("goal-1", "athlete-1", {"status": "abandoned"})

    # The owner can update it, and only the provided field changes.
    updated = await repo.update_goal("goal-1", "athlete-2", {"status": "completed"})
    assert isinstance(updated, Goal)
    assert updated.status == "completed"
    assert updated.title == "Someone else's race"


@pytest.mark.asyncio
async def test_update_goal_course_profile_notes_uses_atomic_rpc() -> None:
    row = {
        "id": "00000000-0000-0000-0000-000000000101",
        "user_id": "athlete-1",
        "goal_type": "event",
        "title": "Hill climb race",
        "course_profile": {"notes": "Steep final mile.", "terrain": "trail"},
    }
    client = FakeRpcClient(row)
    repo = SupabaseRepository(client=client)

    updated = await repo.update_goal_course_profile_notes(
        "00000000-0000-0000-0000-000000000101", "athlete-1", "Steep final mile."
    )

    assert isinstance(updated, Goal)
    assert updated.course_profile == row["course_profile"]
    assert client.calls == [
        (
            "update_goal_course_profile_notes_atomic",
            {
                "p_goal_id": "00000000-0000-0000-0000-000000000101",
                "p_user_id": "athlete-1",
                "p_notes": "Steep final mile.",
            },
        )
    ]

    with pytest.raises(RecordNotFoundError):
        await SupabaseRepository(client=FakeRpcClient(None)).update_goal_course_profile_notes(
            "00000000-0000-0000-0000-000000000101", "athlete-1", "Steep final mile."
        )


@pytest.mark.asyncio
async def test_repository_requires_supabase_configuration() -> None:
    repo = SupabaseRepository(client=None)
    repo._client = None

    with pytest.raises(RepositoryNotConfiguredError):
        await repo.get_athlete_profile("athlete-1")


@pytest.mark.asyncio
async def test_create_chat_message_honors_caller_message_id() -> None:
    client = FakeSupabaseClient()
    repo = SupabaseRepository(client=client)
    message_id = "63ff9606-9158-43d7-a82b-d31ef9788b7d"

    message = await repo.create_chat_message(
        thread_id="thread-1",
        user_id="athlete-1",
        role="user",
        parts=[{"type": "text", "text": "I train ~8 hours/week"}],
        message_id=message_id,
    )

    assert message.id == message_id


@pytest.mark.asyncio
async def test_create_chat_message_generates_uuid_when_message_id_omitted() -> None:
    client = FakeSupabaseClient()
    repo = SupabaseRepository(client=client)

    message = await repo.create_chat_message(
        thread_id="thread-1",
        user_id="athlete-1",
        role="assistant",
        parts=[{"type": "text", "text": "Welcome."}],
    )

    assert re.fullmatch(
        r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
        message.id,
    )


@pytest.mark.asyncio
async def test_create_chat_message_persists_json_attachments_with_honored_message_id() -> None:
    client = FakeSupabaseClient()
    repo = SupabaseRepository(client=client)
    message_id = "63ff9606-9158-43d7-a82b-d31ef9788b7d"

    message = await repo.create_chat_message(
        thread_id="thread-1",
        user_id="athlete-1",
        role="user",
        parts=[{"type": "text", "text": "Here's my workout chart"}],
        message_id=message_id,
        attachments=[
            {
                "type": "file",
                "mediaType": "image/png",
                "filename": "chart.png",
                "url": "https://example.com/chart.png",
            }
        ],
    )

    assert message.id == message_id
    assert message.attachments == [
        {
            "type": "file",
            "mediaType": "image/png",
            "filename": "chart.png",
            "url": "https://example.com/chart.png",
        }
    ]


@pytest.mark.asyncio
async def test_create_chat_message_is_idempotent_for_caller_message_id() -> None:
    message_id = "63ff9606-9158-43d7-a82b-d31ef9788b7d"
    existing: dict[str, object] = {
        "id": message_id,
        "thread_id": "thread-1",
        "user_id": "athlete-1",
        "role": "user",
        "parts": [{"type": "text", "text": "Existing"}],
        "attachments": [],
        "metadata": {},
        "created_at": "2026-06-20T12:00:00+00:00",
    }
    client = FakeSupabaseClient(chat_message_rows=[existing])
    repo = SupabaseRepository(client=client)

    message = await repo.create_chat_message(
        thread_id="thread-1",
        user_id="athlete-1",
        role="user",
        parts=[{"type": "text", "text": "Retry"}],
        message_id=message_id,
    )

    assert message.parts == [{"type": "text", "text": "Existing"}]
    assert len(client._tables["chat_messages"]._rows) == 1


@pytest.mark.asyncio
async def test_create_chat_message_does_not_write_legacy_content_column() -> None:
    # #303: `chat_messages.content` was a denormalized text mirror of `parts` and is
    # dropped by migration 20261106120000. Writing it after that migration makes
    # PostgREST reject every insert, so the repository must never send it.
    client = FakeSupabaseClient()
    repo = SupabaseRepository(client=client)

    message = await repo.create_chat_message(
        thread_id="thread-1",
        user_id="athlete-1",
        role="user",
        parts=[{"type": "text", "text": "Hello"}],
    )

    [payload] = client._tables["chat_messages"]._rows
    assert "content" not in payload
    assert payload["parts"] == [{"type": "text", "text": "Hello"}]
    assert "content" not in message.model_dump()


@pytest.mark.asyncio
async def test_chat_messages_ignore_legacy_content_in_old_schema_rows() -> None:
    # Between the app deploy and the drop migration the database still returns
    # `content`; the API must not echo it back from either read path (#303).
    message_id = "63ff9606-9158-43d7-a82b-d31ef9788b7d"
    legacy_row: dict[str, object] = {
        "id": message_id,
        "thread_id": "thread-1",
        "user_id": "athlete-1",
        "role": "user",
        "content": "Legacy mirror",
        "parts": [{"type": "text", "text": "Legacy mirror"}],
        "attachments": [],
        "metadata": {},
        "created_at": "2026-06-20T12:00:00+00:00",
    }
    repo = SupabaseRepository(client=FakeSupabaseClient(chat_message_rows=[legacy_row]))

    created = await repo.create_chat_message(
        thread_id="thread-1",
        user_id="athlete-1",
        role="user",
        parts=[{"type": "text", "text": "Retry"}],
        message_id=message_id,
    )
    listed = await repo.list_chat_messages("thread-1")

    assert [message.id for message in listed] == [message_id]
    for message in (created, *listed):
        assert "content" not in message.model_dump()
        assert message.parts == [{"type": "text", "text": "Legacy mirror"}]


@pytest.mark.asyncio
async def test_chat_message_pagination_is_stable_for_equal_timestamps() -> None:
    created_at = "2026-06-20T12:00:00+00:00"
    message_ids = (
        "00000000-0000-0000-0000-000000000001",
        "00000000-0000-0000-0000-000000000002",
        "00000000-0000-0000-0000-000000000003",
    )
    rows: list[dict[str, object]] = [
        {
            "id": message_id,
            "thread_id": "thread-1",
            "user_id": "athlete-1",
            "role": "user",
            "parts": [{"type": "text", "text": message_id}],
            "attachments": [],
            "metadata": {},
            "created_at": created_at,
        }
        for message_id in message_ids
    ]
    repo = SupabaseRepository(client=FakeSupabaseClient(chat_message_rows=rows))

    newest = await repo.list_chat_messages("thread-1", limit=2)
    older = await repo.list_chat_messages(
        "thread-1",
        limit=2,
        before=(newest[0].created_at, newest[0].id),
    )

    assert [message.id for message in newest] == [message_ids[1], message_ids[2]]
    assert [message.id for message in older] == [message_ids[0]]


@pytest.mark.asyncio
async def test_chat_message_pagination_rejects_non_uuid_cursor_id() -> None:
    repo = SupabaseRepository(client=FakeSupabaseClient())

    with pytest.raises(ValueError, match="Invalid chat message cursor"):
        await repo.list_chat_messages(
            "thread-1",
            before=(datetime(2026, 6, 20, 12, tzinfo=UTC), "not,a,uuid"),
        )


@pytest.mark.asyncio
async def test_user_chat_message_snapshot_reads_rows_and_exact_count_in_one_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # #687: legacy provenance judges uniqueness against this read, so the rows and the count
    # that proves the rows are complete must come from one PostgREST request (one statement).
    def message(message_id: int, *, thread_id: str = "thread-1", role: str = "user"):
        return {
            "id": f"00000000-0000-0000-0000-00000000000{message_id}",
            "thread_id": thread_id,
            "user_id": "athlete-1",
            "role": role,
            "parts": [{"type": "text", "text": f"Message {message_id}"}],
            "attachments": [],
            "metadata": {},
            "created_at": f"2026-06-20T12:00:0{message_id}+00:00",
        }

    rows = [
        message(3),
        message(1),
        message(2, role="assistant"),
        message(4),
        message(5, thread_id="thread-2"),
        message(6),
    ]
    client = FakeSupabaseClient(chat_message_rows=rows)
    tables: list[str] = []
    table = client.table

    def counted_table(name: str) -> FakeTableQuery:
        tables.append(name)
        return table(name)

    monkeypatch.setattr(client, "table", counted_table)
    repo = SupabaseRepository(client=client)

    messages, total = await repo.list_user_chat_message_snapshot("thread-1", limit=3)

    assert tables == ["chat_messages"]
    assert total == 4
    assert [message.parts[0]["text"] for message in messages] == [
        "Message 1",
        "Message 3",
        "Message 4",
    ]
    assert {message.role for message in messages} == {"user"}


@pytest.mark.asyncio
async def test_get_chat_thread_reads_existing_thread_without_creating_one() -> None:
    now = datetime.now(UTC).isoformat()
    client = FakeSupabaseClient(
        chat_thread_rows=[
            {
                "id": "thread-1",
                "user_id": "athlete-1",
                "state": {},
                "created_at": now,
                "updated_at": now,
            }
        ]
    )
    repo = SupabaseRepository(client=client)

    thread = await repo.get_chat_thread("athlete-1")
    missing = await repo.get_chat_thread("athlete-2")

    assert thread is not None
    assert thread.id == "thread-1"
    assert missing is None
    assert len(client._tables["chat_threads"]._rows) == 1


@pytest.mark.asyncio
async def test_list_chat_messages_for_search_enforces_user_thread_role_date_and_cursor() -> None:
    msg_ids = (
        "00000000-0000-0000-0000-000000000001",
        "00000000-0000-0000-0000-000000000002",
        "00000000-0000-0000-0000-000000000003",
        "00000000-0000-0000-0000-000000000004",
    )
    rows: list[dict[str, object]] = [
        {
            "id": msg_ids[0],
            "thread_id": "thread-1",
            "user_id": "athlete-1",
            "role": "user",
            "parts": [{"type": "text", "text": "Older note"}],
            "attachments": [],
            "metadata": {},
            "created_at": "2026-06-18T10:00:00+00:00",
        },
        {
            "id": msg_ids[1],
            "thread_id": "thread-1",
            "user_id": "athlete-1",
            "role": "assistant",
            "parts": [{"type": "text", "text": "Coach reply"}],
            "attachments": [],
            "metadata": {},
            "created_at": "2026-06-19T10:00:00+00:00",
        },
        {
            "id": msg_ids[2],
            "thread_id": "thread-1",
            "user_id": "athlete-1",
            "role": "user",
            "parts": [{"type": "text", "text": "Newer note"}],
            "attachments": [],
            "metadata": {},
            "created_at": "2026-06-20T10:00:00+00:00",
        },
        {
            "id": msg_ids[3],
            "thread_id": "thread-1",
            "user_id": "athlete-2",
            "role": "user",
            "parts": [{"type": "text", "text": "Other athlete row"}],
            "attachments": [],
            "metadata": {},
            "created_at": "2026-06-20T11:00:00+00:00",
        },
    ]
    repo = SupabaseRepository(client=FakeSupabaseClient(chat_message_rows=rows))

    first_page = await repo.list_chat_messages_for_search(
        user_id="athlete-1",
        thread_ids=["thread-1"],
        role="user",
        limit=1,
    )
    assert [m.id for m in first_page] == [msg_ids[2]]

    second_page = await repo.list_chat_messages_for_search(
        user_id="athlete-1",
        thread_ids=["thread-1"],
        role="user",
        before_cursor=(first_page[0].created_at, first_page[0].id),
        limit=5,
    )
    assert [m.id for m in second_page] == [msg_ids[0]]

    bounded = await repo.list_chat_messages_for_search(
        user_id="athlete-1",
        thread_ids=["thread-1"],
        date_bounds=(
            datetime(2026, 6, 19, 0, 0, 0, tzinfo=UTC),
            datetime(2026, 6, 19, 23, 59, 59, 999999, tzinfo=UTC),
        ),
    )
    assert [m.id for m in bounded] == [msg_ids[1]]

    assert await repo.list_chat_messages_for_search(user_id="athlete-1", thread_ids=[]) == []

    with pytest.raises(ValueError, match="Invalid chat message cursor"):
        await repo.list_chat_messages_for_search(
            user_id="athlete-1",
            thread_ids=["thread-1"],
            before_cursor=(datetime(2026, 6, 20, 12, tzinfo=UTC), "bad-cursor"),
        )


@pytest.mark.asyncio
async def test_chat_model_state_compare_and_swap_preserves_transcript() -> None:
    now = datetime.now(UTC)
    state_row: dict[str, object] = {
        "thread_id": "thread-1",
        "user_id": "athlete-1",
        "items": [{"role": "user", "content": "old"}],
        "coaching_memory": [],
        "compaction_metadata": {},
        "schema_version": 1,
        "version": 3,
        "lease_id": "lease-1",
        "lease_expires_at": (now + timedelta(minutes=5)).isoformat(),
        "created_at": "2026-06-20T12:00:00+00:00",
        "updated_at": "2026-06-20T12:00:00+00:00",
    }
    transcript: list[dict[str, object]] = [{"id": "message-1", "thread_id": "thread-1"}]
    client = FakeSupabaseClient(
        chat_model_state_rows=[state_row],
        chat_message_rows=transcript,
    )
    repo = SupabaseRepository(client=client)

    updated = await repo.replace_chat_model_state(
        thread_id="thread-1",
        user_id="athlete-1",
        replacement=ChatModelStateReplaceRequest(
            expected_version=3,
            lease_id="lease-1",
            items=[{"role": "user", "content": "compacted"}],
            coaching_memory=[],
            compaction_metadata={"trigger": "token_threshold"},
        ),
    )

    assert updated.version == 4
    assert updated.items == [{"role": "user", "content": "compacted"}]
    assert client._tables["chat_messages"]._rows == transcript


@pytest.mark.asyncio
async def test_chat_turn_lease_status_returns_only_an_active_unexpired_lease() -> None:
    now = datetime.now(UTC)
    client = FakeSupabaseClient(
        chat_model_state_rows=[
            {
                "thread_id": "thread-1",
                "user_id": "athlete-1",
                "items": [{"role": "user", "content": "private replay state"}],
                "coaching_memory": [],
                "compaction_metadata": {},
                "schema_version": 1,
                "version": 3,
                "lease_id": "lease-owner",
                "lease_expires_at": (now + timedelta(minutes=5)).isoformat(),
                "created_at": now.isoformat(),
                "updated_at": now.isoformat(),
            }
        ]
    )
    repo = SupabaseRepository(client=client)

    status = await repo.get_chat_turn_lease_status(thread_id="thread-1", user_id="athlete-1")

    assert status.in_flight is True
    assert status.expires_at is not None
    assert status.model_dump() == {
        "expires_at": status.expires_at,
        "in_flight": True,
        "turn_id": "a645025325022d41aae336a291fefd18c5bc2558750cf1b717caf5c67153b694",
    }
    await repo.renew_chat_turn_lease(
        thread_id="thread-1", user_id="athlete-1", lease_id="lease-owner", ttl_seconds=60
    )
    renewed = await repo.get_chat_turn_lease_status(thread_id="thread-1", user_id="athlete-1")
    assert renewed.expires_at != status.expires_at
    assert renewed.turn_id == status.turn_id


@pytest.mark.asyncio
async def test_chat_turn_lease_renewal_requires_the_current_unexpired_owner() -> None:
    now = datetime.now(UTC)
    client = FakeSupabaseClient(
        chat_model_state_rows=[
            {
                "thread_id": "thread-1",
                "user_id": "athlete-1",
                "items": [],
                "coaching_memory": [],
                "compaction_metadata": {},
                "schema_version": 1,
                "version": 3,
                "lease_id": "lease-owner",
                "lease_expires_at": (now + timedelta(seconds=1)).isoformat(),
                "created_at": now.isoformat(),
                "updated_at": now.isoformat(),
            }
        ]
    )
    repo = SupabaseRepository(client=client)

    renewed = await repo.renew_chat_turn_lease(
        thread_id="thread-1",
        user_id="athlete-1",
        lease_id="lease-owner",
        ttl_seconds=60,
    )

    assert renewed.lease_expires_at is not None
    assert renewed.lease_expires_at > now
    with pytest.raises(ValueError, match="no longer owned"):
        await repo.renew_chat_turn_lease(
            thread_id="thread-1",
            user_id="athlete-1",
            lease_id="another-request",
            ttl_seconds=60,
        )

    expired_client = FakeSupabaseClient(
        chat_model_state_rows=[
            {
                "thread_id": "thread-1",
                "user_id": "athlete-1",
                "items": [],
                "coaching_memory": [],
                "compaction_metadata": {},
                "schema_version": 1,
                "version": 3,
                "lease_id": "lease-owner",
                "lease_expires_at": (now - timedelta(seconds=1)).isoformat(),
                "created_at": now.isoformat(),
                "updated_at": now.isoformat(),
            }
        ]
    )
    expired_repo = SupabaseRepository(client=expired_client)
    with pytest.raises(ValueError, match="no longer owned"):
        await expired_repo.renew_chat_turn_lease(
            thread_id="thread-1",
            user_id="athlete-1",
            lease_id="lease-owner",
            ttl_seconds=60,
        )


@pytest.mark.asyncio
async def test_chat_model_state_initialization_recovers_from_concurrent_insert() -> None:
    now = datetime.now(UTC).isoformat()
    concurrent_row: dict[str, object] = {
        "thread_id": "thread-1",
        "user_id": "athlete-1",
        "items": [{"role": "user", "content": "concurrent"}],
        "coaching_memory": [],
        "compaction_metadata": {},
        "schema_version": 1,
        "version": 1,
        "lease_id": None,
        "lease_expires_at": None,
        "created_at": now,
        "updated_at": now,
    }

    class ConcurrentQuery:
        def __init__(self, client: "ConcurrentClient") -> None:
            self.client = client
            self.operation = "select"

        def select(self, *_columns: str) -> "ConcurrentQuery":
            return self

        def eq(self, *_args: object) -> "ConcurrentQuery":
            return self

        def upsert(self, *_args: object, **_kwargs: object) -> "ConcurrentQuery":
            self.operation = "upsert"
            return self

        async def execute(self) -> FakeResponse:
            if self.operation == "upsert":
                self.client.inserted = True
                return FakeResponse([])
            return FakeResponse([concurrent_row] if self.client.inserted else [])

    class ConcurrentClient:
        inserted = False

        def table(self, table_name: str) -> ConcurrentQuery:
            assert table_name == "chat_model_states"
            return ConcurrentQuery(self)

    state = await SupabaseRepository(client=ConcurrentClient()).get_or_create_chat_model_state(
        thread_id="thread-1", user_id="athlete-1"
    )

    assert state.version == 1
    assert state.items == [{"role": "user", "content": "concurrent"}]


@pytest.mark.asyncio
async def test_chat_model_state_replace_rejects_non_owner_lease() -> None:
    now = datetime.now(UTC)
    original_items = [{"role": "user", "content": "owned"}]
    client = FakeSupabaseClient(
        chat_model_state_rows=[
            {
                "thread_id": "thread-1",
                "user_id": "athlete-1",
                "items": original_items,
                "coaching_memory": [],
                "compaction_metadata": {},
                "schema_version": 1,
                "version": 3,
                "lease_id": "lease-owner",
                "lease_expires_at": (now + timedelta(minutes=5)).isoformat(),
                "created_at": now.isoformat(),
                "updated_at": now.isoformat(),
            }
        ]
    )
    repo = SupabaseRepository(client=client)

    with pytest.raises(ValueError, match="lease or version conflict"):
        await repo.replace_chat_model_state(
            thread_id="thread-1",
            user_id="athlete-1",
            replacement=ChatModelStateReplaceRequest(
                expected_version=3,
                lease_id="other-lease",
                items=[{"role": "user", "content": "intruder"}],
                coaching_memory=[],
                compaction_metadata={},
            ),
        )

    assert client._tables["chat_model_states"]._rows[0]["items"] == original_items


@pytest.mark.asyncio
async def test_chat_model_state_rejects_stale_version() -> None:
    now = datetime.now(UTC)
    client = FakeSupabaseClient(
        chat_model_state_rows=[
            {
                "thread_id": "thread-1",
                "user_id": "athlete-1",
                "items": [],
                "coaching_memory": [],
                "compaction_metadata": {},
                "schema_version": 1,
                "version": 4,
                "lease_id": "lease-1",
                "lease_expires_at": (now + timedelta(minutes=5)).isoformat(),
                "created_at": "2026-06-20T12:00:00+00:00",
                "updated_at": "2026-06-20T12:00:00+00:00",
            }
        ]
    )
    repo = SupabaseRepository(client=client)

    with pytest.raises(ValueError, match="lease or version conflict"):
        await repo.replace_chat_model_state(
            thread_id="thread-1",
            user_id="athlete-1",
            replacement=ChatModelStateReplaceRequest(
                expected_version=3,
                lease_id="lease-1",
                items=[],
                coaching_memory=[],
                compaction_metadata={},
            ),
        )


@pytest.mark.asyncio
async def test_chat_turn_lease_rejects_active_owner_and_allows_expired_lease() -> None:
    now = datetime.now(UTC)
    client = FakeSupabaseClient(
        chat_model_state_rows=[
            {
                "thread_id": "thread-1",
                "user_id": "athlete-1",
                "items": [],
                "coaching_memory": [],
                "compaction_metadata": {},
                "schema_version": 1,
                "version": 1,
                "lease_id": "old-lease",
                "lease_expires_at": (now - timedelta(seconds=1)).isoformat(),
                "created_at": now.isoformat(),
                "updated_at": now.isoformat(),
            }
        ]
    )
    repo = SupabaseRepository(client=client)

    leased = await repo.acquire_chat_turn_lease(
        thread_id="thread-1",
        user_id="athlete-1",
        lease_id="new-lease",
        ttl_seconds=60,
    )
    retried = await repo.acquire_chat_turn_lease(
        thread_id="thread-1",
        user_id="athlete-1",
        lease_id="new-lease",
        ttl_seconds=60,
    )

    assert leased.lease_id == "new-lease"
    assert retried.version == leased.version
    with pytest.raises(ValueError, match="already in progress"):
        await repo.acquire_chat_turn_lease(
            thread_id="thread-1",
            user_id="athlete-1",
            lease_id="other-lease",
            ttl_seconds=60,
        )


def _schema_cache_miss_error(table: str = "public.chat_model_states") -> PostgRESTAPIError:
    """Build the PostgREST PGRST205 error seen after a deploy reloads the schema cache."""
    return PostgRESTAPIError(
        {
            "code": "PGRST205",
            "message": f"Could not find the table '{table}' in the schema cache",
            "details": None,
            "hint": None,
        }
    )


class _FailOnceClient:
    """Wraps a fake client and raises ``error`` on the first ``execute()`` call only.

    Reproduces the PostgREST schema-cache reload window: the first request after a
    deploy/migration returns PGRST205, a moment later the same call succeeds.
    """

    def __init__(self, inner: FakeSupabaseClient, error: Exception) -> None:
        self._inner = inner
        self._error = error
        self.calls = 0

    def table(self, table_name: str) -> FakeTableQuery:
        query = self._inner.table(table_name)
        original_execute = query.execute
        owner = self

        async def execute() -> FakeResponse:
            owner.calls += 1
            if owner.calls == 1:
                raise owner._error
            return await original_execute()

        # Deliberately monkeypatches this query instance's execute to inject a
        # transient failure; the checker forbids assigning to a method.
        query.execute = execute  # type: ignore[method-assign]
        return query


def _model_state_row(*, version: int = 1) -> dict[str, object]:
    now = datetime.now(UTC).isoformat()
    return {
        "thread_id": "thread-1",
        "user_id": "athlete-1",
        "items": [],
        "coaching_memory": [],
        "compaction_metadata": {},
        "schema_version": 1,
        "version": version,
        "lease_id": None,
        "lease_expires_at": None,
        "created_at": now,
        "updated_at": now,
    }


@pytest.mark.asyncio
async def test_acquire_chat_turn_lease_retries_through_schema_cache_reload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Prove-It (Sentry PYTHON-FASTAPI-6): a transient PGRST205 schema-cache miss
    after a deploy must be retried, not surfaced as a 503 that degrades chat."""
    monkeypatch.setattr(supabase_repo, "_SCHEMA_CACHE_RETRY_BACKOFF_SECONDS", 0.0)
    client = _FailOnceClient(
        FakeSupabaseClient(chat_model_state_rows=[_model_state_row()]),
        _schema_cache_miss_error(),
    )
    repo = SupabaseRepository(client=client)

    leased = await repo.acquire_chat_turn_lease(
        thread_id="thread-1",
        user_id="athlete-1",
        lease_id="lease-1",
        ttl_seconds=60,
    )

    assert leased.lease_id == "lease-1"
    assert client.calls >= 2, "lease acquire should have retried past the schema-cache miss"


@pytest.mark.asyncio
async def test_acquire_chat_turn_lease_does_not_retry_unrelated_api_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only PGRST205 is transient; other PostgREST errors must surface immediately
    so we neither mask real failures nor burn the client's lease-acquire timeout."""
    monkeypatch.setattr(supabase_repo, "_SCHEMA_CACHE_RETRY_BACKOFF_SECONDS", 0.0)
    permission_error = PostgRESTAPIError(
        {"code": "42501", "message": "permission denied", "details": None, "hint": None}
    )
    client = _FailOnceClient(
        FakeSupabaseClient(chat_model_state_rows=[_model_state_row()]),
        permission_error,
    )
    repo = SupabaseRepository(client=client)

    with pytest.raises(PostgRESTAPIError) as excinfo:
        await repo.acquire_chat_turn_lease(
            thread_id="thread-1",
            user_id="athlete-1",
            lease_id="lease-1",
            ttl_seconds=60,
        )

    assert excinfo.value.code == "42501"
    assert client.calls == 1, "non-transient errors must not be retried"


@pytest.mark.asyncio
async def test_schedule_workouts_delete_removes_only_future_scheduled_unmatched() -> None:
    """The cleanup primitive must never touch history: completed/matched rows and
    past-dated rows survive; only future scheduled + unmatched rows are deleted."""
    plan_id = "00000000-0000-0000-0000-000000000010"
    rows: list[dict[str, object]] = [
        # Past scheduled — kept (before from_date).
        _plan_workout_row(
            id="past-scheduled",
            workout_date="2026-07-01",
            status="scheduled",
            actual_activity_id=None,
        ),
        # Future completed/matched — kept (history).
        _plan_workout_row(
            id="future-completed",
            workout_date="2026-07-10",
            status="completed",
            actual_activity_id="act-1",
        ),
        # Future scheduled but matched (defensive) — kept.
        _plan_workout_row(
            id="future-scheduled-matched",
            workout_date="2026-07-11",
            status="scheduled",
            actual_activity_id="act-2",
        ),
        # Future scheduled + unmatched — the only row that should go.
        _plan_workout_row(
            id="future-scheduled",
            workout_date="2026-07-12",
            status="scheduled",
            actual_activity_id=None,
        ),
        # Another athlete's future scheduled row — never touched.
        _plan_workout_row(
            id="other-user",
            user_id="athlete-2",
            workout_date="2026-07-12",
            status="scheduled",
            actual_activity_id=None,
        ),
    ]
    client = FakeSupabaseClient(plan_workout_rows=rows)
    repo = SupabaseRepository(client=client)

    removed = await repo.delete_future_scheduled_workouts("athlete-1", plan_id, date(2026, 7, 5))

    assert removed == 1
    remaining_ids = {row["id"] for row in client._tables["plan_workouts"]._rows}
    assert remaining_ids == {
        "past-scheduled",
        "future-completed",
        "future-scheduled-matched",
        "other-user",
    }


@pytest.mark.asyncio
async def test_schedule_overrides_read_between_filters_date_range() -> None:
    """list_schedule_overrides_between returns only this athlete's rows in range."""
    rows: list[dict[str, object]] = [
        {"user_id": "athlete-1", "override_date": "2026-07-04", "available": False},
        {"user_id": "athlete-1", "override_date": "2026-12-20", "available": False},
        {
            "user_id": "athlete-1",
            "override_date": "2026-12-27",
            "available": True,
            "max_hours": 1.0,
        },
        {"user_id": "athlete-2", "override_date": "2026-12-21", "available": False},
    ]
    client = FakeSupabaseClient(schedule_override_rows=rows)
    repo = SupabaseRepository(client=client)

    overrides = await repo.list_schedule_overrides_between(
        "athlete-1", start=date(2026, 12, 1), end=date(2026, 12, 31)
    )

    assert [ov.override_date for ov in overrides] == [date(2026, 12, 20), date(2026, 12, 27)]
    assert all(ov.user_id == "athlete-1" for ov in overrides)


def test_athlete_profile_specialization_pct_defaults_to_none() -> None:
    """Regression guard: default must be None, not 80 (issue #254).

    If this fails someone reverted int|None=None back to int=80 in athlete.py.
    """
    profile = AthleteProfile(user_id="x")
    assert profile.specialization_pct is None


def test_onboarding_collected_null_values_are_preserved() -> None:
    """Legacy DB rows with null section flags must not raise ValidationError."""
    profile = AthleteProfile.model_validate(
        {
            "user_id": "u1",
            "onboarding_collected": {"nutrition": None, "goals": True},
        }
    )
    assert profile.onboarding_collected == {"nutrition": None, "goals": True}


def test_onboarding_collected_missing_or_non_dict_coerced_to_empty() -> None:
    """A missing or non-dict value must fall back to an empty dict, not crash."""
    for bad_value in (None, "yes", [], 42):
        profile = AthleteProfile.model_validate(
            {"user_id": "u1", "onboarding_collected": bad_value}
        )
        assert profile.onboarding_collected == {}, f"expected {{}} for {bad_value!r}"


def test_onboarding_collected_string_false_coerced_to_bool_false() -> None:
    """Legacy DB rows with string 'false' or '0' must not be flipped to True by bool()."""
    profile = AthleteProfile.model_validate(
        {
            "user_id": "u1",
            "onboarding_collected": {
                "nutrition": "false",
                "goals": "0",
                "training": "true",
                "metrics": "1",
                "completed": True,
            },
        }
    )
    assert profile.onboarding_collected == {
        "nutrition": False,
        "goals": False,
        "training": True,
        "metrics": True,
        "completed": True,
    }


@pytest.mark.asyncio
async def test_update_athlete_profile_fields_drops_null_specialization_pct() -> None:
    """None specialization_pct must be excluded from the upsert payload.

    A multi-sport athlete may have no single-sport specialization. The AI sends
    specialization_pct=None; the repo filter must drop it so Postgres is never asked
    to store an explicit NULL on a partial update (preserving whatever was stored).
    """
    client = FakeSupabaseClient()
    repo = SupabaseRepository(client=client)

    await repo.update_athlete_profile_fields(
        "athlete-multi",
        {
            "primary_sports": ["cycling", "running"],
            "specialization_pct": None,
            "weekly_available_hours": 8,
        },
    )

    # FakeSupabaseClient.table() returns a fresh query builder each call, so _upserted_payload
    # lives only on the ephemeral instance. execute() appends to the shared _rows list though,
    # so inspect the row that landed in the backing store.
    rows = client._tables["athlete_profiles"]._rows
    assert len(rows) == 1, f"expected 1 row after upsert, got {len(rows)}"
    upserted = rows[0]
    assert "specialization_pct" not in upserted, (
        "specialization_pct=None must be filtered out before reaching the DB"
    )
    assert upserted.get("primary_sports") == ["cycling", "running"]
    assert upserted.get("weekly_available_hours") == 8


@pytest.mark.asyncio
async def test_upsert_athlete_profile_allows_null_specialization_pct() -> None:
    """upsert_athlete_profile must tolerate specialization_pct=None on the model.

    Multi-sport athletes have no single-sport specialization. The column is nullable
    after migration 20260624055541, so the model must accept None and the upsert must succeed.

    Unlike update_athlete_profile_fields (which filters out None values), upsert sends
    the full model_dump payload — specialization_pct is present as explicit null.
    After migration 20260624055541 the column accepts null, so this reaches the DB correctly.
    """
    client = FakeSupabaseClient()
    repo = SupabaseRepository(client=client)

    profile = AthleteProfile(
        user_id="athlete-multi2",
        primary_sports=["cycling", "running"],
        specialization_pct=None,
    )
    assert profile.specialization_pct is None

    saved = await repo.upsert_athlete_profile(profile)
    assert saved.user_id == "athlete-multi2"
    assert saved.specialization_pct is None

    # Verify the upsert payload explicitly contains specialization_pct=None (not omitted).
    # upsert_athlete_profile uses model_dump and sends all fields; it is the nullable
    # column (migration 20260624055541) that makes this safe.  Contrast with
    # update_athlete_profile_fields which drops None values via _safe_athlete_profile_fields.
    # FakeSupabaseClient.table() returns a fresh query builder each call; use _rows instead
    # (execute() appends to the shared backing list).
    rows = client._tables["athlete_profiles"]._rows
    assert len(rows) == 1, f"expected 1 row after upsert, got {len(rows)}"
    payload = rows[0]
    assert "specialization_pct" in payload, (
        "upsert_athlete_profile must send specialization_pct explicitly (as null), "
        "not omit it — omission would be semantically ambiguous in a full upsert"
    )
    assert payload["specialization_pct"] is None


def test_activity_payload_keys_match_the_rpc_allowlist() -> None:
    """The RPC raises 22023 on keys outside its allowlist, so drift must fail here."""
    migration = next(Path("supabase/migrations").glob("*_activity_sources.sql")).read_text()
    allowlist_block = migration.split("v_key <> all (array[", 1)[1].split("])", 1)[0]
    allowed = set(re.findall(r"'([a-z_]+)'", allowlist_block))

    payload = supabase_repo._activity_payload(
        Activity(user_id="athlete-1", sport="running", activity_date=date(2026, 4, 1))
    )

    assert set(payload) == allowed


@pytest.mark.asyncio
async def test_manual_activity_rpc_payload_is_exact() -> None:
    client = FakeRpcClient(_rpc_activity_row())
    repo = SupabaseRepository(client=client)

    await repo.create_activity(
        Activity(
            id="00000000-0000-0000-0000-0000000000a1",
            user_id="athlete-1",
            sport="running",
            activity_date=date(2026, 4, 1),
            duration_seconds=1800,
            activity_summary={"schema": "activity_summary_v1"},
        )
    )

    expected: dict[str, object] = dict.fromkeys(
        [
            "started_at",
            "distance_meters",
            "elevation_gain_meters",
            "avg_hr_bpm",
            "max_hr_bpm",
            "avg_power_watts",
            "normalized_power_watts",
            "avg_pace_sec_per_km",
            "avg_cadence_rpm",
            "tss",
            "intensity_factor",
            "zone_distribution",
            "rpe",
            "athlete_notes",
            "fatigue_notes",
            "fueling_notes",
            "source_file_key",
            "raw_extraction",
            "planned_workout_id",
        ]
    )
    expected.update(
        {
            "id": "00000000-0000-0000-0000-0000000000a1",
            "user_id": "athlete-1",
            "sport": "running",
            "activity_date": "2026-04-01",
            "duration_seconds": 1800,
            "source": "manual",
            "summary_schema_version": 1,
            "activity_summary": {"schema": "activity_summary_v1"},
        }
    )
    assert client.calls[0][1]["p_activity"] == expected


class _EventLoopProbeClient:
    """Fake client whose ``execute()`` stays pending until another coroutine runs.

    Each ``execute()`` awaits an ``asyncio.Event`` that only a sibling coroutine sets. If
    the repository did not hand the loop back while its PostgREST request was pending
    (for example by calling a blocking ``execute()``), the sibling never runs and the
    wait times out, so the test fails deterministically rather than on timing.
    """

    def __init__(self, inner: FakeSupabaseClient) -> None:
        self._inner = inner
        self.loop_was_free: list[bool] = []
        self.loop_ticked = asyncio.Event()

    def table(self, table_name: str) -> FakeTableQuery:
        return self._probe(self._inner.table(table_name))

    def _probe(self, query: FakeTableQuery) -> FakeTableQuery:
        original_execute = query.execute
        owner = self

        async def execute() -> FakeResponse:
            try:
                await asyncio.wait_for(owner.loop_ticked.wait(), timeout=1.0)
            except TimeoutError:
                owner.loop_was_free.append(False)
            else:
                owner.loop_was_free.append(True)
            return await original_execute()

        # Deliberately monkeypatches this query instance's execute to observe the event
        # loop; the checker forbids assigning to a method.
        query.execute = execute  # type: ignore[method-assign]
        return query


async def _run_while_probing_loop(client: _EventLoopProbeClient, operation: Awaitable[object]):
    async def tick() -> None:
        # Yield once so this only runs if the repository coroutine gave the loop back.
        await asyncio.sleep(0)
        client.loop_ticked.set()

    result, _ = await asyncio.gather(operation, tick())
    return result


@pytest.mark.asyncio
async def test_repository_reads_do_not_block_the_event_loop() -> None:
    """Regression for #283: a pending PostgREST read must not hold the event loop."""
    inner = FakeSupabaseClient(
        athlete_rows=[{"user_id": "athlete-1", "primary_sports": ["cycling"]}],
    )
    client = _EventLoopProbeClient(inner)
    repo = SupabaseRepository(client=client)

    profile = await _run_while_probing_loop(client, repo.get_athlete_profile("athlete-1"))

    assert isinstance(profile, AthleteProfile)
    assert client.loop_was_free == [True]


@pytest.mark.asyncio
async def test_repository_writes_do_not_block_the_event_loop() -> None:
    """Regression for #283: writes await the async client just like reads."""
    inner = FakeSupabaseClient()
    client = _EventLoopProbeClient(inner)
    repo = SupabaseRepository(client=client)

    await _run_while_probing_loop(
        client,
        repo.upsert_athlete_profile(AthleteProfile(user_id="athlete-1")),
    )

    assert client.loop_was_free == [True]
    assert inner._tables["athlete_profiles"]._rows[0]["user_id"] == "athlete-1"


def test_default_client_is_the_async_supabase_client(monkeypatch) -> None:
    # #556: the repository is built at import time, so the async client must come from
    # the synchronous constructor rather than the ``acreate_client`` coroutine.
    monkeypatch.setattr(supabase_repo.settings, "supabase_url", "https://project.supabase.co")
    monkeypatch.setattr(supabase_repo.settings, "supabase_service_role_key", "service-role-key")

    repo = SupabaseRepository()

    assert isinstance(repo._require_client(), supabase_repo.SupabaseAsyncClient)


@pytest.mark.asyncio
async def test_aclose_closes_the_postgrest_pool() -> None:
    client = AsyncMock()
    repo = SupabaseRepository(client=client)

    await repo.aclose()

    client.postgrest.aclose.assert_awaited_once()


@pytest.mark.asyncio
async def test_aclose_is_a_no_op_when_supabase_is_not_configured(monkeypatch) -> None:
    monkeypatch.setattr(supabase_repo.settings, "supabase_url", None)

    repo = SupabaseRepository()

    await repo.aclose()


@pytest.mark.asyncio
async def test_confirm_active_threshold_marks_only_the_athletes_active_row_user_confirmed() -> None:
    inner = FakeSupabaseClient(
        threshold_rows=[
            {"user_id": "athlete-1", "sport": "cycling", "superseded_at": None, "source": "auto"},
            {
                "user_id": "athlete-1",
                "sport": "cycling",
                "superseded_at": "2026-01-01T00:00:00+00:00",
                "source": "auto",
            },
            {"user_id": "athlete-1", "sport": "running", "superseded_at": None, "source": "auto"},
            {"user_id": "athlete-2", "sport": "cycling", "superseded_at": None, "source": "auto"},
        ]
    )
    client = _EventLoopProbeClient(inner)
    repo = SupabaseRepository(client=client)

    await _run_while_probing_loop(client, repo.confirm_active_threshold("athlete-1", "cycling"))

    assert client.loop_was_free == [True]
    rows = inner._tables["sport_thresholds"]._rows
    assert [row["source"] for row in rows] == ["user", "auto", "auto", "auto"]
    assert rows[0]["estimation_method"] == "manual"
    assert rows[0]["confidence"] == "high"


async def test_load_sample_limit_counts_only_usable_activities() -> None:
    rows: list[dict[str, object]] = [
        {"user_id": "athlete", "activity_date": "2026-12-06", "tss": 0, "duration_seconds": 3600},
        {"user_id": "athlete", "activity_date": "2026-12-05", "tss": 30, "duration_seconds": 1199},
        {"user_id": "athlete", "activity_date": "2026-12-04", "tss": 40, "duration_seconds": 1200},
        {"user_id": "athlete", "activity_date": "2026-12-03", "tss": 50, "duration_seconds": 3600},
    ]
    repo = SupabaseRepository(client=FakeSupabaseClient(activity_rows=rows))
    assert await repo.list_activity_load_samples("athlete", since=date(2026, 12, 1), limit=1) == [
        (40, 1200)
    ]


async def test_list_plan_load_prescriptions_respects_horizon_and_limit() -> None:
    start = date(2026, 12, 1)
    rows: list[dict[str, object]] = [
        {
            "plan_id": "other" if offset == 0 else "plan",
            "workout_date": (start + timedelta(days=offset)).isoformat(),
            "sport": "running",
            "workout_type": "endurance",
            "target_tss": 40,
            "status": "scheduled",
            "actual_activity_id": None,
        }
        for offset in range(-1, 4)
    ]
    repo = SupabaseRepository(client=FakeSupabaseClient(plan_workout_rows=rows))
    assert not await repo.list_plan_load_prescriptions("plan", start=start, end=start, limit=1)
    workouts = await repo.list_plan_load_prescriptions(
        "plan", start=start, end=start + timedelta(days=2), limit=1
    )
    assert [w.workout_date for w in workouts] == [start + timedelta(days=1)]


async def test_has_activities_between_scopes_user_and_dates() -> None:
    client = FakeSupabaseClient(
        activity_rows=[
            {"id": "old", "user_id": "athlete-1", "activity_date": "2026-01-01"},
            {"id": "other", "user_id": "athlete-2", "activity_date": "2026-01-02"},
            {"id": "new", "user_id": "athlete-1", "activity_date": "2026-01-03"},
        ]
    )
    repo = SupabaseRepository(client=client)
    assert not await repo.has_activities_between(
        "athlete-1", start=date(2026, 1, 2), end=date(2026, 1, 2)
    )
    assert await repo.has_activities_between(
        "athlete-1", start=date(2026, 1, 2), end=date(2026, 1, 3)
    )
