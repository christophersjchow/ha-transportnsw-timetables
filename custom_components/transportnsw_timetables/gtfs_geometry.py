"""Pure geometry helpers for clipping GTFS route shapes to journeys."""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from .gtfs_models import ShapePoint, Stop

Coordinate = tuple[float, float]
GeometrySource = Literal["shape", "stops", "none"]
_EARTH_RADIUS_METRES = 6_371_008.8


@dataclass(frozen=True, slots=True)
class RouteGeometry:
    """One route leg's polylines and their source quality."""

    source: GeometrySource
    paths: tuple[tuple[Coordinate, ...], ...]


def build_route_geometry(
    shape: Sequence[ShapePoint] | None,
    stops: Sequence[Stop],
    stop_distances: Sequence[float | None] | None = None,
    *,
    simplify_tolerance_m: float = 20.0,
    max_snap_distance_m: float = 100.0,
) -> RouteGeometry:
    """Clip a GTFS shape to ordered stop calls, then fall back to stop links."""
    if len(stops) < 2:
        return RouteGeometry("none", ())

    ordered_shape = _validated_shape(shape)
    if ordered_shape is not None:
        distance_path = _clip_by_distance(ordered_shape, stops, stop_distances)
        if distance_path is not None and _endpoints_reconcile(
            distance_path, stops, max_snap_distance_m
        ):
            return RouteGeometry("shape", (distance_path,))

        projected_path = _clip_by_projection(ordered_shape, stops, max_snap_distance_m)
        if projected_path is not None:
            return RouteGeometry("shape", projected_path)

    stop_paths = _paths_through_stops(stops, simplify_tolerance_m)
    return (
        RouteGeometry("stops", stop_paths) if stop_paths else RouteGeometry("none", ())
    )


def _endpoints_reconcile(
    path: Sequence[Coordinate], stops: Sequence[Stop], maximum_distance_m: float
) -> bool:
    """Reject shape distances that place known journey endpoints too far away."""
    if len(path) < 2 or len(stops) < 2:
        return False
    for stop, endpoint in ((stops[0], path[0]), (stops[-1], path[-1])):
        coordinate = _stop_coordinate(stop)
        if coordinate is None:
            continue
        reference_latitude = (coordinate[0] + endpoint[0]) / 2
        projected_stop = _project_to_metres(coordinate, reference_latitude)
        projected_endpoint = _project_to_metres(endpoint, reference_latitude)
        if math.dist(projected_stop, projected_endpoint) > maximum_distance_m:
            return False
    return True


def simplify_polyline(
    points: Sequence[Coordinate], tolerance_m: float = 20.0
) -> tuple[Coordinate, ...]:
    """Simplify a geographic path while retaining its first and last points."""
    if len(points) <= 2 or tolerance_m <= 0:
        return tuple(points)
    if any(not _valid_coordinate(point) for point in points):
        return ()

    latitude = sum(point[0] for point in points) / len(points)
    projected = tuple(_project_to_metres(point, latitude) for point in points)
    tolerance_squared = tolerance_m * tolerance_m
    retained = {0, len(points) - 1}
    pending = [(0, len(points) - 1)]
    while pending:
        start, end = pending.pop()
        maximum_distance = tolerance_squared
        farthest = None
        for index in range(start + 1, end):
            distance = _point_segment_distance_squared(
                projected[index], projected[start], projected[end]
            )
            if distance > maximum_distance:
                maximum_distance = distance
                farthest = index
        if farthest is not None:
            retained.add(farthest)
            pending.extend(((start, farthest), (farthest, end)))
    return tuple(points[index] for index in sorted(retained))


def _validated_shape(
    shape: Sequence[ShapePoint] | None,
) -> tuple[ShapePoint, ...] | None:
    """Check a shape's points and any supplied distance ordering."""
    if shape is None or len(shape) < 2:
        return None
    ordered = tuple(sorted(shape, key=lambda point: point.sequence))
    if len({point.sequence for point in ordered}) != len(ordered):
        return None
    if any(
        point.sequence < 0
        or not _valid_coordinate((point.latitude, point.longitude))
        or (
            point.distance_traveled is not None
            and (
                not math.isfinite(point.distance_traveled)
                or point.distance_traveled < 0
            )
        )
        for point in ordered
    ):
        return None
    distances = [point.distance_traveled for point in ordered]
    present = [distance for distance in distances if distance is not None]
    if any(left >= right for left, right in zip(present, present[1:])):
        return None
    return ordered


