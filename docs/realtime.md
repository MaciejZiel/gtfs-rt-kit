# Realtime feeds

## Decoding

`parse_feed()` turns a serialized GTFS-Realtime `FeedMessage` into a
[`Feed`][gtfs_rt_kit.models.Feed]; `load_feed()` does the same for a file.

```python
from gtfs_rt_kit import load_feed, parse_feed

feed = load_feed("vehicles.pb")
feed = parse_feed(payload_bytes)

feed.header.timestamp  # datetime in UTC, or None
feed.vehicles  # tuple[VehiclePosition, ...]
feed.trip_updates  # tuple[TripUpdate, ...]
feed.alerts  # tuple[Alert, ...]
feed.deleted_entity_ids  # ids of entities flagged is_deleted
```

Optional protobuf fields that are not set become `None` (an unset `bearing` is `None`,
not `0.0`), timestamps become timezone-aware `datetime` objects in UTC, and enums are
exposed by their specification names, for example `"STOPPED_AT"` or `"DETOUR"`.

An invalid payload raises [`FeedDecodeError`][gtfs_rt_kit.errors.FeedDecodeError].

## How old is the data

The header timestamp says when the producer built the feed. A feed that stops
updating still answers with HTTP 200, so check its age before showing positions:

```python
feed.age()  # timedelta since the header timestamp, None without one
feed.is_stale(60)  # older than 60 s (or pass a timedelta)
```

A feed without a header timestamp counts as stale, since its age is unknown.

## Differential feeds

Almost every producer sends `FULL_DATASET`. If yours sends `DIFFERENTIAL` messages,
`feed.is_differential` is `True` and the feed only holds changed entities. Apply each
one to the last full feed:

```python
current = current.apply(update)  # replaces entities by id, drops deleted ids
```

The result is a `FULL_DATASET` feed with the update's timestamp. A full update passed
to `apply()` simply replaces the old feed, and an update with an older timestamp than
the current feed (a late or repeated response) is ignored.

## Useful shortcuts

```python
vehicle = feed.vehicles[0]
vehicle.vehicle_id  # vehicle id, else label, else entity id
vehicle.route_id  # from the trip descriptor
vehicle.trip_id

feed.vehicles_on_route("15")
feed.trip_update_for("T15-1")
feed.alerts_for_route("15")

alert = feed.alerts[0]
alert.header_text.text("pl")  # preferred language with sensible fallbacks
alert.is_active(datetime.now(timezone.utc))
```

## Downloading

[`GtfsRtClient`][gtfs_rt_kit.client.GtfsRtClient] and
[`AsyncGtfsRtClient`][gtfs_rt_kit.client.AsyncGtfsRtClient] require the `http` extra.

```python
from gtfs_rt_kit import GtfsRtClient, RetryPolicy

client = GtfsRtClient(
    timeout=5.0,
    retry=RetryPolicy(attempts=4, backoff=0.5, max_backoff=10.0),
    headers={"Authorization": "apikey my-secret"},
)
with client:
    vehicles = client.vehicles(URL)
    alerts = client.alerts(ALERTS_URL)
```

Connection errors, timeouts and the status codes in `RetryPolicy.retry_statuses`
(408, 425, 429, 500, 502, 503, 504) are retried with exponential backoff. A numeric or
HTTP-date `Retry-After` header overrides the backoff (capped by `max_backoff`). Other
HTTP errors fail immediately. When all attempts fail a
[`FeedFetchError`][gtfs_rt_kit.errors.FeedFetchError] carries the `url` and `status_code`.

The asynchronous client has the same API:

```python
import asyncio

from gtfs_rt_kit import AsyncGtfsRtClient


async def main() -> None:
    async with AsyncGtfsRtClient() as client:
        vehicles, alerts = await asyncio.gather(
            client.vehicles(VEHICLES_URL), client.alerts(ALERTS_URL)
        )


asyncio.run(main())
```

Pass `http_client=` to reuse your own `httpx.Client` / `httpx.AsyncClient` (proxies,
HTTP/2, custom transports); it is then left open when the GTFS-RT client closes.

## Polling without downloading the same feed twice

Feeds are refreshed every few seconds, but pollers often ask more often than that.
`fetch_if_changed()` sends the previous response's `ETag` and `Last-Modified` back.
When the server answers `304 Not Modified`, you get the previous `Feed` object again
without a download or decode:

```python
import time

with GtfsRtClient() as client:
    previous = None
    while True:
        feed = client.fetch_if_changed(VEHICLES_URL)
        if feed is not previous:
            handle(feed)
            previous = feed
        time.sleep(5)
```

The Warsaw vehicle feed sends both headers. On 2026-12-06 a full response was 28 KB
and the 304 answer had an empty body. Servers that send neither header get a plain
request every time.

## Limiting the response size

```python
client = GtfsRtClient(max_bytes=20 * 1024 * 1024)
```

A response larger than `max_bytes` raises `FeedFetchError` and is not retried. The
limit counts decoded bytes. An uncompressed response fails as soon as its
`Content-Length` is over the limit. With a limit set, the client asks for gzip or
deflate only and inflates the body itself, a slice at a time, so a small compressed
response cannot expand to gigabytes in memory before the check. The default is no
limit, because `fetch_bytes()` is also used for static archives of 100 MB and more.
