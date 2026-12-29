"""Home Assistant tests for journey flows, sensors, and coordinators."""

from __future__ import annotations

import asyncio
import json
import zipfile
from datetime import timedelta
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import UpdateFailed
from pytest_homeassistant.common import MockConfigEntry

from custom_components.transportnsw_timetables.const import (
    CONF_API_KEY,
    CONF_DESTINATION_NAME,
    CONF_DESTINATION_STOP_ID,
    CONF_DESTINATION_STOP_IDS,
    CONF_FEED_ID,
    CONF_ORIGIN_STOP_ID,
    DOMAIN,
    SUBENTRY_TYPE_JOURNEY,
)
from custom_components.transportnsw_timetables import async_migrate_entry
from custom_components.transportnsw_timetables.coordinator import (
    TransportNSWCoordinator,
)
from custom_components.transportnsw_timetables.api import TfNSWApiError
from custom_components.transportnsw_timetables.gtfs import GtfsSchedule, Journey
from custom_components.transportnsw_timetables.sensor import _feed_icon
from tests.helpers import (
    empty_realtime_feed,
    now_sydney,
    schedule_bundle,
    vehicle_positions_feed,
)


@pytest.mark.parametrize(
    "feed_id",
    [
        "sydney_lightrail_innerwest",
        "sydney_lightrail_cbdandsoutheast",
        "parramatta_lightrail",
    ],
)
def test_light_rail_feeds_use_tram_icon(feed_id: str) -> None:
    """All light rail feeds use the same Home Assistant tram icon."""
    assert _feed_icon(feed_id) == "mdi:tram"


def _journey_subentry(
    *,
    subentry_id: str = "test-journey",
    feed_id: str = "sydneytrains",
    origin_stop_id: str = "EPP",
    destination_stop_id: str = "PAR",
    title: str = "Epping to Parramatta",
) -> dict[str, object]:
    """Build a Home Assistant journey subentry for setup tests."""
    return {
        "subentry_id": subentry_id,
        "subentry_type": SUBENTRY_TYPE_JOURNEY,
        "title": title,
        "unique_id": f"{feed_id}:{origin_stop_id}:{destination_stop_id}",
        "data": {
            CONF_FEED_ID: feed_id,
            CONF_ORIGIN_STOP_ID: origin_stop_id,
            CONF_DESTINATION_STOP_ID: destination_stop_id,
            "journey_name": "",
        },
    }


