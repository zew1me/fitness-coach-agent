from __future__ import annotations

from datetime import date
from hashlib import sha256
from pathlib import Path

from backend.engine.gpx_parser import ParsedActivity, parse_fit

_ASSETS_DIR = Path(__file__).resolve().parent.parent.parent / "evals" / "assets" / "replay-v1"


def test_replay_v1_fit_assets_parse_as_distinct_cycling_activities() -> None:
    expected = {
        "ride-exact-duplicate.fit": (date(2026, 11, 19), 3600, 30_000.0, 200),
        "ride-overlapping-second-device.fit": (date(2026, 11, 19), 3480, 29_400.0, 196),
        "ride-new-session.fit": (date(2026, 11, 20), 2700, 23_000.0, 185),
    }
    hashes: set[str] = set()
    for filename, (exp_date, exp_dur, exp_dist, exp_power) in expected.items():
        path = _ASSETS_DIR / filename
        assert path.is_file(), f"missing asset {path}"
        hashes.add(sha256(path.read_bytes()).hexdigest())
        parsed = parse_fit(path)
        assert isinstance(parsed, ParsedActivity), f"{filename} did not parse as activity"
        assert parsed.sport == "cycling"
        assert parsed.activity_date == exp_date
        assert parsed.duration_seconds == exp_dur
        assert parsed.distance_meters == exp_dist
        assert parsed.avg_power_watts == exp_power

    assert len(hashes) == 3


def test_replay_v1_riduck_png_is_valid_png() -> None:
    png_path = _ASSETS_DIR / "riduck-training-balance.png"
    assert png_path.is_file()
    data = png_path.read_bytes()
    assert data.startswith(b"\x89PNG\r\n\x1a\n")
    assert b"IEND" in data[-16:]
