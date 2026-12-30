"""Expose one Departures source sensor for each configured journey."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.config_entries import ConfigEntry, ConfigSubentry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import TransportNSWData
from .const import (
    ATTRIBUTION,
    DEPARTURES_VERSION,
    DOMAIN,
    FEEDS,
    CONF_DESTINATION_NAME,
    CONF_DESTINATION_STOP_IDS,
    CONF_JOURNEY_NAME,
    MAX_DEPARTURES,
    SUBENTRY_TYPE_JOURNEY,
)
from .coordinator import TransportNSWCoordinator
from .departure import Departure, format_departures_v2
from .gtfs_route_map import RouteCatalog
from .ha_compat import get_subentries_of_type


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry[TransportNSWData],
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up a source sensor for every configured journey."""
    for subentry in get_subentries_of_type(config_entry, SUBENTRY_TYPE_JOURNEY):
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
    _unrecorded_attributes = frozenset(
        {"departures", "unavailable_stop_ids", "route_map_departures"}
    )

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
        return next(
            (item.estimated for item in self._departures if not item.cancelled), None
        )

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the direct-journey departures-card attributes."""
        snapshot = self.coordinator.snapshot
        if snapshot is None:
            return {"route_map_version": 1, "route_map_status": "loading"}
        schedule = snapshot.schedule
        subentry_data = self._subentry.data
        origin_id = subentry_data["origin_stop_id"]
        destination_id = subentry_data["destination_stop_id"]
        origin = schedule.stops.get(origin_id)
        destination = schedule.stops.get(destination_id)
        destination_ids = subentry_data.get(CONF_DESTINATION_STOP_IDS, [destination_id])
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
        destination_name = subentry_data.get(CONF_DESTINATION_NAME) or (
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
        journey_name = subentry_data.get(CONF_JOURNEY_NAME, "").strip()
        departures = snapshot.departures.get(self._journey_id, [])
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
            "departures": format_departures_v2(departures),
            "route_map_version": 1,
            "route_map_status": getattr(snapshot, "route_map_statuses", {}).get(
                self._journey_id, "loading"
            ),
            "route_map_departures": _route_map_departures(
                departures,
                getattr(snapshot, "route_catalogs", {}).get(self._journey_id),
            ),
        }
        catalog = getattr(snapshot, "route_catalogs", {}).get(self._journey_id)
        if catalog is not None:
            attributes["route_map_revision"] = catalog.revision
        if unavailable_stop_ids:
            attributes["unavailable_stop_ids"] = unavailable_stop_ids
        if origin is not None and origin.code:
            attributes["stop_code"] = origin.code
        return attributes

    @property
    def _departures(self) -> list[Departure]:
        """Return this journey's typed scheduled and live trips."""
        snapshot = self.coordinator.snapshot
        return snapshot.departures.get(self._journey_id, []) if snapshot else []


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


def _route_map_departures(
    departures: list[Departure], catalog: RouteCatalog | None
) -> dict[str, str]:
    """Join the currently published departure IDs to retained catalog variants."""
    if catalog is None:
        return {}
    associations = catalog.variant_by_match_key
    return {
        departure.id: variant_id
        for departure in departures[:MAX_DEPARTURES]
        if departure.map_match_key is not None
        and (variant_id := associations.get(departure.map_match_key)) is not None
    }
