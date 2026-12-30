"""Build deterministic, journey-scoped map data from a GTFS schedule."""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from .const import ATTRIBUTION, FEEDS
from .gtfs_geometry import (
    Coordinate,
    GeometrySource,
    RouteGeometry,
    build_route_geometry,
    simplify_polyline,
)
from .gtfs_models import Journey, Stop, StopTime
from .matching import JourneyLeg, MapMatchKey

if TYPE_CHECKING:
    from .gtfs import GtfsSchedule


CatalogStatus = Literal["ready", "partial", "unavailable"]
RouteMode = Literal["train", "metro", "bus", "ferry", "tram", "other"]

MAX_ROUTE_VARIANTS = 50
MAX_POINTS_PER_LEG = 2_000
MAX_CATALOG_BYTES = 512 * 1024
MAX_LABEL_LENGTH = 512
_COLOR_PATTERN = re.compile(r"^#[0-9a-fA-F]{6}$")


@dataclass(frozen=True, slots=True)
class CatalogOrigin:
    """Configured boarding location shown in the catalog header."""

    stop_id: str
    name: str


@dataclass(frozen=True, slots=True)
class CatalogDestination:
    """Configured destination place and its physical stop IDs."""

    stop_ids: tuple[str, ...]
    name: str


@dataclass(frozen=True, slots=True)
class RouteStop:
    """One physical GTFS stop occurrence within a map route leg."""

    stop_id: str
    name: str
    coordinates: Coordinate | None
    parent_stop_id: str | None = None
    platform: str | None = None
    coordinate_source: Literal["stop", "parent"] | None = None


@dataclass(frozen=True, slots=True)
class RouteLegMap:
    """One scheduled trip leg and its clipped map geometry."""

    route_id: str
    line: str
    mode: RouteMode
    color: str | None
    geometry_source: GeometrySource
    paths: tuple[tuple[Coordinate, ...], ...]
    stops: tuple[RouteStop, ...]


@dataclass(frozen=True, slots=True)
class RouteVariant:
    """One unique itinerary through a configured journey."""

    id: str
    mode: RouteMode
    legs: tuple[RouteLegMap, ...]


@dataclass(frozen=True, slots=True)
class RouteCatalog:
    """Revisioned map data and its private match-to-variant index."""

    version: int
    journey_id: str
    feed_id: str
    feed_name: str
    journey_name: str
    origin: CatalogOrigin
    destination: CatalogDestination
    revision: str
    status: CatalogStatus
    variants: tuple[RouteVariant, ...]
    variant_by_match_key: Mapping[MapMatchKey, str]
    truncated: bool
    omitted_variant_count: int


def route_type_to_mode(route_type: int) -> RouteMode:
    """Map standard and TfNSW extended GTFS route types to card modes."""
    if route_type == 0 or 900 <= route_type < 1000:
        return "tram"
    if route_type == 1 or 400 <= route_type < 500:
        return "metro"
    if route_type == 2 or 100 <= route_type < 200:
        return "train"
    if route_type == 4 or 1000 <= route_type < 1100:
        return "ferry"
    if route_type == 3 or 700 <= route_type < 800:
        return "bus"
    return "other"


