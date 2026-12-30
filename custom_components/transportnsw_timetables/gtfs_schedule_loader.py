"""Load selected GTFS schedule rows from a validated archive."""

from __future__ import annotations

import csv
from dataclasses import dataclass
from datetime import date, datetime
import io
import math
import zipfile
import zlib

from .gtfs_archive import (
    GtfsArchiveError,
    _GTFS_HEADERS,
    _calendar_row,
    _cell,
    _feed_timezone,
    _read_stops,
    _rows,
    _table_member,
    _validated_stop_time_values,
)
from .gtfs_models import ParsedGtfsSchedule, Route, ShapePoint, Stop, StopTime, Trip

MAX_SHAPE_IDS = 5_000
MAX_SHAPE_MEMBER_BYTES = 256 * 1024 * 1024
MAX_SHAPE_POINTS_PER_ID = 50_000
MAX_SHAPE_POINTS_TOTAL = 500_000
MAX_SHAPE_ROWS = 2_000_000


@dataclass(frozen=True, slots=True)
class _SelectedStops:
    """Station lookup data needed by the selected-stop loading phases."""

    stops: dict[str, Stop]
    stop_lookup: dict[str, Stop]
    missing_stop_ids: frozenset[str]
    stop_to_station: dict[str, str]


@dataclass(frozen=True, slots=True)
class _LoadedTrips:
    """Trips referenced by selected endpoints or their vehicle blocks."""

    trips: dict[str, Trip]
    route_ids: set[str]
    service_ids: set[str]


def load_schedule(bundle: bytes, selected_stop_ids: set[str]) -> ParsedGtfsSchedule:
    """Parse one archive and return schedule data for selected stations."""
    if not selected_stop_ids:
        raise ValueError("At least one station must be selected")

    try:
        with zipfile.ZipFile(io.BytesIO(bundle)) as archive:
            calendar_member = _table_member(archive, "calendar.txt")
            calendar_dates_member = _table_member(archive, "calendar_dates.txt")
            if calendar_member is None and calendar_dates_member is None:
                raise GtfsArchiveError(
                    "The timetable archive has no supported calendar table"
                )

            timezone = _feed_timezone(archive)
            selected_stops = _load_selected_stops(archive, selected_stop_ids)
            endpoint_trip_ids = _load_endpoint_trip_ids(
                archive, selected_stop_ids, selected_stops
            )
            endpoint_trips, endpoint_blocks = _load_endpoint_trips(
                archive, endpoint_trip_ids
            )
            loaded_trips = _load_referenced_trips(
                archive,
                endpoint_trip_ids,
                endpoint_trips,
                endpoint_blocks,
            )
            stop_times, trip_stop_times = _load_stop_times(
                archive,
                selected_stop_ids,
                selected_stops,
                loaded_trips.trips,
            )
            trips_by_block = _group_trips_by_block(loaded_trips.trips)
            routes = _load_routes(archive, loaded_trips.route_ids)
            shapes = _load_shapes(
                archive,
                {
                    trip.shape_id
                    for trip in loaded_trips.trips.values()
                    if trip.shape_id
                },
            )
            calendar, calendar_dates = _load_calendars(
                archive,
                calendar_member is not None,
                calendar_dates_member is not None,
                loaded_trips.service_ids,
            )
    except (
        zipfile.BadZipFile,
        csv.Error,
        UnicodeDecodeError,
        KeyError,
        TypeError,
        ValueError,
        OSError,
        EOFError,
        RuntimeError,
        zlib.error,
    ) as err:
        if isinstance(err, GtfsArchiveError):
            raise
        raise GtfsArchiveError("The timetable archive is malformed") from err

    return ParsedGtfsSchedule(
        stops=selected_stops.stops,
        routes=routes,
        trips=loaded_trips.trips,
        stop_times=stop_times,
        trip_stop_times=trip_stop_times,
        trips_by_block=trips_by_block,
        calendar=calendar,
        calendar_dates=calendar_dates,
        timezone=timezone,
        missing_stop_ids=selected_stops.missing_stop_ids,
        stop_details=_map_stop_details(selected_stops, trip_stop_times),
        shapes=shapes,
    )


