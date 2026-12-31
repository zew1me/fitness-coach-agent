"""Activity corrections must target a real, athlete-owned row."""

from datetime import UTC, date, datetime, timedelta

import pytest
from httpx import ASGITransport, AsyncClient, ConnectError

from api import index as api_index
from backend.models.athlete import AthleteProfile, SportThreshold
from backend.models.auth import UserContext
from backend.models.training import Activity, PlanWorkout, TrainingPlan
from backend.repos.supabase_repo import ActivityUpdateConflictError, RecordNotFoundError
from backend.services import activity_text
from backend.services.image_activities import ImageActivityRow, build_image_activity

ACTIVITY_ID = "e0146029-c788-4d7f-9af5-c230500279ab"
DAY = date(2026, 7, 6)


class CorrectionRepo:
    def __init__(self) -> None:
        self.activity = Activity(
            id=ACTIVITY_ID,
            user_id="athlete-1",
            sport="cycling",
            activity_date=DAY,
            source="fit_upload",
            started_at=datetime(2026, 7, 6, 1, tzinfo=UTC),
            raw_extraction={"declared_sport": "cycling", "fit_session_count": 1},
            duration_seconds=1800,
            distance_meters=16000,
            avg_hr_bpm=142,
            tss=85,
            intensity_factor=0.9,
            activity_summary={"load": {"tss_power": 85, "method": "tss_power"}},
            planned_workout_id="ride",
        )
        self.workouts = {
            "ride": self.workout("ride", "endurance", status="completed"),
            "gym": self.workout("gym", "strength"),
        }
        self.events: list[str] = []
        self.thresholds: list[SportThreshold] = []

    @staticmethod
    def workout(workout_id: str, workout_type: str, *, status: str = "scheduled") -> PlanWorkout:
        return PlanWorkout(
            id=workout_id,
            user_id="athlete-1",
            plan_id="plan-1",
            workout_date=DAY,
            day_of_week=DAY.weekday(),
            week_number=1,
            sport="cycling",
            workout_type=workout_type,
            title=workout_id,
            target_duration_minutes=30,
            status=status,
            actual_activity_id=ACTIVITY_ID if status == "completed" else None,
        )

    async def get_activity(self, user_id: str, activity_id: str) -> Activity:
        if (user_id, activity_id) != (self.activity.user_id, self.activity.id):
            raise RecordNotFoundError("activity not found")
        return self.activity

    async def get_athlete_profile(self, user_id: str) -> AthleteProfile:
        return AthleteProfile(user_id=user_id, resting_hr_bpm=55, max_hr_bpm=185)

    async def get_active_thresholds(self, _user_id: str) -> list[SportThreshold]:
        return self.thresholds

    async def get_sport_threshold_on_or_before(
        self, _user_id: str, sport: str, as_of: date
    ) -> SportThreshold | None:
        self.events.append(f"threshold:{sport}:{as_of.isoformat()}")
        eligible = [t for t in self.thresholds if t.sport == sport and t.effective_from <= as_of]
        return max(eligible, key=lambda t: t.effective_from, default=None)

    async def update_activity(self, activity: Activity) -> Activity:
        self.events.append("update")
        self.activity = activity
        return activity

    async def get_plan_workout(self, user_id: str, workout_id: str) -> PlanWorkout:
        assert user_id == self.activity.user_id
        return self.workouts[workout_id]

    async def unlink_plan_workout_from_activity(
        self,
        *,
        user_id: str,
        workout_id: str,
        activity_id: str,
        expected_activity_updated_at: datetime | None = None,
    ) -> Activity:
        self.events.append(f"unlink:{workout_id}")
        self.workouts[workout_id] = self.workout(workout_id, self.workouts[workout_id].workout_type)
        self.activity = (await self.get_activity(user_id, activity_id)).model_copy(
            update={"planned_workout_id": None}
        )
        return self.activity

    async def get_active_plan(self, user_id: str) -> TrainingPlan:
        return TrainingPlan(
            id="plan-1",
            user_id=user_id,
            title="Training plan",
            plan_type="weekly",
            start_date=DAY,
            end_date=DAY + timedelta(days=6),
        )

    async def list_plan_workouts_between(
        self, user_id: str, *, start: date, end: date, plan_id: str
    ) -> list[PlanWorkout]:
        assert user_id == self.activity.user_id
        return [
            w
            for w in self.workouts.values()
            if w.plan_id == plan_id and start <= w.workout_date <= end
        ]

    async def match_plan_workout_to_activity(
        self,
        *,
        user_id: str,
        workout_id: str,
        activity_id: str,
        completion_source: str,
        expected_activity_updated_at: datetime | None = None,
    ) -> None:
        if (
            expected_activity_updated_at is not None
            and self.activity.updated_at != expected_activity_updated_at
        ):
            raise ActivityUpdateConflictError("Activity changed before linking.")
        self.events.append(f"match:{workout_id}")
        assert completion_source == "auto_matched"
        self.activity = (await self.get_activity(user_id, activity_id)).model_copy(
            update={"planned_workout_id": workout_id}
        )


