import asyncio
import logging
import os
from datetime import UTC, date, datetime
from unittest.mock import AsyncMock

import httpx
import pytest

from backend.engine.tss import compute_tss
from backend.models.athlete import AthleteProfile, SportThreshold
from backend.models.training import Activity
from backend.services.activity_text import (
    ActivityCorrection,
    ActivityTextExtraction,
    ActivityTextExtractionUnavailable,
    AdditionalImportantData,
    ExtractedFoodItem,
    NutritionEstimate,
    apply_activity_correction,
    build_activity_from_text,
    extract_activity_text,
    merge_activity_text_update,
)
from backend.services.recalibration import evaluate_recalibration

ISSUE_209_TEXT = (
    "Volunteer Park crit, Sat 13 Jun 2026 — 45 min race start at ~12:56-13:00. "
    "Report: in race ~19 minutes then blew up; avg HR 183 bpm, max 193 bpm; "
    "avg power 198 W, NP 243 W; CHO used ~103 g; short high-power surges up to "
    "~450 W for 8-15s; felt competitive for first 19 minutes. Requesting debrief "
    "and next steps."
)

_OPENAI_CONFIGURED = bool(os.environ.get("OPENAI_API_KEY"))


@pytest.mark.parametrize(
    ("declared_sport", "expected_status"),
    [
        ("Inline Skating", "insufficient_evidence"),
        ("Cross-country Skiing", "insufficient_evidence"),
        ("Trail Running", "recalibrated"),
    ],
)
async def test_chat_sport_keeps_source_discipline_for_running_recalibration(
    declared_sport: str, expected_status: str
) -> None:
    day = date(2026, 7, 4)
    profile = AthleteProfile(user_id="athlete-1")
    threshold = SportThreshold(
        user_id=profile.user_id, sport="running", lt2_pace_sec_per_km=300, source="estimated"
    )

    async def extractor(_text: str) -> ActivityTextExtraction:
        return ActivityTextExtraction(
            sport=declared_sport, activity_date=day.isoformat(), moving_duration_seconds=1500
        )

    text = f"That session was {declared_sport}."
    # Text creation has no distance today. Exercise the real edit path on a legacy
    # upload with distance rather than inventing a distance on a text-created row.
    existing = Activity(
        user_id=profile.user_id,
        sport="running",
        activity_date=day,
        distance_meters=10_000,
        duration_seconds=1500,
        source="gpx_upload",
    )
    updated = await merge_activity_text_update(
        existing, text, profile=profile, thresholds=[threshold], extractor=extractor
    )
    assert updated.activity.sport == "running"
    result = evaluate_recalibration(
        "running", [updated.activity], threshold, profile.user_id, today=day
    )
    assert result.status == expected_status

    created = await build_activity_from_text(
        text, user_id=profile.user_id, profile=profile, thresholds=[threshold], extractor=extractor
    )
    assert created.activity is not None
    assert created.activity.sport == "running"
    assert created.raw_extraction["declared_sport"] == declared_sport
    assert created.raw_extraction["openai_extraction"]["sport"] == declared_sport


@pytest.mark.asyncio
async def test_build_activity_from_text_extracts_rich_summary_and_estimates() -> None:
    profile = AthleteProfile(
        user_id="athlete-1",
        max_hr_bpm=195,
        resting_hr_bpm=52,
    )
    thresholds = [
        SportThreshold(
            user_id="athlete-1",
            sport="cycling",
            lt1_power_watts=180,
            lt2_power_watts=250,
            lt1_hr_bpm=145,
            lt2_hr_bpm=174,
        )
    ]

    async def fake_extractor(_text: str) -> ActivityTextExtraction:
        return ActivityTextExtraction(
            activity_date="2026-06-13",
            activity_date_confidence=0.9,
            additional_important_data=[
                AdditionalImportantData(
                    key="race_context",
                    value="blew up after about 19 minutes but felt competitive before that",
                    confidence=0.86,
                )
            ],
            athlete_notes="felt competitive for first 19 minutes",
            athlete_notes_confidence=0.88,
            avg_hr_bpm=183,
            avg_hr_bpm_confidence=0.95,
            avg_power_watts=198,
            avg_power_watts_confidence=0.95,
            best_power_watts=450,
            best_power_watts_confidence=0.55,
            best_power_window_seconds=15,
            best_power_window_seconds_confidence=0.6,
            elapsed_duration_seconds=45 * 60,
            elapsed_duration_seconds_confidence=0.82,
            food_items=[
                ExtractedFoodItem(
                    brand_hint=None,
                    confidence=0.65,
                    name="energy gel",
                    quantity=2,
                    serving_hint="2 generic gels",
                    timing_hint="during race",
                )
            ],
            max_hr_bpm=193,
            max_hr_bpm_confidence=0.95,
            moving_duration_seconds=19 * 60,
            moving_duration_seconds_confidence=0.86,
            normalized_power_watts=243,
            normalized_power_watts_confidence=0.95,
            nutrition_estimates=[
                NutritionEstimate(
                    calories_kcal=200,
                    calories_kcal_confidence=0.55,
                    carbs_g=50,
                    carbs_g_confidence=0.55,
                    item_name="2 generic energy gels",
                    source_title="Typical sports gel nutrition",
                    source_url="https://example.com/sports-gel-nutrition",
                )
            ],
            sport="cycling",
            sport_confidence=0.86,
            sub_sport="criterium",
            sub_sport_confidence=0.84,
        )

    result = await build_activity_from_text(
        ISSUE_209_TEXT,
        user_id="athlete-1",
        profile=profile,
        thresholds=thresholds,
        extractor=fake_extractor,
    )

    assert result.missing == []
    assert result.activity is not None
    activity = result.activity
    assert activity.sport == "cycling"
    assert activity.activity_date == date(2026, 6, 13)
    assert activity.duration_seconds == 19 * 60
    assert activity.avg_hr_bpm == 183
    assert activity.max_hr_bpm == 193
    assert activity.avg_power_watts == 198
    assert activity.normalized_power_watts == 243
    assert activity.source == "text_extract"
    assert activity.summary_schema_version == 1
    assert activity.intensity_factor == 0.97
    assert activity.tss == 29.9

    summary = activity.activity_summary
    assert summary["session"]["sub_sport"] == "criterium"
    assert summary["session"]["duration_elapsed_s"] == 45 * 60
    assert summary["estimates"]["estimated_sport"] == "cycling"
    assert summary["estimates"]["estimated_sport_confidence"] >= 0.8
    assert summary["estimates"]["estimated_duration_moving_s"] == 19 * 60
    assert summary["estimates"]["estimated_duration_moving_s_confidence"] >= 0.8
    assert summary["thresholds_used"]["ftp_w"] == 250
    assert summary["power"]["bests_w"]["15s"] == 450
    assert summary["load"]["primary_load"] == 29.9
    assert summary["load"]["tss_power"] == 29.9
    assert summary["load"]["work_kj"] == 225.7
    assert summary["fueling"]["carbs_g"] == 50
    assert summary["fueling"]["carbs_g_confidence"] == 0.55
    assert summary["fueling"]["calories_kcal"] == 200
    assert summary["fueling"]["calories_kcal_confidence"] == 0.55
    assert "gels_count" not in summary["fueling"]
    assert summary["food_items"][0]["name"] == "energy gel"
    assert summary["food_items"][0]["confidence"] == 0.65
    assert summary["additional_important_data"][0]["key"] == "race_context"
    assert summary["subjective"]["athlete_notes"].startswith("felt competitive")
    assert summary["data_quality"] == {
        "source": "text_extract",
        "has_power": True,
        "has_hr": True,
        "has_gps": False,
        "has_rr_intervals": False,
        "estimated_from_text": True,
    }
    assert activity.raw_extraction is not None
    assert activity.raw_extraction["input_text"] == ISSUE_209_TEXT
    assert activity.raw_extraction["openai_extraction"]["sport"] == "cycling"


