from __future__ import annotations

from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest

from gtfs_rt_kit import (
    StopTimeEvent,
    StopTimeUpdate,
    TripDescriptor,
    TripUpdate,
    VehiclePosition,
    parse_feed,
)
from gtfs_rt_kit.delay import (
    estimate_vehicle_delay,
    resolve_service_date,
    scheduled_datetime,
    service_date_of,
    trip_delays,
)
from gtfs_rt_kit.static import StaticGtfs

WARSAW = ZoneInfo("Europe/Warsaw")
DAY = date(2026, 10, 12)


@pytest.fixture
def gtfs(static_zip_bytes: bytes) -> StaticGtfs:
    return StaticGtfs(static_zip_bytes)


def test_scheduled_datetime_handles_overnight_and_dst() -> None:
    assert scheduled_datetime(DAY, 8 * 3600, WARSAW) == datetime(2026, 10, 12, 8, tzinfo=WARSAW)
    after_midnight = scheduled_datetime(DAY, 24 * 3600 + 600, WARSAW)
    assert after_midnight == datetime(2026, 10, 13, 0, 10, tzinfo=WARSAW)
    # 2026-10-25: clocks go back at 03:00, so "noon minus 12h" is 01:00 local time.
    fall_back = scheduled_datetime(date(2026, 10, 25), 0, WARSAW)
    assert fall_back == datetime(2026, 10, 25, 1, tzinfo=WARSAW)
    # 2026-03-29: clocks go forward at 02:00, so the service day starts at 23:00 the day before.
    spring_forward = scheduled_datetime(date(2026, 3, 29), 0, WARSAW)
    assert spring_forward == datetime(2026, 3, 28, 23, tzinfo=WARSAW)


def test_trip_delays(trip_updates_bytes: bytes, gtfs: StaticGtfs) -> None:
    feed = parse_feed(trip_updates_bytes)
    update = feed.trip_update_for("T15-1")
    assert update is not None
    first, second, third = trip_delays(update, gtfs)

    assert first.event == "departure"
    assert first.delay == 60
    assert first.scheduled == datetime(2026, 10, 12, 8, 0, tzinfo=WARSAW)
    assert first.predicted == datetime(2026, 10, 12, 8, 1, tzinfo=WARSAW)

    assert second.event == "arrival"
    assert second.delay == 150
    assert second.predicted == datetime(2026, 10, 12, 8, 7, 30, tzinfo=WARSAW)

    assert third.delay == 120
    assert third.stop_id == "S3"
    assert not third.skipped


def test_overnight_trip_and_skipped_stop(trip_updates_bytes: bytes, gtfs: StaticGtfs) -> None:
    update = parse_feed(trip_updates_bytes).trip_update_for("T15-NIGHT")
    assert update is not None
    skipped, night = trip_delays(update, gtfs)
    assert skipped.skipped
    assert skipped.delay is None
    assert skipped.event is None
    assert night.scheduled == datetime(2026, 10, 13, 0, 10, tzinfo=WARSAW)
    assert night.delay == 120


def test_unknown_trip_keeps_feed_delay(trip_updates_bytes: bytes, gtfs: StaticGtfs) -> None:
    update = parse_feed(trip_updates_bytes).trip_update_for("UNKNOWN")
    assert update is not None
    (only,) = trip_delays(update, gtfs, service_date=DAY)
    assert only.delay == 30
    assert only.scheduled is None
    assert only.predicted is None
    assert only.stop_id is None


def test_match_by_stop_id_and_fallbacks(gtfs: StaticGtfs) -> None:
    update = TripUpdate(
        entity_id="x",
        trip=TripDescriptor(trip_id="T175-1"),
        stop_time_updates=(
            # Matched by stop id, arrival missing in schedule -> falls back to departure.
            StopTimeUpdate(stop_id="S4", arrival=StopTimeEvent(delay=-30)),
            # Untimed stop with a feed-provided scheduled time.
            StopTimeUpdate(
                stop_sequence=2,
                arrival=StopTimeEvent(
                    time=datetime(2026, 10, 12, 6, 20, tzinfo=ZoneInfo("UTC")),
                    scheduled_time=datetime(2026, 10, 12, 6, 15, tzinfo=ZoneInfo("UTC")),
                ),
            ),
            StopTimeUpdate(stop_sequence=3),
            StopTimeUpdate(stop_sequence=1, schedule_relationship="NO_DATA"),
        ),
    )
    airport, untimed, empty, no_data = trip_delays(update, gtfs, service_date=DAY)
    assert airport.stop_sequence == 3  # taken from the matched schedule row
    assert airport.scheduled == datetime(2026, 10, 12, 8, 30, tzinfo=WARSAW)
    assert airport.delay == -30
    assert airport.predicted == datetime(2026, 10, 12, 8, 29, 30, tzinfo=WARSAW)
    assert untimed.stop_id == "S3"
    assert untimed.delay == 300
    assert empty.event is None
    assert empty.delay is None
    assert no_data.event is None
    assert not no_data.skipped


