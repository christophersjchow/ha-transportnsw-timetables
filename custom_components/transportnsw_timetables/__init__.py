"""Transport NSW Timetables integration."""

from __future__ import annotations

from dataclasses import dataclass

from aiohttp import ClientSession, ClientTimeout
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import TfNSWClient
from .const import CONF_API_KEY, CONF_STOP_IDS, DOMAIN
from .coordinator import TransportNSWCoordinator

PLATFORMS: list[Platform] = [Platform.SENSOR]


@dataclass
class TransportNSWData:
    """Runtime data for one TfNSW feed configuration."""

    client: TfNSWClient
    coordinator: TransportNSWCoordinator


TransportNSWConfigEntry = ConfigEntry[TransportNSWData]


async def async_setup_entry(
    hass: HomeAssistant, entry: TransportNSWConfigEntry
) -> bool:
    """Set up the selected Sydney Trains stations."""
    session: ClientSession = async_get_clientsession(
        hass, timeout=ClientTimeout(total=120)
    )
    client = TfNSWClient(session, entry.data[CONF_API_KEY])
    stop_ids = set(entry.options.get(CONF_STOP_IDS, entry.data[CONF_STOP_IDS]))
    coordinator = TransportNSWCoordinator(hass, client, stop_ids)

    # The first refresh downloads the timetable and the realtime feed.
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = TransportNSWData(client, coordinator)
    entry.async_on_unload(entry.add_update_listener(async_reload_entry))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(
    hass: HomeAssistant, entry: TransportNSWConfigEntry
) -> bool:
    """Unload the station sensors."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_reload_entry(
    hass: HomeAssistant, entry: TransportNSWConfigEntry
) -> None:
    """Reload when the station selection changes."""
    await hass.config_entries.async_reload(entry.entry_id)
