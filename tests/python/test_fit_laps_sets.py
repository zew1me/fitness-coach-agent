"""End-to-end binary FIT tests for lap, strength set, and interval extraction (#623)."""

from __future__ import annotations

import io
import struct
import zipfile
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient

import api.index as api_index
from backend.engine.gpx_parser import (
    MAX_SERIALIZED_FIT_LAPS,
    MAX_SERIALIZED_FIT_SETS,
    FitLap,
    FitSet,
    ParsedActivity,
    ParsedCourse,
    parse_fit,
)
from backend.models.athlete import AthleteProfile
from backend.models.auth import UserContext
from backend.models.training import Activity
from backend.repos.supabase_repo import RecordNotFoundError

FIT_EPOCH = datetime(1989, 12, 31, 0, 0, 0, tzinfo=UTC)

# FIT base types (little-endian)
_ENUM = 0x00
_UINT8 = 0x02
_STRING = 0x07
_UINT16 = 0x84
_UINT32 = 0x86


def _fit_crc(data: bytes) -> int:
    crc_table = (
        0x0000,
        0xCC01,
        0xD801,
        0x1400,
        0xF001,
        0x3C00,
        0x2800,
        0xE401,
        0xA001,
        0x6C00,
        0x7800,
        0xB401,
        0x5000,
        0x9C01,
        0x8801,
        0x4400,
    )
    crc = 0
    for byte in data:
        tmp = crc_table[crc & 0xF]
        crc = (crc >> 4) & 0x0FFF
        crc = crc ^ tmp ^ crc_table[byte & 0xF]
        tmp = crc_table[crc & 0xF]
        crc = (crc >> 4) & 0x0FFF
        crc = crc ^ tmp ^ crc_table[(byte >> 4) & 0xF]
    return crc


def _fit_ts(dt: datetime) -> int:
    return int((dt.astimezone(UTC) - FIT_EPOCH).total_seconds())


def _fit_def(local_num: int, global_msg: int, fields: list[tuple[int, int, int]]) -> bytes:
    header = 0x40 | (local_num & 0x0F)
    body = bytearray(struct.pack("<BBBHB", header, 0, 0, global_msg, len(fields)))
    for field_num, size, base_type in fields:
        body.extend((field_num, size, base_type))
    return bytes(body)


def _wrap_fit(payload: bytes) -> bytes:
    header_body = struct.pack("<BBHI4s", 14, 0x20, 2130, len(payload), b".FIT")
    header = header_body + struct.pack("<H", _fit_crc(header_body))
    file_wo_crc = header + payload
    return file_wo_crc + struct.pack("<H", _fit_crc(file_wo_crc))


def _build_interval_ride_fit(start: datetime | None = None) -> bytes:
    """Build a valid binary FIT file: warmup + 3x5m interval + 2x2m recovery + cooldown."""
    start = start or datetime(2026, 7, 12, 14, 0, 0, tzinfo=UTC)
    start_ts = _fit_ts(start)
    total_s = 600 + 3 * 300 + 2 * 120 + 600  # 2340s
    end_ts = start_ts + total_s

    payload = bytearray()

    # Local 0: file_id (global 0) -> type=4 (activity)
    payload.extend(_fit_def(0, 0, [(0, 1, _ENUM), (1, 2, _UINT16), (4, 4, _UINT32)]))
    payload.extend(struct.pack("<BBHI", 0, 4, 1, start_ts))

    # Local 1: lap (global 19)
    # 2=start_time, 7=total_elapsed_time(ms), 8=total_timer_time(ms), 9=total_distance(cm),
    # 15=avg_hr, 16=max_hr, 17=avg_cadence, 19=avg_power, 21=total_ascent, 23=intensity,
    # 24=lap_trigger, 25=sport, 33=normalized_power, 39=sub_sport
    lap_fields = [
        (2, 4, _UINT32),
        (7, 4, _UINT32),
        (8, 4, _UINT32),
        (9, 4, _UINT32),
        (15, 1, _UINT8),
        (16, 1, _UINT8),
        (17, 1, _UINT8),
        (19, 2, _UINT16),
        (21, 2, _UINT16),
        (23, 1, _ENUM),
        (24, 1, _ENUM),
        (25, 1, _ENUM),
        (33, 2, _UINT16),
        (39, 1, _ENUM),
    ]
    payload.extend(_fit_def(1, 19, lap_fields))

    # (duration_s, dist_m, avg_hr, max_hr, cad, avg_p, ascent, intensity, trigger, np)
    lap_specs = [
        (600, 4800, 130, 140, 86, 155, 25, 2, 1, 160),  # warmup
        (300, 3200, 170, 178, 94, 290, 20, 5, 1, 295),  # interval 1
        (120, 800, 144, 158, 82, 130, 5, 4, 1, 134),  # recovery 1
        (300, 3150, 174, 181, 93, 285, 20, 5, 1, 289),  # interval 2
        (120, 800, 146, 160, 80, 128, 5, 4, 1, 132),  # recovery 2
        (300, 3100, 177, 184, 92, 280, 20, 5, 1, 284),  # interval 3
        (600, 4500, 136, 152, 85, 145, 15, 3, 7, 148),  # cooldown
    ]
    cursor = start_ts
    for dur, dist, hr, max_hr, cad, pwr, ascent, intensity, trigger, npwr in lap_specs:
        payload.extend(
            struct.pack(
                "<BIIIIBBBHHBBBHB",
                1,
                cursor,
                dur * 1000,
                dur * 1000,
                dist * 100,
                hr,
                max_hr,
                cad,
                pwr,
                ascent,
                intensity,
                trigger,
                2,  # cycling
                npwr,
                7,  # road
            )
        )
        cursor += dur

    # Local 2: session (global 18)
    session_fields = [
        (253, 4, _UINT32),
        (2, 4, _UINT32),
        (5, 1, _ENUM),
        (6, 1, _ENUM),
        (7, 4, _UINT32),
        (8, 4, _UINT32),
        (9, 4, _UINT32),
        (16, 1, _UINT8),
        (17, 1, _UINT8),
        (20, 2, _UINT16),
    ]
    session_fields.append((34, 2, _UINT16))  # normalized_power
    payload.extend(_fit_def(2, 18, session_fields))
    payload.extend(
        struct.pack(
            "<BIIBBIIIBBHH",
            2,
            end_ts,
            start_ts,
            2,  # cycling
            7,  # road
            total_s * 1000,
            total_s * 1000,
            20350 * 100,
            154,
            184,
            215,
            240,
        )
    )

    return _wrap_fit(bytes(payload))


