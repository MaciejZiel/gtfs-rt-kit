"""Measure the memory used by StaticGtfs for a synthetic stop_times.txt.

Run with::

    uv run python scripts/measure_stop_times.py [TRIPS] [STOPS_PER_TRIP]

The archive comes from ``tests/fixtures/make_fixtures.py`` (about 200,000 rows by
default), so no real feed has to be downloaded. "Retained" is what the parsed stop
times keep in memory afterwards; "peak" is the highest point while parsing. Both are
measured with tracemalloc and exclude the zip bytes themselves.
"""

from __future__ import annotations

import sys
import time
import tracemalloc
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests" / "fixtures"))

from make_fixtures import large_static_gtfs

from gtfs_rt_kit import StaticGtfs


def main() -> None:
    trips = int(sys.argv[1]) if len(sys.argv) > 1 else 6_700
    stops = int(sys.argv[2]) if len(sys.argv) > 2 else 30
    rows = trips * stops
    archive = large_static_gtfs(trips, stops)
    gtfs = StaticGtfs(archive)
    first_trip = next(iter(gtfs.trips))

    started = time.perf_counter()
    StaticGtfs(archive).stop_times(first_trip)
    elapsed = time.perf_counter() - started

    tracemalloc.start()
    gtfs.stop_times(first_trip)
    retained, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    mib = 1024 * 1024
    print(f"stop_times rows: {rows:,} ({len(archive) / mib:.1f} MiB zip)")
    print(f"retained: {retained / mib:6.1f} MiB  ({retained / rows:.0f} B/row)")
    print(f"peak:     {peak / mib:6.1f} MiB  ({peak / rows:.0f} B/row)")
    print(f"parse time: {elapsed:.2f} s")


if __name__ == "__main__":
    main()
