"""API wiring for the Load Calibration ramp (#631): summary guidance and plan checks."""

from datetime import date, timedelta
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient, ConnectError, ReadTimeout
from postgrest.exceptions import APIError as PostgRESTAPIError

import api.index as api_index
from backend.models.athlete import ScheduleAvailability
from backend.models.auth import UserContext
from backend.models.training import Goal, PlanWorkout, TrainingPlan
from tests.python.test_api import EngineRepository

TODAY = date.today()


class LoadRepository(EngineRepository):
    """CTL 42 athlete with a CTL 50 goal, 7.5 h/week, riding at ~60 TSS/h."""

    def __init__(
        self, active_plan: TrainingPlan | None = None, workouts: list[PlanWorkout] | None = None
    ) -> None:
        self.active_plan = active_plan
        self.plan_workouts = workouts or []

    async def list_active_goals(self, user_id: str) -> list[Goal]:
        goals = await super().list_active_goals(user_id)
        return [goals[0].model_copy(update={"target_ctl": 50.0})]

    async def has_activities_between(
        self, user_id: str, *, start: date, end: date, exclude_sources=()
    ) -> bool:
        assert exclude_sources == {"strava_sync"}
        return False

    async def list_activity_load_samples(
        self, user_id: str, *, since, limit: int = 60, exclude_sources=()
    ):
        assert exclude_sources == {"strava_sync"}
        return [(60.0, 3600)] * 3

    async def get_latest_load(self, user_id: str, sport: str | None = None):
        load = await super().get_latest_load(user_id, sport)
        assert load is not None
        return load.model_copy(update={"snapshot_date": TODAY - timedelta(days=1)})

    async def get_active_plan(self, user_id: str):
        return self.active_plan

    async def list_plan_load_prescriptions(
        self, plan_id: str, *, start: date, end: date, limit: int
    ):
        return [
            w for w in self.plan_workouts if w.plan_id == plan_id and start <= w.workout_date <= end
        ][:limit]


class NoLoadRepository(LoadRepository):
    async def get_latest_load(self, user_id: str, sport: str | None = None):
        return None


@pytest.fixture
def as_athlete():
    api_index.app.dependency_overrides[api_index.require_user_context] = lambda: UserContext(
        user_id="athlete-1",
        scopes=["plans:write"],
        client_id="test-client",
        grant_id="grant-1",
    )
    yield
    api_index.app.dependency_overrides.clear()