def _build_strength_fit() -> bytes:
    """Build a valid binary FIT strength workout with active + rest `set` messages."""
    start = datetime(2026, 7, 13, 17, 0, 0, tzinfo=UTC)
    start_ts = _fit_ts(start)
    end_ts = start_ts + 1800

    payload = bytearray()

    # Local 0: file_id (global 0) -> type=4 (activity)
    payload.extend(_fit_def(0, 0, [(0, 1, _ENUM), (1, 2, _UINT16), (4, 4, _UINT32)]))
    payload.extend(struct.pack("<BBHI", 0, 4, 1, start_ts))

    # Local 1: set (global 225)
    # 0=duration(ms), 3=repetitions, 4=weight(kg*16), 5=set_type, 6=start_time,
    # 7=category(2x uint16), 8=category_subtype(2x uint16), 9=weight_display_unit
    set_fields = [
        (0, 4, _UINT32),
        (3, 2, _UINT16),
        (4, 2, _UINT16),
        (5, 1, _UINT8),
        (6, 4, _UINT32),
        (7, 4, _UINT16),
        (8, 4, _UINT16),
        (9, 2, _UINT16),
    ]
    payload.extend(_fit_def(1, 225, set_fields))

    # Set 1: active barbell bench press — 10 reps @ 60.5 kg (968 / 16)
    payload.extend(
        struct.pack("<BIHHBIHHHHH", 1, 45_000, 10, 968, 1, start_ts, 0, 65534, 1, 65535, 1)
    )
    # Set 2: rest — reps invalid (65535), weight calculating sentinel (65534)
    payload.extend(
        struct.pack(
            "<BIHHBIHHHHH", 1, 90_000, 65535, 65534, 0, start_ts + 45, 65535, 65535, 65535, 65535, 1
        )
    )
    # Set 3: active barbell back squat (cat 28, subtype 6) — 5 reps @ 100.0 kg, lb display
    payload.extend(
        struct.pack("<BIHHBIHHHHH", 1, 50_000, 5, 1600, 1, start_ts + 135, 28, 65534, 6, 65535, 2)
    )
    # Set 4: active bodyweight pull-up (cat 21) — 8 reps @ 0.0 kg
    payload.extend(
        struct.pack("<BIHHBIHHHHH", 1, 30_000, 8, 0, 1, start_ts + 275, 21, 65534, 65535, 65535, 1)
    )

    # Local 2: session (global 18) -> sport=10 (training), sub_sport=20 (strength_training)
    session_fields = [
        (253, 4, _UINT32),
        (2, 4, _UINT32),
        (5, 1, _ENUM),
        (6, 1, _ENUM),
        (7, 4, _UINT32),
        (8, 4, _UINT32),
    ]
    payload.extend(_fit_def(2, 18, session_fields))
    payload.extend(struct.pack("<BIIBBII", 2, end_ts, start_ts, 10, 20, 1_800_000, 1_800_000))

    return _wrap_fit(bytes(payload))


