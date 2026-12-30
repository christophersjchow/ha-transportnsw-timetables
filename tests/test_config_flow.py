"""Focused Home Assistant configuration-flow tests."""

from __future__ import annotations

from unittest.mock import patch

from homeassistant.core import HomeAssistant

from custom_components.transportnsw_timetables import config_flow
from custom_components.transportnsw_timetables.config_flow import (
    TransportNSWConfigFlow,
    _JourneyDraft,
    _RouteCheckResult,
)
from custom_components.transportnsw_timetables.const import (
    CONF_API_KEY,
    CONF_DESTINATION_STOP_ID,
    CONF_FEED_ID,
    CONF_ORIGIN_STOP_ID,
    DOMAIN,
)
from custom_components.transportnsw_timetables.api import TfNSWApiError
from custom_components.transportnsw_timetables.gtfs import (
    DestinationStopGroup,
    GtfsSchedule,
    build_stop_search_index,
    group_destination_stops,
)
from tests.helpers import schedule_bundle


async def test_flow_compiles_search_once_and_checks_routes_in_executor(
    hass: HomeAssistant,
) -> None:
    """Search reuses its archive index and direct validation leaves the loop."""
    executor_targets: list[object] = []
    add_executor_job = hass.async_add_executor_job

    def record_executor_job(target, *args):
        executor_targets.append(target)
        return add_executor_job(target, *args)

    with (
        patch(
            "custom_components.transportnsw_timetables.api.TfNSWClient.async_get_schedule",
            return_value=schedule_bundle(),
        ) as get_schedule,
        patch(
            "custom_components.transportnsw_timetables.config_flow.build_stop_search_index",
            wraps=build_stop_search_index,
        ) as compile_index,
        patch(
            "custom_components.transportnsw_timetables.gtfs.group_destination_stops",
            wraps=group_destination_stops,
        ) as group_stops,
        patch.object(
            config_flow,
            "_check_direct_service",
            wraps=config_flow._check_direct_service,
        ) as check_route,
        patch.object(GtfsSchedule, "from_zip", wraps=GtfsSchedule.from_zip) as parse,
        patch.object(hass, "async_add_executor_job", side_effect=record_executor_job),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "user"}
        )
        flow_id = result["flow_id"]
        result = await hass.config_entries.flow.async_configure(
            flow_id,
            {CONF_API_KEY: "test-key", CONF_FEED_ID: "sydneytrains"},
        )
        assert result["step_id"] == "origin_search"
        assert get_schedule.await_count == 1
        assert compile_index.call_count == 1
        assert group_stops.call_count == 1

        result = await hass.config_entries.flow.async_configure(
            flow_id, {"stop_query": "Epping"}
        )
        result = await hass.config_entries.flow.async_configure(
            flow_id, {CONF_ORIGIN_STOP_ID: "EPP"}
        )
        result = await hass.config_entries.flow.async_configure(
            flow_id, {"next_step_id": "destination_search"}
        )
        result = await hass.config_entries.flow.async_configure(
            flow_id, {"stop_query": "Parramatta"}
        )
        assert result["step_id"] == "destination_matches_menu"
        assert group_stops.call_count == 1
        result = await hass.config_entries.flow.async_configure(
            flow_id, {"next_step_id": "destination_select"}
        )
        result = await hass.config_entries.flow.async_configure(
            flow_id, {CONF_DESTINATION_STOP_ID: "PAR"}
        )
        if result["type"] == "progress":
            await hass.async_block_till_done()
            result = await hass.config_entries.flow.async_configure(flow_id)

        assert result["step_id"] == "journey_review"
        assert check_route.call_count == 1
        assert parse.call_count == 1
        assert any(target is check_route for target in executor_targets)

        result = await hass.config_entries.flow.async_configure(
            flow_id, {"next_step_id": "journey_settings"}
        )
        result = await hass.config_entries.flow.async_configure(
            flow_id,
            {CONF_FEED_ID: "sydneytrains", "journey_name": "Epping to Parra"},
        )
        assert result["step_id"] == "journey_review"
        assert check_route.call_count == 1


