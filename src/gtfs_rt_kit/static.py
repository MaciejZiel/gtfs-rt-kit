"""Lazy loader for static GTFS archives (``.zip``).

Only the files you actually touch are parsed: opening a feed is cheap, reading
``stops`` parses ``stops.txt`` once and caches the result, and the potentially
large ``stop_times.txt`` is only read when schedule data is requested.
"""

from __future__ import annotations

import csv
import io
import zipfile
from array import array
from collections import OrderedDict, defaultdict
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from datetime import date, datetime
from functools import cached_property
from itertools import pairwise
from os import PathLike
from pathlib import Path
from typing import BinaryIO, TypeAlias
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .errors import StaticGtfsError

__all__ = [
    "Agency",
    "Calendar",
    "CalendarDate",
    "Route",
    "StaticGtfs",
    "Stop",
    "StopTime",
    "Trip",
    "format_gtfs_time",
    "parse_gtfs_time",
]

# Basic and extended (https://developers.google.com/transit/gtfs/reference/extended-route-types)
# route types, reduced to a handful of modes.
_BASIC_MODES = {
    0: "tram",
    1: "subway",
    2: "rail",
    3: "bus",
    4: "ferry",
    5: "cable_tram",
    6: "aerial_lift",
    7: "funicular",
    11: "trolleybus",
    12: "monorail",
}
_EXTENDED_MODES = {
    1: "rail",
    2: "coach",
    4: "subway",
    7: "bus",
    8: "bus",
    9: "tram",
    10: "ferry",
    12: "funicular",
    13: "aerial_lift",
    14: "aerial_lift",
}


def parse_gtfs_time(value: str) -> int:
    """Convert a GTFS ``HH:MM:SS`` time (hours may exceed 23) to seconds after midnight.

    Raises:
        ValueError: if ``value`` is not a valid GTFS time.
    """
    parts = value.strip().split(":")
    if len(parts) != 3 or not all(part.isdigit() for part in parts):
        raise ValueError(f"invalid GTFS time: {value!r}")
    hours, minutes, seconds = (int(part) for part in parts)
    if minutes > 59 or seconds > 59:
        raise ValueError(f"invalid GTFS time: {value!r}")
    return hours * 3600 + minutes * 60 + seconds


def format_gtfs_time(seconds: int) -> str:
    """Inverse of :func:`parse_gtfs_time`."""
    if seconds < 0:
        raise ValueError("GTFS times cannot be negative")
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


@dataclass(frozen=True, slots=True)
class Agency:
    """A row of ``agency.txt``."""

    agency_id: str
    name: str
    url: str
    timezone: str


@dataclass(frozen=True, slots=True)
class Stop:
    """A row of ``stops.txt``."""

    stop_id: str
    name: str
    latitude: float | None = None
    longitude: float | None = None
    code: str | None = None
    parent_station: str | None = None
    location_type: int = 0