@pytest.fixture
def correction_repo(monkeypatch):
    repo = CorrectionRepo()
    monkeypatch.setattr(api_index, "repo", repo)
    monkeypatch.setitem(
        api_index.app.dependency_overrides,
        api_index.require_user_context,
        lambda: UserContext(
            user_id="athlete-1", scopes=["activities:write"], client_id="test", grant_id="test"
        ),
    )
    return repo


async def _post_correction(path: str, **fields):
    async with AsyncClient(
        transport=ASGITransport(app=api_index.app), base_url="http://test"
    ) as client:
        return await client.post(path, json={"activity_id": ACTIVITY_ID, **fields})


async def correct(**fields):
    return await _post_correction("/api/engine/update-activity", **fields)


async def _correct_from_text(monkeypatch, extraction: activity_text.ActivityTextExtraction):
    async def extract(_text: str) -> activity_text.ActivityTextExtraction:
        return extraction

    monkeypatch.setattr(activity_text, "extract_activity_text", extract)
    return await _post_correction("/api/engine/save-activity-from-text", text="Correction")


@pytest.mark.asyncio
async def test_correction_rescores_fit_rematches_and_is_idempotent(correction_repo) -> None:
    response = await correct(sport="Weight Training", rpe=6, athlete_notes="Gym session")

    assert response.status_code == 200, response.text
    body = response.json()
    activity = body["activity"]
    assert body["status"] == "updated"
    assert body["changed_fields"] == ["athlete_notes", "rpe", "sport"]
    assert body["matched_plan_workout"]["plan_workout_id"] == "gym"
    assert activity["planned_workout_id"] == "gym"
    assert activity["sport"] == "strength"
    assert activity["rpe"] == 6
    assert activity["athlete_notes"] == "Gym session"
    assert activity["tss"] > 0 and activity["tss"] != 85
    assert activity["intensity_factor"] is None
    assert activity["raw_extraction"]["declared_sport"] == "cycling"
    assert activity["activity_summary"]["session"]["sport"] == "strength"
    load = activity["activity_summary"]["load"]
    assert load["method"] == "tss_hr"
    assert load["session_rpe_load"] == 180
    assert "tss_power" not in load
    assert correction_repo.events == ["update", "unlink:ride", "match:gym"]

    repeated = await correct(sport="strength_training", rpe=6, athlete_notes="Gym session")
    assert repeated.status_code == 200
    assert repeated.json()["changed_fields"] == []
    assert correction_repo.events == ["update", "unlink:ride", "match:gym"]


@pytest.mark.asyncio
async def test_correction_preserves_compatible_plan_link(correction_repo) -> None:
    correction_repo.activity.sport = "training"
    correction_repo.activity.planned_workout_id = "gym"
    correction_repo.workouts["gym"] = CorrectionRepo.workout("gym", "strength", status="completed")

    response = await correct(sport="strength")

    assert response.status_code == 200
    assert response.json()["activity"]["planned_workout_id"] == "gym"
    assert correction_repo.events == ["update"]


@pytest.mark.asyncio
async def test_general_bucket_discipline_correction_can_rematch(correction_repo) -> None:
    correction_repo.activity.sport = "general"
    correction_repo.activity.raw_extraction["declared_sport"] = "snowboarding"
    correction_repo.workouts["surf"] = CorrectionRepo.workout("surf", "endurance").model_copy(
        update={"sport": "surfing"}
    )
    correction_repo.workouts["ride"].sport = "snowboarding"

    response = await correct(sport="Surfing")

    assert response.status_code == 200
    assert response.json()["changed_fields"] == ["sport"]
    assert response.json()["activity"]["sport"] == "general"
    assert response.json()["activity"]["raw_extraction"]["declared_sport"] == "snowboarding"
    assert response.json()["activity"]["planned_workout_id"] == "surf"
    assert correction_repo.events == ["update", "unlink:ride", "match:surf"]
    assert (await correct(sport="surfing")).json()["changed_fields"] == []
    assert correction_repo.events == ["update", "unlink:ride", "match:surf"]


