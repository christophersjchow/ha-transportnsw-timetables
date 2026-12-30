"""Opt-in offline Home Assistant startup and cache profile."""

from __future__ import annotations

import asyncio
import json
import os
import time
from datetime import timedelta
from types import MappingProxyType

import pytest
from homeassistant.config_entries import ConfigSubentry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from pytest_homeassistant.common import MockConfigEntry
from unittest.mock import patch

from custom_components.transportnsw_timetables.const import (
    CONF_API_KEY,
    CONF_DESTINATION_STOP_ID,
    CONF_DESTINATION_STOP_IDS,
    CONF_FEED_ID,
    CONF_ORIGIN_STOP_ID,
    DOMAIN,
    SCHEDULE_REFRESH_INTERVAL,
    SUBENTRY_TYPE_JOURNEY,
)
from custom_components.transportnsw_timetables.gtfs import GtfsSchedule, Journey
from tests.helpers import (
    ScriptedFeedClient,
    ScriptedFeedRecorder,
    ScriptedResponse,
    empty_realtime_feed,
    now_sydney,
    schedule_bundle,
    vehicle_positions_feed,
)

pytestmark = [
    pytest.mark.skipif(
        os.getenv("HA_TIMETABLE_PROFILE") != "1",
        reason="run through python -m tests.profile_offline",
    )
]


def _journey(
    subentry_id: str,
    feed_id: str,
    origin: str,
    destination: str,
    destination_ids: list[str] | None = None,
) -> dict[str, object]:
    """Build a synthetic configured journey for startup profiling."""
    data: dict[str, object] = {
        CONF_FEED_ID: feed_id,
        CONF_ORIGIN_STOP_ID: origin,
        CONF_DESTINATION_STOP_ID: destination,
        "journey_name": subentry_id,
    }
    if destination_ids is not None:
        data[CONF_DESTINATION_STOP_IDS] = destination_ids
    return {
        "subentry_id": subentry_id,
        "subentry_type": SUBENTRY_TYPE_JOURNEY,
        "title": subentry_id,
        "unique_id": f"{feed_id}:{origin}:{destination}",
        "data": data,
    }


def _board_payload() -> bytes:
    """Return synthetic train and metro board events for platform enrichment."""
    return json.dumps(
        {
            "stopEvents": [
                {
                    "departureTimePlanned": "2026-12-28T09:10:00+11:00",
                    "transportation": {
                        "number": "T9",
                        "destination": {"name": "City"},
                    },
                    "location": {
                        "disassembledName": "Epping Station, Platform 2",
                        "properties": {"platform": "2"},
                    },
                },
                {
                    "departureTimePlanned": "2026-12-28T09:20:00+11:00",
                    "transportation": {
                        "number": "M1",
                        "destination": {"name": "City"},
                    },
                    "location": {
                        "disassembledName": "Epping Station, Platform 1",
                        "properties": {"platform": "1"},
                    },
                },
            ]
        }
    ).encode()


def _states(hass: HomeAssistant) -> list[object]:
    """Return this integration's current sensors."""
    return [
        state
        for state in hass.states.async_all("sensor")
        if state.attributes.get("departures_version") == 2
    ]


def _has_usable_departures(hass: HomeAssistant) -> bool:
    """Return whether a sensor has published at least one departure."""
    return any(state.attributes.get("departures") for state in _states(hass))


def _has_platform_enrichment(hass: HomeAssistant) -> bool:
    """Return whether the station board replaced T9's scheduled platform."""
    return any(
        departure.get("line") == "T9" and departure.get("platform") == "2"
        for state in _states(hass)
        for departure in state.attributes.get("departures", [])
    )


async def _await_entry_tasks(entry: MockConfigEntry) -> None:
    """Include scheduled and live publication in the opt-in timing sample."""
    for coordinator in entry.runtime_data.coordinators.values():
        if task := coordinator._initial_refresh_task:
            await asyncio.wait_for(task, timeout=10)
        if task := coordinator._optional_refresh_task:
            await asyncio.wait_for(task, timeout=10)


