"""Synthetic tests for journey-scoped GTFS route catalogs."""

from __future__ import annotations

import json
from collections.abc import Mapping
from zoneinfo import ZoneInfo

import pytest

from custom_components.transportnsw_timetables.const import FEEDS
from custom_components.transportnsw_timetables.gtfs import GtfsSchedule
from custom_components.transportnsw_timetables.gtfs_geometry import Coordinate
from custom_components.transportnsw_timetables.gtfs_models import (
    Journey,
    Route,
    ShapePoint,
    Stop,
    StopTime,
    Trip,
)
from custom_components.transportnsw_timetables.gtfs_route_map import (
    CatalogDestination,
    CatalogOrigin,
    MAX_CATALOG_BYTES,
    MAX_POINTS_PER_LEG,
    MAX_ROUTE_VARIANTS,
    RouteLegMap,
    RouteStop,
    RouteVariant,
    _bounded_paths,
    _json_bytes,
    _retain_variants,
    build_route_catalog,
    route_type_to_mode,
    serialize_route_catalog,
)


def test_all_supported_feeds_keep_their_mode_identity() -> None:
    """All seven feed identities produce the expected map modes."""
    feed_modes = {
        "sydneytrains": (2, "train"),
        "metro": (401, "metro"),
        "buses": (700, "bus"),
        "sydneyferries": (4, "ferry"),
        "sydney_lightrail_innerwest": (900, "tram"),
        "sydney_lightrail_cbdandsoutheast": (0, "tram"),
        "parramatta_lightrail": (900, "tram"),
    }

    assert set(feed_modes) == set(FEEDS)
    for feed_id, (route_type, expected_mode) in feed_modes.items():
        schedule = _schedule(
            [Trip(f"trip-{feed_id}", "route", "weekday", "Destination")],
            {"route": Route("route", "LINE", "Long line", route_type, "#123456")},
            {
                f"trip-{feed_id}": [
                    _stop_time(f"trip-{feed_id}", "O", 1),
                    _stop_time(f"trip-{feed_id}", "D", 2),
                ]
            },
            _stops(("O", -33.8, 151.0), ("D", -33.9, 151.1)),
        )

        catalog = schedule.route_catalog(Journey("journey", "O", "D"), feed_id)

        assert len(catalog.variants) == 1
        assert catalog.variants[0].mode == expected_mode
        assert catalog.variants[0].legs[0].mode == expected_mode
        assert catalog.feed_name == FEEDS[feed_id].name
        assert catalog.variants[0].legs[0].color == "#123456"

    assert route_type_to_mode(-1) == "other"
    assert route_type_to_mode(9999) == "other"


def test_same_line_variants_dedupe_equivalent_trips_and_keep_alternate_paths() -> None:
    """Equivalent scheduled trips share an ID while distinct shapes remain."""
    trips = [
        Trip("550-a", "550", "weekday", "Destination", shape_id="shape-a"),
        Trip("550-a-copy", "550", "weekday", "Destination", shape_id="shape-a-copy"),
        Trip("550-b", "550", "weekday", "Destination", shape_id="shape-b"),
        Trip("550-c", "550", "weekday", "Destination", shape_id="shape-c"),
    ]
    rows = {
        trip.trip_id: [
            _stop_time(trip.trip_id, "O", 1),
            _stop_time(trip.trip_id, "M", 2),
            _stop_time(
                trip.trip_id,
                "D2" if trip.trip_id == "550-c" else "D1",
                3,
            ),
        ]
        for trip in trips
    }
    shape_a = (
        ShapePoint(1, -33.8, 151.0),
        ShapePoint(2, -33.82, 151.02),
        ShapePoint(3, -33.85, 151.05),
        ShapePoint(4, -33.88, 151.08),
        ShapePoint(5, -33.9, 151.1),
    )
    shape_b = (
        ShapePoint(1, -33.8, 151.0),
        ShapePoint(2, -33.81, 151.04),
        ShapePoint(3, -33.85, 151.05),
        ShapePoint(4, -33.89, 151.06),
        ShapePoint(5, -33.9, 151.1),
    )
    shape_c = (
        ShapePoint(1, -33.8, 151.0),
        ShapePoint(2, -33.82, 151.02),
        ShapePoint(3, -33.85, 151.05),
        ShapePoint(4, -33.88, 151.08),
        ShapePoint(5, -33.9, 151.1),
    )
    schedule = _schedule(
        trips,
        {"550": Route("550", "550", "", 700, "00B5EF")},
        rows,
        _stops(
            ("O", -33.8, 151.0),
            ("M", -33.85, 151.05),
            ("D1", -33.9, 151.1),
            ("D2", -33.9, 151.1),
        ),
        shapes={
            "shape-a": shape_a,
            "shape-a-copy": shape_a,
            "shape-b": shape_b,
            "shape-c": shape_c,
        },
    )
    journey = Journey("to-destination", "O", "D1", ("D1", "D2"), "Destination place")

    catalog = build_route_catalog(schedule, journey, "buses", "Buses")

    assert len(catalog.variants) == 3
    assert {variant.mode for variant in catalog.variants} == {"bus"}
    assert len(set(catalog.variant_by_match_key.values())) == 3
    assert len(catalog.variant_by_match_key) == 4
    assert catalog.destination.stop_ids == ("D1", "D2")
    assert catalog.destination.name == "Destination place"
    assert {v.legs[0].stops[-1].stop_id for v in catalog.variants} == {"D1", "D2"}
    assert all(v.legs[0].geometry_source == "shape" for v in catalog.variants)
    assert catalog.status == "ready"


