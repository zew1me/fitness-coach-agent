"""The image-workout endpoint saves new rows, skips synced ones and reports every row (#700)."""

from collections.abc import Mapping
from datetime import UTC, date, datetime, timedelta

import httpx
import pytest
from httpx import ASGITransport, AsyncClient

from api import index as api_index
from backend.models.athlete import AthleteProfile, SportThreshold
from backend.models.auth import UserContext
from backend.models.training import Activity, PlanWorkout, TrainingPlan
from backend.repos.supabase_repo import ImageActivitySnapshot

USER = "athlete-1"
TODAY = datetime.now(UTC).date()
DAY = TODAY - timedelta(days=3)
PUBLIC_BASE = "https://pub-abc.r2.dev"
IMAGE_KEY = f"users/{USER}/chat-attachment/2026/12/13/log.png"


class ImageRepo:
    def __init__(self) -> None:
        self.activities: list[Activity] = [
            Activity(
                id="synced-ride",
                user_id=USER,
                sport="cycling",
                activity_date=DAY,
                duration_seconds=4260,
                source="intervals_sync",
                source_file_key="intervals:i1",
            )
        ]
        self.created: list[Activity] = []
        self.workouts: list[PlanWorkout] = []
        self.active_plan: TrainingPlan | None = TrainingPlan(
            id="plan-1",
            user_id=USER,
            title="Training plan",
            plan_type="weekly",
            start_date=DAY,
            end_date=DAY + timedelta(days=6),
        )
        self.matches: list[tuple[str, str]] = []
        self.revision = datetime.now(UTC)
        self.fail_on_create: set[int] = set()
        self.range_requests: list[tuple[date, date]] = []
        self.load_refreshes: list[date] = []
        self.refresh_error: Exception | None = None

    async def save_image_activity_batch(
        self,
        user_id: str,
        *,
        window: tuple[date, date],
        image_key: str | None,
        expected_snapshot: str | None = None,
        activities: list[Activity] | None = None,
    ) -> ImageActivitySnapshot | list[Activity | None]:
        assert user_id == USER
        start, end = window
        if expected_snapshot is None:
            self.range_requests.append((start, end))
        if expected_snapshot != str(len(self.created)):
            return ImageActivitySnapshot(
                str(len(self.created)),
                [
                    a
                    for a in self.activities
                    if start <= a.activity_date <= end
                    or (
                        a.source == "screenshot_extract"
                        and (
                            a.source_file_key == image_key
                            or (
                                (a.source_file_key is None) != (image_key is None)
                                and (
                                    (a.raw_extraction or {}).get("athlete_confirmed_distinct")
                                    is True
                                    or (a.raw_extraction or {})
                                    .get("image_row", {})
                                    .get("activity_date")
                                    != a.activity_date.isoformat()
                                )
                            )
                        )
                        and start.isoformat()
                        <= (a.raw_extraction or {}).get("image_row", {}).get("activity_date", "")
                        <= end.isoformat()
                    )
                ],
            )
        assert activities is not None
        return [self._create_activity(activity) for activity in activities]

    async def get_athlete_profile(self, user_id: str) -> AthleteProfile:
        return AthleteProfile(user_id=user_id, resting_hr_bpm=50, max_hr_bpm=190)

    async def get_active_thresholds(self, _user_id: str) -> list[SportThreshold]:
        return []

    def _create_activity(self, activity: Activity) -> Activity | None:
        if len(self.created) in self.fail_on_create:
            self.fail_on_create.discard(len(self.created))
            return None
        saved = activity.model_copy(
            update={"id": f"new-{len(self.created) + 1}", "updated_at": self.revision}
        )
        self.created.append(saved)
        return saved

    async def refresh_training_load(self, user_id: str, today: date) -> bool:
        assert user_id == USER
        self.load_refreshes.append(today)
        if self.refresh_error is not None:
            raise self.refresh_error
        return True

    async def get_active_plan(self, user_id: str) -> TrainingPlan | None:
        assert user_id == USER
        return self.active_plan

    async def list_plan_workouts_between(
        self, user_id: str, *, start: date, end: date, plan_id: str
    ):
        assert user_id == USER
        return [w for w in self.workouts if w.plan_id == plan_id and start <= w.workout_date <= end]

    async def match_plan_workout_to_activity(
        self,
        *,
        user_id: str,
        workout_id: str,
        activity_id: str,
        completion_source: str,
        expected_activity_updated_at: datetime | None = None,
    ) -> None:
        assert completion_source == "auto_matched"
        assert expected_activity_updated_at == self.revision
        self.matches.append((workout_id, activity_id))