def build_route_catalog(
    schedule: GtfsSchedule,
    journey: Journey,
    feed_id: str,
    feed_name: str | None = None,
    *,
    journey_name: str | None = None,
) -> RouteCatalog:
    """Build all bounded route variants and the exact match index for a journey."""
    matches = schedule.match(journey.origin_stop_id, journey.all_destination_stop_ids)
    origin = _configured_origin(schedule, journey)
    destination = _configured_destination(schedule, journey)
    resolved_feed_name = _bounded_text(
        feed_name or (FEEDS[feed_id].name if feed_id in FEEDS else feed_id)
    )
    resolved_journey_name = _bounded_text(
        journey_name or journey.journey_name or destination.name
    )

    variants_by_signature: dict[str, RouteVariant] = {}
    match_signatures: dict[MapMatchKey, str] = {}
    geometry_cache: dict[tuple[object, ...], RouteGeometry] = {}
    for match in matches:
        if not match.legs:
            continue
        legs = tuple(_route_leg(schedule, leg, geometry_cache) for leg in match.legs)
        signature = _variant_signature(feed_id, legs)
        variant_id = _variant_id(signature)
        variants_by_signature.setdefault(
            signature,
            RouteVariant(
                id=variant_id,
                mode=legs[0].mode,
                legs=legs,
            ),
        )
        match_signatures[match.map_match_key] = signature

    ordered_variants = sorted(
        variants_by_signature.items(), key=lambda item: item[1].id
    )
    retained = _retain_variants(
        ordered_variants,
        feed_id=feed_id,
        feed_name=resolved_feed_name,
        journey_id=journey.journey_id,
        journey_name=resolved_journey_name,
        origin=origin,
        destination=destination,
    )
    retained_signatures = {signature for signature, _ in retained}
    variant_by_match_key = {
        match_key: variants_by_signature[signature].id
        for match_key, signature in match_signatures.items()
        if signature in retained_signatures
    }
    variants = tuple(variant for _, variant in retained)
    omitted_variant_count = len(ordered_variants) - len(variants)
    status = _catalog_status(variants, omitted_variant_count)
    revision = _catalog_revision(
        feed_id,
        resolved_feed_name,
        journey.journey_id,
        resolved_journey_name,
        origin,
        destination,
        status,
        variants,
        omitted_variant_count,
    )

    return RouteCatalog(
        version=1,
        journey_id=journey.journey_id,
        feed_id=feed_id,
        feed_name=_bounded_text(resolved_feed_name),
        journey_name=resolved_journey_name,
        origin=origin,
        destination=destination,
        revision=revision,
        status=status,
        variants=variants,
        variant_by_match_key=variant_by_match_key,
        truncated=omitted_variant_count > 0,
        omitted_variant_count=omitted_variant_count,
    )


def serialize_route_catalog(catalog: RouteCatalog, entity_id: str) -> dict[str, object]:
    """Return the v1 WebSocket payload without the private match index."""
    return {
        "version": catalog.version,
        "entity_id": entity_id,
        "revision": catalog.revision,
        "status": catalog.status,
        "attribution": ATTRIBUTION,
        "journey": {
            "name": catalog.journey_name,
            "feed_id": catalog.feed_id,
            "feed_name": catalog.feed_name,
            "origin": {
                "stop_id": catalog.origin.stop_id,
                "name": catalog.origin.name,
            },
            "destination": {
                "stop_ids": list(catalog.destination.stop_ids),
                "name": catalog.destination.name,
            },
        },
        "variants": [_variant_payload(variant) for variant in catalog.variants],
        "truncated": catalog.truncated,
        "omitted_variant_count": catalog.omitted_variant_count,
    }


