from collections.abc import Iterable
from datetime import UTC, date, datetime, timedelta, timezone, tzinfo
from pathlib import Path

import pytest

from backend.engine.gpx_parser import (
    MAX_SERIALIZED_FIT_SETS,
    FitLap,
    FitSet,
    ParsedActivity,
    ParsedCourse,
    parse_fit,
    parse_tcx,
    planned_fit_sport_candidate,
)
from backend.models.training import PlanWorkout


class _FakeField:
    def __init__(self, name: str, value: object, raw_value: object = None) -> None:
        self.name = name
        self.value = value
        self.raw_value = raw_value


class _FakeMessage:
    def __init__(self, fields: list[_FakeField]) -> None:
        self.fields = fields


class _FakeFitFile:
    def __init__(self, messages_by_type: dict[str, list[_FakeMessage]]) -> None:
        self._messages_by_type = messages_by_type

    def get_messages(self, name: str) -> list[_FakeMessage]:
        return self._messages_by_type.get(name, [])


def _fit_message(**fields: object) -> _FakeMessage:
    """Build any FIT message — session, course, lap, record, or file_id."""
    return _FakeMessage([_FakeField(name, value) for name, value in fields.items()])


@pytest.fixture(autouse=True)
def _patch_fitparse(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[_FakeMessage]]:
    messages_by_type: dict[str, list[_FakeMessage]] = {}

    import fitparse

    monkeypatch.setattr(
        fitparse,
        "FitFile",
        lambda _path: _FakeFitFile(messages_by_type),
    )
    return messages_by_type


@pytest.mark.parametrize(
    ("declared", "sport", "source", "confidence"),
    [
        ("Soccer", "general", "declared_type", "high"),
        ("Biking", "cycling", "declared_type", "high"),
        ("Other", "other", "unknown", "low"),
        (None, "general", "unknown", "low"),
    ],
)
def test_parse_tcx_preserves_declared_discipline_and_sport_provenance(
    tmp_path: Path, declared: str | None, sport: str, source: str, confidence: str
) -> None:
    path = tmp_path / "activity.tcx"
    attribute = f' Sport="{declared}"' if declared is not None else ""
    path.write_text(
        f"<TrainingCenterDatabase><Activities><Activity{attribute}>"
        "<Id>2026-07-01T10:00:00Z</Id></Activity></Activities></TrainingCenterDatabase>"
    )

    activity = parse_tcx(path)

    assert isinstance(activity, ParsedActivity)
    assert activity.sport == sport
    assert activity.declared_sport == declared
    assert activity.sport_source == source
    assert activity.sport_confidence == confidence
    assert activity.sport_candidates == ()


def test_parse_fit_extracts_elapsed_and_moving_duration_single_session(
    _patch_fitparse: dict[str, list[_FakeMessage]],
    tmp_path: Path,
) -> None:
    _patch_fitparse["session"] = [
        _fit_message(
            sport="cycling",
            total_elapsed_time=5880.208,
            total_timer_time=5880.208,
        ),
    ]

    activity = parse_fit(tmp_path / "ride.fit")

    assert isinstance(activity, ParsedActivity)

    assert activity.sport == "cycling"
    assert activity.duration_seconds == 5880
    assert activity.elapsed_duration_seconds == 5880
    assert activity.moving_duration_seconds == 5880


@pytest.mark.parametrize(
    ("sport", "sub_sport", "bucket", "source", "confidence"),
    [
        ("training", "strength_training", "strength", "sub_sport", "high"),
        ("training", "yoga", "yoga", "sub_sport", "high"),
        ("training", "flexibility_training", "mobility", "sub_sport", "high"),
        ("training", "cardio_training", "cardio", "sub_sport", "high"),
        ("training", "generic", "general", "unknown", "low"),
        ("training", "pilates", "general", "unknown", "low"),
        ("generic", "generic", "general", "unknown", "low"),
        (None, None, "general", "unknown", "low"),
        ("cycling", "virtual_activity", "cycling", "sport", "high"),
        ("e_biking", None, "cycling", "sport", "high"),
        ("kayaking", None, "rowing", "sport", "high"),
        ("sailing", None, "general", "sport", "high"),
    ],
)
def test_parse_fit_resolves_session_sport_and_keeps_classification_detail(
    _patch_fitparse: dict[str, list[_FakeMessage]],
    tmp_path: Path,
    sport: str | None,
    sub_sport: str | None,
    bucket: str,
    source: str,
    confidence: str,
) -> None:
    _patch_fitparse["session"] = [_fit_message(sport=sport, sub_sport=sub_sport)]
    _patch_fitparse["sport"] = [_fit_message(name="Strength")]

    activity = parse_fit(tmp_path / "activity.fit")

    assert isinstance(activity, ParsedActivity)
    assert activity.sport == bucket
    assert activity.declared_sport == (sport or "general")
    assert activity.sub_sport == sub_sport
    assert activity.device_profile_name == "Strength"
    assert activity.sport_source == source
    assert activity.sport_confidence == confidence
    assert activity.sport_candidates == ()


@pytest.mark.parametrize(
    ("sport_id", "expected_name", "expected_bucket"),
    [(88, "canoeing", "rowing"), (86, "mobility", "mobility"), (62, "hiit", "cardio")],
)
def test_parse_fit_decodes_sports_newer_than_the_installed_fit_profile(
    _patch_fitparse: dict[str, list[_FakeMessage]],
    tmp_path: Path,
    sport_id: int,
    expected_name: str,
    expected_bucket: str,
) -> None:
    _patch_fitparse["session"] = [_fit_message(sport=sport_id)]
    activity = parse_fit(tmp_path / "activity.fit")
    assert isinstance(activity, ParsedActivity)
    assert activity.declared_sport == expected_name
    assert activity.sport == expected_bucket


def test_parse_fit_does_not_borrow_another_sessions_sub_sport(
    _patch_fitparse: dict[str, list[_FakeMessage]], tmp_path: Path
) -> None:
    _patch_fitparse["session"] = [
        _fit_message(sport="training", sub_sport="strength_training"),
        _fit_message(sport="training"),
    ]
    _patch_fitparse["set"] = [_fit_message(set_type="active", repetitions=10) for _ in range(2)]
    activity = parse_fit(tmp_path / "activity.fit")
    assert isinstance(activity, ParsedActivity)
    assert activity.sport == "general"
    assert activity.sub_sport is None
    assert activity.sport_candidates == ()


def test_parse_fit_prefers_moving_time_when_elapsed_and_moving_differ(
    _patch_fitparse: dict[str, list[_FakeMessage]],
    tmp_path: Path,
) -> None:
    _patch_fitparse["session"] = [
        _fit_message(
            sport="cycling",
            total_elapsed_time=4000,
            total_timer_time=3600,
        ),
    ]

    activity = parse_fit(tmp_path / "ride.fit")

    assert isinstance(activity, ParsedActivity)

    assert activity.duration_seconds == 3600
    assert activity.elapsed_duration_seconds == 4000
    assert activity.moving_duration_seconds == 3600


def test_parse_fit_sums_durations_across_multiple_sessions(
    _patch_fitparse: dict[str, list[_FakeMessage]],
    tmp_path: Path,
) -> None:
    _patch_fitparse["session"] = [
        _fit_message(
            sport="running",
            total_elapsed_time=1800,
            total_timer_time=1800,
        ),
        _fit_message(
            sport="cycling",
            total_elapsed_time=3600,
            total_timer_time=3600,
        ),
    ]

    activity = parse_fit(tmp_path / "brick.fit")

    assert isinstance(activity, ParsedActivity)

    # Regression test for the last-one-wins overwrite bug: the correct total
    # is the sum across sessions (5400), not just the last session's value
    # (3600).
    assert activity.duration_seconds == 5400
    assert activity.elapsed_duration_seconds == 5400
    assert activity.moving_duration_seconds == 5400


