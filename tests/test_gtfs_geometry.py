"""Synthetic tests for GTFS map locations, shapes and clipped paths."""

from __future__ import annotations

import csv
import io
import math
import zipfile
from collections.abc import Sequence

from custom_components.transportnsw_timetables.gtfs_archive import _stop
from custom_components.transportnsw_timetables.gtfs_geometry import (
    RouteGeometry,
    build_route_geometry,
    simplify_polyline,
)
from custom_components.transportnsw_timetables.gtfs_models import ShapePoint, Stop
from custom_components.transportnsw_timetables.gtfs_schedule_loader import load_schedule


def test_stop_coordinates_require_a_valid_complete_pair() -> None:
    """Missing or out-of-range coordinates do not create map locations."""
    stop = _stop(
        {
            "stop_id": "O",
            "stop_name": "Origin",
            "stop_lat": "-33.8",
            "stop_lon": "151.2",
        }
    )
    assert stop is not None
    assert (stop.latitude, stop.longitude) == (-33.8, 151.2)

    for latitude, longitude in (("-33.8", ""), ("nan", "151.2"), ("91", "151.2")):
        invalid = _stop(
            {
                "stop_id": "O",
                "stop_name": "Origin",
                "stop_lat": latitude,
                "stop_lon": longitude,
            }
        )
        assert invalid is not None
        assert (invalid.latitude, invalid.longitude) == (None, None)


def test_schedule_loader_keeps_referenced_stops_and_sorts_shapes() -> None:
    """Loaded map details include trip stops and provider shape order."""
    parsed = load_schedule(_map_bundle(), {"O", "D"})

    assert set(parsed.stop_details) == {"O", "M", "D"}
    assert parsed.stop_details["M"].name == "Middle stop"
    assert parsed.trips["trip"].shape_id == "shape-1"
    assert [point.sequence for point in parsed.shapes["shape-1"]] == [1, 2, 3]
    assert parsed.shapes["shape-1"][1].distance_traveled == 100.0
    assert [row.shape_dist_traveled for row in parsed.trip_stop_times["trip"]] == [
        0.0,
        100.0,
        200.0,
    ]


def test_invalid_optional_shape_does_not_reject_schedule() -> None:
    """A malformed map-only shape falls back without losing schedule rows."""
    parsed = load_schedule(_map_bundle(invalid_shape=True), {"O", "D"})

    assert parsed.shapes == {}
    assert [stop_time.stop_id for stop_time in parsed.trip_stop_times["trip"]] == [
        "O",
        "M",
        "D",
    ]


def test_missing_or_ambiguous_shapes_member_does_not_reject_schedule() -> None:
    """An absent or duplicate optional shape table leaves departure input valid."""
    missing = load_schedule(_map_bundle(include_shapes=False), {"O", "D"})
    duplicate = load_schedule(_map_bundle(duplicate_shapes_member=True), {"O", "D"})

    assert missing.shapes == {}
    assert duplicate.shapes == {}
    assert missing.trips["trip"].shape_id == "shape-1"


def test_distance_clipping_uses_stop_shape_distances_and_keeps_endpoints() -> None:
    """Shape distance metadata clips a route to its interior journey segment."""
    shape = (
        ShapePoint(1, -33.7, 151.0, 0),
        ShapePoint(2, -33.8, 151.1, 100),
        ShapePoint(3, -33.9, 151.2, 200),
        ShapePoint(4, -34.0, 151.3, 300),
    )
    stops = (
        _stop_at("O", -33.75, 151.05),
        _stop_at("M", -33.825, 151.125),
        _stop_at("D", -33.95, 151.25),
    )

    geometry = build_route_geometry(shape, stops, (50, 125, 250))

    assert geometry.source == "shape"
    _assert_points_close(
        geometry.paths,
        (((-33.75, 151.05), (-33.825, 151.125), (-33.95, 151.25)),),
    )


def test_distance_clipping_rejects_endpoints_that_do_not_match_stops() -> None:
    """Mismatched distance units fall back to the ordered stop projection."""
    shape = (
        ShapePoint(1, -33.7, 151.0, 0),
        ShapePoint(2, -33.8, 151.1, 100),
        ShapePoint(3, -33.9, 151.2, 200),
        ShapePoint(4, -34.0, 151.3, 300),
    )
    stops = (
        _stop_at("O", -33.75, 151.05),
        _stop_at("M", -33.825, 151.125),
        _stop_at("D", -33.95, 151.25),
    )

    geometry = build_route_geometry(shape, stops, (0, 100, 200))

    assert geometry.source == "shape"
    _assert_points_close(
        geometry.paths,
        (((-33.75, 151.05), (-33.825, 151.125), (-33.95, 151.25)),),
    )