def _build_single_lap_steady_fit() -> bytes:
    """Build a valid binary FIT file with one steady lap and no sets."""
    start = datetime(2026, 7, 14, 7, 30, 0, tzinfo=UTC)
    start_ts = _fit_ts(start)
    end_ts = start_ts + 3600

    payload = bytearray()
    payload.extend(_fit_def(0, 0, [(0, 1, _ENUM), (1, 2, _UINT16), (4, 4, _UINT32)]))
    payload.extend(struct.pack("<BBHI", 0, 4, 1, start_ts))

    lap_fields = [
        (2, 4, _UINT32),
        (7, 4, _UINT32),
        (8, 4, _UINT32),
        (9, 4, _UINT32),
        (19, 2, _UINT16),
        (23, 1, _ENUM),
        (24, 1, _ENUM),
    ]
    payload.extend(_fit_def(1, 19, lap_fields))
    payload.extend(
        struct.pack("<BIIIIHBB", 1, start_ts, 3_600_000, 3_600_000, 30_000 * 100, 200, 0, 7)
    )

    session_fields = [
        (253, 4, _UINT32),
        (2, 4, _UINT32),
        (5, 1, _ENUM),
        (7, 4, _UINT32),
        (8, 4, _UINT32),
        (9, 4, _UINT32),
    ]
    payload.extend(_fit_def(2, 18, session_fields))
    payload.extend(
        struct.pack("<BIIBIII", 2, end_ts, start_ts, 2, 3_600_000, 3_600_000, 30_000 * 100)
    )
    return _wrap_fit(bytes(payload))


def _build_course_fit() -> bytes:
    """Build a valid binary FIT course file (no session message)."""
    start = datetime(2026, 7, 15, 6, 0, 0, tzinfo=UTC)
    start_ts = _fit_ts(start)

    payload = bytearray()
    # file_id type=6 (course)
    payload.extend(_fit_def(0, 0, [(0, 1, _ENUM), (1, 2, _UINT16), (4, 4, _UINT32)]))
    payload.extend(struct.pack("<BBHI", 0, 6, 1, start_ts))

    # course (global 31): 4=sport(enum), 5=name(string 16)
    payload.extend(_fit_def(1, 31, [(4, 1, _ENUM), (5, 16, _STRING)]))
    name_bytes = b"Alpine Climb".ljust(16, b"\x00")
    payload.extend(struct.pack("<BB16s", 1, 2, name_bytes))

    # lap (global 19): 9=total_distance, 21=total_ascent
    payload.extend(_fit_def(2, 19, [(9, 4, _UINT32), (21, 2, _UINT16)]))
    payload.extend(struct.pack("<BIH", 2, 45_000 * 100, 1250))

    return _wrap_fit(bytes(payload))


class _InMemoryActivityRepo:
    def __init__(self) -> None:
        self.activities: list[Activity] = []

    async def create_activity(
        self, activity: Activity, *, content_hash: str | None = None
    ) -> Activity:
        del content_hash
        saved = activity.model_copy(update={"id": f"activity-{len(self.activities) + 1}"})
        self.activities.append(saved)
        return saved

    async def list_activities(
        self,
        user_id: str,
        *,
        sport: str | None = None,
        since: Any = None,
        limit: int = 50,
        exclude_sources=None,
    ) -> list[Activity]:
        del since
        rows = [a for a in self.activities if a.user_id == user_id]
        if sport is not None:
            rows = [a for a in rows if a.sport == sport]
        return rows[:limit]

    async def get_active_plan(self, user_id: str) -> None:
        del user_id

    async def get_sport_threshold_on_or_before(
        self, user_id: str, sport: str, on_date: date
    ) -> None:
        del user_id, sport, on_date

    async def get_athlete_profile(self, user_id: str) -> AthleteProfile:
        raise RecordNotFoundError(user_id)


def _override_user() -> Any:
    user = UserContext(
        user_id="athlete-fit-623",
        scopes=["activities:write", "activities:read"],
        client_id="test-client",
        grant_id="grant-623",
    )
    api_index.app.dependency_overrides[api_index.require_user_context] = lambda: user

    def restore() -> None:
        api_index.app.dependency_overrides.pop(api_index.require_user_context, None)

    return restore


