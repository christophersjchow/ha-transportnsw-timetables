"""Parse GTFS schedules and overlay TfNSW GTFS Realtime updates."""

from __future__ import annotations

import csv
import io
import re
import zipfile
import zlib
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone, tzinfo
from pathlib import PurePosixPath
from typing import Any, Iterator
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from google.protobuf.message import DecodeError

from .const import MAX_DEPARTURES
from .matching import (
    JourneyMatch,
    JourneyMatcher,
    gtfs_time_seconds,
)
from .realtime_matching import (
    RealtimeStopUpdate,
    RealtimeTrip,
    RealtimeStopMatcher,
    ScheduledOccurrence,
    resolve_realtime_updates,
)
from .tfnsw_realtime import (
    CARRIAGE_PREDICTIVE_OCCUPANCY,
    FeedMessage,
    STOP_SKIPPED,
    TRIP_CANCELED,
)


@dataclass(frozen=True)
class Stop:
    """A GTFS station or platform."""

    stop_id: str
    name: str
    code: str
    platform: str
    parent_station: str
    location_type: str


@dataclass(frozen=True)
class DestinationStopGroup:
    """One destination place represented by one or more GTFS stop IDs."""

    stop_id: str
    name: str
    stop_ids: tuple[str, ...]


@dataclass(frozen=True)
class Route:
    """A GTFS route."""

    route_id: str
    short_name: str
    long_name: str
    route_type: int
    color: str


@dataclass(frozen=True)
class Trip:
    """A scheduled trip."""

    trip_id: str
    route_id: str
    service_id: str
    headsign: str
    block_id: str = ""


@dataclass(frozen=True)
class StopTime:
    """One scheduled stop time at a platform."""

    trip_id: str
    stop_id: str
    departure_time: str
    sequence: int
    platform: str
    arrival_time: str = ""
    station_id: str = ""


@dataclass(frozen=True)
class Journey:
    """One configured direct journey from a boarding stop to a destination."""

    journey_id: str
    origin_stop_id: str
    destination_stop_id: str
    destination_stop_ids: tuple[str, ...] = ()
    destination_name: str = ""

    @property
    def all_destination_stop_ids(self) -> tuple[str, ...]:
        """Return the destination stop group, with legacy single-stop fallback."""
        return self.destination_stop_ids or (self.destination_stop_id,)


class GtfsArchiveError(ValueError):
    """A GTFS archive is incomplete or internally inconsistent."""


_GTFS_HEADERS: dict[str, tuple[str, ...]] = {
    "stops.txt": ("stop_id", "stop_name"),
    "routes.txt": ("route_id", "route_type"),
    "trips.txt": ("route_id", "service_id", "trip_id"),
    "stop_times.txt": ("trip_id", "stop_id", "stop_sequence"),
    "calendar.txt": (
        "service_id",
        "monday",
        "tuesday",
        "wednesday",
        "thursday",
        "friday",
        "saturday",
        "sunday",
        "start_date",
        "end_date",
    ),
    "calendar_dates.txt": ("service_id", "date", "exception_type"),
}


def _table_member(archive: zipfile.ZipFile, filename: str) -> str | None:
    """Find one table by basename and reject ambiguous duplicate members."""
    matches = [
        info.filename
        for info in archive.infolist()
        if not info.is_dir() and PurePosixPath(info.filename).name == filename
    ]
    if len(matches) > 1:
        raise GtfsArchiveError(f"The timetable archive contains duplicate {filename}")
    return matches[0] if matches else None


def _rows(
    archive: zipfile.ZipFile,
    filename: str,
    *,
    required: bool = False,
    headers: tuple[str, ...] = (),
) -> Iterator[dict[str, str]]:
    """Stream a GTFS CSV file, checking its header and unambiguous member."""
    member = _table_member(archive, filename)
    if member is None:
        if required:
            raise GtfsArchiveError(f"The timetable archive is missing {filename}")
        return
    with archive.open(member) as raw:
        text = io.TextIOWrapper(raw, encoding="utf-8-sig", newline="")
        reader = csv.DictReader(text)
        fieldnames = reader.fieldnames
        if not fieldnames:
            raise GtfsArchiveError(f"The timetable archive has no header in {filename}")
        if len(fieldnames) != len(set(fieldnames)):
            raise GtfsArchiveError(
                f"The timetable archive has duplicate headers in {filename}"
            )
        missing = set(headers).difference(fieldnames)
        if missing:
            raise GtfsArchiveError(
                f"The timetable archive is missing required {filename} columns"
            )
        if filename == "stop_times.txt" and not {
            "arrival_time",
            "departure_time",
        }.intersection(fieldnames):
            raise GtfsArchiveError(
                "The timetable archive is missing stop_times.txt time columns"
            )
        yield from reader


def _read_stops(
    archive: zipfile.ZipFile,
    *,
    required_stop_ids: set[str] | None = None,
) -> list[Stop]:
    """Read usable stops, rejecting malformed rows only when they are selected."""
    stops: list[Stop] = []
    seen: set[str] = set()
    for row in _rows(
        archive,
        "stops.txt",
        required=True,
        headers=_GTFS_HEADERS["stops.txt"],
    ):
        stop_id = _cell(row, "stop_id")
        if stop_id and stop_id in seen:
            raise GtfsArchiveError("The timetable archive has duplicate stop IDs")
        if stop_id:
            seen.add(stop_id)
        stop = _stop(row)
        if stop is None:
            if required_stop_ids is not None and stop_id in required_stop_ids:
                raise GtfsArchiveError(
                    "The timetable archive has an unusable selected stop"
                )
            continue
        stops.append(stop)
    return stops