@pytest.fixture
def image_repo(monkeypatch):
    repo = ImageRepo()
    monkeypatch.setattr(api_index, "repo", repo)
    monkeypatch.setattr("backend.services.r2.settings.r2_public_base_url", PUBLIC_BASE)
    monkeypatch.setitem(
        api_index.app.dependency_overrides,
        api_index.require_user_context,
        lambda: UserContext(
            user_id=USER,
            scopes=["metrics:write", "plans:read", "plans:write"],
            client_id="test",
            grant_id="test",
        ),
    )
    return repo


def image_row(**fields: object) -> dict[str, object]:
    values: dict[str, object] = {
        "activity_date": DAY.isoformat(),
        "sport": "Ride",
        "title": None,
        "duration_seconds": None,
        "distance_meters": None,
        "elevation_gain_meters": None,
        "avg_hr_bpm": None,
        "max_hr_bpm": None,
        "avg_power_watts": None,
        "tss": None,
        "confirmed_distinct": None,
    }
    values.update(fields)
    return values


async def save(payload: Mapping[str, object]) -> httpx.Response:
    async with AsyncClient(
        transport=ASGITransport(app=api_index.app), base_url="http://test"
    ) as client:
        return await client.post("/api/engine/save-activities-from-image", json=payload)


@pytest.mark.asyncio
async def test_saves_new_rows_skips_synced_ones_and_reports_each_row(image_repo) -> None:
    image_repo.workouts.append(
        PlanWorkout(
            id="plan-run",
            user_id=USER,
            plan_id="plan-1",
            workout_date=DAY,
            day_of_week=DAY.weekday(),
            week_number=1,
            sport="running",
            workout_type="endurance",
            title="Easy run",
            target_duration_minutes=30,
        )
    )

    response = await save(
        {
            "image_url": f"{PUBLIC_BASE}/{IMAGE_KEY}",
            "source_app": "Garmin Connect",
            "activities": [
                image_row(duration_seconds=4500, title="Evening ride"),
                image_row(sport="Run", duration_seconds=1800, avg_hr_bpm=150),
                image_row(sport="Strength", activity_date=(DAY - timedelta(days=1)).isoformat()),
                image_row(
                    sport="Walk",
                    activity_date=(TODAY + timedelta(days=5)).isoformat(),
                    duration_seconds=1200,
                ),
            ],
        }
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "processed"
    assert (body["saved_count"], body["duplicate_count"], body["invalid_count"]) == (1, 1, 2)
    assert body["failed_count"] == 0
    assert body["image_reference_saved"] is True
    duplicate, saved, missing_metric, future = body["results"]
    assert duplicate["status"] == "duplicate"
    assert duplicate["existing_activity"]["id"] == "synced-ride"
    assert duplicate["existing_activity"]["source"] == "intervals_sync"
    assert saved["status"] == "saved"
    assert saved["activity"]["sport"] == "running"
    assert saved["activity"]["source"] == "screenshot_extract"
    assert saved["activity"]["tss"] > 0
    assert saved["matched_plan_workout"]["plan_workout_id"] == "plan-run"
    assert missing_metric == {
        "index": 2,
        "status": "invalid",
        "reason": "no duration or distance was read for this row",
    }
    assert future["reason"] == "activity_date is in the future"

    [created] = image_repo.created
    assert created.source_file_key == IMAGE_KEY
    assert created.raw_extraction is not None
    assert created.raw_extraction["entered_from"] == "image"
    assert created.raw_extraction["source_app"] == "Garmin Connect"
    assert created.activity_summary["load"]["tss_hr"] == created.tss
    assert image_repo.matches == [("plan-run", "new-1")]
    assert image_repo.range_requests == [(DAY - timedelta(days=1), TODAY + timedelta(days=5))]
    assert body["load_rebuild"] == "updated"
    assert image_repo.load_refreshes == [TODAY]


@pytest.mark.asyncio
async def test_repeating_the_same_call_saves_nothing_new(image_repo) -> None:
    payload = {
        "image_url": None,
        "source_app": None,
        "activities": [image_row(sport="Run", duration_seconds=1800, avg_hr_bpm=150)],
    }

    first = await save(payload)
    image_repo.activities.extend(image_repo.created)
    second = await save(payload)

    assert first.json()["saved_count"] == 1
    assert second.json()["saved_count"] == 0
    assert second.json()["results"][0]["existing_activity"]["id"] == "new-1"
    assert len(image_repo.created) == 1
    # Only the call that saved a scored row refreshes training load.
    assert "load_rebuild" not in second.json()
    assert len(image_repo.load_refreshes) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("confirmed_distinct", "retry_confirmation"), [(None, None), (True, True), (True, None)]
)
@pytest.mark.parametrize("retry_sport", ["run", "running"])
async def test_a_replay_matches_the_saved_sport_under_another_spelling(
    image_repo, confirmed_distinct: bool | None, retry_confirmation: bool | None, retry_sport: str
) -> None:
    original = image_row(sport="Run", duration_seconds=1800, confirmed_distinct=confirmed_distinct)
    payload = {"image_url": f"{PUBLIC_BASE}/{IMAGE_KEY}", "activities": [original]}

    first = await save(payload)
    image_repo.activities.extend(image_repo.created)
    retry = {**original, "sport": retry_sport, "confirmed_distinct": retry_confirmation}
    replay = await save({**payload, "activities": [retry]})

    assert first.json()["results"][0]["status"] == "saved"
    assert replay.json()["results"][0]["status"] == "duplicate"
    assert replay.json()["results"][0]["existing_activity"]["id"] == "new-1"
    [created] = image_repo.created
    assert created.raw_extraction["image_row"]["sport"] == "Run"