@dataclass(frozen=True, slots=True)
class Route:
    """A row of ``routes.txt``."""

    route_id: str
    short_name: str
    long_name: str
    route_type: int
    agency_id: str | None = None
    color: str | None = None
    text_color: str | None = None

    @property
    def name(self) -> str:
        """The short name if present, otherwise the long name."""
        return self.short_name or self.long_name

    @property
    def mode(self) -> str:
        """A coarse transport mode (``"bus"``, ``"tram"``, ``"subway"``, ...)."""
        if self.route_type in _BASIC_MODES:
            return _BASIC_MODES[self.route_type]
        return _EXTENDED_MODES.get(self.route_type // 100, "other")


@dataclass(frozen=True, slots=True)
class Trip:
    """A row of ``trips.txt``."""

    trip_id: str
    route_id: str
    service_id: str
    headsign: str | None = None
    direction_id: int | None = None
    shape_id: str | None = None
    block_id: str | None = None


@dataclass(frozen=True, slots=True)
class StopTime:
    """A row of ``stop_times.txt``; times are seconds after service-day midnight."""

    trip_id: str
    stop_sequence: int
    stop_id: str
    arrival: int | None = None
    departure: int | None = None


@dataclass(frozen=True, slots=True)
class Calendar:
    """A row of ``calendar.txt``: the weekly pattern of a service within a date range."""

    service_id: str
    weekdays: tuple[bool, bool, bool, bool, bool, bool, bool]
    """Whether the service runs on each day of the week, Monday first."""
    start_date: date
    end_date: date

    def runs_on(self, day: date) -> bool:
        """Whether the weekly pattern covers ``day`` (``calendar_dates.txt`` not applied)."""
        return self.start_date <= day <= self.end_date and self.weekdays[day.weekday()]


@dataclass(frozen=True, slots=True)
class CalendarDate:
    """A row of ``calendar_dates.txt``: a service added or removed on one date."""

    service_id: str
    date: date
    exception_type: int
    """``1`` when the service is added on ``date``, ``2`` when it is removed."""

    @property
    def added(self) -> bool:
        """Whether the service runs on ``date`` (exception type 1)."""
        return self.exception_type == 1


_WEEKDAY_COLUMNS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")


_RECENT_TRIPS = 512
"""How many trips ``StaticGtfs.stop_times`` keeps unpacked."""

Source: TypeAlias = "str | PathLike[str] | bytes | BinaryIO"


class StaticGtfs:
    """A static GTFS feed backed by a zip archive.

    Args:
        source: Path to a ``.zip`` file, the archive's bytes, or a binary file object.
        trip_ids: Only keep the stop times of these trips. Rows of other trips in
            ``stop_times.txt`` are skipped while parsing, which saves memory when you
            only care about a few routes. Other files are not filtered.

    Example:
        >>> gtfs = StaticGtfs("warsaw.zip")  # doctest: +SKIP
        >>> gtfs.route("15").mode  # doctest: +SKIP
        'tram'
    """

    def __init__(self, source: Source, *, trip_ids: Iterable[str] | None = None) -> None:
        if isinstance(trip_ids, str):
            raise TypeError("trip_ids must be a collection of trip ids, not a single string")
        self._trip_filter = frozenset(trip_ids) if trip_ids is not None else None
        self._services_by_day: dict[date, frozenset[str]] = {}
        self._recent_stop_times: OrderedDict[str, tuple[StopTime, ...]] = OrderedDict()
        if isinstance(source, bytes):
            self._source: Path | bytes = source
        elif isinstance(source, (str, PathLike)):
            self._source = Path(source)
            if not self._source.is_file():
                raise StaticGtfsError(f"GTFS archive not found: {self._source}")
        else:
            self._source = source.read()
        try:
            with self._open() as archive:
                self._names = frozenset(archive.namelist())
        except zipfile.BadZipFile as error:
            raise StaticGtfsError(f"not a valid GTFS zip archive: {error}") from error

    @classmethod
    def from_bytes(cls, data: bytes) -> StaticGtfs:
        """Load a feed from the bytes of a zip archive."""
        return cls(data)

    def _open(self) -> zipfile.ZipFile:
        if isinstance(self._source, bytes):
            return zipfile.ZipFile(io.BytesIO(self._source))
        return zipfile.ZipFile(self._source)

    @property
    def files(self) -> frozenset[str]:
        """Names of the files contained in the archive."""
        return self._names

    def has_file(self, name: str) -> bool:
        """Whether the archive contains ``name`` (for example ``"shapes.txt"``)."""
        return name in self._names

    def rows(self, name: str) -> Iterator[dict[str, str]]:
        """Stream the rows of any CSV file of the archive as dictionaries.

        Raises:
            StaticGtfsError: if the file does not exist.
        """
        if name not in self._names:
            raise StaticGtfsError(f"GTFS archive has no {name}")
        with (
            self._open() as archive,
            io.TextIOWrapper(archive.open(name), encoding="utf-8-sig", newline="") as text,
        ):
            for row in csv.DictReader(text):
                yield {key.strip(): (value or "").strip() for key, value in row.items() if key}

    # -- agencies ---------------------------------------------------------------

    @cached_property
    def agencies(self) -> Mapping[str, Agency]:
        """Agencies keyed by ``agency_id`` (an empty id when the column is omitted)."""
        result: dict[str, Agency] = {}
        for row in self.rows("agency.txt"):
            agency = Agency(
                agency_id=row.get("agency_id", ""),
                name=_required(row, "agency_name", "agency.txt"),
                url=row.get("agency_url", ""),
                timezone=_required(row, "agency_timezone", "agency.txt"),
            )
            result[agency.agency_id] = agency
        return result

    @cached_property
    def timezone(self) -> ZoneInfo:
        """Timezone of the feed, taken from the first agency."""
        agency = next(iter(self.agencies.values()), None)
        if agency is None:
            raise StaticGtfsError("agency.txt has no rows")
        try:
            return ZoneInfo(agency.timezone)
        except (ZoneInfoNotFoundError, ValueError) as error:
            raise StaticGtfsError(f"unknown agency timezone: {agency.timezone!r}") from error

    # -- stops ------------------------------------------------------------------

    @cached_property
    def stops(self) -> Mapping[str, Stop]:
        """Stops keyed by ``stop_id``."""
        result: dict[str, Stop] = {}
        for row in self.rows("stops.txt"):
            stop_id = _required(row, "stop_id", "stops.txt")
            result[stop_id] = Stop(
                stop_id=stop_id,
                name=row.get("stop_name", ""),
                latitude=_float(row.get("stop_lat")),
                longitude=_float(row.get("stop_lon")),
                code=row.get("stop_code") or None,
                parent_station=row.get("parent_station") or None,
                location_type=_int(row.get("location_type")) or 0,
            )
        return result

    def stop(self, stop_id: str) -> Stop | None:
        """The stop with ``stop_id``, if any."""
        return self.stops.get(stop_id)

    # -- routes -----------------------------------------------------------------

    @cached_property
    def routes(self) -> Mapping[str, Route]:
        """Routes keyed by ``route_id``."""
        result: dict[str, Route] = {}
        for row in self.rows("routes.txt"):
            route_id = _required(row, "route_id", "routes.txt")
            route_type = _int(row.get("route_type"))
            if route_type is None:
                raise StaticGtfsError(f"routes.txt: route {route_id!r} has no route_type")
            result[route_id] = Route(
                route_id=route_id,
                short_name=row.get("route_short_name", ""),
                long_name=row.get("route_long_name", ""),
                route_type=route_type,
                agency_id=row.get("agency_id") or None,
                color=row.get("route_color") or None,
                text_color=row.get("route_text_color") or None,
            )
        return result

    def route(self, route_id: str) -> Route | None:
        """The route with ``route_id``, if any."""
        return self.routes.get(route_id)

    @cached_property
    def _routes_by_name(self) -> Mapping[str, tuple[Route, ...]]:
        index: dict[str, list[Route]] = defaultdict(list)
        for route in self.routes.values():
            if route.short_name:
                index[route.short_name.casefold()].append(route)
        return {name: tuple(routes) for name, routes in index.items()}

    def routes_by_short_name(self, short_name: str) -> tuple[Route, ...]:
        """Routes whose short name equals ``short_name`` (case-insensitive)."""
        return self._routes_by_name.get(short_name.casefold(), ())

    def find_route(self, key: str) -> Route | None:
        """Look a route up by id first, then by short name."""
        route = self.route(key)
        if route is not None:
            return route
        matches = self.routes_by_short_name(key)
        return matches[0] if matches else None

    # -- trips ------------------------------------------------------------------

    @cached_property
    def trips(self) -> Mapping[str, Trip]:
        """Trips keyed by ``trip_id``."""
        result: dict[str, Trip] = {}
        for row in self.rows("trips.txt"):
            trip_id = _required(row, "trip_id", "trips.txt")
            result[trip_id] = Trip(
                trip_id=trip_id,
                route_id=_required(row, "route_id", "trips.txt"),
                service_id=row.get("service_id", ""),
                headsign=row.get("trip_headsign") or None,
                direction_id=_int(row.get("direction_id")),
                shape_id=row.get("shape_id") or None,
                block_id=row.get("block_id") or None,
            )
        return result

    def trip(self, trip_id: str) -> Trip | None:
        """The trip with ``trip_id``, if any."""
        return self.trips.get(trip_id)

    @cached_property
    def _trips_by_route(self) -> Mapping[str, tuple[Trip, ...]]:
        index: dict[str, list[Trip]] = defaultdict(list)
        for trip in self.trips.values():
            index[trip.route_id].append(trip)
        return {route_id: tuple(trips) for route_id, trips in index.items()}

    def trips_for_route(
        self, route_id: str, *, service_date: date | None = None
    ) -> tuple[Trip, ...]:
        """Trips of ``route_id`` in file order.

        With ``service_date``, only trips whose service runs on that date
        (see :meth:`services_on`).
        """
        trips = self._trips_by_route.get(route_id, ())
        if service_date is None:
            return trips
        services = self.services_on(service_date)
        return tuple(trip for trip in trips if trip.service_id in services)

    # -- calendar ---------------------------------------------------------------

    @property
    def has_calendar(self) -> bool:
        """Whether the archive has ``calendar.txt`` or ``calendar_dates.txt``."""
        return self.has_file("calendar.txt") or self.has_file("calendar_dates.txt")

    @cached_property
    def calendar(self) -> Mapping[str, Calendar]:
        """Rows of ``calendar.txt`` keyed by ``service_id`` (empty if the file is absent)."""
        if not self.has_file("calendar.txt"):
            return {}
        result: dict[str, Calendar] = {}
        for row in self.rows("calendar.txt"):
            service_id = _required(row, "service_id", "calendar.txt")
            mon, tue, wed, thu, fri, sat, sun = (row.get(day) == "1" for day in _WEEKDAY_COLUMNS)
            result[service_id] = Calendar(
                service_id=service_id,
                weekdays=(mon, tue, wed, thu, fri, sat, sun),
                start_date=_date(row, "start_date", "calendar.txt"),
                end_date=_date(row, "end_date", "calendar.txt"),
            )
        return result

    @cached_property
    def calendar_dates(self) -> tuple[CalendarDate, ...]:
        """Rows of ``calendar_dates.txt`` in file order (empty if the file is absent)."""
        if not self.has_file("calendar_dates.txt"):
            return ()
        result: list[CalendarDate] = []
        for row in self.rows("calendar_dates.txt"):
            exception_type = _int(row.get("exception_type"))
            if exception_type not in {1, 2}:
                raise StaticGtfsError(
                    f"calendar_dates.txt: invalid exception_type {row.get('exception_type')!r}"
                )
            result.append(
                CalendarDate(
                    service_id=_required(row, "service_id", "calendar_dates.txt"),
                    date=_date(row, "date", "calendar_dates.txt"),
                    exception_type=exception_type,
                )
            )
        return tuple(result)

    @cached_property
    def _exceptions_by_date(self) -> Mapping[date, tuple[CalendarDate, ...]]:
        index: dict[date, list[CalendarDate]] = defaultdict(list)
        for exception in self.calendar_dates:
            index[exception.date].append(exception)
        return {day: tuple(rows) for day, rows in index.items()}

    def services_on(self, day: date) -> frozenset[str]:
        """Ids of the services that run on ``day``.

        The weekly patterns of ``calendar.txt`` apply first, then the additions and
        removals of ``calendar_dates.txt``.

        Raises:
            StaticGtfsError: if the archive has neither calendar file.
        """
        cached = self._services_by_day.get(day)
        if cached is not None:
            return cached
        if not self.has_calendar:
            raise StaticGtfsError("GTFS archive has neither calendar.txt nor calendar_dates.txt")
        services = {entry.service_id for entry in self.calendar.values() if entry.runs_on(day)}
        for exception in self._exceptions_by_date.get(day, ()):
            if exception.added:
                services.add(exception.service_id)
            else:
                services.discard(exception.service_id)
        result = self._services_by_day[day] = frozenset(services)
        return result

    # -- stop times -------------------------------------------------------------

    @cached_property
    def _stop_times(self) -> Mapping[str, _TripStopTimes]:
        # Stop times are by far the largest file (millions of rows for a big city), so
        # they are not kept as StopTime objects: each trip stores its stop ids (one
        # shared string per distinct id) and an int32 array of (sequence, arrival,
        # departure) triples, with -1 for a missing time. StopTime objects are built
        # on access by stop_times(). This keeps ~30 B per row instead of ~260 B.
        trips: dict[str, tuple[list[str], array[int]]] = {}
        shared_ids: dict[str, str] = {}
        name = "stop_times.txt"
        keep = self._trip_filter
        records = self._records(
            name, ("trip_id", "stop_sequence", "stop_id", "arrival_time", "departure_time")
        )
        for trip_id, sequence_text, stop_id, arrival, departure in records:
            if not trip_id:
                raise StaticGtfsError(f"{name}: missing required column 'trip_id'")
            if keep is not None and trip_id not in keep:
                continue
            sequence = _int(sequence_text)
            if sequence is None:
                raise StaticGtfsError(f"{name}: trip {trip_id!r} row has no stop_sequence")
            if not stop_id:
                raise StaticGtfsError(f"{name}: missing required column 'stop_id'")
            entry = trips.get(trip_id)
            if entry is None:
                entry = trips[trip_id] = ([], array("i"))
            entry[0].append(shared_ids.setdefault(stop_id, stop_id))
            arrival_seconds = _time(arrival)
            departure_seconds = _time(departure)
            try:
                entry[1].extend(
                    (
                        sequence,
                        -1 if arrival_seconds is None else arrival_seconds,
                        -1 if departure_seconds is None else departure_seconds,
                    )
                )
            except OverflowError as error:
                raise StaticGtfsError(
                    f"{name}: trip {trip_id!r} has a value too large for stop_sequence or a time"
                ) from error
        return {trip_id: _TripStopTimes.build(*entry) for trip_id, entry in trips.items()}

    def stop_times(self, trip_id: str) -> tuple[StopTime, ...]:
        """Scheduled stop times of ``trip_id`` ordered by ``stop_sequence``.

        The first call parses ``stop_times.txt`` and indexes it by trip.
        """
        cached = self._recent_stop_times.get(trip_id)
        if cached is not None:
            self._recent_stop_times.move_to_end(trip_id)
            return cached
        entry = self._stop_times.get(trip_id)
        if entry is None:
            return ()
        rows = entry.unpack(trip_id)
        # Keep the last few hundred trips unpacked: matching a feed asks for the same
        # trips again and again, while unpacking every trip would undo the compact storage.
        self._recent_stop_times[trip_id] = rows
        if len(self._recent_stop_times) > _RECENT_TRIPS:
            self._recent_stop_times.popitem(last=False)
        return rows

    def _records(self, name: str, columns: tuple[str, ...]) -> Iterator[tuple[str, ...]]:
        """Stream selected columns of a CSV file as stripped strings (``""`` if absent).

        A leaner alternative to :meth:`rows` for large files: no dict per row.
        """
        if name not in self._names:
            raise StaticGtfsError(f"GTFS archive has no {name}")
        with (
            self._open() as archive,
            io.TextIOWrapper(archive.open(name), encoding="utf-8-sig", newline="") as text,
        ):
            reader = csv.reader(text)
            header = [column.strip() for column in next(reader, [])]
            indexes = [header.index(column) if column in header else -1 for column in columns]
            for row in reader:
                if not row:
                    continue
                size = len(row)
                yield tuple(row[index].strip() if 0 <= index < size else "" for index in indexes)


class _TripStopTimes:
    """Compact stop times of one trip; see ``StaticGtfs._stop_times``."""

    __slots__ = ("numbers", "stop_ids")

    def __init__(self, stop_ids: tuple[str, ...], numbers: array[int]) -> None:
        self.stop_ids = stop_ids
        self.numbers = numbers

    @classmethod
    def build(cls, stop_ids: list[str], numbers: array[int]) -> _TripStopTimes:
        sequences = numbers[0::3]
        if any(a > b for a, b in pairwise(sequences)):
            order = sorted(range(len(stop_ids)), key=sequences.__getitem__)
            stop_ids = [stop_ids[i] for i in order]
            numbers = array("i", (numbers[3 * i + k] for i in order for k in range(3)))
        return cls(tuple(stop_ids), array("i", numbers))

    def unpack(self, trip_id: str) -> tuple[StopTime, ...]:
        numbers = self.numbers
        return tuple(
            StopTime(
                trip_id=trip_id,
                stop_sequence=numbers[3 * i],
                stop_id=stop_id,
                arrival=None if numbers[3 * i + 1] < 0 else numbers[3 * i + 1],
                departure=None if numbers[3 * i + 2] < 0 else numbers[3 * i + 2],
            )
            for i, stop_id in enumerate(self.stop_ids)
        )


def _required(row: Mapping[str, str], column: str, filename: str) -> str:
    value = row.get(column, "")
    if not value:
        raise StaticGtfsError(f"{filename}: missing required column {column!r}")
    return value


def _date(row: Mapping[str, str], column: str, filename: str) -> date:
    value = _required(row, column, filename)
    try:
        return datetime.strptime(value, "%Y%m%d").date()
    except ValueError as error:
        raise StaticGtfsError(f"{filename}: invalid {column} {value!r}") from error


def _float(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return float(value)
    except ValueError:
        return None


def _int(value: str | None) -> int | None:
    if not value:
        return None
    try:
        return int(value)
    except ValueError:
        return None


def _time(value: str | None) -> int | None:
    if not value:
        return None
    try:
        return parse_gtfs_time(value)
    except ValueError as error:
        raise StaticGtfsError(f"stop_times.txt: {error}") from error
