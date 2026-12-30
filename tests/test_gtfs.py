"""Tests for GTFS parsing, timetable logic and occupancy normalization."""

from __future__ import annotations

import csv
from datetime import date, timedelta
from dataclasses import replace
import io
import subprocess
import sys
from types import SimpleNamespace
import zipfile
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pytest
from google.protobuf import descriptor_pb2

from custom_components.transportnsw_timetables.departure import Departure
from custom_components.transportnsw_timetables.gtfs import (
    DestinationStopGroup,
    GtfsArchiveError,
    GtfsSchedule,
    Journey,
    RealtimeStopUpdate,
    RealtimeTrip,
    Stop,
    StopTime,
    Trip,
    _occupancy,
    _route_mode,
    _service_time,
    _stop,
    available_stops,
    build_stop_search_index,
    group_destination_stops,
    parse_trip_updates,
    parse_vehicle_positions,
    search_stops,
)
from custom_components.transportnsw_timetables.tfnsw_realtime import (
    CARRIAGE_PREDICTIVE_OCCUPANCY,
    FeedMessage,
    STOP_SKIPPED,
    TRIP_CANCELED,
)
from custom_components.transportnsw_timetables import tfnsw_realtime
from custom_components.transportnsw_timetables.matching import gtfs_time_seconds
from tests.helpers import block_schedule_bundle, now_sydney, schedule_bundle


def _bundle_with_untimed_t9_intermediate(
    bundle: bytes,
    *,
    untimed_origin: bool = False,
    timepoint: str | None = None,
) -> bytes:
    """Insert a valid blank-time intermediate stop into the T9 trip."""
    output = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(bundle)) as source:
        with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as target:
            for member in source.infolist():
                content = source.read(member.filename)
                if member.filename.endswith("stops.txt"):
                    content = _append_untimed_intermediate_stop(content)
                elif member.filename.endswith("stop_times.txt"):
                    content = _insert_untimed_t9_stop_time(
                        content, untimed_origin=untimed_origin, timepoint=timepoint
                    )
                target.writestr(member.filename, content)
    return output.getvalue()


def _append_untimed_intermediate_stop(content: bytes) -> bytes:
    """Add the synthetic intermediate stop to stops.txt."""
    text = io.StringIO(content.decode("utf-8-sig"), newline="")
    reader = csv.DictReader(text)
    rows = list(reader)
    rows.append(
        {
            "stop_id": "MID",
            "stop_name": "Untimed intermediate stop",
            "stop_code": "",
            "platform_code": "",
            "parent_station": "",
            "location_type": "0",
        }
    )
    rewritten = io.StringIO(newline="")
    writer = csv.DictWriter(rewritten, fieldnames=reader.fieldnames)
    writer.writeheader()
    writer.writerows(rows)
    return rewritten.getvalue().encode()


def _insert_untimed_t9_stop_time(
    content: bytes, *, untimed_origin: bool, timepoint: str | None
) -> bytes:
    """Add the blank-time intermediate row and adjust T9 sequence numbers."""
    text = io.StringIO(content.decode("utf-8-sig"), newline="")
    reader = csv.DictReader(text)
    fieldnames = list(reader.fieldnames or [])
    if timepoint is not None and "timepoint" not in fieldnames:
        fieldnames.append("timepoint")

    rows = []
    for row in reader:
        if timepoint is not None:
            row["timepoint"] = "1"
        if row["trip_id"] != "TRIP_T9":
            rows.append(row)
            continue
        if row["stop_id"] == "EPP1":
            row["stop_sequence"] = "1"
            if untimed_origin:
                row["arrival_time"] = ""
                row["departure_time"] = ""
                if timepoint is not None:
                    row["timepoint"] = timepoint
            rows.extend((row, _untimed_t9_intermediate_row(timepoint)))
            continue
        if row["stop_id"] == "PAR":
            row["stop_sequence"] = "3"
        rows.append(row)

    rewritten = io.StringIO(newline="")
    writer = csv.DictWriter(rewritten, fieldnames=fieldnames)
    writer.writeheader()
    writer.writerows(rows)
    return rewritten.getvalue().encode()


def _untimed_t9_intermediate_row(timepoint: str | None) -> dict[str, str]:
    """Build a T9 intermediate stop row with optional timepoint metadata."""
    row = {
        "trip_id": "TRIP_T9",
        "stop_id": "MID",
        "arrival_time": "",
        "departure_time": "",
        "stop_sequence": "2",
    }
    if timepoint is not None:
        row["timepoint"] = timepoint
    return row


def test_realtime_schema_isolated_from_other_integration_modules() -> None:
    """A separately loaded GTFS schema cannot collide with this parser."""
    script = """
import importlib.util

spec = importlib.util.find_spec("google.transit.gtfs_realtime_pb2")
assert spec is not None and spec.origin is not None
legacy_spec = importlib.util.spec_from_file_location(
    "legacy_integration.gtfs_realtime_pb2", spec.origin
)
assert legacy_spec is not None and legacy_spec.loader is not None
legacy_module = importlib.util.module_from_spec(legacy_spec)
legacy_spec.loader.exec_module(legacy_module)

from custom_components.transportnsw_timetables.tfnsw_realtime import FeedMessage

feed = FeedMessage()
feed.header.gtfs_realtime_version = "2.0"
assert feed.header.gtfs_realtime_version == "2.0"
"""
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, check=False
    )

    assert result.returncode == 0, result.stderr