def test_geometry_is_built_once_for_shared_shape_and_stop_pattern(monkeypatch) -> None:
    """Trip IDs with the same route geometry share one clipping calculation."""
    import custom_components.transportnsw_timetables.gtfs_route_map as route_map

    calls = 0
    original = route_map.build_route_geometry

    def count_geometry_builds(*args, **kwargs):
        nonlocal calls
        calls += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(route_map, "build_route_geometry", count_geometry_builds)
    trips = [
        Trip(f"trip-{index}", "R", "weekday", "D", shape_id="shape")
        for index in range(4)
    ]
    rows = {
        trip.trip_id: [
            _stop_time(trip.trip_id, "O", 1),
            _stop_time(trip.trip_id, "M", 2),
            _stop_time(trip.trip_id, "D", 3),
        ]
        for trip in trips
    }
    schedule = _schedule(
        trips,
        {"R": Route("R", "R", "Route", 2, "")},
        rows,
        _stops(("O", -33.8, 151.0), ("M", -33.85, 151.05), ("D", -33.9, 151.1)),
        shapes={
            "shape": (
                ShapePoint(1, -33.8, 151.0),
                ShapePoint(2, -33.85, 151.05),
                ShapePoint(3, -33.9, 151.1),
            )
        },
    )

    catalog = schedule.route_catalog(Journey("j", "O", "D"), "sydneytrains")

    assert calls == 1
    assert len(catalog.variant_by_match_key) == 4
    assert len(catalog.variants) == 1


def test_map_keys_are_exact_and_not_serialized() -> None:
    """The private lookup is retained for departure projection only."""
    trip = Trip("trip", "R", "weekday", "D")
    schedule = _schedule(
        [trip],
        {"R": Route("R", "R", "Route", 2, "")},
        {"trip": [_stop_time("trip", "O", 4), _stop_time("trip", "D", 8)]},
        _stops(("O", -33.8, 151.0), ("D", -33.9, 151.1)),
    )
    catalog = schedule.route_catalog(
        Journey("j", "O", "D", journey_name="Epping to Destination"),
        "sydneytrains",
    )
    key = (("trip", 4, 8),)

    assert key in catalog.variant_by_match_key
    payload = serialize_route_catalog(catalog, "sensor.journey")
    assert payload["entity_id"] == "sensor.journey"
    assert payload["journey"] == {
        "name": "Epping to Destination",
        "feed_id": "sydneytrains",
        "feed_name": FEEDS["sydneytrains"].name,
        "origin": {"stop_id": "O", "name": "O"},
        "destination": {"stop_ids": ["D"], "name": "D"},
    }
    assert "variant_by_match_key" not in json.dumps(payload)
    leg = payload["variants"][0]["legs"][0]
    assert leg["route_id"] == "R"
    assert leg["line"] == "R"
    assert leg["mode"] == "train"
    assert leg["geometry_source"] == "stops"
    assert leg["paths"] == [[[-33.8, 151.0], [-33.9, 151.1]]]
    assert leg["stops"] == [
        {
            "stop_id": "O",
            "name": "O",
            "coordinates": [-33.8, 151.0],
            "coordinate_source": "stop",
        },
        {
            "stop_id": "D",
            "name": "D",
            "coordinates": [-33.9, 151.1],
            "coordinate_source": "stop",
        },
    ]


def test_parent_stop_coordinates_are_marked_as_approximate() -> None:
    """A parent location fills only the physical stop's absent coordinate."""
    trip = Trip("trip", "R", "weekday", "D")
    details = _stops(
        ("O", -33.8, 151.0),
        ("PARENT", -33.85, 151.05),
        ("D", -33.9, 151.1),
    )
    details["P"] = Stop("P", "Platform 1", "", "1", "PARENT", "0")
    schedule = _schedule(
        [trip],
        {"R": Route("R", "R", "Route", 2, "")},
        {
            "trip": [
                _stop_time("trip", "O", 1),
                _stop_time("trip", "P", 2),
                _stop_time("trip", "D", 3),
            ]
        },
        details,
    )

    catalog = schedule.route_catalog(Journey("j", "O", "D"), "sydneytrains")

    platform = catalog.variants[0].legs[0].stops[1]
    assert platform.coordinates == (-33.85, 151.05)
    assert platform.parent_stop_id == "PARENT"
    assert platform.platform == "1"
    assert platform.coordinate_source == "parent"