@pytest.mark.asyncio
async def test_running_bucket_correction_does_not_score_skating_as_running(correction_repo) -> None:
    correction_repo.activity.sport = "running"
    correction_repo.activity.raw_extraction["declared_sport"] = "running"
    correction_repo.activity.avg_pace_sec_per_km = 300
    correction_repo.workouts["ride"].sport = "running"

    response = await correct(sport="Inline Skating")

    assert response.status_code == 200
    assert response.json()["changed_fields"] == ["sport"]
    activity = response.json()["activity"]
    assert activity["sport"] == "running"
    assert activity["avg_pace_sec_per_km"] == 300
    assert activity["activity_summary"]["load"]["method"] == "tss_hr"
    assert correction_repo.events == ["update"]


@pytest.mark.asyncio
async def test_equivalent_retry_finishes_a_failed_match(correction_repo, monkeypatch) -> None:
    match = correction_repo.match_plan_workout_to_activity

    async def fail_once(**kwargs):
        correction_repo.events.append("match_failed")
        monkeypatch.setattr(correction_repo, "match_plan_workout_to_activity", match)
        raise RuntimeError("matching temporarily unavailable")

    monkeypatch.setattr(correction_repo, "match_plan_workout_to_activity", fail_once)
    first = await correct(sport="strength")
    assert first.status_code == 200
    assert first.json()["changed_fields"] == ["sport"]
    assert first.json()["activity"]["planned_workout_id"] is None

    retry = await correct(sport="strength_training")
    assert retry.status_code == 200
    assert retry.json()["changed_fields"] == []
    assert retry.json()["matched_plan_workout"]["plan_workout_id"] == "gym"
    assert correction_repo.events == ["update", "unlink:ride", "match_failed", "match:gym"]


@pytest.mark.asyncio
async def test_sport_only_correction_preserves_null_fields(correction_repo) -> None:
    correction_repo.activity.rpe = 8
    correction_repo.activity.athlete_notes = "Good form"
    correction_repo.activity.fatigue_notes = "Arms tired"
    correction_repo.activity.fueling_notes = "A bottle"

    response = await correct(
        sport="strength",
        activity_date=None,
        rpe=None,
        athlete_notes=None,
        fatigue_notes=None,
        fueling_notes=None,
    )

    assert response.status_code == 200
    assert response.json()["changed_fields"] == ["sport"]
    activity = response.json()["activity"]
    assert activity["activity_date"] == DAY.isoformat()
    assert activity["rpe"] == 8
    assert activity["athlete_notes"] == "Good form"
    assert activity["fatigue_notes"] == "Arms tired"
    assert activity["fueling_notes"] == "A bottle"


@pytest.mark.asyncio
async def test_date_only_retry_rechecks_the_old_link_after_unlink_failure(
    correction_repo, monkeypatch
) -> None:
    correction_repo.workouts["ride"].workout_date = DAY + timedelta(days=1)
    correction_repo.workouts["earlier"] = CorrectionRepo.workout("earlier", "endurance").model_copy(
        update={"workout_date": DAY - timedelta(days=1)}
    )
    unlink = correction_repo.unlink_plan_workout_from_activity

    async def fail_once(**kwargs):
        correction_repo.events.append("unlink_failed")
        monkeypatch.setattr(correction_repo, "unlink_plan_workout_from_activity", unlink)
        raise RuntimeError("unlink temporarily unavailable")

    monkeypatch.setattr(correction_repo, "unlink_plan_workout_from_activity", fail_once)
    first = await correct(activity_date="2026-07-05")
    assert first.status_code == 200
    assert first.json()["changed_fields"] == ["activity_date"]
    assert first.json()["activity"]["planned_workout_id"] == "ride"
    assert correction_repo.events == ["update", "unlink_failed"]

    retry = await correct(activity_date="2026-07-05")
    assert retry.status_code == 200
    assert retry.json()["changed_fields"] == []
    assert retry.json()["matched_plan_workout"]["plan_workout_id"] == "earlier"
    assert correction_repo.events == ["update", "unlink_failed", "unlink:ride", "match:earlier"]