def test_realtime_schema_reuses_existing_tfnsw_extension(monkeypatch) -> None:
    """A legacy module's extended schema can be loaded into a private pool."""
    from google.transit import gtfs_realtime_pb2

    file_proto = descriptor_pb2.FileDescriptorProto.FromString(
        gtfs_realtime_pb2.DESCRIPTOR.serialized_pb
    )
    trip_update = next(
        message for message in file_proto.message_type if message.name == "TripUpdate"
    )
    stop_update = next(
        message
        for message in trip_update.nested_type
        if message.name == "StopTimeUpdate"
    )
    if not any(
        field.name == "departure_occupancy_status" for field in stop_update.field
    ):
        occupancy_enum = stop_update.enum_type.add(name="TfnswOccupancyStatus")
        for name, number in (
            ("EMPTY", 0),
            ("MANY_SEATS_AVAILABLE", 1),
            ("FEW_SEATS_AVAILABLE", 2),
            ("STANDING_ROOM_ONLY", 3),
            ("CRUSHED_STANDING_ROOM_ONLY", 4),
            ("FULL", 5),
            ("NOT_ACCEPTING_PASSENGERS", 6),
        ):
            occupancy_enum.value.add(name=name, number=number)
        stop_update.field.add(
            name="departure_occupancy_status",
            number=6,
            label=descriptor_pb2.FieldDescriptorProto.LABEL_OPTIONAL,
            type=descriptor_pb2.FieldDescriptorProto.TYPE_ENUM,
            type_name=(
                ".transit_realtime.TripUpdate.StopTimeUpdate.TfnswOccupancyStatus"
            ),
        )
    stop_update.extension_range.add(start=1000, end=2000)

    carriage = file_proto.message_type.add(name="CarriageDescriptor")
    carriage_enum = carriage.enum_type.add(name="OccupancyStatus")
    for name, number in (
        ("EMPTY", 0),
        ("MANY_SEATS_AVAILABLE", 1),
        ("FEW_SEATS_AVAILABLE", 2),
        ("STANDING_ROOM_ONLY", 3),
        ("CRUSHED_STANDING_ROOM_ONLY", 4),
        ("FULL", 5),
        ("NOT_ACCEPTING_PASSENGERS", 6),
    ):
        carriage_enum.value.add(name=name, number=number)
    for name, number, field_type in (
        ("name", 1, descriptor_pb2.FieldDescriptorProto.TYPE_STRING),
        ("position_in_consist", 2, descriptor_pb2.FieldDescriptorProto.TYPE_INT32),
    ):
        carriage.field.add(
            name=name,
            number=number,
            label=descriptor_pb2.FieldDescriptorProto.LABEL_OPTIONAL,
            type=field_type,
        )
    for name, number in (("occupancy_status", 3), ("departure_occupancy_status", 7)):
        carriage.field.add(
            name=name,
            number=number,
            label=descriptor_pb2.FieldDescriptorProto.LABEL_OPTIONAL,
            type=descriptor_pb2.FieldDescriptorProto.TYPE_ENUM,
            type_name=".transit_realtime.CarriageDescriptor.OccupancyStatus",
        )
    file_proto.extension.add(
        name="carriage_seq_predictive_occupancy",
        number=1007,
        label=descriptor_pb2.FieldDescriptorProto.LABEL_REPEATED,
        type=descriptor_pb2.FieldDescriptorProto.TYPE_MESSAGE,
        type_name=".transit_realtime.CarriageDescriptor",
        extendee=".transit_realtime.TripUpdate.StopTimeUpdate",
    )

    existing_descriptor = SimpleNamespace(
        file=SimpleNamespace(serialized_pb=file_proto.SerializeToString())
    )
    existing_pool = SimpleNamespace(
        FindMessageTypeByName=lambda name: existing_descriptor
    )
    monkeypatch.setattr(
        tfnsw_realtime.descriptor_pool, "Default", lambda: existing_pool
    )

    feed_type, carriage_extension, _, _ = tfnsw_realtime._build_feed_type()
    feed = feed_type()
    feed.header.gtfs_realtime_version = "2.0"
    carriage_message = feed.entity.add().trip_update.stop_time_update.add()
    carriage_message.Extensions[carriage_extension].add(name="A", position_in_consist=1)

    assert len(carriage_message.Extensions[carriage_extension]) == 1


def test_available_stops_prefers_stations_and_sorts_names() -> None:
    """Platform child stops should not be exposed as station choices."""
    stops = available_stops(schedule_bundle())

    assert [stop.stop_id for stop in stops] == ["EPP", "HBR", "PAR"]


def test_available_stops_invalid_zip() -> None:
    """Reject an invalid timetable archive with a useful error."""
    with pytest.raises(ValueError, match="malformed"):
        available_stops(b"not a zip")


def test_stop_rejects_missing_required_fields() -> None:
    """Rows without IDs or names do not create selectable stops."""
    assert _stop({"stop_id": "", "stop_name": "Station"}) is None
    assert _stop({"stop_id": "id", "stop_name": ""}) is None


def test_stop_uses_optional_field_defaults() -> None:
    """Missing optional GTFS values default to empty strings."""
    assert _stop({"stop_id": "id", "stop_name": "Name"}) == Stop(
        "id", "Name", "", "", "", ""
    )
    assert _stop({"stop_id": None, "stop_name": None}) is None


def test_available_stops_skips_rows_with_missing_cells() -> None:
    """A short provider CSV row is skipped instead of crashing setup."""
    bundle = io.BytesIO()
    with zipfile.ZipFile(bundle, "w") as archive:
        archive.writestr("stops.txt", "stop_id,stop_name\nEPP\n")

    assert available_stops(bundle.getvalue()) == []


def test_search_stops_matches_name_code_and_id_with_limit() -> None:
    """Search works on all useful stop identifiers and respects the result cap."""
    stops = available_stops(schedule_bundle())

    assert search_stops(stops, "epping", 10)[0].stop_id == "EPP"
    assert search_stops(stops, "par", 10)[0].stop_id == "PAR"
    assert search_stops(stops, "EPP", 10)[0].stop_id == "EPP"
    assert search_stops(stops, " ", 10) == []
    assert search_stops(stops, "e", 1) == stops[:1]


def test_stop_search_index_preserves_bounded_matches_and_complete_groups() -> None:
    """Precomputed search stays ordered and a matched stand returns its place."""
    bundle = schedule_bundle(
        include_route_625=True,
        separate_bus_stands=True,
        separate_bus_origin=True,
    )
    index = build_stop_search_index(bundle)

    matches = index.search("stand a1", 1)
    assert [stop.stop_id for stop in matches] == ["PAR_A1"]
    assert index.search("stand a1", 0) == []
    assert index.destination_groups_for({"PAR_A1"}) == [
        DestinationStopGroup("PAR", "Parramatta Station", ("PAR", "PAR_A1", "PAR_A2"))
    ]
    assert index.search_destinations("parramatta", 10, exclude_stop_id="PAR")[1] == []