def _route_leg(
    schedule: GtfsSchedule,
    leg: JourneyLeg,
    geometry_cache: dict[tuple[object, ...], RouteGeometry],
) -> RouteLegMap:
    """Resolve route metadata, physical stops and geometry for one match leg."""
    trip = leg.trip
    route = schedule.routes.get(trip.route_id)
    if route is None:
        line = _bounded_text(trip.route_id)
        mode: RouteMode = "other"
        color = None
    else:
        line = _bounded_text(route.short_name or route.long_name or route.route_id)
        mode = route_type_to_mode(route.route_type)
        color = route.color if _COLOR_PATTERN.fullmatch(route.color or "") else None

    stop_times: tuple[StopTime, ...] = leg.stop_times
    resolved = tuple(
        _resolve_stop(schedule, stop_time.stop_id) for stop_time in stop_times
    )
    physical_stops = tuple(stop for stop, _ in resolved)
    stop_distances = tuple(stop_time.shape_dist_traveled for stop_time in stop_times)
    geometry_key = (
        trip.shape_id,
        tuple(
            (stop.stop_id, stop.latitude, stop.longitude, distance)
            for stop, distance in zip(physical_stops, stop_distances, strict=True)
        ),
    )
    geometry = geometry_cache.get(geometry_key)
    if geometry is None:
        geometry = build_route_geometry(
            schedule.shapes.get(trip.shape_id),
            physical_stops,
            stop_distances,
        )
        geometry_cache[geometry_key] = geometry
    route_stops = tuple(
        _route_stop(stop, coordinate_source) for stop, coordinate_source in resolved
    )
    paths = _bounded_paths(geometry.paths)
    geometry_source: GeometrySource = geometry.source if paths is not None else "none"
    return RouteLegMap(
        route_id=_bounded_text(trip.route_id),
        line=line,
        mode=mode,
        color=color,
        geometry_source=geometry_source,
        paths=paths or (),
        stops=route_stops,
    )


def _resolve_stop(
    schedule: GtfsSchedule, stop_id: str
) -> tuple[Stop, Literal["stop", "parent"] | None]:
    """Resolve a physical stop, using its parent only for absent coordinates."""
    stop = schedule.stop_details.get(stop_id) or schedule.stops.get(stop_id)
    if stop is None:
        return Stop(stop_id, stop_id, "", "", "", ""), None
    if _valid_coordinates(stop.latitude, stop.longitude):
        return stop, "stop"
    if stop.parent_station:
        parent = schedule.stop_details.get(stop.parent_station) or schedule.stops.get(
            stop.parent_station
        )
        if parent and _valid_coordinates(parent.latitude, parent.longitude):
            return (
                Stop(
                    stop.stop_id,
                    stop.name,
                    stop.code,
                    stop.platform,
                    stop.parent_station,
                    stop.location_type,
                    parent.latitude,
                    parent.longitude,
                ),
                "parent",
            )
    return stop, None


def _route_stop(
    stop: Stop, coordinate_source: Literal["stop", "parent"] | None
) -> RouteStop:
    """Create a bounded stop label and valid optional coordinate pair."""
    coordinates = (
        (stop.latitude, stop.longitude)
        if _valid_coordinates(stop.latitude, stop.longitude)
        else None
    )
    return RouteStop(
        stop_id=_bounded_text(stop.stop_id),
        name=_bounded_text(stop.name or stop.stop_id),
        coordinates=coordinates,
        parent_stop_id=_bounded_text(stop.parent_station)
        if stop.parent_station
        else None,
        platform=_bounded_text(stop.platform) if stop.platform else None,
        coordinate_source=coordinate_source if coordinates is not None else None,
    )


def _configured_origin(schedule: GtfsSchedule, journey: Journey) -> CatalogOrigin:
    """Resolve the configured boarding stop label with ID fallback."""
    stop = schedule.stops.get(journey.origin_stop_id) or schedule.stop_details.get(
        journey.origin_stop_id
    )
    return CatalogOrigin(
        _bounded_text(journey.origin_stop_id),
        _bounded_text(stop.name if stop is not None else journey.origin_stop_id),
    )


def _configured_destination(
    schedule: GtfsSchedule, journey: Journey
) -> CatalogDestination:
    """Resolve all destination IDs and the configured place label."""
    stop_ids = journey.all_destination_stop_ids
    stop = schedule.stops.get(journey.destination_stop_id) or schedule.stop_details.get(
        journey.destination_stop_id
    )
    if stop is None:
        stop = next(
            (
                schedule.stop_details.get(stop_id) or schedule.stops.get(stop_id)
                for stop_id in stop_ids
                if stop_id in schedule.stop_details or stop_id in schedule.stops
            ),
            None,
        )
    name = journey.destination_name or (
        stop.name if stop is not None else journey.destination_stop_id
    )
    return CatalogDestination(
        tuple(_bounded_text(stop_id) for stop_id in stop_ids),
        _bounded_text(name),
    )