def _validated_stop_time_values(row: Mapping[str, str | None]) -> tuple[int, str, str]:
    """Validate identifiers, sequence and any times present on a stop-time row."""
    trip_id = _cell(row, "trip_id")
    stop_id = _cell(row, "stop_id")
    sequence_value = _cell(row, "stop_sequence")
    try:
        sequence = int(sequence_value)
    except ValueError as err:
        raise GtfsArchiveError(
            "The timetable archive has an invalid stop sequence"
        ) from err
    if not trip_id or not stop_id or sequence < 0:
        raise GtfsArchiveError("The timetable archive has an unusable stop-time row")

    timepoint = _cell(row, "timepoint")
    if timepoint not in {"", "0", "1"}:
        raise GtfsArchiveError("The timetable archive has an invalid timepoint value")
    arrival_time = _cell(row, "arrival_time")
    departure_time = _cell(row, "departure_time")
    if timepoint == "1" and (not arrival_time or not departure_time):
        raise GtfsArchiveError(
            "The timetable archive has a timepoint stop without required times"
        )
    for value in (arrival_time, departure_time):
        if value and (
            not re.fullmatch(r"\d+:[0-5]\d:[0-5]\d", value)
            or gtfs_time_seconds(value) is None
        ):
            raise GtfsArchiveError("The timetable archive has an invalid GTFS time")
    return sequence, arrival_time, departure_time


def _cell(row: Mapping[str, str | None], name: str) -> str:
    """Return a trimmed text cell, tolerating missing values in provider CSVs."""
    value = row.get(name)
    return value.strip() if isinstance(value, str) else ""


def _calendar_row(row: Mapping[str, str | None]) -> dict[str, str] | None:
    """Return a valid weekly service row, skipping truncated provider records."""
    service_id = _cell(row, "service_id")
    start_date = _cell(row, "start_date")
    end_date = _cell(row, "end_date")
    weekdays = {
        day: _cell(row, day)
        for day in (
            "monday",
            "tuesday",
            "wednesday",
            "thursday",
            "friday",
            "saturday",
            "sunday",
        )
    }
    if (
        not service_id
        or not start_date
        or not end_date
        or any(value not in {"0", "1"} for value in weekdays.values())
    ):
        return None
    try:
        datetime.strptime(start_date, "%Y%m%d")
        datetime.strptime(end_date, "%Y%m%d")
    except ValueError:
        return None
    return {
        "service_id": service_id,
        **weekdays,
        "start_date": start_date,
        "end_date": end_date,
    }


def _feed_timezone(archive: zipfile.ZipFile) -> tzinfo:
    """Read the GTFS agency timezone, with TfNSW's NSW timezone as fallback."""
    for row in _rows(archive, "agency.txt"):
        name = _cell(row, "agency_timezone")
        if not name:
            continue
        try:
            return ZoneInfo(name)
        except ZoneInfoNotFoundError:
            continue
    return ZoneInfo("Australia/Sydney")


def _stop(row: dict[str, str]) -> Stop | None:
    """Build a stop record from a GTFS row."""
    stop_id = _cell(row, "stop_id")
    name = _cell(row, "stop_name")
    if not stop_id or not name:
        return None
    return Stop(
        stop_id=stop_id,
        name=name,
        code=_cell(row, "stop_code"),
        platform=_cell(row, "platform_code"),
        parent_station=_cell(row, "parent_station"),
        location_type=_cell(row, "location_type"),
    )


def available_stops(bundle: bytes) -> list[Stop]:
    """Return selectable station rows, preferring station parents to platforms."""
    try:
        with zipfile.ZipFile(io.BytesIO(bundle)) as archive:
            all_stops = _read_stops(archive)
    except (
        zipfile.BadZipFile,
        csv.Error,
        UnicodeDecodeError,
        OSError,
        EOFError,
        zlib.error,
    ) as err:
        raise ValueError("The timetable archive is malformed") from err
    stations = [
        stop
        for stop in all_stops
        if stop.location_type == "1" or not stop.parent_station
    ]
    return sorted(stations, key=lambda stop: (stop.name.casefold(), stop.stop_id))


def search_stops(stops: list[Stop], query: str, limit: int) -> list[Stop]:
    """Find station names, codes, and IDs matching a config-flow search."""
    normalized = query.strip().casefold()
    if not normalized:
        return []
    matches = [
        stop
        for stop in stops
        if normalized in stop.name.casefold()
        or normalized in stop.code.casefold()
        or normalized in stop.stop_id.casefold()
    ]
    return matches[:limit]


_DESTINATION_SUFFIX = re.compile(
    r"(?:,\s*|\s+)(?:stand|platform|wharf|berth|bay)\s+[\w-]+(?:\s+.*)?$",
    re.IGNORECASE,
)


def _destination_group_base(name: str) -> str | None:
    """Return a place name when a GTFS stop has a location suffix."""
    base_name = _DESTINATION_SUFFIX.sub("", name).strip()
    return base_name if base_name.casefold() != name.strip().casefold() else None


