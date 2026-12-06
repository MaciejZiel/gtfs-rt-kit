# Limitations

What the library does not do, or does only approximately. I would rather you read this
before relying on it than find out from a wrong delay at 1 a.m.

## Service day without `start_date`

When a feed leaves `start_date` empty, I have to guess which service day a trip
belongs to. [`resolve_service_date`][gtfs_rt_kit.delay.resolve_service_date]
tries the local date of the update, the day before and the day after, drops days on
which the calendar says the trip does not run, and picks the day whose scheduled span
is closest to the update's timestamp. That covers trips past midnight (`25:10:00`),
which 0.1.0 placed on the wrong day, so their delays came out close to minus 24 hours.

It is still a guess based on "closest in time". A producer that publishes predictions
for tomorrow's 05:00 trip at 15:00 today, when the same trip also ran at 05:00 this
morning, gets matched to this morning's run. If your feed does that, pass
`service_date=` yourself.

## Static GTFS lives in memory

`StaticGtfs` parses files on first use and keeps the result for the life of the
object. There is no on-disk cache, so every new process parses `stop_times.txt` again.
On my laptop that is about 1 second and 6 MB for 201,000 generated rows
(numbers on the [static GTFS page](static.md#memory)). Memory grows linearly with the
number of rows you keep; `trip_ids=` keeps only the trips you ask for.

`StaticGtfs(bytes)` keeps the whole archive in memory as well. Pass a path to a file
on disk when the archive is large.

The timezone comes from the first agency. `stop_timezone` is ignored, and so is
`frequencies.txt`: trips defined by headways get the template times of their
`stop_times.txt` rows, so their delays will be wrong.

## Matching and delays

- Vehicles are matched to trips by `trip_id` and to routes by `route_id`, the static
  trip, or a hint function. There is no matching by position or shape.
- [`estimate_vehicle_delay`][gtfs_rt_kit.delay.estimate_vehicle_delay] only answers for
  a vehicle reported at a stop. It does not interpolate between stops.
- Stop time updates without a `stop_sequence` are matched by `stop_id` in visit order,
  which relies on the feed sorting them as the specification requires. On a loop
  line, an update without a predicted time goes to the next remaining visit.

## Realtime feeds

- Fields outside the core specification are not decoded: trip properties, carriage
  details, wheelchair accessibility, text-to-speech texts, images, the experimental
  `Shape`, `Stop` and `TripModifications` entities, and agency extensions such as
  NYCT's.
- `DIFFERENTIAL` feeds are decoded as they are. [`Feed.apply`][gtfs_rt_kit.models.Feed.apply]
  merges one into a full feed by replacing whole entities, and ignores updates older
  than the feed it is applied to. The specification leaves
  differential feeds loosely defined and I have not tested this against a real
  differential producer.
- `fetch_if_changed` keeps the last feed per URL in the client object, in memory. It
  only helps with servers that send `ETag` or `Last-Modified`; the Warsaw feed does.
- `max_bytes` is off by default so that 0.1.0 code downloading a 100 MB static archive
  keeps working. Set it when you fetch URLs you do not control.

## Testing

CI runs on Linux with Python 3.10 to 3.14, plus one job with the oldest dependency
versions the package allows (protobuf 4.21, gtfs-realtime-bindings 2.1, httpx 0.28).
Windows and macOS are not tested. The test feeds in `tests/fixtures` are small,
hand-made snapshots shaped like the Warsaw feed, not recordings of it.