def _clip_by_distance(
    shape: tuple[ShapePoint, ...],
    stops: Sequence[Stop],
    stop_distances: Sequence[float | None] | None,
) -> tuple[Coordinate, ...] | None:
    """Use matching GTFS cumulative distances when both tables provide them."""
    shape_distances = [point.distance_traveled for point in shape]
    if (
        stop_distances is None
        or len(stop_distances) != len(stops)
        or any(value is None or not math.isfinite(value) for value in stop_distances)
        or any(value is None for value in shape_distances)
    ):
        return None
    distances = [float(value) for value in stop_distances if value is not None]
    if any(left >= right for left, right in zip(distances, distances[1:])):
        return None
    shape_values = [float(value) for value in shape_distances if value is not None]
    if distances[0] < shape_values[0] or distances[-1] > shape_values[-1]:
        return None

    result: list[Coordinate] = []
    for start_distance, end_distance in zip(distances, distances[1:]):
        targets = {start_distance, end_distance}
        targets.update(
            value for value in shape_values if start_distance < value < end_distance
        )
        coordinates = tuple(
            _coordinate_at_distance(shape, target) for target in sorted(targets)
        )
        if any(point is None for point in coordinates):
            return None
        segment = tuple(point for point in coordinates if point is not None)
        result.extend(
            point
            for point in simplify_polyline(segment)
            if not result or point != result[-1]
        )
    return tuple(result) if len(result) >= 2 else None


def _coordinate_at_distance(
    shape: tuple[ShapePoint, ...], target: float
) -> Coordinate | None:
    """Interpolate a coordinate between the shape points around one distance."""
    first = shape[0]
    first_distance = first.distance_traveled
    if first_distance == target:
        return first.latitude, first.longitude
    for second in shape[1:]:
        second_distance = second.distance_traveled
        if second_distance is None or first_distance is None:
            return None
        if first_distance < target <= second_distance:
            ratio = (target - first_distance) / (second_distance - first_distance)
            return (
                first.latitude + ratio * (second.latitude - first.latitude),
                first.longitude + ratio * (second.longitude - first.longitude),
            )
        first = second
        first_distance = second_distance
    return (first.latitude, first.longitude) if first_distance == target else None


def _clip_by_projection(
    shape: tuple[ShapePoint, ...],
    stops: Sequence[Stop],
    maximum_snap_distance_m: float,
) -> tuple[tuple[Coordinate, ...], ...] | None:
    """Find a unique forward projection for every geolocated stop call."""
    coordinates = tuple(_stop_coordinate(stop) for stop in stops)
    if any(coordinate is None for coordinate in coordinates):
        return None
    valid_coordinates = tuple(
        coordinate for coordinate in coordinates if coordinate is not None
    )
    latitude = sum(point.latitude for point in shape) / len(shape)
    shape_points = tuple(
        _project_to_metres((point.latitude, point.longitude), latitude)
        for point in shape
    )
    projected_stops = tuple(
        _project_to_metres(coordinate, latitude) for coordinate in valid_coordinates
    )
    anchors = _ordered_projections(
        shape_points, projected_stops, maximum_snap_distance_m
    )
    if anchors is None:
        return None
    geographic_anchors = tuple(
        (position, _coordinate_at_position(shape, position)) for position, _ in anchors
    )

    path: list[Coordinate] = []
    for start, end in zip(geographic_anchors, geographic_anchors[1:]):
        segment = _shape_segment(shape, start, end)
        simplified = simplify_polyline(segment)
        path.extend(
            coordinate
            for coordinate in simplified
            if not path or coordinate != path[-1]
        )
    return (tuple(path),) if len(path) >= 2 else None


def _coordinate_at_position(
    shape: tuple[ShapePoint, ...], position: float
) -> Coordinate:
    """Interpolate latitude and longitude at a fractional point index."""
    if position >= len(shape) - 1:
        point = shape[-1]
        return point.latitude, point.longitude
    index = int(position)
    ratio = position - index
    first, second = shape[index], shape[index + 1]
    return (
        first.latitude + ratio * (second.latitude - first.latitude),
        first.longitude + ratio * (second.longitude - first.longitude),
    )


def _ordered_projections(
    shape: tuple[tuple[float, float], ...],
    stops: tuple[tuple[float, float], ...],
    maximum_distance_m: float,
) -> tuple[tuple[float, Coordinate], ...] | None:
    """Select increasing stop projections and reject ambiguous crossings."""
    anchors: list[tuple[float, Coordinate]] = []
    minimum_position = 0.0
    for stop in stops:
        candidates = _projection_candidates(shape, stop, minimum_position)
        if not candidates:
            return None
        candidates.sort(key=lambda candidate: candidate[0])
        distance, position, coordinate = candidates[0]
        if distance > maximum_distance_m:
            return None
        if anchors and position <= anchors[-1][0] + 1e-9:
            return None
        if any(
            abs(candidate[0] - distance) <= 2.0 and abs(candidate[1] - position) > 1.0
            for candidate in candidates[1:]
        ):
            return None
        anchors.append((position, coordinate))
        minimum_position = position + 1e-9
    return tuple(anchors)