def _counts(recorder: ScriptedFeedRecorder) -> dict[str, int]:
    """Return request counts split by feed and endpoint."""
    feeds = ("sydneytrains", "metro", "buses")
    endpoints = ("schedule", "trip_updates", "vehicle_positions", "departure_board")
    return {
        f"{feed_id}:{endpoint}": recorder.count(endpoint, feed_id=feed_id)
        for feed_id in feeds
        for endpoint in endpoints
    }


def _assert_request_delta(
    recorder: ScriptedFeedRecorder,
    before: dict[str, int],
    expected: dict[str, int],
) -> None:
    """Assert the exact scripted provider calls made by one profile scenario."""
    current = _counts(recorder)
    actual = {
        key: current[key] - before[key]
        for key in current
        if current[key] != before[key]
    }
    assert actual == expected


async def _measure_setup(
    hass: HomeAssistant, entry: MockConfigEntry
) -> dict[str, float]:
    """Measure setup time, first usable sensor, enrichment and loop delay."""
    loop = asyncio.get_running_loop()
    started = time.perf_counter()
    first_usable: float | None = None
    enriched: float | None = None
    max_loop_delay = 0.0
    monitor_done = asyncio.Event()

    async def monitor() -> None:
        nonlocal first_usable, enriched, max_loop_delay
        previous = loop.time()
        while not monitor_done.is_set():
            await asyncio.sleep(0.001)
            current = loop.time()
            max_loop_delay = max(max_loop_delay, current - previous - 0.001)
            previous = current
            elapsed = time.perf_counter() - started
            if first_usable is None and _has_usable_departures(hass):
                first_usable = elapsed
            if enriched is None and _has_platform_enrichment(hass):
                enriched = elapsed

    monitor_task = asyncio.create_task(monitor())
    try:
        assert await asyncio.wait_for(
            hass.config_entries.async_setup(entry.entry_id), timeout=10
        )
        await _await_entry_tasks(entry)
    finally:
        monitor_done.set()
        await monitor_task
    await hass.async_block_till_done()

    total = time.perf_counter() - started
    if first_usable is None and _has_usable_departures(hass):
        first_usable = total
    if enriched is None and _has_platform_enrichment(hass):
        enriched = total
    return {
        "duration_ms": total * 1000,
        "time_to_first_usable_state_ms": (first_usable or total) * 1000,
        "time_to_enriched_state_ms": (enriched or total) * 1000,
        "event_loop_max_delay_ms": max_loop_delay * 1000,
    }


async def _measure_reload(
    hass: HomeAssistant, entry: MockConfigEntry
) -> dict[str, float]:
    """Measure sensor availability while Home Assistant reloads the entry."""
    loop = asyncio.get_running_loop()
    started = time.perf_counter()
    first_usable: float | None = None
    enriched: float | None = None
    max_loop_delay = 0.0
    saw_unloaded = False
    monitor_done = asyncio.Event()

    async def monitor() -> None:
        nonlocal first_usable, enriched, max_loop_delay, saw_unloaded
        previous = loop.time()
        while not monitor_done.is_set():
            await asyncio.sleep(0.001)
            current = loop.time()
            max_loop_delay = max(max_loop_delay, current - previous - 0.001)
            previous = current
            states = _states(hass)
            if not states:
                saw_unloaded = True
            elif saw_unloaded:
                elapsed = time.perf_counter() - started
                if first_usable is None and _has_usable_departures(hass):
                    first_usable = elapsed
                if enriched is None and _has_platform_enrichment(hass):
                    enriched = elapsed

    monitor_task = asyncio.create_task(monitor())
    try:
        assert await asyncio.wait_for(
            hass.config_entries.async_reload(entry.entry_id), timeout=10
        )
        await _await_entry_tasks(entry)
    finally:
        monitor_done.set()
        await monitor_task
    await hass.async_block_till_done()

    total = time.perf_counter() - started
    if first_usable is None and _has_usable_departures(hass):
        first_usable = total
    if enriched is None and _has_platform_enrichment(hass):
        enriched = total
    return {
        "duration_ms": total * 1000,
        "time_to_first_usable_state_ms": (first_usable or total) * 1000,
        "time_to_enriched_state_ms": (enriched or total) * 1000,
        "event_loop_max_delay_ms": max_loop_delay * 1000,
    }