@pytest.mark.asyncio
async def test_a_replay_finds_a_saved_row_whose_date_was_corrected(image_repo) -> None:
    payload = {
        "image_url": f"{PUBLIC_BASE}/{IMAGE_KEY}",
        "source_app": None,
        "activities": [image_row(sport="Run", duration_seconds=1800)],
    }

    first = await save(payload)
    # The athlete then moves the saved run to a day outside the batch's date range.
    corrected = image_repo.created[0].model_copy(update={"activity_date": DAY - timedelta(days=5)})
    image_repo.activities.append(corrected)
    replay = await save(payload)

    assert first.json()["saved_count"] == 1
    assert [r["status"] for r in replay.json()["results"]] == ["duplicate"]
    assert replay.json()["results"][0]["existing_activity"]["id"] == "new-1"
    assert len(image_repo.created) == 1


@pytest.mark.asyncio
async def test_a_confirmed_separate_workout_is_saved_once_across_retries(image_repo) -> None:
    payload = {
        "image_url": None,
        "source_app": None,
        "activities": [image_row(duration_seconds=4260, confirmed_distinct=True)],
    }

    first = await save(payload)
    image_repo.activities.extend(image_repo.created)
    retry = await save(payload)

    assert first.json()["results"][0]["status"] == "saved"
    assert image_repo.created[0].raw_extraction["athlete_confirmed_distinct"] is True
    assert retry.json()["results"][0]["existing_activity"]["id"] == "new-1"
    assert len(image_repo.created) == 1