def test_parse_fit_sums_distance_and_ascent_across_multiple_sessions(
    _patch_fitparse: dict[str, list[_FakeMessage]],
    tmp_path: Path,
) -> None:
    first_start = datetime(2026, 7, 7, 6, 30, tzinfo=UTC)
    second_start = datetime(2026, 7, 7, 7, 10, tzinfo=UTC)
    _patch_fitparse["session"] = [
        _fit_message(
            sport="running",
            start_time=second_start,
            total_distance=10000,
            total_ascent=150,
        ),
        _fit_message(
            sport="cycling",
            start_time=first_start,
            total_distance=40000,
            total_ascent=350,
        ),
    ]

    activity = parse_fit(tmp_path / "brick.fit")

    assert isinstance(activity, ParsedActivity)

    assert activity.started_at == first_start
    assert activity.distance_meters == 50000
    assert activity.elevation_gain_meters == 500


def test_parse_fit_handles_missing_timer_time_falls_back_to_elapsed(
    _patch_fitparse: dict[str, list[_FakeMessage]],
    tmp_path: Path,
) -> None:
    _patch_fitparse["session"] = [
        _fit_message(
            sport="running",
            total_elapsed_time=1200,
        ),
    ]

    activity = parse_fit(tmp_path / "run.fit")

    assert isinstance(activity, ParsedActivity)

    assert activity.duration_seconds == 1200
    assert activity.elapsed_duration_seconds == 1200
    assert activity.moving_duration_seconds is None


def test_parse_fit_computes_record_np_for_dense_elapsed_only_cycling(
    _patch_fitparse: dict[str, list[_FakeMessage]],
    tmp_path: Path,
) -> None:
    start = datetime(2026, 7, 12, 10, 0, 0, tzinfo=UTC)
    _patch_fitparse["session"] = [
        _fit_message(sport="cycling", start_time=start, total_elapsed_time=60),
    ]
    _patch_fitparse["record"] = [
        _fit_message(timestamp=start + timedelta(seconds=second), power=240) for second in range(60)
    ]

    activity = parse_fit(tmp_path / "ride.fit")

    assert isinstance(activity, ParsedActivity)
    assert activity.duration_seconds == 60
    assert activity.moving_duration_seconds is None
    assert activity.normalized_power_watts == 240
    assert activity.normalized_power_source == "fit_1hz_records"


def test_parse_fit_skips_record_np_for_sparse_elapsed_only_cycling(
    _patch_fitparse: dict[str, list[_FakeMessage]],
    tmp_path: Path,
) -> None:
    start = datetime(2026, 7, 12, 10, 0, 0, tzinfo=UTC)
    _patch_fitparse["session"] = [
        _fit_message(sport="cycling", start_time=start, total_elapsed_time=60),
    ]
    # 50s of 60s elapsed is below the 90% coverage gate, so paused/incomplete rides stay unscored.
    _patch_fitparse["record"] = [
        _fit_message(timestamp=start + timedelta(seconds=second), power=240) for second in range(50)
    ]

    activity = parse_fit(tmp_path / "ride.fit")

    assert isinstance(activity, ParsedActivity)
    assert activity.duration_seconds == 60
    assert activity.normalized_power_watts is None
    assert activity.normalized_power_source is None


def test_parse_fit_does_not_fall_back_to_elapsed_for_zero_timer_np(
    _patch_fitparse: dict[str, list[_FakeMessage]],
    tmp_path: Path,
) -> None:
    start = datetime(2026, 7, 12, 10, 0, 0, tzinfo=UTC)
    _patch_fitparse["session"] = [
        _fit_message(sport="cycling", start_time=start, total_elapsed_time=60, total_timer_time=0),
    ]
    _patch_fitparse["record"] = [
        _fit_message(timestamp=start + timedelta(seconds=second), power=240) for second in range(60)
    ]

    activity = parse_fit(tmp_path / "ride.fit")

    assert isinstance(activity, ParsedActivity)
    assert activity.duration_seconds == 0
    assert activity.normalized_power_watts is None
    assert activity.normalized_power_source is None


@pytest.mark.parametrize(
    ("session_hr", "record_seconds", "expected_hr", "expected_source"),
    [
        (142, range(61), 142, "fit_session"),
        (None, range(61), 150, "fit_1hz_records"),
        (0, range(61), 150, "fit_1hz_records"),
        (0, [*range(31), *range(630, 661)], None, None),  # only 30 intervals fall in-window
        (None, range(-5, 66), 150, "fit_1hz_records"),  # full in-window stream plus outer samples
        (None, range(-10, 50), None, None),  # pre-session samples do not satisfy 90% coverage
        (None, range(54), None, None),  # one fewer interval than the 90% gate
        (None, range(55), 150, "fit_1hz_records"),
        (None, range(0, 180, 3), None, None),  # sparse smart recording
        (None, [*range(61), 59], None, None),  # timestamps run backward
    ],
)
def test_parse_fit_uses_only_sufficient_record_heart_rate(
    _patch_fitparse: dict[str, list[_FakeMessage]],
    tmp_path: Path,
    session_hr: int | None,
    record_seconds: Iterable[int],
    expected_hr: int | None,
    expected_source: str | None,
) -> None:
    start = datetime(2026, 7, 12, 10, tzinfo=UTC)
    _patch_fitparse["session"] = [
        _fit_message(
            sport="hiking",
            start_time=start,
            total_timer_time=60,
            total_elapsed_time=60,
            avg_heart_rate=session_hr,
        )
    ]
    _patch_fitparse["record"] = [
        _fit_message(timestamp=start + timedelta(seconds=second), heart_rate=150)
        for second in record_seconds
    ]

    activity = parse_fit(tmp_path / "hike.fit")

    assert isinstance(activity, ParsedActivity)
    assert activity.avg_hr_bpm == expected_hr
    assert activity.avg_hr_source == expected_source


@pytest.mark.parametrize("timestamp_tz", [UTC, None])
def test_parse_fit_uses_activity_local_timestamp_for_activity_date(
    _patch_fitparse: dict[str, list[_FakeMessage]],
    tmp_path: Path,
    timestamp_tz: tzinfo | None,
) -> None:
    start_time = datetime(2026, 7, 6, 3, 31, 48, tzinfo=timestamp_tz)
    _patch_fitparse["session"] = [_fit_message(sport="cycling", start_time=start_time)]
    _patch_fitparse["activity"] = [
        _fit_message(
            timestamp=datetime(2026, 7, 6, 3, 31, 48, tzinfo=timestamp_tz),
            local_timestamp=datetime(2026, 7, 5, 20, 31, 48, tzinfo=timestamp_tz),
        )
    ]

    activity = parse_fit(tmp_path / "ride.fit")

    assert isinstance(activity, ParsedActivity)

    assert activity.activity_date.isoformat() == "2026-07-05"
    assert activity.utc_offset_seconds == -25200