async def _measure_steady_refresh(entry: MockConfigEntry) -> dict[str, float]:
    """Measure a coordinator refresh while all schedule caches are fresh."""
    started = time.perf_counter()
    await asyncio.gather(
        *(
            coordinator.async_refresh()
            for coordinator in entry.runtime_data.coordinators.values()
        )
    )
    await _await_entry_tasks(entry)
    return {"duration_ms": (time.perf_counter() - started) * 1000}


async def _measure_add_journey(
    hass: HomeAssistant, entry: MockConfigEntry
) -> dict[str, float]:
    """Measure adding one bus journey through Home Assistant's subentry API."""
    data = _journey(
        "bus-additional",
        "buses",
        "211847",
        "PAR_A2",
        ["PAR", "PAR_A1", "PAR_A2"],
    )["data"]
    assert isinstance(data, dict)
    subentry = ConfigSubentry(
        data=MappingProxyType(data),
        subentry_id="bus-additional",
        subentry_type=SUBENTRY_TYPE_JOURNEY,
        title="bus-additional",
        unique_id="buses:211847:PAR_A2",
    )
    started = time.perf_counter()
    assert hass.config_entries.async_add_subentry(entry, subentry)
    await asyncio.wait_for(hass.async_block_till_done(), timeout=10)
    await _await_entry_tasks(entry)
    return {"duration_ms": (time.perf_counter() - started) * 1000}


