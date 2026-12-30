"""Expose one Departures source sensor for each configured journey."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.config_entries import ConfigEntry, ConfigSubentry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from . import TransportNSWData
from .const import (
    ATTRIBUTION,
    DEPARTURES_VERSION,
    DOMAIN,
    FEEDS,
    CONF_DESTINATION_NAME,
    CONF_DESTINATION_STOP_IDS,
    CONF_JOURNEY_NAME,
    SUBENTRY_TYPE_JOURNEY,
)
from .coordinator import TransportNSWCoordinator


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry[TransportNSWData],
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up a source sensor for every configured journey."""
    for subentry in config_entry.get_subentries_of_type(SUBENTRY_TYPE_JOURNEY):
        feed_id = subentry.data["feed_id"]
        coordinator = config_entry.runtime_data.coordinators.get(feed_id)
        if coordinator is None:
            continue
        async_add_entities(
            [TransportNSWJourneySensor(coordinator, subentry)],
            config_subentry_id=subentry.subentry_id,
        )


class TransportNSWJourneySensor(
    CoordinatorEntity[TransportNSWCoordinator], SensorEntity
):
    """Direct trips from one configured origin to one destination."""

    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_has_entity_name = True
    _unrecorded_attributes = frozenset({"departures", "unavailable_stop_ids"})

    def __init__(
        self, coordinator: TransportNSWCoordinator, subentry: ConfigSubentry
    ) -> None:
        """Initialize a journey sensor."""
        super().__init__(coordinator)
        self._subentry = subentry
        self._journey_id = subentry.subentry_id
        self._feed_id = subentry.data["feed_id"]
        self._attr_unique_id = subentry.subentry_id
        self._attr_name = "Departures"
        self._attr_icon = _feed_icon(self._feed_id)

    @property
    def device_info(self) -> dict[str, Any]:
        """Group the sensor under its configured journey."""
        return {
            "identifiers": {(DOMAIN, self._journey_id)},
            "name": self._subentry.title,
            "manufacturer": FEEDS[self._feed_id].name,
        }

    @property
    def native_value(self) -> datetime | None:
        """Return the next non-cancelled departure estimate."""
        departures = self._departures
        next_departure = next(
            (item for item in departures if not item.get("cancelled")), None
        )
        if next_departure is None:
            return None
        return dt_util.parse_datetime(next_departure["estimated"])

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the direct-journey departures-card attributes."""
        if self.coordinator.schedule is None:
            return {}
        schedule = self.coordinator.schedule
        origin_id = self._subentry.data["origin_stop_id"]
        destination_id = self._subentry.data["destination_stop_id"]
        origin = schedule.stops.get(origin_id)
        destination = schedule.stops.get(destination_id)
        destination_ids = self._subentry.data.get(
            CONF_DESTINATION_STOP_IDS, [destination_id]
        )
        if not isinstance(destination_ids, (list, tuple)):
            destination_ids = [destination_id]
        destination_group_stop = destination or next(
            (
                schedule.stops[stop_id]
                for stop_id in destination_ids
                if stop_id in schedule.stops
            ),
            None,
        )
        destination_name = self._subentry.data.get(CONF_DESTINATION_NAME) or (
            destination_group_stop.name
            if destination_group_stop is not None
            else destination_id
        )
        origin_name = origin.name if origin is not None else origin_id
        unavailable_stop_ids = []
        if origin is None:
            unavailable_stop_ids.append(origin_id)
        if not any(stop_id in schedule.stops for stop_id in destination_ids):
            unavailable_stop_ids.extend(
                sorted(set(destination_ids).intersection(schedule.missing_stop_ids))
            )
        title = self._subentry.title
        journey_name = self._subentry.data.get(CONF_JOURNEY_NAME, "").strip()
        attributes = {
            "departures_version": DEPARTURES_VERSION,
            "stop_name": journey_name or f"{origin_name} → {destination_name}",
            "stop_id": origin.stop_id if origin else origin_id,
            "origin_stop_id": origin_id,
            "destination_stop_id": destination_id,
            "destination_stop_ids": list(destination_ids),
            "destination_name": destination_name,
            "attribution": ATTRIBUTION,
            "source": FEEDS[self._feed_id].name,
            "journey_name": title,
            "departures": self._departures,
        }
        if unavailable_stop_ids:
            attributes["unavailable_stop_ids"] = unavailable_stop_ids
        if origin is not None and origin.code:
            attributes["stop_code"] = origin.code
        return attributes

    @property
    def _departures(self) -> list[dict[str, Any]]:
        """Return this journey's scheduled and live trips."""
        if self.coordinator.data is None:
            return []
        return self.coordinator.data.get(self._journey_id, [])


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
