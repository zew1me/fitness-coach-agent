"""Tests for the plan lifecycle endpoints:

- POST /api/engine/generate-plan-structure regeneration cleanup (Task 2)
- POST /api/engine/adjust-plan future-in-place editing (Task 3)
- POST /api/engine/update-schedule typed validation (Task 7)

The regenerate/adjust tests drive the *real* SupabaseRepository against the
in-memory FakeSupabaseClient so the supersede + delete + recompose interaction is
exercised end-to-end, not stubbed.
"""

from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest
from httpx import ASGITransport, AsyncClient

import api.index as api_index
from backend.models.auth import UserContext
from backend.repos.supabase_repo import SupabaseRepository
from tests.python.test_supabase_repo import FakeSupabaseClient

TODAY = datetime.now(UTC).date()


def _user_context() -> UserContext:
    return UserContext(
        user_id="athlete-1",
        scopes=["plans:write"],
        client_id="test-client",
        grant_id="grant-1",
    )


def _seeded_client() -> FakeSupabaseClient:
    """A fake DB with an athlete profile + one active event goal ~9 weeks out."""
    return FakeSupabaseClient(
        athlete_rows=[
            {
                "user_id": "athlete-1",
                "primary_sports": ["cycling"],
                "weekly_available_hours": 8.0,
                "coaching_state": "active",
            }
        ],
        goal_rows=[
            {
                "id": "goal-1",
                "user_id": "athlete-1",
                "goal_type": "event",
                "title": "Gran Fondo",
                "sport": "cycling",
                "target_date": (TODAY + timedelta(weeks=9)).isoformat(),
                "status": "active",
                "priority": 1,
            }
        ],
    )