async def test_setup_entry_creates_direct_journey_sensor(
    hass: HomeAssistant, freezer
) -> None:
    """A journey subentry is exposed in the Departures source format."""
    freezer.move_to(now_sydney())
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="test-account",
        version=2,
        data={CONF_API_KEY: "test-key"},
        subentries_data=[_journey_subentry()],
    )
    entry.add_to_hass(hass)

    with (
        patch(
            "custom_components.transportnsw_timetables.api.TfNSWClient.async_get_schedule",
            return_value=schedule_bundle(),
        ),
        patch(
            "custom_components.transportnsw_timetables.api.TfNSWClient.async_get_trip_updates",
            return_value=empty_realtime_feed(),
        ),
        patch(
            "custom_components.transportnsw_timetables.api.TfNSWClient.async_get_vehicle_positions",
            return_value=vehicle_positions_feed(start_date=""),
        ),
        patch(
            "custom_components.transportnsw_timetables.api.TfNSWClient.async_get_departure_board",
            return_value=b'{"stopEvents": []}',
        ),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data.coordinators["sydneytrains"].update_interval == timedelta(
        minutes=1
    )
    entity = next(
        state
        for state in hass.states.async_all("sensor")
        if state.attributes.get("destination_stop_id") == "PAR"
    )
    assert entity.attributes["departures_version"] == 2
    assert entity.attributes["origin_stop_id"] == "EPP"
    assert entity.attributes["destination_stop_ids"] == ["PAR"]
    assert entity.attributes["destination_name"] == "Parramatta Station"
    assert entity.attributes["stop_name"] == "Epping Station → Parramatta Station"
    assert entity.attributes["attribution"] == "Transport for NSW"
    assert entity.attributes["departures"][0]["line"] == "T9"
    assert entity.attributes["departures"][0]["headsign"] == "Parramatta Station"
    assert entity.attributes["departures"][0]["origin"] == "Epping Station"
    assert entity.attributes["departures"][0]["occupancy"] == "moderate"

    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_setup_entry_refreshes_feed_schedules_concurrently(
    hass: HomeAssistant,
) -> None:
    """A slow feed refresh does not serialize setup of other configured feeds."""
    started_feeds: set[str] = set()
    all_schedules_started = asyncio.Event()
    release_schedule = asyncio.Event()

    class BlockingClient:
        def __init__(self, feed_id: str) -> None:
            self.feed_id = feed_id

        async def async_get_schedule(self) -> bytes:
            started_feeds.add(self.feed_id)
            if len(started_feeds) == 2:
                all_schedules_started.set()
            await release_schedule.wait()
            return schedule_bundle()

        async def async_get_trip_updates(self) -> bytes:
            return empty_realtime_feed()

        async def async_get_vehicle_positions(self) -> bytes:
            return vehicle_positions_feed(start_date="")

        async def async_get_departure_board(self, stop_name: str, when) -> bytes:
            return b'{"stopEvents": []}'

    def make_client(session, api_key: str, feed, **kwargs) -> BlockingClient:
        return BlockingClient(feed.feed_id)

    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="parallel-feed-test",
        version=2,
        data={CONF_API_KEY: "test-key"},
        subentries_data=[
            _journey_subentry(subentry_id="train", feed_id="sydneytrains"),
            _journey_subentry(subentry_id="metro", feed_id="metro"),
        ],
    )
    entry.add_to_hass(hass)

    with patch(
        "custom_components.transportnsw_timetables.TfNSWClient",
        side_effect=make_client,
    ):
        setup_task = hass.async_create_task(
            hass.config_entries.async_setup(entry.entry_id)
        )
        started_concurrently = False
        try:
            try:
                await asyncio.wait_for(all_schedules_started.wait(), timeout=0.25)
                started_concurrently = True
            except TimeoutError:
                pass
        finally:
            release_schedule.set()

        assert await setup_task
        await hass.async_block_till_done()

    assert started_concurrently, f"Feeds started serially: {sorted(started_feeds)}"
    assert entry.state is ConfigEntryState.LOADED


async def test_cold_start_schedule_failure_obeys_retry_interval(
    hass: HomeAssistant,
) -> None:
    """A missing cache does not cause a static download every poll interval."""
    client = type("Client", (), {})()
    client.async_get_schedule = AsyncMock(side_effect=OSError("offline"))
    client.async_get_trip_updates = AsyncMock(return_value=empty_realtime_feed())
    client.async_get_vehicle_positions = AsyncMock(return_value=empty_realtime_feed())
    coordinator = TransportNSWCoordinator(
        hass,
        client,
        {"journey": Journey("journey", "EPP", "PAR")},
        "retry-test",
        "sydneytrains",
    )

    with pytest.raises(UpdateFailed, match="Could not load the TfNSW timetable"):
        await coordinator._async_update_data()
    with pytest.raises(UpdateFailed, match="not available"):
        await coordinator._async_update_data()

    client.async_get_schedule.assert_awaited_once()


async def test_one_feed_coordinator_serves_multiple_journeys(
    hass: HomeAssistant,
) -> None:
    """Several journeys on one feed share its static and realtime requests."""
    client = type("Client", (), {})()
    client.async_get_schedule = AsyncMock(return_value=schedule_bundle())
    client.async_get_trip_updates = AsyncMock(return_value=empty_realtime_feed())
    client.async_get_vehicle_positions = AsyncMock(return_value=empty_realtime_feed())
    coordinator = TransportNSWCoordinator(
        hass,
        client,
        {
            "journey-one": Journey("journey-one", "EPP", "PAR"),
            "journey-two": Journey("journey-two", "EPP", "PAR"),
        },
        "shared-feed-test",
        "sydneytrains",
    )

    await coordinator.async_refresh()

    assert set(coordinator.data) == {"journey-one", "journey-two"}
    client.async_get_schedule.assert_awaited_once()
    client.async_get_trip_updates.assert_awaited_once()
    client.async_get_vehicle_positions.assert_awaited_once()