def test_from_zip_reads_only_selected_station_and_child_platforms() -> None:
    """The schedule aggregates platform departures into a station board."""
    schedule = GtfsSchedule.from_zip(schedule_bundle(), {"EPP", "PAR"})
    search_index = build_stop_search_index(schedule_bundle())

    assert schedule.stops["EPP"].name == "Epping Station"
    assert len(schedule.stop_times["EPP"]) == 5
    assert set(schedule.stops) == {"EPP", "PAR"}
    assert not hasattr(schedule, "stop_options")
    assert [stop.stop_id for stop in search_index.stops] == ["EPP", "HBR", "PAR"]


@pytest.mark.parametrize("timepoint", [None, "0"])
def test_untimed_intermediate_stop_keeps_origin_to_destination_trip(
    timepoint: str | None,
) -> None:
    """A GTFS non-timepoint between timed stops does not invalidate a trip."""
    schedule = GtfsSchedule.from_zip(
        _bundle_with_untimed_t9_intermediate(schedule_bundle(), timepoint=timepoint),
        {"EPP", "PAR"},
    )

    intermediate = next(
        stop_time
        for stop_time in schedule.trip_stop_times["TRIP_T9"]
        if stop_time.stop_id == "MID"
    )
    trips = schedule.journeys(
        now_sydney(), {}, {"commute": Journey("commute", "EPP", "PAR")}
    )["commute"]

    assert intermediate.arrival_time == intermediate.departure_time == ""
    assert any(item["line"] == "T9" for item in trips)


def test_untimed_selected_origin_is_not_emitted_as_a_departure() -> None:
    """An untimed intermediate boarding stop cannot become a departure row."""
    schedule = GtfsSchedule.from_zip(
        _bundle_with_untimed_t9_intermediate(schedule_bundle(), untimed_origin=True),
        {"EPP", "PAR"},
    )

    trips = schedule.journeys(
        now_sydney(), {}, {"commute": Journey("commute", "EPP", "PAR")}
    )["commute"]

    assert not any(item["line"] == "T9" for item in trips)


def test_exact_timepoint_without_times_is_rejected() -> None:
    """An explicitly exact stop cannot omit its required times."""
    bundle = _bundle_with_untimed_t9_intermediate(
        schedule_bundle(), untimed_origin=True, timepoint="1"
    )

    with pytest.raises(GtfsArchiveError, match="timepoint.*required times"):
        GtfsSchedule.from_zip(bundle, {"EPP", "PAR"})


def test_from_zip_rejects_empty_or_unknown_stop_selection() -> None:
    """An unknown configured stop is reported without hiding available stops."""
    with pytest.raises(ValueError, match="At least one"):
        GtfsSchedule.from_zip(schedule_bundle(), set())
    schedule = GtfsSchedule.from_zip(schedule_bundle(), {"missing"})
    assert schedule.missing_stop_ids == {"missing"}


def test_from_zip_rejects_malformed_zip() -> None:
    """A corrupt schedule is returned as a parser error."""
    with pytest.raises(ValueError, match="malformed"):
        GtfsSchedule.from_zip(b"bad archive", {"EPP"})


def test_from_zip_uses_feed_timezone_independent_of_home_assistant_timezone() -> None:
    """GTFS wall-clock departures and service dates use the feed's timezone."""
    schedule = GtfsSchedule.from_zip(schedule_bundle(), {"EPP", "PAR"})
    now_utc = datetime(2026, 12, 27, 22, 0, tzinfo=timezone.utc)

    actual = schedule.journeys(
        now_utc, {}, {"commute": Journey("commute", "EPP", "PAR")}
    )

    assert schedule.timezone == ZoneInfo("Australia/Sydney")
    assert actual["commute"][0]["scheduled"] == "2026-12-28T09:10:00+11:00"


def test_from_zip_rejects_calendar_rows_with_missing_cells() -> None:
    """A referenced service cannot be accepted without a usable calendar row."""
    malformed = io.BytesIO()
    with (
        zipfile.ZipFile(io.BytesIO(schedule_bundle())) as source,
        zipfile.ZipFile(malformed, "w") as target,
    ):
        for name in source.namelist():
            contents = source.read(name)
            if name.endswith("calendar.txt"):
                contents = (
                    b"service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,start_date,end_date\n"
                    b"WEEK,1,1,1,1,1,1,1,20261201\n"
                )
            target.writestr(name, contents)

    with pytest.raises(GtfsArchiveError, match="calendar"):
        GtfsSchedule.from_zip(malformed.getvalue(), {"EPP", "PAR"})


def test_from_zip_rejects_calendar_rows_with_invalid_dates() -> None:
    """An impossible date cannot become an accepted service definition."""
    malformed = io.BytesIO()
    with (
        zipfile.ZipFile(io.BytesIO(schedule_bundle())) as source,
        zipfile.ZipFile(malformed, "w") as target,
    ):
        for name in source.namelist():
            contents = source.read(name)
            if name.endswith("calendar.txt"):
                contents = (
                    b"service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,start_date,end_date\n"
                    b"WEEK,1,1,1,1,1,1,1,20261340,20270131\n"
                )
            target.writestr(name, contents)

    with pytest.raises(GtfsArchiveError, match="calendar"):
        GtfsSchedule.from_zip(malformed.getvalue(), {"EPP"})


def test_from_zip_falls_back_to_sydney_for_missing_or_unknown_timezone() -> None:
    """Missing or invalid agency timezone values use TfNSW's local timezone."""
    malformed = io.BytesIO()
    with (
        zipfile.ZipFile(io.BytesIO(schedule_bundle())) as source,
        zipfile.ZipFile(malformed, "w") as target,
    ):
        for name in source.namelist():
            contents = source.read(name)
            if name.endswith("agency.txt"):
                contents = (
                    b"agency_id,agency_name,agency_timezone\n"
                    b"TfNSW,Transport for NSW,\n"
                    b"TfNSW,Transport for NSW,Invalid/Timezone\n"
                )
            target.writestr(name, contents)

    schedule = GtfsSchedule.from_zip(malformed.getvalue(), {"EPP"})

    assert schedule.timezone == ZoneInfo("Australia/Sydney")


