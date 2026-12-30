"""Home Assistant sensor attributes remain safe when a selected stop retires."""

from __future__ import annotations

from types import SimpleNamespace

from custom_components.transportnsw_timetables.const import (
    CONF_DESTINATION_NAME,
    CONF_DESTINATION_STOP_IDS,
    CONF_DESTINATION_STOP_ID,
    CONF_FEED_ID,
    CONF_JOURNEY_NAME,
    CONF_ORIGIN_STOP_ID,
)
from custom_components.transportnsw_timetables.coordinator import DepartureSnapshot
from custom_components.transportnsw_timetables.departure import format_departures_v2
from custom_components.transportnsw_timetables.gtfs import GtfsSchedule, Journey
from custom_components.transportnsw_timetables.sensor import TransportNSWJourneySensor
from tests.helpers import now_sydney, schedule_bundle


def test_sensor_attributes_keep_retired_primary_and_available_group_member() -> None:
    """The sensor preserves configured IDs and uses the selected destination name."""
    schedule = GtfsSchedule.from_zip(
        schedule_bundle(
            include_route_625=True,
            separate_bus_stands=True,
            separate_bus_origin=True,
        ),
        {"211847", "PAR_A1", "PAR_A2"},
    )
    schedule.stops.pop("PAR_A1")
    schedule.stop_times.pop("PAR_A1")
    schedule.trip_stop_times = {
        trip_id: [row for row in rows if row.stop_id != "PAR_A1"]
        for trip_id, rows in schedule.trip_stop_times.items()
    }
    journey = Journey(
        "bus-to-parramatta",
        "211847",
        "PAR_A1",
        ("PAR_A1", "PAR_A2"),
        "Parramatta Station",
    )
    departures = schedule.departure_values(
        now_sydney(), {}, {journey.journey_id: journey}
    )[journey.journey_id]
    subentry = SimpleNamespace(
        subentry_id=journey.journey_id,
        title="To Parramatta Station",
        data={
            CONF_FEED_ID: "buses",
            CONF_ORIGIN_STOP_ID: journey.origin_stop_id,
            CONF_DESTINATION_STOP_ID: journey.destination_stop_id,
            CONF_DESTINATION_STOP_IDS: list(journey.all_destination_stop_ids),
            CONF_DESTINATION_NAME: journey.destination_name,
            CONF_JOURNEY_NAME: "",
        },
    )
    coordinator = SimpleNamespace(
        schedule=schedule,
        data={subentry.subentry_id: departures},
        snapshot=DepartureSnapshot(schedule, {subentry.subentry_id: departures}),
    )
    sensor = TransportNSWJourneySensor(coordinator, subentry)

    attributes = sensor.extra_state_attributes

    assert (
        attributes["stop_name"]
        == "Pennant Hills Rd opp Cumberland High School → Parramatta Station"
    )
    assert attributes["destination_stop_id"] == "PAR_A1"
    assert attributes["destination_stop_ids"] == ["PAR_A1", "PAR_A2"]
    assert attributes["destination_name"] == "Parramatta Station"
    assert attributes["departures"] == format_departures_v2(departures)
    assert {item["line"] for item in attributes["departures"]} == {"625"}
    assert all(
        item["headsign"] == "Parramatta Station" for item in attributes["departures"]
    )
    original_unique_id = sensor._attr_unique_id
    subentry.title = "Renamed trip"
    assert sensor.device_info["name"] == "Renamed trip"
    assert sensor._attr_unique_id == original_unique_id == journey.journey_id