def _variant_signature(feed_id: str, legs: tuple[RouteLegMap, ...]) -> str:
    """Canonicalize feed, stop order and clipped geometry for deduplication."""
    canonical = {
        "feed_id": feed_id,
        "legs": [
            {
                "route_id": leg.route_id,
                "mode": leg.mode,
                "source": leg.geometry_source,
                "stops": [
                    {
                        "stop_id": stop.stop_id,
                        "coordinates": _canonical_coordinate(stop.coordinates),
                    }
                    for stop in leg.stops
                ],
                "paths": [
                    [_canonical_coordinate(point) for point in path]
                    for path in leg.paths
                ],
            }
            for leg in legs
        ],
    }
    return json.dumps(canonical, sort_keys=True, separators=(",", ":"))


def _variant_id(signature: str) -> str:
    """Return an opaque variant ID stable for equivalent schedule paths."""
    digest = hashlib.sha256(signature.encode("utf-8")).hexdigest()[:20]
    return f"variant-{digest}"


def _retain_variants(
    candidates: list[tuple[str, RouteVariant]],
    *,
    feed_id: str,
    feed_name: str,
    journey_id: str,
    journey_name: str,
    origin: CatalogOrigin,
    destination: CatalogDestination,
) -> list[tuple[str, RouteVariant]]:
    """Apply deterministic variant-count and serialized-size limits."""
    retained: list[tuple[str, RouteVariant]] = []
    total = len(candidates)
    for signature, variant in candidates:
        if len(retained) >= MAX_ROUTE_VARIANTS:
            break
        possible = [*retained, (signature, variant)]
        omitted = total - len(possible)
        payload = _unversioned_payload(
            feed_id,
            feed_name,
            journey_id,
            journey_name,
            origin,
            destination,
            tuple(item[1] for item in possible),
            omitted,
        )
        if len(_json_bytes(payload)) <= MAX_CATALOG_BYTES:
            retained.append((signature, variant))

    while retained:
        omitted = total - len(retained)
        payload = _unversioned_payload(
            feed_id,
            feed_name,
            journey_id,
            journey_name,
            origin,
            destination,
            tuple(item[1] for item in retained),
            omitted,
        )
        if len(_json_bytes(payload)) <= MAX_CATALOG_BYTES:
            break
        retained.pop()
    return retained


def _catalog_status(
    variants: tuple[RouteVariant, ...], omitted_variant_count: int
) -> CatalogStatus:
    """Summarize route path availability without implying missing geometry."""
    has_drawable_path = any(
        path
        for variant in variants
        for leg in variant.legs
        for path in leg.paths
        if len(path) >= 2
    )
    if not has_drawable_path:
        return "unavailable"
    if omitted_variant_count or any(
        leg.geometry_source != "shape" for variant in variants for leg in variant.legs
    ):
        return "partial"
    return "ready"


def _catalog_revision(
    feed_id: str,
    feed_name: str,
    journey_id: str,
    journey_name: str,
    origin: CatalogOrigin,
    destination: CatalogDestination,
    status: CatalogStatus,
    variants: tuple[RouteVariant, ...],
    omitted_variant_count: int,
) -> str:
    """Hash the stable serialized map data without its own revision field."""
    payload = _unversioned_payload(
        feed_id,
        feed_name,
        journey_id,
        journey_name,
        origin,
        destination,
        variants,
        omitted_variant_count,
        status=status,
    )
    digest = hashlib.sha256(_json_bytes(payload)).hexdigest()[:24]
    return f"{feed_id}-{digest}"


