# gtfs-rt-kit

A typed Python client and toolkit for [GTFS-Realtime](https://gtfs.org/realtime/) feeds
and [static GTFS](https://gtfs.org/schedule/) timetables.
[Reroute](https://github.com/MaciejZiel/Reroute), a live Warsaw transit map, uses it to
download and decode its vehicle position and alert feeds.

## The problem it started from

Warsaw's realtime vehicle feed, republished by [Mikołaj Kuranowski](https://mkuran.pl/gtfs/),
does not fill in `route_id`. The line number is in the vehicle id instead: `V/15/7`
is brigade 7 of line 15. Ask a generic reader for line 15 and that tram is missing.
The fixture feeds in the repository reproduce it:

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

Getting from there to "tram 15 is two and a half minutes late at Plac Zawiszy" takes a few
steps, and each has a page here:

- [Realtime feeds](realtime.md): decoding, downloading with retries, polling with
  `fetch_if_changed()`, checking how old a feed is.
- [Static GTFS](static.md): the timetable archive, service calendars, and what the
  stop times cost in memory.
- [Matching and delays](matching.md): vehicles to routes and trips, predictions
  against the schedule, and how the service day is chosen.
- [Command line](cli.md): the same from the shell.
- [Limitations](limitations.md): what it does not do. Worth reading before you rely
  on the delays.

## Install

```bash
pip install "gtfs-rt-kit[http]"
```

The `http` extra installs httpx for the HTTP clients and for reading URLs in the CLI.
Without it you can still decode feeds from bytes or files and work with static GTFS.
Python 3.10 to 3.14 is supported.

```python
from gtfs_rt_kit import GtfsRtClient

with GtfsRtClient() as client:
    feed = client.fetch("https://mkuran.pl/gtfs/warsaw/vehicles.pb")

print(feed.timestamp, len(feed.vehicles), feed.age())
```
