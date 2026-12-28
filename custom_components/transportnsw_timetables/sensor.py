"""Expose one Departures card source sensor for each selected station."""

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
from .const import ATTRIBUTION, DEPARTURES_VERSION, DOMAIN
from .coordinator import TransportNSWCoordinator


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry[TransportNSWData],
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up a source sensor for every configured station."""
    coordinator = config_entry.runtime_data.coordinator
    async_add_entities(
        TransportNSWStationSensor(coordinator, stop_id)
        for stop_id in coordinator.stop_ids
    )


class TransportNSWStationSensor(
    CoordinatorEntity[TransportNSWCoordinator], SensorEntity
):
    """A station board in the Departures card source format."""

    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_has_entity_name = True
    _unrecorded_attributes = frozenset({"departures"})

    def __init__(
        self, coordinator: TransportNSWCoordinator, stop_id: str
    ) -> None:
        """Initialize a station sensor."""
        super().__init__(coordinator)
        self._stop_id = stop_id
        self._attr_unique_id = f"sydneytrains_{stop_id}"
        self._attr_name = "Departures"
        self._attr_icon = "mdi:train"

    @property
    def device_info(self) -> dict[str, Any]:
        """Group the board sensor under its station device."""
        stop = self.coordinator.schedule.stops[self._stop_id]
        return {
            "identifiers": {(DOMAIN, f"station_{self._stop_id}")},
            "name": stop.name,
            "manufacturer": "Transport for NSW",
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
        return {
            "departures_version": DEPARTURES_VERSION,
            "stop_name": stop.name,
            "stop_id": stop.stop_id,
            "stop_code": stop.code,
            "attribution": ATTRIBUTION,
            "departures": (
                self.coordinator.data.get(self._stop_id, [])
                if self.coordinator.data
                else []
            ),
        }
