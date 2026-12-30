"""Coordinator cache validation and fallback tests."""

from __future__ import annotations

import base64
import csv
import io
import zipfile
from datetime import timedelta
from unittest.mock import AsyncMock
from unittest.mock import patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from pytest_homeassistant.common import MockConfigEntry

import custom_components.transportnsw_timetables.coordinator as coordinator_module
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
from custom_components.transportnsw_timetables.coordinator import (
    TransportNSWCoordinator,
)
from custom_components.transportnsw_timetables.gtfs import GtfsSchedule, Journey
from tests.helpers import (
    empty_realtime_feed,
    now_sydney,
    schedule_bundle,
    vehicle_positions_feed,
)


class _MemoryStore:
    """Small HA Store substitute for controlled cache failures."""

    def __init__(self) -> None:
        self.key = ""
        self.data: dict[str, str] | None = None
        self.load_error: Exception | None = None
        self.save_error: Exception | None = None

    async def async_load(self) -> dict[str, str] | None:
        if self.load_error:
            raise self.load_error
        return self.data

    async def async_save(self, data: dict[str, str]) -> None:
        if self.save_error:
            raise self.save_error
        self.data = data


def _patch_store(monkeypatch: pytest.MonkeyPatch) -> dict[str, _MemoryStore]:
    stores: dict[str, _MemoryStore] = {}

    def create_store(hass, version: int, key: str) -> _MemoryStore:
        del hass, version
        if key not in stores:
            stores[key] = _MemoryStore()
            stores[key].key = key
        return stores[key]

    monkeypatch.setattr(coordinator_module, "Store", create_store)
    return stores


def _client(*, schedule: bytes | None = None, schedule_error: Exception | None = None):
    client = type("TestClient", (), {})()
    if schedule_error is not None:
        client.async_get_schedule = AsyncMock(side_effect=schedule_error)
    else:
        client.async_get_schedule = AsyncMock(
            return_value=schedule or schedule_bundle()
        )
    client.async_get_trip_updates = AsyncMock(return_value=empty_realtime_feed())
    client.async_get_vehicle_positions = AsyncMock(return_value=empty_realtime_feed())
    return client


def _coordinator(
    hass: HomeAssistant,
    client,
    journeys: dict[str, Journey] | None = None,
) -> TransportNSWCoordinator:
    return TransportNSWCoordinator(
        hass,
        client,
        journeys or {"journey": Journey("journey", "EPP", "PAR")},
        "cache-validation-test",
        "buses",
    )


def _journey_subentry(
    subentry_id: str, origin: str, destination: str
) -> dict[str, object]:
    """Build a small journey subentry for lifecycle tests."""
    return {
        "subentry_id": subentry_id,
        "subentry_type": SUBENTRY_TYPE_JOURNEY,
        "title": subentry_id,
        "unique_id": f"sydneytrains:{origin}:{destination}",
        "data": {
            CONF_FEED_ID: "sydneytrains",
            CONF_ORIGIN_STOP_ID: origin,
            CONF_DESTINATION_STOP_ID: destination,
            CONF_DESTINATION_STOP_IDS: [destination],
            CONF_DESTINATION_NAME: destination,
            "journey_name": "",
        },
    }


def _cache(bundle: bytes, loaded_at: str) -> dict[str, str]:
    return {"bundle": base64.b64encode(bundle).decode("ascii"), "loaded_at": loaded_at}


def _without_stop(bundle: bytes, stop_id: str) -> bytes:
    """Return a valid archive where one previously selected stop is retired."""
    output = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(bundle)) as source:
        with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as target:
            for member in source.infolist():
                content = source.read(member.filename)
                if member.filename.endswith("stops.txt"):
                    reader = csv.DictReader(io.StringIO(content.decode()))
                    rows = [row for row in reader if row["stop_id"] != stop_id]
                    text = io.StringIO(newline="")
                    writer = csv.DictWriter(text, fieldnames=reader.fieldnames)
                    writer.writeheader()
                    writer.writerows(rows)
                    content = text.getvalue().encode()
                target.writestr(member.filename, content)
    return output.getvalue()