def test_parse_fit_normalizes_aware_session_start_before_local_offset(
    _patch_fitparse: dict[str, list[_FakeMessage]],
    tmp_path: Path,
) -> None:
    source_timezone = timezone(timedelta(hours=5, minutes=30))
    _patch_fitparse["session"] = [
        _fit_message(
            sport="cycling",
            start_time=datetime(2026, 7, 6, 9, 1, 48, tzinfo=source_timezone),
        )
    ]
    _patch_fitparse["activity"] = [
        _fit_message(
            timestamp=datetime(2026, 7, 6, 9, 1, 48, tzinfo=source_timezone),
            local_timestamp=datetime(2026, 7, 5, 20, 31, 48, tzinfo=UTC),
        )
    ]

    activity = parse_fit(tmp_path / "ride.fit")

    assert isinstance(activity, ParsedActivity)

    assert activity.activity_date.isoformat() == "2026-07-05"
    assert activity.utc_offset_seconds == -25200


def test_parse_fit_without_activity_message_keeps_utc_date(
    _patch_fitparse: dict[str, list[_FakeMessage]],
    tmp_path: Path,
) -> None:
    _patch_fitparse["session"] = [
        _fit_message(sport="cycling", start_time=datetime(2026, 7, 6, 3, 31, 48, tzinfo=UTC))
    ]

    activity = parse_fit(tmp_path / "ride.fit")

    assert isinstance(activity, ParsedActivity)

    assert activity.activity_date.isoformat() == "2026-07-06"
    assert activity.utc_offset_seconds is None


def test_parse_fit_rejects_out_of_range_activity_utc_offset(
    _patch_fitparse: dict[str, list[_FakeMessage]],
    tmp_path: Path,
) -> None:
    start_time = datetime(2026, 7, 6, 3, 31, 48, tzinfo=UTC)
    _patch_fitparse["session"] = [_fit_message(sport="cycling", start_time=start_time)]
    _patch_fitparse["activity"] = [
        _fit_message(
            timestamp=start_time,
            local_timestamp=datetime(2026, 7, 6, 18, 31, 48, tzinfo=UTC),
        )
    ]

    activity = parse_fit(tmp_path / "ride.fit")

    assert isinstance(activity, ParsedActivity)

    assert activity.activity_date.isoformat() == "2026-07-06"
    assert activity.utc_offset_seconds is None


def test_parse_fit_preserves_zero_moving_duration(
    _patch_fitparse: dict[str, list[_FakeMessage]],
    tmp_path: Path,
) -> None:
    _patch_fitparse["session"] = [
        _fit_message(
            sport="cycling",
            total_elapsed_time=1200,
            total_timer_time=0,
        ),
    ]

    activity = parse_fit(tmp_path / "ride.fit")

    assert isinstance(activity, ParsedActivity)

    assert activity.duration_seconds == 0
    assert activity.elapsed_duration_seconds == 1200
    assert activity.moving_duration_seconds == 0


# --- FIT course files ----------------------------------------------------------
#
# Unlike GPX, a FIT says outright which it is: a course file carries a `course`
# message and no `session`. Its timestamps, where present, are synthetic, so
# absence-of-time is the wrong test here.


def test_parse_fit_course_message_yields_a_course_not_an_activity(
    _patch_fitparse: dict[str, list[_FakeMessage]],
    tmp_path: Path,
) -> None:
    _patch_fitparse["course"] = [_fit_message(sport="cycling", name="Schotterfest Long")]
    _patch_fitparse["lap"] = [_fit_message(total_distance=94490.2, total_ascent=2308.6)]
    _patch_fitparse["record"] = [
        _fit_message(distance=0.0, altitude=100.0),
        _fit_message(distance=1000.0, altitude=180.0),
    ]

    course = parse_fit(tmp_path / "course.fit")

    assert isinstance(course, ParsedCourse)
    assert course.sport == "cycling"
    assert course.name == "Schotterfest Long"
    # Lap totals are authoritative; the record stream only supplies grades.
    assert course.profile.distance_meters == 94490.2
    assert course.profile.elevation_gain_meters == 2308.6
    assert course.profile.avg_grade_pct == 8.0


@pytest.mark.parametrize("sport", ["kayaking", "stand_up_paddleboarding"])
def test_parse_fit_course_groups_paddling_with_rowing(
    _patch_fitparse: dict[str, list[_FakeMessage]], tmp_path: Path, sport: str
) -> None:
    _patch_fitparse["course"] = [_fit_message(sport=sport)]
    course = parse_fit(tmp_path / "course.fit")
    assert isinstance(course, ParsedCourse)
    assert course.sport == "rowing"


def test_parse_fit_course_without_records_omits_grades_rather_than_faking_them(
    _patch_fitparse: dict[str, list[_FakeMessage]],
    tmp_path: Path,
) -> None:
    _patch_fitparse["course"] = [_fit_message(sport="cycling")]
    _patch_fitparse["lap"] = [_fit_message(total_distance=94490.2, total_ascent=2308.6)]

    course = parse_fit(tmp_path / "course.fit")

    assert isinstance(course, ParsedCourse)
    assert course.profile.distance_meters == 94490.2
    assert course.profile.elevation_gain_meters == 2308.6
    assert course.profile.avg_grade_pct is None
    assert course.profile.max_grade_pct is None


def test_parse_fit_course_decodes_numeric_sport_ids(
    _patch_fitparse: dict[str, list[_FakeMessage]], tmp_path: Path
) -> None:
    _patch_fitparse["course"] = [_fit_message(sport=88)]

    course = parse_fit(tmp_path / "course.fit")

    assert isinstance(course, ParsedCourse)
    assert course.sport == "rowing"


def test_parse_fit_course_with_unmappable_sport_reports_unknown(
    _patch_fitparse: dict[str, list[_FakeMessage]],
    tmp_path: Path,
) -> None:
    _patch_fitparse["course"] = [_fit_message(sport="generic")]
    _patch_fitparse["lap"] = [_fit_message(total_distance=5000.0)]

    course = parse_fit(tmp_path / "course.fit")

    assert isinstance(course, ParsedCourse)
    assert course.sport == "general"


def test_parse_fit_prefers_the_session_when_a_file_carries_both(
    _patch_fitparse: dict[str, list[_FakeMessage]],
    tmp_path: Path,
) -> None:
    # A recorded ride that also embeds the course it followed is still a recording.
    _patch_fitparse["course"] = [_fit_message(sport="cycling", name="Followed course")]
    _patch_fitparse["session"] = [
        _fit_message(sport="cycling", total_elapsed_time=3600, total_timer_time=3400),
    ]

    activity = parse_fit(tmp_path / "ride.fit")

    assert isinstance(activity, ParsedActivity)

    assert activity.duration_seconds == 3400


def test_parse_fit_prefers_enhanced_altitude_when_present(
    _patch_fitparse: dict[str, list[_FakeMessage]],
    tmp_path: Path,
) -> None:
    # Garmin writes both; `enhanced_altitude` is the higher-resolution field.
    _patch_fitparse["course"] = [_fit_message(sport="running")]
    _patch_fitparse["lap"] = [_fit_message(total_distance=1000.0)]
    _patch_fitparse["record"] = [
        _fit_message(distance=0.0, altitude=100.0, enhanced_altitude=100.0),
        _fit_message(distance=500.0, altitude=120.0, enhanced_altitude=150.0),
    ]

    course = parse_fit(tmp_path / "course.fit")

    assert isinstance(course, ParsedCourse)
    assert course.profile.avg_grade_pct == 10.0


