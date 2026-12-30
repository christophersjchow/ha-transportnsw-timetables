"""Home Assistant tests for journey flows, sensors, and coordinators."""

from __future__ import annotations

import asyncio
import json
import zipfile
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState, SOURCE_REAUTH
from homeassistant.core import HomeAssistant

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
from custom_components.transportnsw_timetables import (
    async_migrate_entry,
    async_unload_entry,
)
from custom_components.transportnsw_timetables.coordinator import (
    TransportNSWCoordinator,
)
from custom_components.transportnsw_timetables.tfnsw_realtime import (
    FeedMessage,
    TRIP_CANCELED,
)
from custom_components.transportnsw_timetables.api import TfNSWApiError
from tests.ha_compat import MockConfigEntry
from custom_components.transportnsw_timetables.gtfs import GtfsSchedule, Journey
from custom_components.transportnsw_timetables.sensor import _feed_icon
from tests.helpers import (
    ScriptedFeedClient,
    ScriptedFeedRecorder,
    ScriptedResponse,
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


async def test_unload_entry_shuts_down_each_feed_coordinator() -> None:
    """Successful unload waits for map and optional coordinator tasks."""
    coordinator = SimpleNamespace(async_shutdown=AsyncMock())
    unload_platforms = AsyncMock(return_value=True)
    entry = SimpleNamespace(
        entry_id="account-1",
        runtime_data=SimpleNamespace(coordinators={"buses": coordinator}),
    )
    hass = SimpleNamespace(
        config_entries=SimpleNamespace(
            async_unload_platforms=unload_platforms,
            async_entries=lambda _domain: [],
        )
    )

    with patch(
        "custom_components.transportnsw_timetables.remove_card_module"
    ) as remove_card_module:
        assert await async_unload_entry(hass, entry)

    unload_platforms.assert_awaited_once()
    coordinator.async_shutdown.assert_awaited_once()
    remove_card_module.assert_called_once_with(hass)


def test_main_config_flow_translates_product_access_error() -> None:
    """The account setup and reauth flows explain TfNSW product access errors."""
    integration = Path(__file__).parents[1] / "custom_components" / DOMAIN
    for filename in ("strings.json", "translations/en.json"):
        translations = json.loads((integration / filename).read_text())
        message = translations["config"]["error"]["product_access"]
        assert "TfNSW timetable product" in message
        assert "Enable the product" in message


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


async def _await_coordinator_tasks(coordinator: TransportNSWCoordinator) -> None:
    """Wait for setup and optional refresh tasks in deterministic tests."""
    if task := coordinator._initial_refresh_task:
        await asyncio.wait_for(task, timeout=5)
    if task := coordinator._optional_refresh_task:
        await asyncio.wait_for(task, timeout=5)
    if task := coordinator._route_map_task:
        await asyncio.wait_for(task, timeout=5)


async def _await_entry_coordinator_tasks(entry: MockConfigEntry) -> None:
    """Wait for every feed task without making production setup wait for it."""
    for coordinator in entry.runtime_data.coordinators.values():
        await _await_coordinator_tasks(coordinator)


def _delayed_t9_update() -> bytes:
    """Build a realtime T9 estimate used to detect stale task publication."""
    feed = FeedMessage()
    feed.header.gtfs_realtime_version = "2.0"
    update = feed.entity.add(id="t9-delay").trip_update
    update.trip.trip_id = "TRIP_T9"
    update.trip.start_date = "20261228"
    stop = update.stop_time_update.add(stop_id="EPP1", stop_sequence=1)
    stop.departure.delay = 300
    return feed.SerializeToString()


def _cancelled_t9_update() -> bytes:
    """Build a cancellation for the first synthetic train departure."""
    feed = FeedMessage()
    feed.header.gtfs_realtime_version = "2.0"
    update = feed.entity.add(id="t9-cancelled").trip_update
    update.trip.trip_id = "TRIP_T9"
    update.trip.start_date = "20261228"
    update.trip.schedule_relationship = TRIP_CANCELED
    return feed.SerializeToString()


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
            return_value=_cancelled_t9_update(),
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
        await _await_entry_coordinator_tasks(entry)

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
    assert entity.attributes["route_map_version"] == 1
    assert entity.attributes["route_map_status"] == "unavailable"
    assert entity.attributes["route_map_revision"].startswith("sydneytrains-")
    assert entity.attributes["route_map_departures"]


async def test_route_map_build_failure_keeps_departures_available(
    hass: HomeAssistant, freezer
) -> None:
    """Optional route-map failures do not replace scheduled sensor data."""
    freezer.move_to(now_sydney())
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="map-failure-account",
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
            return_value=_cancelled_t9_update(),
        ),
        patch(
            "custom_components.transportnsw_timetables.api.TfNSWClient.async_get_vehicle_positions",
            return_value=vehicle_positions_feed(start_date=""),
        ),
        patch(
            "custom_components.transportnsw_timetables.api.TfNSWClient.async_get_departure_board",
            return_value=b'{"stopEvents": []}',
        ),
        patch(
            "custom_components.transportnsw_timetables.coordinator._build_route_catalogs",
            side_effect=ValueError("synthetic optional map failure"),
        ),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        await _await_entry_coordinator_tasks(entry)

    entity = next(
        state
        for state in hass.states.async_all("sensor")
        if state.attributes.get("destination_stop_id") == "PAR"
    )
    assert entity.attributes["departures_version"] == 2
    assert isinstance(entity.attributes["departures"], list)
    assert entity.attributes["route_map_version"] == 1
    assert entity.attributes["route_map_status"] == "unavailable"
    assert entity.attributes["stop_name"] == "Epping Station → Parramatta Station"
    assert entity.attributes["attribution"] == "Transport for NSW"
    assert entity.attributes["departures"][0]["line"] == "T9"
    assert entity.attributes["departures"][0]["cancelled"] is True
    assert entity.attributes["departures"][0]["headsign"] == "Parramatta Station"
    assert entity.attributes["departures"][0]["origin"] == "Epping Station"
    assert entity.attributes["departures"][0]["occupancy"] == "moderate"
    departures = entity.attributes["departures"]
    assert {item["mode"] for item in departures} == {
        "train",
        "metro",
        "bus",
        "ferry",
        "tram",
    }
    assert departures[0]["platform"] == "1"
    assert departures[0]["realtime"] is True
    assert departures[1]["realtime"] is False
    assert datetime.fromisoformat(entity.state) == datetime.fromisoformat(
        "2026-12-28T09:20:00+11:00"
    )
    assert all("platform" not in item for item in departures if item["mode"] == "bus")

    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_real_sensor_publishes_empty_departures_for_retired_destination(
    hass: HomeAssistant, freezer
) -> None:
    """A missing stop still has a valid, empty Departures v2 sensor contract."""
    freezer.move_to(now_sydney())
    subentry = _journey_subentry(destination_stop_id="RETIRED", title="Renamed trip")
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="retired-destination-test",
        version=2,
        data={CONF_API_KEY: "test-key"},
        subentries_data=[subentry],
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
        await _await_entry_coordinator_tasks(entry)

    entity = next(
        state
        for state in hass.states.async_all("sensor")
        if state.attributes.get("destination_stop_id") == "RETIRED"
    )
    assert entity.attributes["departures_version"] == 2
    assert entity.attributes["journey_name"] == "Renamed trip"
    assert entity.attributes["destination_stop_id"] == "RETIRED"
    assert entity.attributes["unavailable_stop_ids"] == ["RETIRED"]
    assert entity.attributes["departures"] == []

    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_disabled_polling_keeps_initial_departures_without_interval(
    hass: HomeAssistant,
) -> None:
    """An entry with polling disabled still publishes its first schedule."""
    recorder = ScriptedFeedRecorder()

    def make_client(session, api_key: str, feed, **kwargs) -> ScriptedFeedClient:
        return ScriptedFeedClient(
            feed.feed_id,
            {
                "schedule": ScriptedResponse(schedule_bundle()),
                "trip_updates": ScriptedResponse(empty_realtime_feed()),
                "vehicle_positions": ScriptedResponse(empty_realtime_feed()),
                "departure_board": ScriptedResponse(b'{"stopEvents": []}'),
            },
            recorder,
        )

    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="disabled-polling-test",
        version=2,
        data={CONF_API_KEY: "test-key"},
        pref_disable_polling=True,
        subentries_data=[_journey_subentry(feed_id="buses")],
    )
    entry.add_to_hass(hass)

    with patch(
        "custom_components.transportnsw_timetables.schedule_acquisition.TfNSWClient",
        side_effect=make_client,
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await _await_entry_coordinator_tasks(entry)

    coordinator = entry.runtime_data.coordinators["buses"]
    assert coordinator.data and coordinator.data["test-journey"]
    assert coordinator._unsub_refresh is None
    assert recorder.count("schedule") == 1
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_setup_entry_refreshes_feed_schedules_concurrently(
    hass: HomeAssistant,
) -> None:
    """A slow feed refresh does not serialize setup of other configured feeds."""
    recorder = ScriptedFeedRecorder()
    release_schedule = asyncio.Event()

    def make_client(session, api_key: str, feed, **kwargs) -> ScriptedFeedClient:
        return ScriptedFeedClient(
            feed.feed_id,
            {
                "schedule": ScriptedResponse(schedule_bundle(), release_schedule),
                "trip_updates": ScriptedResponse(empty_realtime_feed()),
                "vehicle_positions": ScriptedResponse(
                    vehicle_positions_feed(start_date="")
                ),
                "departure_board": ScriptedResponse(b'{"stopEvents": []}'),
            },
            recorder,
        )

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

    with (
        patch("homeassistant.util.dt.now", return_value=now_sydney()),
        patch(
            "custom_components.transportnsw_timetables.schedule_acquisition.TfNSWClient",
            side_effect=make_client,
        ),
    ):
        setup_task = hass.async_create_task(
            hass.config_entries.async_setup(entry.entry_id)
        )
        try:
            await asyncio.wait_for(recorder.wait_for_count("schedule", 2), timeout=5)
        finally:
            release_schedule.set()
            assert await asyncio.wait_for(setup_task, timeout=10)
        await _await_entry_coordinator_tasks(entry)
        await hass.async_block_till_done()

    assert recorder.count("schedule", feed_id="sydneytrains") == 1
    assert recorder.count("schedule", feed_id="metro") == 1
    assert entry.state is ConfigEntryState.LOADED


async def test_slow_required_feed_does_not_block_healthy_feed_setup(
    hass: HomeAssistant,
) -> None:
    """The first usable feed lets Home Assistant set up while another waits."""
    recorder = ScriptedFeedRecorder()
    release_train_schedule = asyncio.Event()

    def make_client(session, api_key: str, feed, **kwargs) -> ScriptedFeedClient:
        gate = release_train_schedule if feed.feed_id == "sydneytrains" else None
        return ScriptedFeedClient(
            feed.feed_id,
            {
                "schedule": ScriptedResponse(schedule_bundle(), gate),
                "trip_updates": ScriptedResponse(empty_realtime_feed()),
                "vehicle_positions": ScriptedResponse(empty_realtime_feed()),
                "departure_board": ScriptedResponse(b'{"stopEvents": []}'),
            },
            recorder,
        )

    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="slow-feed-test",
        version=2,
        data={CONF_API_KEY: "test-key"},
        subentries_data=[
            _journey_subentry(subentry_id="train", feed_id="sydneytrains"),
            _journey_subentry(subentry_id="metro", feed_id="metro"),
        ],
    )
    entry.add_to_hass(hass)

    with patch(
        "custom_components.transportnsw_timetables.schedule_acquisition.TfNSWClient",
        side_effect=make_client,
    ):
        setup_task = hass.async_create_task(
            hass.config_entries.async_setup(entry.entry_id)
        )
        try:
            await asyncio.wait_for(recorder.wait_for_count("schedule", 2), timeout=5)
            assert await asyncio.wait_for(setup_task, timeout=5)
            train = entry.runtime_data.coordinators["sydneytrains"]
            metro = entry.runtime_data.coordinators["metro"]
            await _await_coordinator_tasks(metro)

            assert train.schedule is None
            assert metro.schedule is not None
            assert metro.data and metro.data["metro"]
            assert train._initial_refresh_task is not None
            assert not train._initial_refresh_task.done()
        finally:
            release_train_schedule.set()

        await _await_entry_coordinator_tasks(entry)

    assert entry.runtime_data.coordinators["sydneytrains"].schedule is not None
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_all_cold_feed_failures_preserve_home_assistant_setup_retry(
    hass: HomeAssistant,
) -> None:
    """All-offline setup uses HA retry and recovers when feeds return."""
    recorder = ScriptedFeedRecorder()
    online = False

    def make_client(session, api_key: str, feed, **kwargs) -> ScriptedFeedClient:
        return ScriptedFeedClient(
            feed.feed_id,
            {
                "schedule": ScriptedResponse(
                    schedule_bundle() if online else OSError("offline")
                ),
                "trip_updates": ScriptedResponse(empty_realtime_feed()),
                "vehicle_positions": ScriptedResponse(empty_realtime_feed()),
                "departure_board": ScriptedResponse(b'{"stopEvents": []}'),
            },
            recorder,
        )

    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="offline-feeds-test",
        version=2,
        data={CONF_API_KEY: "test-key"},
        subentries_data=[
            _journey_subentry(subentry_id="train", feed_id="sydneytrains"),
            _journey_subentry(subentry_id="metro", feed_id="metro"),
        ],
    )
    entry.add_to_hass(hass)

    with patch(
        "custom_components.transportnsw_timetables.schedule_acquisition.TfNSWClient",
        side_effect=make_client,
    ):
        assert not await hass.config_entries.async_setup(entry.entry_id)

    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert recorder.count("schedule") == 2
    assert recorder.count("trip_updates") == 0

    online = True
    entry.async_cancel_retry_setup()
    with patch(
        "custom_components.transportnsw_timetables.schedule_acquisition.TfNSWClient",
        side_effect=make_client,
    ):
        await entry.async_setup_locked(hass)
        await _await_entry_coordinator_tasks(entry)

    assert entry.state is ConfigEntryState.LOADED
    assert recorder.count("schedule") == 4
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_cold_schedule_auth_failure_uses_home_assistant_reauth(
    hass: HomeAssistant,
) -> None:
    """A sibling outage does not hide the required schedule auth failure."""
    recorder = ScriptedFeedRecorder()

    def make_client(session, api_key: str, feed, **kwargs) -> ScriptedFeedClient:
        schedule_error = (
            TfNSWApiError("rejected", status=401)
            if feed.feed_id == "buses"
            else OSError("offline")
        )
        return ScriptedFeedClient(
            feed.feed_id,
            {
                "schedule": ScriptedResponse(schedule_error),
                "trip_updates": ScriptedResponse(empty_realtime_feed()),
                "vehicle_positions": ScriptedResponse(empty_realtime_feed()),
                "departure_board": ScriptedResponse(b'{"stopEvents": []}'),
            },
            recorder,
        )

    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="auth-failure-test",
        version=2,
        data={CONF_API_KEY: "test-key"},
        subentries_data=[
            _journey_subentry(subentry_id="bus", feed_id="buses"),
            _journey_subentry(subentry_id="metro", feed_id="metro"),
        ],
    )
    entry.add_to_hass(hass)

    with patch(
        "custom_components.transportnsw_timetables.schedule_acquisition.TfNSWClient",
        side_effect=make_client,
    ):
        assert not await hass.config_entries.async_setup(entry.entry_id)

    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert "rejected the credentials" in (entry.reason or "")
    assert recorder.count("schedule") == 2
    assert recorder.count("trip_updates") == 0
    reauth_flows = hass.config_entries.flow.async_progress_by_handler(
        DOMAIN, match_context={"source": SOURCE_REAUTH}
    )
    assert len(reauth_flows) == 1
    hass.config_entries.flow.async_abort(reauth_flows[0]["flow_id"])


