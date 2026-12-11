# Command line

Installing the package provides the `gtfs-rt-kit` command (also available as
`python -m gtfs_rt_kit`). Reading URLs needs the `http` extra.

```text
gtfs-rt-kit vehicles     SOURCE [--route R] [--static GTFS_ZIP] [--warsaw] [--json]
gtfs-rt-kit trip-updates SOURCE [--route R] [--static GTFS_ZIP] [--json]
gtfs-rt-kit alerts       SOURCE [--route R] [--lang pl] [--active | --at ISO_TIME] [--json]
```

`SOURCE` is an `http(s)://` URL, a path to a `.pb` file, or `-` for standard input.
Every command also accepts `--timeout SECONDS` (default 10) and `--retries N`
(default 2).

## Examples

Output below comes from the test fixtures in the repository, which are shaped like the
Warsaw feed: vehicle `V/15/7` has no trip and no `route_id`, only its id.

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

$ gtfs-rt-kit trip-updates tests/fixtures/trip_updates.pb --static gtfs.zip
TRIP       ROUTE  STOPS  DELAY
T15-1      15     3      +120s
T175-1     175    0      +300s
T15-NIGHT  -      2      +120s
UNKNOWN    -      1      +30s
4 trip update(s), feed time 2026-10-12T06:06:00Z
```

(`gtfs.zip` is `tests/fixtures/static_gtfs/` zipped.)

```bash
# JSON for scripts (jq, pandas, ...)
gtfs-rt-kit vehicles https://example.org/vehicle_positions.pb --route 15 --json

# Delays against the timetable
gtfs-rt-kit trip-updates https://example.org/trip_updates.pb --static gtfs.zip

# Alerts in Polish that are active right now
gtfs-rt-kit alerts https://mkuran.pl/gtfs/warsaw/alerts.pb --lang pl --active

# Saved snapshots work too
curl -s https://example.org/alerts.pb | gtfs-rt-kit alerts -
```

With `--static`, vehicles are matched to routes (so `--route` also accepts short names
and the output includes the transport mode and headsign) and trip updates gain
per-stop delays. The exit code is `1` when a feed cannot be fetched or decoded and `2`
for invalid arguments.