def test_binary_interval_ride_fit_parses_laps_and_interval_summary(tmp_path: Path) -> None:
    path = tmp_path / "vo2_intervals.fit"
    path.write_bytes(_build_interval_ride_fit())

    parsed = parse_fit(path)

    assert isinstance(parsed, ParsedActivity)
    assert parsed.sport == "cycling"
    assert parsed.sets is None
    assert parsed.laps is not None
    assert len(parsed.laps) == 7
    assert [lap.intensity for lap in parsed.laps] == [
        "warmup",
        "interval",
        "recovery",
        "interval",
        "recovery",
        "interval",
        "cooldown",
    ]
    assert parsed.laps[1].avg_power_watts == 290
    assert parsed.laps[1].normalized_power_watts == 295
    assert parsed.laps[1].avg_cadence_rpm == 94
    assert parsed.laps[1].sub_sport == "road"
    assert parsed.interval_summary == {
        "total_laps": 7,
        "work_lap_count": 3,
        "recovery_lap_count": 2,
        "warmup_lap_count": 1,
        "cooldown_lap_count": 1,
        "work_total_duration_seconds": 900.0,
        "work_duration_laps_counted": 3,
        "work_total_distance_meters": 9450.0,
        "work_avg_power_watts": 285,
        "work_min_power_watts": 280,
        "work_max_power_watts": 290,
        "work_avg_hr_bpm": 174,
        "work_max_hr_bpm": 184,
        "recovery_total_duration_seconds": 240.0,
        "recovery_duration_laps_counted": 2,
    }


def test_binary_strength_fit_parses_sets_weights_and_exercise_names(tmp_path: Path) -> None:
    path = tmp_path / "strength.fit"
    path.write_bytes(_build_strength_fit())

    parsed = parse_fit(path)

    assert isinstance(parsed, ParsedActivity)
    assert parsed.sport == "strength"
    assert parsed.declared_sport == "training"
    assert parsed.sub_sport == "strength_training"
    assert parsed.laps is None
    assert parsed.interval_summary is None
    assert parsed.sets is not None
    assert len(parsed.sets) == 4

    bench, rest, squat, pullup = parsed.sets
    assert bench.set_index == 1
    assert bench.set_type == "active"
    assert bench.repetitions == 10
    assert bench.weight_kg == 60.5
    assert bench.weight_display_unit == "kilogram"
    assert bench.duration_seconds == 45.0
    assert bench.exercises == [
        {
            "category": "bench_press",
            "category_id": 0,
            "subtype": "barbell_bench_press",
            "subtype_id": 1,
        }
    ]

    # Rest set filters out Garmin's 65534 (`calculating`) weight sentinel and invalid reps.
    assert rest.set_index == 2
    assert rest.set_type == "rest"
    assert rest.repetitions is None
    assert rest.weight_kg is None
    assert rest.exercises is None
    assert rest.duration_seconds == 90.0

    assert squat.set_index == 3
    assert squat.repetitions == 5
    assert squat.weight_kg == 100.0
    assert squat.weight_display_unit == "pound"
    assert squat.exercises == [
        {"category": "squat", "category_id": 28, "subtype": "barbell_back_squat", "subtype_id": 6}
    ]

    assert pullup.set_index == 4
    assert pullup.repetitions == 8
    assert pullup.weight_kg == 0.0
    assert pullup.exercises == [{"category": "pull_up", "category_id": 21}]


def test_binary_single_lap_steady_fit_has_lap_and_no_interval_summary(tmp_path: Path) -> None:
    path = tmp_path / "steady.fit"
    path.write_bytes(_build_single_lap_steady_fit())

    parsed = parse_fit(path)

    assert isinstance(parsed, ParsedActivity)
    assert parsed.laps is not None
    assert len(parsed.laps) == 1
    assert parsed.laps[0].avg_power_watts == 200
    assert parsed.laps[0].lap_trigger == "session_end"
    assert parsed.sets is None
    assert parsed.interval_summary is None


def test_binary_course_fit_still_returns_parsed_course(tmp_path: Path) -> None:
    path = tmp_path / "alpine_climb.fit"
    path.write_bytes(_build_course_fit())

    parsed = parse_fit(path)

    assert isinstance(parsed, ParsedCourse)
    assert parsed.sport == "cycling"
    assert parsed.name == "Alpine Climb"
    assert parsed.profile.distance_meters == 45_000.0
    assert parsed.profile.elevation_gain_meters == 1250.0


