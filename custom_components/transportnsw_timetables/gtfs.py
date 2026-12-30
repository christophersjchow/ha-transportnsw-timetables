"""Parse GTFS schedules and overlay TfNSW GTFS Realtime updates."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, time, timezone, tzinfo
from typing import Any

from google.protobuf.message import DecodeError

from .departure import Departure, format_departures_v2
from .gtfs_archive import (
    GtfsArchiveError as GtfsArchiveError,
    _stop as _stop,
    available_stops,
)
from .gtfs_models import (
    DestinationStopGroup,
    Journey,
    Route,
    Stop,
    StopTime,
    Trip,
)
from .gtfs_schedule_loader import load_schedule
from .matching import (
    JourneyMatch,
    JourneyMatcher,
    gtfs_time_seconds as gtfs_time_seconds,
)
from .realtime_matching import RealtimeStopUpdate, RealtimeTrip
from .tfnsw_realtime import (
    CARRIAGE_PREDICTIVE_OCCUPANCY,
    FeedMessage,
    STOP_SKIPPED,
    TRIP_CANCELED,
)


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
    def from_zip(cls, bundle: bytes, selected_stop_ids: set[str]) -> GtfsSchedule:
        """Parse selected stations' stop times and their referenced GTFS rows."""
        parsed = load_schedule(bundle, selected_stop_ids)
        return cls(
            stops=parsed.stops,
            stop_options=parsed.stop_options,
            routes=parsed.routes,
            trips=parsed.trips,
            stop_times=parsed.stop_times,
            trip_stop_times=parsed.trip_stop_times,
            trips_by_block=parsed.trips_by_block,
            calendar=parsed.calendar,
            calendar_dates=parsed.calendar_dates,
            timezone=parsed.timezone,
            missing_stop_ids=parsed.missing_stop_ids,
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

    def journeys(
        self,
        now: datetime,
        realtime: dict[tuple[str, str], RealtimeTrip],
        journeys: Mapping[str, Journey],
        vehicle_occupancy: Mapping[tuple[str, str], str] | None = None,
    ) -> dict[str, list[dict[str, Any]]]:
        """Build Departures v2 rows for every configured journey."""
        return {
            journey_id: format_departures_v2(departures)
            for journey_id, departures in self.departure_values(
                now, realtime, journeys, vehicle_occupancy
            ).items()
        }

    def departure_values(
        self,
        now: datetime,
        realtime: dict[tuple[str, str], RealtimeTrip],
        journeys: Mapping[str, Journey],
        vehicle_occupancy: Mapping[tuple[str, str], str] | None = None,
    ) -> dict[str, list[Departure]]:
        """Build typed departures before the card serialization boundary."""
        from .departure_projection import project_departures

        return project_departures(self, now, realtime, journeys, vehicle_occupancy)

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
