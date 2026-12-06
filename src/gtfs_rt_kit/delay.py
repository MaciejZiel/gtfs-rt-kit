"""Delay computation: realtime predictions compared with the static schedule."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Literal
from zoneinfo import ZoneInfo

from .models import StopTimeEvent, StopTimeUpdate, TripUpdate, VehiclePosition
from .static import StaticGtfs, StopTime

__all__ = [
    "StopDelay",
    "estimate_vehicle_delay",
    "resolve_service_date",
    "scheduled_datetime",
    "service_date_of",
    "trip_delays",
]


@dataclass(frozen=True, slots=True)
class StopDelay:
    """Delay of one stop of a trip, in seconds (positive means late)."""

    stop_sequence: int | None
    stop_id: str | None
    event: Literal["arrival", "departure"] | None
    scheduled: datetime | None
    predicted: datetime | None
    delay: int | None
    skipped: bool = False


def scheduled_datetime(service_date: date, seconds: int, tz: ZoneInfo) -> datetime:
    """Absolute time of a GTFS stop time.

    GTFS times count from "noon minus 12 hours" of the service day, which differs
    from midnight on days with a daylight-saving change, and may exceed 24:00:00.
    """
    noon = datetime.combine(service_date, time(12), tzinfo=tz)
    start = noon.astimezone(timezone.utc) - timedelta(hours=12)
    return (start + timedelta(seconds=seconds)).astimezone(tz)


def service_date_of(update: TripUpdate | VehiclePosition, tz: ZoneInfo) -> date | None:
    """Service date from the trip's ``start_date`` or, failing that, the local timestamp date.

    The local date is wrong for trips scheduled past midnight (``25:10:00``); prefer
    :func:`resolve_service_date`, which also looks at the schedule.
    """
    trip = update.trip
    if trip is not None and trip.start_date:
        return datetime.strptime(trip.start_date, "%Y%m%d").date()
    if update.timestamp is not None:
        return update.timestamp.astimezone(tz).date()
    return None


def resolve_service_date(update: TripUpdate | VehiclePosition, static: StaticGtfs) -> date | None:
    """Service date of the trip instance that ``update`` describes.

    The trip's ``start_date`` wins when the feed sets it. Otherwise the local date of
    the update (``d``), the day before and the day after are candidates: a trip
    scheduled at ``25:10:00`` runs on the calendar day after its service day, and
    producers publish predictions for tomorrow's first trips before midnight.

    When the archive has calendar files, candidates on which the trip's service does
    not run are dropped (unless that would drop all of them). Of the rest, the
    candidate whose scheduled span (first to last stop) lies closest to the update's
    time is chosen; on a tie, ``d`` wins, then ``d - 1``.

    The update's time is its ``timestamp`` or, for a trip update without one, the first
    predicted time among its stop time updates. Returns ``None`` when neither is known.
    """
    schedule = static.stop_times(update.trip_id) if update.trip_id else ()
    return _resolve_service_date(update, static, schedule)


def _resolve_service_date(
    update: TripUpdate | VehiclePosition, static: StaticGtfs, schedule: tuple[StopTime, ...]
) -> date | None:
    trip = update.trip
    if trip is not None and trip.start_date:
        return datetime.strptime(trip.start_date, "%Y%m%d").date()
    moment = _reference_time(update)
    if moment is None:
        return None
    tz = static.timezone
    today = moment.astimezone(tz).date()
    seconds = [
        value for row in schedule for value in (row.arrival, row.departure) if value is not None
    ]
    if not seconds:
        return today
    first, last = min(seconds), max(seconds)

    def distance(day: date) -> float:
        start = scheduled_datetime(day, first, tz)
        end = scheduled_datetime(day, last, tz)
        if moment < start:
            return (start - moment).total_seconds()
        return max((moment - end).total_seconds(), 0.0)

    one_day = timedelta(days=1)
    candidates = [today, today - one_day, today + one_day]
    # trips.txt is only needed for the calendar check; archives without it still work.
    if update.trip_id and static.has_calendar and static.has_file("trips.txt"):
        static_trip = static.trip(update.trip_id)
        if static_trip is not None:
            running = [
                day for day in candidates if static_trip.service_id in static.services_on(day)
            ]
            candidates = running or candidates
    return min(candidates, key=distance)


def _reference_time(update: TripUpdate | VehiclePosition) -> datetime | None:
    if update.timestamp is not None:
        return update.timestamp
    if isinstance(update, TripUpdate):
        for stop in update.stop_time_updates:
            for event in (stop.arrival, stop.departure):
                if event is not None and event.time is not None:
                    return event.time
    return None


def trip_delays(
    update: TripUpdate, static: StaticGtfs, *, service_date: date | None = None
) -> tuple[StopDelay, ...]:
    """Per-stop delays of a trip update compared with ``stop_times.txt``.

    For each stop time update the arrival is used when present, otherwise the
    departure. An explicit ``delay`` in the feed wins over ``time - scheduled``.
    Stops that cannot be matched to the schedule keep the feed's own delay, if any.
    Without ``service_date``, the date comes from :func:`resolve_service_date`.
    """
    tz = static.timezone
    schedule = static.stop_times(update.trip_id) if update.trip_id else ()
    day = service_date or _resolve_service_date(update, static, schedule)
    matched = _match_schedule(update.stop_time_updates, schedule, day, tz)
    return tuple(
        _stop_delay(stop_update, scheduled_stop, day, tz)
        for stop_update, scheduled_stop in zip(update.stop_time_updates, matched, strict=True)
    )


def _match_schedule(
    updates: tuple[StopTimeUpdate, ...],
    schedule: tuple[StopTime, ...],
    day: date | None,
    tz: ZoneInfo,
) -> list[StopTime | None]:
    """The scheduled stop of each update, walking the schedule in visit order.

    Updates are sorted by stop sequence (the specification requires it), so an update
    that only names a stop is matched to a visit after the previous match. When a stop
    is visited more than once (a loop) and the update has a predicted time, the visit
    scheduled closest to that time wins; this also handles an update that only lists
    the final terminus. Without a time, the first remaining visit wins. Matching never
    moves backwards, so one out-of-order update does not shift the ones after it.
    """
    position = {row.stop_sequence: index for index, row in enumerate(schedule)}
    matched: list[StopTime | None] = []
    cursor = 0
    for update in updates:
        index: int | None = None
        if update.stop_sequence is not None:
            index = position.get(update.stop_sequence)
        elif update.stop_id:
            visits = [i for i, row in enumerate(schedule) if row.stop_id == update.stop_id]
            # Out-of-order feeds: with no visit left ahead, prefer the one nearest behind.
            candidates = [i for i in visits if i >= cursor] or visits[::-1]
            index = _closest_visit(update, candidates, schedule, day, tz)
        if index is None:
            matched.append(None)
            continue
        matched.append(schedule[index])
        cursor = max(cursor, index + 1)
    return matched


def _closest_visit(
    update: StopTimeUpdate,
    candidates: list[int],
    schedule: tuple[StopTime, ...],
    day: date | None,
    tz: ZoneInfo,
) -> int | None:
    if not candidates:
        return None
    event = update.arrival or update.departure
    if len(candidates) == 1 or day is None or event is None or event.time is None:
        return candidates[0]
    predicted = event.time

    def gap(index: int) -> float:
        row = schedule[index]
        seconds = row.arrival if row.arrival is not None else row.departure
        if seconds is None:
            return float("inf")
        return abs((predicted - scheduled_datetime(day, seconds, tz)).total_seconds())

    return min(candidates, key=gap)


def _stop_delay(
    update: StopTimeUpdate,
    scheduled_stop: StopTime | None,
    day: date | None,
    tz: ZoneInfo,
) -> StopDelay:
    stop_id = update.stop_id or (scheduled_stop.stop_id if scheduled_stop else None)
    if update.schedule_relationship in {"SKIPPED", "NO_DATA"}:
        return StopDelay(
            stop_sequence=update.stop_sequence,
            stop_id=stop_id,
            event=None,
            scheduled=None,
            predicted=None,
            delay=None,
            skipped=update.schedule_relationship == "SKIPPED",
        )

    event: StopTimeEvent | None
    kind: Literal["arrival", "departure"] | None
    if update.arrival is not None:
        event, kind = update.arrival, "arrival"
    elif update.departure is not None:
        event, kind = update.departure, "departure"
    else:
        event, kind = None, None

    scheduled: datetime | None = None
    if scheduled_stop is not None and day is not None and kind is not None:
        primary = scheduled_stop.arrival if kind == "arrival" else scheduled_stop.departure
        fallback = scheduled_stop.departure if kind == "arrival" else scheduled_stop.arrival
        seconds = primary if primary is not None else fallback
        if seconds is not None:
            scheduled = scheduled_datetime(day, seconds, tz)
    if scheduled is None and event is not None and event.scheduled_time is not None:
        scheduled = event.scheduled_time.astimezone(tz)

    delay: int | None = None
    predicted: datetime | None = None
    if event is not None:
        if event.delay is not None:
            delay = event.delay
        elif event.time is not None and scheduled is not None:
            delay = round((event.time - scheduled).total_seconds())
        if event.time is not None:
            predicted = event.time.astimezone(tz)
        elif scheduled is not None and delay is not None:
            predicted = scheduled + timedelta(seconds=delay)

    return StopDelay(
        stop_sequence=update.stop_sequence,
        stop_id=stop_id,
        event=kind,
        scheduled=scheduled,
        predicted=predicted,
        delay=delay,
    )


def estimate_vehicle_delay(
    vehicle: VehiclePosition, static: StaticGtfs, *, service_date: date | None = None
) -> int | None:
    """Rough delay of a vehicle: its timestamp minus the scheduled time at its current stop.

    Only meaningful for vehicles reported ``STOPPED_AT`` (or with no status) at a stop;
    returns ``None`` when the trip, stop or timestamp is unknown.
    """
    if vehicle.trip_id is None or vehicle.timestamp is None:
        return None
    if vehicle.current_status not in {None, "STOPPED_AT"}:
        return None
    times: list[int] = []
    for row in static.stop_times(vehicle.trip_id):
        if vehicle.current_stop_sequence is not None:
            at_stop = row.stop_sequence == vehicle.current_stop_sequence
        else:
            at_stop = row.stop_id == vehicle.stop_id
        seconds = row.arrival if row.arrival is not None else row.departure
        if at_stop and seconds is not None:
            times.append(seconds)
    if not times:
        return None
    tz = static.timezone
    day = service_date or resolve_service_date(vehicle, static)
    if day is None:
        return None
    timestamp = vehicle.timestamp
    # A loop trip visits its terminus twice: take the visit closest to the report.
    delays = (round((timestamp - scheduled_datetime(day, t, tz)).total_seconds()) for t in times)
    return min(delays, key=abs)
