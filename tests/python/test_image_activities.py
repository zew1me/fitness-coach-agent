"""Rows read from an athlete's image are validated, deduplicated and stamped as image data."""

from datetime import date

import pytest
from pydantic import ValidationError

from backend.models.training import Activity
from backend.services.image_activities import (
    ImageActivityRow,
    SaveActivitiesFromImageRequest,
    build_image_activity,
    plan_image_rows,
    resolve_image_sport,
    verified_image_object_key,
)

TODAY = date(2026, 12, 13)
USER = "athlete-1"


def row(**fields: object) -> ImageActivityRow:
    values: dict[str, object] = {"activity_date": "2026-12-08", "sport": "Ride"}
    values.update(fields)
    return ImageActivityRow.model_validate(values)


def synced(activity_id: str, **fields: object) -> Activity:
    values: dict[str, object] = {
        "id": activity_id,
        "user_id": USER,
        "sport": "cycling",
        "activity_date": date(2026, 12, 8),
        "source": "intervals_sync",
    }
    values.update(fields)
    return Activity.model_validate(values)


def test_saves_rows_with_no_existing_activity_on_that_day() -> None:
    decisions = plan_image_rows(
        [row(duration_seconds=3600)],
        [synced("other-day", activity_date=date(2026, 12, 7), duration_seconds=3600)],
        today=TODAY,
    )

    assert [d.status for d in decisions] == ["save"]


def test_moving_versus_elapsed_time_still_matches_the_synced_ride() -> None:
    existing = synced("ride", duration_seconds=4260, distance_meters=23_846)

    [decision] = plan_image_rows(
        [row(duration_seconds=5100, distance_meters=23_800)], [existing], today=TODAY
    )

    assert decision.status == "duplicate"
    assert decision.existing is existing


def test_same_day_session_without_comparable_metrics_is_treated_as_a_duplicate() -> None:
    [decision] = plan_image_rows(
        [row(sport="Strength Training", duration_seconds=2700)],
        [synced("gym", sport="strength")],
        today=TODAY,
    )

    assert decision.status == "duplicate"


def test_clearly_different_same_day_session_is_saved() -> None:
    [decision] = plan_image_rows(
        [row(duration_seconds=1800)], [synced("long", duration_seconds=7200)], today=TODAY
    )

    assert decision.status == "save"


def test_other_sport_on_the_same_day_is_not_a_duplicate() -> None:
    [decision] = plan_image_rows(
        [row(sport="Run", duration_seconds=1800)],
        [synced("ride", duration_seconds=1800)],
        today=TODAY,
    )

    assert decision.status == "save"


def test_stored_sport_spelling_is_compared_as_its_bucket() -> None:
    [decision] = plan_image_rows(
        [row(sport="Cycling", duration_seconds=1800)],
        [synced("legacy", sport="Ride", duration_seconds=1800)],
        today=TODAY,
    )

    assert decision.status == "duplicate"


def test_generic_label_cannot_rule_out_a_match() -> None:
    [decision] = plan_image_rows(
        [row(sport="Workout", duration_seconds=1800)],
        [synced("ride", duration_seconds=1800)],
        today=TODAY,
    )

    assert decision.status == "duplicate"


def test_each_existing_activity_absorbs_at_most_one_row() -> None:
    existing = synced("commute", duration_seconds=1500)

    decisions = plan_image_rows(
        [row(duration_seconds=1500), row(duration_seconds=1500)], [existing], today=TODAY
    )

    assert [d.status for d in decisions] == ["duplicate", "save"]


def test_rows_pick_the_closest_existing_activity() -> None:
    short = synced("short", duration_seconds=1800)
    longer = synced("longer", duration_seconds=2400)

    decisions = plan_image_rows(
        [row(duration_seconds=2400), row(duration_seconds=1800)], [short, longer], today=TODAY
    )

    assert [d.existing for d in decisions] == [longer, short]