@pytest.mark.asyncio
async def test_date_correction_records_provenance_and_rematches(correction_repo) -> None:
    response = await correct(
        activity_date="2026-07-05", fatigue_notes="Tired", fueling_notes="A gel"
    )

    assert response.status_code == 200
    activity = response.json()["activity"]
    assert activity["activity_date"] == "2026-07-05"
    assert activity["duration_seconds"] == 1800
    assert activity["distance_meters"] == 16000
    assert activity["raw_extraction"]["prior_activity_date"] == DAY.isoformat()
    assert activity["raw_extraction"]["activity_date_source"] == "athlete_correction"
    assert activity["activity_summary"]["subjective"]["fatigue_notes"] == "Tired"
    assert activity["activity_summary"]["fueling"]["notes"] == "A gel"
    assert correction_repo.events[:2] == ["update", "unlink:ride"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("source", "reason"),
    [("fit_local_timestamp", "refused_authoritative"), ("utc_fallback", "refused_implausible")],
)
async def test_date_correction_cannot_override_recording_evidence(
    correction_repo, source, reason
) -> None:
    correction_repo.activity.raw_extraction["activity_date_source"] = source

    response = await correct(activity_date="2026-07-02", rpe=9)

    assert response.status_code == 422
    assert response.json()["detail"] == {"field": "activity_date", "reason": reason}
    assert correction_repo.events == []


@pytest.mark.asyncio
async def test_notes_only_leave_load_and_plan_alone(correction_repo) -> None:
    response = await correct(athlete_notes="Hard effort", sport=None, activity_date=None)

    assert response.status_code == 200
    assert response.json()["changed_fields"] == ["athlete_notes"]
    assert response.json()["activity"]["tss"] == 85
    assert response.json()["activity"]["planned_workout_id"] == "ride"
    assert correction_repo.events == ["update"]


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["intervals_sync", "screenshot_extract"])
async def test_date_only_edit_preserves_imported_non_fit_load(correction_repo, source) -> None:
    correction_repo.activity.source = source
    correction_repo.activity.avg_hr_bpm = None
    if source == "screenshot_extract":
        correction_repo.activity.started_at = None
        correction_repo.activity.raw_extraction["image_row"] = {"activity_date": DAY.isoformat()}

    response = await correct(activity_date="2026-07-05")

    assert response.status_code == 200
    assert response.json()["changed_fields"] == ["activity_date"]
    activity = response.json()["activity"]
    assert activity["id"] == ACTIVITY_ID
    assert activity["activity_date"] == "2026-07-05"
    assert activity["tss"] == 85
    if source == "screenshot_extract":
        assert activity["raw_extraction"]["image_row"]["activity_date"] == DAY.isoformat()


@pytest.mark.asyncio
@pytest.mark.parametrize("avg_hr", [None, 142])
async def test_sport_correction_preserves_authoritative_provider_tss(
    correction_repo, avg_hr
) -> None:
    correction_repo.activity.source = "intervals_sync"
    correction_repo.activity.avg_hr_bpm = avg_hr
    correction_repo.activity.activity_summary["load"] = {"primary_load": 85}

    response = await correct(sport="strength")

    assert response.status_code == 200
    activity = response.json()["activity"]
    assert activity["sport"] == "strength"
    assert activity["tss"] == 85
    assert activity["activity_summary"]["load"]["primary_load"] == 85