def test_from_zip_keeps_only_valid_referenced_calendar_exceptions() -> None:
    """Malformed exceptions for unrelated services do not poison valid rows."""
    malformed = io.BytesIO()
    with (
        zipfile.ZipFile(io.BytesIO(schedule_bundle())) as source,
        zipfile.ZipFile(malformed, "w") as target,
    ):
        for name in source.namelist():
            contents = source.read(name)
            if name.endswith("calendar.txt"):
                contents = b"service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,start_date,end_date\n"
            target.writestr(name, contents)
        target.writestr(
            "feed/calendar_dates.txt",
            b"service_id,date,exception_type\n"
            b"UNKNOWN,not-a-date,bad\n"
            b"UNKNOWN,20261228,3\n"
            b"WEEK,20261228,2\n",
        )

    schedule = GtfsSchedule.from_zip(malformed.getvalue(), {"EPP"})

    assert schedule.calendar_dates == {date(2026, 12, 28): {"WEEK": 2}}


def test_journeys_map_modes_and_order_by_estimated_departure() -> None:
    """Direct journey rows include route mode and destination for the card."""
    schedule = GtfsSchedule.from_zip(schedule_bundle(), {"EPP", "PAR"})
    journeys = {"commute": Journey("commute", "EPP", "PAR")}

    actual = schedule.journeys(now_sydney(), {}, journeys)["commute"]

    assert [item["line"] for item in actual[:5]] == ["T9", "M1", "550", "F1", "L4"]
    assert [item["mode"] for item in actual[:5]] == [
        "train",
        "metro",
        "bus",
        "ferry",
        "tram",
    ]
    assert actual[0]["headsign"] == "Parramatta Station"
    assert actual[0]["origin"] == "Epping Station"
    assert actual[0]["platform"] == "1"
    assert actual[0]["color"] == "#F6891F"
    assert actual[0]["arrival_scheduled"] == "2026-12-28T10:00:00+11:00"
    assert actual[0]["realtime"] is False


def test_departure_values_stay_typed_until_the_v2_facade() -> None:
    """Dates, all route modes and bus suppression survive through serialization."""
    schedule = GtfsSchedule.from_zip(schedule_bundle(), {"EPP", "PAR"})
    journeys = {"commute": Journey("commute", "EPP", "PAR")}

    typed = schedule.departure_values(now_sydney(), {}, journeys)["commute"]
    rows = schedule.journeys(now_sydney(), {}, journeys)["commute"]

    assert all(isinstance(item, Departure) for item in typed)
    assert all(isinstance(item.scheduled, datetime) for item in typed)
    assert all(isinstance(item.estimated, datetime) for item in typed)
    assert all(item.map_match_key is not None for item in typed)
    assert {item["mode"] for item in rows} == {
        "train",
        "metro",
        "bus",
        "ferry",
        "tram",
    }
    assert all(item["realtime"] is False for item in rows)
    assert all("map_match_key" not in item for item in rows)
    assert all("occupancy" not in item for item in rows)
    assert all("platform" not in item for item in rows if item["mode"] == "bus")


def test_static_station_prefixed_platform_is_normalized() -> None:
    """Static GTFS and live board platforms use the same concise numeric value."""
    schedule = GtfsSchedule.from_zip(
        schedule_bundle(origin_platform_code="PTA3"), {"EPP", "PAR"}
    )

    actual = schedule.journeys(
        now_sydney(), {}, {"commute": Journey("commute", "EPP", "PAR")}
    )["commute"]

    train = next(item for item in actual if item["line"] == "T9")
    assert train["platform"] == "3"


def test_journeys_include_multiple_routes_between_the_same_stops() -> None:
    """One configured origin/destination pair includes every route that serves it."""
    schedule = GtfsSchedule.from_zip(
        schedule_bundle(include_route_625=True), {"EPP", "PAR"}
    )
    journey = {"commute": Journey("commute", "EPP", "PAR")}

    actual = schedule.journeys(now_sydney(), {}, journey)["commute"]
    bus_options = [
        item
        for item in actual
        if item["mode"] == "bus" and item["scheduled"].startswith("2026-12-28")
    ]
    assert [item["line"] for item in bus_options] == ["550", "625"]
    assert {item["headsign"] for item in bus_options} == {"Parramatta Station"}
    assert {item["origin"] for item in bus_options} == {"Epping Station"}


def test_journey_matches_multiple_destination_stands_as_one_station() -> None:
    """550 and 625 from stop 211847 share Parramatta Station as destination."""
    bundle = schedule_bundle(
        include_route_625=True,
        separate_bus_stands=True,
        separate_bus_origin=True,
    )
    stops = available_stops(bundle)
    groups = group_destination_stops(stops, {"PAR_A1"})

    assert len(groups) == 1
    destination = groups[0]
    assert destination.name == "Parramatta Station"
    assert set(destination.stop_ids) == {"PAR", "PAR_A1", "PAR_A2"}

    schedule = GtfsSchedule.from_zip(bundle, {"211847", *destination.stop_ids})
    journey = {
        "commute": Journey(
            "commute",
            "211847",
            destination.stop_id,
            destination.stop_ids,
            destination.name,
        )
    }
    actual = schedule.journeys(now_sydney(), {}, journey)["commute"]
    bus_options = [
        item
        for item in actual
        if item["mode"] == "bus" and item["scheduled"].startswith("2026-12-28")
    ]
    single_stand = schedule.journeys(
        now_sydney(),
        {},
        {"single": Journey("single", "211847", "PAR_A1")},
    )["single"]
    single_stand_routes = [
        item["line"]
        for item in single_stand
        if item["mode"] == "bus" and item["scheduled"].startswith("2026-12-28")
    ]

    assert [item["line"] for item in bus_options] == ["550", "625"]
    assert single_stand_routes == ["550"]
    assert {item["headsign"] for item in bus_options} == {"Parramatta Station"}
    assert {item["origin"] for item in bus_options} == {
        "Pennant Hills Rd opp Cumberland High School"
    }


def test_destination_groups_support_ferry_wharves() -> None:
    """Wharves at one named ferry destination can be selected together."""
    stops = [
        Stop("CQ3", "Circular Quay Wharf 3", "", "", "", "0"),
        Stop("CQ4", "Circular Quay Wharf 4", "", "", "", "0"),
    ]

    assert group_destination_stops(stops) == [
        DestinationStopGroup("CQ3", "Circular Quay", ("CQ3", "CQ4"))
    ]


