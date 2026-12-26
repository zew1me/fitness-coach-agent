"""Generate deterministic synthetic FIT and PNG assets for Replay Set v1 (#613, #700)."""

from __future__ import annotations

import math
import struct
import zlib
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

FIT_EPOCH = datetime(1989, 12, 31, 0, 0, 0, tzinfo=UTC)
_ASSETS_DIR = Path(__file__).resolve().parent.parent / "evals" / "assets" / "replay-v1"

# FIT base type identifiers (little-endian)
_ENUM = 0x00
_UINT8 = 0x02
_UINT16 = 0x84
_UINT32 = 0x86

_BASE_SIZES = {
    _ENUM: 1,
    _UINT8: 1,
    _UINT16: 2,
    _UINT32: 4,
}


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


def _fit_timestamp(dt: datetime) -> int:
    return int((dt.astimezone(UTC) - FIT_EPOCH).total_seconds())


def _fit_definition(local_num: int, global_msg: int, fields: list[tuple[int, int]]) -> bytes:
    header = 0x40 | (local_num & 0x0F)
    body = bytearray(struct.pack("<BBBHB", header, 0, 0, global_msg, len(fields)))
    for field_num, base_type in fields:
        body.extend((field_num, _BASE_SIZES[base_type], base_type))
    return bytes(body)


def _fit_data(local_num: int, fields: list[tuple[int, int]], values: list[int]) -> bytes:
    fmt = "<B" + "".join(
        {1: "B", 2: "H", 4: "I"}[_BASE_SIZES[base_type]] for _, base_type in fields
    )
    return struct.pack(fmt, local_num & 0x0F, *values)


@dataclass(frozen=True)
class SyntheticRideSpec:
    filename: str
    start_utc: datetime
    utc_offset_hours: int
    duration_seconds: int
    distance_meters: float
    avg_power_watts: int
    avg_hr_bpm: int
    max_hr_bpm: int
    avg_cadence_rpm: int
    serial_number: int


def build_fit_bytes(spec: SyntheticRideSpec) -> bytes:
    """Build a minimal valid cycling FIT activity file parseable by fitparse & parse_fit."""
    start_ts = _fit_timestamp(spec.start_utc)
    end_ts = start_ts + spec.duration_seconds
    local_ts = end_ts + spec.utc_offset_hours * 3600

    payload = bytearray()

    # Local 0: file_id (global 0) -> type=4 (activity), manufacturer=1 (garmin)
    file_id_fields = [(0, _ENUM), (1, _UINT16), (3, _UINT32), (4, _UINT32)]
    payload.extend(_fit_definition(0, 0, file_id_fields))
    payload.extend(_fit_data(0, file_id_fields, [4, 1, spec.serial_number, start_ts]))

    # Local 1: record (global 20) -> timestamp, heart_rate, cadence, distance(cm), power
    record_fields = [
        (253, _UINT32),
        (3, _UINT8),
        (4, _UINT8),
        (5, _UINT32),
        (7, _UINT16),
    ]
    payload.extend(_fit_definition(1, 20, record_fields))
    steps = 12
    for idx in range(steps + 1):
        frac = idx / steps
        ts = start_ts + round(spec.duration_seconds * frac)
        dist_cm = round(spec.distance_meters * 100 * frac)
        power = spec.avg_power_watts + ((-1) ** idx) * 8
        hr = min(spec.max_hr_bpm, spec.avg_hr_bpm - 4 + idx)
        payload.extend(_fit_data(1, record_fields, [ts, hr, spec.avg_cadence_rpm, dist_cm, power]))

    # Local 2: session (global 18)
    session_fields = [
        (253, _UINT32),
        (2, _UINT32),
        (5, _ENUM),
        (7, _UINT32),
        (8, _UINT32),
        (9, _UINT32),
        (16, _UINT8),
        (17, _UINT8),
        (18, _UINT8),
        (20, _UINT16),
    ]
    payload.extend(_fit_definition(2, 18, session_fields))
    payload.extend(
        _fit_data(
            2,
            session_fields,
            [
                end_ts,
                start_ts,
                2,  # cycling
                spec.duration_seconds * 1000,
                spec.duration_seconds * 1000,
                round(spec.distance_meters * 100),
                spec.avg_hr_bpm,
                spec.max_hr_bpm,
                spec.avg_cadence_rpm,
                spec.avg_power_watts,
            ],
        )
    )

    # Local 3: activity (global 34) -> timestamp, total_timer_time, num_sessions, local_timestamp
    activity_fields = [(253, _UINT32), (0, _UINT32), (1, _UINT16), (5, _UINT32)]
    payload.extend(_fit_definition(3, 34, activity_fields))
    payload.extend(
        _fit_data(
            3,
            activity_fields,
            [end_ts, spec.duration_seconds * 1000, 1, local_ts],
        )
    )

    header_body = struct.pack("<BBHI4s", 14, 0x20, 2130, len(payload), b".FIT")
    header = header_body + struct.pack("<H", _fit_crc(header_body))
    file_wo_crc = header + bytes(payload)
    return file_wo_crc + struct.pack("<H", _fit_crc(file_wo_crc))


