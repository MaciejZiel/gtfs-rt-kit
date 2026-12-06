# Static GTFS

[`StaticGtfs`][gtfs_rt_kit.static.StaticGtfs] reads a GTFS zip archive from a path, from bytes
or from a binary file object. Each file is parsed the first time you touch it and then
cached, so opening a large feed costs nothing and `stop_times.txt` is only read when
you ask for schedule data.

```python
from gtfs_rt_kit import StaticGtfs

gtfs = StaticGtfs("warsaw.zip")

gtfs.timezone  # ZoneInfo of the first agency
gtfs.stop("7013")  # Stop | None
gtfs.route("15").mode  # "tram"
gtfs.routes_by_short_name("N91")  # routes are also searchable by short name
gtfs.find_route("n91")  # id first, then short name (case-insensitive)
gtfs.trip(trip_id).headsign
gtfs.trips_for_route("15")  # indexed by route, in file order
gtfs.stop_times(trip_id)  # ordered by stop_sequence; times in seconds
```

Any other file can be streamed row by row:

```python
if gtfs.has_file("shapes.txt"):
    for row in gtfs.rows("shapes.txt"):
        ...
```

GTFS times may exceed `24:00:00`; `parse_gtfs_time()` and `format_gtfs_time()` convert
between `"25:10:00"` and seconds after the start of the service day.

Malformed archives or missing required columns raise
[`StaticGtfsError`][gtfs_rt_kit.errors.StaticGtfsError].

## Which trips run on a date

`calendar.txt` gives each service a weekly pattern and a date range;
`calendar_dates.txt` adds or removes single dates (holidays, events). Both are read,
and the exceptions are applied on top of the weekly pattern:

```python
from datetime import date

gtfs.services_on(date(2026, 11, 11))  # frozenset of service ids
gtfs.trips_for_route("15", service_date=date(2026, 11, 11))
gtfs.calendar["WD"].runs_on(date(2026, 11, 11))  # weekly pattern only
gtfs.calendar_dates  # tuple of CalendarDate rows
```

Feeds may ship only one of the two files; `services_on()` raises `StaticGtfsError` if
neither is present (check `gtfs.has_calendar` first).

## Memory

`stop_times.txt` is usually most of an archive. Unlike in 0.1.0, it is not kept as one
`StopTime` object per row: each trip stores its stop ids (one shared string per
distinct id) and an `array('i')` of sequence, arrival and departure. `stop_times()`
builds the `StopTime` tuples when you ask for a trip and keeps the last 512 trips
built, so repeated lookups return the same tuple.

Measured with `scripts/measure_stop_times.py` on 201,000 generated rows (6,700 trips
of 30 stops, Warsaw-style ids) on Linux. The memory numbers were the same on Python
3.14 and 3.15:

| | 0.1.0 | current |
| --- | ---: | ---: |
| Retained after parsing | 50.1 MiB (261 B/row) | 5.7 MiB (30 B/row) |
| Peak while parsing | 52.3 MiB (273 B/row) | 11.4 MiB (60 B/row) |

Parse time went from 1.50 s to 1.04 s on Python 3.15 on an idle laptop. Under load
the times vary too much to compare; treat them as a rough indication.

Interning the repeated strings alone would have brought 261 B down to 154 B per row;
the arrays do the rest. A `pytest -m slow` test fails if retained memory goes back
above 64 B per row.

If you only need a few routes, skip the other rows entirely:

```python
everything = StaticGtfs("warsaw.zip")
wanted = {trip.trip_id for trip in everything.trips_for_route("15")}
gtfs = StaticGtfs("warsaw.zip", trip_ids=wanted)
```

In the same benchmark, keeping the 61 trips of one route retained 0.13 MiB. The filter
applies to `stop_times.txt` only; stops, routes and trips are always read in full.

!!! tip "Downloading the archive"
    With the `http` extra installed, `GtfsRtClient().fetch_bytes(url)` downloads any URL
    with retries, so `StaticGtfs(client.fetch_bytes(GTFS_URL))` works for archives too.
    For large feeds, save the archive to disk and pass its path: bytes passed to
    `StaticGtfs` stay in memory for as long as the object lives.