def test_destination_groups_use_gtfs_parent_station_relationships() -> None:
    """A GTFS parent station groups its child platforms explicitly."""
    stops = [
        Stop("PAR", "Parramatta Station", "", "", "", "1"),
        Stop("PAR1", "Parramatta Station Platform 1", "", "1", "PAR", "0"),
    ]

    assert group_destination_stops(stops, {"PAR1"}) == [
        DestinationStopGroup("PAR", "Parramatta Station", ("PAR", "PAR1"))
    ]


def test_destination_groups_handle_missing_parent_and_unmatched_search() -> None:
    """Separate GTFS platform IDs still group when the parent row is missing."""
    stops = [
        Stop("TWN2", "Town Hall Station Platform 2", "", "2", "TWN", "0"),
        Stop("TWN1", "Town Hall Station Platform 1", "", "1", "TWN", "0"),
    ]

    assert group_destination_stops(stops, {"TWN2"}) == [
        DestinationStopGroup("TWN1", "Town Hall Station", ("TWN1", "TWN2"))
    ]
    assert group_destination_stops(stops, {"missing"}) == []


def test_destination_group_keeps_an_unqualified_stop_by_itself() -> None:
    """A stop with no parent or location suffix is not merged by name guesswork."""
    stop = Stop("TWN", "Town Hall Station", "", "", "", "1")

    assert group_destination_stops([stop]) == [
        DestinationStopGroup("TWN", "Town Hall Station", ("TWN",))
    ]


def test_gtfs_time_seconds_rejects_malformed_or_out_of_range_values() -> None:
    """Block matching treats bad provider times as unavailable."""
    assert gtfs_time_seconds("bad time") is None
    assert gtfs_time_seconds("01:60:00") is None
    assert gtfs_time_seconds("-1:00:00") is None


def test_journeys_match_stop_order_and_reject_the_reverse_direction() -> None:
    """A trip qualifies only when it reaches the destination after the origin."""
    schedule = GtfsSchedule.from_zip(schedule_bundle(), {"EPP", "PAR"})
    assert schedule.has_direct_journey("EPP", "PAR") is True
    reverse_schedule = GtfsSchedule.from_zip(schedule_bundle(), {"EPP", "PAR"})
    reverse_schedule.stop_times["PAR"] = [
        replace(stop_time, sequence=0)
        for stop_time in reverse_schedule.stop_times["PAR"]
    ]
    reverse_schedule.trip_stop_times = {
        trip_id: [
            replace(stop_time, sequence=0)
            if stop_time.station_id == "PAR"
            else stop_time
            for stop_time in rows
        ]
        for trip_id, rows in reverse_schedule.trip_stop_times.items()
    }

    assert reverse_schedule.has_direct_journey("EPP", "PAR") is False
    actual = reverse_schedule.journeys(
        now_sydney(), {}, {"commute": Journey("commute", "EPP", "PAR")}
    )
    assert actual["commute"] == []


def test_direct_journey_follows_same_vehicle_block_segments() -> None:
    """A rider may stay aboard when TfNSW splits a service into GTFS trips."""
    schedule = GtfsSchedule.from_zip(block_schedule_bundle(), {"PAR", "TWN"})

    assert schedule.has_direct_journey("PAR", "TWN") is True
    actual = schedule.journeys(
        now_sydney(), {}, {"commute": Journey("commute", "PAR", "TWN")}
    )["commute"]
    departure = next(
        item for item in actual if item["scheduled"].startswith("2026-12-28")
    )

    assert departure["line"] == "T1"
    assert departure["headsign"] == "Town Hall Station"
    assert departure["origin"] == "Parramatta Station"
    assert departure["scheduled"] == "2026-12-28T09:10:00+11:00"
    assert departure["arrival_scheduled"] == "2026-12-28T09:45:00+11:00"


def test_block_journey_uses_continuation_realtime_for_arrival() -> None:
    """The destination segment's stop update adjusts its arrival estimate."""
    schedule = GtfsSchedule.from_zip(block_schedule_bundle(), {"PAR", "TWN"})
    actual = schedule.journeys(
        now_sydney(),
        {
            ("TRIP_TO_CENTRAL", "20261228"): RealtimeTrip(
                stops={
                    "PAR1": RealtimeStopUpdate(departure_delay=60),
                }
            ),
            ("TRIP_FROM_CENTRAL", "20261228"): RealtimeTrip(
                stops={
                    "TWN2": RealtimeStopUpdate(arrival_delay=120),
                }
            ),
        },
        {"commute": Journey("commute", "PAR", "TWN")},
    )["commute"]
    departure = next(
        item for item in actual if item["scheduled"].startswith("2026-12-28")
    )

    assert departure["estimated"] == "2026-12-28T09:11:00+11:00"
    assert departure["arrival_estimated"] == "2026-12-28T09:47:00+11:00"


def test_block_journey_falls_back_to_origin_trip_delay_for_arrival() -> None:
    """The first segment's delay carries across when the later trip has no delay."""
    schedule = GtfsSchedule.from_zip(block_schedule_bundle(), {"PAR", "TWN"})
    actual = schedule.journeys(
        now_sydney(),
        {
            ("TRIP_TO_CENTRAL", "20261228"): RealtimeTrip(trip_delay=60),
            ("TRIP_FROM_CENTRAL", "20261228"): RealtimeTrip(),
        },
        {"commute": Journey("commute", "PAR", "TWN")},
    )["commute"]
    departure = next(
        item for item in actual if item["scheduled"].startswith("2026-12-28")
    )

    assert departure["arrival_estimated"] == "2026-12-28T09:46:00+11:00"


def test_block_journey_requires_same_service_id() -> None:
    """A reused block ID cannot connect trips from different service days."""
    schedule = GtfsSchedule.from_zip(
        block_schedule_bundle(continuation_service_id="SAT"), {"PAR", "TWN"}
    )

    assert schedule.has_direct_journey("PAR", "TWN") is False


