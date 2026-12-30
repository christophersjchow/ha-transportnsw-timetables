"""Unit tests for the authenticated route-map WebSocket command."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState

from custom_components.transportnsw_timetables.const import (
    CONF_FEED_ID,
    DOMAIN,
    SUBENTRY_TYPE_JOURNEY,
)
from custom_components.transportnsw_timetables.gtfs_route_map import (
    CatalogDestination,
    CatalogOrigin,
    RouteLegMap,
    RouteCatalog,
    RouteStop,
    RouteVariant,
)
from custom_components.transportnsw_timetables.route_map_ws import (
    async_register_route_map_command,
    websocket_get_route_map,
)


class FakeConnection:
    """Record websocket responses and model one user's entity policy."""

    def __init__(self, *, can_read: bool) -> None:
        self.user = SimpleNamespace(
            permissions=SimpleNamespace(
                check_entity=Mock(return_value=can_read),
            )
        )
        self.results: list[tuple[int, object]] = []
        self.errors: list[tuple[int, str, str]] = []

    def send_result(self, message_id: int, result: object) -> None:
        self.results.append((message_id, result))

    def send_error(self, message_id: int, code: str, message: str) -> None:
        self.errors.append((message_id, code, message))


def _catalog() -> RouteCatalog:
    return RouteCatalog(
        version=1,
        journey_id="journey-1",
        feed_id="buses",
        feed_name="Buses",
        journey_name="Epping to Parramatta",
        origin=CatalogOrigin("O", "Origin"),
        destination=CatalogDestination(("D",), "Destination"),
        revision="buses-abc123",
        status="ready",
        variants=(),
        variant_by_match_key={},
        truncated=False,
        omitted_variant_count=0,
    )


def _catalog_fixture() -> tuple[RouteCatalog, dict[str, object]]:
    """Load the shared v1 fixture and build its typed backend representation."""
    fixtures_path = Path(__file__).parent / "fixtures/route_map/v1/catalogs.json"
    fixture = json.loads(fixtures_path.read_text())[0]
    variants = tuple(
        RouteVariant(
            id=variant["id"],
            mode=variant["mode"],
            legs=tuple(
                RouteLegMap(
                    route_id=leg["route_id"],
                    line=leg["line"],
                    mode=leg["mode"],
                    color=leg.get("color"),
                    geometry_source=leg["geometry_source"],
                    paths=tuple(
                        tuple(tuple(point) for point in path) for path in leg["paths"]
                    ),
                    stops=tuple(
                        RouteStop(
                            stop_id=stop["stop_id"],
                            name=stop["name"],
                            coordinates=(
                                tuple(stop["coordinates"])
                                if stop["coordinates"] is not None
                                else None
                            ),
                            parent_stop_id=stop.get("parent_stop_id"),
                            platform=stop.get("platform"),
                            coordinate_source=stop.get("coordinate_source"),
                        )
                        for stop in leg["stops"]
                    ),
                )
                for leg in variant["legs"]
            ),
        )
        for variant in fixture["variants"]
    )
    journey = fixture["journey"]
    catalog = RouteCatalog(
        version=fixture["version"],
        journey_id="journey-1",
        feed_id=journey["feed_id"],
        feed_name=journey["feed_name"],
        journey_name=journey["name"],
        origin=CatalogOrigin(journey["origin"]["stop_id"], journey["origin"]["name"]),
        destination=CatalogDestination(
            tuple(journey["destination"]["stop_ids"]),
            journey["destination"]["name"],
        ),
        revision=fixture["revision"],
        status=fixture["status"],
        variants=variants,
        variant_by_match_key={},
        truncated=fixture["truncated"],
        omitted_variant_count=fixture["omitted_variant_count"],
    )
    return catalog, fixture