def _duplicate_stop_sequence(bundle: bytes) -> bytes:
    """Return a feed where one trip reuses a sequence for a different stop."""
    output = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(bundle)) as source:
        with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as target:
            for member in source.infolist():
                content = source.read(member.filename)
                if member.filename.endswith("stop_times.txt"):
                    reader = csv.DictReader(io.StringIO(content.decode()))
                    rows = list(reader)
                    original = next(
                        row
                        for row in rows
                        if row["trip_id"] == "TRIP_T9" and row["stop_id"] == "EPP1"
                    )
                    duplicate = original.copy()
                    duplicate["stop_id"] = "PAR"
                    duplicate["arrival_time"] = "09:15:00"
                    duplicate["departure_time"] = "09:15:00"
                    rows.append(duplicate)
                    text = io.StringIO(newline="")
                    writer = csv.DictWriter(text, fieldnames=reader.fieldnames)
                    writer.writeheader()
                    writer.writerows(rows)
                    content = text.getvalue().encode()
                target.writestr(member.filename, content)
    return output.getvalue()


def _without_table(bundle: bytes, filename: str) -> bytes:
    """Return an archive with one required table removed."""
    output = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(bundle)) as source:
        with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as target:
            for member in source.infolist():
                if member.filename.endswith(filename):
                    continue
                target.writestr(member.filename, source.read(member.filename))
    return output.getvalue()


def _with_duplicate_t9_sequence(bundle: bytes) -> bytes:
    """Return a bundle with two T9 stops sharing a sequence value."""
    output = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(bundle)) as source:
        with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as target:
            for member in source.infolist():
                content = source.read(member.filename)
                if member.filename.endswith("stop_times.txt"):
                    reader = csv.DictReader(io.StringIO(content.decode()))
                    rows = list(reader)
                    first = next(row for row in rows if row["trip_id"] == "TRIP_T9")
                    origin = next(
                        row
                        for row in rows
                        if row["trip_id"] == "TRIP_T9" and row["stop_id"] == "EPP1"
                    )
                    origin["stop_sequence"] = first["stop_sequence"]
                    text = io.StringIO(newline="")
                    writer = csv.DictWriter(text, fieldnames=reader.fieldnames)
                    writer.writeheader()
                    writer.writerows(rows)
                    content = text.getvalue().encode()
                target.writestr(member.filename, content)
    return output.getvalue()


@pytest.mark.parametrize("loaded_at", ["2026-12-28T09:00:00", "not-a-timestamp"])
async def test_bad_cached_timestamp_is_ignored_then_schedule_downloads(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    freezer,
    loaded_at: str,
) -> None:
    """Naive cache metadata cannot poison refresh arithmetic."""
    freezer.move_to(now_sydney())
    stores = _patch_store(monkeypatch)
    client = _client()
    coordinator = _coordinator(hass, client)
    stores[coordinator._store.key].data = _cache(schedule_bundle(), loaded_at)

    await coordinator._async_load_cached_schedule()
    assert coordinator.schedule is None

    await coordinator._async_update_data()

    assert coordinator.schedule is not None
    client.async_get_schedule.assert_awaited_once()


async def test_future_cache_timestamp_is_treated_as_stale(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, freezer
) -> None:
    """A future timestamp cannot suppress schedule refresh indefinitely."""
    freezer.move_to(now_sydney())
    stores = _patch_store(monkeypatch)
    client = _client()
    coordinator = _coordinator(hass, client)
    stores[coordinator._store.key].data = _cache(
        schedule_bundle(), "2099-01-01T00:00:00+11:00"
    )

    await coordinator._async_load_cached_schedule()
    # Expired archives stay available for fallback but are not parsed before
    # the replacement request succeeds.
    assert coordinator.schedule is None
    assert coordinator._cached_bundle is not None
    assert coordinator._schedule_loaded_at == (
        coordinator_module.dt_util.now() - coordinator_module.SCHEDULE_REFRESH_INTERVAL
    )

    await coordinator._async_update_data()

    assert coordinator.schedule is not None
    client.async_get_schedule.assert_awaited_once()


async def test_fresh_cache_parse_releases_the_archive_bytes(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, freezer
) -> None:
    """A successfully parsed fresh cache is kept as a schedule, not a ZIP."""
    freezer.move_to(now_sydney())
    stores = _patch_store(monkeypatch)
    coordinator = _coordinator(hass, _client())
    stores[coordinator._store.key].data = _cache(
        schedule_bundle(), (now_sydney() - timedelta(hours=1)).isoformat()
    )

    await coordinator._async_load_cached_schedule()

    assert coordinator.schedule is not None
    assert coordinator._cached_bundle is None
    assert coordinator._cached_loaded_at is None