def test_block_continuation_is_one_variant_with_two_physical_legs() -> None:
    """Same-vehicle continuation keeps each route ID, mode and stop sequence."""
    first = Trip("first", "T1", "weekday", "Central", "block")
    second = Trip("second", "T2", "weekday", "Town Hall", "block")
    rows = {
        "first": [
            _stop_time("first", "O", 1, "09:00:00"),
            _stop_time("first", "C", 2, "09:10:00"),
        ],
        "second": [
            _stop_time("second", "C", 1, "09:10:00"),
            _stop_time("second", "D", 2, "09:20:00"),
        ],
    }
    schedule = _schedule(
        [first, second],
        {
            "T1": Route("T1", "T1", "Western", 2, ""),
            "T2": Route("T2", "T2", "Inner West", 2, ""),
        },
        rows,
        _stops(("O", -33.8, 151.0), ("C", -33.85, 151.05), ("D", -33.9, 151.1)),
    )

    catalog = schedule.route_catalog(Journey("j", "O", "D"), "sydneytrains")

    assert len(catalog.variants) == 1
    assert [leg.route_id for leg in catalog.variants[0].legs] == ["T1", "T2"]
    assert [
        tuple(stop.stop_id for stop in leg.stops) for leg in catalog.variants[0].legs
    ] == [
        ("O", "C"),
        ("C", "D"),
    ]
    assert catalog.status == "partial"


def test_variant_and_point_limits_are_deterministic_and_explicit() -> None:
    """Variant cap reports every omitted route and points are bounded whole."""
    stops = (
        RouteStop("O", "Origin", (-33.8, 151.0)),
        RouteStop("D", "Destination", (-33.9, 151.1)),
    )
    candidates = []
    for index in range(MAX_ROUTE_VARIANTS + 3):
        signature = f"signature-{index:02}"
        leg = RouteLegMap(
            route_id=f"R{index}",
            line=f"Line {index}",
            mode="bus",
            color=None,
            geometry_source="stops",
            paths=(((-33.8, 151.0), (-33.9, 151.1)),),
            stops=stops,
        )
        candidates.append((signature, RouteVariant(f"variant-{index}", "bus", (leg,))))

    retained = _retain_variants(
        candidates,
        feed_id="buses",
        feed_name="Buses",
        journey_id="journey",
        journey_name="Destination",
        origin=CatalogOrigin("O", "Origin"),
        destination=CatalogDestination(("D",), "Destination"),
    )
    omitted = len(candidates) - len(retained)
    retained_payload = {
        "variants": [
            {"id": variant.id, "mode": variant.mode, "legs": []}
            for _, variant in retained
        ],
        "truncated": omitted > 0,
        "omitted_variant_count": omitted,
    }

    assert len(retained) == MAX_ROUTE_VARIANTS
    assert omitted == 3
    assert len(_json_bytes(retained_payload)) < MAX_CATALOG_BYTES

    dense_path: tuple[Coordinate, ...] = tuple(
        (-33.8 + (index % 2) * 0.00001, 151.0 + index / 100_000)
        for index in range(MAX_POINTS_PER_LEG + 1)
    )
    bounded = _bounded_paths((dense_path,))
    assert bounded is None or sum(map(len, bounded)) <= MAX_POINTS_PER_LEG


@pytest.mark.parametrize(
    ("route_type", "expected"),
    [(0, "tram"), (1, "metro"), (2, "train"), (3, "bus"), (4, "ferry")],
)
def test_standard_gtfs_mode_types_are_supported(route_type: int, expected: str) -> None:
    assert route_type_to_mode(route_type) == expected


def _schedule(
    trips: list[Trip],
    routes: dict[str, Route],
    trip_rows: Mapping[str, list[StopTime]],
    stops: dict[str, Stop],
    *,
    shapes: Mapping[str, tuple[ShapePoint, ...]] | None = None,
) -> GtfsSchedule:
    """Construct an in-memory schedule that exercises the real matcher."""
    stop_times: dict[str, list[StopTime]] = {}
    for rows in trip_rows.values():
        for row in rows:
            stop_times.setdefault(row.station_id or row.stop_id, []).append(row)
    for rows in stop_times.values():
        rows.sort(key=lambda item: (item.sequence, item.trip_id))
    trips_by_block: dict[tuple[str, str], list[Trip]] = {}
    for trip in trips:
        if trip.block_id:
            trips_by_block.setdefault((trip.service_id, trip.block_id), []).append(trip)
    return GtfsSchedule(
        stops=stops,
        routes=routes,
        trips={trip.trip_id: trip for trip in trips},
        stop_times=stop_times,
        trip_stop_times=dict(trip_rows),
        trips_by_block=trips_by_block,
        calendar={},
        calendar_dates={},
        timezone=ZoneInfo("Australia/Sydney"),
        stop_details=stops,
        shapes=dict(shapes or {}),
    )


def _stop_time(
    trip_id: str,
    stop_id: str,
    sequence: int,
    time: str = "09:00:00",
) -> StopTime:
    return StopTime(trip_id, stop_id, time, sequence, "", time, stop_id)


def _stops(*coordinates: tuple[str, float, float]) -> dict[str, Stop]:
    return {
        stop_id: Stop(stop_id, stop_id, "", "", "", "0", latitude, longitude)
        for stop_id, latitude, longitude in coordinates
    }