def _imported_screenshot(
    user_id: str, *, tss: float | None, avg_hr_bpm: int | None = None
) -> Activity:
    return build_image_activity(
        ImageActivityRow(
            activity_date=DAY,
            sport="Ride",
            duration_seconds=1800,
            avg_hr_bpm=avg_hr_bpm,
            tss=tss,
        ),
        user_id=user_id,
        source_app=None,
        image_object_key=None,
    ).model_copy(update={"id": ACTIVITY_ID, "planned_workout_id": "ride"})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("image_tss", "avg_hr_bpm", "expected_tss"),
    [
        pytest.param(42, None, 42, id="image-tss-without-hr"),
        pytest.param(0, 142, 0, id="zero-image-tss-with-hr"),
        pytest.param(None, 142, 27.9, id="estimated-tss"),
    ],
)
async def test_screenshot_sport_correction_respects_tss_provenance(
    correction_repo, image_tss, avg_hr_bpm, expected_tss
) -> None:
    screenshot = _imported_screenshot(
        correction_repo.activity.user_id, tss=image_tss, avg_hr_bpm=avg_hr_bpm
    )
    if image_tss is None:
        # A previous estimate must not be mistaken for a value read from the image.
        screenshot.tss = 35
        screenshot.activity_summary["load"] = {"primary_load": 35, "tss_hr": 35}
    correction_repo.activity = screenshot

    response = await correct(sport="strength")

    assert response.status_code == 200, response.text
    body = response.json()
    activity = body["activity"]
    assert body["changed_fields"] == ["sport"]
    assert activity["sport"] == "strength"
    assert activity["tss"] == expected_tss
    assert activity["activity_summary"]["load"]["primary_load"] == expected_tss
    assert activity["raw_extraction"].get("tss_source") == (
        "image" if image_tss is not None else None
    )

    retry = await correct(sport="strength_training")

    assert retry.status_code == 200, retry.text
    assert retry.json()["changed_fields"] == []
    assert retry.json()["activity"] == activity
    assert correction_repo.events == ["update", "unlink:ride", "match:gym"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("image_tss", "normalized_power_watts", "rpe"),
    [
        pytest.param(42, None, None, id="no-hr-or-power"),
        pytest.param(0, 200, None, id="zero-tss-with-usable-power"),
        pytest.param(42, None, 6, id="with-rpe-edit"),
    ],
)
async def test_text_sport_correction_preserves_screenshot_tss(
    correction_repo, monkeypatch, image_tss, normalized_power_watts, rpe
) -> None:
    screenshot = _imported_screenshot(correction_repo.activity.user_id, tss=image_tss)
    if normalized_power_watts is not None:
        screenshot.normalized_power_watts = normalized_power_watts
        screenshot.activity_summary["power"]["normalized_w"] = normalized_power_watts
        screenshot.activity_summary["thresholds_used"]["ftp_w"] = 200
    correction_repo.activity = screenshot
    correction_repo.thresholds = [
        SportThreshold(user_id=screenshot.user_id, sport="running", lt2_power_watts=200)
    ]

    response = await _correct_from_text(
        monkeypatch, activity_text.ActivityTextExtraction(sport="running", rpe=rpe)
    )

    assert response.status_code == 200, response.text
    activity = response.json()["activity"]
    assert activity["sport"] == "running"
    assert activity["tss"] == image_tss
    assert activity["raw_extraction"]["tss_source"] == "image"
    load = activity["activity_summary"]["load"]
    assert load["primary_load"] == image_tss
    assert "tss_power" not in load
    if rpe is not None:
        assert load["session_rpe_load"] == 180


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("image_tss", "text_fields", "estimated_tss", "rescored_tss"),
    [
        pytest.param(42, {"normalized_power_watts": 200}, 32, 50, id="estimate-replaces-tss"),
        pytest.param(32, {"normalized_power_watts": 200}, 32, 50, id="same-number-new-source"),
        pytest.param(42, {"moving_duration_seconds": 2400}, None, None, id="no-estimate"),
    ],
)
async def test_text_metric_edit_replaces_image_tss_provenance_before_sport_correction(
    correction_repo, monkeypatch, image_tss, text_fields, estimated_tss, rescored_tss
) -> None:
    screenshot = _imported_screenshot(correction_repo.activity.user_id, tss=image_tss)
    assert screenshot.raw_extraction is not None
    image_row = screenshot.raw_extraction["image_row"]
    assert image_row["tss"] == image_tss
    correction_repo.activity = screenshot
    correction_repo.thresholds = [
        SportThreshold(user_id=screenshot.user_id, sport="cycling", lt2_power_watts=250),
        SportThreshold(user_id=screenshot.user_id, sport="running", lt2_power_watts=200),
    ]

    metric_edit = await _correct_from_text(
        monkeypatch, activity_text.ActivityTextExtraction(**text_fields)
    )
    assert metric_edit.status_code == 200, metric_edit.text
    corrected = await correct(sport="running")
    assert corrected.status_code == 200, corrected.text
    body = corrected.json()
    assert body["changed_fields"] == ["sport"]

    for activity, expected in (
        (body["activity"], rescored_tss),
        (metric_edit.json()["activity"], estimated_tss),
    ):
        assert activity["tss"] == expected
        load = activity["activity_summary"]["load"]
        assert load.get("primary_load") == expected
        assert load.get("tss_power") == expected
        assert activity["raw_extraction"]["image_row"] == image_row
        assert "tss_source" not in activity["raw_extraction"]


@pytest.mark.asyncio
async def test_fit_correction_does_not_erase_load_on_context_error(
    correction_repo, monkeypatch
) -> None:
    async def unavailable(_user_id):
        raise ConnectError("profile temporarily unavailable")

    monkeypatch.setattr(correction_repo, "get_athlete_profile", unavailable)
    response = await correct(sport="strength")

    assert response.status_code == 503
    assert correction_repo.activity.tss == 85
    assert correction_repo.activity.intensity_factor == 0.9
    assert correction_repo.events == []


