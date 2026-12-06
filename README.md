# gtfs-rt-kit

[![CI](https://github.com/MaciejZiel/gtfs-rt-kit/actions/workflows/ci.yml/badge.svg)](https://github.com/MaciejZiel/gtfs-rt-kit/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/gtfs-rt-kit.svg)](https://pypi.org/project/gtfs-rt-kit/)

A typed Python client and toolkit for [GTFS-Realtime](https://gtfs.org/realtime/) feeds
and [static GTFS](https://gtfs.org/schedule/) timetables.
[Documentation](https://maciejziel.github.io/gtfs-rt-kit/) ·
[PyPI](https://pypi.org/project/gtfs-rt-kit/)

[Reroute](https://github.com/MaciejZiel/Reroute), my live Warsaw transit map, uses it to
download and decode the vehicle position and alert feeds.

Warsaw's feed is the one I built this against. Its vehicle positions, republished by
[Mikołaj Kuranowski](https://mkuran.pl/gtfs/), never fill in `route_id`: on
2026-12-06 that was 302 vehicles out of 302. Each vehicle has a trip id, but turning it
into a line number means loading a 100 MB timetable. The line is also in the vehicle
id: `V/15/7` is brigade 7 of tram line 15. A generic GTFS-RT reader asked for line 15
does not see that tram.

```console
$ gtfs-rt-kit vehicles tests/fixtures/vehicle_positions.pb --route 15
VEHICLE  LINE  TRIP   LAT       LON       TIMESTAMP
V/15/1   15    T15-1  52.22970  21.01220  2026-10-12T06:05:50Z
1 vehicle(s), feed time 2026-10-12T06:06:00Z

$ gtfs-rt-kit vehicles tests/fixtures/vehicle_positions.pb --route 15 --warsaw
VEHICLE  LINE  TRIP   LAT       LON       TIMESTAMP
V/15/1   15    T15-1  52.22970  21.01220  2026-10-12T06:05:50Z
V/15/7   15    -      52.23100  21.00500  -
2 vehicle(s), feed time 2026-10-12T06:06:00Z
```

That output comes from the fixture feeds in `tests/fixtures`, which copy the shape of
the Warsaw feed. Against the live URL the commands are the same with
`https://mkuran.pl/gtfs/warsaw/vehicles.pb` as the source. In Python, `--warsaw` is
`route_hint=route_from_vehicle_id`, and you can pass your own function for a feed that
hides the line somewhere else.

## What it does

- Decodes protobuf feeds into frozen dataclasses. Unset fields are `None` (not `0.0`),
  timestamps are timezone-aware UTC datetimes, enums are their names. The package is
  checked with `mypy --strict`.
- Downloads feeds with sync and async [httpx](https://www.python-httpx.org/) clients:
  timeouts, exponential backoff, `Retry-After`, conditional requests with
  `fetch_if_changed()` and an optional response size limit.
- Reads static GTFS archives lazily, including `calendar.txt` and `calendar_dates.txt`.
  `stop_times.txt` takes about 30 bytes per row in memory.
- Matches vehicles to trips and routes, and compares predictions with the timetable.
  The tests cover trips past midnight, daylight-saving days and feeds without
  `start_date`. Loop lines work when the feed lists stops in order; a lone update
  for a stop visited twice is still a guess (see Limitations).
- Comes with a `gtfs-rt-kit` command for quick looks from the shell.

## Install

```bash
pip install "gtfs-rt-kit[http]"   # with the HTTP clients (httpx)
pip install gtfs-rt-kit           # decoding and static GTFS only
```

Python 3.10 to 3.14.

## Use

Fetch and decode a feed, and check that it is fresh:

```python
from gtfs_rt_kit import GtfsRtClient, RetryPolicy

with GtfsRtClient(timeout=5.0, retry=RetryPolicy(attempts=4)) as client:
    feed = client.fetch("https://mkuran.pl/gtfs/warsaw/vehicles.pb")

if feed.is_stale(60):
    print("feed is older than a minute:", feed.age())
for vehicle in feed.vehicles[:5]:
    print(vehicle.vehicle_id, vehicle.trip_id, vehicle.position)
```

Already have the bytes or a file? Use `parse_feed(data)` or `load_feed("vehicles.pb")`.

Poll without downloading an unchanged feed again. When the server answers
`304 Not Modified`, you get the previous `Feed` object back:

```python
import time

with GtfsRtClient() as client:
    previous = None
    while True:
        feed = client.fetch_if_changed("https://mkuran.pl/gtfs/warsaw/vehicles.pb")
        if feed is not previous:
            print(len(feed.vehicles), "vehicles at", feed.timestamp)
            previous = feed
        time.sleep(5)
```

Match vehicles to the timetable and compute delays:

```python
from gtfs_rt_kit import StaticGtfs, filter_by_route, load_feed, match_vehicles, trip_delays
from gtfs_rt_kit.warsaw import route_from_vehicle_id

gtfs = StaticGtfs("warsaw.zip")  # nothing is parsed yet
matched = match_vehicles(feed, gtfs, route_hint=route_from_vehicle_id)
for item in filter_by_route(matched, "15"):
    print(item.vehicle.vehicle_id, item.line, item.mode, item.trip and item.trip.headsign)

update = load_feed("trip_updates.pb").trip_update_for("T15-1")
for stop in trip_delays(update, gtfs):
    print(stop.stop_id, stop.scheduled, stop.predicted, stop.delay)
```

Which trips of a line run on a public holiday:

```python
from datetime import date

gtfs.trips_for_route("15", service_date=date(2026, 11, 11))
```

More in the [guide](https://maciejziel.github.io/gtfs-rt-kit/) and in two scripts:
[`examples/warsaw_live.py`](https://github.com/MaciejZiel/gtfs-rt-kit/blob/main/examples/warsaw_live.py)
(live Warsaw vehicles of one line, with alerts) and
[`examples/generic_feed.py`](https://github.com/MaciejZiel/gtfs-rt-kit/blob/main/examples/generic_feed.py)
(most delayed trips of any feed, async client).

## Memory

For 201,000 generated `stop_times.txt` rows, the parsed timetable keeps 5.7 MiB
(0.1.0: 50.1 MiB) and parsing peaks at 11.4 MiB (0.1.0: 52.3 MiB). The numbers come from
`scripts/measure_stop_times.py`; how the storage works is on the
[static GTFS page](https://maciejziel.github.io/gtfs-rt-kit/static/#memory).

## Limitations

The ones most likely to matter:

- Without `start_date` in the feed, the service day is a guess: yesterday, today or
  tomorrow, whichever puts the trip closest in time (after a calendar check). Feeds
  that publish predictions many hours ahead can still land on the wrong day.
- Static GTFS is parsed into memory on first use, in every process. There is no
  on-disk cache, and `frequencies.txt` is ignored, so trips defined by headways get
  wrong delays and can get the wrong service day.
- Only the core GTFS-Realtime fields are decoded. Extensions and the experimental
  entities are skipped.

The full list is on the
[limitations page](https://maciejziel.github.io/gtfs-rt-kit/limitations/).

## Development

```bash
uv sync --locked --all-extras --group docs
uv run pytest                 # no network needed
uv run pytest -m slow         # memory guard on a generated 200k-row feed
uv run ruff check && uv run ruff format --check
uv run mypy
uv run mkdocs build --strict
```

Fixture feeds live in `tests/fixtures`; `make_fixtures.py` regenerates the realtime
feeds and builds the large synthetic archive for the memory test. Releases go to PyPI
from version tags through Trusted Publishing; see
[RELEASING.md](https://github.com/MaciejZiel/gtfs-rt-kit/blob/main/RELEASING.md).

## Licence

[MIT](https://github.com/MaciejZiel/gtfs-rt-kit/blob/main/LICENSE) © 2026 Maciej
Zieliński. Third-party components are listed in
[3rdparty_licenses.md](https://github.com/MaciejZiel/gtfs-rt-kit/blob/main/3rdparty_licenses.md).