def test_parse_fit_file_id_declares_a_course_without_a_course_message(
    _patch_fitparse: dict[str, list[_FakeMessage]],
    tmp_path: Path,
) -> None:
    # file_id.type is the file's own declaration of what it is, and is the stronger
    # signal. Keying only on the `course` message meant a course file that omitted it
    # was persisted as an activity dated today — the exact issue-243 symptom.
    _patch_fitparse["file_id"] = [_fit_message(type="course")]
    _patch_fitparse["lap"] = [_fit_message(total_distance=42000.0, total_ascent=900.0)]

    course = parse_fit(tmp_path / "course.fit")

    assert isinstance(course, ParsedCourse)
    assert course.profile.distance_meters == 42000.0
    assert course.profile.elevation_gain_meters == 900.0
    # No course message means no declared sport to read.
    assert course.sport == "general"


def test_parse_fit_activity_file_id_is_not_treated_as_a_course(
    _patch_fitparse: dict[str, list[_FakeMessage]],
    tmp_path: Path,
) -> None:
    _patch_fitparse["file_id"] = [_fit_message(type="activity")]
    _patch_fitparse["session"] = [
        _fit_message(sport="cycling", total_elapsed_time=3600, total_timer_time=3400),
    ]

    activity = parse_fit(tmp_path / "ride.fit")

    assert isinstance(activity, ParsedActivity)
    assert activity.duration_seconds == 3400


def test_parse_fit_course_record_stream_starting_part_way_does_not_invent_distance(
    _patch_fitparse: dict[str, list[_FakeMessage]],
    tmp_path: Path,
) -> None:
    # The first record with a distance anchors the scale rather than travelling.
    # Starting the baseline at 0.0 charged its whole cumulative reading as a step, so
    # a stream opening part-way along the route invented that much distance.
    _patch_fitparse["course"] = [_fit_message(sport="cycling")]
    _patch_fitparse["record"] = [
        _fit_message(distance=5000.0, altitude=100.0),
        _fit_message(distance=6000.0, altitude=180.0),
    ]

    course = parse_fit(tmp_path / "course.fit")

    assert isinstance(course, ParsedCourse)
    # 1000 m of travel, not 6000.
    assert course.profile.distance_meters == 1000.0
    assert course.profile.avg_grade_pct == 8.0


# --- FIT laps, strength sets, and interval structure (#623) -------------------


def test_parse_fit_extracts_multi_lap_interval_structure(
    _patch_fitparse: dict[str, list[_FakeMessage]],
    tmp_path: Path,
) -> None:
    start = datetime(2026, 7, 10, 7, 0, tzinfo=UTC)
    _patch_fitparse["session"] = [
        _fit_message(sport="cycling", start_time=start, total_timer_time=2700),
    ]
    _patch_fitparse["lap"] = [
        _fit_message(
            start_time=start,
            total_elapsed_time=600.0,
            total_timer_time=600.0,
            total_distance=5000.0,
            total_ascent=30.0,
            avg_heart_rate=132,
            max_heart_rate=142,
            avg_power=160,
            normalized_power=165,
            avg_cadence=88,
            intensity="warmup",
            lap_trigger="time",
            sport="cycling",
            sub_sport="road",
        ),
        _fit_message(
            start_time=start + timedelta(minutes=10),
            total_elapsed_time=300.0,
            total_timer_time=300.0,
            total_distance=3200.0,
            avg_heart_rate=170,
            max_heart_rate=178,
            avg_power=290,
            normalized_power=294,
            avg_cadence=95,
            intensity=5,  # FIT SDK 21.x `interval`
            lap_trigger="time",
            sport="cycling",
        ),
        _fit_message(
            start_time=start + timedelta(minutes=15),
            total_elapsed_time=120.0,
            total_timer_time=120.0,
            avg_heart_rate=142,
            avg_power=130,
            intensity=4,  # FIT SDK 21.x `recovery`
            lap_trigger="time",
        ),
        _fit_message(
            start_time=start + timedelta(minutes=17),
            total_elapsed_time=300.0,
            total_timer_time=300.0,
            total_distance=3100.0,
            avg_heart_rate=174,
            max_heart_rate=182,
            avg_power=280,
            normalized_power=285,
            avg_cadence=93,
            intensity=5,
            lap_trigger="time",
            sport="cycling",
        ),
        _fit_message(
            start_time=start + timedelta(minutes=22),
            total_elapsed_time=600.0,
            total_timer_time=600.0,
            avg_heart_rate=135,
            avg_power=145,
            intensity="cooldown",
            lap_trigger="session_end",
        ),
    ]

    activity = parse_fit(tmp_path / "intervals.fit")

    assert isinstance(activity, ParsedActivity)
    assert activity.laps is not None
    assert len(activity.laps) == 5
    assert activity.sets is None
    assert isinstance(activity.laps[0], FitLap)
    assert activity.laps[0].to_dict() == {
        "lap_index": 1,
        "start_time": start.isoformat(),
        "elapsed_duration_seconds": 600.0,
        "moving_duration_seconds": 600.0,
        "distance_meters": 5000.0,
        "elevation_gain_meters": 30.0,
        "avg_hr_bpm": 132,
        "max_hr_bpm": 142,
        "avg_power_watts": 160,
        "normalized_power_watts": 165,
        "avg_cadence_rpm": 88,
        "intensity": "warmup",
        "lap_trigger": "time",
        "sport": "cycling",
        "sub_sport": "road",
    }
    assert activity.laps[1].intensity == "interval"
    assert activity.laps[2].intensity == "recovery"
    assert "avg_cadence_rpm" not in activity.laps[2].to_dict()
    assert activity.interval_summary == {
        "total_laps": 5,
        "work_lap_count": 2,
        "recovery_lap_count": 1,
        "warmup_lap_count": 1,
        "cooldown_lap_count": 1,
        "work_total_duration_seconds": 600.0,
        "work_duration_laps_counted": 2,
        "work_total_distance_meters": 6300.0,
        "work_avg_power_watts": 285,
        "work_min_power_watts": 280,
        "work_max_power_watts": 290,
        "work_avg_hr_bpm": 172,
        "work_max_hr_bpm": 182,
        "recovery_total_duration_seconds": 120.0,
        "recovery_duration_laps_counted": 1,
    }


def test_parse_fit_summarizes_active_and_rest_laps_when_interval_tag_is_absent(
    _patch_fitparse: dict[str, list[_FakeMessage]],
    tmp_path: Path,
) -> None:
    _patch_fitparse["session"] = [_fit_message(sport="running", total_timer_time=1200)]
    _patch_fitparse["lap"] = [
        _fit_message(total_timer_time=240.0, avg_heart_rate=168, max_heart_rate=175, intensity=0),
        _fit_message(total_timer_time=90.0, avg_heart_rate=138, intensity=1),
        _fit_message(total_timer_time=240.0, avg_heart_rate=172, max_heart_rate=179, intensity=0),
    ]

    activity = parse_fit(tmp_path / "track.fit")

    assert isinstance(activity, ParsedActivity)
    assert activity.interval_summary is not None
    assert activity.interval_summary["work_lap_count"] == 2
    assert activity.interval_summary["recovery_lap_count"] == 1
    assert activity.interval_summary["work_total_duration_seconds"] == 480.0
    assert activity.interval_summary["recovery_total_duration_seconds"] == 90.0
    assert activity.interval_summary["work_avg_hr_bpm"] == 170
    assert activity.interval_summary["work_max_hr_bpm"] == 179