def test_shape_projection_clips_between_ordered_stops() -> None:
    """Without distance fields, shape matching follows stop call order."""
    shape = (
        ShapePoint(1, -33.7, 151.0),
        ShapePoint(2, -33.8, 151.1),
        ShapePoint(3, -33.9, 151.2),
        ShapePoint(4, -34.0, 151.3),
    )
    stops = (
        _stop_at("O", -33.75, 151.05),
        _stop_at("M", -33.85, 151.15),
        _stop_at("D", -33.95, 151.25),
    )

    geometry = build_route_geometry(shape, stops)

    assert geometry.source == "shape"
    _assert_points_close(
        geometry.paths,
        (((-33.75, 151.05), (-33.85, 151.15), (-33.95, 151.25)),),
    )


def test_ambiguous_loop_uses_ordered_schematic_stop_path() -> None:
    """A repeated coordinate on a loop is not guessed from nearest distance."""
    shape = (
        ShapePoint(1, 0, 0),
        ShapePoint(2, 0, 1),
        ShapePoint(3, 1, 1),
        ShapePoint(4, 1, 0),
        ShapePoint(5, 0, 0),
    )
    stops = (_stop_at("O", 0, 0), _stop_at("D", 0, 1))

    geometry = build_route_geometry(shape, stops, max_snap_distance_m=1000)

    assert geometry == RouteGeometry("stops", (((0, 0), (0, 1)),))


def test_missing_stop_coordinates_split_schematic_path() -> None:
    """Unavailable intermediate locations do not produce invented segments."""
    stops = (
        _stop_at("O", -33.8, 151.0),
        Stop("M", "Missing", "", "", "", "0"),
        _stop_at("D", -33.9, 151.1),
    )

    assert build_route_geometry(None, stops) == RouteGeometry("none", ())


def test_missing_stop_splits_two_schematic_segments() -> None:
    """Known adjacent calls remain drawable on each side of a location gap."""
    stops = (
        _stop_at("O", -33.8, 151.0),
        _stop_at("M1", -33.81, 151.01),
        Stop("M2", "Missing", "", "", "", "0"),
        _stop_at("M3", -33.82, 151.02),
        _stop_at("D", -33.83, 151.03),
    )

    geometry = build_route_geometry(None, stops)

    assert geometry.source == "stops"
    assert geometry.paths == (
        ((-33.8, 151.0), (-33.81, 151.01)),
        ((-33.82, 151.02), (-33.83, 151.03)),
    )


def test_invalid_shape_and_remote_stop_use_schematic_fallback() -> None:
    """Bad alignments are not forced to nearby calls outside the snap limit."""
    invalid_shape = (
        ShapePoint(1, -33.7, 151.0),
        ShapePoint(1, -33.8, 151.1),
        ShapePoint(3, -33.9, 151.2),
    )
    shape = (ShapePoint(1, -33.7, 151.0), ShapePoint(2, -33.9, 151.2))
    stops = (_stop_at("O", -33.7, 151.0), _stop_at("D", -33.9, 151.2))
    remote_stops = (
        _stop_at("O", -32.0, 150.0),
        _stop_at("D", -31.0, 151.0),
    )

    assert build_route_geometry(invalid_shape, stops).source == "stops"
    assert build_route_geometry(shape, remote_stops).source == "stops"


def test_simplify_polyline_preserves_endpoints_and_rejects_bad_coordinates() -> None:
    """Straight paths shrink and malformed point lists cannot enter output."""
    assert simplify_polyline(((0, 0), (0, 0.001), (0, 0.002))) == ((0, 0), (0, 0.002))
    assert simplify_polyline(((0, 0), (math.nan, 0), (1, 1))) == ()
    assert simplify_polyline(((0, 0), (1, 1)), tolerance_m=0) == ((0, 0), (1, 1))


def _stop_at(stop_id: str, latitude: float, longitude: float) -> Stop:
    """Create one synthetic geolocated stop."""
    return Stop(stop_id, stop_id, "", "", "", "0", latitude, longitude)


