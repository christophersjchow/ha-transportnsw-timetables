"""Transport NSW Timetables integration."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import logging
import os

from aiohttp import ClientSession
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.typing import ConfigType

from .const import (
    CONF_API_KEY,
    CONF_DESTINATION_NAME,
    CONF_DESTINATION_STOP_ID,
    CONF_DESTINATION_STOP_IDS,
    CONF_FEED_ID,
    CONF_ORIGIN_STOP_ID,
    DOMAIN,
    FEEDS,
    SUBENTRY_TYPE_JOURNEY,
)
from .coordinator import TransportNSWCoordinator
from .gtfs import Journey
from .ha_compat import get_subentries_of_type, start_reauth_if_available
from .lovelace import (
    async_register_card_static_path,
    register_card_module,
    remove_card_module,
)
from .route_map_ws import async_register_route_map_command
from .schedule_acquisition import async_get_schedule_acquisition

PLATFORMS: list[Platform] = [Platform.SENSOR]
_LOGGER = logging.getLogger(__name__)


@dataclass
class TransportNSWData:
    """Runtime data for the account and its feed coordinators."""

    coordinators: dict[str, TransportNSWCoordinator]


TransportNSWConfigEntry = ConfigEntry[TransportNSWData]


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the card resource and authenticated route-map command."""
    await async_register_card_static_path(hass)
    async_register_route_map_command(hass)
    return True


async def async_setup_entry(
    hass: HomeAssistant, entry: TransportNSWConfigEntry
) -> bool:
    """Set up one shared API key and a coordinator for each selected feed."""
    session: ClientSession = async_get_clientsession(hass)
    base_url = os.environ.get("TFNSW_API_BASE_URL", "https://api.transport.nsw.gov.au")
    journeys_by_feed: dict[str, dict[str, Journey]] = {}
    for subentry in get_subentries_of_type(entry, SUBENTRY_TYPE_JOURNEY):
        feed_id = subentry.data[CONF_FEED_ID]
        destination_stop_ids = subentry.data.get(CONF_DESTINATION_STOP_IDS, [])
        if not isinstance(destination_stop_ids, (list, tuple)):
            destination_stop_ids = []
        journeys_by_feed.setdefault(feed_id, {})[subentry.subentry_id] = Journey(
            journey_id=subentry.subentry_id,
            origin_stop_id=subentry.data[CONF_ORIGIN_STOP_ID],
            destination_stop_id=subentry.data[CONF_DESTINATION_STOP_ID],
            destination_stop_ids=tuple(
                stop_id
                for stop_id in destination_stop_ids
                if isinstance(stop_id, str) and stop_id
            ),
            destination_name=subentry.data.get(CONF_DESTINATION_NAME, ""),
            journey_name=subentry.title,
        )

    coordinators: dict[str, TransportNSWCoordinator] = {}
    schedule_acquisition = async_get_schedule_acquisition(hass)
    for feed_id, journeys in journeys_by_feed.items():
        client = schedule_acquisition.create_client(
            session,
            entry.data[CONF_API_KEY],
            FEEDS[feed_id],
            base_url=base_url,
        )
        coordinator = TransportNSWCoordinator(
            hass,
            client,
            journeys,
            entry.entry_id,
            feed_id,
            schedule_acquisition=schedule_acquisition,
            config_entry=entry,
        )
        coordinators[feed_id] = coordinator

    entry.runtime_data = TransportNSWData(coordinators)
    entry.async_on_unload(entry.add_update_listener(async_reload_entry))
    await _async_wait_for_first_usable_feed(hass, entry, coordinators)

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    register_card_module(hass)
    return True


async def _async_wait_for_first_usable_feed(
    hass: HomeAssistant,
    entry: TransportNSWConfigEntry,
    coordinators: dict[str, TransportNSWCoordinator],
) -> None:
    """Wait for one feed, or preserve the setup error if all feeds fail."""
    if not coordinators:
        return
    tasks = {}
    for feed_id, coordinator in coordinators.items():
        task = entry.async_create_background_task(
            hass,
            _async_first_refresh(feed_id, coordinator),
            name=f"{DOMAIN} {feed_id} first refresh",
            eager_start=True,
        )
        coordinator._initial_refresh_task = task
        tasks[feed_id] = task

    pending = set(tasks.values())
    failures = []
    while pending:
        completed, pending = await asyncio.wait(
            pending, return_when=asyncio.FIRST_COMPLETED
        )
        for task in completed:
            if task.cancelled():
                raise asyncio.CancelledError
            if task.result() is None:
                return
            failures.append(task.result())

    # Retain Home Assistant's native auth and setup-retry behavior when none
    # of the configured feeds can provide a cold schedule.
    auth_error = next(
        (error for error in failures if isinstance(error, ConfigEntryAuthFailed)),
        None,
    )
    raise auth_error or failures[0]


async def _async_first_refresh(
    feed_id: str, coordinator: TransportNSWCoordinator
) -> Exception | None:
    """Try a feed's required first schedule without blocking sibling feeds."""
    try:
        await coordinator.async_config_entry_first_refresh()
    except Exception as err:
        if isinstance(err, ConfigEntryAuthFailed):
            if coordinator.config_entry is not None:
                start_reauth_if_available(
                    coordinator.config_entry,
                    coordinator.hass,
                    data={CONF_FEED_ID: feed_id},
                )
            _LOGGER.error(
                "TfNSW schedule authentication failed for feed %s; other feeds "
                "will continue independently",
                feed_id,
            )
        else:
            _LOGGER.warning(
                "TfNSW schedule is unavailable for feed %s; it will retry "
                "independently: %s",
                feed_id,
                err,
            )
        return err
    return None


async def async_unload_entry(
    hass: HomeAssistant, entry: TransportNSWConfigEntry
) -> bool:
    """Unload all journey sensors."""
    if not await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        return False
    runtime_data = getattr(entry, "runtime_data", None)
    for coordinator in getattr(runtime_data, "coordinators", {}).values():
        await coordinator.async_shutdown()
    if not any(
        other.state is ConfigEntryState.LOADED
        for other in hass.config_entries.async_entries(DOMAIN)
        if other.entry_id != entry.entry_id
    ):
        remove_card_module(hass)
    return True


async def async_reload_entry(
    hass: HomeAssistant, entry: TransportNSWConfigEntry
) -> None:
    """Reload when a journey is added, changed, or removed."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Keep existing API credentials while moving old board entries forward."""
    if entry.version > 2:
        return False
    if entry.version == 1:
        api_key = entry.data.get(CONF_API_KEY)
        if not isinstance(api_key, str) or not api_key:
            return False
        # A station board has no destination, so users add journeys after migration.
        entity_registry = er.async_get(hass)
        for entity in er.async_entries_for_config_entry(
            entity_registry, entry.entry_id
        ):
            if entity.platform == DOMAIN:
                entity_registry.async_remove(entity.entity_id)
        device_registry = dr.async_get(hass)
        for device in dr.async_entries_for_config_entry(
            device_registry, entry.entry_id
        ):
            if any(identifier[0] == DOMAIN for identifier in device.identifiers):
                device_registry.async_remove_device(device.id)
        hass.config_entries.async_update_entry(
            entry,
            data={CONF_API_KEY: api_key},
            options={},
            version=2,
        )
    return True
