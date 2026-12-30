"""Authenticated WebSocket access to one configured journey's route catalog."""

from __future__ import annotations

from typing import Any

import voluptuous as vol
from homeassistant.auth.permissions.const import POLICY_READ
from homeassistant.components import websocket_api
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import entity_registry as er

from .const import DOMAIN, CONF_FEED_ID, SUBENTRY_TYPE_JOURNEY
from .gtfs_route_map import serialize_route_catalog

_COMMAND_TYPE = f"{DOMAIN}/route_map"
_REGISTERED_KEY = "route_map_ws_registered"


@websocket_api.websocket_command(
    {
        vol.Required("type"): _COMMAND_TYPE,
        vol.Required("entity_id"): cv.entity_id,
        vol.Optional("known_revision"): vol.All(str, vol.Length(max=128)),
    }
)
@websocket_api.async_response
async def websocket_get_route_map(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Return map data only after the connection can read its sensor entity."""
    entity_id = msg["entity_id"]
    if not _can_read_entity(connection, entity_id):
        connection.send_error(msg["id"], "unauthorized", "Entity read access denied")
        return

    target = _route_map_target(hass, entity_id)
    if target is None:
        _send_not_found(connection, msg["id"])
        return
    coordinator, journey_id = target

    catalog = getattr(coordinator, "route_catalogs", {}).get(journey_id)
    if catalog is None:
        status = getattr(coordinator, "route_map_statuses", {}).get(
            journey_id, "loading"
        )
        connection.send_result(
            msg["id"], {"version": 1, "entity_id": entity_id, "status": status}
        )
        return

    known_revision = msg.get("known_revision")
    if known_revision == catalog.revision:
        connection.send_result(
            msg["id"],
            {
                "version": catalog.version,
                "entity_id": entity_id,
                "revision": catalog.revision,
                "status": catalog.status,
                "unchanged": True,
            },
        )
        return

    connection.send_result(msg["id"], serialize_route_catalog(catalog, entity_id))


def _route_map_target(hass: HomeAssistant, entity_id: str) -> tuple[Any, str] | None:
    """Resolve one enabled integration sensor to its loaded journey coordinator."""
    registry_entry = er.async_get(hass).async_get(entity_id)
    if not _is_enabled_integration_sensor(registry_entry):
        return None
    resolved = _registered_journey(hass, registry_entry)
    if resolved is None:
        return None
    entry, subentry_id, subentry = resolved
    runtime_data = getattr(entry, "runtime_data", None)
    coordinators = getattr(runtime_data, "coordinators", {})
    coordinator = coordinators.get(subentry.data.get(CONF_FEED_ID))
    if coordinator is None or subentry_id not in getattr(coordinator, "journeys", {}):
        return None
    return coordinator, subentry_id


def _is_enabled_integration_sensor(registry_entry: Any) -> bool:
    """Check the entity belongs to an enabled sensor from this integration."""
    return (
        registry_entry is not None
        and registry_entry.platform == DOMAIN
        and getattr(registry_entry, "domain", None) == "sensor"
        and getattr(registry_entry, "disabled_by", None) is None
    )


def _registered_journey(
    hass: HomeAssistant, registry_entry: Any
) -> tuple[Any, str, Any] | None:
    """Resolve registry ownership to one loaded journey config subentry."""
    config_entry_id = registry_entry.config_entry_id
    subentry_id = getattr(registry_entry, "config_subentry_id", None)
    if (
        not config_entry_id
        or not subentry_id
        or registry_entry.unique_id != subentry_id
    ):
        return None
    entry = hass.config_entries.async_get_entry(config_entry_id)
    if (
        entry is None
        or entry.domain != DOMAIN
        or entry.state is not ConfigEntryState.LOADED
    ):
        return None
    subentry = entry.subentries.get(subentry_id)
    if subentry is None or subentry.subentry_type != SUBENTRY_TYPE_JOURNEY:
        return None
    return entry, subentry_id, subentry


@callback
def async_register_route_map_command(hass: HomeAssistant) -> None:
    """Register the card's read-only command once for this HA instance."""
    domain_data = hass.data.setdefault(DOMAIN, {})
    if domain_data.get(_REGISTERED_KEY):
        return
    websocket_api.async_register_command(hass, websocket_get_route_map)
    domain_data[_REGISTERED_KEY] = True


def _can_read_entity(
    connection: websocket_api.ActiveConnection, entity_id: str
) -> bool:
    """Check Home Assistant's effective entity policy for this user."""
    permissions = getattr(getattr(connection, "user", None), "permissions", None)
    check_entity = getattr(permissions, "check_entity", None)
    if not callable(check_entity):
        return False
    try:
        return bool(check_entity(entity_id, POLICY_READ))
    except (AttributeError, TypeError, ValueError):
        return False


@callback
def _send_not_found(
    connection: websocket_api.ActiveConnection, message_id: int
) -> None:
    """Use one non-sensitive error for stale, removed, or unsupported sensors."""
    connection.send_error(message_id, "not_found", "Journey sensor is unavailable")
