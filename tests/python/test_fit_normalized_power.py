"""Regression coverage for the normalized-power fallback on FIT uploads (#622)."""

from collections.abc import Iterable, Iterator
from datetime import UTC, datetime, timedelta

import pytest

from backend.engine.tss import normalized_power_from_records

_START = datetime(2026, 7, 12, tzinfo=UTC)


def _records(start_second: int, watts: Iterable[int]) -> Iterator[tuple[datetime, int]]:
    for second, power in enumerate(watts, start=start_second):
        yield _START + timedelta(seconds=second), power


def test_normalized_power_uses_rolling_windows_and_includes_coasting() -> None:
    # A 31-second recording produces two windows. Replacing the two zeros with
    # missing samples, or averaging all 31 seconds, gives a different result.
    powers = [0] * 2 + [300] * 29
    expected = round(((280**4 + 290**4) / 2) ** 0.25)
    assert normalized_power_from_records(_records(0, powers), moving_seconds=31) == expected


def test_normalized_power_does_not_blend_windows_across_a_pause() -> None:
    # The two complete windows are 100 and 300 W, with no windows spanning the gap.
    records = [*_records(0, [100] * 30), *_records(90, [300] * 30)]
    expected = round(((100**4 + 300**4) / 2) ** 0.25)
    assert normalized_power_from_records(records, moving_seconds=60) == expected


@pytest.mark.parametrize(("sample_count", "expected"), [(53, None), (54, 200)])
def test_normalized_power_requires_ninety_percent_coverage(
    sample_count: int, expected: int | None
) -> None:
    assert (
        normalized_power_from_records(_records(0, [200] * sample_count), moving_seconds=60)
        == expected
    )


def test_normalized_power_allows_both_endpoint_samples_of_each_active_run() -> None:
    # Two 30-second timer intervals with samples at both the start and stop of each.
    records = [*_records(0, [200] * 31), *_records(90, [200] * 31)]
    assert normalized_power_from_records(records, moving_seconds=60) == 200


def test_normalized_power_rejects_excess_recorded_time_even_in_short_runs() -> None:
    # The second run cannot contribute a window but still records extra time.
    records = [*_records(0, [200] * 60), *_records(90, [300] * 15)]
    assert normalized_power_from_records(records, moving_seconds=60) is None


def test_normalized_power_rejects_sparse_samples_even_at_full_sample_count() -> None:
    records = [(_START + timedelta(seconds=2 * i), 200) for i in range(60)]
    assert normalized_power_from_records(records, moving_seconds=60) is None


@pytest.mark.parametrize("last_second", [28, 29], ids=["out-of-order", "duplicate"])
def test_normalized_power_rejects_non_increasing_timestamps(last_second: int) -> None:
    records = [*_records(0, [200] * 30), *_records(last_second, [200])]
    assert normalized_power_from_records(records, moving_seconds=30) is None