def test_a_row_gives_up_its_closest_match_to_a_row_with_no_other_candidate() -> None:
    shorter = synced("shorter", duration_seconds=1800)
    longer = synced("longer", duration_seconds=2400)

    # 2200 s is closer to the longer ride, but 3000 s can only be the longer ride.
    decisions = plan_image_rows(
        [row(duration_seconds=2200), row(duration_seconds=3000)], [shorter, longer], today=TODAY
    )

    assert [d.existing for d in decisions] == [shorter, longer]


def test_retrying_a_confirmed_row_finds_its_earlier_save() -> None:
    confirmed = row(duration_seconds=1800, confirmed_distinct=True)
    earlier = build_image_activity(
        confirmed, user_id=USER, source_app=None, image_object_key=None
    ).model_copy(update={"id": "confirmed-save"})
    device = synced("ride", duration_seconds=1800)

    retry = plan_image_rows([confirmed], [device, earlier], today=TODAY)
    another = plan_image_rows(
        [row(duration_seconds=1700, confirmed_distinct=True)], [device, earlier], today=TODAY
    )
    unconfirmed_copy = build_image_activity(
        row(duration_seconds=1800), user_id=USER, source_app=None, image_object_key=None
    ).model_copy(update={"id": "unconfirmed"})
    not_a_replay = plan_image_rows([confirmed], [unconfirmed_copy], today=TODAY)

    assert [(d.status, d.existing) for d in retry] == [("duplicate", earlier)]
    assert [d.status for d in another] == ["save"]
    assert [d.status for d in not_a_replay] == ["save"]
    changed_key = plan_image_rows(
        [confirmed], [earlier], today=TODAY, image_object_key="users/athlete-1/other.png"
    )
    assert [d.status for d in changed_key] == ["needs_confirmation"]


def test_exact_replay_is_reserved_before_heuristic_match_on_partial_save_retry() -> None:
    image_key = "users/athlete-1/chat-attachment/2026/12/13/log.png"
    device = synced("existing-long", duration_seconds=3000)
    first_row = row(duration_seconds=1800)
    confirmed_second = row(duration_seconds=2400, confirmed_distinct=True)
    saved_confirmed = build_image_activity(
        confirmed_second, user_id=USER, source_app=None, image_object_key=image_key
    ).model_copy(update={"id": "saved-confirmed"})

    decisions = plan_image_rows(
        [first_row, confirmed_second],
        [device, saved_confirmed],
        today=TODAY,
        image_object_key=image_key,
    )

    assert [(d.status, d.existing) for d in decisions] == [
        ("save", None),
        ("duplicate", saved_confirmed),
    ]

    # The same priority protects unconfirmed rows when an earlier row failed and a later
    # row in the same batch already saved.
    unconfirmed_second = row(duration_seconds=2400)
    saved_unconfirmed = build_image_activity(
        unconfirmed_second, user_id=USER, source_app=None, image_object_key=image_key
    ).model_copy(update={"id": "saved-unconfirmed"})

    unconfirmed_retry = plan_image_rows(
        [first_row, unconfirmed_second],
        [device, saved_unconfirmed],
        today=TODAY,
        image_object_key=image_key,
    )

    assert [(d.status, d.existing) for d in unconfirmed_retry] == [
        ("save", None),
        ("duplicate", saved_unconfirmed),
    ]