def _load_selected_stops(
    archive: zipfile.ZipFile, selected_stop_ids: set[str]
) -> _SelectedStops:
    """Select stations and prepare a source-stop to station mapping."""
    all_stops = _read_stops(archive, required_stop_ids=selected_stop_ids)
    if not all_stops:
        raise GtfsArchiveError("The timetable archive has no usable stops")

    stop_lookup = {stop.stop_id: stop for stop in all_stops}
    stops = {
        stop.stop_id: stop
        for stop in all_stops
        if stop.stop_id in selected_stop_ids
        and (stop.location_type == "1" or not stop.parent_station)
    }
    missing_stop_ids = selected_stop_ids.difference(stop_lookup)
    stop_to_station = {
        stop.stop_id: stop.parent_station or stop.stop_id for stop in all_stops
    }
    return _SelectedStops(
        stops=stops,
        stop_lookup=stop_lookup,
        missing_stop_ids=frozenset(missing_stop_ids),
        stop_to_station=stop_to_station,
    )


def _load_endpoint_trip_ids(
    archive: zipfile.ZipFile,
    selected_stop_ids: set[str],
    selected_stops: _SelectedStops,
) -> set[str]:
    """Find trips that touch a selected station or its platform rows."""
    endpoint_trip_ids: set[str] = set()
    stop_time_row_count = 0
    for row in _rows(
        archive,
        "stop_times.txt",
        required=True,
        headers=_GTFS_HEADERS["stop_times.txt"],
    ):
        stop_time_row_count += 1
        source_stop_id = _cell(row, "stop_id")
        station_id = selected_stops.stop_to_station.get(source_stop_id)
        trip_id = _cell(row, "trip_id")
        if station_id not in selected_stop_ids:
            continue
        if source_stop_id not in selected_stops.stop_lookup or not trip_id:
            raise GtfsArchiveError(
                "The timetable archive has an incomplete selected stop time"
            )
        # Validate this row in _load_stop_times after all endpoint and block
        # continuation trip IDs are known, so selected rows are parsed once.
        endpoint_trip_ids.add(trip_id)
    if not stop_time_row_count:
        raise GtfsArchiveError("The timetable archive has no stop-time rows")
    return endpoint_trip_ids


def _load_endpoint_trips(
    archive: zipfile.ZipFile, endpoint_trip_ids: set[str]
) -> tuple[dict[str, Trip], set[tuple[str, str]]]:
    """Read selected endpoint trips and identify their block continuations."""
    endpoint_blocks: set[tuple[str, str]] = set()
    endpoint_trips: dict[str, Trip] = {}
    trip_row_count = 0
    for row in _rows(
        archive,
        "trips.txt",
        required=True,
        headers=_GTFS_HEADERS["trips.txt"],
    ):
        trip_row_count += 1
        trip_id = _cell(row, "trip_id")
        if trip_id not in endpoint_trip_ids:
            continue
        route_id = _cell(row, "route_id")
        service_id = _cell(row, "service_id")
        if not route_id or not service_id:
            raise GtfsArchiveError(
                "The timetable archive has an incomplete selected trip"
            )
        if trip_id in endpoint_trips:
            raise GtfsArchiveError(
                "The timetable archive has duplicate selected trip IDs"
            )
        trip = Trip(
            trip_id=trip_id,
            route_id=route_id,
            service_id=service_id,
            headsign=_cell(row, "trip_headsign"),
            block_id=_cell(row, "block_id"),
            shape_id=_cell(row, "shape_id"),
        )
        endpoint_trips[trip_id] = trip
        if trip.block_id:
            endpoint_blocks.add((trip.service_id, trip.block_id))
    if not trip_row_count:
        raise GtfsArchiveError("The timetable archive has no trip rows")
    if endpoint_trip_ids.difference(endpoint_trips):
        raise GtfsArchiveError("The timetable archive has stop times for missing trips")
    return endpoint_trips, endpoint_blocks