# 5x7 uppercase/symbol bitmap glyphs for crisp, legible synthetic screenshot text.
_FONT_5X7: dict[str, tuple[str, ...]] = {
    " ": ("00000", "00000", "00000", "00000", "00000", "00000", "00000"),
    "-": ("00000", "00000", "00000", "11111", "00000", "00000", "00000"),
    ".": ("00000", "00000", "00000", "00000", "00000", "01100", "01100"),
    ":": ("00000", "01100", "01100", "00000", "01100", "01100", "00000"),
    "(": ("00010", "00100", "01000", "01000", "01000", "00100", "00010"),
    ")": ("01000", "00100", "00010", "00010", "00010", "00100", "01000"),
    "/": ("00001", "00010", "00100", "00100", "01000", "10000", "00000"),
    "0": ("01110", "10001", "10011", "10101", "11001", "10001", "01110"),
    "1": ("00100", "01100", "00100", "00100", "00100", "00100", "01110"),
    "2": ("01110", "10001", "00001", "00110", "01000", "10000", "11111"),
    "3": ("11110", "00001", "00001", "01110", "00001", "00001", "11110"),
    "4": ("00010", "00110", "01010", "10010", "11111", "00010", "00010"),
    "5": ("11111", "10000", "11110", "00001", "00001", "10001", "01110"),
    "6": ("00110", "01000", "10000", "11110", "10001", "10001", "01110"),
    "7": ("11111", "00001", "00010", "00100", "01000", "01000", "01000"),
    "8": ("01110", "10001", "10001", "01110", "10001", "10001", "01110"),
    "9": ("01110", "10001", "10001", "01111", "00001", "00010", "01100"),
    "A": ("01110", "10001", "10001", "11111", "10001", "10001", "10001"),
    "B": ("11110", "10001", "10001", "11110", "10001", "10001", "11110"),
    "C": ("01110", "10001", "10000", "10000", "10000", "10001", "01110"),
    "D": ("11100", "10010", "10001", "10001", "10001", "10010", "11100"),
    "E": ("11111", "10000", "10000", "11110", "10000", "10000", "11111"),
    "F": ("11111", "10000", "10000", "11110", "10000", "10000", "10000"),
    "G": ("01110", "10001", "10000", "10111", "10001", "10001", "01110"),
    "H": ("10001", "10001", "10001", "11111", "10001", "10001", "10001"),
    "I": ("01110", "00100", "00100", "00100", "00100", "00100", "01110"),
    "K": ("10001", "10010", "10100", "11000", "10100", "10010", "10001"),
    "L": ("10000", "10000", "10000", "10000", "10000", "10000", "11111"),
    "M": ("10001", "11011", "10101", "10101", "10001", "10001", "10001"),
    "N": ("10001", "11001", "10101", "10011", "10001", "10001", "10001"),
    "O": ("01110", "10001", "10001", "10001", "10001", "10001", "01110"),
    "P": ("11110", "10001", "10001", "11110", "10000", "10000", "10000"),
    "R": ("11110", "10001", "10001", "11110", "10100", "10010", "10001"),
    "S": ("01111", "10000", "10000", "01110", "00001", "00001", "11110"),
    "T": ("11111", "00100", "00100", "00100", "00100", "00100", "00100"),
    "U": ("10001", "10001", "10001", "10001", "10001", "10001", "01110"),
    "V": ("10001", "10001", "10001", "10001", "10001", "01010", "00100"),
    "W": ("10001", "10001", "10001", "10101", "10101", "10101", "01010"),
    "Y": ("10001", "10001", "01010", "00100", "00100", "00100", "00100"),
}


