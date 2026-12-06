"""Memory guard for stop_times.txt parsing (run with ``pytest -m slow``)."""

from __future__ import annotations

import tracemalloc
from types import ModuleType

import pytest

from gtfs_rt_kit.static import StaticGtfs, parse_gtfs_time

pytestmark = pytest.mark.slow

TRIPS, STOPS = 6_700, 30


def test_stop_times_memory_per_row(make_fixtures: ModuleType) -> None:
    gtfs = StaticGtfs(make_fixtures.large_static_gtfs(TRIPS, STOPS))
    first_trip = next(iter(gtfs.trips))

    tracemalloc.start()
    try:
        rows = gtfs.stop_times(first_trip)
        retained, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert len(rows) == STOPS
    assert rows[0].arrival == parse_gtfs_time("04:00:00")
    # 0.1.0 kept ~261 B per row; see docs/static.md for the measured numbers.
    assert retained / (TRIPS * STOPS) < 64
    assert peak / (TRIPS * STOPS) < 96
