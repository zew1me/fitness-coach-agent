from __future__ import annotations

import importlib.util
import sys
from datetime import date
from hashlib import sha256
from pathlib import Path

from backend.engine.gpx_parser import ParsedActivity, parse_fit

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
_ASSETS_DIR = _REPO_ROOT / "evals" / "assets" / "replay-v1"
_GENERATOR_PATH = _REPO_ROOT / "scripts" / "generate-eval-replay-v1-assets.py"
_SCENARIO_11_PATH = (
    _REPO_ROOT / "evals" / "scenarios" / "replay-v1" / "11-process-overlapping-fit.yaml"
)


def test_replay_v1_fit_assets_parse_as_distinct_cycling_activities() -> None:
    expected = {
        "ride-exact-duplicate.fit": (date(2026, 11, 19), 3600, 30_000.0, 200),
        "ride-overlapping-second-device.fit": (date(2026, 11, 19), 3480, 29_400.0, 196),
        "ride-new-session.fit": (date(2026, 11, 20), 2700, 23_000.0, 185),
    }
    hashes: dict[str, str] = {}
    for filename, (exp_date, exp_dur, exp_dist, exp_power) in expected.items():
        path = _ASSETS_DIR / filename
        assert path.is_file(), f"missing asset {path}"
        hashes[filename] = sha256(path.read_bytes()).hexdigest()
        parsed = parse_fit(path)
        assert isinstance(parsed, ParsedActivity), f"{filename} did not parse as activity"
        assert parsed.sport == "cycling"
        assert parsed.activity_date == exp_date
        assert parsed.utc_offset_seconds == -28800
        assert parsed.duration_seconds == exp_dur
        assert parsed.distance_meters == exp_dist
        assert parsed.avg_power_watts == exp_power

    assert len(set(hashes.values())) == 3
    scenario_text = _SCENARIO_11_PATH.read_text(encoding="utf-8")
    assert f'content_hash: "{hashes["ride-exact-duplicate.fit"]}"' in scenario_text


def test_replay_v1_riduck_png_is_valid_png() -> None:
    png_path = _ASSETS_DIR / "riduck-training-balance.png"
    assert png_path.is_file()
    data = png_path.read_bytes()
    assert data.startswith(b"\x89PNG\r\n\x1a\n")
    assert b"IEND" in data[-16:]


def test_replay_v1_assets_match_generator_byte_for_byte(tmp_path: Path) -> None:
    spec = importlib.util.spec_from_file_location("gen_replay_assets", _GENERATOR_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
        module.main(tmp_path)
    finally:
        sys.modules.pop(spec.name, None)

    for committed in sorted(_ASSETS_DIR.iterdir()):
        generated = tmp_path / committed.name
        assert generated.is_file(), f"generator omitted {committed.name}"
        assert generated.read_bytes() == committed.read_bytes(), f"{committed.name} is stale"
