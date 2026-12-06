"""Delay computation: realtime predictions compared with the static schedule."""

from __future__ import annotations

from collections import defaultdict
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
    """The scheduled stop of each update.

    An update with a ``stop_sequence`` can only match that row; one with only a
    ``stop_id`` can match any visit of the stop, which matters on loop lines. Updates
    are sorted by stop sequence (the specification requires it), so the visits are
    chosen together: as many updates as possible get rows in schedule order, and
    among those assignments the one with the smallest total gap between predicted and
    scheduled times wins (earlier visits win ties, e.g. without predicted times).
    Updates that do not fit the order (a non-conforming feed) are matched on their own
    to the visit closest in time.
    """
    by_sequence = {row.stop_sequence: index for index, row in enumerate(schedule)}
    visits: dict[str, list[int]] = defaultdict(list)
    for index, row in enumerate(schedule):
        visits[row.stop_id].append(index)

    def candidates(update: StopTimeUpdate) -> list[int]:
        if update.stop_sequence is not None:
            index = by_sequence.get(update.stop_sequence)
            return [] if index is None else [index]
        return visits.get(update.stop_id, []) if update.stop_id else []

    scheduled_at: dict[int, datetime | None] = {}

    def gap(update: StopTimeUpdate, index: int) -> float:
        event = update.arrival or update.departure
        if event is None or event.time is None or day is None:
            return 0.0
        if index not in scheduled_at:
            row = schedule[index]
            seconds = row.arrival if row.arrival is not None else row.departure
            scheduled_at[index] = None if seconds is None else scheduled_datetime(day, seconds, tz)
        scheduled = scheduled_at[index]
        return 0.0 if scheduled is None else abs((event.time - scheduled).total_seconds())

    options = [candidates(update) for update in updates]
    if all(len(found) <= 1 for found in options):
        # No stop is ambiguous (the usual case): nothing to choose.
        return [schedule[found[0]] if found else None for found in options]

    # Dynamic programming over the updates. A state is keyed by the last schedule
    # index used (-1: none yet) and holds (penalty for updates left out of the order,
    # total gap). Leaving out an update with an explicit stop_sequence costs more,
    # because its position is certain. Each step records, per state, the previous
    # state and the index chosen, so the best assignment can be walked back.
    states: dict[int, tuple[int, float]] = {-1: (0, 0.0)}
    steps: list[dict[int, tuple[int, int | None]]] = []
    for update, found in zip(updates, options, strict=True):
        penalty = (2 if update.stop_sequence is not None else 1) if found else 0
        following: dict[int, tuple[int, float]] = {}
        back: dict[int, tuple[int, int | None]] = {}
        for last in sorted(states):
            skipped, total = states[last]
            moves: list[tuple[int, tuple[int, float], int | None]] = [
                (last, (skipped + penalty, total), None)
            ]
            moves += [
                (index, (skipped, total + gap(update, index)), index)
                for index in found
                if index > last
            ]
            for key, score, chosen in moves:
                if key not in following or score < following[key]:
                    following[key] = score
                    back[key] = (last, chosen)
        states = following
        steps.append(back)

    key = min(sorted(states), key=states.__getitem__)
    chosen_indexes: list[int | None] = []
    for back in reversed(steps):
        key, chosen = back[key]
        chosen_indexes.append(chosen)
    chosen_indexes.reverse()

    matched: list[StopTime | None] = []
    for update, found, position in zip(updates, options, chosen_indexes, strict=True):
        if position is None and found:
            # Out of order: match on its own, to the visit closest in time.
            position = min(found, key=lambda i: gap(update, i))
        matched.append(schedule[position] if position is not None else None)
    return matched


def _stop_delay(
    update: StopTimeUpdate,
    scheduled_stop: StopTime | None,
    day: date | None,
    tz: ZoneInfo,
) -> StopDelay:
    stop_id = update.stop_id or (scheduled_stop.stop_id if scheduled_stop else None)
    stop_sequence = update.stop_sequence
    if stop_sequence is None and scheduled_stop is not None:
        stop_sequence = scheduled_stop.stop_sequence
    if update.schedule_relationship in {"SKIPPED", "NO_DATA"}:
        return StopDelay(
            stop_sequence=stop_sequence,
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
        stop_sequence=stop_sequence,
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