async def test_profile_cold_fresh_stale_and_reload(
    hass: HomeAssistant, monkeypatch
) -> None:
    """Print offline request and startup metrics across cache lifecycles."""
    monkeypatch.setattr("homeassistant.util.dt.now", lambda: now_sydney())
    recorder = ScriptedFeedRecorder()
    bundle = schedule_bundle(
        include_route_625=True,
        separate_bus_stands=True,
        separate_bus_origin=True,
    )
    scheduled_t9 = GtfsSchedule.from_zip(bundle, {"EPP", "PAR"}).journeys(
        now_sydney(), {}, {"profile": Journey("profile", "EPP", "PAR")}
    )["profile"]
    assert (
        next(item for item in scheduled_t9 if item["line"] == "T9")["platform"] == "1"
    )

    def make_client(session, api_key: str, feed, **kwargs) -> ScriptedFeedClient:
        return ScriptedFeedClient(
            feed.feed_id,
            {
                "schedule": ScriptedResponse(bundle),
                "trip_updates": ScriptedResponse(empty_realtime_feed()),
                "vehicle_positions": ScriptedResponse(
                    vehicle_positions_feed(start_date="")
                ),
                "departure_board": ScriptedResponse(_board_payload()),
            },
            recorder,
        )

    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="profile-account",
        version=2,
        data={CONF_API_KEY: "offline-profile-key"},
        subentries_data=[
            _journey("train", "sydneytrains", "EPP", "PAR"),
            _journey("metro", "metro", "EPP", "PAR"),
            _journey(
                "bus-primary",
                "buses",
                "211847",
                "PAR",
                ["PAR", "PAR_A1", "PAR_A2"],
            ),
            _journey(
                "bus-secondary",
                "buses",
                "211847",
                "PAR_A1",
                ["PAR", "PAR_A1", "PAR_A2"],
            ),
        ],
    )
    entry.add_to_hass(hass)

    def report(name: str, metrics: dict[str, float], before: dict[str, int]) -> None:
        current = _counts(recorder)
        print(
            json.dumps(
                {
                    "scenario": name,
                    **metrics,
                    "requests": {
                        key: current[key] - before[key]
                        for key in current
                        if current[key] != before[key]
                    },
                },
                sort_keys=True,
            )
        )

    with patch(
        "custom_components.transportnsw_timetables.schedule_acquisition.TfNSWClient",
        side_effect=make_client,
    ):
        before = _counts(recorder)
        cold = await _measure_setup(hass, entry)
        report("cold", cold, before)
        assert recorder.count("schedule") == 3
        assert recorder.count("trip_updates") == 3
        assert recorder.count("vehicle_positions") == 3
        assert recorder.count("departure_board") == 2

        assert await hass.config_entries.async_unload(entry.entry_id)
        before = _counts(recorder)
        fresh = await _measure_setup(hass, entry)
        report("fresh-cache", fresh, before)
        assert recorder.count("schedule") == 3

        before = _counts(recorder)
        steady = await _measure_steady_refresh(entry)
        report("steady-state", steady, before)
        assert recorder.count("schedule") == 3
        _assert_request_delta(
            recorder,
            before,
            {
                f"{feed_id}:{endpoint}": 1
                for feed_id in ("sydneytrains", "metro", "buses")
                for endpoint in ("trip_updates", "vehicle_positions")
            },
        )

        before = _counts(recorder)
        add_journey = await _measure_add_journey(hass, entry)
        report("add-journey", add_journey, before)
        assert recorder.count("schedule") == 3
        assert len(entry.subentries) == 5
        _assert_request_delta(
            recorder,
            before,
            {
                **{
                    f"{feed_id}:{endpoint}": 1
                    for feed_id in ("sydneytrains", "metro", "buses")
                    for endpoint in ("trip_updates", "vehicle_positions")
                },
                "sydneytrains:departure_board": 1,
                "metro:departure_board": 1,
            },
        )

        assert await hass.config_entries.async_unload(entry.entry_id)
        for feed_id in ("sydneytrains", "metro", "buses"):
            store = Store(hass, 1, f"{DOMAIN}_{entry.entry_id}_{feed_id}_schedule")
            cache = await store.async_load()
            assert cache is not None
            cache["loaded_at"] = (now_sydney() - timedelta(days=2)).isoformat()
            await store.async_save(cache)
        before = _counts(recorder)
        stale_cache = await _measure_setup(hass, entry)
        report("stale-cache", stale_cache, before)
        assert recorder.count("schedule") == 6
        _assert_request_delta(
            recorder,
            before,
            {
                **{
                    f"{feed_id}:{endpoint}": 1
                    for feed_id in ("sydneytrains", "metro", "buses")
                    for endpoint in ("schedule", "trip_updates", "vehicle_positions")
                },
                "sydneytrains:departure_board": 1,
                "metro:departure_board": 1,
            },
        )

        before = _counts(recorder)
        for coordinator in entry.runtime_data.coordinators.values():
            coordinator._schedule_loaded_at = (
                now_sydney() - SCHEDULE_REFRESH_INTERVAL - timedelta(seconds=1)
            )
        daily_refresh = await _measure_steady_refresh(entry)
        report("daily-refresh", daily_refresh, before)
        assert recorder.count("schedule") == 9
        _assert_request_delta(
            recorder,
            before,
            {
                f"{feed_id}:{endpoint}": 1
                for feed_id in ("sydneytrains", "metro", "buses")
                for endpoint in ("schedule", "trip_updates", "vehicle_positions")
            },
        )

        before = _counts(recorder)
        reload_metrics = await _measure_reload(hass, entry)
        report("reload", reload_metrics, before)
        assert recorder.count("schedule") == 9
        _assert_request_delta(
            recorder,
            before,
            {
                **{
                    f"{feed_id}:{endpoint}": 1
                    for feed_id in ("sydneytrains", "metro", "buses")
                    for endpoint in ("trip_updates", "vehicle_positions")
                },
                "sydneytrains:departure_board": 1,
                "metro:departure_board": 1,
            },
        )

    assert len(_states(hass)) == 5
    assert _has_usable_departures(hass)
    assert _has_platform_enrichment(hass)
    assert await hass.config_entries.async_unload(entry.entry_id)