@pytest.mark.asyncio
async def test_build_activity_from_text_keeps_zero_confidence_in_weighted_average() -> None:
    async def fake_extractor(_text: str) -> ActivityTextExtraction:
        return ActivityTextExtraction(
            activity_date="2026-06-13",
            moving_duration_seconds=3600,
            nutrition_estimates=[
                NutritionEstimate(
                    item_name="known item",
                    carbs_g=50,
                    carbs_g_confidence=1.0,
                ),
                NutritionEstimate(
                    item_name="unknown item",
                    carbs_g=50,
                    carbs_g_confidence=0.0,
                ),
            ],
            sport="cycling",
        )

    result = await build_activity_from_text(
        "Rode today and ate two things.",
        user_id="athlete-1",
        profile=AthleteProfile(user_id="athlete-1"),
        thresholds=[],
        extractor=fake_extractor,
    )

    assert result.activity is not None
    assert result.activity.activity_summary["fueling"]["carbs_g_confidence"] == 0.5


@pytest.mark.asyncio
async def test_build_activity_from_text_requires_openai_extraction() -> None:
    async def failing_extractor(_text: str) -> ActivityTextExtraction:
        raise ActivityTextExtractionUnavailable("OpenAI activity text extraction unavailable.")

    with pytest.raises(ActivityTextExtractionUnavailable):
        await build_activity_from_text(
            "Ran yesterday and felt okay.",
            user_id="athlete-1",
            profile=AthleteProfile(user_id="athlete-1"),
            thresholds=[],
            extractor=failing_extractor,
        )


@pytest.mark.asyncio
async def test_merge_activity_text_update_preserves_original_source_and_adds_estimates() -> None:
    existing = Activity(
        id="activity-1",
        user_id="athlete-1",
        sport="cycling",
        activity_date=date(2026, 6, 13),
        source="fit_upload",
        activity_summary={
            "schema": "activity_summary_v1",
            "session": {"sport": "cycling"},
            "fueling": {},
            "subjective": {},
            "data_quality": {"source": "fit_upload"},
        },
        raw_extraction={"filename": "race.fit"},
    )

    async def fake_extractor(_text: str) -> ActivityTextExtraction:
        return ActivityTextExtraction(
            activity_date=None,
            activity_date_confidence=None,
            additional_important_data=[
                AdditionalImportantData(key="overreach", value="overdid it", confidence=0.9)
            ],
            food_items=[
                ExtractedFoodItem(
                    brand_hint=None,
                    confidence=0.6,
                    name="energy gel",
                    quantity=2,
                    serving_hint="2 generic gels",
                    timing_hint=None,
                )
            ],
            gut_comfort_1_10=8,
            gut_comfort_1_10_confidence=0.8,
            nutrition_estimates=[
                NutritionEstimate(
                    calories_kcal=200,
                    calories_kcal_confidence=0.5,
                    carbs_g=50,
                    carbs_g_confidence=0.5,
                    item_name="2 generic energy gels",
                    source_title=None,
                    source_url=None,
                )
            ],
            overdid_it_flag=True,
            overdid_it_flag_confidence=0.9,
            rpe=9,
            rpe_confidence=0.8,
        )

    result = await merge_activity_text_update(
        existing,
        "Add that I took 2 gels, gut felt 8/10, RPE 9, and I overdid it.",
        profile=AthleteProfile(user_id="athlete-1"),
        thresholds=[],
        extractor=fake_extractor,
    )
    updated = result.activity

    assert updated.id == "activity-1"
    assert updated.source == "fit_upload"
    assert updated.rpe == 9
    assert updated.fueling_notes == "estimated 50 g carbs, 200 kcal"
    assert updated.activity_summary["fueling"]["carbs_g"] == 50
    assert updated.activity_summary["fueling"]["calories_kcal"] == 200
    assert "gels_count" not in updated.activity_summary["fueling"]
    assert updated.activity_summary["food_items"][0]["name"] == "energy gel"
    assert updated.activity_summary["fueling"]["gut_comfort_1_10"] == 8
    assert updated.activity_summary["subjective"]["rpe_1_10"] == 9
    assert updated.activity_summary["subjective"]["overdid_it_flag"] is True
    assert updated.activity_summary["data_quality"]["source"] == "fit_upload"
    assert updated.raw_extraction is not None
    assert updated.raw_extraction["text_updates"][-1]["source"] == "text_extract"


@pytest.mark.asyncio
async def test_build_activity_from_text_returns_needs_clarification_when_missing_fields() -> None:
    async def incomplete_extractor(_text: str) -> ActivityTextExtraction:
        return ActivityTextExtraction(
            sport=None,
            activity_date=None,
        )

    result = await build_activity_from_text(
        "Felt great today.",
        user_id="athlete-1",
        profile=AthleteProfile(user_id="athlete-1"),
        thresholds=[],
        extractor=incomplete_extractor,
    )

    assert result.activity is None
    assert "sport" in result.missing
    assert "activity_date" in result.missing


@pytest.mark.asyncio
async def test_build_activity_from_text_clarifies_malformed_activity_date() -> None:
    async def bad_date_extractor(_text: str) -> ActivityTextExtraction:
        return ActivityTextExtraction(
            sport="running",
            sport_confidence=0.9,
            activity_date="last Saturday",
            activity_date_confidence=0.5,
            moving_duration_seconds=3600,
        )

    result = await build_activity_from_text(
        "Ran last Saturday.",
        user_id="athlete-1",
        profile=AthleteProfile(user_id="athlete-1"),
        thresholds=[],
        extractor=bad_date_extractor,
    )

    assert result.activity is None
    assert "activity_date" in result.missing