def test_parse_fit_single_lap_steady_ride_has_no_interval_noise(
    _patch_fitparse: dict[str, list[_FakeMessage]],
    tmp_path: Path,
) -> None:
    _patch_fitparse["session"] = [_fit_message(sport="cycling", total_timer_time=3600)]
    _patch_fitparse["lap"] = [
        _fit_message(
            total_elapsed_time=3650.0,
            total_timer_time=3600.0,
            total_distance=30000.0,
            avg_power=200,
            intensity="active",
            lap_trigger="session_end",
        )
    ]

    activity = parse_fit(tmp_path / "steady.fit")

    assert isinstance(activity, ParsedActivity)
    assert activity.laps is not None
    assert len(activity.laps) == 1
    assert activity.laps[0].lap_index == 1
    assert activity.sets is None
    assert activity.interval_summary is None


def test_parse_fit_uniform_distance_autolaps_produce_no_interval_summary(
    _patch_fitparse: dict[str, list[_FakeMessage]],
    tmp_path: Path,
) -> None:
    _patch_fitparse["session"] = [_fit_message(sport="running", total_timer_time=1500)]
    _patch_fitparse["lap"] = [
        _fit_message(
            total_timer_time=300.0,
            total_distance=1000.0,
            intensity="active",
            lap_trigger="distance",
        )
        for _ in range(5)
    ]

    activity = parse_fit(tmp_path / "easy_run.fit")

    assert isinstance(activity, ParsedActivity)
    assert activity.laps is not None
    assert len(activity.laps) == 5
    assert activity.interval_summary is None


def test_parse_fit_extracts_strength_sets_and_filters_sentinels(
    _patch_fitparse: dict[str, list[_FakeMessage]],
    tmp_path: Path,
) -> None:
    start = datetime(2026, 7, 10, 18, 0, tzinfo=UTC)
    _patch_fitparse["session"] = [
        _fit_message(
            sport="training",
            sub_sport="strength_training",
            start_time=start,
            total_timer_time=1800,
        )
    ]
    _patch_fitparse["set"] = [
        _fit_message(
            set_type="active",
            repetitions=10,
            weight=60.5,
            weight_display_unit="kilogram",
            duration=42.5,
            category=(0, 65534),  # bench_press, unknown
            category_subtype=(1, None),  # barbell_bench_press
            start_time=start,
        ),
        _FakeMessage(
            [
                _FakeField("set_type", "rest"),
                _FakeField("duration", 90.0),
                _FakeField("weight", 4095.875, raw_value=65534),  # calculating sentinel
                _FakeField("category", (None, 65534)),
                _FakeField("category_subtype", (None, None)),
                _FakeField("start_time", start + timedelta(seconds=43)),
            ]
        ),
        _fit_message(
            set_type="active",
            repetitions=12,
            weight=0.0,  # bodyweight exercise preserves 0.0 kg
            weight_display_unit="pound",
            duration=35.0,
            category="pull_up",
            category_subtype="pull_up",
            start_time=start + timedelta(seconds=133),
        ),
    ]

    activity = parse_fit(tmp_path / "strength.fit")

    assert isinstance(activity, ParsedActivity)
    assert activity.sport == "strength"
    assert activity.sets is not None
    assert len(activity.sets) == 3
    assert isinstance(activity.sets[0], FitSet)
    assert activity.sets[0].to_dict() == {
        "set_index": 1,
        "set_type": "active",
        "repetitions": 10,
        "weight_kg": 60.5,
        "weight_display_unit": "kilogram",
        "duration_seconds": 42.5,
        "exercises": [
            {
                "category": "bench_press",
                "category_id": 0,
                "subtype": "barbell_bench_press",
                "subtype_id": 1,
            }
        ],
        "start_time": start.isoformat(),
    }
    assert activity.sets[1].to_dict() == {
        "set_index": 2,
        "set_type": "rest",
        "duration_seconds": 90.0,
        "start_time": (start + timedelta(seconds=43)).isoformat(),
    }
    assert activity.sets[2].weight_kg == 0.0
    assert activity.sets[2].weight_display_unit == "pound"
    assert activity.sets[2].exercises == [
        {"category": "pull_up", "category_id": 21, "subtype": "pull_up", "subtype_id": 38}
    ]


@pytest.mark.parametrize(("sport", "sub_sport"), [("training", "generic"), (0, 0)])
def test_parse_fit_suggests_strength_from_rep_sets_without_assigning_it(
    _patch_fitparse: dict[str, list[_FakeMessage]],
    tmp_path: Path,
    sport: str | int,
    sub_sport: str | int,
) -> None:
    _patch_fitparse["session"] = [_fit_message(sport=sport, sub_sport=sub_sport)]
    # Count all decoded sets, even when the qualifying ones come after the storage cap.
    _patch_fitparse["set"] = [
        *(_fit_message(set_type="rest", duration=10) for _ in range(MAX_SERIALIZED_FIT_SETS)),
        _fit_message(set_type=1, repetitions=8),
        _fit_message(set_type="active", repetitions=10, weight=0.0),
    ]

    activity = parse_fit(tmp_path / "activity.fit")

    assert isinstance(activity, ParsedActivity)
    assert activity.sport == "general"
    assert activity.sport_source == "unknown"
    assert activity.sport_confidence == "low"
    assert activity.sport_candidates == ({"sport": "strength", "reason": "sets"},)


@pytest.mark.parametrize(
    ("set_type", "repetitions"),
    [("rest", 10), (None, 10), ("active", None), ("active", 0), ("active", 65535)],
)
def test_parse_fit_strength_hint_requires_two_active_sets_with_real_reps(
    _patch_fitparse: dict[str, list[_FakeMessage]],
    tmp_path: Path,
    set_type: str | None,
    repetitions: int | None,
) -> None:
    _patch_fitparse["session"] = [_fit_message(sport="training", sub_sport="generic")]
    _patch_fitparse["set"] = [
        _fit_message(set_type="active", repetitions=10),
        _fit_message(set_type=set_type, repetitions=repetitions),
    ]

    activity = parse_fit(tmp_path / "activity.fit")

    assert isinstance(activity, ParsedActivity)
    assert activity.sport == "general"
    assert activity.sport_candidates == ()


@pytest.mark.parametrize(
    ("sport", "sub_sport", "bucket"),
    [
        ("cycling", "virtual_activity", "cycling"),
        ("sailing", None, "general"),
        ("training", "pilates", "general"),
        ("training", "yoga", "yoga"),
        (None, "pilates", "general"),
    ],
)
def test_parse_fit_strength_hint_does_not_contradict_a_concrete_discipline(
    _patch_fitparse: dict[str, list[_FakeMessage]],
    tmp_path: Path,
    sport: str | None,
    sub_sport: str | None,
    bucket: str,
) -> None:
    _patch_fitparse["session"] = [_fit_message(sport=sport, sub_sport=sub_sport)]
    _patch_fitparse["set"] = [_fit_message(set_type="active", repetitions=10) for _ in range(2)]

    activity = parse_fit(tmp_path / "activity.fit")

    assert isinstance(activity, ParsedActivity)
    assert activity.sport == bucket
    assert activity.sub_sport == sub_sport
    assert activity.sport_candidates == ()