async def test_departure_board_platforms_enrich_trips_and_share_five_minute_cache(
    hass: HomeAssistant, freezer
) -> None:
    """Each origin's station board is shared and refreshes on a low-use cadence."""
    freezer.move_to(now_sydney())
    board = {
        "stopEvents": [
            {
                "departureTimePlanned": "2026-12-28T09:10:00+11:00",
                "transportation": {"number": "T9", "destination": {"name": "City"}},
                "location": {
                    "disassembledName": "Epping Station, Platform 2",
                    "properties": {"platform": "2"},
                },
            }
        ]
    }
    client = type("Client", (), {})()
    client.async_get_schedule = AsyncMock(return_value=schedule_bundle())
    client.async_get_trip_updates = AsyncMock(return_value=empty_realtime_feed())
    client.async_get_vehicle_positions = AsyncMock(return_value=empty_realtime_feed())
    client.async_get_departure_board = AsyncMock(
        return_value=json.dumps(board).encode()
    )
    coordinator = TransportNSWCoordinator(
        hass,
        client,
        {
            "journey-one": Journey("journey-one", "EPP", "PAR"),
            "journey-two": Journey("journey-two", "EPP", "PAR"),
        },
        "platform-board-test",
        "sydneytrains",
    )

    await coordinator.async_refresh()
    await coordinator.async_refresh()

    assert coordinator.data is not None
    t9 = next(item for item in coordinator.data["journey-one"] if item["line"] == "T9")
    assert t9["platform"] == "2"
    client.async_get_departure_board.assert_awaited_once_with(
        "Epping Station", now_sydney() + timedelta(minutes=10)
    )


async def test_departure_board_access_failure_does_not_hide_departures(
    hass: HomeAssistant, freezer
) -> None:
    """A missing Trip Planner API entitlement leaves timetable sensors available."""
    freezer.move_to(now_sydney())
    client = type("Client", (), {})()
    client.async_get_schedule = AsyncMock(return_value=schedule_bundle())
    client.async_get_trip_updates = AsyncMock(return_value=empty_realtime_feed())
    client.async_get_vehicle_positions = AsyncMock(return_value=empty_realtime_feed())
    client.async_get_departure_board = AsyncMock(
        side_effect=TfNSWApiError("rejected", status=403)
    )
    coordinator = TransportNSWCoordinator(
        hass,
        client,
        {"journey": Journey("journey", "EPP", "PAR")},
        "platform-board-denied-test",
        "sydneytrains",
    )

    await coordinator.async_refresh()

    assert coordinator.data is not None
    assert coordinator.data["journey"]


async def test_bus_feed_skips_station_board_requests(
    hass: HomeAssistant, freezer
) -> None:
    """Bus stands are neither needed nor requested as platform metadata."""
    freezer.move_to(now_sydney())
    client = type("Client", (), {})()
    client.async_get_schedule = AsyncMock(return_value=schedule_bundle())
    client.async_get_trip_updates = AsyncMock(return_value=empty_realtime_feed())
    client.async_get_vehicle_positions = AsyncMock(return_value=empty_realtime_feed())
    client.async_get_departure_board = AsyncMock(return_value=b'{"stopEvents": []}')
    coordinator = TransportNSWCoordinator(
        hass,
        client,
        {"journey": Journey("journey", "EPP", "PAR")},
        "bus-board-skip-test",
        "buses",
    )

    await coordinator.async_refresh()

    client.async_get_departure_board.assert_not_awaited()