def _unversioned_payload(
    feed_id: str,
    feed_name: str,
    journey_id: str,
    journey_name: str,
    origin: CatalogOrigin,
    destination: CatalogDestination,
    variants: tuple[RouteVariant, ...],
    omitted_variant_count: int,
    *,
    status: CatalogStatus = "unavailable",
) -> dict[str, object]:
    """Build the public catalog body for size accounting and revision hashing."""
    return {
        "version": 1,
        "journey_id": journey_id,
        # Reserve realistic upper bounds for the entity ID and revision so
        # retained data stays under the payload budget after serialization.
        "entity_id": f"sensor.{'x' * 255}",
        "revision": "r" * 128,
        "attribution": ATTRIBUTION,
        "status": status,
        "journey": {
            "name": journey_name,
            "feed_id": feed_id,
            "feed_name": feed_name,
            "origin": {"stop_id": origin.stop_id, "name": origin.name},
            "destination": {
                "stop_ids": list(destination.stop_ids),
                "name": destination.name,
            },
        },
        "variants": [_variant_payload(variant) for variant in variants],
        "truncated": omitted_variant_count > 0,
        "omitted_variant_count": omitted_variant_count,
    }


def _variant_payload(variant: RouteVariant) -> dict[str, object]:
    """Serialize one variant with safe optional values omitted."""
    legs = []
    for leg in variant.legs:
        row: dict[str, object] = {
            "route_id": leg.route_id,
            "line": leg.line,
            "mode": leg.mode,
            "geometry_source": leg.geometry_source,
            "paths": [[list(coordinate) for coordinate in path] for path in leg.paths],
            "stops": [_stop_payload(stop) for stop in leg.stops],
        }
        if leg.color:
            row["color"] = leg.color
        legs.append(row)
    return {"id": variant.id, "mode": variant.mode, "legs": legs}


def _stop_payload(stop: RouteStop) -> dict[str, object]:
    """Serialize a physical stop, preserving unavailable coordinates as null."""
    row: dict[str, object] = {
        "stop_id": stop.stop_id,
        "name": stop.name,
        "coordinates": list(stop.coordinates) if stop.coordinates is not None else None,
    }
    if stop.parent_stop_id:
        row["parent_stop_id"] = stop.parent_stop_id
    if stop.platform:
        row["platform"] = stop.platform
    if stop.coordinate_source:
        row["coordinate_source"] = stop.coordinate_source
    return row


def _bounded_paths(
    paths: tuple[tuple[Coordinate, ...], ...],
) -> tuple[tuple[Coordinate, ...], ...] | None:
    """Simplify detailed paths to the leg budget while retaining stop anchors."""
    if sum(len(path) for path in paths) <= MAX_POINTS_PER_LEG:
        return paths
    if len(paths) * 2 > MAX_POINTS_PER_LEG:
        return None
    tolerance = 40.0
    while tolerance <= 2_560:
        simplified_paths = tuple(simplify_polyline(path, tolerance) for path in paths)
        if sum(len(path) for path in simplified_paths) <= MAX_POINTS_PER_LEG:
            return simplified_paths
        tolerance *= 2
    return None


def _canonical_coordinate(
    coordinate: Coordinate | None,
) -> tuple[float, float] | None:
    """Round geographic values to stable precision for equivalent path keys."""
    if coordinate is None:
        return None
    return tuple(
        0.0 if round(value, 6) == 0 else round(value, 6) for value in coordinate
    )


def _valid_coordinates(latitude: float | None, longitude: float | None) -> bool:
    """Return whether both coordinates are finite WGS84 values."""
    return (
        latitude is not None
        and longitude is not None
        and math.isfinite(latitude)
        and math.isfinite(longitude)
        and -90 <= latitude <= 90
        and -180 <= longitude <= 180
    )


def _bounded_text(value: str) -> str:
    """Trim provider labels and keep map responses within a useful size."""
    return value.strip()[:MAX_LABEL_LENGTH]


def _json_bytes(payload: dict[str, object]) -> bytes:
    """Encode deterministically for byte budgets and revision hashes."""
    return json.dumps(
        payload,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