def test_departure_only_schedule_falls_back_to_arrival(gtfs: StaticGtfs) -> None:
    update = TripUpdate(
        entity_id="x",
        trip=TripDescriptor(trip_id="T15-NIGHT", start_date="20261012"),
        stop_time_updates=(StopTimeUpdate(stop_sequence=2, departure=StopTimeEvent(delay=10)),),
    )
    (only,) = trip_delays(update, gtfs)
    assert only.scheduled == datetime(2026, 10, 13, 0, 15, tzinfo=WARSAW)


def test_service_date_of() -> None:
    assert service_date_of(TripUpdate("x", TripDescriptor(start_date="20261012")), WARSAW) == DAY
    late = VehiclePosition(
        entity_id="v", timestamp=datetime(2026, 10, 12, 22, 30, tzinfo=ZoneInfo("UTC"))
    )
    assert service_date_of(late, WARSAW) == date(2026, 10, 13)
    assert service_date_of(VehiclePosition(entity_id="v"), WARSAW) is None


def test_trip_without_date_has_no_schedule(gtfs: StaticGtfs) -> None:
    update = TripUpdate(
        entity_id="x",
        trip=TripDescriptor(trip_id="T15-1"),
        stop_time_updates=(StopTimeUpdate(stop_sequence=1, arrival=StopTimeEvent(delay=5)),),
    )
    (only,) = trip_delays(update, gtfs)
    assert only.scheduled is None
    assert only.delay == 5


def test_estimate_vehicle_delay(vehicles_bytes: bytes, gtfs: StaticGtfs) -> None:
    feed = parse_feed(vehicles_bytes)
    v1 = feed.vehicles[0]
    # Stopped at S2 at 08:05:50, scheduled arrival 08:05:00.
    assert estimate_vehicle_delay(v1, gtfs) == 50
    assert estimate_vehicle_delay(feed.vehicles[2], gtfs) is None


def test_estimate_vehicle_delay_edge_cases(gtfs: StaticGtfs) -> None:
    moment = datetime(2026, 10, 12, 8, 1, tzinfo=WARSAW)
    by_stop = VehiclePosition(
        entity_id="v", trip=TripDescriptor(trip_id="T15-1"), stop_id="S1", timestamp=moment
    )
    assert estimate_vehicle_delay(by_stop, gtfs) == 60
    moving = VehiclePosition(
        entity_id="v",
        trip=TripDescriptor(trip_id="T15-1"),
        stop_id="S1",
        timestamp=moment,
        current_status="IN_TRANSIT_TO",
    )
    assert estimate_vehicle_delay(moving, gtfs) is None
    unknown_stop = VehiclePosition(
        entity_id="v", trip=TripDescriptor(trip_id="T15-1"), stop_id="S9", timestamp=moment
    )
    assert estimate_vehicle_delay(unknown_stop, gtfs) is None
    untimed = VehiclePosition(
        entity_id="v",
        trip=TripDescriptor(trip_id="T175-1"),
        current_stop_sequence=2,
        timestamp=moment,
    )
    assert estimate_vehicle_delay(untimed, gtfs, service_date=DAY) is None


def test_trip_past_midnight_without_start_date_uses_previous_service_day(
    gtfs: StaticGtfs,
) -> None:
    # T15-NIGHT is scheduled at 24:10 of its service day. The feed omits start_date and
    # reports at 00:05 local time, so the local date is one day after the service day.
    update = TripUpdate(
        entity_id="x",
        trip=TripDescriptor(trip_id="T15-NIGHT"),
        timestamp=datetime(2026, 10, 13, 0, 5, tzinfo=WARSAW),
        stop_time_updates=(
            StopTimeUpdate(
                stop_sequence=1,
                departure=StopTimeEvent(time=datetime(2026, 10, 13, 0, 12, tzinfo=WARSAW)),
            ),
        ),
    )
    (only,) = trip_delays(update, gtfs)
    assert only.scheduled == datetime(2026, 10, 13, 0, 10, tzinfo=WARSAW)
    assert only.delay == 120


def test_vehicle_past_midnight_without_start_date(gtfs: StaticGtfs) -> None:
    vehicle = VehiclePosition(
        entity_id="v",
        trip=TripDescriptor(trip_id="T15-NIGHT"),
        current_stop_sequence=1,
        timestamp=datetime(2026, 10, 13, 0, 11, tzinfo=WARSAW),
    )
    assert estimate_vehicle_delay(vehicle, gtfs) == 60