def group_destination_stops(
    stops: list[Stop], matched_stop_ids: set[str] | None = None
) -> list[DestinationStopGroup]:
    """Group named station stands, platforms, and wharves into one destination.

    GTFS parent stations and their children form an explicit group. When a
    provider omits that relationship, common TfNSW location suffixes provide a
    fallback, for example ``Parramatta Station, Stand A1``.
    """
    by_id = {stop.stop_id: stop for stop in stops}
    parent_ids = {stop.parent_station for stop in stops if stop.parent_station}
    groups: dict[tuple[str, str], list[Stop]] = {}
    labels: dict[tuple[str, str], str] = {}
    place_names = {
        re.sub(r"\W+", " ", base.casefold()).strip()
        for stop in stops
        if (base := _destination_group_base(stop.name)) is not None
    }
    for stop in stops:
        if stop.stop_id in parent_ids:
            key = ("parent", stop.stop_id)
            labels[key] = stop.name
        elif stop.parent_station:
            key = ("parent", stop.parent_station)
            parent = by_id.get(stop.parent_station)
            if parent:
                labels[key] = parent.name
            else:
                labels.setdefault(key, _destination_group_base(stop.name) or stop.name)
        else:
            base_name = _destination_group_base(stop.name)
            normalized_name = re.sub(r"\W+", " ", stop.name.casefold()).strip()
            if base_name is not None:
                key = ("place", re.sub(r"\W+", " ", base_name.casefold()).strip())
                labels[key] = base_name
            elif normalized_name in place_names:
                key = ("place", normalized_name)
                labels[key] = stop.name
            else:
                key = ("stop", stop.stop_id)
                labels[key] = stop.name
        groups.setdefault(key, []).append(stop)

    results: list[DestinationStopGroup] = []
    for key, members in groups.items():
        stop_ids = tuple(sorted(stop.stop_id for stop in members))
        if matched_stop_ids is not None and not matched_stop_ids.intersection(stop_ids):
            continue
        group_name = labels[key] if len(members) > 1 else members[0].name
        results.append(
            DestinationStopGroup(
                stop_id=(
                    key[1] if key[0] == "parent" and key[1] in stop_ids else stop_ids[0]
                ),
                name=group_name,
                stop_ids=stop_ids,
            )
        )
    return sorted(results, key=lambda group: (group.name.casefold(), group.stop_id))


@dataclass(frozen=True)
class StopSearchIndex:
    """Search labels and destination groups compiled for one feed archive."""

    stops: tuple[Stop, ...]
    labels_by_stop_id: Mapping[str, tuple[str, str, str]]
    groups_by_stop_id: Mapping[str, DestinationStopGroup]

    @classmethod
    def from_stops(cls, stops: list[Stop]) -> StopSearchIndex:
        """Compile searchable labels and whole-place membership once."""
        ordered_stops = tuple(stops)
        labels = {
            stop.stop_id: (
                stop.name.casefold(),
                stop.code.casefold(),
                stop.stop_id.casefold(),
            )
            for stop in ordered_stops
        }
        groups = group_destination_stops(list(ordered_stops))
        groups_by_stop_id = {
            stop_id: group for group in groups for stop_id in group.stop_ids
        }
        return cls(ordered_stops, labels, groups_by_stop_id)

    def search(self, query: str, limit: int) -> list[Stop]:
        """Return a bounded, sorted result set using precomputed labels."""
        normalized = query.strip().casefold()
        if not normalized or limit <= 0:
            return []
        matches = []
        for stop in self.stops:
            if any(
                normalized in label for label in self.labels_by_stop_id[stop.stop_id]
            ):
                matches.append(stop)
                if len(matches) == limit:
                    break
        return matches

    def destination_groups_for(
        self,
        matched_stop_ids: set[str],
        *,
        exclude_stop_id: str | None = None,
    ) -> list[DestinationStopGroup]:
        """Resolve matched IDs to complete, deduplicated destination groups."""
        groups = {
            group.stop_id: group
            for stop_id in matched_stop_ids
            if (group := self.groups_by_stop_id.get(stop_id)) is not None
            and exclude_stop_id not in group.stop_ids
        }
        return sorted(
            groups.values(), key=lambda group: (group.name.casefold(), group.stop_id)
        )

    def search_destinations(
        self,
        query: str,
        limit: int,
        *,
        exclude_stop_id: str | None = None,
    ) -> tuple[list[Stop], list[DestinationStopGroup]]:
        """Search stops and resolve complete destination groups in one pass."""
        matches = self.search(query, limit)
        groups = self.destination_groups_for(
            {stop.stop_id for stop in matches}, exclude_stop_id=exclude_stop_id
        )
        return matches, groups


def build_stop_search_index(bundle: bytes) -> StopSearchIndex:
    """Parse one schedule archive into a reusable stop-search index."""
    stops = available_stops(bundle)
    if not stops:
        raise ValueError("The timetable archive has no selectable stops")
    return StopSearchIndex.from_stops(stops)