@pytest.mark.asyncio
async def test_rematch_skips_candidate_when_a_newer_correction_won(
    correction_repo, monkeypatch
) -> None:
    original_list = correction_repo.list_plan_workouts_between
    revision = datetime(2026, 7, 7, tzinfo=UTC)
    correction_repo.activity.updated_at = revision

    async def list_after_new_correction(*args, **kwargs):
        correction_repo.activity = correction_repo.activity.model_copy(
            update={"sport": "yoga", "updated_at": revision + timedelta(seconds=1)}
        )
        return await original_list(*args, **kwargs)

    monkeypatch.setattr(correction_repo, "list_plan_workouts_between", list_after_new_correction)
    response = await correct(sport="strength")

    assert response.status_code == 200
    assert "matched_plan_workout" not in response.json()
    assert correction_repo.activity.sport == "yoga"
    assert correction_repo.events == ["update", "unlink:ride"]


@pytest.mark.asyncio
async def test_stale_edit_returns_409_without_rematching(correction_repo, monkeypatch) -> None:
    async def conflicted(_activity):
        raise ActivityUpdateConflictError("Reload and retry.")

    monkeypatch.setattr(correction_repo, "update_activity", conflicted)
    response = await correct(sport="strength")

    assert response.status_code == 409
    assert correction_repo.activity.sport == "cycling"
    assert correction_repo.events == []


@pytest.mark.asyncio
async def test_correction_rejects_unknown_sport(correction_repo) -> None:
    response = await correct(sport="training")

    assert response.status_code == 422
    assert "Allowed categories:" in response.text and "strength" in response.text
    assert correction_repo.events == []


@pytest.mark.asyncio
async def test_correction_cannot_update_another_athletes_activity(correction_repo) -> None:
    correction_repo.activity.user_id = "another-athlete"

    response = await correct(sport="strength")

    assert response.status_code == 404
    assert correction_repo.events == []


@pytest.mark.asyncio
@pytest.mark.parametrize("image_tss", [32, 42], ids=["equal-estimate", "different-estimate"])
@pytest.mark.parametrize("text_route", [False, True], ids=["structured", "text"])
async def test_legacy_text_update_does_not_validate_stale_image_marker(
    correction_repo, monkeypatch, image_tss, text_route
) -> None:
    screenshot = _imported_screenshot(correction_repo.activity.user_id, tss=image_tss)
    screenshot.normalized_power_watts = 200
    screenshot.tss = 32  # Legacy text rescoring at cycling FTP 250 left the image marker behind.
    screenshot.activity_summary["load"] = {"primary_load": 32, "tss_power": 32}
    assert screenshot.raw_extraction is not None
    screenshot.raw_extraction["text_updates"] = [{"source": "text_extract"}]
    correction_repo.activity = screenshot
    correction_repo.thresholds = [
        SportThreshold(user_id=screenshot.user_id, sport="running", lt2_power_watts=200)
    ]

    if text_route:
        response = await _correct_from_text(
            monkeypatch, activity_text.ActivityTextExtraction(sport="running")
        )
    else:
        response = await correct(sport="running")
    assert response.status_code == 200, response.text
    activity = response.json()["activity"]
    assert activity["tss"] == 50
    assert activity["activity_summary"]["load"]["primary_load"] == 50
    assert "tss_source" not in activity["raw_extraction"]
    assert activity["raw_extraction"]["image_row"]["tss"] == image_tss


@pytest.mark.asyncio
@pytest.mark.parametrize("image_tss", [37.2, 42], ids=["equal-estimate", "different-estimate"])
@pytest.mark.parametrize("text_route", [False, True], ids=["structured", "text"])
async def test_legacy_structured_correction_does_not_validate_stale_image_marker(
    correction_repo, monkeypatch, image_tss, text_route
) -> None:
    screenshot = _imported_screenshot(
        correction_repo.activity.user_id, tss=image_tss, avg_hr_bpm=142
    )
    legacy, _ = activity_text.apply_activity_correction(
        screenshot, activity_text.ActivityCorrection(sport="running")
    )
    old_profile = AthleteProfile(user_id=legacy.user_id, resting_hr_bpm=55, max_hr_bpm=170)
    activity_text.recompute_activity_load(legacy, old_profile, [])
    assert legacy.activity_summary["load"]["tss_hr"] == 37.2
    assert legacy.raw_extraction is not None
    # The old scorer kept the marker but did not add text_updates on structured edits.
    legacy.raw_extraction["tss_source"] = "image"
    assert "text_updates" not in legacy.raw_extraction
    correction_repo.activity = legacy

    if text_route:
        response = await _correct_from_text(
            monkeypatch, activity_text.ActivityTextExtraction(sport="strength")
        )
    else:
        response = await correct(sport="strength")
    assert response.status_code == 200, response.text
    activity = response.json()["activity"]
    assert activity["sport"] == "strength"
    assert activity["tss"] == 27.9
    assert activity["activity_summary"]["load"]["primary_load"] == 27.9
    assert "tss_source" not in activity["raw_extraction"]
    assert activity["raw_extraction"]["image_row"] == legacy.raw_extraction["image_row"]