@pytest.mark.parametrize(
    ("day_offset", "workout_type", "status", "actual_activity_id", "suggests_strength"),
    [
        (0, "strength", "scheduled", None, True),
        (-1, "strength", "scheduled", None, False),
        (1, "strength", "scheduled", None, False),
        (0, "endurance", "scheduled", None, False),
        (0, "strength", "skipped", None, False),
        (0, "strength", "scheduled", "linked-activity", False),
    ],
)
def test_planned_fit_sport_candidate_only_uses_open_same_day_strength(
    day_offset: int,
    workout_type: str,
    status: str,
    actual_activity_id: str | None,
    suggests_strength: bool,
) -> None:
    activity_date = date(2026, 7, 10)
    workout = PlanWorkout(
        plan_id="active-plan",
        user_id="athlete-1",
        workout_date=activity_date + timedelta(days=day_offset),
        day_of_week=4,
        week_number=1,
        sport="cycling",  # The plan's sport is not the workout type.
        title="Workout",
        workout_type=workout_type,
        status=status,
        actual_activity_id=actual_activity_id,
    )

    candidate = planned_fit_sport_candidate(activity_date, [workout])

    assert candidate == (
        {"sport": "strength", "reason": "planned_strength"} if suggests_strength else None
    )


def test_parse_fit_course_with_laps_and_sets_remains_a_course(
    _patch_fitparse: dict[str, list[_FakeMessage]],
    tmp_path: Path,
) -> None:
    _patch_fitparse["file_id"] = [_fit_message(type="course")]
    _patch_fitparse["course"] = [_fit_message(sport="cycling", name="Hill Loop")]
    _patch_fitparse["lap"] = [
        _fit_message(total_distance=15000.0, total_ascent=400.0, intensity="interval")
    ]
    _patch_fitparse["set"] = [_fit_message(set_type="active", repetitions=10)]

    result = parse_fit(tmp_path / "course.fit")

    assert isinstance(result, ParsedCourse)
    assert result.name == "Hill Loop"
    assert result.profile.distance_meters == 15000.0


# --- Regression tests for the #623 review blockers ---------------------------


def test_parse_fit_zero_and_unknown_duration_laps_do_not_skew_work_metrics(
    _patch_fitparse: dict[str, list[_FakeMessage]],
    tmp_path: Path,
) -> None:
    _patch_fitparse["session"] = [_fit_message(sport="cycling", total_timer_time=900)]
    _patch_fitparse["lap"] = [
        _fit_message(total_timer_time=300.0, avg_power=300, avg_heart_rate=170, intensity=5),
        # A double-pressed lap button: zero time, implausible spike. Must be ignored.
        _fit_message(
            total_timer_time=0.0,
            total_elapsed_time=0.0,
            avg_power=900,
            avg_heart_rate=60,
            intensity=5,
        ),
        _fit_message(total_timer_time=100.0, avg_power=280, avg_heart_rate=176, intensity=5),
        # No duration at all: counted as work, but cannot weight a mean.
        _fit_message(avg_power=500, avg_heart_rate=100, intensity=5),
        # Auto-paused standing rest: timer 0 but a real 120 s of elapsed time.
        _fit_message(total_timer_time=0.0, total_elapsed_time=120.0, intensity="rest"),
    ]

    activity = parse_fit(tmp_path / "zero.fit")

    assert isinstance(activity, ParsedActivity)
    summary = activity.interval_summary
    assert summary is not None
    assert summary["zero_duration_laps_ignored"] == 1
    assert summary["total_laps"] == 4
    assert summary["work_lap_count"] == 3
    assert summary["work_total_duration_seconds"] == 400.0
    assert summary["work_duration_laps_counted"] == 2
    assert summary["work_duration_partial"] is True
    # Duration-weighted over the two timed laps only: (300*300 + 280*100) / 400.
    assert summary["work_avg_power_watts"] == 295
    assert summary["work_avg_power_partial"] is True
    assert summary["work_avg_hr_partial"] is True
    assert summary["work_min_power_watts"] == 280
    assert summary["work_max_power_watts"] == 300
    assert summary["work_avg_hr_bpm"] == round((170 * 300 + 176 * 100) / 400)
    assert summary["recovery_total_duration_seconds"] == 120.0


@pytest.mark.parametrize("second_distance", [None, 0.0])
def test_parse_fit_marks_work_distance_partial_only_for_missing_distance(
    _patch_fitparse: dict[str, list[_FakeMessage]],
    tmp_path: Path,
    second_distance: float | None,
) -> None:
    _patch_fitparse["session"] = [_fit_message(sport="running", total_timer_time=600)]
    _patch_fitparse["lap"] = [
        _fit_message(total_timer_time=300, total_distance=300, intensity="interval"),
        _fit_message(total_timer_time=300, total_distance=second_distance, intensity="interval"),
    ]

    activity = parse_fit(tmp_path / "partial-distance.fit")
    assert isinstance(activity, ParsedActivity)
    summary = activity.interval_summary
    assert summary is not None
    assert summary["work_total_distance_meters"] == 300.0
    assert summary.get("work_distance_partial") is (True if second_distance is None else None)


@pytest.mark.parametrize("power, hr", [(None, 150), (250, None), (250, 150)])
def test_parse_fit_marks_work_averages_partial_for_missing_measurements(
    _patch_fitparse: dict[str, list[_FakeMessage]],
    tmp_path: Path,
    power: int | None,
    hr: int | None,
) -> None:
    _patch_fitparse["session"] = [_fit_message(sport="cycling", total_timer_time=400)]
    _patch_fitparse["lap"] = [
        _fit_message(total_timer_time=300, avg_power=350, avg_heart_rate=170, intensity=5),
        _fit_message(total_timer_time=100, avg_power=power, avg_heart_rate=hr, intensity=5),
    ]

    activity = parse_fit(tmp_path / "partial-means.fit")
    assert isinstance(activity, ParsedActivity)
    summary = activity.interval_summary
    assert summary is not None
    assert summary["work_avg_power_watts"] == (350 if power is None else 325)
    assert summary["work_avg_hr_bpm"] == (170 if hr is None else 165)
    assert summary.get("work_avg_power_partial") is (True if power is None else None)
    assert summary.get("work_avg_hr_partial") is (True if hr is None else None)


def test_parse_fit_work_metrics_omitted_when_no_lap_has_a_duration(
    _patch_fitparse: dict[str, list[_FakeMessage]],
    tmp_path: Path,
) -> None:
    _patch_fitparse["session"] = [_fit_message(sport="cycling", total_timer_time=900)]
    _patch_fitparse["lap"] = [
        _fit_message(avg_power=300, avg_heart_rate=170, intensity=5),
        _fit_message(avg_power=120, intensity="recovery"),
        _fit_message(avg_power=310, avg_heart_rate=172, intensity=5),
    ]

    activity = parse_fit(tmp_path / "nodur.fit")

    assert isinstance(activity, ParsedActivity)
    summary = activity.interval_summary
    assert summary is not None
    assert summary["work_lap_count"] == 2
    for key in ("work_avg_power_watts", "work_avg_hr_bpm", "work_total_duration_seconds"):
        assert key not in summary


