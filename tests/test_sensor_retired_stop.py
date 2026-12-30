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
from custom_components.transportnsw_timetables.gtfs import GtfsSchedule
from custom_components.transportnsw_timetables.sensor import TransportNSWJourneySensor
from tests.helpers import schedule_bundle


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
    subentry = SimpleNamespace(
        subentry_id="bus-to-parramatta",
        title="To Parramatta Station",
        data={
            CONF_FEED_ID: "buses",
            CONF_ORIGIN_STOP_ID: "211847",
            CONF_DESTINATION_STOP_ID: "PAR_A1",
            CONF_DESTINATION_STOP_IDS: ["PAR_A1", "PAR_A2"],
            CONF_DESTINATION_NAME: "Parramatta Station",
            CONF_JOURNEY_NAME: "",
        },
    )
    sensor = TransportNSWJourneySensor(
        SimpleNamespace(schedule=schedule, data={subentry.subentry_id: []}),
        subentry,
    )

    attributes = sensor.extra_state_attributes

    assert (
        attributes["stop_name"]
        == "Pennant Hills Rd opp Cumberland High School → Parramatta Station"
    )
    assert attributes["destination_stop_id"] == "PAR_A1"
    assert attributes["destination_stop_ids"] == ["PAR_A1", "PAR_A2"]
    assert attributes["destination_name"] == "Parramatta Station"
    assert attributes["departures"] == []