def _build_zip_bytes(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, content in entries.items():
            archive.writestr(name, content)
    return buf.getvalue()


@pytest.mark.asyncio
async def test_single_and_zip_uploads_persist_and_expose_fit_laps_and_sets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_repo = _InMemoryActivityRepo()
    monkeypatch.setattr(api_index, "repo", fake_repo)
    restore_user = _override_user()

    objects = {
        "users/athlete-fit-623/intervals.fit": _build_interval_ride_fit(),
        "users/athlete-fit-623/bundle.zip": _build_zip_bytes(
            {
                "strength.fit": _build_strength_fit(),
                "steady.fit": _build_single_lap_steady_fit(),
            }
        ),
    }

    async def fake_download(*, user_id: str, object_key: str) -> bytes:
        assert user_id == "athlete-fit-623"
        return objects[object_key]

    monkeypatch.setattr(api_index.r2_service, "download_file_bytes", fake_download)

    try:
        transport = ASGITransport(app=api_index.app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            single_resp = await client.post(
                "/api/engine/process-uploaded-file",
                json={
                    "content_type": "application/vnd.garmin.fit",
                    "filename": "intervals.fit",
                    "object_key": "users/athlete-fit-623/intervals.fit",
                    "public_url": None,
                },
            )
            zip_resp = await client.post(
                "/api/engine/process-uploaded-zip",
                json={
                    "content_type": "application/zip",
                    "filename": "bundle.zip",
                    "object_key": "users/athlete-fit-623/bundle.zip",
                    "public_url": None,
                },
            )
            recent_resp = await client.post(
                "/api/engine/get-recent-activities",
                json={"limit": 10},
            )
    finally:
        restore_user()

    assert single_resp.status_code == 200
    single_act = single_resp.json()["activity"]
    assert len(single_act["raw_extraction"]["laps"]) == 7
    assert single_act["raw_extraction"]["interval_summary"]["work_lap_count"] == 3
    assert single_act["raw_extraction"]["interval_summary"]["work_avg_power_watts"] == 285
    assert "sets" not in single_act["raw_extraction"]
    assert single_act["activity_summary"]["session"]["lap_count"] == 7
    assert single_act["activity_summary"]["session"]["interval_summary"]["work_lap_count"] == 3

    assert zip_resp.status_code == 200
    strength_act, steady_act = (entry["activity"] for entry in zip_resp.json()["processed"])
    assert strength_act["sport"] == "strength"
    assert len(strength_act["raw_extraction"]["sets"]) == 4
    assert strength_act["raw_extraction"]["sets"][0]["exercises"] == [
        {
            "category": "bench_press",
            "category_id": 0,
            "subtype": "barbell_bench_press",
            "subtype_id": 1,
        }
    ]
    assert strength_act["raw_extraction"]["sets"][0]["weight_kg"] == 60.5
    assert "weight_kg" not in strength_act["raw_extraction"]["sets"][1]
    # Three working sets plus Garmin's interleaved rest set, counted apart.
    assert strength_act["activity_summary"]["session"]["set_count"] == 3
    assert strength_act["activity_summary"]["session"]["rest_set_count"] == 1
    assert strength_act["raw_extraction"]["working_set_count"] == 3
    assert strength_act["raw_extraction"]["rest_set_count"] == 1
    # fitparse yields naive UTC timestamps; they are serialized with an explicit offset.
    assert strength_act["raw_extraction"]["sets"][0]["start_time"].endswith("+00:00")

    assert len(steady_act["raw_extraction"]["laps"]) == 1
    assert "interval_summary" not in steady_act["raw_extraction"]
    assert "sets" not in steady_act["raw_extraction"]
    assert steady_act["activity_summary"]["session"]["lap_count"] == 1
    assert "interval_summary" not in steady_act["activity_summary"]["session"]

    # Coach reads via get-recent-activities receive full laps, sets, and interval summaries.
    assert recent_resp.status_code == 200
    recent = recent_resp.json()["activities"]
    assert len(recent) == 3
    assert recent[0]["raw_extraction"]["interval_summary"]["work_lap_count"] == 3
    assert recent[1]["raw_extraction"]["sets"][2]["exercises"][0]["subtype"] == "barbell_back_squat"
    assert len(recent[2]["raw_extraction"]["laps"]) == 1


def test_raw_extraction_caps_serialized_laps_and_sets(monkeypatch: pytest.MonkeyPatch) -> None:
    total_laps = MAX_SERIALIZED_FIT_LAPS + 20
    total_sets = MAX_SERIALIZED_FIT_SETS + 15
    start = datetime(2026, 7, 16, 8, 0, tzinfo=UTC)
    many_laps = [
        FitLap(
            lap_index=idx + 1,
            start_time=(start + timedelta(minutes=idx)).isoformat(),
            moving_duration_seconds=60.0,
            intensity="interval" if idx % 2 == 0 else "recovery",
            avg_power_watts=260 if idx % 2 == 0 else 120,
        )
        for idx in range(total_laps)
    ]
    many_sets = [
        FitSet(set_index=idx + 1, set_type="active", repetitions=10, weight_kg=50.0)
        for idx in range(total_sets)
    ]
    parsed = ParsedActivity(
        sport="cycling",
        activity_date=start.date(),
        started_at=start,
        laps=many_laps,
        sets=many_sets,
        interval_summary={"total_laps": total_laps, "work_lap_count": total_laps // 2},
    )
    monkeypatch.setattr(api_index, "_parse_uploaded_activity_file", lambda _fmt, _bytes: parsed)

    activity = api_index._build_uploaded_activity_or_course(
        user_id="athlete-fit-623",
        filename="huge.fit",
        content_type="application/vnd.garmin.fit",
        object_key="users/athlete-fit-623/huge.fit",
        public_url=None,
        file_bytes=b"fit",
    )

    assert isinstance(activity, Activity)
    assert activity.raw_extraction is not None
    assert len(activity.raw_extraction["laps"]) == MAX_SERIALIZED_FIT_LAPS
    assert activity.raw_extraction["laps_total_count"] == total_laps
    assert activity.raw_extraction["laps_truncated"] is True
    assert len(activity.raw_extraction["sets"]) == MAX_SERIALIZED_FIT_SETS
    assert activity.raw_extraction["sets_total_count"] == total_sets
    assert activity.raw_extraction["sets_truncated"] is True
    assert activity.raw_extraction["interval_summary"]["total_laps"] == total_laps
    assert activity.activity_summary["session"]["lap_count"] == total_laps
    assert activity.activity_summary["session"]["set_count"] == total_sets


# --- Regression tests for the #623 review blockers ---------------------------


def _build_workout_linked_fit() -> bytes:
    """Binary FIT whose laps are all `active` and carry phase only via `wkt_step_index`.

    Garmin devices running a structured workout often write every lap as `active` and put
    the warmup/interval/recovery/cooldown phase on the linked `workout_step`.
    """
    start = datetime(2026, 7, 17, 6, 0, 0, tzinfo=UTC)
    start_ts = _fit_ts(start)

    payload = bytearray()
    payload.extend(_fit_def(0, 0, [(0, 1, _ENUM), (1, 2, _UINT16), (4, 4, _UINT32)]))
    payload.extend(struct.pack("<BBHI", 0, 4, 1, start_ts))

    # workout_step (global 27): 254=message_index, 7=intensity
    payload.extend(_fit_def(1, 27, [(254, 2, _UINT16), (7, 1, _ENUM)]))
    # Step 0 is written with the FIT `selected` flag bit (0x8000), which must be masked off.
    for message_index, intensity in ((0x8000, 2), (1, 5), (2, 4), (3, 3)):
        payload.extend(struct.pack("<BHB", 1, message_index, intensity))

    # lap (global 19): 254=message_index, 2=start_time, 7=elapsed, 8=timer, 19=avg_power,
    # 23=intensity, 71=wkt_step_index
    lap_fields = [
        (254, 2, _UINT16),
        (2, 4, _UINT32),
        (7, 4, _UINT32),
        (8, 4, _UINT32),
        (19, 2, _UINT16),
        (23, 1, _ENUM),
        (71, 2, _UINT16),
    ]
    payload.extend(_fit_def(2, 19, lap_fields))
    # (duration_s, power, lap intensity, wkt_step_index)
    lap_specs = [
        (600, 150, 0, 0),  # active -> warmup via step 0
        (240, 300, 0, 1),  # active -> interval
        (120, 120, 0, 2),  # active -> recovery
        (240, 310, 0, 1),  # active -> interval
        (120, 125, 0, 2),  # active -> recovery
        (240, 320, 2, 1),  # explicit lap `warmup` is never overridden by the step
        (600, 140, 0, 3),  # active -> cooldown
    ]
    cursor = start_ts
    for index, (dur, power, intensity, step) in enumerate(lap_specs):
        payload.extend(
            struct.pack(
                "<BHIIIHBH", 2, index, cursor, dur * 1000, dur * 1000, power, intensity, step
            )
        )
        cursor += dur

    payload.extend(_fit_def(3, 18, [(253, 4, _UINT32), (2, 4, _UINT32), (5, 1, _ENUM)]))
    payload.extend(struct.pack("<BIIB", 3, cursor, start_ts, 2))
    return _wrap_fit(bytes(payload))


def test_binary_fit_resolves_lap_phase_through_wkt_step_index(tmp_path: Path) -> None:
    path = tmp_path / "workout.fit"
    path.write_bytes(_build_workout_linked_fit())

    parsed = parse_fit(path)

    assert isinstance(parsed, ParsedActivity)
    assert parsed.laps is not None
    assert [lap.intensity for lap in parsed.laps] == [
        "warmup",
        "interval",
        "recovery",
        "interval",
        "recovery",
        "warmup",
        "cooldown",
    ]
    assert [lap.wkt_step_index for lap in parsed.laps] == [0, 1, 2, 1, 2, 1, 3]
    assert parsed.interval_summary is not None
    assert parsed.interval_summary["work_lap_count"] == 2
    assert parsed.interval_summary["recovery_lap_count"] == 2
    assert parsed.interval_summary["warmup_lap_count"] == 2
    assert parsed.interval_summary["work_avg_power_watts"] == 305
    assert parsed.interval_summary["recovery_total_duration_seconds"] == 240.0


def _bulky_fit_activity(index: int) -> Activity:
    """An activity at the per-activity laps/sets caps with realistic worst-case field sizes."""
    start = datetime(2026, 1, 1, 6, 0, tzinfo=UTC) + timedelta(days=index)
    laps = [_bulky_fit_lap(lap).to_dict() for lap in range(MAX_SERIALIZED_FIT_LAPS)]
    sets = [
        FitSet(
            set_index=item + 1,
            set_type="active",
            repetitions=12,
            weight_kg=102.5,
            weight_display_unit="kilogram",
            duration_seconds=45.25,
            exercises=[
                {
                    "category": "shoulder_stability",
                    "category_id": 25,
                    "subtype": "single_arm_kettlebell_overhead_press_with_rotation",
                    "subtype_id": 40000,
                }
            ]
            * 8,
            start_time=(start + timedelta(minutes=item)).isoformat(),
            wkt_step_index=item,
        ).to_dict()
        for item in range(MAX_SERIALIZED_FIT_SETS)
    ]
    activity = Activity(
        id=f"activity-{index}",
        user_id="athlete-fit-623",
        sport="cycling",
        activity_date=start.date(),
        started_at=start,
        source="upload_fit",
        raw_extraction={
            "laps": laps,
            "sets": sets,
            "interval_summary": {"total_laps": len(laps), "work_lap_count": len(laps)},
        },
    )
    return activity.model_copy(
        update={
            "activity_summary": {
                "session": {"lap_count": len(laps), "set_count": len(sets)},
            }
        }
    )


class _BulkActivityRepo:
    def __init__(self, activities: list[Activity]) -> None:
        self.activities = activities

    async def list_activities(
        self,
        user_id: str,
        *,
        sport: str | None = None,
        since: Any = None,
        limit: int = 50,
        exclude_sources=None,
    ) -> list[Activity]:
        del user_id, sport, since
        return self.activities[:limit]

    async def list_activities_between(self, user_id: str, *, start: Any, end: Any) -> list[Any]:
        del user_id, start, end
        return self.activities

    async def list_plan_workouts_between(self, user_id: str, *, start: Any, end: Any) -> list[Any]:
        del user_id, start, end
        return []

    async def get_active_plan(self, user_id: str) -> None:
        del user_id


# Vercel Functions reject responses over 4.5 MB; keep a wide safety margin below it.
_VERCEL_RESPONSE_LIMIT_BYTES = 4_500_000


@pytest.mark.asyncio
async def test_list_reads_stay_far_below_vercel_response_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    activities = [_bulky_fit_activity(index) for index in range(100)]
    monkeypatch.setattr(api_index, "repo", _BulkActivityRepo(activities))
    restore_user = _override_user()
    try:
        transport = ASGITransport(app=api_index.app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            recent_resp = await client.post(
                "/api/engine/get-recent-activities", json={"limit": 100}
            )
            calendar_resp = await client.get(
                "/api/calendar", params={"start": "2026-01-01", "end": "2026-07-01"}
            )
    finally:
        restore_user()

    # Without projection, every row would carry full laps and sets.
    unprojected = sum(len(activity.model_dump_json()) for activity in activities)
    assert unprojected > _VERCEL_RESPONSE_LIMIT_BYTES

    assert recent_resp.status_code == 200
    assert len(recent_resp.content) < _VERCEL_RESPONSE_LIMIT_BYTES // 4
    body = recent_resp.json()
    recent = body["activities"]
    assert len(recent) == 100
    for item in recent[:3]:
        assert len(item["raw_extraction"]["laps"]) == MAX_SERIALIZED_FIT_LAPS
        assert len(item["raw_extraction"]["sets"]) == MAX_SERIALIZED_FIT_SETS
    for item in recent[3:]:
        assert "laps" not in item["raw_extraction"]
        assert "sets" not in item["raw_extraction"]
        assert item["fit_structure_omitted"] == ["laps", "sets"]
        assert "fit_structure_omitted" not in item["raw_extraction"]
        # Counts and the scalar interval summary survive on every row.
        assert item["raw_extraction"]["interval_summary"]["total_laps"] == 100
        assert item["activity_summary"]["session"]["lap_count"] == 100
        assert item["activity_summary"]["session"]["set_count"] == 100
    assert "fit_structure_note" in body

    assert calendar_resp.status_code == 200
    assert len(calendar_resp.content) < _VERCEL_RESPONSE_LIMIT_BYTES // 4
    calendar_activities = calendar_resp.json()["activities"]
    assert len(calendar_activities) == 100
    assert all("laps" not in item["raw_extraction"] for item in calendar_activities)
    assert all("sets" not in item["raw_extraction"] for item in calendar_activities)


@pytest.mark.asyncio
async def test_recent_activities_without_omission_has_no_structure_note(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    activities = [_bulky_fit_activity(index) for index in range(3)]
    monkeypatch.setattr(api_index, "repo", _BulkActivityRepo(activities))
    restore_user = _override_user()
    try:
        transport = ASGITransport(app=api_index.app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            resp = await client.post("/api/engine/get-recent-activities", json={"limit": 20})
    finally:
        restore_user()

    assert resp.status_code == 200
    body = resp.json()
    assert "fit_structure_note" not in body
    assert all(len(item["raw_extraction"]["laps"]) == 100 for item in body["activities"])


def _bulky_parsed_activity() -> ParsedActivity:
    """A parsed recording at the lap/set/exercise caps with worst-case field sizes."""
    start = datetime(2026, 7, 18, 6, 0, tzinfo=UTC)
    laps = [_bulky_fit_lap(index) for index in range(MAX_SERIALIZED_FIT_LAPS)]
    exercise = {
        "category": "shoulder_stability",
        "category_id": 25,
        "subtype": "single_arm_kettlebell_overhead_press_with_rotation",
        "subtype_id": 40000,
    }
    sets = [
        FitSet(
            set_index=index + 1,
            set_type="active",
            repetitions=12,
            weight_kg=102.5,
            weight_display_unit="kilogram",
            duration_seconds=45.25,
            exercises=[exercise] * 8,
            start_time=(start + timedelta(minutes=index)).isoformat(),
            wkt_step_index=index,
        )
        for index in range(MAX_SERIALIZED_FIT_SETS)
    ]
    return ParsedActivity(
        sport="cycling",
        activity_date=start.date(),
        started_at=start,
        duration_seconds=6000,
        laps=laps,
        sets=sets,
        interval_summary={"total_laps": len(laps), "work_lap_count": len(laps)},
    )


def _bulky_fit_lap(index: int) -> FitLap:
    """One lap with every field populated at realistic worst-case widths."""
    start = datetime(2026, 7, 18, 6, 0, tzinfo=UTC)
    return FitLap(
        lap_index=index + 1,
        start_time=(start + timedelta(minutes=index)).isoformat(),
        elapsed_duration_seconds=61.25,
        moving_duration_seconds=60.75,
        distance_meters=412.3,
        elevation_gain_meters=3.4,
        avg_hr_bpm=165,
        max_hr_bpm=181,
        avg_power_watts=312,
        normalized_power_watts=318,
        avg_cadence_rpm=96,
        intensity="interval",
        lap_trigger="fitness_equipment",
        sport="cycling",
        sub_sport="indoor_cycling",
        wkt_step_index=index,
    )


@pytest.mark.asyncio
async def test_zip_upload_response_bounds_fit_structure(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_repo = _InMemoryActivityRepo()
    monkeypatch.setattr(api_index, "repo", fake_repo)
    monkeypatch.setattr(
        api_index, "_parse_uploaded_activity_file", lambda _fmt, _bytes: _bulky_parsed_activity()
    )
    member_count = api_index._ZIP_MAX_PROCESSED_MEMBERS
    archive = _build_zip_bytes(
        {f"ride-{index}.fit": f"fit-{index}".encode() for index in range(member_count)}
    )

    async def fake_download(*, user_id: str, object_key: str) -> bytes:
        del user_id, object_key
        return archive

    monkeypatch.setattr(api_index.r2_service, "download_file_bytes", fake_download)
    restore_user = _override_user()
    try:
        transport = ASGITransport(app=api_index.app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            resp = await client.post(
                "/api/engine/process-uploaded-zip",
                json={
                    "content_type": "application/zip",
                    "filename": "bulk.zip",
                    "object_key": "users/athlete-fit-623/bulk.zip",
                    "public_url": None,
                },
            )
    finally:
        restore_user()

    assert resp.status_code == 200
    # Every member is persisted in full; only the response is trimmed.
    assert len(fake_repo.activities) == member_count
    assert all(
        len((saved.raw_extraction or {})["laps"]) == MAX_SERIALIZED_FIT_LAPS
        for saved in fake_repo.activities
    )
    assert len(resp.content) < _VERCEL_RESPONSE_LIMIT_BYTES // 4
    body = resp.json()
    activities = [entry["activity"] for entry in body["processed"]]
    assert len(activities) == member_count
    for activity in activities[:3]:
        assert len(activity["raw_extraction"]["laps"]) == MAX_SERIALIZED_FIT_LAPS
        assert "fit_structure_omitted" not in activity
    for activity in activities[3:]:
        assert activity["fit_structure_omitted"] == ["laps", "sets"]
        assert activity["activity_summary"]["session"]["lap_count"] == MAX_SERIALIZED_FIT_LAPS
        assert activity["activity_summary"]["session"]["set_count"] == MAX_SERIALIZED_FIT_SETS
    assert "fit_structure_note" in body