def test_parse_fit_pairs_multi_category_exercises_slot_by_slot(
    _patch_fitparse: dict[str, list[_FakeMessage]],
    tmp_path: Path,
) -> None:
    _patch_fitparse["session"] = [
        _fit_message(sport="training", sub_sport="strength_training", total_timer_time=600)
    ]
    _patch_fitparse["set"] = [
        # Superset: squat + (unknown) + bench press. The unknown slot's subtype must not be
        # read as a squat or bench variant, and later slots keep their own pairing.
        _fit_message(
            set_type="active",
            repetitions=8,
            category=(28, 65534, 0),
            category_subtype=(6, 1, 1),
        ),
        # Category beyond fitparse 1.2.0's table (44=sandbag) with an unmapped subtype ID.
        _fit_message(set_type="active", repetitions=10, category=44, category_subtype=3),
        # Malformed multidimensional value: nested sequences are invalid slots, not labels.
        _fit_message(
            set_type="active", repetitions=5, category=((0, 1),), category_subtype=((1,),)
        ),
    ]

    activity = parse_fit(tmp_path / "superset.fit")

    assert isinstance(activity, ParsedActivity)
    assert activity.sets is not None
    superset, sandbag, malformed = activity.sets
    assert superset.exercises == [
        {"category": "squat", "category_id": 28, "subtype": "barbell_back_squat", "subtype_id": 6},
        {
            "category": "bench_press",
            "category_id": 0,
            "subtype": "barbell_bench_press",
            "subtype_id": 1,
        },
    ]
    assert sandbag.exercises == [{"category": "sandbag", "category_id": 44, "subtype_id": 3}]
    assert malformed.exercises is None
    assert malformed.repetitions == 5


def test_parse_fit_caps_exercises_per_set_and_records_total(
    _patch_fitparse: dict[str, list[_FakeMessage]],
    tmp_path: Path,
) -> None:
    from backend.engine.gpx_parser import MAX_SERIALIZED_FIT_SET_EXERCISES

    slots = MAX_SERIALIZED_FIT_SET_EXERCISES + 12
    _patch_fitparse["session"] = [_fit_message(sport="training", total_timer_time=60)]
    _patch_fitparse["set"] = [
        _fit_message(set_type="active", category=tuple([28] * slots), category_subtype=(6,))
    ]

    activity = parse_fit(tmp_path / "wide.fit")

    assert isinstance(activity, ParsedActivity)
    assert activity.sets is not None
    only = activity.sets[0]
    assert only.exercises is not None
    assert len(only.exercises) == MAX_SERIALIZED_FIT_SET_EXERCISES
    assert only.exercises_total_count == slots
    # Only slot 0 has a subtype; no other slot borrows it.
    assert only.exercises[0]["subtype"] == "barbell_back_squat"
    assert all("subtype" not in exercise for exercise in only.exercises[1:])


@pytest.mark.parametrize(
    "weight_field",
    [
        _FakeField("weight", 4095.875, raw_value=65534),
        _FakeField("weight", 4095.875),  # decoded value only, no raw value available
        _FakeField("weight", "calculating"),
        _FakeField("weight", "invalid"),
        _FakeField("weight", -1.0),
        _FakeField("weight", float("nan")),
        _FakeField("weight", (60.0, 70.0)),  # malformed array weight
    ],
)
def test_parse_fit_set_weight_sentinels_are_dropped(
    _patch_fitparse: dict[str, list[_FakeMessage]],
    tmp_path: Path,
    weight_field: _FakeField,
) -> None:
    _patch_fitparse["session"] = [_fit_message(sport="training", total_timer_time=60)]
    _patch_fitparse["set"] = [
        _FakeMessage([_FakeField("set_type", "active"), _FakeField("repetitions", 5), weight_field])
    ]

    activity = parse_fit(tmp_path / "weights.fit")

    assert isinstance(activity, ParsedActivity)
    assert activity.sets is not None
    assert activity.sets[0].weight_kg is None
    assert activity.sets[0].repetitions == 5


def test_parse_fit_lap_phase_from_workout_step_masks_flag_bits(
    _patch_fitparse: dict[str, list[_FakeMessage]],
    tmp_path: Path,
) -> None:
    _patch_fitparse["session"] = [_fit_message(sport="running", total_timer_time=900)]
    _patch_fitparse["workout_step"] = [
        # fitparse renders raw 0x8000 (`selected` + index 0) as a flag name; the raw value
        # is authoritative.
        _FakeMessage([_FakeField("message_index", "selected", 0x8000), _FakeField("intensity", 5)]),
        _FakeMessage([_FakeField("message_index", 1, 1), _FakeField("intensity", "rest")]),
        # A repeat step carries no intensity and must not shift later step indices.
        _FakeMessage([_FakeField("message_index", 2, 2)]),
    ]
    _patch_fitparse["lap"] = [
        _FakeMessage(
            [
                _FakeField("total_timer_time", 300.0),
                _FakeField("avg_power", 300),
                _FakeField("intensity", "active"),
                _FakeField("wkt_step_index", "selected", 0x8000),
            ]
        ),
        _FakeMessage(
            [
                _FakeField("total_timer_time", 120.0),
                _FakeField("intensity", "active"),
                _FakeField("wkt_step_index", 1, 1),
            ]
        ),
        # Links to a step without intensity: the lap's own label stands.
        _FakeMessage(
            [
                _FakeField("total_timer_time", 300.0),
                _FakeField("avg_power", 310),
                _FakeField("intensity", "active"),
                _FakeField("wkt_step_index", 2, 2),
            ]
        ),
        # Invalid 0xFFFF index links to nothing.
        _FakeMessage(
            [
                _FakeField("total_timer_time", 60.0),
                _FakeField("wkt_step_index", None, 0xFFFF),
                _FakeField("intensity", "cooldown"),
            ]
        ),
    ]

    activity = parse_fit(tmp_path / "steps.fit")

    assert isinstance(activity, ParsedActivity)
    assert activity.laps is not None
    assert [lap.intensity for lap in activity.laps] == ["interval", "rest", "active", "cooldown"]
    assert [lap.wkt_step_index for lap in activity.laps] == [0, 1, 2, None]
    assert activity.interval_summary is not None
    assert activity.interval_summary["work_lap_count"] == 1


@pytest.mark.parametrize("run_intensity", ["active", "interval"])
def test_parse_fit_multisport_interval_summary_identifies_a_unique_session(
    _patch_fitparse: dict[str, list[_FakeMessage]],
    tmp_path: Path,
    run_intensity: str,
) -> None:
    start = datetime(2026, 7, 20, 6, 0, tzinfo=UTC)
    _patch_fitparse["session"] = [
        _fit_message(
            sport="cycling",
            start_time=start,
            total_elapsed_time=900.0,
            first_lap_index=0,
            num_laps=3,
        ),
        _fit_message(
            sport="running",
            start_time=start + timedelta(minutes=15),
            total_elapsed_time=600.0,
            first_lap_index=3,
            num_laps=2,
        ),
    ]
    _patch_fitparse["lap"] = [
        _fit_message(message_index=0, total_timer_time=300.0, avg_power=150, intensity="warmup"),
        _fit_message(message_index=1, total_timer_time=300.0, avg_power=320, intensity=5),
        _fit_message(message_index=2, total_timer_time=300.0, avg_power=140, intensity="recovery"),
        _fit_message(message_index=3, total_timer_time=300.0, intensity=run_intensity),
        _fit_message(message_index=4, total_timer_time=300.0, intensity=run_intensity),
    ]

    activity = parse_fit(tmp_path / "brick.fit")

    assert isinstance(activity, ParsedActivity)
    assert activity.sport == "running"
    if run_intensity == "interval":
        assert activity.interval_summary is None
        return
    assert activity.interval_summary is not None
    assert activity.interval_summary["session_number"] == 1
    assert activity.interval_summary["session_sport"] == "cycling"
    assert activity.interval_summary["total_laps"] == 3
    assert activity.interval_summary["work_lap_count"] == 1
    assert activity.interval_summary["work_avg_power_watts"] == 320