def _assert_points_close(
    actual: Sequence[Sequence[tuple[float, float]]],
    expected: Sequence[Sequence[tuple[float, float]]],
) -> None:
    """Compare simplified coordinate paths within floating-point tolerance."""
    assert len(actual) == len(expected)
    for actual_path, expected_path in zip(actual, expected, strict=True):
        assert len(actual_path) == len(expected_path)
        for actual_point, expected_point in zip(
            actual_path, expected_path, strict=True
        ):
            assert all(
                math.isclose(actual_value, expected_value, abs_tol=1e-9)
                for actual_value, expected_value in zip(
                    actual_point, expected_point, strict=True
                )
            )


def _map_bundle(
    *,
    invalid_shape: bool = False,
    include_shapes: bool = True,
    duplicate_shapes_member: bool = False,
) -> bytes:
    """Create a minimal valid GTFS archive with one referenced shape."""
    tables = {
        "stops.txt": [
            {
                "stop_id": "O",
                "stop_name": "Origin",
                "stop_lat": "-33.7",
                "stop_lon": "151",
            },
            {
                "stop_id": "M",
                "stop_name": "Middle stop",
                "stop_lat": "-33.8",
                "stop_lon": "151.1",
            },
            {
                "stop_id": "D",
                "stop_name": "Destination",
                "stop_lat": "-33.9",
                "stop_lon": "151.2",
            },
        ],
        "routes.txt": [{"route_id": "R", "route_type": "700"}],
        "trips.txt": [
            {
                "route_id": "R",
                "service_id": "WEEK",
                "trip_id": "trip",
                "shape_id": "shape-1",
            }
        ],
        "stop_times.txt": [
            {
                "trip_id": "trip",
                "stop_id": "O",
                "stop_sequence": "1",
                "arrival_time": "09:00:00",
                "departure_time": "09:00:00",
                "shape_dist_traveled": "0",
            },
            {
                "trip_id": "trip",
                "stop_id": "M",
                "stop_sequence": "2",
                "arrival_time": "09:05:00",
                "departure_time": "09:05:00",
                "shape_dist_traveled": "100",
            },
            {
                "trip_id": "trip",
                "stop_id": "D",
                "stop_sequence": "3",
                "arrival_time": "09:10:00",
                "departure_time": "09:10:00",
                "shape_dist_traveled": "200",
            },
        ],
        "calendar.txt": [
            {
                "service_id": "WEEK",
                "monday": "1",
                "tuesday": "1",
                "wednesday": "1",
                "thursday": "1",
                "friday": "1",
                "saturday": "1",
                "sunday": "1",
                "start_date": "20261201",
                "end_date": "20270131",
            }
        ],
    }
    if invalid_shape:
        tables["shapes.txt"] = [
            {
                "shape_id": "shape-1",
                "shape_pt_lat": "91",
                "shape_pt_lon": "151",
                "shape_pt_sequence": "1",
            },
            {
                "shape_id": "shape-1",
                "shape_pt_lat": "-33.9",
                "shape_pt_lon": "151.2",
                "shape_pt_sequence": "2",
            },
        ]
    else:
        tables["shapes.txt"] = [
            {
                "shape_id": "shape-1",
                "shape_pt_lat": "-33.9",
                "shape_pt_lon": "151.2",
                "shape_pt_sequence": "3",
                "shape_dist_traveled": "200",
            },
            {
                "shape_id": "shape-1",
                "shape_pt_lat": "-33.7",
                "shape_pt_lon": "151",
                "shape_pt_sequence": "1",
                "shape_dist_traveled": "0",
            },
            {
                "shape_id": "shape-1",
                "shape_pt_lat": "-33.8",
                "shape_pt_lon": "151.1",
                "shape_pt_sequence": "2",
                "shape_dist_traveled": "100",
            },
        ]

    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for filename, rows in tables.items():
            if filename == "shapes.txt" and not include_shapes:
                continue
            table = io.StringIO(newline="")
            writer = csv.DictWriter(table, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)
            archive.writestr(f"feed/{filename}", table.getvalue())
            if filename == "shapes.txt" and duplicate_shapes_member:
                archive.writestr("backup/shapes.txt", table.getvalue())
    return output.getvalue()