@pytest.mark.parametrize("conflict", ["mismatch", "missing-image-row", "zero-estimate"])
def test_image_tss_marker_requires_consistent_score_evidence(conflict: str) -> None:
    screenshot = _imported_screenshot("athlete-1", tss=0)
    assert screenshot.raw_extraction is not None
    if conflict == "mismatch":
        screenshot.tss = 35
        screenshot.activity_summary["load"]["primary_load"] = 35
    elif conflict == "missing-image-row":
        screenshot.raw_extraction.pop("image_row")
    else:
        screenshot.activity_summary["load"]["tss_hr"] = 0

    assert not activity_text.has_image_tss(screenshot)


@pytest.mark.asyncio
@pytest.mark.parametrize("text_first", [False, True], ids=["structured-first", "text-first"])
async def test_screenshot_tss_is_preserved_across_both_edit_routes(
    correction_repo, monkeypatch, text_first
) -> None:
    correction_repo.activity = _imported_screenshot(
        correction_repo.activity.user_id, tss=42, avg_hr_bpm=142
    )

    for sport, use_text in (("running", text_first), ("strength", not text_first)):
        if use_text:
            response = await _correct_from_text(
                monkeypatch, activity_text.ActivityTextExtraction(sport=sport, rpe=6)
            )
        else:
            response = await correct(sport=sport)
        assert response.status_code == 200, response.text
        activity = response.json()["activity"]
        assert activity["sport"] == sport
        assert activity["tss"] == 42
        assert activity["activity_summary"]["load"]["primary_load"] == 42
        assert activity["raw_extraction"]["tss_source"] == "image"
        assert activity["raw_extraction"]["image_row"]["sport"] == "Ride"


@pytest.mark.asyncio
async def test_fit_text_edit_routes_changed_inputs_through_historical_scorer(
    correction_repo, monkeypatch
) -> None:
    correction_repo.activity = Activity(
        id=ACTIVITY_ID,
        user_id="athlete-1",
        sport="running",
        activity_date=DAY,
        source="fit_upload",
        started_at=datetime(2026, 7, 6, 1, tzinfo=UTC),
        raw_extraction={"declared_sport": "running", "fit_session_count": 1},
        duration_seconds=3600,
        distance_meters=12000,
        avg_pace_sec_per_km=300,
        avg_hr_bpm=None,
        tss=None,
        activity_summary={"load": {"unscored_reason": "missing_running_threshold_pace"}},
    )
    # Threshold becomes effective after the activity date; historical scoring must ignore it.
    correction_repo.thresholds = [
        SportThreshold(
            id="future-run-threshold",
            user_id="athlete-1",
            sport="running",
            effective_from=DAY + timedelta(days=10),
            lt2_pace_sec_per_km=300,
        )
    ]

    # 1. Notes-only edit naming the same discipline keeps the shortcut without historical lookup.
    notes_only = await _correct_from_text(
        monkeypatch,
        activity_text.ActivityTextExtraction(
            sport="running", sport_confidence=0.95, athlete_notes="felt smooth"
        ),
    )
    assert notes_only.status_code == 200, notes_only.text
    assert not any(event.startswith("threshold:") for event in correction_repo.events)
    assert (
        notes_only.json()["activity"]["activity_summary"]["load"]["unscored_reason"]
        == "missing_running_threshold_pace"
    )

    # 2. Duration edit triggers historical FIT scoring; future-effective threshold stays excluded.
    duration_edit = await _correct_from_text(
        monkeypatch,
        activity_text.ActivityTextExtraction(
            moving_duration_seconds=5400, moving_duration_seconds_confidence=0.99
        ),
    )
    assert duration_edit.status_code == 200, duration_edit.text
    body = duration_edit.json()["activity"]
    assert f"threshold:running:{DAY.isoformat()}" in correction_repo.events
    assert body["duration_seconds"] == 5400
    assert body["tss"] is None
    assert body["activity_summary"]["load"]["unscored_reason"] == "missing_running_threshold_pace"
    assert body["activity_summary"]["thresholds_used"] == {}

    # 3. With a historical threshold effective on or before the activity date, pace TSS is scored.
    correction_repo.thresholds.append(
        SportThreshold(
            id="historical-run-threshold",
            user_id="athlete-1",
            sport="running",
            effective_from=DAY - timedelta(days=5),
            lt2_pace_sec_per_km=300,
        )
    )
    rescored = await _correct_from_text(
        monkeypatch,
        activity_text.ActivityTextExtraction(
            moving_duration_seconds=3600, moving_duration_seconds_confidence=0.99
        ),
    )
    assert rescored.status_code == 200, rescored.text
    rescored_activity = rescored.json()["activity"]
    assert rescored_activity["tss"] == 100.0
    assert rescored_activity["activity_summary"]["load"]["method"] == "tss_pace"
    assert (
        rescored_activity["activity_summary"]["thresholds_used"]["sport_threshold_id"]
        == "historical-run-threshold"
    )