def _load_referenced_trips(
    archive: zipfile.ZipFile,
    endpoint_trip_ids: set[str],
    endpoint_trips: dict[str, Trip],
    endpoint_blocks: set[tuple[str, str]],
) -> _LoadedTrips:
    """Include endpoint trips and matching block continuations."""
    trips: dict[str, Trip] = {}
    route_ids: set[str] = set()
    service_ids: set[str] = set()
    for row in _rows(
        archive,
        "trips.txt",
        required=True,
        headers=_GTFS_HEADERS["trips.txt"],
    ):
        trip_id = _cell(row, "trip_id")
        service_id = _cell(row, "service_id")
        block_id = _cell(row, "block_id")
        if trip_id not in endpoint_trip_ids and (
            not block_id or (service_id, block_id) not in endpoint_blocks
        ):
            continue
        route_id = _cell(row, "route_id")
        if not trip_id or not route_id or not service_id:
            raise GtfsArchiveError(
                "The timetable archive has an incomplete referenced trip"
            )
        trip = endpoint_trips.get(trip_id) or Trip(
            trip_id=trip_id,
            route_id=route_id,
            service_id=service_id,
            headsign=_cell(row, "trip_headsign"),
            block_id=block_id,
            shape_id=_cell(row, "shape_id"),
        )
        if trip_id in trips:
            raise GtfsArchiveError(
                "The timetable archive has duplicate referenced trip IDs"
            )
        trips[trip_id] = trip
        route_ids.add(trip.route_id)
        service_ids.add(trip.service_id)
    return _LoadedTrips(trips, route_ids, service_ids)


def _load_stop_times(
    archive: zipfile.ZipFile,
    selected_stop_ids: set[str],
    selected_stops: _SelectedStops,
    trips: dict[str, Trip],
) -> tuple[dict[str, list[StopTime]], dict[str, list[StopTime]]]:
    """Load selected and continuation trip stop rows and validate their edges."""
    stop_times: dict[str, list[StopTime]] = {
        stop_id: [] for stop_id in selected_stop_ids
    }
    trip_stop_times: dict[str, list[StopTime]] = {trip_id: [] for trip_id in trips}
    trip_time_boundaries: dict[
        str, tuple[tuple[int, str, str], tuple[int, str, str]]
    ] = {}
    trip_stop_sequences: dict[str, set[int]] = {}
    for row in _rows(
        archive,
        "stop_times.txt",
        required=True,
        headers=_GTFS_HEADERS["stop_times.txt"],
    ):
        trip_id = _cell(row, "trip_id")
        if trip_id not in trips:
            continue
        sequence, arrival_time, departure_time = _validated_stop_time_values(row)
        _record_stop_time_boundary(
            trip_id,
            sequence,
            arrival_time,
            departure_time,
            trip_stop_sequences,
            trip_time_boundaries,
        )
        source_stop_id = _cell(row, "stop_id")
        source_stop = selected_stops.stop_lookup.get(source_stop_id)
        station_id = selected_stops.stop_to_station.get(source_stop_id)
        if source_stop_id in selected_stops.missing_stop_ids:
            # The feed can briefly retain rows for a retired selected stop.
            continue
        if source_stop is None or station_id is None:
            raise GtfsArchiveError(
                "The timetable archive has a stop time for a missing stop"
            )
        stop_time = StopTime(
            trip_id=trip_id,
            stop_id=source_stop_id,
            departure_time=departure_time or arrival_time,
            sequence=sequence,
            platform=source_stop.platform,
            arrival_time=arrival_time or departure_time,
            station_id=station_id,
            shape_dist_traveled=_optional_distance(row),
        )
        trip_stop_times[trip_id].append(stop_time)
        if station_id in selected_stop_ids:
            stop_times[station_id].append(stop_time)

    _sort_and_validate_stop_times(stop_times, trip_stop_times, trip_time_boundaries)
    return stop_times, trip_stop_times


def _record_stop_time_boundary(
    trip_id: str,
    sequence: int,
    arrival_time: str,
    departure_time: str,
    trip_stop_sequences: dict[str, set[int]],
    trip_time_boundaries: dict[str, tuple[tuple[int, str, str], tuple[int, str, str]]],
) -> None:
    """Reject duplicate sequences and track raw first/last trip times."""
    stop_sequences = trip_stop_sequences.setdefault(trip_id, set())
    if sequence in stop_sequences:
        raise GtfsArchiveError(
            "The timetable archive has duplicate stop sequences for a trip"
        )
    stop_sequences.add(sequence)
    boundary = (sequence, arrival_time, departure_time)
    current = trip_time_boundaries.get(trip_id)
    if current is None:
        trip_time_boundaries[trip_id] = (boundary, boundary)
        return
    first, last = current
    trip_time_boundaries[trip_id] = (
        boundary if sequence < first[0] else first,
        boundary if sequence > last[0] else last,
    )


