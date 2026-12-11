# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- `StaticGtfs.services_on(date)`, `calendar`, `calendar_dates` and `has_calendar`, read
  from `calendar.txt` and `calendar_dates.txt`; new `Calendar` and `CalendarDate` models.
- `trips_for_route(route_id, service_date=...)` returns only trips that run on that date.
- `StaticGtfs(source, trip_ids=...)` keeps the stop times of the given trips only.
- `resolve_service_date()`: the service day of a trip update or vehicle when the feed
  has no `start_date` (yesterday, today or tomorrow, checked against the calendar).
- `GtfsRtClient.fetch_if_changed()` (and the async version) sends `If-None-Match` and
  `If-Modified-Since` and returns the previous `Feed` on `304 Not Modified`.
- `max_bytes=` on both clients refuses responses above a size limit, counted after
  gzip or deflate decoding and checked while inflating. Off by default.
- `Feed.age()`, `Feed.is_stale()`, `Feed.is_differential` and `Feed.apply()` for
  merging `DIFFERENTIAL` feeds into a full one.
- `scripts/measure_stop_times.py` and a `pytest -m slow` memory test on a generated
  200,000-row `stop_times.txt`.
- Python 3.14 in CI and the package classifiers.
- A Limitations page in the documentation.

### Changed

- Stop times are stored per trip in compact arrays: about 30 B per row instead of
  261 B on the benchmark above. The last 512 trips asked for stay unpacked.
- `trips_for_route()` uses an index instead of scanning every trip.
- Lower bounds relaxed to `protobuf>=4.21` (`>=5.27` on Python 3.14) and
  `gtfs-realtime-bindings>=2.1`, checked by a CI job that installs the lowest allowed
  versions on Python 3.10, 3.13 and 3.14.
- Without `service_date=`, `trip_delays()` and `estimate_vehicle_delay()` now also read
  `trips.txt` and the calendar files to pick the service day, so a malformed
  `calendar_dates.txt` raises `StaticGtfsError` where 0.1.0 ignored it.
- `StopDelay.stop_sequence` is filled from the matched schedule row when the update
  only had a `stop_id`.
- Documentation colours follow the logo instead of the stock Material red.

### Fixed

- Delays of trips scheduled past midnight (`24:10:00` and later) were off by a day when
  the feed had no `start_date`; `trip_delays()` and `estimate_vehicle_delay()` now use
  `resolve_service_date()`.
- On loop trips that start and end at the same stop, stop updates matched by `stop_id`
  all landed on the last visit. The updates of a trip are now matched together, in
  schedule order. A single update for a stop visited twice, and
  `estimate_vehicle_delay()` without `current_stop_sequence`, still take the visit
  closest in time, which can be the wrong one.
- The example pages of the documentation showed a broken include instead of the scripts.

## [0.1.0] - 2026-10-10

First public release.

### Added

- Typed, immutable models for GTFS-Realtime feeds: vehicle positions, trip updates
  and service alerts, with UTC datetimes and enum names.
- `parse_feed()` / `load_feed()` decoding protobuf payloads via `gtfs-realtime-bindings`.
- `GtfsRtClient` and `AsyncGtfsRtClient` (httpx, optional `http` extra) with timeouts,
  exponential backoff, `Retry-After` support and `FeedFetchError` reporting.
- `RetryPolicy` to configure attempts, backoff and retryable status codes.
- `StaticGtfs`: lazy loader for static GTFS zip archives (agencies, stops, routes, trips,
  stop times) from a path, bytes or a file object.
- Vehicle matching to trips and routes (`match_vehicles`, `filter_by_route`) with pluggable
  route hints, including a Warsaw (ZTM) helper in `gtfs_rt_kit.warsaw`.
- Delay computation against the schedule (`trip_delays`, `estimate_vehicle_delay`),
  handling times past midnight and daylight-saving changes.
- `gtfs-rt-kit` command line tool with `vehicles`, `trip-updates` and `alerts` commands,
  reading from a URL, a file or stdin, with route filters, static GTFS matching and JSON output.
- `to_jsonable()` helper converting models to JSON-compatible data.
- Documentation site (MkDocs Material) with guides, Warsaw and generic examples and an API
  reference, deployed to GitHub Pages.
- Packaging with hatchling, `py.typed` marker, CI on Python 3.10-3.13 and a release
  workflow publishing to PyPI with Trusted Publishing.

[Unreleased]: https://github.com/MaciejZiel/gtfs-rt-kit/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/MaciejZiel/gtfs-rt-kit/releases/tag/v0.1.0