class _RgbCanvas:
    def __init__(self, width: int, height: int, bg: tuple[int, int, int]) -> None:
        self.width = width
        self.height = height
        r, g, b = bg
        self.pixels = bytearray([r, g, b] * (width * height))

    def set_pixel(self, x: int, y: int, color: tuple[int, int, int]) -> None:
        if 0 <= x < self.width and 0 <= y < self.height:
            idx = (y * self.width + x) * 3
            self.pixels[idx : idx + 3] = bytes(color)

    def fill_rect(self, x0: int, y0: int, w: int, h: int, color: tuple[int, int, int]) -> None:
        for y in range(max(0, y0), min(self.height, y0 + h)):
            for x in range(max(0, x0), min(self.width, x0 + w)):
                self.set_pixel(x, y, color)

    def draw_line(
        self,
        start: tuple[int, int],
        end: tuple[int, int],
        color: tuple[int, int, int],
        thickness: int = 2,
    ) -> None:
        x0, y0 = start
        x1, y1 = end
        steps = max(abs(x1 - x0), abs(y1 - y0), 1)
        for i in range(steps + 1):
            t = i / steps
            cx = round(x0 + (x1 - x0) * t)
            cy = round(y0 + (y1 - y0) * t)
            self.fill_rect(cx - thickness // 2, cy - thickness // 2, thickness, thickness, color)

    def draw_text(
        self,
        x: int,
        y: int,
        text: str,
        color: tuple[int, int, int],
        scale: int = 3,
    ) -> None:
        cursor = x
        for ch in text.upper():
            glyph = _FONT_5X7.get(ch, _FONT_5X7[" "])
            for row_idx, row in enumerate(glyph):
                for col_idx, bit in enumerate(row):
                    if bit == "1":
                        self.fill_rect(
                            cursor + col_idx * scale,
                            y + row_idx * scale,
                            scale,
                            scale,
                            color,
                        )
            cursor += 6 * scale

    def encode_png(self) -> bytes:
        raw = bytearray()
        stride = self.width * 3
        for y in range(self.height):
            raw.append(0)
            start = y * stride
            raw.extend(self.pixels[start : start + stride])

        def chunk(tag: bytes, data: bytes) -> bytes:
            body = tag + data
            crc = zlib.crc32(body) & 0xFFFFFFFF
            return struct.pack(">I", len(data)) + body + struct.pack(">I", crc)

        ihdr = struct.pack(">IIBBBBB", self.width, self.height, 8, 2, 0, 0, 0)
        return (
            b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", ihdr)
            + chunk(b"IDAT", zlib.compress(bytes(raw), level=9))
            + chunk(b"IEND", b"")
        )


def build_riduck_png_bytes() -> bytes:
    """Render a synthetic Riduck-style chart matching CTL 35.7 / ATL 47.8 / TSB -12.1."""
    canvas = _RgbCanvas(840, 420, (248, 250, 252))
    ink = (15, 23, 42)
    muted = (71, 85, 105)
    blue = (37, 99, 235)
    pink = (219, 39, 119)
    amber = (217, 119, 6)

    # Header card
    canvas.fill_rect(24, 20, 792, 56, (255, 255, 255))
    canvas.draw_text(40, 36, "RIDUCK TRAINING BALANCE  NOV 19 2026", ink, scale=3)

    # Summary metric cards matching data-heavy-competitor.yaml day-1 snapshot
    cards = [
        (24, "FITNESS (CTL)", "35.7", blue),
        (294, "FATIGUE (ATL)", "47.8", pink),
        (564, "FORM (TSB)", "-12.1", amber),
    ]
    for x, label, val, accent in cards:
        canvas.fill_rect(x, 92, 252, 92, (255, 255, 255))
        canvas.fill_rect(x, 92, 252, 6, accent)
        canvas.draw_text(x + 18, 110, label, muted, scale=2)
        canvas.draw_text(x + 18, 138, val, ink, scale=4)

    def y_for_val(v: float) -> int:
        # Map [-20, 60] -> [375, 220]
        return round(375 - ((v + 20.0) / 80.0) * 155)

    # Chart box
    chart_x, chart_y, chart_w, chart_h = 24, 204, 792, 192
    canvas.fill_rect(chart_x, chart_y, chart_w, chart_h, (255, 255, 255))
    for grid_val in (50, 25, 0, -15):
        gy = y_for_val(grid_val)
        canvas.draw_line((chart_x + 48, gy), (chart_x + chart_w - 24, gy), (226, 232, 240), 1)
        canvas.draw_text(chart_x + 10, gy - 6, str(grid_val), muted, scale=2)

    xs = [chart_x + 70 + round(i * 58) for i in range(12)]
    ctl_vals = [29.0, 29.8, 30.5, 31.2, 31.9, 32.6, 33.1, 33.6, 34.0, 34.1, 35.3, 35.7]
    atl_vals = [34.0, 36.2, 38.0, 37.5, 39.8, 41.0, 40.2, 42.5, 43.0, 41.0, 47.4, 47.8]
    tsb_vals = [c - a for c, a in zip(ctl_vals, atl_vals, strict=True)]

    for series, color in ((ctl_vals, blue), (atl_vals, pink), (tsb_vals, amber)):
        pts = [(xs[i], y_for_val(series[i] + 0.3 * math.sin(i))) for i in range(len(xs) - 1)]
        pts.append((xs[-1], y_for_val(series[-1])))
        for i in range(len(pts) - 1):
            canvas.draw_line(pts[i], pts[i + 1], color, 3)

    canvas.draw_text(chart_x + 70, 378, "NOV 08", muted, scale=2)
    canvas.draw_text(chart_x + 380, 378, "NOV 14", muted, scale=2)
    canvas.draw_text(chart_x + 690, 378, "NOV 19", muted, scale=2)
    return canvas.encode_png()


# Rows of the synthetic training-log screenshot (#700), newest first. Against the
# data-heavy-competitor fixture on 2026-11-20, Nov 19 and Nov 18 are already logged and the
# other three are missing.
TRAINING_LOG_ROWS = (
    ("THU NOV 19 2026", "STRENGTH", "0:45:00", "--", "--"),
    ("WED NOV 18 2026", "RIDE", "1:30:00", "44.0 KM", "135"),
    ("TUE NOV 17 2026", "RUN", "0:32:10", "5.2 KM", "148"),
    ("SAT NOV 14 2026", "RIDE", "1:15:00", "36.5 KM", "141"),
    ("WED NOV 11 2026", "WALK", "0:50:00", "4.1 KM", "--"),
)


def build_training_log_png_bytes() -> bytes:
    """Render a synthetic app activity list with one workout per row."""
    canvas = _RgbCanvas(840, 132 + 44 * len(TRAINING_LOG_ROWS), (248, 250, 252))
    ink = (15, 23, 42)
    muted = (71, 85, 105)
    columns = (40, 250, 420, 560, 720)

    canvas.fill_rect(24, 20, 792, 56, (255, 255, 255))
    canvas.draw_text(40, 36, "MY TRAINING LOG", ink, scale=3)
    for x, label in zip(columns, ("DATE", "TYPE", "TIME", "DIST", "AVG HR"), strict=True):
        canvas.draw_text(x, 96, label, muted, scale=2)
    for index, row in enumerate(TRAINING_LOG_ROWS):
        top = 120 + 44 * index
        canvas.fill_rect(24, top, 792, 38, (255, 255, 255))
        for x, value in zip(columns, row, strict=True):
            canvas.draw_text(x, top + 12, value, ink, scale=2)
    return canvas.encode_png()


def main(assets_dir: Path = _ASSETS_DIR) -> None:
    assets_dir.mkdir(parents=True, exist_ok=True)
    rides = [
        # 1. Exact duplicate of the ride seeded in fit-history fixture (Nov 19 12:00 PST,
        # separated from the fixture's 06:15 PST strength session)
        SyntheticRideSpec(
            filename="ride-exact-duplicate.fit",
            start_utc=datetime(2026, 11, 19, 20, 0, 0, tzinfo=UTC),
            utc_offset_hours=-8,
            duration_seconds=3600,
            distance_meters=30_000.0,
            avg_power_watts=200,
            avg_hr_bpm=148,
            max_hr_bpm=167,
            avg_cadence_rpm=88,
            serial_number=10001,
        ),
        # 2. Overlapping second-device recording (starts 2 min later, distinct bytes)
        SyntheticRideSpec(
            filename="ride-overlapping-second-device.fit",
            start_utc=datetime(2026, 11, 19, 20, 2, 0, tzinfo=UTC),
            utc_offset_hours=-8,
            duration_seconds=3480,
            distance_meters=29_400.0,
            avg_power_watts=196,
            avg_hr_bpm=150,
            max_hr_bpm=169,
            avg_cadence_rpm=87,
            serial_number=20002,
        ),
        # 3. New non-overlapping ride on Nov 20 06:30 PST
        SyntheticRideSpec(
            filename="ride-new-session.fit",
            start_utc=datetime(2026, 11, 20, 14, 30, 0, tzinfo=UTC),
            utc_offset_hours=-8,
            duration_seconds=2700,
            distance_meters=23_000.0,
            avg_power_watts=185,
            avg_hr_bpm=142,
            max_hr_bpm=160,
            avg_cadence_rpm=90,
            serial_number=10003,
        ),
    ]
    for ride in rides:
        (assets_dir / ride.filename).write_bytes(build_fit_bytes(ride))
    (assets_dir / "riduck-training-balance.png").write_bytes(build_riduck_png_bytes())
    (assets_dir / "training-log-screenshot.png").write_bytes(build_training_log_png_bytes())


if __name__ == "__main__":
    main()