def _sort_and_validate_stop_times(
    stop_times: dict[str, list[StopTime]],
    trip_stop_times: dict[str, list[StopTime]],
    trip_time_boundaries: dict[str, tuple[tuple[int, str, str], tuple[int, str, str]]],
) -> None:
    """Sort rows and validate required raw endpoint times."""
    for trip_id, rows in trip_stop_times.items():
        rows.sort(key=lambda item: item.sequence)
        boundaries = trip_time_boundaries.get(trip_id)
        if boundaries is not None and any(
            not arrival_time or not departure_time
            for _, arrival_time, departure_time in boundaries
        ):
            raise GtfsArchiveError(
                "The timetable archive has a trip with missing required endpoint times"
            )
    for rows in stop_times.values():
        rows.sort(key=lambda item: item.sequence)


def _group_trips_by_block(trips: dict[str, Trip]) -> dict[tuple[str, str], list[Trip]]:
    """Index trips sharing a service and vehicle block."""
    trips_by_block: dict[tuple[str, str], list[Trip]] = {}
    for trip in trips.values():
        if trip.block_id:
            trips_by_block.setdefault((trip.service_id, trip.block_id), []).append(trip)
    return trips_by_block


def _map_stop_details(
    selected_stops: _SelectedStops,
    trip_stop_times: dict[str, list[StopTime]],
) -> dict[str, Stop]:
    """Retain referenced physical stops and their configured station parents."""
    stop_ids = {
        stop_time.stop_id
        for stop_times in trip_stop_times.values()
        for stop_time in stop_times
    }
    stop_ids.update(selected_stops.stops)
    for stop_id in tuple(stop_ids):
        stop = selected_stops.stop_lookup.get(stop_id)
        if stop is not None and stop.parent_station:
            stop_ids.add(stop.parent_station)
    return {
        stop_id: selected_stops.stop_lookup[stop_id]
        for stop_id in stop_ids
        if stop_id in selected_stops.stop_lookup
    }


def _optional_distance(row: dict[str, str]) -> float | None:
    """Parse a non-negative stop-shape distance while tolerating absent data."""
    value = _cell(row, "shape_dist_traveled")
    if not value:
        return None
    try:
        distance = float(value)
    except ValueError:
        return None
    return distance if math.isfinite(distance) and distance >= 0 else None


def _discard_invalid_shape(
    shape_id: str,
    points_by_shape: dict[str, list[ShapePoint]],
    sequences_by_shape: dict[str, set[int]],
    invalid_shapes: set[str],
) -> int:
    """Remove a shape whose sequence cannot be trusted and adjust the point count."""
    invalid_shapes.add(shape_id)
    removed = len(points_by_shape.pop(shape_id, ()))
    sequences_by_shape.pop(shape_id, None)
    return -removed


def _add_shape_point(
    row: dict[str, str],
    selected_shape_ids: set[str],
    points_by_shape: dict[str, list[ShapePoint]],
    sequences_by_shape: dict[str, set[int]],
    invalid_shapes: set[str],
) -> int:
    """Add one valid selected shape point or invalidate its shape."""
    shape_id = _cell(row, "shape_id")
    if shape_id not in selected_shape_ids or shape_id in invalid_shapes:
        return 0

    point = _shape_point(row)
    if point is None:
        return _discard_invalid_shape(
            shape_id, points_by_shape, sequences_by_shape, invalid_shapes
        )

    sequences = sequences_by_shape.setdefault(shape_id, set())
    if point.sequence in sequences:
        return _discard_invalid_shape(
            shape_id, points_by_shape, sequences_by_shape, invalid_shapes
        )

    points = points_by_shape.setdefault(shape_id, [])
    if len(points) >= MAX_SHAPE_POINTS_PER_ID:
        return _discard_invalid_shape(
            shape_id, points_by_shape, sequences_by_shape, invalid_shapes
        )

    sequences.add(point.sequence)
    points.append(point)
    return 1