def test_exact_replay_keeps_one_to_one_matching_for_separate_identical_workouts() -> None:
    image_key = "users/athlete-1/chat-attachment/2026/12/13/log.png"
    confirmed = row(duration_seconds=2400, confirmed_distinct=True)
    saved_one = build_image_activity(
        confirmed, user_id=USER, source_app=None, image_object_key=image_key
    ).model_copy(update={"id": "saved-1"})
    saved_two = build_image_activity(
        confirmed, user_id=USER, source_app=None, image_object_key=image_key
    ).model_copy(update={"id": "saved-2"})
    device = synced("device-ride", duration_seconds=2400)

    one_saved = plan_image_rows(
        [confirmed, confirmed], [device, saved_one], today=TODAY, image_object_key=image_key
    )
    both_saved = plan_image_rows(
        [confirmed, confirmed],
        [device, saved_one, saved_two],
        today=TODAY,
        image_object_key=image_key,
    )

    assert [(d.status, d.existing) for d in one_saved] == [
        ("duplicate", saved_one),
        ("save", None),
    ]
    assert [d.status for d in both_saved] == ["duplicate", "duplicate"]
    assert {d.existing.id for d in both_saved if d.existing is not None} == {
        "saved-1",
        "saved-2",
    }

    unconfirmed = row(duration_seconds=1500)
    saved_commute = build_image_activity(
        unconfirmed, user_id=USER, source_app=None, image_object_key=image_key
    ).model_copy(update={"id": "saved-commute"})
    synced_commute = synced("synced-commute", duration_seconds=1500)

    one_unconfirmed_saved = plan_image_rows(
        [unconfirmed, unconfirmed], [saved_commute], today=TODAY, image_object_key=image_key
    )
    exact_plus_synced = plan_image_rows(
        [unconfirmed, unconfirmed],
        [synced_commute, saved_commute],
        today=TODAY,
        image_object_key=image_key,
    )

    assert [(d.status, d.existing) for d in one_unconfirmed_saved] == [
        ("duplicate", saved_commute),
        ("save", None),
    ]
    assert [(d.status, d.existing) for d in exact_plus_synced] == [
        ("duplicate", saved_commute),
        ("duplicate", synced_commute),
    ]


def test_rows_in_one_call_are_never_compared_with_each_other() -> None:
    decisions = plan_image_rows(
        [row(duration_seconds=1500), row(duration_seconds=1500)], [], today=TODAY
    )

    assert [d.status for d in decisions] == ["save", "save"]


def test_superseded_activity_is_not_a_duplicate_candidate() -> None:
    [decision] = plan_image_rows(
        [row(duration_seconds=1800)],
        [synced("old", duration_seconds=1800, presentation_state="superseded")],
        today=TODAY,
    )

    assert decision.status == "save"


def test_athlete_confirmation_overrides_only_the_duplicate_check() -> None:
    existing = [synced("ride", duration_seconds=1800)]

    confirmed = plan_image_rows(
        [row(duration_seconds=1800, confirmed_distinct=True)], existing, today=TODAY
    )
    invalid = plan_image_rows([row(confirmed_distinct=True)], existing, today=TODAY)

    assert [d.status for d in confirmed] == ["save"]
    assert [d.status for d in invalid] == ["invalid"]


@pytest.mark.parametrize(
    ("fields", "reason"),
    [
        ({"activity_date": "2026-12-15", "duration_seconds": 600}, "in the future"),
        ({"avg_hr_bpm": 140}, "no duration or distance"),
    ],
)
def test_unusable_rows_are_reported_not_saved(fields: dict[str, object], reason: str) -> None:
    [decision] = plan_image_rows([row(**fields)], [], today=TODAY)

    assert decision.status == "invalid"
    assert decision.reason is not None and reason in decision.reason


def test_a_row_dated_tomorrow_in_utc_is_accepted_for_athletes_ahead_of_utc() -> None:
    [decision] = plan_image_rows(
        [row(activity_date="2026-12-14", duration_seconds=600)], [], today=TODAY
    )

    assert decision.status == "save"


def test_built_activity_records_image_provenance() -> None:
    activity = build_image_activity(
        row(
            sport="E-Bike Ride",
            title="Morning commute",
            duration_seconds=1500,
            distance_meters=9_000,
            avg_hr_bpm=120,
        ),
        user_id=USER,
        source_app="Garmin Connect",
        image_object_key="users/athlete-1/chat-attachment/2026/12/13/log.png",
    )

    assert activity.source == "screenshot_extract"
    assert activity.sport == "cycling"
    assert activity.source_file_key == "users/athlete-1/chat-attachment/2026/12/13/log.png"
    raw = activity.raw_extraction or {}
    assert raw["entered_from"] == "image"
    assert raw["source_app"] == "Garmin Connect"
    assert raw["declared_sport"] == "E-Bike Ride"
    assert raw["sport_source"] == "declared_type"
    assert raw["image_row"]["title"] == "Morning commute"
    assert "tss_source" not in raw
    summary = activity.activity_summary
    assert summary["data_quality"]["source"] == "screenshot_extract"
    assert summary["data_quality"]["estimated_from_text"] is False
    assert summary["session"]["declared_sport"] == "E-Bike Ride"
    assert summary["session"]["duration_moving_s"] == 1500