def _projection_candidates(
    shape: tuple[tuple[float, float], ...],
    stop: tuple[float, float],
    minimum_position: float,
) -> list[tuple[float, float, Coordinate]]:
    """Project a stop onto each eligible shape segment."""
    candidates = []
    for index, (start, end) in enumerate(zip(shape, shape[1:])):
        first_position = float(index)
        if first_position + 1 < minimum_position:
            continue
        ratio, projected, distance = _project_to_segment(stop, start, end)
        position = index + ratio
        if position >= minimum_position - 1e-9:
            candidates.append((distance, position, projected))
    return candidates


def _project_to_segment(
    point: tuple[float, float],
    start: tuple[float, float],
    end: tuple[float, float],
) -> tuple[float, Coordinate, float]:
    """Return the nearest segment coordinate, fraction and distance in metres."""
    latitude = (point[0] + start[0] + end[0]) / 3
    projected_point = _project_to_metres(point, latitude)
    projected_start = _project_to_metres(start, latitude)
    projected_end = _project_to_metres(end, latitude)
    dx = projected_end[0] - projected_start[0]
    dy = projected_end[1] - projected_start[1]
    length_squared = dx * dx + dy * dy
    ratio = (
        0.0
        if length_squared == 0
        else (
            (projected_point[0] - projected_start[0]) * dx
            + (projected_point[1] - projected_start[1]) * dy
        )
        / length_squared
    )
    ratio = min(1.0, max(0.0, ratio))
    projected = (
        start[0] + ratio * (end[0] - start[0]),
        start[1] + ratio * (end[1] - start[1]),
    )
    closest = _project_to_metres(projected, latitude)
    distance = math.hypot(
        projected_point[0] - closest[0], projected_point[1] - closest[1]
    )
    return ratio, projected, distance


def _shape_segment(
    shape: tuple[ShapePoint, ...],
    start: tuple[float, Coordinate],
    end: tuple[float, Coordinate],
) -> tuple[Coordinate, ...]:
    """Extract one stop-to-stop polyline while preserving both stop anchors."""
    points = [start[1]]
    for index, point in enumerate(shape[1:], start=1):
        position = float(index)
        if start[0] < position < end[0]:
            points.append((point.latitude, point.longitude))
    points.append(end[1])
    return tuple(points)


def _paths_through_stops(
    stops: Sequence[Stop], tolerance_m: float
) -> tuple[tuple[Coordinate, ...], ...]:
    """Build separate schematic stop paths across gaps in available locations."""
    paths: list[tuple[Coordinate, ...]] = []
    segment: list[Coordinate] = []
    for stop in stops:
        coordinate = _stop_coordinate(stop)
        if coordinate is None:
            if len(segment) >= 2:
                paths.append(simplify_polyline(segment, tolerance_m))
            segment = []
            continue
        segment.append(coordinate)
    if len(segment) >= 2:
        paths.append(simplify_polyline(segment, tolerance_m))
    return tuple(path for path in paths if len(path) >= 2)


def _stop_coordinate(stop: Stop) -> Coordinate | None:
    """Return a valid paired stop coordinate."""
    if stop.latitude is None or stop.longitude is None:
        return None
    coordinate = (stop.latitude, stop.longitude)
    return coordinate if _valid_coordinate(coordinate) else None


def _valid_coordinate(coordinate: Coordinate) -> bool:
    """Check latitude and longitude bounds and finite representation."""
    latitude, longitude = coordinate
    return (
        math.isfinite(latitude)
        and math.isfinite(longitude)
        and -90 <= latitude <= 90
        and -180 <= longitude <= 180
    )


def _project_to_metres(
    coordinate: Coordinate, reference_latitude: float
) -> tuple[float, float]:
    """Project nearby geographic points to local equirectangular metres."""
    latitude, longitude = coordinate
    x = (
        math.radians(longitude)
        * _EARTH_RADIUS_METRES
        * math.cos(math.radians(reference_latitude))
    )
    y = math.radians(latitude) * _EARTH_RADIUS_METRES
    return x, y


def _point_segment_distance_squared(
    point: tuple[float, float],
    start: tuple[float, float],
    end: tuple[float, float],
) -> float:
    """Return the squared distance from a point to a projected segment."""
    dx = end[0] - start[0]
    dy = end[1] - start[1]
    length_squared = dx * dx + dy * dy
    ratio = (
        0.0
        if length_squared == 0
        else ((point[0] - start[0]) * dx + (point[1] - start[1]) * dy) / length_squared
    )
    ratio = min(1.0, max(0.0, ratio))
    closest_x = start[0] + ratio * dx
    closest_y = start[1] + ratio * dy
    return (point[0] - closest_x) ** 2 + (point[1] - closest_y) ** 2