def test_daytime_trip_without_start_date_keeps_local_date(gtfs: StaticGtfs) -> None:
    update = TripUpdate(
        entity_id="x",
        trip=TripDescriptor(trip_id="T15-1"),
        timestamp=datetime(2026, 10, 12, 8, 6, tzinfo=WARSAW),
        stop_time_updates=(StopTimeUpdate(stop_sequence=3, arrival=StopTimeEvent(delay=30)),),
    )
    (only,) = trip_delays(update, gtfs)
    assert only.scheduled == datetime(2026, 10, 12, 8, 10, tzinfo=WARSAW)


def test_resolve_service_date_falls_back_to_predicted_times(gtfs: StaticGtfs) -> None:
    after_midnight = datetime(2026, 10, 13, 0, 12, tzinfo=WARSAW)
    update = TripUpdate(
        entity_id="x",
        trip=TripDescriptor(trip_id="T15-NIGHT"),
        stop_time_updates=(
            StopTimeUpdate(stop_sequence=1),
            StopTimeUpdate(stop_sequence=2, arrival=StopTimeEvent(time=after_midnight)),
        ),
    )
    assert resolve_service_date(update, gtfs) == DAY
    unknown = TripUpdate(
        entity_id="x", trip=TripDescriptor(trip_id="NOPE"), timestamp=after_midnight
    )
    assert resolve_service_date(unknown, gtfs) == date(2026, 10, 13)
    assert resolve_service_date(TripUpdate("x", TripDescriptor(trip_id="T15-1")), gtfs) is None


@pytest.fixture
def loop_gtfs() -> StaticGtfs:
    """A circular trip that starts and ends at the same stop (S1 -> S2 -> S1)."""
    import io
    import zipfile

    files = {
        "agency.txt": "agency_name,agency_timezone\nZTM,Europe/Warsaw\n",
        "trips.txt": "route_id,service_id,trip_id\nL,WD,LOOP\n",
        "stop_times.txt": (
            "trip_id,arrival_time,departure_time,stop_id,stop_sequence\n"
            "LOOP,09:00:00,09:00:00,S1,1\n"
            "LOOP,09:10:00,09:10:00,S2,2\n"
            "LOOP,09:20:00,09:20:00,S1,3\n"
        ),
    }
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, content in files.items():
            archive.writestr(name, content)
    return StaticGtfs(buffer.getvalue())


def test_loop_trip_matched_by_stop_id_keeps_visit_order(loop_gtfs: StaticGtfs) -> None:
    update = TripUpdate(
        entity_id="x",
        trip=TripDescriptor(trip_id="LOOP", start_date="20261012"),
        stop_time_updates=(
            StopTimeUpdate(stop_id="S1", departure=StopTimeEvent(delay=30)),
            StopTimeUpdate(stop_id="S2", arrival=StopTimeEvent(delay=60)),
            StopTimeUpdate(stop_id="S1", arrival=StopTimeEvent(delay=90)),
        ),
    )
    start, middle, end = trip_delays(update, loop_gtfs)
    assert start.scheduled == datetime(2026, 10, 12, 9, 0, tzinfo=WARSAW)
    assert middle.scheduled == datetime(2026, 10, 12, 9, 10, tzinfo=WARSAW)
    assert end.scheduled == datetime(2026, 10, 12, 9, 20, tzinfo=WARSAW)


def test_loop_trip_partial_update_starts_after_first_visit(loop_gtfs: StaticGtfs) -> None:
    # Updates for stops already passed are often dropped; the remaining S1 is the end.
    update = TripUpdate(
        entity_id="x",
        trip=TripDescriptor(trip_id="LOOP", start_date="20261012"),
        stop_time_updates=(
            StopTimeUpdate(stop_sequence=2, arrival=StopTimeEvent(delay=60)),
            StopTimeUpdate(stop_id="S1", arrival=StopTimeEvent(delay=90)),
        ),
    )
    _, end = trip_delays(update, loop_gtfs)
    assert end.scheduled == datetime(2026, 10, 12, 9, 20, tzinfo=WARSAW)


def test_vehicle_on_loop_trip_uses_visit_closest_in_time(loop_gtfs: StaticGtfs) -> None:
    vehicle = VehiclePosition(
        entity_id="v",
        trip=TripDescriptor(trip_id="LOOP", start_date="20261012"),
        stop_id="S1",
        timestamp=datetime(2026, 10, 12, 9, 21, tzinfo=WARSAW),
    )
    assert estimate_vehicle_delay(vehicle, loop_gtfs) == 60


def test_resolve_service_date_skips_days_without_service(gtfs: StaticGtfs) -> None:
    # Monday noon is closer to the end of Sunday's 24:10 run than to the start of
    # Monday's, but T15-NIGHT only runs on weekdays, so Monday is the service day.
    update = TripUpdate(
        entity_id="x",
        trip=TripDescriptor(trip_id="T15-NIGHT"),
        timestamp=datetime(2026, 10, 12, 12, 0, tzinfo=WARSAW),
    )
    assert resolve_service_date(update, gtfs) == DAY