@dataclass
class GtfsSchedule:
    """The timetable rows needed to build journeys for selected stations."""

    stops: dict[str, Stop]
    stop_options: list[Stop]
    routes: dict[str, Route]
    trips: dict[str, Trip]
    stop_times: dict[str, list[StopTime]]
    trip_stop_times: dict[str, list[StopTime]]
    trips_by_block: dict[tuple[str, str], list[Trip]]
    calendar: dict[str, dict[str, str]]
    calendar_dates: dict[date, dict[str, int]]
    timezone: tzinfo
    missing_stop_ids: frozenset[str] = frozenset()
    _matcher: JourneyMatcher | None = field(
        default=None, init=False, repr=False, compare=False
    )

    @classmethod
    # TODO: Remove this baseline exception when the archive parser is decomposed (task K).
    def from_zip(  # noqa: C901
        cls, bundle: bytes, selected_stop_ids: set[str]
    ) -> GtfsSchedule:
        """Parse selected stations' stop times and their referenced GTFS rows."""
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
                feed_timezone = _feed_timezone(archive)
                all_stops = _read_stops(
                    archive,
                    required_stop_ids=selected_stop_ids,
                )
                if not all_stops:
                    raise GtfsArchiveError("The timetable archive has no usable stops")
                stop_lookup = {stop.stop_id: stop for stop in all_stops}
                options = [
                    stop
                    for stop in all_stops
                    if stop.location_type == "1" or not stop.parent_station
                ]
                stops = {
                    stop.stop_id: stop
                    for stop in options
                    if stop.stop_id in selected_stop_ids
                }
                # Grouped destinations can legitimately include child platform
                # IDs that are not selectable station rows themselves.
                missing_stop_ids = selected_stop_ids.difference(stop_lookup)

                # TfNSW train platforms are child stops of a selectable parent
                # station. Keep the station ID on every parsed stop time so we
                # can match transfer points between linked trip segments.
                stop_to_station = {
                    stop.stop_id: stop.parent_station or stop.stop_id
                    for stop in all_stops
                }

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
                    station_id = stop_to_station.get(source_stop_id)
                    trip_id = _cell(row, "trip_id")
                    if station_id not in selected_stop_ids:
                        continue
                    if source_stop_id not in stop_lookup or not trip_id:
                        raise GtfsArchiveError(
                            "The timetable archive has an incomplete selected stop time"
                        )
                    _validated_stop_time_values(row)
                    endpoint_trip_ids.add(trip_id)
                if not stop_time_row_count:
                    raise GtfsArchiveError(
                        "The timetable archive has no stop-time rows"
                    )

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
                    )
                    endpoint_trips[trip_id] = trip
                    if trip.block_id:
                        endpoint_blocks.add((trip.service_id, trip.block_id))
                if not trip_row_count:
                    raise GtfsArchiveError("The timetable archive has no trip rows")
                if endpoint_trip_ids.difference(endpoint_trips):
                    raise GtfsArchiveError(
                        "The timetable archive has stop times for missing trips"
                    )

                # Some Sydney Trains services are represented as sequential
                # GTFS trips. A shared service_id + block_id marks the vehicle
                # continuation that riders can remain aboard for.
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
                    )
                    if trip_id in trips:
                        raise GtfsArchiveError(
                            "The timetable archive has duplicate referenced trip IDs"
                        )
                    trips[trip_id] = trip
                    route_ids.add(trip.route_id)
                    service_ids.add(trip.service_id)

                relevant_trip_ids = set(trips)
                stop_times: dict[str, list[StopTime]] = {
                    stop_id: [] for stop_id in selected_stop_ids
                }
                trip_stop_times: dict[str, list[StopTime]] = {
                    trip_id: [] for trip_id in relevant_trip_ids
                }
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
                    if trip_id not in relevant_trip_ids:
                        continue
                    sequence, arrival_time, departure_time = (
                        _validated_stop_time_values(row)
                    )
                    stop_sequences = trip_stop_sequences.setdefault(trip_id, set())
                    if sequence in stop_sequences:
                        raise GtfsArchiveError(
                            "The timetable archive has duplicate stop sequences for a trip"
                        )
                    stop_sequences.add(sequence)
                    boundary = (sequence, arrival_time, departure_time)
                    current_boundaries = trip_time_boundaries.get(trip_id)
                    if current_boundaries is None:
                        trip_time_boundaries[trip_id] = (boundary, boundary)
                    else:
                        first, last = current_boundaries
                        trip_time_boundaries[trip_id] = (
                            boundary if sequence < first[0] else first,
                            boundary if sequence > last[0] else last,
                        )
                    source_stop_id = _cell(row, "stop_id")
                    source_stop = stop_lookup.get(source_stop_id)
                    station_id = stop_to_station.get(source_stop_id)
                    if source_stop_id in missing_stop_ids:
                        # A timetable can briefly retain rows for a retired
                        # selected stop. Keep the rest of that trip usable.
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
                    )
                    trip_stop_times[trip_id].append(stop_time)
                    if station_id in selected_stop_ids:
                        stop_times[station_id].append(stop_time)

                for trip_id, rows in trip_stop_times.items():
                    rows.sort(key=lambda item: item.sequence)
                    # Track raw boundaries as retired selected-stop rows may
                    # have been skipped from the journey sequence above.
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
                trips_by_block: dict[tuple[str, str], list[Trip]] = {}
                for trip in trips.values():
                    route_ids.add(trip.route_id)
                    service_ids.add(trip.service_id)
                    if trip.block_id:
                        trips_by_block.setdefault(
                            (trip.service_id, trip.block_id), []
                        ).append(trip)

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
                    raw_color = _cell(row, "route_color")
                    raw_route_type = _cell(row, "route_type")
                    try:
                        route_type = int(raw_route_type)
                    except ValueError:
                        # TfNSW occasionally publishes a blank extension value.
                        # Use an unsupported sentinel so the mode remains "other".
                        route_type = -1
                    routes[route_id] = Route(
                        route_id=route_id,
                        short_name=_cell(row, "route_short_name"),
                        long_name=_cell(row, "route_long_name"),
                        route_type=route_type,
                        color=f"#{raw_color}" if raw_color else "",
                    )
                if not route_row_count:
                    raise GtfsArchiveError("The timetable archive has no route rows")
                if route_ids.difference(routes):
                    raise GtfsArchiveError(
                        "The timetable archive has selected trips for missing routes"
                    )

                calendar = {}
                calendar_row_count = 0
                for row in _rows(
                    archive,
                    "calendar.txt",
                    required=calendar_member is not None,
                    headers=_GTFS_HEADERS["calendar.txt"],
                ):
                    calendar_row_count += 1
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
                calendar_dates: dict[date, dict[str, int]] = {}
                calendar_dates_row_count = 0
                for row in _rows(
                    archive,
                    "calendar_dates.txt",
                    required=calendar_dates_member is not None,
                    headers=_GTFS_HEADERS["calendar_dates.txt"],
                ):
                    calendar_dates_row_count += 1
                    service_id = _cell(row, "service_id")
                    if service_id not in service_ids:
                        continue
                    try:
                        if not service_id:
                            raise ValueError("Missing service ID")
                        exception_date = datetime.strptime(
                            _cell(row, "date"), "%Y%m%d"
                        ).date()
                        exception_type = int(_cell(row, "exception_type"))
                    except ValueError:
                        raise GtfsArchiveError(
                            "The timetable archive has an invalid calendar exception"
                        )
                    if exception_type not in {1, 2}:
                        raise GtfsArchiveError(
                            "The timetable archive has an invalid calendar exception type"
                        )
                    day_exceptions = calendar_dates.setdefault(exception_date, {})
                    if service_id in day_exceptions:
                        raise GtfsArchiveError(
                            "The timetable archive has duplicate calendar exceptions"
                        )
                    day_exceptions[service_id] = exception_type
                if not calendar_row_count and not calendar_dates_row_count:
                    raise GtfsArchiveError(
                        "The timetable archive has no usable calendar rows"
                    )
                if service_ids.difference(calendar).difference(
                    {
                        service_id
                        for exceptions in calendar_dates.values()
                        for service_id in exceptions
                    }
                ):
                    raise GtfsArchiveError(
                        "The timetable archive has trips without a calendar definition"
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

        return cls(
            stops=stops,
            stop_options=sorted(
                options, key=lambda stop: (stop.name.casefold(), stop.stop_id)
            ),
            routes=routes,
            trips=trips,
            stop_times=stop_times,
            trip_stop_times=trip_stop_times,
            trips_by_block=trips_by_block,
            calendar=calendar,
            calendar_dates=calendar_dates,
            timezone=feed_timezone,
            missing_stop_ids=frozenset(missing_stop_ids),
        )

    def match(
        self, origin_stop_id: str, destination_stop_ids: str | tuple[str, ...]
    ) -> tuple[JourneyMatch, ...]:
        """Compile and reuse the direct matches for this schedule revision."""
        destinations = (
            (destination_stop_ids,)
            if isinstance(destination_stop_ids, str)
            else destination_stop_ids
        )
        if self._matcher is None:
            self._matcher = JourneyMatcher(
                self.trips,
                self.stop_times,
                self.trip_stop_times,
                self.trips_by_block,
            )
        return self._matcher.match(origin_stop_id, destinations)

    def has_direct_journey(
        self, origin_stop_id: str, destination_stop_ids: str | tuple[str, ...]
    ) -> bool:
        """Check for a direct trip to any destination stop in the selected place."""
        return any(
            match.boarding_trip.route_id in self.routes
            for match in self.match(origin_stop_id, destination_stop_ids)
        )

    # TODO: Remove this baseline exception when journey projection is extracted (task K).
    def journeys(  # noqa: C901
        self,
        now: datetime,
        realtime: dict[tuple[str, str], RealtimeTrip],
        journeys: Mapping[str, Journey],
        vehicle_occupancy: Mapping[tuple[str, str], str] | None = None,
    ) -> dict[str, list[dict[str, Any]]]:
        """Build upcoming direct trips for every configured origin and destination."""
        local_now = now.astimezone(self.timezone)
        results: dict[str, list[tuple[datetime, dict[str, Any]]]] = {
            journey_id: [] for journey_id in journeys
        }
        matches_by_journey: dict[str, tuple[JourneyMatch, ...]] = {}
        destinations_by_journey: dict[str, Stop | None] = {}
        for journey_id, journey in journeys.items():
            destination = self.stops.get(journey.destination_stop_id)
            if destination is None:
                destination = next(
                    (
                        self.stops[stop_id]
                        for stop_id in journey.all_destination_stop_ids
                        if stop_id in self.stops
                    ),
                    None,
                )
            destinations_by_journey[journey_id] = destination
            matches_by_journey[journey_id] = (
                self.match(journey.origin_stop_id, journey.all_destination_stop_ids)
                if journey.origin_stop_id in self.stops and destination is not None
                else ()
            )
        service_days = (
            local_now.date() - timedelta(days=1),
            local_now.date(),
            local_now.date() + timedelta(days=1),
        )
        service_dates = {
            service_day: service_day.strftime("%Y%m%d") for service_day in service_days
        }
        active_services_by_day = {
            service_day: self._active_services(service_day)
            for service_day in service_days
        }
        relevant_trip_ids = {
            trip.trip_id
            for matches in matches_by_journey.values()
            for match in matches
            for trip in (match.boarding_trip, match.arrival_trip)
        }
        realtime_by_occurrence: dict[tuple[str, str], RealtimeTrip] = {}
        occurrence_by_trip_stop: dict[
            tuple[str, str, int, str], ScheduledOccurrence
        ] = {}
        realtime_stop_matchers: dict[tuple[str, str], RealtimeStopMatcher] = {}
        # A shared occurrence table avoids repeating time conversion across
        # multiple journeys. For one static journey, building every stop
        # occurrence adds work that the selected origin/destination rows can
        # calculate directly below.
        if realtime or len(journeys) > 1:
            scheduled_occurrences: list[ScheduledOccurrence] = []
            for service_day in service_days:
                active_services = active_services_by_day[service_day]
                service_date = service_dates[service_day]
                for trip_id in relevant_trip_ids:
                    trip = self.trips.get(trip_id)
                    if trip is None or trip.service_id not in active_services:
                        continue
                    for stop_time in self.trip_stop_times.get(trip_id, ()):
                        try:
                            arrival = (
                                _service_time(
                                    service_day, stop_time.arrival_time, self.timezone
                                )
                                if stop_time.arrival_time
                                else None
                            )
                            departure = (
                                _service_time(
                                    service_day, stop_time.departure_time, self.timezone
                                )
                                if stop_time.departure_time
                                else None
                            )
                        except ValueError:
                            continue
                        scheduled_occurrences.append(
                            ScheduledOccurrence(
                                trip_id=trip_id,
                                service_date=service_date,
                                stop_id=stop_time.stop_id,
                                stop_sequence=stop_time.sequence,
                                arrival=arrival,
                                departure=departure,
                            )
                        )
            realtime_by_occurrence = resolve_realtime_updates(
                realtime, scheduled_occurrences, local_now
            )
            occurrence_lists: dict[tuple[str, str], list[ScheduledOccurrence]] = {}
            for occurrence in scheduled_occurrences:
                occurrence_lists.setdefault(
                    (occurrence.trip_id, occurrence.service_date), []
                ).append(occurrence)
            occurrences_by_trip_date = {
                key: tuple(values) for key, values in occurrence_lists.items()
            }
            for occurrence in scheduled_occurrences:
                occurrence_by_trip_stop.setdefault(
                    (
                        occurrence.trip_id,
                        occurrence.service_date,
                        occurrence.stop_sequence,
                        occurrence.stop_id,
                    ),
                    occurrence,
                )
            realtime_stop_matchers = {
                key: RealtimeStopMatcher(status, occurrences_by_trip_date[key])
                for key, status in realtime_by_occurrence.items()
                if key in occurrences_by_trip_date and status.stops
            }
        for service_day in service_days:
            active_services = active_services_by_day[service_day]
            service_date = service_dates[service_day]
            for journey_id, journey in journeys.items():
                origin = self.stops.get(journey.origin_stop_id)
                destination = destinations_by_journey[journey_id]
                if origin is None or destination is None:
                    continue
                for match in matches_by_journey[journey_id]:
                    stop_time = match.boarding_stop
                    trip = match.boarding_trip
                    if trip.service_id not in active_services:
                        continue
                    if not stop_time.departure_time:
                        continue
                    arrival_trip = match.arrival_trip
                    next_stop = match.arrival_stop
                    origin_occurrence = occurrence_by_trip_stop.get(
                        (
                            trip.trip_id,
                            service_date,
                            stop_time.sequence,
                            stop_time.stop_id,
                        )
                    )
                    if origin_occurrence is None or origin_occurrence.departure is None:
                        scheduled = _service_time(
                            service_day, stop_time.departure_time, self.timezone
                        )
                        origin_occurrence = ScheduledOccurrence(
                            trip_id=trip.trip_id,
                            service_date=service_date,
                            stop_id=stop_time.stop_id,
                            stop_sequence=stop_time.sequence,
                            arrival=None,
                            departure=scheduled,
                        )
                    else:
                        scheduled = origin_occurrence.departure
                    destination_occurrence = occurrence_by_trip_stop.get(
                        (
                            arrival_trip.trip_id,
                            service_date,
                            next_stop.sequence,
                            next_stop.stop_id,
                        )
                    )
                    if (
                        destination_occurrence is None
                        or destination_occurrence.arrival is None
                    ):
                        scheduled_arrival = (
                            _service_time(
                                service_day, next_stop.arrival_time, self.timezone
                            )
                            if next_stop.arrival_time
                            else None
                        )
                        destination_occurrence = ScheduledOccurrence(
                            trip_id=arrival_trip.trip_id,
                            service_date=service_date,
                            stop_id=next_stop.stop_id,
                            stop_sequence=next_stop.sequence,
                            arrival=scheduled_arrival,
                            departure=None,
                        )
                    else:
                        scheduled_arrival = destination_occurrence.arrival
                    status = realtime_by_occurrence.get((trip.trip_id, service_date))
                    arrival_status = realtime_by_occurrence.get(
                        (arrival_trip.trip_id, service_date)
                    )
                    origin_matcher = realtime_stop_matchers.get(
                        (trip.trip_id, service_date)
                    )
                    origin_update = (
                        origin_matcher.match(origin_occurrence)
                        if origin_matcher
                        else None
                    )
                    destination_matcher = realtime_stop_matchers.get(
                        (arrival_trip.trip_id, service_date)
                    )
                    destination_update = (
                        destination_matcher.match(destination_occurrence)
                        if destination_matcher
                        else None
                    )
                    if (origin_update and origin_update.skipped) or (
                        destination_update and destination_update.skipped
                    ):
                        continue

                    estimated = _estimated_time(
                        scheduled,
                        origin_update,
                        event="departure",
                        trip_delay=status.trip_delay if status else None,
                        timezone=self.timezone,
                    )
                    if estimated < local_now - timedelta(minutes=1):
                        continue
                    estimated_arrival = (
                        _estimated_time(
                            scheduled_arrival,
                            destination_update,
                            event="arrival",
                            trip_delay=(
                                arrival_status.trip_delay
                                if arrival_status
                                and arrival_status.trip_delay is not None
                                else status.trip_delay
                                if status
                                else None
                            ),
                            timezone=self.timezone,
                        )
                        if scheduled_arrival
                        else None
                    )
                    route = self.routes.get(trip.route_id)
                    if route is None:
                        continue
                    item: dict[str, Any] = {
                        "id": (
                            f"tfnsw:{journey_id}:{trip.trip_id}:"
                            f"{service_date}:{stop_time.sequence}"
                        ),
                        "line": route.short_name or route.long_name,
                        "mode": _route_mode(route.route_type),
                        "origin": origin.name,
                        "headsign": journey.destination_name or destination.name,
                        "scheduled": scheduled.isoformat(),
                        "estimated": estimated.isoformat(),
                        "realtime": bool(
                            status
                            and (
                                (
                                    origin_update
                                    and (
                                        origin_update.departure_timestamp is not None
                                        or origin_update.arrival_timestamp is not None
                                        or origin_update.departure_delay is not None
                                        or origin_update.arrival_delay is not None
                                    )
                                )
                                or status.trip_delay is not None
                                or status.cancelled
                            )
                        ),
                    }
                    delay = int((estimated - scheduled).total_seconds())
                    if delay:
                        item["delay"] = delay
                    if (status and status.cancelled) or (
                        arrival_status and arrival_status.cancelled
                    ):
                        item["cancelled"] = True
                    if route.color:
                        item["color"] = route.color
                    if stop_time.platform:
                        item["platform"] = stop_time.platform
                    current_vehicle_occupancy = None
                    if vehicle_occupancy is not None:
                        current_vehicle_occupancy = vehicle_occupancy.get(
                            (trip.trip_id, service_date)
                        )
                        # A VehiclePosition's TripDescriptor may omit start_date.
                        # Its occupancy describes a vehicle operating now. Only
                        # use it for a departure on the current physical date;
                        # GTFS times over 24:00 can put tomorrow's copy on a
                        # service date that is still today.
                        if (
                            current_vehicle_occupancy is None
                            and scheduled.date() <= local_now.date()
                        ):
                            current_vehicle_occupancy = vehicle_occupancy.get(
                                (trip.trip_id, "")
                            )
                    if origin_update and origin_update.occupancy is not None:
                        item["occupancy"] = origin_update.occupancy
                    elif current_vehicle_occupancy is not None:
                        item["occupancy"] = current_vehicle_occupancy
                    if origin_update and origin_update.occupancy_breakdowns:
                        item["occupancy_breakdowns"] = (
                            origin_update.occupancy_breakdowns
                        )
                    if estimated_arrival is not None:
                        item["arrival_scheduled"] = scheduled_arrival.isoformat()
                        item["arrival_estimated"] = estimated_arrival.isoformat()
                    results[journey_id].append((estimated, item))

        return {
            journey_id: [
                item
                for _, item in sorted(
                    departures, key=lambda value: (value[0], value[1]["id"])
                )[:MAX_DEPARTURES]
            ]
            for journey_id, departures in results.items()
        }

    def _active_services(self, service_day: date) -> set[str]:
        """Return services running on a day, including calendar exceptions."""
        weekday = (
            "monday",
            "tuesday",
            "wednesday",
            "thursday",
            "friday",
            "saturday",
            "sunday",
        )[service_day.weekday()]
        day_string = service_day.strftime("%Y%m%d")
        active = {
            service_id
            for service_id, row in self.calendar.items()
            if row.get(weekday) == "1"
            and row.get("start_date", "") <= day_string <= row.get("end_date", "")
        }
        for service_id, exception in self.calendar_dates.get(service_day, {}).items():
            if exception == 1:
                active.add(service_id)
            elif exception == 2:
                active.discard(service_id)
        return active


def _service_time(service_day: date, value: str, timezone: tzinfo) -> datetime:
    """Convert GTFS time from noon-minus-12h, including times beyond 24:00."""
    try:
        hours, minutes, seconds = (int(part) for part in value.split(":"))
    except (ValueError, TypeError) as err:
        raise ValueError(f"Invalid GTFS time: {value}") from err
    if hours < 0 or minutes not in range(60) or seconds not in range(60):
        raise ValueError(f"Invalid GTFS time: {value}")
    local_noon = datetime.combine(service_day, time(12), tzinfo=timezone)
    seconds_from_start = hours * 3600 + minutes * 60 + seconds
    timestamp = local_noon.timestamp() - 12 * 3600 + seconds_from_start
    return datetime.fromtimestamp(timestamp, tz=timezone)


def _estimated_time(
    scheduled: datetime,
    update: RealtimeStopUpdate | None,
    *,
    event: str,
    trip_delay: int | None,
    timezone: tzinfo,
) -> datetime:
    """Apply the matching realtime stop event, falling back to trip delay."""
    if update is not None:
        if event == "departure":
            timestamps = (update.departure_timestamp, update.arrival_timestamp)
            delays = (update.departure_delay, update.arrival_delay)
        else:
            timestamps = (update.arrival_timestamp, update.departure_timestamp)
            delays = (update.arrival_delay, update.departure_delay)
        if (
            timestamp := next(
                (value for value in timestamps if value is not None), None
            )
        ) is not None:
            return datetime.fromtimestamp(timestamp, tz=timezone)
        if (
            delay := next((value for value in delays if value is not None), None)
        ) is not None:
            return datetime.fromtimestamp(scheduled.timestamp() + delay, tz=timezone)
    if trip_delay is not None:
        return datetime.fromtimestamp(scheduled.timestamp() + trip_delay, tz=timezone)
    return scheduled


def _route_mode(route_type: int) -> str:
    """Map base and TfNSW extended route types to Departures card modes."""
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


def _occupancy(value: int | None) -> str | None:
    """Map TfNSW occupancy values to the card's shared normalized scale."""
    if value is None:
        return None
    return {
        0: "empty",
        1: "low",
        2: "moderate",
        3: "high",
        4: "very_high",
        5: "full",
        6: "full",
    }.get(value, "unknown")


def _carriage_details(stop_update: Any) -> list[dict[str, Any]]:
    """Return normalized occupancy details for a train's carriages."""
    details: list[dict[str, Any]] = []
    for carriage in stop_update.Extensions[CARRIAGE_PREDICTIVE_OCCUPANCY]:
        occupancy_value = None
        if carriage.HasField("departure_occupancy_status"):
            occupancy_value = carriage.departure_occupancy_status
        elif carriage.HasField("occupancy_status"):
            occupancy_value = carriage.occupancy_status
        occupancy = _occupancy(occupancy_value)
        if occupancy is None:
            continue
        position = (
            carriage.position_in_consist
            if carriage.HasField("position_in_consist")
            else len(details) + 1
        )
        detail: dict[str, Any] = {
            "id": position,
            "label": (
                carriage.name
                if carriage.HasField("name") and carriage.name
                else f"Carriage {position}"
            ),
            "occupancy": occupancy,
        }
        details.append(detail)
    return sorted(details, key=lambda item: int(item["id"]))


def parse_trip_updates(payload: bytes) -> dict[tuple[str, str], RealtimeTrip]:
    """Decode the binary GTFS Realtime trip-updates feed."""
    message = FeedMessage()
    try:
        message.ParseFromString(payload)
    except DecodeError as err:
        raise ValueError("The realtime feed is not valid GTFS Realtime") from err

    result: dict[tuple[str, str], RealtimeTrip] = {}
    for entity in message.entity:
        if not entity.HasField("trip_update"):
            continue
        update = entity.trip_update
        trip_descriptor = update.trip
        trip_id = trip_descriptor.trip_id
        if not trip_id:
            continue
        start_date = trip_descriptor.start_date
        cancelled = trip_descriptor.schedule_relationship == TRIP_CANCELED
        trip_delay = update.delay if update.HasField("delay") else None
        stop_updates: dict[tuple[int | None, str | None], RealtimeStopUpdate] = {}
        for stop_update in update.stop_time_update:
            stop_id = stop_update.stop_id or None
            stop_sequence = (
                stop_update.stop_sequence
                if stop_update.HasField("stop_sequence")
                else None
            )
            if stop_id is None and stop_sequence is None:
                continue
            arrival_timestamp, arrival_delay = _event_values(
                stop_update.arrival if stop_update.HasField("arrival") else None
            )
            departure_timestamp, departure_delay = _event_values(
                stop_update.departure if stop_update.HasField("departure") else None
            )
            occupancy = (
                _occupancy(stop_update.departure_occupancy_status)
                if stop_update.HasField("departure_occupancy_status")
                else None
            )
            stop_updates[(stop_sequence, stop_id)] = RealtimeStopUpdate(
                arrival_timestamp=arrival_timestamp,
                arrival_delay=arrival_delay,
                departure_timestamp=departure_timestamp,
                departure_delay=departure_delay,
                skipped=(stop_update.schedule_relationship == STOP_SKIPPED),
                occupancy=occupancy,
                occupancy_breakdowns=(
                    [
                        {
                            "type": "carriage",
                            "label": "Carriages",
                            "items": carriages,
                        }
                    ]
                    if (carriages := _carriage_details(stop_update))
                    else []
                ),
                stop_sequence=stop_sequence,
                stop_id=stop_id,
            )
        result[(trip_id, start_date)] = RealtimeTrip(
            cancelled=cancelled,
            trip_delay=trip_delay,
            stops=stop_updates,
            trip_id=trip_id,
            service_date=start_date,
        )
    return result


def parse_vehicle_positions(payload: bytes) -> dict[tuple[str, str], str]:
    """Decode current vehicle occupancy, keyed by GTFS trip and service date."""
    message = FeedMessage()
    try:
        message.ParseFromString(payload)
    except DecodeError as err:
        raise ValueError(
            "The vehicle-position feed is not valid GTFS Realtime"
        ) from err

    result: dict[tuple[str, str], str] = {}
    for entity in message.entity:
        if not entity.HasField("vehicle"):
            continue
        vehicle = entity.vehicle
        trip = vehicle.trip
        if not trip.trip_id or not vehicle.HasField("occupancy_status"):
            continue
        occupancy = _occupancy(vehicle.occupancy_status)
        if occupancy is not None:
            start_date = trip.start_date if trip.HasField("start_date") else ""
            result[(trip.trip_id, start_date)] = occupancy
    return result


def _event_values(event: Any) -> tuple[int | None, int | None]:
    """Extract a validated GTFS Realtime stop-event time and delay."""
    timestamp = event.time if event is not None and event.HasField("time") else None
    if timestamp is not None:
        if timestamp < 0:
            timestamp = None
        else:
            try:
                datetime.fromtimestamp(timestamp, tz=timezone.utc)
            except OverflowError, OSError, ValueError:
                timestamp = None
    delay = event.delay if event is not None and event.HasField("delay") else None
    return timestamp, delay