@pytest.mark.asyncio
async def test_fit_text_edit_restoring_running_and_duration_rescores_with_updated_pace(
    correction_repo, monkeypatch
) -> None:
    correction_repo.activity = Activity(
        id=ACTIVITY_ID,
        user_id="athlete-1",
        sport="running",
        activity_date=DAY,
        source="fit_upload",
        started_at=datetime(2026, 7, 6, 1, tzinfo=UTC),
        raw_extraction={
            "declared_sport": "running",
            "text_declared_sport": "inline_skating",
            "fit_session_count": 1,
        },
        duration_seconds=3600,
        distance_meters=12000,
        avg_pace_sec_per_km=300,
        avg_hr_bpm=None,
        tss=None,
        activity_summary={
            "pace": {"avg_sec_per_km": 300},
            "load": {"unscored_reason": "missing_usable_sensor_data"},
        },
    )
    correction_repo.thresholds = [
        SportThreshold(
            id="historical-run-threshold",
            user_id="athlete-1",
            sport="running",
            effective_from=DAY - timedelta(days=5),
            lt2_pace_sec_per_km=300,
        )
    ]

    response = await _correct_from_text(
        monkeypatch,
        activity_text.ActivityTextExtraction(
            sport="running",
            sport_confidence=0.95,
            moving_duration_seconds=5400,
            moving_duration_seconds_confidence=0.99,
        ),
    )

    assert response.status_code == 200, response.text
    activity = response.json()["activity"]
    assert activity["duration_seconds"] == 5400
    assert activity["avg_pace_sec_per_km"] == 450
    assert activity["activity_summary"]["pace"]["avg_sec_per_km"] == 450
    assert activity["tss"] == 66.7
    assert activity["activity_summary"]["load"]["method"] == "tss_pace"
    assert activity["activity_summary"]["load"]["inputs"] == {
        "duration_seconds": 5400,
        "avg_pace_sec_per_km": 450,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["text", "structured"])
async def test_fit_without_device_start_scores_once_athlete_supplies_date(
    correction_repo, monkeypatch, route: str
) -> None:
    supplied = DAY - timedelta(days=3)
    correction_repo.activity = Activity(
        id=ACTIVITY_ID,
        user_id="athlete-1",
        sport="cycling",
        activity_date=DAY,
        source="fit_upload",
        started_at=None,
        raw_extraction={"activity_date_source": "utc_fallback", "fit_session_count": 1},
        duration_seconds=3600,
        avg_hr_bpm=142,
        activity_summary={"load": {"unscored_reason": "unusable_activity_date"}},
    )

    if route == "text":
        response = await _correct_from_text(
            monkeypatch,
            activity_text.ActivityTextExtraction(
                activity_date=supplied.isoformat(), activity_date_confidence=0.99
            ),
        )
    else:
        response = await correct(activity_date=supplied.isoformat())

    assert response.status_code == 200, response.text
    activity = response.json()["activity"]
    assert activity["activity_date"] == supplied.isoformat()
    assert activity["tss"] > 0
    assert activity["activity_summary"]["load"]["method"] == "tss_hr"
    assert "unscored_reason" not in activity["activity_summary"]["load"]