async def _post(path: str, body: dict[str, Any] | None = None) -> Any:
    transport = ASGITransport(app=api_index.app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        return await client.post(path, json=body or {})


def _prescription(day: date, tss: float, *, status: str = "scheduled") -> PlanWorkout:
    return PlanWorkout(
        plan_id="plan-1",
        user_id="athlete-1",
        workout_date=day,
        day_of_week=day.weekday(),
        week_number=1,
        sport="cycling",
        title="Ride" if tss else "Rest day",
        workout_type="endurance" if tss else "rest",
        target_tss=tss,
        status=status,
    )


@pytest.mark.usefixtures("as_athlete")
async def test_summary_carries_ramp_guidance_and_flags_a_flat_active_plan(monkeypatch) -> None:
    flat_plan = TrainingPlan(
        id="plan-1",
        user_id="athlete-1",
        title="Flat",
        plan_type="mesocycle",
        start_date=TODAY,
        end_date=TODAY + timedelta(weeks=4),
        phases=[
            {"name": "Base", "start_week": week, "target_weekly_tss": 440} for week in (1, 2, 3)
        ]
        + [{"name": "Recovery", "start_week": 4, "target_weekly_tss": 286}],
    )
    # Overrides lowered the actual prescription; the phase budgets are not what is scheduled.
    workouts = [_prescription(TODAY + timedelta(weeks=week), 294) for week in range(3)] + [
        _prescription(TODAY + timedelta(weeks=3), 200),
        _prescription(TODAY + timedelta(days=4 * 7 - 1), 0),
    ]
    monkeypatch.setattr(api_index, "repo", LoadRepository(flat_plan, workouts))

    response = await _post("/api/engine/get-athlete-summary")

    assert response.status_code == 200
    progression = response.json()["load_progression"]
    assert progression["target_ctl"] == 50.0
    assert progression["maintenance_weekly_tss"] == 294
    assert progression["tss_per_hour"] == 60.0
    assert progression["availability_cap_weekly_tss"] == 450
    assert progression["ramp_band_ctl_per_week"]["target"] == 3.0
    assert progression["weeks"][0]["ctl_change"] == 3.0
    check = progression["active_plan_load_check"]
    assert check["assessment"] == "maintenance"
    assert [week["planned_tss"] for week in check["weeks"]] == [294, 294, 294, 200]


@pytest.mark.usefixtures("as_athlete")
async def test_summary_assesses_only_remaining_plan_weeks(monkeypatch) -> None:
    plan = TrainingPlan(
        id="plan-1",
        user_id="athlete-1",
        title="In progress",
        plan_type="mesocycle",
        start_date=TODAY - timedelta(weeks=2),
        end_date=TODAY + timedelta(weeks=2),
        phases=[
            {"start_week": 1, "target_weekly_tss": 200},
            {"start_week": 2, "end_week": 4, "target_weekly_tss": 430},
        ],
    )
    workouts = [
        _prescription(TODAY - timedelta(weeks=2), 200),
        _prescription(TODAY - timedelta(weeks=1), 430),
        _prescription(TODAY, 430),
        _prescription(TODAY + timedelta(weeks=1), 430),
        _prescription(TODAY + timedelta(days=13), 0),
    ]
    monkeypatch.setattr(api_index, "repo", LoadRepository(plan, workouts))

    response = await _post("/api/engine/get-athlete-summary")

    assert response.status_code == 200
    check = response.json()["load_progression"]["active_plan_load_check"]
    assert [week["planned_tss"] for week in check["weeks"]] == [430, 430]
    assert check["assessment"] == "building_in_band"


@pytest.mark.usefixtures("as_athlete")
async def test_summary_projects_only_days_after_the_snapshot_in_a_partial_week(monkeypatch):
    class SnapshotToday(LoadRepository):
        async def get_latest_load(self, user_id: str, sport: str | None = None):
            load = await super().get_latest_load(user_id, sport)
            assert load is not None
            return load.model_copy(update={"snapshot_date": TODAY})

    plan = TrainingPlan(
        id="plan-1",
        user_id="athlete-1",
        title="Ends this week",
        plan_type="weekly",
        start_date=TODAY - timedelta(days=3),
        end_date=TODAY + timedelta(days=3),
    )
    workouts = [
        _prescription(TODAY, 200),  # Already inside the date covered by the CTL snapshot.
        *[_prescription(TODAY + timedelta(days=days), 30) for days in (1, 2, 3)],
    ]
    monkeypatch.setattr(api_index, "repo", SnapshotToday(plan, workouts))

    response = await _post("/api/engine/get-athlete-summary")

    assert response.status_code == 200
    check = response.json()["load_progression"]["active_plan_load_check"]
    assert check["weeks"][0]["planned_tss"] == 90
    assert check["weeks"][0]["days"] == 3
    assert check["projected_end_ctl"] == 41.2  # 42 CTL after three days at 30 TSS/day.
    assert check["assessment"] == "unscored"  # No full week to grade as building or recovery.


@pytest.mark.usefixtures("as_athlete")
async def test_summary_checks_an_exact_active_plan_without_phases(monkeypatch) -> None:
    plan = TrainingPlan(
        id="plan-1",
        user_id="athlete-1",
        title="Exact schedule",
        plan_type="weekly",
        start_date=TODAY,
        end_date=TODAY + timedelta(days=6),
        generation_context={"plan_mode": "explicit"},
    )
    workouts = [
        _prescription(TODAY, 420),
        _prescription(TODAY + timedelta(days=1), 60).model_copy(update={"target_tss": None}),
        _prescription(TODAY + timedelta(days=2), 120, status="skipped"),
        _prescription(TODAY + timedelta(days=3), 60).model_copy(
            update={"target_tss": None, "sport": "strength"}
        ),
        _prescription(TODAY + timedelta(days=6), 0).model_copy(update={"target_tss": None}),
    ]
    monkeypatch.setattr(api_index, "repo", LoadRepository(plan, workouts))

    response = await _post("/api/engine/get-athlete-summary")

    assert response.status_code == 200
    progression = response.json()["load_progression"]
    assert progression["target_ctl"] == 50
    check = progression["active_plan_load_check"]
    assert check["target_ctl"] is None  # The exact plan is not linked to that goal.
    assert [week["planned_tss"] for week in check["weeks"]] == [420]
    assert check["unscored_sessions"] == 1


@pytest.mark.usefixtures("as_athlete")
@pytest.mark.parametrize("source", ["strava_sync", "fit_upload", None])
async def test_active_plan_grade_ignores_strava_and_orphaned_auto_matches(monkeypatch, source):
    class LinkedActivity(LoadRepository):
        async def get_activity(self, user_id: str, activity_id: str):
            activity = await super().get_activity(user_id, activity_id)
            return activity.model_copy(update={"source": source})

    plan = TrainingPlan(
        id="plan-1",
        user_id="athlete-1",
        title="Exact schedule",
        plan_type="weekly",
        start_date=TODAY,
        end_date=TODAY + timedelta(days=6),
        generation_context={"plan_mode": "explicit"},
    )
    matched = _prescription(TODAY, 80, status="completed").model_copy(
        update={
            "actual_activity_id": "matched-activity" if source is not None else None,
            "completion_source": "auto_matched",
        }
    )
    rest = _prescription(plan.end_date, 0)
    monkeypatch.setattr(api_index, "repo", LinkedActivity(plan, [matched, rest]))

    response = await _post("/api/engine/get-athlete-summary")

    assert response.status_code == 200
    progression = response.json()["load_progression"]
    if source == "fit_upload":
        assert "active_plan_load_check" not in progression
    else:
        assert progression["active_plan_load_check"]["weeks"][0]["planned_tss"] == 80


@pytest.mark.usefixtures("as_athlete")
async def test_summary_does_not_grade_an_active_plan_from_stale_ctl(monkeypatch) -> None:
    class StaleSnapshot(LoadRepository):
        async def get_latest_load(self, user_id: str, sport: str | None = None):
            load = await super().get_latest_load(user_id, sport)
            return load.model_copy(update={"snapshot_date": TODAY - timedelta(days=3)})

        async def list_plan_load_prescriptions(
            self, plan_id: str, *, start: date, end: date, limit: int
        ):
            raise AssertionError("No active plan check should use a stale CTL baseline")

    plan = TrainingPlan(
        id="plan-1",
        user_id="athlete-1",
        title="Active plan",
        plan_type="weekly",
        start_date=TODAY,
        end_date=TODAY + timedelta(days=6),
    )
    monkeypatch.setattr(api_index, "repo", StaleSnapshot(plan))

    response = await _post("/api/engine/get-athlete-summary")

    assert response.status_code == 200
    progression = response.json()["load_progression"]
    assert progression["current_ctl"] == 42
    assert "active_plan_load_check" not in progression


@pytest.mark.usefixtures("as_athlete")
async def test_summary_waits_for_ctl_to_include_work_completed_after_the_snapshot(monkeypatch):
    plan = TrainingPlan(
        id="plan-1",
        user_id="athlete-1",
        title="Ends today",
        plan_type="weekly",
        start_date=TODAY - timedelta(days=6),
        end_date=TODAY,
    )
    done = _prescription(TODAY, 100, status="completed").model_copy(
        update={"actual_activity_id": "activity-1"}
    )
    # Yesterday's snapshot does not include today's ride; counting it as zero would
    # project a CTL drop the athlete did not have.
    monkeypatch.setattr(api_index, "repo", LoadRepository(plan, [done]))

    response = await _post("/api/engine/get-athlete-summary")

    assert response.status_code == 200
    assert "active_plan_load_check" not in response.json()["load_progression"]


@pytest.mark.usefixtures("as_athlete")
async def test_summary_does_not_project_across_days_before_a_future_plan(monkeypatch) -> None:
    class FuturePlan(LoadRepository):
        async def list_plan_load_prescriptions(
            self, plan_id: str, *, start: date, end: date, limit: int
        ):
            raise AssertionError("The days before the plan starts have unknown load")

    plan = TrainingPlan(
        id="plan-1",
        user_id="athlete-1",
        title="Starts next week",
        plan_type="weekly",
        start_date=TODAY + timedelta(days=7),
        end_date=TODAY + timedelta(days=13),
    )
    monkeypatch.setattr(api_index, "repo", FuturePlan(plan))  # Yesterday's snapshot is fresh.

    response = await _post("/api/engine/get-athlete-summary")

    assert response.status_code == 200
    assert "active_plan_load_check" not in response.json()["load_progression"]


@pytest.mark.usefixtures("as_athlete")
async def test_summary_omits_ramp_guidance_without_a_load_snapshot(monkeypatch) -> None:
    class SkipDensity(NoLoadRepository):
        async def list_activity_load_samples(
            self, user_id: str, *, since, limit: int = 60, exclude_sources=()
        ):
            raise AssertionError("No summary ramp is calculated without a CTL snapshot")

    monkeypatch.setattr(api_index, "repo", SkipDensity())

    response = await _post("/api/engine/get-athlete-summary")

    assert response.status_code == 200
    assert response.json()["load_progression"] is None


@pytest.mark.usefixtures("as_athlete")
async def test_explicit_plan_without_snapshot_skips_unused_calibration_reads(monkeypatch) -> None:
    class SkipCalibration(NoLoadRepository):
        async def get_schedule(self, user_id: str):
            raise AssertionError("The explicit schedule does not need composition inputs")

        async def list_activity_load_samples(
            self, user_id: str, *, since, limit: int = 60, exclude_sources=()
        ):
            raise AssertionError("No plan grade is calculated without a CTL snapshot")

    monkeypatch.setattr(api_index, "repo", SkipCalibration())
    workout = {
        "description": None,
        "phase_name": "Base",
        "sport": "cycling",
        "target_distance_meters": None,
        "target_duration_minutes": 60,
        "target_tss": 60,
        "title": "Easy ride",
        "workout_date": TODAY.isoformat(),
        "workout_type": "endurance",
    }

    response = await _post("/api/engine/generate-plan-structure", {"workouts": [workout]})

    assert response.status_code == 200
    assert response.json()["workouts_created"] == 1
    assert "load_check" not in response.json()


@pytest.mark.usefixtures("as_athlete")
async def test_generated_performance_plan_can_use_density_without_snapshot(monkeypatch) -> None:
    monkeypatch.setattr(api_index, "repo", NoLoadRepository())

    response = await _post("/api/engine/generate-plan-structure", {"goal_id": "goal-1"})

    assert response.status_code == 200
    assert response.json()["load_progression"]["tss_per_hour"] == 60.0


@pytest.mark.usefixtures("as_athlete")
async def test_density_transport_error_keeps_summary_with_default_density(monkeypatch) -> None:
    class FailingDensity(LoadRepository):
        async def list_activity_load_samples(
            self, user_id: str, *, since, limit: int = 60, exclude_sources=()
        ):
            raise ReadTimeout("samples unavailable")

    monkeypatch.setattr(api_index, "repo", FailingDensity())

    response = await _post("/api/engine/get-athlete-summary")

    assert response.status_code == 200
    assert response.json()["load_progression"]["tss_per_hour"] == 50.0


def _exact_ride(day: date, tss: float) -> dict[str, Any]:
    return {
        "description": None,
        "phase_name": "Build",
        "sport": "cycling",
        "target_distance_meters": None,
        "target_duration_minutes": 60,
        "target_tss": tss,
        "title": "Ride",
        "workout_date": day.isoformat(),
        "workout_type": "endurance",
    }


@pytest.mark.usefixtures("as_athlete")
@pytest.mark.parametrize(("snapshot_offset", "start_offset"), [(-3, 0), (-1, 7), (0, 0)])
async def test_exact_plan_saves_without_grade_for_nonadjacent_snapshot(
    monkeypatch, snapshot_offset: int, start_offset: int
) -> None:
    class NonadjacentSnapshot(LoadRepository):
        saved: list[PlanWorkout]

        async def get_latest_load(self, user_id: str, sport: str | None = None):
            load = await super().get_latest_load(user_id, sport)
            return load.model_copy(
                update={"snapshot_date": TODAY + timedelta(days=snapshot_offset)}
            )

        async def create_plan_workouts(self, workouts: list[PlanWorkout]) -> list[PlanWorkout]:
            self.saved = await super().create_plan_workouts(workouts)
            return self.saved

    repo = NonadjacentSnapshot()
    monkeypatch.setattr(api_index, "repo", repo)
    start = TODAY + timedelta(days=start_offset)

    response = await _post(
        "/api/engine/generate-plan-structure", {"workouts": [_exact_ride(start, 100)]}
    )

    assert response.status_code == 200, response.text
    assert "load_check" not in response.json()
    assert [(workout.workout_date, workout.target_tss) for workout in repo.saved] == [(start, 100)]


@pytest.mark.usefixtures("as_athlete")
@pytest.mark.parametrize("guard_result", [False, True, "outage"])
async def test_exact_plan_grade_accounts_for_logged_activity(monkeypatch, guard_result):
    class Recording(LoadRepository):
        saved: list[PlanWorkout]

        async def has_activities_between(
            self, user_id: str, *, start: date, end: date, exclude_sources=()
        ) -> bool:
            assert user_id == "athlete-1"
            assert start == end == TODAY
            assert exclude_sources == {"strava_sync"}
            if guard_result == "outage":
                raise ConnectError("unavailable")
            return guard_result

        async def create_plan_workouts(self, workouts: list[PlanWorkout]) -> list[PlanWorkout]:
            self.saved = await super().create_plan_workouts(workouts)
            return self.saved

    repo = Recording()
    monkeypatch.setattr(api_index, "repo", repo)
    response = await _post(
        "/api/engine/generate-plan-structure", {"workouts": [_exact_ride(TODAY, 0)]}
    )
    assert response.status_code == 200, response.text
    assert ("load_check" in response.json()) == (guard_result is False)
    assert [(w.workout_date, w.target_tss) for w in repo.saved] == [(TODAY, 0)]


@pytest.mark.usefixtures("as_athlete")
async def test_exact_plan_grade_is_bounded_however_far_the_dates_span(monkeypatch) -> None:
    class Recording(LoadRepository):
        saved: list[PlanWorkout]

        async def create_plan_workouts(self, workouts: list[PlanWorkout]) -> list[PlanWorkout]:
            self.saved = await super().create_plan_workouts(workouts)
            return self.saved

    repo = Recording()
    monkeypatch.setattr(api_index, "repo", repo)
    far = date(9999, 12, 31)

    response = await _post(
        "/api/engine/generate-plan-structure",
        {"workouts": [_exact_ride(TODAY, 100), _exact_ride(far, 100)]},
    )

    assert response.status_code == 200, response.text
    assert [w.workout_date for w in repo.saved] == [TODAY, far]  # Both still saved.
    # Grading stops at the horizon; within it, the plan prescribes one 100-TSS ride.
    weeks = response.json()["load_check"]["weeks"]
    assert len(weeks) == api_index._LOAD_CHECK_MAX_WEEKS
    assert [(w["days"], w["planned_tss"]) for w in weeks[:2]] == [(7, 100), (7, 0)]
    assert sum(w["planned_tss"] for w in weeks) == 100


@pytest.mark.usefixtures("as_athlete")
async def test_active_plan_grade_is_bounded_to_the_load_check_horizon(monkeypatch) -> None:
    plan = TrainingPlan(
        id="plan-1",
        user_id="athlete-1",
        title="Long build",
        plan_type="full_cycle",
        start_date=TODAY,
        end_date=TODAY + timedelta(weeks=60),
    )
    workouts = [_prescription(TODAY + timedelta(weeks=week), 300) for week in range(61)]
    monkeypatch.setattr(api_index, "repo", LoadRepository(plan, workouts))

    response = await _post("/api/engine/get-athlete-summary")

    assert response.status_code == 200
    weeks = response.json()["load_progression"]["active_plan_load_check"]["weeks"]
    assert len(weeks) == api_index._LOAD_CHECK_MAX_WEEKS
    assert all(w["days"] == 7 for w in weeks)


@pytest.mark.usefixtures("as_athlete")
async def test_completed_work_beyond_the_horizon_does_not_suppress_the_check(monkeypatch):
    plan = TrainingPlan(
        id="plan-1",
        user_id="athlete-1",
        title="Long build",
        plan_type="full_cycle",
        start_date=TODAY,
        end_date=TODAY + timedelta(weeks=60),
    )
    workouts = [_prescription(TODAY + timedelta(weeks=week), 300) for week in range(60)] + [
        _prescription(TODAY + timedelta(weeks=60), 300, status="completed")
    ]
    monkeypatch.setattr(api_index, "repo", LoadRepository(plan, workouts))

    response = await _post("/api/engine/get-athlete-summary")

    assert response.status_code == 200
    weeks = response.json()["load_progression"]["active_plan_load_check"]["weeks"]
    assert len(weeks) == api_index._LOAD_CHECK_MAX_WEEKS


@pytest.mark.usefixtures("as_athlete")
async def test_exact_plan_grade_uses_the_final_week_actual_days(monkeypatch) -> None:
    monkeypatch.setattr(api_index, "repo", LoadRepository())

    one_day = await _post(
        "/api/engine/generate-plan-structure", {"workouts": [_exact_ride(TODAY, 100)]}
    )

    assert one_day.status_code == 200, one_day.text
    check = one_day.json()["load_check"]
    # 100 TSS over one day, not spread across an invented seven-day week.
    assert check["weeks"] == [
        {
            "week": 1,
            "days": 1,
            "planned_tss": 100,
            "projected_ctl_change": 1.4,
            "reduced_week": False,
        }
    ]
    assert check["assessment"] == "unscored"

    full_week = await _post(
        "/api/engine/generate-plan-structure",
        {"workouts": [_exact_ride(TODAY, 200), _exact_ride(TODAY + timedelta(days=6), 200)]},
    )

    assert full_week.status_code == 200, full_week.text
    assert full_week.json()["load_check"]["weeks"][0]["days"] == 7


@pytest.mark.usefixtures("as_athlete")
async def test_explicit_plan_response_grades_weekly_load(monkeypatch) -> None:
    monkeypatch.setattr(api_index, "repo", LoadRepository())
    start = TODAY
    workouts = [
        {
            "description": None,
            "phase_name": "Build",
            "sport": "cycling",
            "target_distance_meters": None,
            "target_duration_minutes": 60,
            "target_tss": 50,
            "title": "Easy ride",
            "workout_date": (start + timedelta(days=7 * week)).isoformat(),
            "workout_type": "endurance",
        }
        for week in range(3)
    ] + [
        {
            "description": None,
            "phase_name": "Build",
            "sport": "cycling",
            "target_distance_meters": None,
            "target_duration_minutes": 90,
            "target_tss": None,
            "title": "Unscored ride",
            "workout_date": (start + timedelta(days=2)).isoformat(),
            "workout_type": "endurance",
        },
        {
            "description": None,
            "phase_name": "Build",
            "sport": "strength",
            "target_distance_meters": None,
            "target_duration_minutes": 30,
            "target_tss": None,
            "title": "Lift",
            "workout_date": (start + timedelta(days=3)).isoformat(),
            "workout_type": "strength",
        },
    ]

    response = await _post(
        "/api/engine/generate-plan-structure",
        {"goal_id": "goal-1", "title": "Too easy", "workouts": workouts},
    )

    assert response.status_code == 200
    check = response.json()["load_check"]
    assert check["assessment"] == "below_maintenance"
    assert [week["planned_tss"] for week in check["weeks"]] == [50, 50, 50]
    assert check["unscored_sessions"] == 1
    assert check["maintenance_weekly_tss"] == 294


@pytest.mark.usefixtures("as_athlete")
@pytest.mark.parametrize("error_type", [ConnectError, ReadTimeout])
async def test_generate_plan_maps_schedule_transport_errors_to_503(monkeypatch, error_type):
    class FailingSchedule(LoadRepository):
        async def get_schedule(self, user_id: str):
            raise error_type("schedule unavailable")

    monkeypatch.setattr(api_index, "repo", FailingSchedule())

    response = await _post("/api/engine/generate-plan-structure", {"goal_id": "goal-1"})

    assert response.status_code == 503
    assert response.json() == {"detail": "Failed to persist training plan."}


@pytest.mark.usefixtures("as_athlete")
@pytest.mark.parametrize(
    ("error", "status"),
    [
        (ConnectError("schedule unavailable"), 200),
        (ReadTimeout("schedule unavailable"), 200),
        (PostgRESTAPIError({"code": "PGRST003", "message": "pool timeout"}), 200),
        (PostgRESTAPIError({"code": "22P02", "message": "invalid input"}), 422),
    ],
)
async def test_exact_plan_skips_grading_only_if_schedule_is_unavailable(monkeypatch, error, status):
    class FailingSchedule(LoadRepository):
        saved: list[PlanWorkout] | None = None

        async def get_schedule(self, user_id: str):
            raise error

        async def create_plan_workouts(self, workouts: list[PlanWorkout]) -> list[PlanWorkout]:
            self.saved = await super().create_plan_workouts(workouts)
            return self.saved

    repo = FailingSchedule()
    monkeypatch.setattr(api_index, "repo", repo)

    response = await _post(
        "/api/engine/generate-plan-structure", {"workouts": [_exact_ride(TODAY, 100)]}
    )

    assert response.status_code == status, response.text
    if status == 200:
        assert response.json()["workouts_created"] == 1
        assert repo.saved is not None and len(repo.saved) == 1
        assert "load_check" not in response.json()
    else:
        assert repo.saved is None


@pytest.mark.usefixtures("as_athlete")
async def test_generate_plan_uses_shared_postgrest_mapping_for_override_reads(monkeypatch):
    class FailingOverrides(LoadRepository):
        async def list_schedule_overrides_between(self, user_id: str, *, start, end):
            raise PostgRESTAPIError({"code": "22P02", "message": "invalid input"})

    monkeypatch.setattr(api_index, "repo", FailingOverrides())

    response = await _post("/api/engine/generate-plan-structure", {"goal_id": "goal-1"})

    assert response.status_code == 422
    assert response.json() == {"detail": "Invalid request."}


@pytest.mark.usefixtures("as_athlete")
@pytest.mark.parametrize(
    ("ctl", "weeks_to_event", "expected"),
    [
        (42, None, [4, 8, 12]),
        (10, None, [3, 6, 9, 12]),
        (10, 13, [3, 6, 9]),
        (42, 19, [4, 8, 12, 16]),
        (10, 17, [3, 6, 9, 12, 15]),
    ],
)
async def test_legacy_plan_repeats_calibrated_recovery_blocks(
    monkeypatch, ctl, weeks_to_event, expected
):
    class LegacyLoad(LoadRepository):
        async def get_latest_load(self, user_id: str, sport: str | None = None):
            load = await super().get_latest_load(user_id, sport)
            assert load is not None
            return load.model_copy(update={"ctl": ctl})

        async def list_active_goals(self, user_id: str) -> list[Goal]:
            goals = await super().list_active_goals(user_id)
            return [
                goals[0].model_copy(
                    update={
                        "target_date": TODAY + timedelta(weeks=weeks_to_event)
                        if weeks_to_event is not None
                        else None,
                    },
                )
            ]

    monkeypatch.setattr(api_index, "repo", LegacyLoad())

    response = await _post(
        "/api/engine/generate-plan-structure", {"goal_id": "goal-1", "training_model": "longevity"}
    )

    assert response.status_code == 200
    phases = response.json()["phases"]
    assert [phase["start_week"] for phase in phases if phase["name"] == "Recovery"] == expected


@pytest.mark.usefixtures("as_athlete")
async def test_selected_goal_without_a_ctl_target_does_not_borrow_one(monkeypatch) -> None:
    class TwoGoals(LoadRepository):
        async def list_active_goals(self, user_id: str) -> list[Goal]:
            [fitness] = await super().list_active_goals(user_id)
            selected = fitness.model_copy(update={"id": "event-goal", "target_ctl": None})
            return [fitness, selected]

    monkeypatch.setattr(api_index, "repo", TwoGoals())

    response = await _post("/api/engine/generate-plan-structure", {"goal_id": "event-goal"})

    assert response.status_code == 200
    assert response.json()["target_goal"]["id"] == "event-goal"
    assert response.json()["load_progression"]["target_ctl"] is None


@pytest.mark.usefixtures("as_athlete")
async def test_generated_plan_persists_ramp_and_sizes_sessions_from_it(monkeypatch) -> None:
    class Recording(LoadRepository):
        plan: TrainingPlan | None = None
        workouts: list[PlanWorkout]

        async def create_training_plan(self, plan: TrainingPlan) -> TrainingPlan:
            self.plan = plan
            return plan.model_copy(update={"id": "plan-1"})

        async def create_plan_workouts(self, workouts: list[PlanWorkout]) -> list[PlanWorkout]:
            self.workouts = await super().create_plan_workouts(workouts)
            return self.workouts

    repo = Recording()
    monkeypatch.setattr(api_index, "repo", repo)

    response = await _post("/api/engine/generate-plan-structure", {"goal_id": "goal-1"})

    assert response.status_code == 200
    assert repo.plan is not None
    stored = (repo.plan.generation_context or {})["load_progression"]
    assert stored["tss_per_hour"] == 60.0
    assert stored["block_shape"] == "3:1"
    assert response.json()["load_progression"] == stored

    # Above the composer's minimum duration, 60 TSS/hour gives one minute per TSS.
    easy = next(
        workout
        for workout in repo.workouts
        if workout.workout_type == "endurance" and (workout.target_tss or 0) > 20
    )
    assert easy.target_duration_minutes == pytest.approx(easy.target_tss, abs=0.55)


@pytest.mark.usefixtures("as_athlete")
async def test_summary_omits_active_grade_while_composed_workouts_are_missing(monkeypatch):
    plan = TrainingPlan(
        id="plan-1",
        user_id="athlete-1",
        title="Composed",
        plan_type="weekly",
        start_date=TODAY,
        end_date=TODAY + timedelta(days=7),
        generation_context={"training_model": "performance"},
    )
    workouts = [_prescription(TODAY + timedelta(days=offset), 50) for offset in range(7)]
    repo = LoadRepository(plan, workouts[:1])
    monkeypatch.setattr(api_index, "repo", repo)
    response = await _post("/api/engine/get-athlete-summary")
    assert "active_plan_load_check" not in response.json()["load_progression"]

    repo.plan_workouts = workouts
    response = await _post("/api/engine/get-athlete-summary")
    assert response.json()["load_progression"]["active_plan_load_check"]["weeks"][0]["days"] == 7


@pytest.mark.usefixtures("as_athlete")
async def test_generated_event_plan_rejects_a_build_that_would_run_past_the_race(monkeypatch):
    class NearEvent(LoadRepository):
        async def list_active_goals(self, user_id: str) -> list[Goal]:
            return [
                g.model_copy(update={"target_date": TODAY + timedelta(days=27)})
                for g in await super().list_active_goals(user_id)
            ]

        async def create_training_plan(self, plan: TrainingPlan) -> TrainingPlan:
            raise AssertionError("Do not persist a generated build past the event")

    monkeypatch.setattr(api_index, "repo", NearEvent())
    response = await _post("/api/engine/generate-plan-structure", {"goal_id": "goal-1"})
    assert response.status_code == 422
    assert "Supply an exact schedule" in response.json()["detail"]


@pytest.mark.usefixtures("as_athlete")
async def test_generated_plan_respects_persisted_monday_only_availability(monkeypatch):
    class MondayOnly(LoadRepository):
        async def get_schedule(self, user_id: str) -> ScheduleAvailability:
            return ScheduleAvailability.model_validate(
                {
                    "user_id": user_id,
                    "weekly_pattern": {
                        "monday": {"available": True, "max_hours": 1},
                        **{
                            day: {"available": False}
                            for day in (
                                "tuesday",
                                "wednesday",
                                "thursday",
                                "friday",
                                "saturday",
                                "sunday",
                            )
                        },
                    },
                }
            )

        async def create_plan_workouts(self, workouts: list[PlanWorkout]) -> list[PlanWorkout]:
            self.plan_workouts = await super().create_plan_workouts(workouts)
            return self.plan_workouts

    repo = MondayOnly()
    monkeypatch.setattr(api_index, "repo", repo)
    response = await _post("/api/engine/generate-plan-structure", {"goal_id": "goal-1"})
    assert response.status_code == 200
    assert response.json()["load_progression"]["available_hours"] == 1
    assert all(
        w.day_of_week == 0 and w.target_duration_minutes <= 60
        for w in repo.plan_workouts
        if w.target_duration_minutes is not None
    )
    scheduled = response.json()["scheduled_weekly_tss"]
    assert scheduled[0] == sum(
        (w.target_tss or 0) for w in repo.plan_workouts if w.week_number == 1
    )
    assert 0 < scheduled[0] <= 60


@pytest.mark.usefixtures("as_athlete")
async def test_duplicate_composed_dates_withhold_grade_but_exact_dates_are_allowed(monkeypatch):
    plan = TrainingPlan(
        id="plan-1",
        user_id="athlete-1",
        title="Week",
        plan_type="weekly",
        start_date=TODAY,
        end_date=TODAY + timedelta(days=7),
        generation_context={"training_model": "performance"},
    )
    workouts = [_prescription(TODAY + timedelta(days=n), 50) for n in range(7)]
    repo = LoadRepository(plan, [*workouts, workouts[1]])
    monkeypatch.setattr(api_index, "repo", repo)
    response = await _post("/api/engine/get-athlete-summary")
    assert "active_plan_load_check" not in response.json()["load_progression"]
    repo.active_plan = plan.model_copy(update={"generation_context": {"plan_mode": "explicit"}})
    response = await _post("/api/engine/get-athlete-summary")
    assert (
        response.json()["load_progression"]["active_plan_load_check"]["weeks"][0]["planned_tss"]
        == 400
    )


@pytest.mark.usefixtures("as_athlete")
async def test_sparse_exact_plan_projects_empty_horizon_but_composed_does_not(monkeypatch):
    plan = TrainingPlan(
        id="plan-1",
        user_id="athlete-1",
        title="Sparse",
        plan_type="mesocycle",
        start_date=TODAY,
        end_date=TODAY + timedelta(weeks=60),
        generation_context={"plan_mode": "explicit"},
    )
    repo = LoadRepository(plan, [_prescription(TODAY + timedelta(weeks=60), 100)])
    monkeypatch.setattr(api_index, "repo", repo)
    response = await _post("/api/engine/get-athlete-summary")
    check = response.json()["load_progression"]["active_plan_load_check"]
    assert len(check["weeks"]) == 52
    assert all(w["planned_tss"] == 0 for w in check["weeks"])
    repo.active_plan = plan.model_copy(
        update={"generation_context": {"training_model": "performance"}}
    )
    response = await _post("/api/engine/get-athlete-summary")
    assert "active_plan_load_check" not in response.json()["load_progression"]


@pytest.mark.usefixtures("as_athlete")
@pytest.mark.parametrize(("code", "status"), [("PGRST003", 200), ("22P02", 422)])
async def test_density_postgrest_outage_uses_default_but_bad_data_propagates(
    monkeypatch, code, status
):
    class FailingDensity(LoadRepository):
        async def list_activity_load_samples(
            self, user_id: str, *, since, limit: int = 60, exclude_sources=()
        ):
            raise PostgRESTAPIError({"code": code, "message": "failure"})

    monkeypatch.setattr(api_index, "repo", FailingDensity())
    response = await _post("/api/engine/get-athlete-summary")
    assert response.status_code == status
    if status == 200:
        assert response.json()["load_progression"]["tss_per_hour"] == 50


@pytest.mark.usefixtures("as_athlete")
@pytest.mark.parametrize(("code", "status"), [("PGRST003", 200), ("22P02", 422)])
async def test_prescription_outage_omits_grade_but_bad_data_propagates(monkeypatch, code, status):
    class FailingPrescriptions(LoadRepository):
        async def list_plan_load_prescriptions(self, plan_id: str, *, start, end, limit):
            raise PostgRESTAPIError({"code": code, "message": "failure"})

    plan = TrainingPlan(
        id="plan-1",
        user_id="athlete-1",
        title="Week",
        plan_type="weekly",
        start_date=TODAY,
        end_date=TODAY + timedelta(days=6),
    )
    monkeypatch.setattr(api_index, "repo", FailingPrescriptions(plan))
    response = await _post("/api/engine/get-athlete-summary")
    assert response.status_code == status
    if status == 200:
        assert "active_plan_load_check" not in response.json()["load_progression"]


@pytest.mark.usefixtures("as_athlete")
async def test_unlinked_activity_after_snapshot_withholds_active_forecast(monkeypatch):
    class LoggedActivity(LoadRepository):
        async def has_activities_between(
            self, user_id: str, *, start: date, end: date, exclude_sources=()
        ) -> bool:
            assert user_id == "athlete-1"
            assert start == end == TODAY
            assert exclude_sources == {"strava_sync"}
            return True

    plan = TrainingPlan(
        id="plan-1",
        user_id="athlete-1",
        title="Rest",
        plan_type="weekly",
        start_date=TODAY,
        end_date=TODAY + timedelta(days=6),
        generation_context={"plan_mode": "explicit"},
    )
    monkeypatch.setattr(api_index, "repo", LoggedActivity(plan, [_prescription(TODAY, 0)]))
    response = await _post("/api/engine/get-athlete-summary")
    assert response.status_code == 200
    assert "active_plan_load_check" not in response.json()["load_progression"]


@pytest.mark.usefixtures("as_athlete")
@pytest.mark.parametrize(("code", "status"), [("PGRST003", 200), ("22P02", 422)])
async def test_activity_guard_outage_fails_closed(monkeypatch, code, status):
    class FailedGuard(LoadRepository):
        async def has_activities_between(
            self, user_id: str, *, start: date, end: date, exclude_sources=()
        ) -> bool:
            raise PostgRESTAPIError({"code": code, "message": "failure"})

    plan = TrainingPlan(
        id="plan-1",
        user_id="athlete-1",
        title="Week",
        plan_type="weekly",
        start_date=TODAY,
        end_date=TODAY + timedelta(days=6),
    )
    monkeypatch.setattr(api_index, "repo", FailedGuard(plan, [_prescription(TODAY, 0)]))
    response = await _post("/api/engine/get-athlete-summary")
    assert response.status_code == status
    if status == 200:
        assert "active_plan_load_check" not in response.json()["load_progression"]