@pytest.mark.asyncio
async def test_merge_activity_text_update_extends_populated_food_items() -> None:
    existing = Activity(
        id="activity-2",
        user_id="athlete-1",
        sport="running",
        activity_date=date(2026, 6, 20),
        source="fit_upload",
        activity_summary={
            "schema": "activity_summary_v1",
            "session": {},
            "fueling": {"carbs_g": 30.0, "calories_kcal": 120.0},
            "subjective": {},
            "estimates": {},
            "data_quality": {"source": "fit_upload"},
            "food_items": [{"name": "banana", "confidence": 0.9}],
            "additional_important_data": [{"key": "mood", "value": "good", "confidence": 0.8}],
        },
    )

    async def fake_extractor(_text: str) -> ActivityTextExtraction:
        return ActivityTextExtraction(
            food_items=[ExtractedFoodItem(name="energy bar", quantity=1, confidence=0.85)],
            additional_important_data=[
                AdditionalImportantData(key="terrain", value="hilly", confidence=0.75)
            ],
            nutrition_estimates=[
                NutritionEstimate(
                    item_name="energy bar",
                    carbs_g=40.0,
                    carbs_g_confidence=0.7,
                    calories_kcal=180.0,
                    calories_kcal_confidence=0.7,
                )
            ],
        )

    result = await merge_activity_text_update(
        existing,
        "Also had an energy bar.",
        profile=AthleteProfile(user_id="athlete-1"),
        thresholds=[],
        extractor=fake_extractor,
    )
    updated = result.activity

    food_names = [item["name"] for item in updated.activity_summary["food_items"]]
    assert "banana" in food_names, "existing food_items must be preserved"
    assert "energy bar" in food_names, "new food_items must be appended"

    extra_keys = [item["key"] for item in updated.activity_summary["additional_important_data"]]
    assert "mood" in extra_keys, "existing additional_important_data must be preserved"
    assert "terrain" in extra_keys, "new additional_important_data must be appended"

    assert updated.activity_summary["fueling"]["carbs_g"] == 70.0, "carbs must accumulate"
    assert updated.activity_summary["fueling"]["calories_kcal"] == 300.0, "calories must accumulate"


@pytest.mark.asyncio
async def test_merge_activity_text_update_applies_metric_corrections() -> None:
    existing = Activity(
        id="activity-3",
        user_id="athlete-1",
        sport="cycling",
        activity_date=date(2026, 6, 20),
        duration_seconds=1800,
        avg_hr_bpm=140,
        source="fit_upload",
        activity_summary={
            "schema": "activity_summary_v1",
            "session": {"duration_moving_s": 1800},
            "heart_rate": {"avg_bpm": 140},
            "power": {},
            "fueling": {},
            "subjective": {},
            "estimates": {},
            "data_quality": {"source": "fit_upload", "has_hr": True, "has_power": False},
            "food_items": [{"name": "banana", "confidence": 0.9}],
        },
    )

    async def fake_extractor(_text: str) -> ActivityTextExtraction:
        return ActivityTextExtraction(
            moving_duration_seconds=2400,
            moving_duration_seconds_confidence=0.9,
            avg_hr_bpm=150,
            avg_hr_bpm_confidence=0.8,
            max_hr_bpm=175,
            max_hr_bpm_confidence=0.8,
            avg_power_watts=220,
            avg_power_watts_confidence=0.75,
            normalized_power_watts=235,
            normalized_power_watts_confidence=0.75,
        )

    result = await merge_activity_text_update(
        existing,
        "Correction: moving time was 40 minutes, avg HR 150, max HR 175, avg power 220, NP 235.",
        profile=AthleteProfile(user_id="athlete-1"),
        thresholds=[],
        extractor=fake_extractor,
    )
    updated = result.activity

    assert updated.duration_seconds == 2400
    assert updated.avg_hr_bpm == 150
    assert updated.max_hr_bpm == 175
    assert updated.avg_power_watts == 220
    assert updated.normalized_power_watts == 235
    assert updated.activity_summary["session"]["duration_moving_s"] == 2400
    assert updated.activity_summary["heart_rate"]["avg_bpm"] == 150
    assert updated.activity_summary["power"]["normalized_w"] == 235
    assert updated.activity_summary["food_items"][0]["name"] == "banana"