def _load_shapes(
    archive: zipfile.ZipFile, selected_shape_ids: set[str]
) -> dict[str, tuple[ShapePoint, ...]]:
    """Load a bounded set of valid shapes without making them required data."""
    if not selected_shape_ids or len(selected_shape_ids) > MAX_SHAPE_IDS:
        return {}

    try:
        member = _table_member(archive, "shapes.txt")
        if member is None or archive.getinfo(member).file_size > MAX_SHAPE_MEMBER_BYTES:
            return {}
        points_by_shape: dict[str, list[ShapePoint]] = {}
        sequences_by_shape: dict[str, set[int]] = {}
        invalid_shapes: set[str] = set()
        total_points = 0
        row_count = 0
        for row in _rows(
            archive,
            "shapes.txt",
            headers=("shape_id", "shape_pt_lat", "shape_pt_lon", "shape_pt_sequence"),
        ):
            row_count += 1
            if row_count > MAX_SHAPE_ROWS:
                return {}
            total_points += _add_shape_point(
                row,
                selected_shape_ids,
                points_by_shape,
                sequences_by_shape,
                invalid_shapes,
            )
            if total_points > MAX_SHAPE_POINTS_TOTAL:
                return {}
    except (
        zipfile.BadZipFile,
        GtfsArchiveError,
        csv.Error,
        UnicodeDecodeError,
        OSError,
        EOFError,
        RuntimeError,
        zlib.error,
    ):
        return {}

    return _freeze_valid_shapes(points_by_shape, invalid_shapes)


def _freeze_valid_shapes(
    points_by_shape: dict[str, list[ShapePoint]], invalid_shapes: set[str]
) -> dict[str, tuple[ShapePoint, ...]]:
    """Sort valid shapes and omit incomplete or inconsistent geometry."""
    result: dict[str, tuple[ShapePoint, ...]] = {}
    for shape_id, points in points_by_shape.items():
        if shape_id in invalid_shapes or len(points) < 2:
            continue
        ordered_points = _ordered_shape_points(points)
        if ordered_points is not None:
            result[shape_id] = ordered_points
    return result


def _shape_point(row: dict[str, str]) -> ShapePoint | None:
    """Validate a shape point's sequence, coordinate and optional distance."""
    shape_id = _cell(row, "shape_id")
    try:
        sequence = int(_cell(row, "shape_pt_sequence"))
    except ValueError:
        return None
    if not shape_id or sequence < 0:
        return None
    latitude = _coordinate(_cell(row, "shape_pt_lat"), -90, 90)
    longitude = _coordinate(_cell(row, "shape_pt_lon"), -180, 180)
    if latitude is None or longitude is None:
        return None
    distance = _optional_shape_distance(row)
    if _cell(row, "shape_dist_traveled") and distance is None:
        return None
    return ShapePoint(sequence, latitude, longitude, distance)


def _optional_shape_distance(row: dict[str, str]) -> float | None:
    """Parse an optional shape distance without inventing a default."""
    value = _cell(row, "shape_dist_traveled")
    if not value:
        return None
    try:
        distance = float(value)
    except ValueError:
        return None
    return distance if math.isfinite(distance) and distance >= 0 else None


def _coordinate(value: str, minimum: int, maximum: int) -> float | None:
    """Parse a finite coordinate within one inclusive WGS84 axis range."""
    if not value:
        return None
    try:
        coordinate = float(value)
    except ValueError:
        return None
    if not math.isfinite(coordinate) or not minimum <= coordinate <= maximum:
        return None
    return coordinate


def _ordered_shape_points(
    points: list[ShapePoint],
) -> tuple[ShapePoint, ...] | None:
    """Sort shape points and reject conflicting distance order."""
    ordered = tuple(sorted(points, key=lambda point: point.sequence))
    distances = [point.distance_traveled for point in ordered]
    present_distances = [distance for distance in distances if distance is not None]
    if any(
        previous >= current
        for previous, current in zip(present_distances, present_distances[1:])
    ):
        return None
    return ordered


def _load_routes(archive: zipfile.ZipFile, route_ids: set[str]) -> dict[str, Route]:
    """Read route metadata referenced by loaded trips."""
    routes: dict[str, Route] = {}
    route_row_count = 0
    for row in _rows(
        archive,
        "routes.txt",
        required=True,
        headers=_GTFS_HEADERS["routes.txt"],
    ):
        route_row_count += 1
        route_id = _cell(row, "route_id")
        if route_id not in route_ids:
            continue
        if not route_id or route_id in routes:
            raise GtfsArchiveError(
                "The timetable archive has a missing or duplicate selected route"
            )
        routes[route_id] = _route(row, route_id)
    if not route_row_count:
        raise GtfsArchiveError("The timetable archive has no route rows")
    missing_routes = route_ids.difference(routes)
    if missing_routes:
        raise GtfsArchiveError(
            "The timetable archive has selected trips for missing routes"
        )
    return routes