def test_parse_fit_mixed_lap_indices_fall_back_to_session_timestamps(
    _patch_fitparse: dict[str, list[_FakeMessage]],
    tmp_path: Path,
) -> None:
    start = datetime(2026, 7, 20, 6, tzinfo=UTC)
    _patch_fitparse["session"] = [
        _fit_message(start_time=start, total_elapsed_time=900, first_lap_index=1, num_laps=3),
        _fit_message(
            start_time=start + timedelta(seconds=900),
            total_elapsed_time=600,
            first_lap_index=4,
            num_laps=2,
        ),
    ]
    # The first lap in session two has no index. Its position (3) collides with
    # the last index of session one, even though the laps are in timestamp order.
    _patch_fitparse["lap"] = [
        _fit_message(
            message_index=index,
            start_time=start + timedelta(seconds=300 * position),
            total_timer_time=300,
            intensity=intensity,
        )
        for position, (index, intensity) in enumerate(
            [(1, "warmup"), (2, "interval"), (3, "recovery"), (None, "active"), (5, "active")]
        )
    ]
    activity = parse_fit(tmp_path / "mixed-indices.fit")
    assert isinstance(activity, ParsedActivity)
    assert activity.interval_summary is not None
    assert activity.interval_summary["total_laps"] == 3


@pytest.mark.parametrize("terminal_duration", [0, 30, None])
def test_parse_fit_timestamp_partition_ignores_only_known_zero_terminal_laps(
    _patch_fitparse: dict[str, list[_FakeMessage]],
    tmp_path: Path,
    terminal_duration: int | None,
) -> None:
    start = datetime(2026, 7, 20, 6, tzinfo=UTC)
    _patch_fitparse["session"] = [
        _fit_message(start_time=start, total_elapsed_time=600),
        _fit_message(start_time=start + timedelta(seconds=600), total_elapsed_time=300),
    ]
    _patch_fitparse["lap"] = [
        _fit_message(start_time=start, total_timer_time=300, intensity="interval"),
        _fit_message(
            start_time=start + timedelta(seconds=300), total_timer_time=300, intensity="recovery"
        ),
        _fit_message(
            start_time=start + timedelta(seconds=600), total_timer_time=300, intensity="active"
        ),
        _fit_message(
            start_time=start + timedelta(seconds=900),
            total_timer_time=terminal_duration,
            lap_trigger="session_end",
        ),
    ]

    activity = parse_fit(tmp_path / "terminal-lap.fit")
    assert isinstance(activity, ParsedActivity)
    assert activity.laps is not None and len(activity.laps) == 4
    if terminal_duration == 0:
        assert activity.interval_summary is not None
        assert activity.interval_summary["total_laps"] == 2
    else:
        assert activity.interval_summary is None


def test_parse_fit_multisport_with_ambiguous_lap_ownership_has_no_interval_summary(
    _patch_fitparse: dict[str, list[_FakeMessage]],
    tmp_path: Path,
) -> None:
    # Two sessions without lap ranges or timestamps cannot attribute laps, so mixing a
    # bike interval with a run's laps into one summary is refused.
    _patch_fitparse["session"] = [
        _fit_message(sport="cycling", total_timer_time=900),
        _fit_message(sport="running", total_timer_time=600),
    ]
    _patch_fitparse["lap"] = [
        _fit_message(total_timer_time=300.0, avg_power=320, intensity=5),
        _fit_message(total_timer_time=300.0, intensity="recovery"),
        _fit_message(total_timer_time=300.0, intensity=5),
    ]

    activity = parse_fit(tmp_path / "ambiguous.fit")

    assert isinstance(activity, ParsedActivity)
    assert activity.laps is not None
    assert activity.interval_summary is None


@pytest.mark.parametrize("intensity", ["interval", None])
def test_parse_fit_positional_step_fallback_never_displaces_an_indexed_step(
    _patch_fitparse: dict[str, list[_FakeMessage]],
    tmp_path: Path,
    intensity: str | None,
) -> None:
    _patch_fitparse["session"] = [_fit_message(sport="running", total_timer_time=600)]
    _patch_fitparse["workout_step"] = [
        _fit_message(message_index=1, intensity=intensity),
        # Position 1 is explicitly owned, even if its phase is unknown.
        _fit_message(intensity="rest"),
        # Position 2 has no explicit owner and is a valid fallback.
        _fit_message(intensity="recovery"),
    ]
    _patch_fitparse["lap"] = [
        _fit_message(total_timer_time=300.0, intensity="active", wkt_step_index=1),
        _fit_message(total_timer_time=300.0, intensity="active", wkt_step_index=2),
    ]

    activity = parse_fit(tmp_path / "collide.fit")

    assert isinstance(activity, ParsedActivity)
    assert activity.laps is not None
    assert [lap.intensity for lap in activity.laps] == [intensity or "active", "recovery"]


@pytest.mark.parametrize("elapsed", [None, 120])
def test_parse_fit_does_not_score_record_hr_when_timer_coverage_is_ambiguous(
    _patch_fitparse: dict[str, list[_FakeMessage]], tmp_path: Path, elapsed: int | None
) -> None:
    start = datetime(2026, 7, 12, 10, tzinfo=UTC)
    _patch_fitparse["session"] = [
        _fit_message(
            sport="hiking", start_time=start, total_timer_time=60, total_elapsed_time=elapsed
        )
    ]
    _patch_fitparse["record"] = [
        _fit_message(timestamp=start + timedelta(seconds=second), heart_rate=150)
        for second in range(61)
    ]
    activity = parse_fit(tmp_path / "hike.fit")
    assert isinstance(activity, ParsedActivity)
    assert activity.avg_hr_bpm is None
    assert activity.avg_hr_source is None


def test_parse_fit_excludes_out_of_window_record_hr_from_average(
    _patch_fitparse: dict[str, list[_FakeMessage]], tmp_path: Path
) -> None:
    start = datetime(2026, 7, 12, 10, tzinfo=UTC)
    _patch_fitparse["session"] = [
        _fit_message(sport="hiking", start_time=start, total_timer_time=60, total_elapsed_time=60)
    ]
    _patch_fitparse["record"] = [
        *[
            _fit_message(timestamp=start + timedelta(seconds=second), heart_rate=200)
            for second in range(-10, 0)
        ],
        *[
            _fit_message(timestamp=start + timedelta(seconds=second), heart_rate=150)
            for second in range(61)
        ],
        *[
            _fit_message(timestamp=start + timedelta(seconds=second), heart_rate=200)
            for second in range(61, 71)
        ],
    ]
    activity = parse_fit(tmp_path / "hike.fit")
    assert isinstance(activity, ParsedActivity)
    assert activity.avg_hr_bpm == 150
    assert activity.avg_hr_source == "fit_1hz_records"


def test_parse_fit_does_not_score_record_hr_without_session_start_time(
    _patch_fitparse: dict[str, list[_FakeMessage]], tmp_path: Path
) -> None:
    start = datetime(2026, 7, 12, 10, tzinfo=UTC)
    _patch_fitparse["session"] = [
        _fit_message(sport="hiking", total_timer_time=60, total_elapsed_time=60)
    ]
    _patch_fitparse["record"] = [
        _fit_message(timestamp=start + timedelta(seconds=second), heart_rate=150)
        for second in range(61)
    ]
    activity = parse_fit(tmp_path / "hike.fit")
    assert isinstance(activity, ParsedActivity)
    assert activity.avg_hr_bpm is None
    assert activity.avg_hr_source is None
