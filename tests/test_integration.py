"""Home Assistant tests for config flow and sensor setup."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import UpdateFailed
from pytest_homeassistant.common import MockConfigEntry

from custom_components.transportnsw_timetables.const import (
    CONF_API_KEY,
    CONF_FEED_ID,
    CONF_STOP_IDS,
    DOMAIN,
)
from custom_components.transportnsw_timetables.coordinator import (
    TransportNSWCoordinator,
)
from custom_components.transportnsw_timetables.sensor import _feed_icon
from tests.helpers import empty_realtime_feed, schedule_bundle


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


async def test_setup_entry_creates_departures_sensor(hass: HomeAssistant) -> None:
    """A configured stop is exposed with the Departures source attributes."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="sydneytrains",
        data={
            CONF_API_KEY: "test-key",
            CONF_FEED_ID: "sydneytrains",
            CONF_STOP_IDS: ["EPP"],
        },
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
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    entity = hass.states.get("sensor.epping_station_departures")
    assert entity is not None
    assert entity.attributes["departures_version"] == 2
    assert entity.attributes["stop_id"] == "EPP"
    assert entity.attributes["attribution"] == "Transport for NSW"
    assert entity.attributes["departures"][0]["line"] == "T9"

    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_cold_start_schedule_failure_obeys_retry_interval(
    hass: HomeAssistant,
) -> None:
    """A missing cache does not cause a static download every poll interval."""
    client = type("Client", (), {})()
    client.async_get_schedule = AsyncMock(side_effect=OSError("offline"))
    client.async_get_trip_updates = AsyncMock(return_value=empty_realtime_feed())
    coordinator = TransportNSWCoordinator(hass, client, {"EPP"}, "retry-test")

    with pytest.raises(UpdateFailed, match="Could not load the TfNSW timetable"):
        await coordinator._async_update_data()
    with pytest.raises(UpdateFailed, match="not available"):
        await coordinator._async_update_data()

    client.async_get_schedule.assert_awaited_once()


async def test_config_flow_searches_and_creates_a_stop_board(
    hass: HomeAssistant,
) -> None:
    """The UI flow validates the feed, searches stops, and creates the entry."""
    with (
        patch(
            "custom_components.transportnsw_timetables.api.TfNSWClient.async_get_schedule",
            return_value=schedule_bundle(),
        ),
        patch(
            "custom_components.transportnsw_timetables.api.TfNSWClient.async_get_trip_updates",
            return_value=empty_realtime_feed(),
        ),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "user"}
        )
        assert result["type"] == "form"
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            user_input={CONF_FEED_ID: "sydneytrains", CONF_API_KEY: "test-key"},
        )
        assert result["step_id"] == "stop_search"

        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], user_input={"stop_query": "Epping"}
        )
        assert result["step_id"] == "stops"

        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            user_input={CONF_STOP_IDS: ["EPP"], "add_more": False},
        )

    assert result["type"] == "create_entry"
    await hass.async_block_till_done()
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    assert entry.data[CONF_STOP_IDS] == ["EPP"]
    assert entry.state is ConfigEntryState.LOADED