async def test_vehicle_position_failure_does_not_hide_departures(
    hass: HomeAssistant,
) -> None:
    """A vehicle-position permission problem leaves timetable departures live."""
    client = type("Client", (), {})()
    client.async_get_schedule = AsyncMock(return_value=schedule_bundle())
    client.async_get_trip_updates = AsyncMock(return_value=empty_realtime_feed())
    client.async_get_vehicle_positions = AsyncMock(
        side_effect=TfNSWApiError("rejected", status=403)
    )
    coordinator = TransportNSWCoordinator(
        hass,
        client,
        {"journey": Journey("journey", "EPP", "PAR")},
        "vehicle-permission-test",
        "buses",
    )

    await coordinator.async_refresh()

    assert coordinator.data is not None
    assert coordinator.data["journey"]


async def test_station_board_migration_keeps_credentials(
    hass: HomeAssistant,
) -> None:
    """Old board entries keep the API key and can add journeys after migration."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="sydneytrains",
        version=1,
        data={
            CONF_API_KEY: "saved-key",
            CONF_FEED_ID: "sydneytrains",
            "stop_ids": ["EPP"],
        },
        options={"stop_ids": ["EPP"]},
    )
    entry.add_to_hass(hass)

    assert await async_migrate_entry(hass, entry)

    assert entry.version == 2
    assert entry.data == {CONF_API_KEY: "saved-key"}
    assert not entry.options


async def test_config_flow_reuses_one_key_for_multiple_mode_journeys(
    hass: HomeAssistant, freezer
) -> None:
    """The account stores one key and lets users add feed-specific journeys."""
    freezer.move_to(now_sydney())
    with (
        patch(
            "custom_components.transportnsw_timetables.api.TfNSWClient.async_get_schedule",
            return_value=schedule_bundle(
                include_route_625=True,
                separate_bus_stands=True,
                separate_bus_origin=True,
            ),
        ),
        patch(
            "custom_components.transportnsw_timetables.api.TfNSWClient.async_get_trip_updates",
            return_value=empty_realtime_feed(),
        ),
        patch(
            "custom_components.transportnsw_timetables.api.TfNSWClient.async_get_vehicle_positions",
            return_value=empty_realtime_feed(),
        ),
        patch(
            "custom_components.transportnsw_timetables.api.TfNSWClient.async_get_departure_board",
            return_value=b'{"stopEvents": []}',
        ),
        patch(
            "custom_components.transportnsw_timetables.config_flow.GtfsSchedule.from_zip",
            wraps=GtfsSchedule.from_zip,
        ) as parse_schedule,
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "user"}
        )
        assert result["step_id"] == "user"

        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            user_input={
                CONF_API_KEY: "test-key",
                CONF_FEED_ID: "sydneytrains",
                "journey_name": "To Parramatta Station",
            },
        )
        assert result["step_id"] == "origin_search"
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], user_input={"stop_query": "Epping"}
        )
        assert result["step_id"] == "origin_select"
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], user_input={CONF_ORIGIN_STOP_ID: "EPP"}
        )
        assert result["step_id"] == "journey_navigation"
        assert "origin_search" in result["menu_options"]
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], user_input={"next_step_id": "destination_search"}
        )
        assert result["step_id"] == "destination_search"
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], user_input={"stop_query": "Parramatta"}
        )
        assert result["step_id"] == "destination_matches_menu"
        assert "origin_search" in result["menu_options"]
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], user_input={"next_step_id": "origin_search"}
        )
        assert result["step_id"] == "origin_search"
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], user_input={"stop_query": "Parramatta"}
        )
        assert result["step_id"] == "origin_select"
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], user_input={CONF_ORIGIN_STOP_ID: "PAR"}
        )
        assert result["step_id"] == "journey_navigation"
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], user_input={"next_step_id": "origin_search"}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], user_input={"stop_query": "Epping"}
        )
        assert result["step_id"] == "origin_select"
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], user_input={CONF_ORIGIN_STOP_ID: "EPP"}
        )
        assert result["step_id"] == "journey_navigation"
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], user_input={"next_step_id": "destination_search"}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], user_input={"stop_query": "Parramatta"}
        )
        assert result["step_id"] == "destination_matches_menu"
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], user_input={"next_step_id": "destination_select"}
        )
        assert result["step_id"] == "destination_select"
        assert parse_schedule.call_count == 0
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], user_input={CONF_DESTINATION_STOP_ID: "PAR"}
        )
        if result["type"] == "progress":
            await hass.async_block_till_done()
            result = await hass.config_entries.flow.async_configure(result["flow_id"])
        assert result["step_id"] == "journey_review"
        assert parse_schedule.call_count == 1
        assert parse_schedule.call_args.args[1] == {
            "EPP",
            "PAR",
            "PAR_A1",
            "PAR_A2",
        }
        assert "origin_search" in result["menu_options"]
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], user_input={"next_step_id": "destination_search"}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], user_input={"stop_query": "Parramatta"}
        )
        assert result["step_id"] == "destination_matches_menu"
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], user_input={"next_step_id": "destination_select"}
        )
        assert result["step_id"] == "destination_select"
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], user_input={CONF_DESTINATION_STOP_ID: "PAR"}
        )
        assert result["step_id"] == "journey_review"
        assert parse_schedule.call_count == 1
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], user_input={"next_step_id": "finish_journey"}
        )
        assert result["type"] == "create_entry"
        await hass.async_block_till_done()

        entry = hass.config_entries.async_entries(DOMAIN)[0]
        assert entry.data == {CONF_API_KEY: "test-key"}
        assert len(entry.subentries) == 1
        assert entry.state is ConfigEntryState.LOADED

        result = await hass.config_entries.subentries.async_init(
            (entry.entry_id, SUBENTRY_TYPE_JOURNEY), context={"source": "user"}
        )
        assert result["step_id"] == "user"
        result = await hass.config_entries.subentries.async_configure(
            result["flow_id"],
            user_input={CONF_FEED_ID: "buses", "journey_name": "Bus to Parramatta"},
        )
        assert result["step_id"] == "origin_search"
        result = await hass.config_entries.subentries.async_configure(
            result["flow_id"], user_input={"stop_query": "Pennant Hills Rd"}
        )
        result = await hass.config_entries.subentries.async_configure(
            result["flow_id"], user_input={CONF_ORIGIN_STOP_ID: "211847"}
        )
        assert result["step_id"] == "journey_navigation"
        result = await hass.config_entries.subentries.async_configure(
            result["flow_id"], user_input={"next_step_id": "destination_search"}
        )
        result = await hass.config_entries.subentries.async_configure(
            result["flow_id"], user_input={"stop_query": "Parramatta"}
        )
        assert result["step_id"] == "destination_matches_menu"
        result = await hass.config_entries.subentries.async_configure(
            result["flow_id"], user_input={"next_step_id": "destination_select"}
        )
        assert result["step_id"] == "destination_select"
        result = await hass.config_entries.subentries.async_configure(
            result["flow_id"], user_input={CONF_DESTINATION_STOP_ID: "PAR"}
        )
        if result["type"] == "progress":
            await hass.async_block_till_done()
            result = await hass.config_entries.subentries.async_configure(
                result["flow_id"]
            )
        assert result["step_id"] == "journey_review"
        assert parse_schedule.call_args.args[1] == {
            "211847",
            "PAR",
            "PAR_A1",
            "PAR_A2",
        }
        result = await hass.config_entries.subentries.async_configure(
            result["flow_id"], user_input={"next_step_id": "finish_journey"}
        )
        assert result["type"] == "create_entry"
        await hass.async_block_till_done()

    assert len(entry.subentries) == 2
    assert entry.data == {CONF_API_KEY: "test-key"}
    bus_subentry = next(
        subentry
        for subentry in entry.subentries.values()
        if subentry.data[CONF_FEED_ID] == "buses"
    )
    assert bus_subentry.data[CONF_DESTINATION_STOP_IDS] == [
        "PAR",
        "PAR_A1",
        "PAR_A2",
    ]
    assert bus_subentry.data[CONF_DESTINATION_NAME] == "Parramatta Station"
    sensors = [
        state
        for state in hass.states.async_all("sensor")
        if state.attributes.get("destination_stop_id") == "PAR"
    ]
    assert len(sensors) == 2
    bus_sensor = next(
        state for state in sensors if state.attributes["source"] == "Buses"
    )
    assert bus_sensor.attributes["destination_stop_ids"] == [
        "PAR",
        "PAR_A1",
        "PAR_A2",
    ]
    assert bus_sensor.attributes["destination_name"] == "Parramatta Station"
    bus_departures = bus_sensor.attributes["departures"]
    assert {item["line"] for item in bus_departures} >= {"550", "625"}
    assert {
        item["origin"] for item in bus_departures if item["line"] in {"550", "625"}
    } == {"Pennant Hills Rd opp Cumberland High School"}
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_config_flow_rejects_a_destination_before_the_origin(
    hass: HomeAssistant,
) -> None:
    """The setup flow rejects a station pair with no direct service in order."""
    with patch(
        "custom_components.transportnsw_timetables.api.TfNSWClient.async_get_schedule",
        return_value=schedule_bundle(),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "user"}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_API_KEY: "test-key", CONF_FEED_ID: "sydneytrains"},
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"stop_query": "Parramatta"}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_ORIGIN_STOP_ID: "PAR"}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"next_step_id": "destination_search"}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"stop_query": "Epping"}
        )
        assert result["step_id"] == "destination_matches_menu"
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"next_step_id": "destination_select"}
        )
        assert result["step_id"] == "destination_select"
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_DESTINATION_STOP_ID: "EPP"}
        )
        if result["type"] == "progress":
            await hass.async_block_till_done()
            result = await hass.config_entries.flow.async_configure(result["flow_id"])

    assert result["type"] == "menu"
    assert result["step_id"] == "destination_search_empty"
    assert "origin_search" in result["menu_options"]
    assert "destination_search" in result["menu_options"]
    assert "destination_select" not in result["menu_options"]
    assert hass.config_entries.async_entries(DOMAIN) == []
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "destination_search"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"stop_query": "Epping Sta"}
    )
    assert result["step_id"] == "destination_search_empty"
    assert "destination_select" not in result["menu_options"]
    assert result["description_placeholders"]["destination"] == (
        "stops matching 'Epping Sta'"
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "journey_settings"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_FEED_ID: "sydneytrains", "journey_name": "Wrong direction"},
    )
    assert result["step_id"] == "journey_navigation"
    assert "finish_journey" not in result["menu_options"]


async def test_config_flow_handles_corrupt_schedule_in_route_check(
    hass: HomeAssistant,
) -> None:
    """A broken GTFS archive returns a flow error instead of escaping the task."""
    with (
        patch(
            "custom_components.transportnsw_timetables.api.TfNSWClient.async_get_schedule",
            return_value=schedule_bundle(),
        ),
        patch(
            "custom_components.transportnsw_timetables.config_flow.GtfsSchedule.from_zip",
            side_effect=zipfile.BadZipFile,
        ),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "user"}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_API_KEY: "test-key", CONF_FEED_ID: "sydneytrains"},
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"stop_query": "Epping"}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_ORIGIN_STOP_ID: "EPP"}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"next_step_id": "destination_search"}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"stop_query": "Parramatta"}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"next_step_id": "destination_select"}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_DESTINATION_STOP_ID: "PAR"}
        )
        if result["type"] == "progress":
            await hass.async_block_till_done()
            result = await hass.config_entries.flow.async_configure(result["flow_id"])

    assert result["type"] == "menu"
    assert result["step_id"] == "destination_search_failed"
    assert "destination_search" in result["menu_options"]