async def test_auth_failed_feed_starts_reauth_while_healthy_feed_loads(
    hass: HomeAssistant, caplog
) -> None:
    """One rejected feed triggers reauth without blocking its healthy sibling."""
    recorder = ScriptedFeedRecorder()

    def make_client(session, api_key: str, feed, **kwargs) -> ScriptedFeedClient:
        if feed.feed_id == "buses" and api_key == "product-key":
            schedule_response: bytes | Exception = TfNSWApiError(
                "product access denied", status=403
            )
        elif feed.feed_id == "buses" and api_key != "new-key":
            schedule_response: bytes | Exception = TfNSWApiError("rejected", status=401)
        else:
            schedule_response = schedule_bundle()
        return ScriptedFeedClient(
            feed.feed_id,
            {
                "schedule": ScriptedResponse(schedule_response),
                "trip_updates": ScriptedResponse(empty_realtime_feed()),
                "vehicle_positions": ScriptedResponse(empty_realtime_feed()),
                "departure_board": ScriptedResponse(b'{"stopEvents": []}'),
            },
            recorder,
        )

    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="reauth-sibling-test",
        version=2,
        data={CONF_API_KEY: "old-key"},
        subentries_data=[
            _journey_subentry(subentry_id="bus", feed_id="buses"),
            _journey_subentry(subentry_id="metro", feed_id="metro"),
        ],
    )
    entry.add_to_hass(hass)

    with patch(
        "custom_components.transportnsw_timetables.schedule_acquisition.TfNSWClient",
        side_effect=make_client,
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await _await_entry_coordinator_tasks(entry)
        await hass.async_block_till_done()

        assert entry.state is ConfigEntryState.LOADED
        assert entry.runtime_data.coordinators["buses"].schedule is None
        metro = entry.runtime_data.coordinators["metro"]
        assert metro.data and metro.data["metro"]

        reauth_flows = hass.config_entries.flow.async_progress_by_handler(
            DOMAIN, match_context={"source": SOURCE_REAUTH}
        )
        assert len(reauth_flows) == 1
        reauth = reauth_flows[0]
        assert reauth["step_id"] == "reauth_confirm"
        assert reauth["context"]["source"] == SOURCE_REAUTH

        invalid_result = await hass.config_entries.flow.async_configure(
            reauth["flow_id"], user_input={CONF_API_KEY: "bad-key"}
        )
        assert invalid_result["type"] == "form"
        assert invalid_result["errors"]["base"] == "invalid_auth"
        assert entry.data[CONF_API_KEY] == "old-key"

        product_result = await hass.config_entries.flow.async_configure(
            reauth["flow_id"], user_input={CONF_API_KEY: "product-key"}
        )
        assert product_result["type"] == "form"
        assert product_result["errors"]["base"] == "product_access"
        assert entry.data[CONF_API_KEY] == "old-key"

        valid_result = await hass.config_entries.flow.async_configure(
            reauth["flow_id"], user_input={CONF_API_KEY: "new-key"}
        )
        assert valid_result["type"] == "abort"
        assert valid_result["reason"] == "reauth_successful"
        await hass.async_block_till_done()
        await _await_entry_coordinator_tasks(entry)

    assert entry.data[CONF_API_KEY] == "new-key"
    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data.coordinators["buses"].schedule is not None
    assert recorder.count("schedule", feed_id="buses") >= 2
    assert all(
        key not in caplog.text
        for key in ("old-key", "bad-key", "product-key", "new-key")
    )
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_cached_schedule_auth_failure_starts_reauth_and_keeps_departures(
    hass: HomeAssistant, freezer
) -> None:
    """A schedule 403 keeps cached departures and opens the account reauth flow."""
    freezer.move_to(now_sydney())
    recorder = ScriptedFeedRecorder()

    def make_client(session, api_key: str, feed, **kwargs) -> ScriptedFeedClient:
        return ScriptedFeedClient(
            feed.feed_id,
            {
                "schedule": ScriptedResponse(schedule_bundle()),
                "trip_updates": ScriptedResponse(empty_realtime_feed()),
                "vehicle_positions": ScriptedResponse(empty_realtime_feed()),
                "departure_board": ScriptedResponse(b'{"stopEvents": []}'),
            },
            recorder,
        )

    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="cached-reauth-test",
        version=2,
        data={CONF_API_KEY: "existing-key"},
        subentries_data=[_journey_subentry(feed_id="buses")],
    )
    entry.add_to_hass(hass)

    with patch(
        "custom_components.transportnsw_timetables.schedule_acquisition.TfNSWClient",
        side_effect=make_client,
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await _await_entry_coordinator_tasks(entry)
        coordinator = entry.runtime_data.coordinators["buses"]
        assert coordinator.data and coordinator.data["test-journey"]

        coordinator.client.responses["schedule"] = ScriptedResponse(
            TfNSWApiError("denied", status=403)
        )
        coordinator._schedule_loaded_at = now_sydney() - timedelta(days=2)
        await coordinator.async_refresh()
        await hass.async_block_till_done()

        assert coordinator.last_update_success is True
        assert coordinator.data and coordinator.data["test-journey"]
        assert recorder.count("schedule", feed_id="buses") == 2
        reauth_flows = hass.config_entries.flow.async_progress_by_handler(
            DOMAIN, match_context={"source": SOURCE_REAUTH}
        )
        assert len(reauth_flows) == 1
        assert reauth_flows[0]["step_id"] == "reauth_confirm"
        hass.config_entries.flow.async_abort(reauth_flows[0]["flow_id"])

    assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize(
    ("held_endpoint", "feed_id"),
    [
        ("trip_updates", "buses"),
        ("vehicle_positions", "buses"),
        ("departure_board", "sydneytrains"),
    ],
)
async def test_scheduled_departures_publish_while_optional_endpoint_is_held(
    hass: HomeAssistant, freezer, held_endpoint: str, feed_id: str
) -> None:
    """A held optional endpoint cannot hold back a valid timetable."""
    freezer.move_to(now_sydney())
    recorder = ScriptedFeedRecorder()
    release_endpoint = asyncio.Event()

    def make_client(session, api_key: str, feed, **kwargs) -> ScriptedFeedClient:
        return ScriptedFeedClient(
            feed.feed_id,
            {
                "schedule": ScriptedResponse(schedule_bundle()),
                "trip_updates": ScriptedResponse(
                    empty_realtime_feed(),
                    release_endpoint if held_endpoint == "trip_updates" else None,
                ),
                "vehicle_positions": ScriptedResponse(
                    empty_realtime_feed(),
                    release_endpoint if held_endpoint == "vehicle_positions" else None,
                ),
                "departure_board": ScriptedResponse(
                    b'{"stopEvents": []}',
                    release_endpoint if held_endpoint == "departure_board" else None,
                ),
            },
            recorder,
        )

    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=f"held-{held_endpoint}-test",
        version=2,
        data={CONF_API_KEY: "test-key"},
        subentries_data=[_journey_subentry(feed_id=feed_id)],
    )
    entry.add_to_hass(hass)

    with patch(
        "custom_components.transportnsw_timetables.schedule_acquisition.TfNSWClient",
        side_effect=make_client,
    ):
        try:
            assert await asyncio.wait_for(
                hass.config_entries.async_setup(entry.entry_id), timeout=5
            )
            await asyncio.wait_for(recorder.wait_for_count(held_endpoint, 1), timeout=5)
            coordinator = entry.runtime_data.coordinators[feed_id]

            assert coordinator.data is not None
            assert coordinator.data["test-journey"]
            assert coordinator.data["test-journey"][0].realtime is False
            if held_endpoint == "trip_updates":
                assert recorder.count("vehicle_positions") == 0
            assert coordinator._optional_refresh_task is not None
            assert not coordinator._optional_refresh_task.done()
        finally:
            release_endpoint.set()

        await _await_entry_coordinator_tasks(entry)

    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_reload_cancels_inflight_optional_refresh(
    hass: HomeAssistant,
) -> None:
    """Reload awaits cancellation so a prior feed cannot publish stale data."""
    recorder = ScriptedFeedRecorder()
    release_old_updates = asyncio.Event()
    clients_created = 0

    def make_client(session, api_key: str, feed, **kwargs) -> ScriptedFeedClient:
        nonlocal clients_created
        clients_created += 1
        updates_gate = release_old_updates if clients_created == 1 else None
        updates_payload = (
            _delayed_t9_update() if clients_created == 1 else empty_realtime_feed()
        )
        return ScriptedFeedClient(
            feed.feed_id,
            {
                "schedule": ScriptedResponse(schedule_bundle()),
                "trip_updates": ScriptedResponse(updates_payload, updates_gate),
                "vehicle_positions": ScriptedResponse(empty_realtime_feed()),
                "departure_board": ScriptedResponse(b'{"stopEvents": []}'),
            },
            recorder,
        )

    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="reload-during-realtime-test",
        version=2,
        data={CONF_API_KEY: "test-key"},
        subentries_data=[_journey_subentry(feed_id="buses")],
    )
    entry.add_to_hass(hass)

    with patch(
        "custom_components.transportnsw_timetables.schedule_acquisition.TfNSWClient",
        side_effect=make_client,
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await asyncio.wait_for(recorder.wait_for_count("trip_updates", 1), timeout=5)
        old_coordinator = entry.runtime_data.coordinators["buses"]
        old_task = old_coordinator._optional_refresh_task
        assert old_task is not None and not old_task.done()

        try:
            assert await asyncio.wait_for(
                hass.config_entries.async_reload(entry.entry_id), timeout=5
            )
            assert old_task.cancelled()
            new_coordinator = entry.runtime_data.coordinators["buses"]
            await _await_coordinator_tasks(new_coordinator)
            assert new_coordinator._realtime == {}
        finally:
            release_old_updates.set()

    assert old_task.cancelled()
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_unload_cancels_inflight_optional_refresh(hass: HomeAssistant) -> None:
    """Unloading an entry cancels and awaits its outstanding feed task."""
    recorder = ScriptedFeedRecorder()
    release_updates = asyncio.Event()

    def make_client(session, api_key: str, feed, **kwargs) -> ScriptedFeedClient:
        return ScriptedFeedClient(
            feed.feed_id,
            {
                "schedule": ScriptedResponse(schedule_bundle()),
                "trip_updates": ScriptedResponse(
                    empty_realtime_feed(), release_updates
                ),
                "vehicle_positions": ScriptedResponse(empty_realtime_feed()),
                "departure_board": ScriptedResponse(b'{"stopEvents": []}'),
            },
            recorder,
        )

    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="unload-during-realtime-test",
        version=2,
        data={CONF_API_KEY: "test-key"},
        subentries_data=[_journey_subentry(feed_id="buses")],
    )
    entry.add_to_hass(hass)

    with patch(
        "custom_components.transportnsw_timetables.schedule_acquisition.TfNSWClient",
        side_effect=make_client,
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await asyncio.wait_for(recorder.wait_for_count("trip_updates", 1), timeout=5)
        coordinator = entry.runtime_data.coordinators["buses"]
        task = coordinator._optional_refresh_task
        assert task is not None and not task.done()

        assert await asyncio.wait_for(
            hass.config_entries.async_unload(entry.entry_id), timeout=5
        )

    assert task.cancelled()
    assert recorder.count("vehicle_positions") == 0


async def test_cold_start_schedule_failure_obeys_retry_interval(
    hass: HomeAssistant,
) -> None:
    """A missing cache does not cause a static download every poll interval."""
    recorder = ScriptedFeedRecorder()
    client = ScriptedFeedClient(
        "sydneytrains",
        {
            "schedule": ScriptedResponse(OSError("offline")),
            "trip_updates": ScriptedResponse(empty_realtime_feed()),
            "vehicle_positions": ScriptedResponse(empty_realtime_feed()),
            "departure_board": ScriptedResponse(b'{"stopEvents": []}'),
        },
        recorder,
    )
    coordinator = TransportNSWCoordinator(
        hass,
        client,
        {"journey": Journey("journey", "EPP", "PAR")},
        "retry-test",
        "sydneytrains",
    )

    with patch("homeassistant.util.dt.now", return_value=now_sydney()):
        await coordinator.async_refresh()
        await coordinator.async_refresh()

    assert coordinator.data is None
    assert recorder.count("schedule", feed_id="sydneytrains") == 1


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
    await _await_coordinator_tasks(coordinator)

    assert set(coordinator.data) == {"journey-one", "journey-two"}
    client.async_get_schedule.assert_awaited_once()
    client.async_get_trip_updates.assert_awaited_once()
    client.async_get_vehicle_positions.assert_awaited_once()


async def test_slow_optional_refresh_survives_a_scheduled_poll(
    hass: HomeAssistant, freezer
) -> None:
    """A normal poll does not invalidate a still-running live-data request."""
    freezer.move_to(now_sydney())
    updates_started = asyncio.Event()
    release_updates = asyncio.Event()

    async def blocked_updates() -> bytes:
        updates_started.set()
        await release_updates.wait()
        return _delayed_t9_update()

    client = type("Client", (), {})()
    client.async_get_schedule = AsyncMock(return_value=schedule_bundle())
    client.async_get_trip_updates = AsyncMock(side_effect=blocked_updates)
    client.async_get_vehicle_positions = AsyncMock(return_value=empty_realtime_feed())
    coordinator = TransportNSWCoordinator(
        hass,
        client,
        {"journey": Journey("journey", "EPP", "PAR")},
        "slow-optional-poll-test",
        "sydneytrains",
    )

    await coordinator.async_refresh()
    first = coordinator.data
    old_task = coordinator._optional_refresh_task
    assert old_task is not None
    await asyncio.wait_for(updates_started.wait(), timeout=5)

    await coordinator.async_refresh()
    second = coordinator.data
    try:
        assert first == second
        assert coordinator._optional_refresh_task is old_task
        client.async_get_schedule.assert_awaited_once()
        release_updates.set()
        await asyncio.wait_for(old_task, timeout=5)
    finally:
        await coordinator.async_shutdown()

    assert coordinator._realtime
    assert coordinator.data is not None
    assert any(item.realtime for item in coordinator.data["journey"])
    client.async_get_vehicle_positions.assert_awaited_once()


async def test_schedule_replacement_invalidates_inflight_optional_result(
    hass: HomeAssistant, freezer
) -> None:
    """A newer timetable revision rejects live data from the old schedule."""
    freezer.move_to(now_sydney())
    updates_started = asyncio.Event()
    release_updates = asyncio.Event()

    async def blocked_updates() -> bytes:
        updates_started.set()
        await release_updates.wait()
        return _delayed_t9_update()

    client = type("Client", (), {})()
    client.async_get_schedule = AsyncMock(return_value=schedule_bundle())
    client.async_get_trip_updates = AsyncMock(side_effect=blocked_updates)
    client.async_get_vehicle_positions = AsyncMock(return_value=empty_realtime_feed())
    coordinator = TransportNSWCoordinator(
        hass,
        client,
        {"journey": Journey("journey", "EPP", "PAR")},
        "schedule-generation-test",
        "sydneytrains",
    )

    await coordinator.async_refresh()
    old_task = coordinator._optional_refresh_task
    assert old_task is not None
    await asyncio.wait_for(updates_started.wait(), timeout=5)

    coordinator._schedule_loaded_at = now_sydney() - timedelta(days=2)
    await coordinator.async_refresh()
    try:
        assert client.async_get_schedule.await_count == 2
        release_updates.set()
        await asyncio.wait_for(old_task, timeout=5)
    finally:
        await coordinator.async_shutdown()

    assert coordinator._realtime == {}
    assert coordinator.data is not None
    assert all(not item.realtime for item in coordinator.data["journey"])
    client.async_get_vehicle_positions.assert_not_awaited()


async def test_trip_update_access_failure_keeps_scheduled_departures(
    hass: HomeAssistant, freezer
) -> None:
    """Optional realtime permission failures leave a usable schedule online."""
    freezer.move_to(now_sydney())
    client = type("Client", (), {})()
    client.async_get_schedule = AsyncMock(return_value=schedule_bundle())
    client.async_get_trip_updates = AsyncMock(
        side_effect=TfNSWApiError("rejected", status=403)
    )
    client.async_get_vehicle_positions = AsyncMock(return_value=empty_realtime_feed())
    coordinator = TransportNSWCoordinator(
        hass,
        client,
        {"journey": Journey("journey", "EPP", "PAR")},
        "trip-update-permission-test",
        "buses",
    )

    await coordinator.async_refresh()
    await _await_coordinator_tasks(coordinator)

    assert coordinator.last_update_success is True
    assert coordinator.data is not None
    assert coordinator.data["journey"]
    assert all(not item.realtime for item in coordinator.data["journey"])
    client.async_get_trip_updates.assert_awaited_once()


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
    await _await_coordinator_tasks(coordinator)
    await coordinator.async_refresh()
    await _await_coordinator_tasks(coordinator)

    assert coordinator.data is not None
    t9 = next(item for item in coordinator.data["journey-one"] if item.line == "T9")
    assert t9.platform == "2"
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
    await _await_coordinator_tasks(coordinator)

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
    await _await_coordinator_tasks(coordinator)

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

    with patch("homeassistant.util.dt.now", return_value=now_sydney()):
        await coordinator.async_refresh()
        await _await_coordinator_tasks(coordinator)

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
        ) as get_schedule,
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
        assert get_schedule.await_count == 1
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
