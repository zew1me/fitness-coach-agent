from datetime import UTC, datetime, timedelta, timezone, tzinfo
from pathlib import Path

import pytest

from backend.engine.gpx_parser import (
    FitLap,
    FitSet,
    ParsedActivity,
    ParsedCourse,
    parse_fit,
    parse_tcx,
)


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


def test_parse_tcx_keeps_declared_discipline_in_general_bucket(tmp_path: Path) -> None:
    path = tmp_path / "activity.tcx"
    path.write_text(
        '<TrainingCenterDatabase><Activities><Activity Sport="Soccer">'
        "<Id>2026-07-01T10:00:00Z</Id></Activity></Activities></TrainingCenterDatabase>"
    )

    activity = parse_tcx(path)

    assert isinstance(activity, ParsedActivity)
    assert activity.sport == "general"
    assert activity.declared_sport == "Soccer"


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
    ("sport", "sub_sport", "expected"),
    [
        ("training", "strength_training", "strength"),
        ("training", "yoga", "yoga"),
        ("training", "flexibility_training", "mobility"),
        ("training", "cardio_training", "cardio"),
        ("training", "generic", "general"),
        ("e_biking", None, "cycling"),
        ("kayaking", None, "rowing"),
        ("sailing", None, "general"),
    ],
)
def test_parse_fit_resolves_session_sport_and_keeps_classification_detail(
    _patch_fitparse: dict[str, list[_FakeMessage]],
    tmp_path: Path,
    sport: str,
    sub_sport: str | None,
    expected: str,
) -> None:
    _patch_fitparse["session"] = [_fit_message(sport=sport, sub_sport=sub_sport)]
    _patch_fitparse["sport"] = [_fit_message(name="My device profile")]

    activity = parse_fit(tmp_path / "activity.fit")

    assert isinstance(activity, ParsedActivity)
    assert activity.sport == expected
    assert activity.declared_sport == sport
    assert activity.sub_sport == sub_sport
    assert activity.device_profile_name == "My device profile"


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
    activity = parse_fit(tmp_path / "activity.fit")
    assert isinstance(activity, ParsedActivity)
    assert activity.sport == "general"
    assert activity.sub_sport is None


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
        "work_durations_seconds": [300.0, 300.0],
        "work_total_distance_meters": 6300.0,
        "work_avg_power_watts": 285,
        "work_min_power_watts": 280,
        "work_max_power_watts": 290,
        "work_avg_hr_bpm": 172,
        "work_max_hr_bpm": 182,
        "recovery_durations_seconds": [120.0],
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
    assert activity.interval_summary["work_durations_seconds"] == [240.0, 240.0]
    assert activity.interval_summary["recovery_durations_seconds"] == [90.0]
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
        "category": ["bench_press"],
        "category_subtype": ["barbell_bench_press"],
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
    assert activity.sets[2].category == ["pull_up"]
    assert activity.sets[2].category_subtype == ["pull_up"]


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
