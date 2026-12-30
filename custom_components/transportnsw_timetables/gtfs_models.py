"""Typed rows and parser results for GTFS schedule data."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, tzinfo


@dataclass(frozen=True)
class Stop:
    """A GTFS station or platform."""

    stop_id: str
    name: str
    code: str
    platform: str
    parent_station: str
    location_type: str
    latitude: float | None = None
    longitude: float | None = None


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
    shape_id: str = ""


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
    shape_dist_traveled: float | None = None


@dataclass(frozen=True, slots=True)
class ShapePoint:
    """One validated point in a GTFS journey shape."""

    sequence: int
    latitude: float
    longitude: float
    distance_traveled: float | None = None


@dataclass(frozen=True)
class Journey:
    """One configured direct journey from a boarding stop to a destination."""

    journey_id: str
    origin_stop_id: str
    destination_stop_id: str
    destination_stop_ids: tuple[str, ...] = ()
    destination_name: str = ""
    journey_name: str = ""

    @property
    def all_destination_stop_ids(self) -> tuple[str, ...]:
        """Return the destination stop group, with legacy single-stop fallback."""
        return self.destination_stop_ids or (self.destination_stop_id,)


@dataclass(frozen=True, slots=True)
class ParsedGtfsSchedule:
    """Validated schedule rows ready to build the runtime timetable facade."""

    stops: dict[str, Stop]
    routes: dict[str, Route]
    trips: dict[str, Trip]
    stop_times: dict[str, list[StopTime]]
    trip_stop_times: dict[str, list[StopTime]]
    trips_by_block: dict[tuple[str, str], list[Trip]]
    calendar: dict[str, dict[str, str]]
    calendar_dates: dict[date, dict[str, int]]
    timezone: tzinfo
    missing_stop_ids: frozenset[str]
    stop_details: dict[str, Stop] = field(default_factory=dict)
    shapes: dict[str, tuple[ShapePoint, ...]] = field(default_factory=dict)