@pytest.mark.asyncio
async def test_image_import_keeps_equal_workouts_on_different_dates_distinct(image_repo) -> None:
    first = await save(
        {
            "image_url": f"{PUBLIC_BASE}/{IMAGE_KEY}",
            "activities": [image_row(sport="Run", duration_seconds=1800, confirmed_distinct=True)],
        }
    )
    image_repo.activities.extend(image_repo.created)
    next_day = DAY + timedelta(days=1)
    second = await save(
        {
            "image_url": f"{PUBLIC_BASE}/{IMAGE_KEY}",
            "activities": [
                image_row(sport="Run", duration_seconds=1800, activity_date=next_day.isoformat())
            ],
        }
    )

    assert first.json()["results"][0]["status"] == "saved"
    assert second.json()["results"][0]["status"] == "saved"
    assert [(a.id, a.activity_date) for a in image_repo.created] == [
        ("new-1", DAY),
        ("new-2", next_day),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("save_with_key", [False, True])
async def test_corrected_unconfirmed_row_with_changed_key_requires_confirmation(
    image_repo, save_with_key: bool
) -> None:
    row = image_row(sport="Run", duration_seconds=1800)
    original_key = IMAGE_KEY if save_with_key else None
    changed_key = None if save_with_key else IMAGE_KEY
    initial = (await save({"image_url": original_key, "activities": [row]})).json()
    assert initial["saved_count"] == 1
    first = image_repo.created[0].model_copy(update={"activity_date": DAY - timedelta(days=5)})
    image_repo.activities.append(first)

    payload = {"image_url": changed_key, "activities": [row]}
    held = (await save(payload)).json()
    assert held["results"][0]["status"] == "needs_confirmation"
    assert held["results"][0]["possible_existing_activity"]["id"] == first.id
    assert len(image_repo.created) == 1

    confirmed = {
        **row,
        "confirmed_distinct": True,
        "key_change_confirmation": held["results"][0]["confirmation_token"],
    }
    assert (await save({**payload, "activities": [confirmed]})).json()["saved_count"] == 1
    image_repo.activities.append(image_repo.created[-1])
    assert (await save({**payload, "activities": [confirmed]})).json()["duplicate_count"] == 1


@pytest.mark.asyncio
async def test_a_sibling_duplicate_does_not_hide_a_corrected_keyless_save(image_repo) -> None:
    row = image_row(sport="Run", duration_seconds=1800)
    assert (await save({"image_url": None, "activities": [row]})).json()["saved_count"] == 1
    # The athlete moves the saved run to the previous day.
    corrected_day = DAY - timedelta(days=1)
    first = image_repo.created[0].model_copy(update={"activity_date": corrected_day})
    image_repo.activities.append(first)

    # A keyed retry repeats the original row and also shows a run on the corrected day.
    sibling = {**row, "activity_date": corrected_day.isoformat()}
    body = (await save({"image_url": IMAGE_KEY, "activities": [row, sibling]})).json()

    held, duplicate = body["results"]
    assert held["status"] == "needs_confirmation"
    assert held["possible_existing_activity"]["id"] == first.id
    assert duplicate["status"] == "duplicate"
    assert duplicate["existing_activity"]["id"] == first.id
    assert len(image_repo.created) == 1

    # The token does not depend on the sibling, so the held row can be resent alone.
    confirmed = {
        **row,
        "confirmed_distinct": True,
        "key_change_confirmation": held["confirmation_token"],
    }
    resent = (await save({"image_url": IMAGE_KEY, "activities": [confirmed]})).json()
    assert resent["saved_count"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("held_by", ["date_correction", "reread"])
async def test_a_same_day_duplicate_is_reported_before_an_image_replay_hold(
    image_repo, held_by: str
) -> None:
    row = image_row(sport="Run", duration_seconds=1800, title="Easy run")
    if held_by == "date_correction":
        save_key, retry_row = None, row
    else:
        save_key, retry_row = IMAGE_KEY, {**row, "title": "Morning run"}
    assert (await save({"image_url": save_key, "activities": [row]})).json()["saved_count"] == 1
    earlier = image_repo.created[0]
    if held_by == "date_correction":
        earlier = earlier.model_copy(update={"activity_date": DAY - timedelta(days=5)})
    # A watch recording of a run on the same day syncs after the image save.
    recording = Activity(
        id="synced-run",
        user_id=USER,
        sport="running",
        activity_date=DAY,
        duration_seconds=1790,
        source="intervals_sync",
        source_file_key="intervals:i2",
    )
    image_repo.activities += [earlier, recording]

    payload = {"image_url": IMAGE_KEY, "activities": [retry_row]}
    [duplicate] = (await save(payload)).json()["results"]
    # Either reading means the workout is already logged. The recording is stronger
    # evidence, so it is reported first and nothing is written.
    assert duplicate["status"] == "duplicate"
    assert duplicate["existing_activity"]["id"] == recording.id

    # Ruling out the recording does not skip the earlier image save: it is held next.
    distinct = {**retry_row, "confirmed_distinct": True}
    [held] = (await save({**payload, "activities": [distinct]})).json()["results"]
    assert held["status"] == "needs_confirmation"
    assert held["possible_existing_activity"]["id"] == earlier.id
    assert len(image_repo.created) == 1

    confirmed = {**distinct, "key_change_confirmation": held["confirmation_token"]}
    assert (await save({**payload, "activities": [confirmed]})).json()["saved_count"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("held_by", ["date_correction", "reread"])
async def test_a_recording_arriving_before_confirmation_resend_invalidates_the_token(
    image_repo, held_by: str
) -> None:
    row = image_row(sport="Run", duration_seconds=1800, title="Easy run")
    if held_by == "date_correction":
        save_key, retry_row = None, row
    else:
        save_key, retry_row = IMAGE_KEY, {**row, "title": "Morning run"}
    assert (await save({"image_url": save_key, "activities": [row]})).json()["saved_count"] == 1
    earlier = image_repo.created[0]
    if held_by == "date_correction":
        earlier = earlier.model_copy(update={"activity_date": DAY - timedelta(days=5)})
    image_repo.activities.append(earlier)

    # Turn 1: no same-day recording exists yet, so the row is held for the earlier save.
    payload = {"image_url": IMAGE_KEY, "activities": [retry_row]}
    [held] = (await save(payload)).json()["results"]
    assert held["status"] == "needs_confirmation"
    assert held["possible_existing_activity"]["id"] == earlier.id

    # Between the hold and the athlete's reply, a matching same-day watch recording syncs.
    recording = Activity(
        id="late-synced-run",
        user_id=USER,
        sport="running",
        activity_date=DAY,
        duration_seconds=1790,
        source="intervals_sync",
        source_file_key="intervals:i-late",
    )
    image_repo.activities.append(recording)

    # Turn 2: resending the old token must not write past the newly visible recording.
    stale_confirmed = {
        **retry_row,
        "confirmed_distinct": True,
        "key_change_confirmation": held["confirmation_token"],
    }
    [reheld] = (await save({**payload, "activities": [stale_confirmed]})).json()["results"]
    assert reheld["status"] == "needs_confirmation"
    assert reheld["possible_existing_activity"]["id"] == recording.id
    assert reheld["confirmation_token"] != held["confirmation_token"]
    assert len(image_repo.created) == 1

    # Confirming with the refreshed token that covers the recording allows the save,
    # and an unrelated same-day activity (different sport) does not invalidate it.
    image_repo.activities.append(
        Activity(
            id="same-day-ride",
            user_id=USER,
            sport="cycling",
            activity_date=DAY,
            duration_seconds=3600,
            source="intervals_sync",
            source_file_key="intervals:i-ride",
        )
    )
    refreshed = {**stale_confirmed, "key_change_confirmation": reheld["confirmation_token"]}
    assert (await save({**payload, "activities": [refreshed]})).json()["saved_count"] == 1


@pytest.mark.asyncio
async def test_disappearing_replay_still_rechecks_confirmation_against_recording(
    image_repo,
) -> None:
    row = image_row(sport="Run", duration_seconds=1800, title="Easy run")
    assert (await save({"image_url": None, "activities": [row]})).json()["saved_count"] == 1
    earlier = image_repo.created[0].model_copy(update={"activity_date": DAY - timedelta(days=5)})
    image_repo.activities.append(earlier)
    payload = {"image_url": IMAGE_KEY, "activities": [row]}
    [held] = (await save(payload)).json()["results"]
    assert held["status"] == "needs_confirmation"

    # The original row is corrected back to its image date and no longer qualifies
    # as a key-change replay. A different matching recording has also arrived.
    image_repo.activities.remove(earlier)
    image_repo.activities.append(earlier.model_copy(update={"activity_date": DAY}))
    recording = Activity(
        id="late-recording",
        user_id=USER,
        sport="running",
        activity_date=DAY,
        duration_seconds=1790,
        source="intervals_sync",
    )
    image_repo.activities.append(recording)
    stale = {
        **row,
        "confirmed_distinct": True,
        "key_change_confirmation": held["confirmation_token"],
    }
    [reheld] = (await save({**payload, "activities": [stale]})).json()["results"]
    assert reheld["status"] == "needs_confirmation"
    assert {a["id"] for a in reheld["possible_existing_activities"]} == {earlier.id, recording.id}
    assert reheld["confirmation_token"] != held["confirmation_token"]
    assert len(image_repo.created) == 1

    confirmed = {**stale, "key_change_confirmation": reheld["confirmation_token"]}
    assert (await save({**payload, "activities": [confirmed]})).json()["saved_count"] == 1


@pytest.mark.asyncio
async def test_second_recording_refreshes_stale_confirmation_context(image_repo) -> None:
    row = image_row(sport="Run", duration_seconds=1800, title="Easy run")
    assert (await save({"image_url": IMAGE_KEY, "activities": [row]})).json()["saved_count"] == 1
    image_repo.activities.append(image_repo.created[0])
    retry_row = {**row, "title": "Morning run"}
    payload = {"image_url": IMAGE_KEY, "activities": [retry_row]}
    [held] = (await save(payload)).json()["results"]
    for identifier in ("first-recording", "second-recording"):
        image_repo.activities.append(
            Activity(
                id=identifier,
                user_id=USER,
                sport="running",
                activity_date=DAY,
                duration_seconds=1790,
                source="intervals_sync",
            )
        )
        confirmed = {
            **retry_row,
            "confirmed_distinct": True,
            "key_change_confirmation": held["confirmation_token"],
        }
        [held] = (await save({**payload, "activities": [confirmed]})).json()["results"]
        assert held["status"] == "needs_confirmation"
        assert "matching workout on this date" in held["reason"]
        assert held["possible_existing_activity"]["id"] == "first-recording"
        assert len(image_repo.created) == 1


@pytest.mark.asyncio
async def test_confirmation_discloses_all_candidates_and_rechecks_new_recordings(
    image_repo,
) -> None:
    row = image_row(sport="Run", duration_seconds=1800, title="Easy run")
    assert (await save({"image_url": IMAGE_KEY, "activities": [row]})).json()["saved_count"] == 1
    original = image_repo.created[0]
    image_repo.activities.extend([original, original.model_copy(update={"id": "other-image"})])
    retry = {**row, "title": "Morning run"}
    payload = {"image_url": IMAGE_KEY, "activities": [retry]}
    [held] = (await save(payload)).json()["results"]
    assert {a["id"] for a in held["possible_existing_activities"]} == {original.id, "other-image"}
    for identifier in ("watch-a", "watch-b"):
        image_repo.activities.append(
            Activity(
                id=identifier,
                user_id=USER,
                sport="running",
                activity_date=DAY,
                duration_seconds=1790,
                source="intervals_sync",
            )
        )
    confirmed = {
        **retry,
        "confirmed_distinct": True,
        "key_change_confirmation": held["confirmation_token"],
    }
    [refreshed] = (await save({**payload, "activities": [confirmed]})).json()["results"]
    assert refreshed["status"] == "needs_confirmation"
    assert {a["id"] for a in refreshed["possible_existing_activities"]} == {
        original.id,
        "other-image",
        "watch-a",
        "watch-b",
    }
    assert len(image_repo.created) == 1
    confirmed["key_change_confirmation"] = refreshed["confirmation_token"]
    assert (await save({**payload, "activities": [confirmed]})).json()["saved_count"] == 1


@pytest.mark.asyncio
async def test_too_many_confirmation_candidates_cannot_be_confirmed(image_repo) -> None:
    row = image_row(sport="Run", duration_seconds=1800, title="Easy run")
    assert (await save({"image_url": IMAGE_KEY, "activities": [row]})).json()["saved_count"] == 1
    original = image_repo.created[0]
    image_repo.activities.extend(
        original.model_copy(update={"id": f"image-{i}"}) for i in range(21)
    )
    retry = {**row, "title": "Morning run", "confirmed_distinct": True}
    [held] = (await save({"image_url": IMAGE_KEY, "activities": [retry]})).json()["results"]
    assert held["status"] == "needs_confirmation"
    assert held["confirmation_token"] is None
    assert held["possible_existing_activities"] == []
    assert "reconcile" in held["reason"]
    assert len(image_repo.created) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("save_with_key", [False, True])
@pytest.mark.parametrize("date_corrected", [False, True])
async def test_confirmed_row_key_change_requires_fresh_confirmation(
    image_repo, save_with_key: bool, date_corrected: bool
) -> None:
    row = image_row(sport="Run", duration_seconds=1800, confirmed_distinct=True)
    original_key = IMAGE_KEY if save_with_key else None
    changed_key = None if save_with_key else IMAGE_KEY
    initial = await save({"image_url": original_key, "activities": [row]})
    assert initial.json()["saved_count"] == 1
    [first] = image_repo.created
    if date_corrected:
        first = first.model_copy(update={"activity_date": DAY - timedelta(days=5)})
    image_repo.activities.append(first)

    retry = {"image_url": changed_key, "activities": [{**row, "sport": "running"}]}
    response = await save(retry)
    assert response.status_code == 200, response.text
    body = response.json()
    [ambiguous] = body["results"]
    assert ambiguous["status"] == "needs_confirmation"
    assert ambiguous["possible_existing_activity"]["id"] == "new-1"
    assert body["needs_confirmation_count"] == 1
    assert body["saved_count"] == body["duplicate_count"] == 0
    assert len(image_repo.created) == 1
    # Neither the old confirmation nor a token from a different ambiguity is enough.
    stale = await save({**retry, "activities": [{**row, "key_change_confirmation": "0" * 64}]})
    assert stale.json()["results"][0]["confirmation_token"] == ambiguous["confirmation_token"]
    assert len(image_repo.created) == 1

    # Same input values can mean a real second workout. A fresh confirmation writes it.
    distinct = {
        **retry,
        "activities": [{**row, "key_change_confirmation": ambiguous["confirmation_token"]}],
    }
    second = (await save(distinct)).json()
    assert second["saved_count"] == 1
    assert second["results"][0]["activity"]["id"] == "new-2"
    assert image_repo.created[-1].source_file_key == changed_key
    assert "key_change_confirmation" not in image_repo.created[-1].raw_extraction["image_row"]
    image_repo.activities.append(image_repo.created[-1])

    repeated = (await save(distinct)).json()
    assert repeated["duplicate_count"] == 1
    assert repeated["results"][0]["existing_activity"]["id"] == "new-2"
    assert len(image_repo.created) == 2


@pytest.mark.asyncio
async def test_confirmed_identical_rows_with_different_known_keys_save_separately(
    image_repo,
) -> None:
    row = image_row(sport="Run", duration_seconds=1800, confirmed_distinct=True)
    first = await save({"image_url": IMAGE_KEY, "activities": [row]})
    image_repo.activities.extend(image_repo.created)

    second = await save(
        {"image_url": IMAGE_KEY.replace("log.png", "other.png"), "activities": [row]}
    )

    assert first.json()["saved_count"] == second.json()["saved_count"] == 1
    assert second.json()["needs_confirmation_count"] == 0
    assert len(image_repo.created) == 2


@pytest.mark.asyncio
async def test_partial_save_retry_saves_failed_row_without_duplicating_confirmed_row(
    image_repo,
) -> None:
    image_repo.activities = [
        Activity(
            id="synced-long",
            user_id=USER,
            sport="cycling",
            activity_date=DAY,
            duration_seconds=3000,
            source="intervals_sync",
            source_file_key="intervals:i1",
        )
    ]
    image_repo.fail_on_create = {0}
    payload = {
        "image_url": f"{PUBLIC_BASE}/{IMAGE_KEY}",
        "source_app": None,
        "activities": [
            image_row(duration_seconds=1800),
            image_row(duration_seconds=2400, confirmed_distinct=True),
        ],
    }

    first = await save(payload)
    image_repo.activities.extend(image_repo.created)
    retry = await save(payload)

    assert [r["status"] for r in first.json()["results"]] == ["failed", "saved"]
    assert len(image_repo.created) == 2
    retry_body = retry.json()
    assert [r["status"] for r in retry_body["results"]] == ["saved", "duplicate"]
    assert retry_body["results"][0]["activity"]["duration_seconds"] == 1800
    assert retry_body["results"][1]["existing_activity"]["id"] == "new-1"


@pytest.mark.asyncio
async def test_image_tss_is_kept_instead_of_an_estimate(image_repo) -> None:
    response = await save(
        {
            "image_url": None,
            "source_app": "TrainingPeaks",
            "activities": [image_row(sport="Run", duration_seconds=1800, avg_hr_bpm=150, tss=42)],
        }
    )

    assert response.json()["results"][0]["activity"]["tss"] == 42
    assert image_repo.created[0].raw_extraction["tss_source"] == "image"


@pytest.mark.asyncio
async def test_foreign_image_reference_is_dropped_but_the_rows_still_save(image_repo) -> None:
    response = await save(
        {
            "image_url": f"{PUBLIC_BASE}/users/someone-else/chat-attachment/log.png",
            "source_app": None,
            "activities": [image_row(sport="Run", duration_seconds=1800)],
        }
    )

    assert response.json()["saved_count"] == 1
    assert response.json()["image_reference_saved"] is False
    assert image_repo.created[0].source_file_key is None


@pytest.mark.asyncio
async def test_a_failed_row_is_reported_without_hiding_saved_rows(image_repo) -> None:
    image_repo.fail_on_create = {1}

    response = await save(
        {
            "image_url": None,
            "source_app": None,
            "activities": [
                image_row(sport="Run", duration_seconds=1800),
                image_row(sport="Swim", duration_seconds=1800),
                image_row(sport="Hike", duration_seconds=5400),
            ],
        }
    )

    assert response.status_code == 200
    body = response.json()
    assert [r["status"] for r in body["results"]] == ["saved", "failed", "saved"]
    assert (body["saved_count"], body["failed_count"]) == (2, 1)


@pytest.mark.asyncio
async def test_schema_violations_are_rejected_before_anything_is_written(image_repo) -> None:
    response = await save(
        {
            "image_url": None,
            "source_app": None,
            "activities": [image_row(sport="Run", duration_seconds=1800, avg_hr_bpm=400)],
        }
    )

    assert response.status_code == 422
    assert image_repo.created == []
    assert image_repo.range_requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scopes", "expect_match", "expect_details"),
    [
        (["metrics:write"], False, False),
        (["metrics:write", "plans:read"], False, False),
        (["metrics:write", "plans:write"], True, False),
        (["metrics:write", "plans:write", "plans:read"], True, True),
    ],
)
async def test_image_matching_respects_plan_scopes(
    image_repo, monkeypatch, scopes, expect_match, expect_details
) -> None:
    monkeypatch.setitem(
        api_index.app.dependency_overrides,
        api_index.require_user_context,
        lambda: UserContext(user_id=USER, scopes=scopes),
    )
    image_repo.workouts.append(
        PlanWorkout(
            id="plan-run",
            user_id=USER,
            plan_id="plan-1",
            workout_date=DAY,
            day_of_week=DAY.weekday(),
            week_number=1,
            sport="running",
            workout_type="endurance",
            title="Easy run",
            target_duration_minutes=30,
        )
    )
    # Equal candidates would sort by ID, giving the superseded workout first pick without
    # the active-plan filter. Plan scope must apply even if cleanup never ran.
    image_repo.workouts.append(
        image_repo.workouts[0].model_copy(update={"id": "old-run", "plan_id": "old-plan"})
    )
    response = await save({"activities": [image_row(sport="Run", duration_seconds=1800)]})
    assert response.status_code == 200, response.text
    [result] = response.json()["results"]
    assert result["status"] == "saved"
    assert image_repo.matches == ([("plan-run", "new-1")] if expect_match else [])
    assert ("matched_plan_workout" in result) is expect_details


@pytest.mark.parametrize("has_replacement", [True, False], ids=["unfinished", "no-active-plan"])
async def test_image_activity_does_not_fall_back_to_a_superseded_workout(
    image_repo, has_replacement
) -> None:
    if not has_replacement:
        image_repo.active_plan = None
    image_repo.workouts.append(
        PlanWorkout(
            id="old-run",
            user_id=USER,
            plan_id="old-plan",
            workout_date=TODAY,
            day_of_week=TODAY.weekday(),
            week_number=1,
            sport="running",
            workout_type="endurance",
            title="Easy run",
            target_duration_minutes=30,
        )
    )
    response = await save(
        {
            "activities": [
                image_row(sport="Run", duration_seconds=1800, activity_date=TODAY.isoformat())
            ]
        }
    )
    assert response.status_code == 200, response.text
    [result] = response.json()["results"]
    assert result["status"] == "saved"
    assert "matched_plan_workout" not in result
    assert image_repo.matches == []


@pytest.mark.asyncio
async def test_a_read_only_grant_cannot_save_workouts(image_repo, monkeypatch) -> None:
    monkeypatch.setitem(
        api_index.app.dependency_overrides,
        api_index.require_user_context,
        lambda: UserContext(
            user_id=USER,
            scopes=["profile:read", "plans:read"],
            client_id="read-only-client",
            grant_id="test",
        ),
    )

    response = await save(
        {
            "image_url": None,
            "source_app": None,
            "activities": [image_row(sport="Run", duration_seconds=1800)],
        }
    )

    assert response.status_code == 403
    assert "metrics:write" in response.json()["detail"]
    assert 'error="insufficient_scope"' in response.headers["www-authenticate"]
    assert image_repo.range_requests == []
    assert image_repo.created == []


@pytest.mark.asyncio
async def test_a_build_error_fails_the_call_before_any_row_is_written(
    image_repo, monkeypatch
) -> None:
    calls = 0

    def fail_on_second_row(*_args: object) -> None:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise ValueError("unexpected load input")

    monkeypatch.setattr(api_index, "recompute_activity_load", fail_on_second_row)

    with pytest.raises(ValueError, match="unexpected load input"):
        await save(
            {
                "image_url": None,
                "source_app": None,
                "activities": [
                    image_row(sport="Run", duration_seconds=1800),
                    image_row(sport="Swim", duration_seconds=1800),
                ],
            }
        )

    assert image_repo.created == []


@pytest.mark.asyncio
async def test_a_load_refresh_fault_still_reports_the_saved_rows(image_repo) -> None:
    image_repo.refresh_error = RuntimeError("repository unavailable")

    response = await save(
        {
            "image_url": None,
            "source_app": None,
            "activities": [image_row(sport="Run", duration_seconds=1800, avg_hr_bpm=150)],
        }
    )

    assert response.status_code == 200, response.text
    assert (response.json()["saved_count"], response.json()["load_rebuild"]) == (1, "pending")