async def test_failed_feed_change_does_not_replace_journey_draft(
    hass: HomeAssistant,
) -> None:
    """A rejected network choice leaves the selected feed and boarding stop intact."""
    with patch(
        "custom_components.transportnsw_timetables.api.TfNSWClient.async_get_schedule",
        side_effect=[schedule_bundle(), TfNSWApiError("rejected", status=401)],
    ) as get_schedule:
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "user"}
        )
        flow_id = result["flow_id"]
        result = await hass.config_entries.flow.async_configure(
            flow_id,
            {CONF_API_KEY: "test-key", CONF_FEED_ID: "sydneytrains"},
        )
        result = await hass.config_entries.flow.async_configure(
            flow_id, {"stop_query": "Epping"}
        )
        result = await hass.config_entries.flow.async_configure(
            flow_id, {CONF_ORIGIN_STOP_ID: "EPP"}
        )
        result = await hass.config_entries.flow.async_configure(
            flow_id, {"next_step_id": "journey_settings"}
        )
        result = await hass.config_entries.flow.async_configure(
            flow_id,
            {CONF_FEED_ID: "buses", "journey_name": "To Parramatta"},
        )
        assert result["step_id"] == "journey_settings"
        assert result["errors"]["base"] == "invalid_auth"

        result = await hass.config_entries.flow.async_configure(
            flow_id,
            {CONF_FEED_ID: "sydneytrains", "journey_name": "Epping to Parra"},
        )

    assert result["step_id"] == "journey_navigation"
    assert get_schedule.await_count == 2


async def test_route_check_retries_after_transient_failure(
    hass: HomeAssistant,
) -> None:
    """A temporary validation error does not poison the route cache."""
    checked_keys = []

    def fail_once(bundle: bytes, key) -> _RouteCheckResult:
        checked_keys.append(key)
        if len(checked_keys) == 1:
            return _RouteCheckResult(key, error="invalid_feed")
        return _RouteCheckResult(key, has_direct_service=True)

    with (
        patch(
            "custom_components.transportnsw_timetables.api.TfNSWClient.async_get_schedule",
            return_value=schedule_bundle(),
        ),
        patch(
            "custom_components.transportnsw_timetables.config_flow._check_direct_service",
            side_effect=fail_once,
        ) as check_route,
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "user"}
        )
        flow_id = result["flow_id"]
        result = await hass.config_entries.flow.async_configure(
            flow_id, {CONF_API_KEY: "test-key", CONF_FEED_ID: "sydneytrains"}
        )
        result = await hass.config_entries.flow.async_configure(
            flow_id, {"stop_query": "Epping"}
        )
        result = await hass.config_entries.flow.async_configure(
            flow_id, {CONF_ORIGIN_STOP_ID: "EPP"}
        )
        result = await hass.config_entries.flow.async_configure(
            flow_id, {"next_step_id": "destination_search"}
        )
        result = await hass.config_entries.flow.async_configure(
            flow_id, {"stop_query": "Parramatta"}
        )
        result = await hass.config_entries.flow.async_configure(
            flow_id, {"next_step_id": "destination_select"}
        )
        result = await hass.config_entries.flow.async_configure(
            flow_id, {CONF_DESTINATION_STOP_ID: "PAR"}
        )
        if result["type"] == "progress":
            await hass.async_block_till_done()
            result = await hass.config_entries.flow.async_configure(flow_id)

        assert result["step_id"] == "destination_search_failed"
        assert check_route.call_count == 1

        result = await hass.config_entries.flow.async_configure(
            flow_id, {"next_step_id": "destination_search"}
        )
        result = await hass.config_entries.flow.async_configure(
            flow_id, {"stop_query": "Parramatta"}
        )
        result = await hass.config_entries.flow.async_configure(
            flow_id, {"next_step_id": "destination_select"}
        )
        result = await hass.config_entries.flow.async_configure(
            flow_id, {CONF_DESTINATION_STOP_ID: "PAR"}
        )
        if result["type"] == "progress":
            await hass.async_block_till_done()
            result = await hass.config_entries.flow.async_configure(flow_id)

    assert result["step_id"] == "journey_review"
    assert check_route.call_count == 2
    assert checked_keys[0] == checked_keys[1]


def test_route_validation_is_scoped_to_archive_revision() -> None:
    """A cached match cannot survive a new timetable archive revision."""
    flow = TransportNSWConfigFlow()
    flow._draft = _JourneyDraft(
        feed_id="buses",
        archive_revision="revision-a",
        origin_stop_id="211847",
        destination_group=DestinationStopGroup(
            "PAR", "Parramatta Station", ("PAR", "PAR_A1")
        ),
    )
    key = flow._route_check_key()
    assert key is not None
    flow._draft.route_checks[key] = _RouteCheckResult(key, has_direct_service=True)
    assert flow._route_check_result() is not None

    flow._draft.archive_revision = "revision-b"
    assert flow._route_check_result() is None