def test_unrecognised_sport_is_general_with_low_confidence() -> None:
    activity = build_image_activity(
        row(sport="Mystery Session", duration_seconds=600, tss=20),
        user_id=USER,
        source_app=None,
        image_object_key=None,
    )

    assert resolve_image_sport("Mystery Session").confidence == "low"
    assert activity.sport == "general"
    assert activity.source_file_key is None
    raw = activity.raw_extraction or {}
    assert raw["sport_confidence"] == "low"
    assert raw["tss_source"] == "image"
    assert "image_object_key" not in raw
    assert activity.tss == 20


@pytest.mark.parametrize(
    ("key", "expected"),
    [
        ("users/athlete-1/chat-attachment/log.png", "users/athlete-1/chat-attachment/log.png"),
        ("users/athlete-1/körper/2026/12/13/log.png", "users/athlete-1/körper/2026/12/13/log.png"),
        ("users/athlete-2/chat-attachment/log.png", None),
        ("users/athlete-1/../athlete-2/chat-attachment/log.png", None),
        ("users/athlete-1//log.png", None),
        ("users/athlete-1/chat-attachment/log.png?sig=1", None),
        ("users/athlete-1/chat-attachment/log.png\ninjected", None),
        ("https://example.com/log.png", None),
        (None, None),
    ],
)
def test_only_the_athletes_own_upload_is_kept_as_the_image_reference(
    key: str | None, expected: str | None
) -> None:
    assert verified_image_object_key(USER, key) == expected


def test_request_rejects_rows_spanning_more_than_one_screenshot_window() -> None:
    with pytest.raises(ValidationError, match="separate calls"):
        SaveActivitiesFromImageRequest.model_validate(
            {
                "activities": [
                    {"activity_date": "2026-01-01", "sport": "run", "duration_seconds": 60},
                    {"activity_date": "2026-12-01", "sport": "run", "duration_seconds": 60},
                ]
            }
        )


def test_request_rejects_unknown_row_fields() -> None:
    with pytest.raises(ValidationError):
        SaveActivitiesFromImageRequest.model_validate(
            {"activities": [{"activity_date": "2026-12-01", "sport": "run", "rpe": 5}]}
        )


def test_canonical_replays_still_match_one_to_one() -> None:
    key = "users/athlete-1/image.png"
    saved = build_image_activity(
        row(sport="Run", duration_seconds=1800), user_id=USER, source_app=None, image_object_key=key
    ).model_copy(update={"id": "saved"})

    decisions = plan_image_rows(
        [row(sport="run", duration_seconds=1800), row(sport="running", duration_seconds=1800)],
        [saved],
        today=TODAY,
        image_object_key=key,
    )

    assert [d.status for d in decisions] == ["duplicate", "save"]


@pytest.mark.parametrize(
    ("saved_sport", "retry_sport"),
    [("Soccer", "Tennis"), ("Mystery session", "Other session")],
)
def test_same_image_does_not_hide_rows_with_different_evidence(
    saved_sport: str, retry_sport: str
) -> None:
    key = "users/athlete-1/image.png"
    saved = build_image_activity(
        row(sport=saved_sport, duration_seconds=1800),
        user_id=USER,
        source_app=None,
        image_object_key=key,
    ).model_copy(update={"id": "saved"})

    [decision] = plan_image_rows(
        [row(sport=retry_sport, duration_seconds=1800)],
        [saved],
        today=TODAY,
        image_object_key=key,
    )

    assert decision.status == "save"