def _authorized_hass(*, catalog: RouteCatalog | None = None):
    """Return minimal active-entry and entity-registry objects for a command."""
    subentry = SimpleNamespace(
        subentry_type=SUBENTRY_TYPE_JOURNEY,
        data={CONF_FEED_ID: "buses"},
    )
    coordinator = SimpleNamespace(
        journeys={"journey-1": object()},
        route_catalogs={"journey-1": catalog} if catalog is not None else {},
        route_map_statuses={"journey-1": "loading"},
    )
    entry = SimpleNamespace(
        domain=DOMAIN,
        state=ConfigEntryState.LOADED,
        subentries={"journey-1": subentry},
        runtime_data=SimpleNamespace(coordinators={"buses": coordinator}),
    )
    registry_entry = SimpleNamespace(
        domain="sensor",
        platform=DOMAIN,
        config_entry_id="account-1",
        config_subentry_id="journey-1",
        unique_id="journey-1",
        disabled_by=None,
    )
    registry = SimpleNamespace(async_get=Mock(return_value=registry_entry))
    hass = SimpleNamespace(
        config_entries=SimpleNamespace(
            async_get_entry=Mock(return_value=entry),
        ),
    )
    return hass, registry, coordinator


@pytest.mark.asyncio
async def test_route_map_command_checks_entity_read_access_before_lookup() -> None:
    hass, registry, _coordinator = _authorized_hass(catalog=_catalog())
    connection = FakeConnection(can_read=False)

    with patch(
        "custom_components.transportnsw_timetables.route_map_ws.er.async_get",
        return_value=registry,
    ):
        await websocket_get_route_map.__wrapped__(
            hass,
            connection,
            {"id": 3, "entity_id": "sensor.journey"},
        )

    connection.user.permissions.check_entity.assert_called_once_with(
        "sensor.journey", "read"
    )
    registry.async_get.assert_not_called()
    assert connection.results == []
    assert connection.errors[0][0:2] == (3, "unauthorized")


@pytest.mark.asyncio
async def test_route_map_command_rejects_disabled_entities() -> None:
    hass, registry, _coordinator = _authorized_hass(catalog=_catalog())
    registry_entry = registry.async_get.return_value
    registry_entry.disabled_by = "user"
    connection = FakeConnection(can_read=True)

    with patch(
        "custom_components.transportnsw_timetables.route_map_ws.er.async_get",
        return_value=registry,
    ):
        await websocket_get_route_map.__wrapped__(
            hass,
            connection,
            {"id": 7, "entity_id": "sensor.journey"},
        )

    assert connection.results == []
    assert connection.errors[0][0:2] == (7, "not_found")


@pytest.mark.asyncio
async def test_route_map_command_returns_only_authorized_journey_catalog() -> None:
    catalog, fixture = _catalog_fixture()
    hass, registry, _coordinator = _authorized_hass(catalog=catalog)
    connection = FakeConnection(can_read=True)

    with patch(
        "custom_components.transportnsw_timetables.route_map_ws.er.async_get",
        return_value=registry,
    ):
        await websocket_get_route_map.__wrapped__(
            hass,
            connection,
            {"id": 4, "entity_id": fixture["entity_id"]},
        )

    assert connection.errors == []
    result = connection.results[0][1]
    assert result == fixture
    assert "variant_by_match_key" not in json.dumps(result)


@pytest.mark.asyncio
async def test_route_map_command_returns_revision_hit_or_loading_status() -> None:
    catalog = _catalog()
    hass, registry, coordinator = _authorized_hass(catalog=catalog)
    connection = FakeConnection(can_read=True)

    with patch(
        "custom_components.transportnsw_timetables.route_map_ws.er.async_get",
        return_value=registry,
    ):
        await websocket_get_route_map.__wrapped__(
            hass,
            connection,
            {
                "id": 5,
                "entity_id": "sensor.journey",
                "known_revision": catalog.revision,
            },
        )
        coordinator.route_catalogs.clear()
        await websocket_get_route_map.__wrapped__(
            hass,
            connection,
            {"id": 6, "entity_id": "sensor.journey"},
        )

    assert connection.results[0][1] == {
        "version": 1,
        "entity_id": "sensor.journey",
        "revision": catalog.revision,
        "status": "ready",
        "unchanged": True,
    }
    assert connection.results[1][1] == {
        "version": 1,
        "entity_id": "sensor.journey",
        "status": "loading",
    }


def test_route_map_websocket_command_registers_once_per_home_assistant() -> None:
    hass = SimpleNamespace(data={})

    with patch(
        "custom_components.transportnsw_timetables.route_map_ws."
        "websocket_api.async_register_command"
    ) as register_command:
        async_register_route_map_command(hass)
        async_register_route_map_command(hass)

    register_command.assert_called_once()