def test_journeys_overlay_delay_cancel_skip_and_occupancy() -> None:
    """Realtime departure estimates, cancellation, skips and occupancy are applied."""
    schedule = GtfsSchedule.from_zip(schedule_bundle(), {"EPP", "PAR"})
    now = now_sydney()
    predicted = now + timedelta(minutes=18)
    realtime = {
        ("TRIP_T9", "20261228"): RealtimeTrip(
            stops={
                "EPP1": RealtimeStopUpdate(
                    departure_timestamp=int(predicted.timestamp()),
                    occupancy="high",
                    occupancy_breakdowns=[
                        {
                            "type": "carriage",
                            "label": "Carriages",
                            "items": [
                                {"id": 1, "label": "Carriage 1", "occupancy": "low"},
                                {"id": 2, "label": "Carriage 2", "occupancy": "high"},
                            ],
                        }
                    ],
                )
            },
        ),
        ("TRIP_M1", "20261228"): RealtimeTrip(cancelled=True),
        ("TRIP_550", "20261228"): RealtimeTrip(
            stops={"PAR": RealtimeStopUpdate(skipped=True)}
        ),
    }

    actual = schedule.journeys(
        now, realtime, {"commute": Journey("commute", "EPP", "PAR")}
    )["commute"]
    today = {
        item["line"]: item
        for item in actual
        if item["scheduled"].startswith("2026-12-28")
    }

    assert today["T9"]["delay"] == 8 * 60
    assert today["T9"]["occupancy"] == "high"
    assert today["T9"]["occupancy_breakdowns"][0]["items"][1]["occupancy"] == "high"
    assert today["M1"]["cancelled"] is True
    assert "550" not in today


def test_occupancy_only_update_does_not_mark_scheduled_time_live() -> None:
    """Passenger-load updates do not imply a live departure estimate."""
    schedule = GtfsSchedule.from_zip(schedule_bundle(), {"EPP", "PAR"})
    realtime = {
        ("TRIP_T9", "20261228"): RealtimeTrip(
            stops={"EPP1": RealtimeStopUpdate(occupancy="low")}
        )
    }

    actual = schedule.journeys(
        now_sydney(),
        realtime,
        {"commute": Journey("commute", "EPP", "PAR")},
        {("TRIP_T9", "20261228"): "very_high"},
    )["commute"]
    train = next(item for item in actual if item["line"] == "T9")

    assert train["realtime"] is False
    assert train["occupancy"] == "low"
    assert train["estimated"] == train["scheduled"]


def test_vehicle_position_occupancy_fills_missing_predictive_occupancy() -> None:
    """Current occupancy from a vehicle position is used as a safe fallback."""
    schedule = GtfsSchedule.from_zip(schedule_bundle(), {"EPP", "PAR"})
    actual = schedule.journeys(
        now_sydney(),
        {},
        {"commute": Journey("commute", "EPP", "PAR")},
        {("TRIP_550", "20261228"): "moderate"},
    )["commute"]
    bus = next(item for item in actual if item["line"] == "550")

    assert bus["occupancy"] == "moderate"
    assert bus["origin"] == "Epping Station"
    tomorrow_bus = next(
        item
        for item in actual
        if item["line"] == "550" and item["scheduled"].startswith("2026-12-29")
    )
    assert "occupancy" not in tomorrow_bus


def test_date_less_vehicle_occupancy_does_not_match_next_physical_day() -> None:
    """A recurring >24-hour trip doesn't inherit occupancy into tomorrow."""
    schedule = GtfsSchedule.from_zip(schedule_bundle(), {"EPP", "PAR"})
    schedule.stop_times["EPP"] = [
        replace(stop_time, departure_time="24:45:00")
        if stop_time.trip_id == "TRIP_550"
        else stop_time
        for stop_time in schedule.stop_times["EPP"]
    ]
    schedule.stop_times["PAR"] = [
        replace(stop_time, arrival_time="25:30:00", departure_time="25:30:00")
        if stop_time.trip_id == "TRIP_550"
        else stop_time
        for stop_time in schedule.stop_times["PAR"]
    ]
    # This synthetic edit must keep the stop and trip indexes consistent.
    schedule.trip_stop_times["TRIP_550"] = [
        replace(
            stop_time,
            departure_time=(
                "24:45:00" if stop_time.stop_id == "EPP1" else stop_time.departure_time
            ),
            arrival_time=(
                "25:30:00" if stop_time.stop_id == "PAR" else stop_time.arrival_time
            ),
        )
        for stop_time in schedule.trip_stop_times["TRIP_550"]
    ]
    actual = schedule.journeys(
        datetime(2026, 12, 29, 0, 30, tzinfo=ZoneInfo("Australia/Sydney")),
        {},
        {"commute": Journey("commute", "EPP", "PAR")},
        {("TRIP_550", ""): "moderate"},
    )["commute"]
    bus_departures = [item for item in actual if item["line"] == "550"]

    assert bus_departures[0]["scheduled"] == "2026-12-29T00:45:00+11:00"
    assert bus_departures[0]["occupancy"] == "moderate"
    assert bus_departures[1]["scheduled"] == "2026-12-30T00:45:00+11:00"
    assert "occupancy" not in bus_departures[1]


def test_departure_origin_is_the_selected_boarding_station() -> None:
    """A route's first stop does not replace the journey's configured origin."""
    schedule = GtfsSchedule.from_zip(schedule_bundle(), {"EPP", "PAR"})
    actual = schedule.journeys(
        now_sydney(), {}, {"commute": Journey("commute", "EPP", "PAR")}
    )["commute"]

    assert schedule.trip_stop_times["TRIP_T9"][0].station_id == "HBR"
    assert {item["mode"] for item in actual if item["origin"] == "Epping Station"} == {
        "train",
        "metro",
        "bus",
        "ferry",
        "tram",
    }
    assert all(item["origin"] == "Epping Station" for item in actual)


def test_journeys_use_trip_delay_and_hide_expired_estimates() -> None:
    """Trip-level delay is used when a stop update has no estimate."""
    schedule = GtfsSchedule.from_zip(schedule_bundle(), {"EPP", "PAR"})
    now = now_sydney()
    realtime = {
        ("TRIP_T9", "20261228"): RealtimeTrip(trip_delay=60),
        ("TRIP_M1", "20261228"): RealtimeTrip(
            stops={
                "EPP1": RealtimeStopUpdate(
                    departure_timestamp=int((now - timedelta(minutes=2)).timestamp())
                )
            }
        ),
    }

    actual = schedule.journeys(
        now, realtime, {"commute": Journey("commute", "EPP", "PAR")}
    )["commute"]
    today = {
        item["line"]: item
        for item in actual
        if item["scheduled"].startswith("2026-12-28")
    }

    assert today["T9"]["delay"] == 60
    assert "M1" not in today


