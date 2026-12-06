# Matching and delays

## Vehicles to trips and routes

```python
from gtfs_rt_kit import filter_by_route, match_vehicles

matched = match_vehicles(feed, gtfs)
for item in filter_by_route(matched, "15"):
    print(item.vehicle.vehicle_id, item.line, item.mode, item.trip and item.trip.headsign)
```

The route of a vehicle is resolved from its trip descriptor's `route_id`, then from the
static trip, then from an optional `route_hint` callable. Each candidate is looked up as
a route id first and as a short name second. `filter_by_route()` compares route ids,
short names and raw route keys case-insensitively.

Some feeds encode the line elsewhere. The Warsaw feed, for instance, uses vehicle ids
like `V/15/7`; pass `route_hint=gtfs_rt_kit.warsaw.route_from_vehicle_id`, or write your
own `Callable[[VehiclePosition], str | None]`.

## Delays of a trip update

```python
from gtfs_rt_kit import trip_delays

update = feed.trip_update_for(trip_id)
for stop in trip_delays(update, gtfs):
    print(stop.stop_id, stop.event, stop.scheduled, stop.predicted, stop.delay)
```

For each stop time update the arrival is used when present, otherwise the departure.
An explicit `delay` in the feed wins; otherwise the delay is `time - scheduled`. Skipped
stops are flagged with `skipped=True`.

Updates that carry a `stop_sequence` are matched by it. Updates with only a `stop_id`
may be ambiguous on a loop line, where the first and last stop are the same. The
updates of a trip are matched together: they must follow the schedule order, and
among the orders that fit, the one with predicted times closest to the schedule wins.
A loop trip running 15 minutes late therefore keeps its first and last stop apart.
A single update for a doubly visited stop is still a guess; see
[Limitations](limitations.md#matching-and-delays).

### Service date

Scheduled times are relative to a service day, and a night trip at `25:10:00` runs on
the calendar day after it. The service date is, in order:

1. `service_date=` if you pass it;
2. the trip's `start_date` from the feed;
3. otherwise [`resolve_service_date`][gtfs_rt_kit.delay.resolve_service_date] picks
   between the local date of the update, the day before and the day after: days on
   which the calendar says the trip does not run are dropped, then the day whose
   scheduled span is closest to the update's time wins.

Scheduled times follow the GTFS definition ("noon minus 12 hours"), so days with a
daylight-saving change come out right as well.

## Delay of a vehicle

`estimate_vehicle_delay(vehicle, gtfs)` compares a vehicle's timestamp with the
scheduled time at its current stop. It is a rough estimate that only applies when the
vehicle is stopped at (or reported at) a stop of a known trip; otherwise it returns
`None`.