@pytest.mark.asyncio
async def test_extract_activity_text_retries_429_then_succeeds(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from backend.services import activity_text

    monkeypatch.setattr(activity_text.settings, "openai_api_key", "test-key")
    statuses = iter([429, 200])
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        status = next(statuses)
        if status == 429:
            return httpx.Response(status, headers={"Retry-After": "30"}, request=request)
        return httpx.Response(
            status,
            json={"output_text": '{"sport":"running"}'},
            request=request,
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(activity_text.httpx, "AsyncClient", lambda **_kwargs: client)
    sleep = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", sleep)

    with caplog.at_level(logging.WARNING, logger=activity_text.logger.name):
        result = await extract_activity_text("Easy run")

    assert result.sport == "running"
    assert attempts == 2
    # Retry-After: 30 is capped — a serverless request must not be held that long.
    sleep.assert_awaited_once_with(8.0)
    assert "status=429 attempt=1" in caplog.text
    assert "status=200 retries=1" in caplog.text


@pytest.mark.asyncio
async def test_extract_activity_text_retries_connection_error_then_succeeds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A dropped connection is as transient as a 503 and fails fast, so it retries."""
    from backend.services import activity_text

    monkeypatch.setattr(activity_text.settings, "openai_api_key", "test-key")
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise httpx.ConnectError("connection reset", request=request)
        return httpx.Response(
            200,
            json={"output_text": '{"sport":"running"}'},
            request=request,
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(activity_text.httpx, "AsyncClient", lambda **_kwargs: client)
    sleep = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", sleep)

    result = await extract_activity_text("Easy run")

    assert result.sport == "running"
    assert attempts == 2
    sleep.assert_awaited_once_with(0.5)


@pytest.mark.asyncio
async def test_extract_activity_text_does_not_retry_timeouts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A timeout already consumed the full request budget; retrying would multiply it."""
    from backend.services import activity_text

    monkeypatch.setattr(activity_text.settings, "openai_api_key", "test-key")
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        raise httpx.ReadTimeout("timed out", request=request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(activity_text.httpx, "AsyncClient", lambda **_kwargs: client)
    sleep = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", sleep)

    with pytest.raises(ActivityTextExtractionUnavailable):
        await extract_activity_text("Easy run")

    assert attempts == 1
    sleep.assert_not_awaited()


@pytest.mark.asyncio
async def test_extract_activity_text_exhausts_bounded_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from backend.services import activity_text

    monkeypatch.setattr(activity_text.settings, "openai_api_key", "test-key")
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(503, request=request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(activity_text.httpx, "AsyncClient", lambda **_kwargs: client)
    sleep = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", sleep)

    with pytest.raises(ActivityTextExtractionUnavailable):
        await extract_activity_text("Easy run")

    assert attempts == 3
    assert sleep.await_count == 2


@pytest.mark.oai
@pytest.mark.skipif(
    not _OPENAI_CONFIGURED,
    reason="OPENAI_API_KEY is required for live OpenAI extraction.",
)
@pytest.mark.asyncio
async def test_extract_activity_text_live_openai_returns_food_and_confidence() -> None:
    extraction = await extract_activity_text(
        "I rode a hard 52 minute lunch crit today. I ate one Maurten Gel 100 "
        "and drank half a bottle of Skratch."
    )

    assert extraction.sport in {"cycling", "ride"}
    assert extraction.sport_confidence is not None
    assert extraction.sport_confidence >= 0.5
    assert extraction.food_items
    assert any("gel" in item.name.lower() for item in extraction.food_items)
    assert extraction.nutrition_estimates
    assert sum(item.carbs_g or 0 for item in extraction.nutrition_estimates) > 0


@pytest.mark.asyncio
async def test_merge_sets_elapsed_fields_when_both_durations_extracted() -> None:
    """When both moving and elapsed are in the extraction, both must appear in summary/estimates."""
    existing = Activity(
        id="activity-elapsed",
        user_id="athlete-1",
        sport="cycling",
        activity_date=date(2026, 6, 20),
        duration_seconds=1800,
        source="fit_upload",
        activity_summary={
            "schema": "activity_summary_v1",
            "session": {},
            "heart_rate": {},
            "power": {},
            "fueling": {},
            "subjective": {},
            "estimates": {},
            "data_quality": {"source": "fit_upload"},
            "food_items": [],
            "additional_important_data": [],
        },
    )

    async def fake_extractor(_text: str) -> ActivityTextExtraction:
        return ActivityTextExtraction(
            moving_duration_seconds=1200,
            moving_duration_seconds_confidence=0.9,
            elapsed_duration_seconds=1500,
            elapsed_duration_seconds_confidence=0.8,
        )

    result = await merge_activity_text_update(
        existing,
        "Moving 20 min, elapsed 25 min.",
        profile=AthleteProfile(user_id="athlete-1"),
        thresholds=[],
        extractor=fake_extractor,
    )
    updated = result.activity

    s = updated.activity_summary
    assert updated.duration_seconds == 1200, "preferred duration must be moving"
    assert s["session"]["duration_moving_s"] == 1200
    assert s["session"]["duration_elapsed_s"] == 1500
    assert s["estimates"]["estimated_duration_elapsed_s"] == 1500
    assert s["estimates"]["estimated_duration_elapsed_s_confidence"] == 0.8


@pytest.mark.asyncio
async def test_merge_nutrition_confidence_reflects_merged_totals() -> None:
    """Merged confidence must weight existing + new estimates, not just the new extraction."""
    existing = Activity(
        id="activity-nutrition",
        user_id="athlete-1",
        sport="cycling",
        activity_date=date(2026, 6, 20),
        duration_seconds=3600,
        source="text_extract",
        activity_summary={
            "schema": "activity_summary_v1",
            "session": {},
            "heart_rate": {},
            "power": {},
            "fueling": {
                "carbs_g": 40.0,
                "carbs_g_confidence": 0.9,
                "calories_kcal": 160.0,
                "calories_kcal_confidence": 0.9,
                "nutrition_estimates": [
                    {
                        "item_name": "gel 1",
                        "carbs_g": 40.0,
                        "carbs_g_confidence": 0.9,
                        "calories_kcal": 160.0,
                        "calories_kcal_confidence": 0.9,
                    }
                ],
            },
            "subjective": {},
            "estimates": {},
            "data_quality": {"source": "text_extract"},
            "food_items": [],
            "additional_important_data": [],
        },
    )

    async def fake_extractor(_text: str) -> ActivityTextExtraction:
        return ActivityTextExtraction(
            nutrition_estimates=[
                NutritionEstimate(
                    item_name="gel 2",
                    carbs_g=20.0,
                    carbs_g_confidence=0.5,
                    calories_kcal=80.0,
                    calories_kcal_confidence=0.5,
                )
            ]
        )

    result = await merge_activity_text_update(
        existing,
        "Also had a second gel.",
        profile=AthleteProfile(user_id="athlete-1"),
        thresholds=[],
        extractor=fake_extractor,
    )
    updated = result.activity

    fueling = updated.activity_summary["fueling"]
    assert fueling["carbs_g"] == 60.0
    assert fueling["calories_kcal"] == 240.0
    # confidence must weight 40g@0.9 + 20g@0.5, not just 20g@0.5
    expected_carbs_conf = round((40.0 * 0.9 + 20.0 * 0.5) / 60.0, 2)
    assert fueling["carbs_g_confidence"] == expected_carbs_conf
    expected_cal_conf = round((160.0 * 0.9 + 80.0 * 0.5) / 240.0, 2)
    assert fueling["calories_kcal_confidence"] == expected_cal_conf


@pytest.mark.asyncio
async def test_merge_activity_text_update_recomputes_session_rpe_load() -> None:
    existing = Activity(
        id="activity-rpe",
        user_id="athlete-1",
        sport="cycling",
        activity_date=date(2026, 7, 5),
        duration_seconds=5347,
        rpe=4,
        source="fit_upload",
        activity_summary={
            "load": {"session_rpe_load": 356.5},
            "subjective": {"rpe_1_10": 4},
        },
    )

    async def fake_extractor(_text: str) -> ActivityTextExtraction:
        return ActivityTextExtraction(rpe=2, rpe_confidence=0.99)

    result = await merge_activity_text_update(
        existing,
        "Correction: RPE was 2, not 4.",
        profile=AthleteProfile(user_id="athlete-1"),
        thresholds=[],
        extractor=fake_extractor,
    )

    assert result.activity.rpe == 2
    assert result.activity.activity_summary["subjective"]["rpe_1_10"] == 2
    assert result.activity.activity_summary["load"]["session_rpe_load"] == 178.2


@pytest.mark.asyncio
async def test_merge_duration_update_recomputes_existing_hr_tss() -> None:
    profile = AthleteProfile(
        user_id="athlete-1",
        resting_hr_bpm=50,
        max_hr_bpm=190,
        biological_sex="not_specified",
    )
    existing = Activity(
        id="activity-hr-tss",
        user_id="athlete-1",
        sport="running",
        activity_date=date(2026, 7, 5),
        duration_seconds=3600,
        avg_hr_bpm=150,
        tss=999,
        source="fit_upload",
        activity_summary={
            "load": {
                "primary_load": 999,
                "method": "tss_hr",
                "tss_hr": 999,
                "inputs": {"duration_seconds": 3600, "avg_hr_bpm": 150},
            }
        },
    )

    async def fake_extractor(_text: str) -> ActivityTextExtraction:
        return ActivityTextExtraction(
            moving_duration_seconds=7200,
            moving_duration_seconds_confidence=0.99,
        )

    result = await merge_activity_text_update(
        existing,
        "Correction: duration was two hours.",
        profile=profile,
        thresholds=[],
        extractor=fake_extractor,
    )
    expected_tss = round(
        compute_tss(
            7200,
            sport="running",
            avg_hr=150,
            resting_hr=50,
            max_hr=190,
            biological_sex="not_specified",
        ),
        1,
    )

    assert result.activity.tss == expected_tss
    assert result.activity.tss != 999
    assert result.activity.activity_summary["load"]["tss_hr"] == expected_tss
    assert "inputs" not in result.activity.activity_summary["load"]


@pytest.mark.asyncio
async def test_merge_confident_date_update_without_started_at_is_unbounded() -> None:
    existing = Activity(
        id="activity-text-date",
        user_id="athlete-1",
        sport="running",
        activity_date=date(2026, 7, 6),
        started_at=None,
        source="text_extract",
    )

    async def fake_extractor(_text: str) -> ActivityTextExtraction:
        return ActivityTextExtraction(
            activity_date="2026-07-05",
            activity_date_confidence=0.99,
        )

    result = await merge_activity_text_update(
        existing,
        "That run was July 5.",
        profile=AthleteProfile(user_id="athlete-1"),
        thresholds=[],
        extractor=fake_extractor,
    )

    assert result.activity.activity_date == date(2026, 7, 5)
    assert result.activity.activity_summary["session"]["date_start"] == "2026-07-05"
    assert result.activity.raw_extraction is not None
    assert result.activity.raw_extraction["activity_date_source"] == "athlete_correction"
    assert result.activity.raw_extraction["prior_activity_date"] == "2026-07-06"
    assert result.rejected_updates == []


@pytest.mark.asyncio
async def test_merge_refuses_authoritative_fit_date_but_applies_other_updates() -> None:
    existing = Activity(
        id="activity-authoritative-date",
        user_id="athlete-1",
        sport="cycling",
        activity_date=date(2026, 7, 5),
        duration_seconds=3600,
        rpe=4,
        source="fit_upload",
        raw_extraction={"activity_date_source": "fit_local_timestamp"},
    )

    async def fake_extractor(_text: str) -> ActivityTextExtraction:
        return ActivityTextExtraction(
            activity_date="2026-07-06",
            activity_date_confidence=0.99,
            rpe=2,
            rpe_confidence=0.99,
        )

    result = await merge_activity_text_update(
        existing,
        "Move it to July 6 and set RPE to 2.",
        profile=AthleteProfile(user_id="athlete-1"),
        thresholds=[],
        extractor=fake_extractor,
    )

    assert result.activity.activity_date == date(2026, 7, 5)
    assert result.activity.rpe == 2
    assert result.rejected_updates == [
        {
            "field": "activity_date",
            "value": "2026-07-06",
            "reason": "refused_authoritative",
        }
    ]


@pytest.mark.asyncio
async def test_merge_rejects_malformed_high_confidence_date() -> None:
    existing = Activity(
        id="activity-invalid-date",
        user_id="athlete-1",
        sport="running",
        activity_date=date(2026, 2, 28),
        source="text_extract",
    )

    async def fake_extractor(_text: str) -> ActivityTextExtraction:
        return ActivityTextExtraction(
            activity_date="2026-02-30",
            activity_date_confidence=0.99,
        )

    result = await merge_activity_text_update(
        existing,
        "Move this run to February 30.",
        profile=AthleteProfile(user_id="athlete-1"),
        thresholds=[],
        extractor=fake_extractor,
    )

    assert result.activity.activity_date == date(2026, 2, 28)
    assert result.rejected_updates == [
        {
            "field": "activity_date",
            "value": "2026-02-30",
            "reason": "refused_invalid",
        }
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("new_date", "expected_date", "expected_reason"),
    [
        ("2026-07-05", date(2026, 7, 5), None),
        ("2026-07-07", date(2026, 7, 6), "refused_implausible"),
        ("2026-07-09", date(2026, 7, 6), "refused_implausible"),
    ],
)
async def test_merge_legacy_fit_date_update_must_be_physically_plausible(
    new_date: str,
    expected_date: date,
    expected_reason: str | None,
) -> None:
    existing = Activity(
        id="activity-legacy-fit",
        user_id="athlete-1",
        sport="cycling",
        activity_date=date(2026, 7, 6),
        started_at=datetime(2026, 7, 6, 3, 31, 48, tzinfo=UTC),
        source="fit_upload",
        raw_extraction={"filename": "ride.fit"},
    )

    async def fake_extractor(_text: str) -> ActivityTextExtraction:
        return ActivityTextExtraction(
            activity_date=new_date,
            activity_date_confidence=0.99,
        )

    result = await merge_activity_text_update(
        existing,
        f"Move it to {new_date}.",
        profile=AthleteProfile(user_id="athlete-1"),
        thresholds=[],
        extractor=fake_extractor,
    )

    assert result.activity.activity_date == expected_date
    if expected_reason is None:
        assert result.rejected_updates == []
    else:
        assert result.rejected_updates[0]["reason"] == expected_reason


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("started_at", "new_date", "expected_reason"),
    [
        (datetime(2026, 7, 6, 0, tzinfo=UTC), "2026-07-05", None),
        (datetime(2026, 7, 6, 0, tzinfo=UTC), "2026-07-06", None),
        (datetime(2026, 7, 6, 0, tzinfo=UTC), "2026-07-04", "refused_implausible"),
        (datetime(2026, 7, 6, 0, tzinfo=UTC), "2026-07-07", "refused_implausible"),
        (datetime(2026, 7, 6, 12, tzinfo=UTC), "2026-07-06", None),
        (datetime(2026, 7, 6, 12, tzinfo=UTC), "2026-07-07", None),
        (datetime(2026, 7, 6, 12, tzinfo=UTC), "2026-07-05", "refused_implausible"),
        (datetime(2026, 7, 6, 12, tzinfo=UTC), "2026-07-08", "refused_implausible"),
    ],
)
async def test_merge_date_update_enforces_utc_minus_12_to_plus_14_skew_limits(
    started_at: datetime,
    new_date: str,
    expected_reason: str | None,
) -> None:
    existing = Activity(
        id="activity-timezone-limit",
        user_id="athlete-1",
        sport="running",
        activity_date=started_at.date(),
        started_at=started_at,
        source="fit_upload",
    )

    async def fake_extractor(_text: str) -> ActivityTextExtraction:
        return ActivityTextExtraction(
            activity_date=new_date,
            activity_date_confidence=0.99,
        )

    result = await merge_activity_text_update(
        existing,
        f"Move it to {new_date}.",
        profile=AthleteProfile(user_id="athlete-1"),
        thresholds=[],
        extractor=fake_extractor,
    )

    if expected_reason is None:
        assert result.activity.activity_date == date.fromisoformat(new_date)
        assert result.rejected_updates == []
    else:
        assert result.activity.activity_date == started_at.date()
        assert result.rejected_updates[0]["reason"] == expected_reason


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("activity_date", "confidence"),
    [("2026-07-05", 0.89), (None, None)],
)
async def test_merge_ignores_low_confidence_or_absent_activity_date(
    activity_date: str | None,
    confidence: float | None,
) -> None:
    existing = Activity(
        id="activity-ignored-date",
        user_id="athlete-1",
        sport="running",
        activity_date=date(2026, 7, 6),
        source="text_extract",
    )

    async def fake_extractor(_text: str) -> ActivityTextExtraction:
        return ActivityTextExtraction(
            activity_date=activity_date,
            activity_date_confidence=confidence,
        )

    result = await merge_activity_text_update(
        existing,
        "Maybe this was July 5.",
        profile=AthleteProfile(user_id="athlete-1"),
        thresholds=[],
        extractor=fake_extractor,
    )

    assert result.activity.activity_date == date(2026, 7, 6)
    assert result.rejected_updates == []


@pytest.mark.asyncio
async def test_merge_sport_update_refreshes_summary_and_thresholds() -> None:
    existing = Activity(
        id="activity-sport",
        user_id="athlete-1",
        sport="cycling",
        activity_date=date(2026, 7, 5),
        duration_seconds=3600,
        normalized_power_watts=240,
        tss=92.2,
        intensity_factor=0.96,
        source="text_extract",
        activity_summary={
            "session": {"sport": "cycling"},
            "thresholds_used": {"ftp_w": 250},
            "load": {"primary_load": 92.2, "tss_power": 92.2},
            "power": {"intensity_factor": 0.96},
        },
    )
    thresholds = [
        SportThreshold(
            user_id="athlete-1",
            sport="running",
            lt2_power_watts=300,
        )
    ]

    async def fake_extractor(_text: str) -> ActivityTextExtraction:
        return ActivityTextExtraction(sport="running", sport_confidence=0.99)

    result = await merge_activity_text_update(
        existing,
        "Correction: this was a run.",
        profile=AthleteProfile(user_id="athlete-1"),
        thresholds=thresholds,
        extractor=fake_extractor,
    )

    assert result.activity.sport == "running"
    assert result.activity.activity_summary["session"]["sport"] == "running"
    assert result.activity.activity_summary["thresholds_used"]["ftp_w"] == 300
    assert result.activity.intensity_factor == 0.8


@pytest.mark.asyncio
@pytest.mark.parametrize("tss", [None, 42.0])
async def test_fit_notes_edit_preserves_load_and_provenance(tss: float | None) -> None:
    load = (
        {"unscored_reason": "max_hr_measured_after_activity"}
        if tss is None
        else {
            "primary_load": tss,
            "method": "tss_hr",
            "inputs": {"duration_seconds": 3600, "avg_hr_bpm": 150},
        }
    )
    existing = Activity(
        id="fit-notes",
        user_id="athlete-1",
        sport="hiking",
        activity_date=date(2026, 7, 5),
        duration_seconds=3600,
        avg_hr_bpm=150,
        tss=tss,
        source="fit_upload",
        raw_extraction={"fit_session_count": 1, "avg_hr_source": "fit_1hz_records"},
        activity_summary={"load": load},
    )

    async def extractor(_text: str) -> ActivityTextExtraction:
        return ActivityTextExtraction(athlete_notes="felt good", rpe=4)

    result = await merge_activity_text_update(
        existing,
        "felt good",
        profile=AthleteProfile(
            user_id="athlete-1",
            resting_hr_bpm=50,
            max_hr_bpm=190,
            max_hr_measured_at=date(2026, 8, 1),
        ),
        thresholds=[],
        extractor=extractor,
    )
    assert result.activity.tss == tss
    assert result.activity.activity_summary["load"] == {**load, "session_rpe_load": 240.0}


@pytest.mark.asyncio
async def test_fit_duration_edit_respects_max_hr_measured_after_activity() -> None:
    existing = Activity(
        id="fit-duration-future-max-hr",
        user_id="athlete-1",
        sport="hiking",
        activity_date=date(2026, 7, 5),
        duration_seconds=3600,
        avg_hr_bpm=150,
        tss=None,
        source="fit_upload",
        raw_extraction={"fit_session_count": 1, "avg_hr_source": "fit_1hz_records"},
        activity_summary={"load": {"unscored_reason": "max_hr_measured_after_activity"}},
    )

    async def extractor(_text: str) -> ActivityTextExtraction:
        return ActivityTextExtraction(
            moving_duration_seconds=5400,
            moving_duration_seconds_confidence=0.99,
        )

    result = await merge_activity_text_update(
        existing,
        "Duration was 90 minutes.",
        profile=AthleteProfile(
            user_id="athlete-1",
            resting_hr_bpm=50,
            max_hr_bpm=190,
            max_hr_measured_at=date(2026, 8, 1),
        ),
        thresholds=[],
        extractor=extractor,
    )

    assert result.activity.duration_seconds == 5400
    assert result.activity.tss is None
    assert "tss_hr" not in result.activity.activity_summary["load"]
    assert (
        result.activity.activity_summary["load"]["unscored_reason"]
        == "max_hr_measured_after_activity"
    )
    assert "hr_max_bpm" not in result.activity.activity_summary["thresholds_used"]


@pytest.mark.asyncio
async def test_fit_same_bucket_discipline_correction_clears_stale_pace_tss() -> None:
    existing = Activity(
        id="fit-run-to-skate",
        user_id="athlete-1",
        sport="running",
        activity_date=date(2026, 7, 5),
        duration_seconds=3600,
        avg_pace_sec_per_km=300,
        avg_hr_bpm=150,
        tss=100.0,
        source="fit_upload",
        raw_extraction={"fit_session_count": 1, "declared_sport": "running"},
        activity_summary={
            "load": {
                "primary_load": 100.0,
                "method": "tss_pace",
                "tss_pace": 100.0,
                "inputs": {"duration_seconds": 3600, "avg_pace_sec_per_km": 300},
            }
        },
    )

    async def extractor(_text: str) -> ActivityTextExtraction:
        return ActivityTextExtraction(sport="inline_skating", sport_confidence=0.95)

    result = await merge_activity_text_update(
        existing,
        "That was actually inline skating, not running.",
        profile=AthleteProfile(user_id="athlete-1", resting_hr_bpm=50, max_hr_bpm=190),
        thresholds=[],
        extractor=extractor,
    )

    assert result.activity.sport == "running"
    assert "tss_pace" not in result.activity.activity_summary["load"]
    assert "inputs" not in result.activity.activity_summary["load"]
    assert result.activity.activity_summary["load"]["tss_hr"] == result.activity.tss


@pytest.mark.asyncio
async def test_fit_avg_power_edit_refreshes_work_kj_without_replacing_tss() -> None:
    existing = Activity(
        id="fit-work-kj",
        user_id="athlete-1",
        sport="cycling",
        activity_date=date(2026, 7, 5),
        duration_seconds=3600,
        avg_power_watts=180,
        normalized_power_watts=200,
        tss=64.0,
        source="fit_upload",
        raw_extraction={"fit_session_count": 1},
        activity_summary={
            "load": {"primary_load": 64.0, "method": "tss_power", "work_kj": 648.0},
            "power": {"avg_w": 180, "normalized_w": 200, "work_kj": 648.0},
        },
    )

    async def extractor(_text: str) -> ActivityTextExtraction:
        return ActivityTextExtraction(avg_power_watts=200, avg_power_watts_confidence=0.95)

    result = await merge_activity_text_update(
        existing,
        "Average power was 200 W.",
        profile=AthleteProfile(user_id="athlete-1"),
        thresholds=[],
        extractor=extractor,
    )

    assert result.activity.tss == 64.0
    assert result.activity.activity_summary["load"]["work_kj"] == 720.0
    assert result.activity.activity_summary["power"]["work_kj"] == 720.0


@pytest.mark.asyncio
async def test_build_activity_from_text_excludes_future_max_hr_from_thresholds_used() -> None:
    profile = AthleteProfile(
        user_id="athlete-1",
        resting_hr_bpm=50,
        max_hr_bpm=190,
        max_hr_measured_at=date(2026, 8, 1),
    )

    async def extractor(_text: str) -> ActivityTextExtraction:
        return ActivityTextExtraction(
            sport="running",
            sport_confidence=0.95,
            activity_date="2026-07-05",
            activity_date_confidence=0.95,
            moving_duration_seconds=3600,
            moving_duration_seconds_confidence=0.95,
            avg_hr_bpm=150,
            avg_hr_bpm_confidence=0.95,
        )

    result = await build_activity_from_text(
        "Ran 1 hour on July 5 at 150 bpm.",
        user_id="athlete-1",
        profile=profile,
        thresholds=[],
        extractor=extractor,
    )

    assert result.activity is not None
    assert result.activity.tss is None
    assert "tss_hr" not in result.activity.activity_summary["load"]
    assert "hr_max_bpm" not in result.activity.activity_summary["thresholds_used"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("declared_sport", "text_sport"),
    [(None, "cycling"), ("road_cycling", "bike")],
)
async def test_fit_notes_edit_naming_same_discipline_preserves_power_load(
    declared_sport: str | None, text_sport: str
) -> None:
    raw: dict[str, object] = {"fit_session_count": 1}
    if declared_sport is not None:
        raw["declared_sport"] = declared_sport
    inputs = {"duration_seconds": 3600, "normalized_power_watts": 200}
    existing = Activity(
        id="fit-same-discipline",
        user_id="athlete-1",
        sport="cycling",
        activity_date=date(2026, 7, 5),
        duration_seconds=3600,
        normalized_power_watts=200,
        avg_hr_bpm=150,
        tss=64.0,
        intensity_factor=0.8,
        source="fit_upload",
        raw_extraction=raw,
        activity_summary={
            "load": {
                "primary_load": 64.0,
                "method": "tss_power",
                "tss_power": 64.0,
                "inputs": inputs,
            }
        },
    )

    async def extractor(_text: str) -> ActivityTextExtraction:
        return ActivityTextExtraction(
            sport=text_sport,
            sport_confidence=0.95,
            athlete_notes="felt good",
            athlete_notes_confidence=0.95,
        )

    result = await merge_activity_text_update(
        existing,
        f"{text_sport}, felt good",
        profile=AthleteProfile(user_id="athlete-1", resting_hr_bpm=50, max_hr_bpm=190),
        thresholds=[],
        extractor=extractor,
    )

    assert result.activity.tss == 64.0
    assert result.activity.activity_summary["load"]["method"] == "tss_power"
    assert result.activity.activity_summary["load"]["inputs"] == inputs
    assert "tss_hr" not in result.activity.activity_summary["load"]


@pytest.mark.asyncio
async def test_fit_duration_edit_recomputes_running_pace_tss_instead_of_hr() -> None:
    existing = Activity(
        id="fit-run-duration",
        user_id="athlete-1",
        sport="running",
        activity_date=date(2026, 7, 5),
        duration_seconds=3600,
        distance_meters=12000,
        avg_pace_sec_per_km=300,
        normalized_power_watts=260,
        avg_hr_bpm=150,
        tss=100.0,
        source="fit_upload",
        raw_extraction={"fit_session_count": 1, "declared_sport": "running"},
        activity_summary={
            "load": {
                "primary_load": 100.0,
                "method": "tss_pace",
                "tss_pace": 100.0,
                "inputs": {"duration_seconds": 3600, "avg_pace_sec_per_km": 300},
            }
        },
    )

    async def extractor(_text: str) -> ActivityTextExtraction:
        return ActivityTextExtraction(
            moving_duration_seconds=5400,
            moving_duration_seconds_confidence=0.99,
        )

    result = await merge_activity_text_update(
        existing,
        "Duration was 90 minutes.",
        profile=AthleteProfile(user_id="athlete-1", resting_hr_bpm=50, max_hr_bpm=190),
        thresholds=[
            SportThreshold(
                user_id="athlete-1",
                sport="running",
                effective_from=date(2026, 7, 1),
                lt2_power_watts=300,
                lt2_pace_sec_per_km=300,
            )
        ],
        extractor=extractor,
    )

    assert result.activity.duration_seconds == 5400
    assert result.activity.avg_pace_sec_per_km == 450
    assert result.activity.tss == 66.7
    assert result.activity.activity_summary["load"]["primary_load"] == 66.7
    assert result.activity.activity_summary["load"]["tss_pace"] == 66.7
    assert "tss_hr" not in result.activity.activity_summary["load"]
    assert "tss_power" not in result.activity.activity_summary["load"]


@pytest.mark.asyncio
async def test_fit_duration_edit_ignores_future_effective_pace_threshold() -> None:
    existing = Activity(
        id="fit-run-future-threshold",
        user_id="athlete-1",
        sport="running",
        activity_date=date(2026, 7, 5),
        duration_seconds=3600,
        distance_meters=12000,
        avg_pace_sec_per_km=300,
        avg_hr_bpm=None,
        tss=None,
        source="fit_upload",
        raw_extraction={"fit_session_count": 1, "declared_sport": "running"},
        activity_summary={"load": {"unscored_reason": "missing_running_threshold_pace"}},
    )

    async def extractor(_text: str) -> ActivityTextExtraction:
        return ActivityTextExtraction(
            moving_duration_seconds=5400,
            moving_duration_seconds_confidence=0.99,
        )

    result = await merge_activity_text_update(
        existing,
        "Duration was 90 minutes.",
        profile=AthleteProfile(user_id="athlete-1", resting_hr_bpm=50, max_hr_bpm=190),
        thresholds=[
            SportThreshold(
                user_id="athlete-1",
                sport="running",
                effective_from=date(2026, 8, 1),
                lt2_pace_sec_per_km=300,
            )
        ],
        extractor=extractor,
    )

    assert result.activity.duration_seconds == 5400
    assert result.activity.tss is None
    assert "tss_pace" not in result.activity.activity_summary["load"]
    assert (
        result.activity.activity_summary["load"]["unscored_reason"]
        == "missing_running_threshold_pace"
    )
    assert result.activity.activity_summary["thresholds_used"] == {}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("activity_fields", "profile_fields", "expected_reason"),
    [
        pytest.param(
            {"sport": "hiking", "avg_hr_bpm": 195},
            {"resting_hr_bpm": 50, "max_hr_bpm": 190, "max_hr_measured_at": date(2026, 7, 1)},
            "activity_hr_outside_profile_bounds",
            id="hr-above-max",
        ),
        pytest.param(
            {"sport": "hiking", "avg_hr_bpm": 45},
            {"resting_hr_bpm": 50, "max_hr_bpm": 190, "max_hr_measured_at": date(2026, 7, 1)},
            "activity_hr_outside_profile_bounds",
            id="hr-at-or-below-resting",
        ),
        pytest.param(
            {"sport": "hiking", "avg_hr_bpm": 150},
            {"resting_hr_bpm": 195, "max_hr_bpm": 190},
            "missing_or_invalid_profile_hr_bounds",
            id="invalid-profile-hr-bounds",
        ),
        pytest.param(
            {
                "sport": "cycling",
                "normalized_power_watts": 200,
                "avg_hr_bpm": None,
            },
            {"resting_hr_bpm": 50, "max_hr_bpm": 190},
            "missing_cycling_ftp",
            id="missing-cycling-ftp",
        ),
        pytest.param(
            {
                "sport": "running",
                "distance_meters": 12000,
                "avg_pace_sec_per_km": 300,
                "avg_hr_bpm": None,
                "raw_extraction": {"fit_session_count": 1, "declared_sport": "running"},
            },
            {"resting_hr_bpm": 50, "max_hr_bpm": 190},
            "missing_running_threshold_pace",
            id="missing-running-threshold-pace",
        ),
        pytest.param(
            {
                "sport": "hiking",
                "avg_hr_bpm": 150,
                "raw_extraction": {"fit_session_count": 2},
            },
            {"resting_hr_bpm": 50, "max_hr_bpm": 190},
            "unsupported_fit_session_count",
            id="multisport-fit",
        ),
    ],
)
async def test_fit_duration_edit_enforces_fit_eligibility_and_records_unscored_reason(
    activity_fields: dict[str, object],
    profile_fields: dict[str, object],
    expected_reason: str,
) -> None:
    existing = Activity.model_validate(
        {
            "id": "fit-eligibility",
            "user_id": "athlete-1",
            "activity_date": date(2026, 7, 5),
            "duration_seconds": 3600,
            "tss": None,
            "source": "fit_upload",
            "raw_extraction": {"fit_session_count": 1, "avg_hr_source": "fit_1hz_records"},
            "activity_summary": {"load": {"unscored_reason": expected_reason}},
            **activity_fields,
        }
    )

    async def extractor(_text: str) -> ActivityTextExtraction:
        return ActivityTextExtraction(
            moving_duration_seconds=5400,
            moving_duration_seconds_confidence=0.99,
        )

    result = await merge_activity_text_update(
        existing,
        "Duration was 90 minutes.",
        profile=AthleteProfile.model_validate({"user_id": "athlete-1", **profile_fields}),
        thresholds=[],
        extractor=extractor,
    )

    assert result.activity.duration_seconds == 5400
    assert result.activity.tss is None
    assert "tss_hr" not in result.activity.activity_summary["load"]
    assert result.activity.activity_summary["load"]["unscored_reason"] == expected_reason
    assert result.activity.activity_summary["thresholds_used"] == {}


async def test_fit_duration_edit_refreshes_pace_from_distance() -> None:
    existing = Activity(
        user_id="athlete-1",
        sport="running",
        activity_date=date(2026, 7, 5),
        duration_seconds=3600,
        distance_meters=12000,
        avg_pace_sec_per_km=300,
        tss=100,
        source="fit_upload",
        raw_extraction={"fit_session_count": 1, "declared_sport": "running"},
        activity_summary={"pace": {"avg_sec_per_km": 300}},
    )

    async def extractor(_text: str) -> ActivityTextExtraction:
        return ActivityTextExtraction(moving_duration_seconds=5400)

    result = await merge_activity_text_update(
        existing,
        "90 minutes",
        profile=AthleteProfile(user_id="athlete-1"),
        thresholds=[
            SportThreshold(
                user_id="athlete-1",
                sport="running",
                lt2_pace_sec_per_km=300,
                effective_from=date(2026, 7, 1),
            )
        ],
        extractor=extractor,
    )
    assert result.activity.avg_pace_sec_per_km == 450
    assert result.activity.activity_summary["pace"]["avg_sec_per_km"] == 450
    assert result.activity.tss == 66.7


async def test_fit_edit_restoring_running_and_duration_refreshes_derived_pace() -> None:
    existing = Activity(
        user_id="athlete-1",
        sport="running",
        activity_date=date(2026, 7, 5),
        duration_seconds=3600,
        distance_meters=12000,
        avg_pace_sec_per_km=300,
        tss=None,
        source="fit_upload",
        raw_extraction={
            "fit_session_count": 1,
            "declared_sport": "running",
            "text_declared_sport": "inline_skating",
        },
        activity_summary={"pace": {"avg_sec_per_km": 300}},
    )

    async def extractor(_text: str) -> ActivityTextExtraction:
        return ActivityTextExtraction(
            sport="running",
            sport_confidence=0.95,
            moving_duration_seconds=5400,
            moving_duration_seconds_confidence=0.99,
        )

    result = await merge_activity_text_update(
        existing,
        "Actually a 90 minute run.",
        profile=AthleteProfile(user_id="athlete-1"),
        thresholds=[
            SportThreshold(
                user_id="athlete-1",
                sport="running",
                lt2_pace_sec_per_km=300,
                effective_from=date(2026, 7, 1),
            )
        ],
        extractor=extractor,
    )
    assert result.activity.duration_seconds == 5400
    assert result.activity.avg_pace_sec_per_km == 450
    assert result.activity.activity_summary["pace"]["avg_sec_per_km"] == 450
    assert result.activity.tss == 66.7
    assert result.activity.activity_summary["load"]["tss_pace"] == 66.7


async def test_fit_two_step_skating_duration_edit_then_restore_running_recomputes_pace() -> None:
    existing = Activity(
        user_id="athlete-1",
        sport="running",
        activity_date=date(2026, 7, 5),
        duration_seconds=3600,
        distance_meters=12000,
        avg_pace_sec_per_km=300,
        source="fit_upload",
        raw_extraction={
            "fit_session_count": 1,
            "declared_sport": "running",
            "text_declared_sport": "inline_skating",
        },
        activity_summary={"pace": {"avg_sec_per_km": 300}},
    )
    thresholds = [
        SportThreshold(
            user_id="athlete-1",
            sport="running",
            lt2_pace_sec_per_km=300,
            effective_from=date(2026, 7, 1),
        )
    ]

    async def duration_only(_text: str) -> ActivityTextExtraction:
        return ActivityTextExtraction(moving_duration_seconds=5400)

    first = await merge_activity_text_update(
        existing,
        "90 minutes",
        profile=AthleteProfile(user_id="athlete-1"),
        thresholds=thresholds,
        extractor=duration_only,
    )
    assert first.activity.avg_pace_sec_per_km is None
    assert "avg_sec_per_km" not in first.activity.activity_summary["pace"]

    restored, changed = apply_activity_correction(
        first.activity, ActivityCorrection(sport="running")
    )
    assert changed == ["sport"]
    assert restored.avg_pace_sec_per_km == 450
    assert restored.activity_summary["pace"]["avg_sec_per_km"] == 450


@pytest.mark.parametrize(
    ("distance_meters", "new_duration"),
    [
        pytest.param(None, 5400, id="missing-distance"),
        pytest.param(12000, 10, id="out-of-bounds-pace"),
    ],
)
async def test_fit_duration_edit_invalidates_stale_pace_when_uncomputable(
    distance_meters: float | None, new_duration: int
) -> None:
    existing = Activity(
        user_id="athlete-1",
        sport="running",
        activity_date=date(2026, 7, 5),
        duration_seconds=3600,
        distance_meters=distance_meters,
        avg_pace_sec_per_km=300,
        source="fit_upload",
        raw_extraction={"fit_session_count": 1, "declared_sport": "running"},
        activity_summary={"pace": {"avg_sec_per_km": 300}},
    )

    async def extractor(_text: str) -> ActivityTextExtraction:
        return ActivityTextExtraction(moving_duration_seconds=new_duration)

    result = await merge_activity_text_update(
        existing,
        "Duration changed.",
        profile=AthleteProfile(user_id="athlete-1"),
        thresholds=[
            SportThreshold(
                user_id="athlete-1",
                sport="running",
                lt2_pace_sec_per_km=300,
                effective_from=date(2026, 7, 1),
            )
        ],
        extractor=extractor,
    )
    assert result.activity.avg_pace_sec_per_km is None
    assert "avg_sec_per_km" not in result.activity.activity_summary["pace"]
    assert result.activity.tss is None
    assert (
        result.activity.activity_summary["load"]["unscored_reason"] == "missing_usable_sensor_data"
    )