def test_journeys_include_trip_id_fallback_and_service_dates() -> None:
    """Trip IDs without start dates still match their direct scheduled journey."""
    schedule = GtfsSchedule.from_zip(schedule_bundle(), {"EPP", "PAR"})
    realtime = {("TRIP_T9", ""): RealtimeTrip(trip_delay=120)}

    actual = schedule.journeys(
        now_sydney(), realtime, {"commute": Journey("commute", "EPP", "PAR")}
    )["commute"]

    assert actual[0]["delay"] == 120
    assert actual[0]["scheduled"].startswith("2026-12-28T09:10")


def test_journeys_skip_missing_trip_route_or_departure_time() -> None:
    """Incomplete schedule references do not leak malformed direct trips."""
    schedule = GtfsSchedule.from_zip(schedule_bundle(), {"EPP", "PAR"})
    schedule.stop_times["EPP"].extend(
        [
            StopTime("MISSING_TRIP", "EPP1", "09:05:00", 0, "1", "09:05:00"),
            StopTime("TRIP_T9", "EPP1", "", 0, "1", ""),
            StopTime("TRIP_NO_ROUTE", "EPP1", "09:06:00", 0, "1", "09:06:00"),
        ]
    )
    schedule.stop_times["PAR"].append(
        StopTime("TRIP_NO_ROUTE", "PAR", "10:06:00", 1, "", "10:06:00")
    )
    schedule.trips["TRIP_NO_ROUTE"] = Trip(
        "TRIP_NO_ROUTE", "MISSING_ROUTE", "WEEK", "Nowhere"
    )

    actual = schedule.journeys(
        now_sydney(), {}, {"commute": Journey("commute", "EPP", "PAR")}
    )["commute"]

    today = [item for item in actual if item["scheduled"].startswith("2026-12-28")]
    assert len(today) == 5
    assert all(item["line"] != "" for item in today)


def test_journeys_omit_empty_route_color_and_platform() -> None:
    """Optional presentation fields stay absent when the GTFS values are blank."""
    schedule = GtfsSchedule.from_zip(schedule_bundle(), {"EPP", "PAR"})
    route = schedule.routes["T9"]
    schedule.routes["T9"] = replace(route, color="")
    schedule.stop_times["EPP"] = [
        replace(stop_time, platform="") if stop_time.trip_id == "TRIP_T9" else stop_time
        for stop_time in schedule.stop_times["EPP"]
    ]

    train = next(
        item
        for item in schedule.journeys(
            now_sydney(), {}, {"commute": Journey("commute", "EPP", "PAR")}
        )["commute"]
        if item["line"] == "T9"
    )

    assert "color" not in train
    assert "platform" not in train


def test_journeys_use_stop_specific_delay_before_trip_delay() -> None:
    """Origin-stop delay takes priority over a trip-wide estimate."""
    schedule = GtfsSchedule.from_zip(schedule_bundle(), {"EPP", "PAR"})
    realtime = {
        ("TRIP_T9", "20261228"): RealtimeTrip(
            trip_delay=30,
            stops={"EPP1": RealtimeStopUpdate(departure_delay=90)},
        )
    }

    train = next(
        item
        for item in schedule.journeys(
            now_sydney(), realtime, {"commute": Journey("commute", "EPP", "PAR")}
        )["commute"]
        if item["line"] == "T9"
    )

    assert train["delay"] == 90


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, None),
        (-1, "unknown"),
        (0, "empty"),
        (1, "low"),
        (2, "moderate"),
        (3, "high"),
        (4, "very_high"),
        (5, "full"),
        (6, "full"),
        (99, "unknown"),
    ],
)
def test_occupancy_maps_to_departures_card_scale(
    value: int | None, expected: str | None
) -> None:
    """TfNSW values map to the card's documented normalized occupancy levels."""
    assert _occupancy(value) == expected


@pytest.mark.parametrize(
    ("route_type", "expected"),
    [
        (0, "tram"),
        (900, "tram"),
        (1, "metro"),
        (401, "metro"),
        (2, "train"),
        (100, "train"),
        (4, "ferry"),
        (1000, "ferry"),
        (3, "bus"),
        (700, "bus"),
        (712, "bus"),
        (9999, "other"),
    ],
)
def test_route_mode(route_type: int, expected: str) -> None:
    """Common GTFS and TfNSW extended route types map to card mode names."""
    assert _route_mode(route_type) == expected


def test_calendar_exceptions_add_and_remove_services() -> None:
    """Date exceptions override weekly calendars."""
    schedule = GtfsSchedule.from_zip(schedule_bundle(), {"EPP", "PAR"})
    schedule.calendar_dates[date(2026, 12, 28)] = {"WEEK": 2, "SPECIAL": 1}

    assert schedule._active_services(date(2026, 12, 28)) == {"SPECIAL"}


def test_calendar_without_active_weekday_returns_empty() -> None:
    """A service not operating on a weekday is not included."""
    schedule = GtfsSchedule.from_zip(schedule_bundle(), {"EPP", "PAR"})
    schedule.calendar["WEEK"]["monday"] = "0"

    assert schedule._active_services(date(2026, 12, 28)) == set()


def test_parse_trip_updates_uses_stop_delay_and_normalized_carriages() -> None:
    """TfNSW predictive carriage messages become Departures occupancy data."""
    feed = FeedMessage()
    feed.header.gtfs_realtime_version = "2.0"
    entity = feed.entity.add(id="test")
    update = entity.trip_update
    update.trip.trip_id = "TRIP_T9"
    update.trip.start_date = "20261228"
    update.delay = 42
    stop = update.stop_time_update.add(stop_id="EPP1")
    stop.departure.time = 1_798_450_000
    stop.departure_occupancy_status = 3
    carriage = stop.Extensions[CARRIAGE_PREDICTIVE_OCCUPANCY].add()
    carriage.position_in_consist = 2
    carriage.departure_occupancy_status = 4
    carriage.name = "A2"

    actual = parse_trip_updates(feed.SerializeToString())

    assert actual[("TRIP_T9", "20261228")].trip_delay == 42
    update_at_stop = actual[("TRIP_T9", "20261228")].stops[(None, "EPP1")]
    assert update_at_stop.departure_timestamp == 1_798_450_000
    assert update_at_stop.occupancy == "high"
    assert update_at_stop.occupancy_breakdowns == [
        {
            "type": "carriage",
            "label": "Carriages",
            "items": [{"id": 2, "label": "A2", "occupancy": "very_high"}],
        }
    ]