async def _post(path: str, body: dict[str, Any]) -> Any:
    transport = ASGITransport(app=api_index.app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        return await client.post(path, json=body)


async def _get(path: str, params: dict[str, Any]) -> Any:
    transport = ASGITransport(app=api_index.app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        return await client.get(path, params=params)


@pytest.fixture
def as_athlete():
    api_index.app.dependency_overrides[api_index.require_user_context] = _user_context
    yield
    api_index.app.dependency_overrides.clear()


def _future_planned_by_date(client: FakeSupabaseClient) -> dict[str, list[dict[str, Any]]]:
    """Group future scheduled plan_workout rows by date."""
    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in client._tables["plan_workouts"]._rows:
        if str(row["workout_date"]) >= TODAY.isoformat() and row.get("status") == "scheduled":
            grouped.setdefault(str(row["workout_date"]), []).append(row)
    return grouped


@pytest.mark.usefixtures("as_athlete")
class TestRegenerateCleansCalendar:
    async def test_regenerate_calendar_single_timeline(self, monkeypatch) -> None:
        client = _seeded_client()
        monkeypatch.setattr(api_index, "repo", SupabaseRepository(client=client))

        first = await _post("/api/engine/generate-plan-structure", {"goal_id": "goal-1"})
        assert first.status_code == 200, first.text
        second = await _post("/api/engine/generate-plan-structure", {"goal_id": "goal-1"})
        assert second.status_code == 200, second.text
        assert first.json()["plan_id"] != second.json()["plan_id"]

        # The calendar must show exactly one scheduled workout per future date,
        # even though a superseded plan's rows still exist for past dates.
        end = TODAY + timedelta(weeks=8)
        calendar = await _get("/api/calendar", {"start": TODAY.isoformat(), "end": end.isoformat()})
        assert calendar.status_code == 200, calendar.text
        planned = calendar.json()["planned_workouts"]
        scheduled_dates = [w["workout_date"] for w in planned if w["status"] == "scheduled"]
        assert len(scheduled_dates) == len(set(scheduled_dates)), (
            "duplicate future dates on calendar"
        )
        # Every scheduled workout belongs to the new (active) plan.
        active_plan_id = second.json()["plan_id"]
        assert all(w["plan_id"] == active_plan_id for w in planned if w["status"] == "scheduled")

    async def test_event_load_projection_identifies_the_pre_taper_horizon(self, monkeypatch):
        monkeypatch.setattr(api_index, "repo", SupabaseRepository(client=_seeded_client()))

        response = await _post("/api/engine/generate-plan-structure", {"goal_id": "goal-1"})

        assert response.status_code == 200, response.text
        plan = response.json()
        progression = plan["load_progression"]
        assert progression["ends_before_taper"] is True
        first_taper = next(p["start_week"] for p in plan["phases"] if p["focus"] == "taper")
        assert progression["weeks"][-1]["week"] == first_taper - 1
        assert plan["phases"][-1]["end_week"] == plan["total_weeks"]

    async def test_regenerate_preserves_completed_history(self, monkeypatch) -> None:
        client = _seeded_client()
        monkeypatch.setattr(api_index, "repo", SupabaseRepository(client=client))

        first = await _post("/api/engine/generate-plan-structure", {"goal_id": "goal-1"})
        plan_a = first.json()["plan_id"]
        # Mark today's workout completed + matched on plan A (history).
        for row in client._tables["plan_workouts"]._rows:
            if row["plan_id"] == plan_a and str(row["workout_date"]) == TODAY.isoformat():
                row["status"] = "completed"
                row["actual_activity_id"] = "activity-x"
                completed_id = row["id"]
                break

        await _post("/api/engine/generate-plan-structure", {"goal_id": "goal-1"})

        # The completed workout from the superseded plan is untouched.
        surviving = [
            row for row in client._tables["plan_workouts"]._rows if row["id"] == completed_id
        ]
        assert len(surviving) == 1
        assert surviving[0]["status"] == "completed"
        assert surviving[0]["actual_activity_id"] == "activity-x"

    async def test_explicit_schedule_without_goal_id_does_not_bind_first_goal(
        self, monkeypatch
    ) -> None:
        client = _seeded_client()
        monkeypatch.setattr(api_index, "repo", SupabaseRepository(client=client))

        response = await _post(
            "/api/engine/generate-plan-structure",
            {
                "title": "Unrelated running block",
                "workouts": [
                    {
                        "description": "This is not for the active cycling event.",
                        "phase_name": None,
                        "sport": "running",
                        "target_distance_meters": None,
                        "target_duration_minutes": 45,
                        "target_tss": None,
                        "title": "Easy run",
                        "workout_date": TODAY.isoformat(),
                        "workout_type": "endurance",
                    }
                ],
            },
        )

        assert response.status_code == 200, response.text
        assert response.json()["target_goal"] is None
        assert response.json()["sport"] == "running"
        plan_id = response.json()["plan_id"]
        saved_plan = next(
            row for row in client._tables["training_plans"]._rows if row["id"] == plan_id
        )
        assert saved_plan["target_goal_id"] is None
        assert saved_plan["plan_type"] == "weekly"


@pytest.mark.usefixtures("as_athlete")
class TestAdjustPlan:
    async def test_adjust_plan_edits_future_in_place_and_keeps_history(self, monkeypatch) -> None:
        client = _seeded_client()
        monkeypatch.setattr(api_index, "repo", SupabaseRepository(client=client))

        generated = await _post("/api/engine/generate-plan-structure", {"goal_id": "goal-1"})
        plan_id = generated.json()["plan_id"]

        # Mark today's workout completed/matched — it is history and must survive.
        completed_id = None
        for row in client._tables["plan_workouts"]._rows:
            if str(row["workout_date"]) == TODAY.isoformat():
                row["status"] = "completed"
                row["actual_activity_id"] = "activity-x"
                completed_id = row["id"]
                break
        assert completed_id is not None

        future_ids_before = {
            row["id"]
            for row in client._tables["plan_workouts"]._rows
            if str(row["workout_date"]) > TODAY.isoformat()
        }

        response = await _post(
            "/api/engine/adjust-plan",
            {"plan_id": plan_id, "reason": "Feeling flat, ease off next week."},
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["status"] == "adjusted"
        assert body["plan_id"] == plan_id
        assert body["workouts_created"] > 0

        rows = client._tables["plan_workouts"]._rows
        # History preserved: the completed workout still exists, same id + status.
        completed = [r for r in rows if r["id"] == completed_id]
        assert len(completed) == 1
        assert completed[0]["status"] == "completed"

        # Future scheduled workouts were replaced (deleted + reinserted → new ids).
        future_ids_after = {r["id"] for r in rows if str(r["workout_date"]) > TODAY.isoformat()}
        assert future_ids_after.isdisjoint(future_ids_before)
        # Still one scheduled workout per future date (no double-show).
        for group in _future_planned_by_date(client).values():
            assert len(group) == 1

        # An audit entry was appended to the plan's generation_context.
        plan_rows = client._tables["training_plans"]._rows
        active = next(r for r in plan_rows if r["id"] == plan_id)
        context = cast(dict[str, Any], active["generation_context"])
        adjustments = cast(list[dict[str, Any]], context["adjustments"])
        assert adjustments[-1]["reason"] == "Feeling flat, ease off next week."

    async def test_unchanged_adjustment_reuses_original_load_and_duration(self, monkeypatch):
        class FractionalDensity(SupabaseRepository):
            async def list_activity_load_samples(
                self, user_id: str, *, since, limit: int = 60, exclude_sources=()
            ):
                # 60.745 TSS/h sizes at least one session a minute differently from the
                # displayed 60.7, so a fallback to display precision changes a duration.
                return [(60.745, 3600)] * 3

        client = _seeded_client()
        monkeypatch.setattr(api_index, "repo", FractionalDensity(client=client))

        def future_targets():
            return {
                day: [(row["target_tss"], row["target_duration_minutes"]) for row in rows]
                for day, rows in _future_planned_by_date(client).items()
                if day > TODAY.isoformat()
            }

        generated = await _post("/api/engine/generate-plan-structure", {"goal_id": "goal-1"})
        assert generated.status_code == 200, generated.text
        plan = generated.json()
        assert plan["load_progression"]["tss_per_hour"] == 60.7
        before = future_targets()
        assert before

        adjusted = await _post(
            "/api/engine/adjust-plan", {"plan_id": plan["plan_id"], "reason": "Check recomposition"}
        )

        assert adjusted.status_code == 200, adjusted.text
        assert future_targets() == before

    async def test_adjust_reads_overrides_from_affected_week_start(self, monkeypatch):
        class RecordOverrides(SupabaseRepository):
            async def list_schedule_overrides_between(self, user_id: str, *, start, end):
                starts.append(start)
                return await super().list_schedule_overrides_between(user_id, start=start, end=end)

        starts = []
        client = _seeded_client()
        repo = RecordOverrides(client=client)
        monkeypatch.setattr(api_index, "repo", repo)
        generated = await _post("/api/engine/generate-plan-structure", {"goal_id": "goal-1"})
        assert generated.status_code == 200
        starts.clear()
        response = await _post(
            "/api/engine/adjust-plan", {"plan_id": generated.json()["plan_id"], "reason": "test"}
        )
        assert response.status_code == 200, response.text
        assert starts == [TODAY]

    async def test_adjust_plan_rejects_mismatched_plan_id(self, monkeypatch) -> None:
        client = _seeded_client()
        monkeypatch.setattr(api_index, "repo", SupabaseRepository(client=client))
        await _post("/api/engine/generate-plan-structure", {"goal_id": "goal-1"})

        response = await _post(
            "/api/engine/adjust-plan", {"plan_id": "not-the-active-plan", "reason": "x"}
        )
        assert response.status_code == 409

    async def test_adjust_plan_rejects_formula_recomposition_of_exact_schedule(
        self, monkeypatch
    ) -> None:
        client = _seeded_client()
        monkeypatch.setattr(api_index, "repo", SupabaseRepository(client=client))
        explicit_workouts = [
            {
                "description": "Run-first session.",
                "phase_name": "Build",
                "sport": "running",
                "target_distance_meters": None,
                "target_duration_minutes": 45,
                "target_tss": None,
                "title": "Easy trail run",
                "workout_date": TODAY.isoformat(),
                "workout_type": "endurance",
            },
            {
                "description": "Keep the athlete's planned ride.",
                "phase_name": "Build",
                "sport": "cycling",
                "target_distance_meters": None,
                "target_duration_minutes": 90,
                "target_tss": None,
                "title": "Group ride",
                "workout_date": (TODAY + timedelta(days=2)).isoformat(),
                "workout_type": "tempo",
            },
        ]
        generated = await _post(
            "/api/engine/generate-plan-structure",
            {
                "goal_id": "goal-1",
                "title": "Exact mixed-sport schedule",
                "workouts": explicit_workouts,
            },
        )
        assert generated.status_code == 200, generated.text
        plan_id = generated.json()["plan_id"]
        workout_ids_before = {
            row["id"] for row in client._tables["plan_workouts"]._rows if row["plan_id"] == plan_id
        }

        response = await _post(
            "/api/engine/adjust-plan",
            {"plan_id": plan_id, "reason": "Move the ride."},
        )

        assert response.status_code == 409
        assert response.json()["detail"].startswith("Exact-workout plans cannot")
        workout_ids_after = {
            row["id"] for row in client._tables["plan_workouts"]._rows if row["plan_id"] == plan_id
        }
        assert workout_ids_after == workout_ids_before

    async def test_adjust_plan_without_active_plan_returns_404(self, monkeypatch) -> None:
        monkeypatch.setattr(api_index, "repo", SupabaseRepository(client=FakeSupabaseClient()))
        response = await _post("/api/engine/adjust-plan", {"plan_id": "plan-1", "reason": "x"})
        assert response.status_code == 404


@pytest.mark.usefixtures("as_athlete")
class TestUpdateScheduleValidation:
    async def test_update_schedule_validation_rejects_out_of_range_hours(self, monkeypatch) -> None:
        monkeypatch.setattr(api_index, "repo", SupabaseRepository(client=FakeSupabaseClient()))

        too_high = await _post(
            "/api/engine/update-schedule",
            {"weekly_pattern": {"monday": {"available": True, "max_hours": 25}}},
        )
        assert too_high.status_code == 422

        negative = await _post(
            "/api/engine/update-schedule",
            {"weekly_pattern": {"monday": {"available": True, "max_hours": -1}}},
        )
        assert negative.status_code == 422

    async def test_monday_only_pattern_caps_generated_workouts_at_one_hour(self, monkeypatch):
        repo = SupabaseRepository(client=_seeded_client())
        monkeypatch.setattr(api_index, "repo", repo)
        weekly_pattern = {"monday": {"available": True, "max_hours": 1.0}}
        weekly_pattern.update(
            {
                day: {"available": False}
                for day in ("tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
            }
        )
        saved = await _post("/api/engine/update-schedule", {"weekly_pattern": weekly_pattern})
        assert saved.status_code == 200, saved.text
        schedule = await repo.get_schedule("athlete-1")
        assert schedule is not None
        assert schedule.weekly_pattern["monday"]["max_hours"] == 1.0

        generated = await _post("/api/engine/generate-plan-structure", {"goal_id": "goal-1"})

        assert generated.status_code == 200, generated.text
        body = generated.json()
        assert body["load_progression"]["available_hours"] == 1.0
        workouts = await repo.list_plan_workouts(body["plan_id"])
        training = [w for w in workouts if w.workout_type != "rest"]
        assert {w.workout_date.weekday() for w in training} == {0}
        assert max(w.target_duration_minutes or 0 for w in training) == 60

    async def test_update_schedule_validation_accepts_valid_pattern_and_override(
        self, monkeypatch
    ) -> None:
        monkeypatch.setattr(api_index, "repo", SupabaseRepository(client=FakeSupabaseClient()))

        response = await _post(
            "/api/engine/update-schedule",
            {
                "weekly_pattern": {
                    "monday": {"available": True, "max_hours": 1.5},
                    "sunday": {"available": False},
                },
                "overrides": [
                    {"override_date": "2026-12-20", "available": False, "reason": "travel"}
                ],
            },
        )
        assert response.status_code == 200, response.text
        assert set(response.json()["updated"]) == {"weekly_pattern", "overrides"}