async def test_expired_cache_is_not_parsed_when_refresh_succeeds(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    freezer,
) -> None:
    """A successful refresh parses only the replacement archive."""
    freezer.move_to(now_sydney())
    stores = _patch_store(monkeypatch)
    old_bundle = schedule_bundle()
    client = _client()
    coordinator = _coordinator(hass, client)
    stores[coordinator._store.key].data = _cache(
        old_bundle,
        (now_sydney() - timedelta(hours=25)).isoformat(),
    )

    with patch.object(
        GtfsSchedule, "from_zip", wraps=GtfsSchedule.from_zip
    ) as parse_schedule:
        await coordinator._async_update_data()

    assert parse_schedule.call_count == 1
    assert coordinator.schedule is not None
    assert coordinator._cached_bundle is None
    assert coordinator._cached_loaded_at is None
    client.async_get_schedule.assert_awaited_once()


async def test_expired_cache_is_parsed_once_for_failed_refresh_fallback(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    freezer,
) -> None:
    """A failed replacement restores the retained valid archive on demand."""
    freezer.move_to(now_sydney())
    stores = _patch_store(monkeypatch)
    old_bundle = schedule_bundle()
    client = _client(schedule_error=OSError("provider unavailable"))
    coordinator = _coordinator(hass, client)
    cached = _cache(old_bundle, (now_sydney() - timedelta(hours=25)).isoformat())
    stores[coordinator._store.key].data = cached

    with patch.object(
        GtfsSchedule, "from_zip", wraps=GtfsSchedule.from_zip
    ) as parse_schedule:
        result = await coordinator._async_update_data()

    assert parse_schedule.call_count == 1
    assert coordinator.schedule is not None
    assert "journey" in result
    assert coordinator._cached_bundle is None
    assert coordinator._cached_loaded_at is None
    assert stores[coordinator._store.key].data == cached
    client.async_get_schedule.assert_awaited_once()


async def test_store_read_failure_is_retried_without_failing_setup(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, freezer
) -> None:
    """Transient storage errors do not prevent a later cache read."""
    freezer.move_to(now_sydney())
    stores = _patch_store(monkeypatch)
    coordinator = _coordinator(hass, _client())
    store = stores[coordinator._store.key]
    store.load_error = OSError("storage unavailable")

    await coordinator._async_load_cached_schedule()
    assert coordinator._cache_loaded is False

    store.load_error = None
    store.data = _cache(
        schedule_bundle(), (now_sydney() - timedelta(hours=1)).isoformat()
    )
    await coordinator._async_load_cached_schedule()
    assert coordinator.schedule is not None


async def test_store_write_failure_does_not_discard_fresh_schedule(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, freezer
) -> None:
    """A failed HA Store write leaves the validated in-memory schedule usable."""
    freezer.move_to(now_sydney())
    stores = _patch_store(monkeypatch)
    client = _client()
    coordinator = _coordinator(hass, client)
    stores[coordinator._store.key].save_error = OSError("disk unavailable")

    result = await coordinator._async_update_data()

    assert coordinator.schedule is not None
    assert "journey" in result
    client.async_get_schedule.assert_awaited_once()


async def test_store_retry_does_not_replace_fresh_schedule_after_write_failure(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, freezer
) -> None:
    """A later Store read cannot restore old bytes over a successful download."""
    freezer.move_to(now_sydney())
    stores = _patch_store(monkeypatch)
    client = _client()
    coordinator = _coordinator(hass, client)
    store = stores[coordinator._store.key]
    store.data = _cache(
        _without_stop(schedule_bundle(), "PAR"),
        (now_sydney() - timedelta(hours=25)).isoformat(),
    )
    store.load_error = OSError("storage temporarily unavailable")
    store.save_error = OSError("storage still unavailable")

    await coordinator._async_update_data()
    assert coordinator.schedule is not None
    assert coordinator.schedule.missing_stop_ids == set()

    store.load_error = None
    await coordinator._async_load_cached_schedule()

    assert coordinator.schedule is not None
    assert coordinator.schedule.missing_stop_ids == set()
    assert coordinator._cache_loaded is True


async def test_malformed_cold_schedule_uses_controlled_retry(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, freezer
) -> None:
    """An invalid first download fails setup without being cached."""
    freezer.move_to(now_sydney())
    stores = _patch_store(monkeypatch)
    client = _client(schedule=b"truncated zip")
    coordinator = _coordinator(hass, client)

    with pytest.raises(coordinator_module.UpdateFailed, match="Could not load"):
        await coordinator._async_update_data()
    with pytest.raises(coordinator_module.UpdateFailed, match="not available"):
        await coordinator._async_update_data()

    client.async_get_schedule.assert_awaited_once()
    assert stores[coordinator._store.key].data is None