def test_parse_trip_updates_ignores_unrepresentable_timestamp() -> None:
    """An out-of-range provider timestamp is omitted without breaking parsing."""
    feed = FeedMessage()
    feed.header.gtfs_realtime_version = "2.0"
    update = feed.entity.add(id="bad_timestamp").trip_update
    update.trip.trip_id = "TRIP"
    stop = update.stop_time_update.add(stop_id="EPP1")
    stop.departure.time = 2**63 - 1

    parsed = parse_trip_updates(feed.SerializeToString())

    assert parsed[("TRIP", "")].stops[(None, "EPP1")].departure_timestamp is None


def test_parse_trip_updates_ignores_irrelevant_entities() -> None:
    """Entities without a trip update, trip ID, or stop ID are ignored."""
    feed = FeedMessage()
    feed.header.gtfs_realtime_version = "2.0"
    feed.entity.add(id="vehicle_only")
    empty_trip = feed.entity.add(id="empty_trip").trip_update
    empty_trip.trip.SetInParent()
    empty_trip.stop_time_update.add(stop_id="EPP1")
    update = feed.entity.add(id="no_stop").trip_update
    update.trip.trip_id = "TRIP"
    update.trip.schedule_relationship = TRIP_CANCELED
    update.stop_time_update.add()
    actual = parse_trip_updates(feed.SerializeToString())

    assert len(actual) == 1
    assert actual[("TRIP", "")].cancelled is True
    assert actual[("TRIP", "")].stops == {}


def test_parse_trip_updates_keeps_stop_without_arrival_or_departure_estimate() -> None:
    """A platform status can still be retained without a time event."""
    feed = FeedMessage()
    feed.header.gtfs_realtime_version = "2.0"
    update = feed.entity.add(id="no_event").trip_update
    update.trip.trip_id = "TRIP"
    stop = update.stop_time_update.add(stop_id="EPP1")
    stop.departure_occupancy_status = 1

    parsed = parse_trip_updates(feed.SerializeToString())

    assert parsed[("TRIP", "")].stops[(None, "EPP1")].departure_timestamp is None
    assert parsed[("TRIP", "")].stops[(None, "EPP1")].occupancy == "low"


def test_parse_trip_updates_ignores_negative_timestamps_and_uses_carriage_fallback() -> (
    None
):
    """Legacy carriage occupancy fields and negative event times are normalized."""
    feed = FeedMessage()
    feed.header.gtfs_realtime_version = "2.0"
    update = feed.entity.add(id="legacy_carriage").trip_update
    update.trip.trip_id = "TRIP"
    stop = update.stop_time_update.add(stop_id="EPP1")
    stop.departure.time = -1
    legacy = stop.Extensions[CARRIAGE_PREDICTIVE_OCCUPANCY].add()
    legacy.occupancy_status = 2
    no_status = stop.Extensions[CARRIAGE_PREDICTIVE_OCCUPANCY].add()
    no_status.name = "unknown"

    parsed = parse_trip_updates(feed.SerializeToString())
    result = parsed[("TRIP", "")].stops[(None, "EPP1")]

    assert result.departure_timestamp is None
    assert result.occupancy_breakdowns[0]["items"] == [
        {"id": 1, "label": "Carriage 1", "occupancy": "moderate"}
    ]


@pytest.mark.parametrize(
    "value", ["", "not-a-time", "-1:00:00", "09:60:00", "09:00:60"]
)
def test_service_time_rejects_invalid_gtfs_times(value: str) -> None:
    """Malformed GTFS times fail with a controlled parsing error."""
    with pytest.raises(ValueError, match="Invalid GTFS time"):
        _service_time(date(2026, 12, 28), value, ZoneInfo("Australia/Sydney"))


def test_parse_trip_updates_supports_arrival_delay_and_skipped_stop() -> None:
    """Arrival data is the fallback when a stop has no departure estimate."""
    feed = FeedMessage()
    feed.header.gtfs_realtime_version = "2.0"
    update = feed.entity.add(id="skip").trip_update
    update.trip.trip_id = "TRIP"
    stop = update.stop_time_update.add(stop_id="EPP1")
    stop.arrival.delay = 180
    stop.schedule_relationship = STOP_SKIPPED

    parsed = parse_trip_updates(feed.SerializeToString())
    stop_update = parsed[("TRIP", "")].stops[(None, "EPP1")]

    assert stop_update.arrival_delay == 180
    assert stop_update.skipped is True


def test_parse_vehicle_positions_maps_trip_occupancy() -> None:
    """A vehicle position's trip ID and service date key its occupancy."""
    feed = FeedMessage()
    feed.header.gtfs_realtime_version = "2.0"
    vehicle = feed.entity.add(id="bus").vehicle
    vehicle.trip.trip_id = "TRIP_550"
    vehicle.trip.start_date = "20261228"
    vehicle.occupancy_status = 2
    no_occupancy = feed.entity.add(id="no_occupancy").vehicle
    no_occupancy.trip.trip_id = "TRIP_T9"

    assert parse_vehicle_positions(feed.SerializeToString()) == {
        ("TRIP_550", "20261228"): "moderate"
    }


def test_parse_vehicle_positions_ignores_missing_trip_and_preserves_unknown() -> None:
    """Vehicle records without a trip are ignored; unknown levels stay safe."""
    feed = FeedMessage()
    feed.header.gtfs_realtime_version = "2.0"
    no_trip = feed.entity.add(id="no_trip").vehicle
    no_trip.occupancy_status = 3
    unknown = feed.entity.add(id="unknown").vehicle
    unknown.trip.trip_id = "TRIP"
    unknown.occupancy_status = 7

    assert parse_vehicle_positions(feed.SerializeToString()) == {
        ("TRIP", ""): "unknown"
    }


def test_parse_vehicle_positions_rejects_malformed_payload() -> None:
    """Invalid vehicle-position protobuf data gets a controlled error."""
    with pytest.raises(ValueError, match="vehicle-position feed is not valid"):
        parse_vehicle_positions(b"\x80")


def test_parse_trip_updates_rejects_malformed_payload() -> None:
    """Invalid protobuf input becomes a controlled parser error."""
    with pytest.raises(ValueError, match="not valid GTFS Realtime"):
        parse_trip_updates(b"\x80")