@pytest.mark.parametrize("change", [{"title": "Evening run"}, {"avg_hr_bpm": 150}])
def test_same_key_reread_holds_a_changed_transcription_until_clarified(change) -> None:
    key = "users/athlete-1/image.png"
    original = row(sport="Run", title="Morning run", duration_seconds=1800)
    saved = build_image_activity(
        original, user_id=USER, source_app=None, image_object_key=key
    ).model_copy(update={"id": "saved"})
    retry = original.model_copy(update={"sport": "running", **change})

    [held] = plan_image_rows([retry], [saved], today=TODAY, image_object_key=key)
    assert held.status == "needs_confirmation"
    assert held.existing is saved
    assert held.confirmation_token is not None

    confirmed = retry.model_copy(
        update={"confirmed_distinct": True, "key_change_confirmation": held.confirmation_token}
    )
    [allowed] = plan_image_rows([confirmed], [saved], today=TODAY, image_object_key=key)
    assert allowed.status == "save"

    # If both rows occur in the original batch, the exact row claims the saved activity
    # before the other workout is considered.
    decisions = plan_image_rows([retry, original], [saved], today=TODAY, image_object_key=key)
    assert [d.status for d in decisions] == ["save", "duplicate"]


def test_retry_of_only_failed_row_does_not_match_different_row_from_same_image() -> None:
    key = "users/athlete-1/image.png"
    failed = row(duration_seconds=1800)
    saved = build_image_activity(
        row(duration_seconds=2400, confirmed_distinct=True),
        user_id=USER,
        source_app=None,
        image_object_key=key,
    ).model_copy(update={"id": "saved"})
    device = synced("device", duration_seconds=3000)

    [decision] = plan_image_rows([failed], [saved, device], today=TODAY, image_object_key=key)
    assert decision.status == "save"
    [other_image] = plan_image_rows(
        [failed], [saved], today=TODAY, image_object_key="users/athlete-1/other.png"
    )
    assert other_image.status == "duplicate"
    [device_match] = plan_image_rows(
        [failed],
        [saved, synced("similar", duration_seconds=2000)],
        today=TODAY,
        image_object_key=key,
    )
    assert device_match.existing is not None
    assert device_match.existing.id == "similar"


def test_corrected_keyless_replay_is_held_even_if_sibling_claims_activity() -> None:
    original = row(sport="Run", duration_seconds=1800)
    corrected_date = date(2026, 12, 7)
    saved = build_image_activity(
        original, user_id=USER, source_app=None, image_object_key=None
    ).model_copy(update={"id": "saved", "activity_date": corrected_date})
    sibling = original.model_copy(update={"activity_date": corrected_date})

    decisions = plan_image_rows(
        [original, sibling], [saved], today=TODAY, image_object_key="users/athlete-1/image.png"
    )

    assert [d.status for d in decisions] == ["needs_confirmation", "duplicate"]
    assert all(d.existing is saved for d in decisions)


def test_a_possible_replay_does_not_take_a_siblings_only_same_day_match() -> None:
    key = "users/athlete-1/image.png"
    original = row(sport="Run", title="Morning", duration_seconds=1800)
    saved = build_image_activity(
        original, user_id=USER, source_app=None, image_object_key=key
    ).model_copy(update={"id": "saved"})
    device = synced("device", sport="running", duration_seconds=1790)
    reread = original.model_copy(update={"title": "Evening"})
    other_run = row(sport="Run", duration_seconds=1750)

    decisions = plan_image_rows(
        [reread, other_run], [saved, device], today=TODAY, image_object_key=key
    )

    # The recording is the sibling's only match; the reread is held on the earlier save.
    assert [d.status for d in decisions] == ["needs_confirmation", "duplicate"]
    assert decisions[0].existing is saved
    assert decisions[1].existing is device

    # With a second same-day recording, both rows report duplicates before any hold.
    second_device = synced("device-2", sport="running", duration_seconds=1760)
    both = plan_image_rows(
        [reread, other_run], [saved, device, second_device], today=TODAY, image_object_key=key
    )
    assert [d.status for d in both] == ["duplicate", "duplicate"]
    assert {d.existing.id for d in both if d.existing} == {"device", "device-2"}