async def test_failed_refresh_and_restart_keep_the_last_valid_timetable(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, freezer
) -> None:
    """A bad refresh cannot replace the good cache or lose it after restart."""
    freezer.move_to(now_sydney())
    stores = _patch_store(monkeypatch)
    good_bundle = schedule_bundle()
    client = _client()
    coordinator = _coordinator(hass, client)
    invalid_refresh = _without_table(good_bundle, "stop_times.txt")
    client.async_get_schedule = AsyncMock(side_effect=[good_bundle, invalid_refresh])

    await coordinator._async_update_data()
    cached = stores[coordinator._store.key].data
    assert cached is not None
    assert base64.b64decode(cached["bundle"]) == good_bundle

    freezer.move_to(now_sydney() + timedelta(hours=25))
    await coordinator._async_update_data()

    assert coordinator.schedule is not None
    assert stores[coordinator._store.key].data == cached

    restarted = _coordinator(
        hass, _client(schedule_error=OSError("offline after restart"))
    )
    await restarted._async_update_data()

    assert restarted.schedule is not None
    assert stores[restarted._store.key].data == cached


async def test_duplicate_sequence_refresh_preserves_last_good_cache(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, freezer
) -> None:
    """An ambiguous schedule cannot replace the last valid stored timetable."""
    freezer.move_to(now_sydney())
    stores = _patch_store(monkeypatch)
    good_bundle = schedule_bundle()
    invalid_refresh = _with_duplicate_t9_sequence(good_bundle)
    client = _client()
    client.async_get_schedule = AsyncMock(side_effect=[good_bundle, invalid_refresh])
    coordinator = _coordinator(hass, client)

    await coordinator._async_update_data()
    cached = stores[coordinator._store.key].data
    assert cached is not None
    assert base64.b64decode(cached["bundle"]) == good_bundle

    freezer.move_to(now_sydney() + timedelta(hours=25))
    await coordinator._async_update_data()

    assert coordinator.schedule is not None
    assert stores[coordinator._store.key].data == cached
    assert client.async_get_schedule.await_count == 2


async def test_removed_selected_stop_only_disables_affected_journey(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, freezer
) -> None:
    """A retired stop empties only its journey while other trips still refresh."""
    freezer.move_to(now_sydney())
    stores = _patch_store(monkeypatch)
    good_bundle = schedule_bundle()
    retired_bundle = _without_stop(good_bundle, "PAR")
    client = _client()
    coordinator = _coordinator(
        hass,
        client,
        {
            "removed": Journey("removed", "EPP", "PAR"),
            "unaffected": Journey("unaffected", "HBR", "EPP"),
        },
    )
    client.async_get_schedule = AsyncMock(side_effect=[good_bundle, retired_bundle])

    await coordinator._async_update_data()
    cached = stores[coordinator._store.key].data
    freezer.move_to(now_sydney() + timedelta(hours=25))
    result = await coordinator._async_update_data()

    assert coordinator.schedule is not None
    assert coordinator.schedule.missing_stop_ids == {"PAR"}
    assert "EPP" in coordinator.schedule.stops
    assert "PAR" not in coordinator.schedule.stops
    assert result["removed"] == []
    assert result["unaffected"]
    assert stores[coordinator._store.key].data != cached
    assert (
        base64.b64decode(stores[coordinator._store.key].data["bundle"])
        == retired_bundle
    )


async def test_retired_stop_sensor_keeps_unrelated_journey_visible(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, freezer
) -> None:
    """A retired station is shown on its sensor while a sibling stays live."""
    freezer.move_to(now_sydney())
    _patch_store(monkeypatch)
    valid_bundle = schedule_bundle()
    retired_bundle = _without_stop(valid_bundle, "PAR")
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="retired-stop-sensor-test",
        version=2,
        data={CONF_API_KEY: "test-key"},
        subentries_data=[
            _journey_subentry("retired-destination", "EPP", "PAR"),
            _journey_subentry("working-journey", "HBR", "EPP"),
        ],
    )
    entry.add_to_hass(hass)

    with (
        patch(
            "custom_components.transportnsw_timetables.api.TfNSWClient.async_get_schedule",
            side_effect=[valid_bundle, retired_bundle],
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
        freezer.move_to(now_sydney() + timedelta(hours=25))
        await entry.runtime_data.coordinators["sydneytrains"].async_refresh()
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    retired = hass.states.get("sensor.retired_destination_departures")
    working = hass.states.get("sensor.working_journey_departures")
    assert retired is not None
    assert retired.attributes["departures"] == []
    assert retired.attributes["unavailable_stop_ids"] == ["PAR"]
    assert working is not None
    assert working.attributes["departures"]

    assert await hass.config_entries.async_unload(entry.entry_id)