def test_loop_trip_update_with_only_the_final_terminus(loop_gtfs: StaticGtfs) -> None:
    update = TripUpdate(
        entity_id="x",
        trip=TripDescriptor(trip_id="LOOP", start_date="20261012"),
        stop_time_updates=(
            StopTimeUpdate(
                stop_id="S1",
                arrival=StopTimeEvent(time=datetime(2026, 10, 12, 9, 22, tzinfo=WARSAW)),
            ),
        ),
    )
    (end,) = trip_delays(update, loop_gtfs)
    assert end.scheduled == datetime(2026, 10, 12, 9, 20, tzinfo=WARSAW)
    assert end.delay == 120


def test_out_of_order_update_does_not_disturb_the_others(loop_gtfs: StaticGtfs) -> None:
    # S2 comes after the second S1 visit, against the required order. The in-order
    # updates keep their match and S2 is still matched on its own.
    update = TripUpdate(
        entity_id="x",
        trip=TripDescriptor(trip_id="LOOP", start_date="20261012"),
        stop_time_updates=(
            StopTimeUpdate(stop_sequence=2, arrival=StopTimeEvent(delay=0)),
            StopTimeUpdate(stop_id="S1", arrival=StopTimeEvent(delay=0)),
            StopTimeUpdate(stop_id="S2", arrival=StopTimeEvent(delay=0)),
        ),
    )
    _, second_s1, late_s2 = trip_delays(update, loop_gtfs)
    assert second_s1.scheduled == datetime(2026, 10, 12, 9, 20, tzinfo=WARSAW)
    assert late_s2.scheduled == datetime(2026, 10, 12, 9, 10, tzinfo=WARSAW)


def test_late_loop_trip_keeps_both_terminus_visits(loop_gtfs: StaticGtfs) -> None:
    # 15 minutes late: the first S1 at 09:15 is closer in time to the 09:20 visit, but
    # the full update list only fits the schedule in order (S1, S2, S1).
    def at(minute: int) -> StopTimeEvent:
        return StopTimeEvent(time=datetime(2026, 10, 12, 9, minute, tzinfo=WARSAW))

    update = TripUpdate(
        entity_id="x",
        trip=TripDescriptor(trip_id="LOOP", start_date="20261012"),
        stop_time_updates=(
            StopTimeUpdate(stop_id="S1", departure=at(15)),
            StopTimeUpdate(stop_id="S2", arrival=at(25)),
            StopTimeUpdate(stop_id="S1", arrival=at(35)),
        ),
    )
    delays = trip_delays(update, loop_gtfs)
    assert [d.stop_sequence for d in delays] == [1, 2, 3]
    assert [d.delay for d in delays] == [900, 900, 900]


def test_loop_trip_without_predicted_times_matches_in_order(loop_gtfs: StaticGtfs) -> None:
    update = TripUpdate(
        entity_id="x",
        trip=TripDescriptor(trip_id="LOOP", start_date="20261012"),
        stop_time_updates=(
            StopTimeUpdate(stop_id="S1"),
            StopTimeUpdate(stop_id="S2", arrival=StopTimeEvent(delay=60)),
            StopTimeUpdate(stop_id="S1", arrival=StopTimeEvent(delay=30)),
        ),
    )
    assert [d.stop_sequence for d in trip_delays(update, loop_gtfs)] == [1, 2, 3]


def test_trip_after_midnight_reported_the_evening_before(gtfs: StaticGtfs) -> None:
    # T15-1 runs at 08:00-08:10; reported at 23:55 the previous evening, it is
    # tomorrow's run, not this morning's.
    update = TripUpdate(
        entity_id="x",
        trip=TripDescriptor(trip_id="T15-1"),
        timestamp=datetime(2026, 10, 12, 23, 55, tzinfo=WARSAW),
    )
    assert resolve_service_date(update, gtfs) == date(2026, 10, 13)


def test_resolve_service_date_without_trips_file(loop_gtfs: StaticGtfs) -> None:
    import io
    import zipfile

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("agency.txt", "agency_name,agency_timezone\nZTM,Europe/Warsaw\n")
        archive.writestr("calendar_dates.txt", "service_id,date,exception_type\nX,20261012,1\n")
        archive.writestr(
            "stop_times.txt",
            "trip_id,arrival_time,departure_time,stop_id,stop_sequence\nT,08:00:00,08:00:00,S1,1\n",
        )
    static = StaticGtfs(buffer.getvalue())
    update = TripUpdate(
        entity_id="x",
        trip=TripDescriptor(trip_id="T"),
        timestamp=datetime(2026, 10, 12, 8, 1, tzinfo=WARSAW),
    )
    assert resolve_service_date(update, static) == DAY