def _route(row: dict[str, str], route_id: str) -> Route:
    """Build normalized route metadata from one relevant CSV row."""
    raw_color = _cell(row, "route_color")
    raw_route_type = _cell(row, "route_type")
    try:
        route_type = int(raw_route_type)
    except ValueError:
        # TfNSW occasionally publishes a blank extension value.
        # Use an unsupported sentinel so the mode remains "other".
        route_type = -1
    return Route(
        route_id=route_id,
        short_name=_cell(row, "route_short_name"),
        long_name=_cell(row, "route_long_name"),
        route_type=route_type,
        color=f"#{raw_color}" if raw_color else "",
    )


def _load_calendars(
    archive: zipfile.ZipFile,
    has_calendar: bool,
    has_calendar_dates: bool,
    service_ids: set[str],
) -> tuple[dict[str, dict[str, str]], dict[date, dict[str, int]]]:
    """Load referenced weekly calendars and exception dates."""
    calendar, calendar_row_count = _load_weekly_calendar(
        archive, has_calendar, service_ids
    )
    calendar_dates, calendar_dates_row_count = _load_calendar_exceptions(
        archive, has_calendar_dates, service_ids
    )
    if calendar_row_count == 0 and calendar_dates_row_count == 0:
        raise GtfsArchiveError("The timetable archive has no usable calendar rows")
    defined_services = set(calendar).union(
        service_id
        for exceptions in calendar_dates.values()
        for service_id in exceptions
    )
    if service_ids.difference(defined_services):
        raise GtfsArchiveError(
            "The timetable archive has trips without a calendar definition"
        )
    return calendar, calendar_dates


def _load_weekly_calendar(
    archive: zipfile.ZipFile, required: bool, service_ids: set[str]
) -> tuple[dict[str, dict[str, str]], int]:
    """Read service-week rows used by loaded trips."""
    calendar: dict[str, dict[str, str]] = {}
    row_count = 0
    for row in _rows(
        archive,
        "calendar.txt",
        required=required,
        headers=_GTFS_HEADERS["calendar.txt"],
    ):
        row_count += 1
        service_id = _cell(row, "service_id")
        if service_id not in service_ids:
            continue
        service = _calendar_row(row)
        if service is None:
            raise GtfsArchiveError(
                "The timetable archive has an invalid referenced calendar row"
            )
        if service_id in calendar:
            raise GtfsArchiveError(
                "The timetable archive has duplicate calendar service IDs"
            )
        calendar[service_id] = service
    return calendar, row_count


def _load_calendar_exceptions(
    archive: zipfile.ZipFile, required: bool, service_ids: set[str]
) -> tuple[dict[date, dict[str, int]], int]:
    """Read date-specific service additions and removals."""
    calendar_dates: dict[date, dict[str, int]] = {}
    row_count = 0
    for row in _rows(
        archive,
        "calendar_dates.txt",
        required=required,
        headers=_GTFS_HEADERS["calendar_dates.txt"],
    ):
        row_count += 1
        service_id = _cell(row, "service_id")
        if service_id not in service_ids:
            continue
        exception_date, exception_type = _calendar_exception(row, service_id)
        day_exceptions = calendar_dates.setdefault(exception_date, {})
        if service_id in day_exceptions:
            raise GtfsArchiveError(
                "The timetable archive has duplicate calendar exceptions"
            )
        day_exceptions[service_id] = exception_type
    return calendar_dates, row_count


def _calendar_exception(row: dict[str, str], service_id: str) -> tuple[date, int]:
    """Parse one calendar date row and validate its exception kind."""
    try:
        exception_date = datetime.strptime(_cell(row, "date"), "%Y%m%d").date()
        exception_type = int(_cell(row, "exception_type"))
    except ValueError as err:
        raise GtfsArchiveError(
            "The timetable archive has an invalid calendar exception"
        ) from err
    if exception_type not in {1, 2}:
        raise GtfsArchiveError(
            "The timetable archive has an invalid calendar exception type"
        )
    return exception_date, exception_type
