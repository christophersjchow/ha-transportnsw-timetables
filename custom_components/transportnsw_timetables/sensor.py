"""Expose a Departures card source sensor for each selected stop."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from . import TransportNSWData
from .const import ATTRIBUTION, DEPARTURES_VERSION, DOMAIN, FEEDS
from .coordinator import TransportNSWCoordinator


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry[TransportNSWData],
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up a source sensor for every configured stop."""
    coordinator = config_entry.runtime_data.coordinator
    feed = FEEDS[config_entry.data["feed_id"]]
    async_add_entities(
        TransportNSWStopSensor(coordinator, stop_id, feed.feed_id)
        for stop_id in coordinator.stop_ids
    )


class TransportNSWStopSensor(CoordinatorEntity[TransportNSWCoordinator], SensorEntity):
    """A stop board in the Departures card source format."""

    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_has_entity_name = True
    _unrecorded_attributes = frozenset({"departures"})

    def __init__(
        self, coordinator: TransportNSWCoordinator, stop_id: str, feed_id: str
    ) -> None:
        """Initialize a stop sensor."""
        super().__init__(coordinator)
        self._stop_id = stop_id
        self._feed_id = feed_id
        self._attr_unique_id = f"{feed_id}_{stop_id}"
        self._attr_name = "Departures"
        self._attr_icon = _feed_icon(feed_id)

    @property
    def device_info(self) -> dict[str, Any]:
        """Group the board sensor under its stop device."""
        stop = self.coordinator.schedule.stops[self._stop_id]
        feed = FEEDS[self._feed_id]
        return {
            "identifiers": {(DOMAIN, f"{self._feed_id}_{self._stop_id}")},
            "name": stop.name,
            "manufacturer": feed.name,
        }

    @property
    def native_value(self) -> datetime | None:
        """Return the next non-cancelled departure estimate."""
        departures = (
            self.coordinator.data.get(self._stop_id, [])
            if self.coordinator.data
            else []
        )
        next_departure = next(
            (item for item in departures if not item.get("cancelled")), None
        )
        if next_departure is None:
            return None
        return dt_util.parse_datetime(next_departure["estimated"])

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return departures-card source attributes."""
        stop = self.coordinator.schedule.stops[self._stop_id]
        feed = FEEDS[self._feed_id]
        return {
            "departures_version": DEPARTURES_VERSION,
            "stop_name": stop.name,
            "stop_id": stop.stop_id,
            "stop_code": stop.code,
            "attribution": ATTRIBUTION,
            "source": feed.name,
            "departures": (
                self.coordinator.data.get(self._stop_id, [])
                if self.coordinator.data
                else []
            ),
        }


def _feed_icon(feed_id: str) -> str:
    """Return the most appropriate Home Assistant icon for a feed."""
    if feed_id == "buses":
        return "mdi:bus"
    if feed_id == "sydneyferries":
        return "mdi:ferry"
    if feed_id in {
        "sydney_lightrail_innerwest",
        "sydney_lightrail_cbdandsoutheast",
        "parramatta_lightrail",
    }:
        return "mdi:tram"
    if feed_id == "metro":
        return "mdi:subway"
    return "mdi:train"
