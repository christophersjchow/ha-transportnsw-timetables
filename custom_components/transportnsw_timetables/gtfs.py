"""Parse GTFS schedules and overlay TfNSW GTFS Realtime updates."""

from __future__ import annotations

import csv
import io
import zipfile
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone, tzinfo
from typing import Any, Iterator
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from google.protobuf.message import DecodeError

from .const import MAX_DEPARTURES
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


@dataclass(frozen=True)
class StopTime:
    """One scheduled stop time at a platform."""

    trip_id: str
    stop_id: str
    departure_time: str
    sequence: int
    platform: str
    arrival_time: str = ""


@dataclass(frozen=True)
class Journey:
    """One configured direct journey between two stations."""

    journey_id: str
    origin_stop_id: str
    destination_stop_id: str


@dataclass(frozen=True)
class RealtimeStopUpdate:
    """A realtime estimate and occupancy for one stop on a trip."""

    arrival_timestamp: int | None = None
    arrival_delay: int | None = None
    departure_timestamp: int | None = None
    departure_delay: int | None = None
    skipped: bool = False
    occupancy: str | None = None
    occupancy_breakdowns: list[dict[str, Any]] = field(default_factory=list)


@dataclass(frozen=True)
class RealtimeTrip:
    """Realtime trip-level status and stop updates."""

    cancelled: bool = False
    trip_delay: int | None = None
    stops: dict[str, RealtimeStopUpdate] = field(default_factory=dict)


def _rows(archive: zipfile.ZipFile, filename: str) -> Iterator[dict[str, str]]:
    """Stream a GTFS CSV file from a bundle, tolerating a top-level folder."""
    member = next(
        (name for name in archive.namelist() if name.rsplit("/", 1)[-1] == filename),
        None,
    )
    if member is None:
        return
    with archive.open(member) as raw:
        text = io.TextIOWrapper(raw, encoding="utf-8-sig", newline="")
        yield from csv.DictReader(text)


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
            all_stops = [
                stop
                for row in _rows(archive, "stops.txt")
                if (stop := _stop(row)) is not None
            ]
    except (zipfile.BadZipFile, csv.Error, UnicodeDecodeError) as err:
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


@dataclass
class GtfsSchedule:
    """The timetable rows needed to build journeys for selected stations."""

    stops: dict[str, Stop]
    stop_options: list[Stop]
    routes: dict[str, Route]
    trips: dict[str, Trip]
    stop_times: dict[str, list[StopTime]]
    calendar: dict[str, dict[str, str]]
    calendar_dates: dict[date, dict[str, int]]
    timezone: tzinfo

    @classmethod
    def from_zip(cls, bundle: bytes, selected_stop_ids: set[str]) -> GtfsSchedule:
        """Parse selected stations' stop times and their referenced GTFS rows."""
        if not selected_stop_ids:
            raise ValueError("At least one station must be selected")
        try:
            with zipfile.ZipFile(io.BytesIO(bundle)) as archive:
                feed_timezone = _feed_timezone(archive)
                all_stops = [
                    stop
                    for row in _rows(archive, "stops.txt")
                    if (stop := _stop(row)) is not None
                ]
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
                if len(stops) != len(selected_stop_ids):
                    raise ValueError(
                        "One or more selected station IDs are not in the feed"
                    )

                # A journey endpoint includes stop times at its child platforms.
                platform_to_station = {
                    stop_id: stop_id for stop_id in selected_stop_ids
                }
                for stop in all_stops:
                    if stop.parent_station in selected_stop_ids:
                        platform_to_station[stop.stop_id] = stop.parent_station

                stop_times: dict[str, list[StopTime]] = {
                    stop_id: [] for stop_id in selected_stop_ids
                }
                trip_ids: set[str] = set()
                for row in _rows(archive, "stop_times.txt"):
                    source_stop_id = row.get("stop_id", "")
                    station_id = platform_to_station.get(source_stop_id)
                    trip_id = row.get("trip_id", "")
                    if station_id is None or not trip_id:
                        continue
                    source_stop = stop_lookup.get(source_stop_id)
                    if source_stop is None:
                        continue
                    trip_ids.add(trip_id)
                    stop_times[station_id].append(
                        StopTime(
                            trip_id=trip_id,
                            stop_id=source_stop_id,
                            departure_time=(
                                row.get("departure_time", "")
                                or row.get("arrival_time", "")
                            ),
                            sequence=int(row.get("stop_sequence", "0") or 0),
                            platform=source_stop.platform,
                            arrival_time=(
                                row.get("arrival_time", "")
                                or row.get("departure_time", "")
                            ),
                        )
                    )

                trips: dict[str, Trip] = {}
                route_ids: set[str] = set()
                service_ids: set[str] = set()
                for row in _rows(archive, "trips.txt"):
                    trip_id = row.get("trip_id", "")
                    if trip_id not in trip_ids:
                        continue
                    route_id = row.get("route_id", "")
                    service_id = row.get("service_id", "")
                    trips[trip_id] = Trip(
                        trip_id=trip_id,
                        route_id=route_id,
                        service_id=service_id,
                        headsign=_cell(row, "trip_headsign"),
                    )
                    route_ids.add(route_id)
                    service_ids.add(service_id)

                routes = {}
                for row in _rows(archive, "routes.txt"):
                    route_id = row.get("route_id", "")
                    if route_id not in route_ids:
                        continue
                    raw_color = _cell(row, "route_color")
                    routes[route_id] = Route(
                        route_id=route_id,
                        short_name=_cell(row, "route_short_name"),
                        long_name=_cell(row, "route_long_name"),
                        route_type=int(row.get("route_type", "3") or 3),
                        color=f"#{raw_color}" if raw_color else "",
                    )

                calendar = {}
                for row in _rows(archive, "calendar.txt"):
                    service = _calendar_row(row)
                    if service and service["service_id"] in service_ids:
                        calendar[service["service_id"]] = service
                calendar_dates: dict[date, dict[str, int]] = {}
                for row in _rows(archive, "calendar_dates.txt"):
                    service_id = _cell(row, "service_id")
                    if service_id not in service_ids:
                        continue
                    try:
                        exception_date = datetime.strptime(
                            _cell(row, "date"), "%Y%m%d"
                        ).date()
                        exception_type = int(_cell(row, "exception_type"))
                    except ValueError:
                        continue
                    if exception_type in {1, 2}:
                        calendar_dates.setdefault(exception_date, {})[service_id] = (
                            exception_type
                        )
        except (
            zipfile.BadZipFile,
            csv.Error,
            UnicodeDecodeError,
            KeyError,
            TypeError,
            ValueError,
        ) as err:
            if isinstance(err, ValueError) and str(err).startswith(
                "One or more selected"
            ):
                raise
            raise ValueError("The timetable archive is malformed") from err

        for rows in stop_times.values():
            rows.sort(key=lambda item: item.sequence)
        return cls(
            stops=stops,
            stop_options=sorted(
                options, key=lambda stop: (stop.name.casefold(), stop.stop_id)
            ),
            routes=routes,
            trips=trips,
            stop_times=stop_times,
            calendar=calendar,
            calendar_dates=calendar_dates,
            timezone=feed_timezone,
        )

    def has_direct_journey(self, origin_stop_id: str, destination_stop_id: str) -> bool:
        """Check whether any scheduled trip calls at origin before destination."""
        destination_sequences: dict[str, list[int]] = {}
        for stop_time in self.stop_times.get(destination_stop_id, []):
            destination_sequences.setdefault(stop_time.trip_id, []).append(
                stop_time.sequence
            )
        for origin_time in self.stop_times.get(origin_stop_id, []):
            trip = self.trips.get(origin_time.trip_id)
            if trip is None or trip.route_id not in self.routes:
                continue
            if any(
                sequence > origin_time.sequence
                for sequence in destination_sequences.get(origin_time.trip_id, [])
            ):
                return True
        return False

    def journeys(
        self,
        now: datetime,
        realtime: dict[tuple[str, str], RealtimeTrip],
        journeys: Mapping[str, Journey],
    ) -> dict[str, list[dict[str, Any]]]:
        """Build upcoming direct trips for every configured origin and destination."""
        local_now = now.astimezone(self.timezone)
        results: dict[str, list[tuple[datetime, dict[str, Any]]]] = {
            journey_id: [] for journey_id in journeys
        }
        service_days = (
            local_now.date() - timedelta(days=1),
            local_now.date(),
            local_now.date() + timedelta(days=1),
        )
        destination_times: dict[tuple[str, str], list[StopTime]] = {}
        for journey in journeys.values():
            for stop_time in self.stop_times.get(journey.destination_stop_id, []):
                destination_times.setdefault(
                    (journey.journey_id, stop_time.trip_id), []
                ).append(stop_time)

        for service_day in service_days:
            active_services = self._active_services(service_day)
            service_date = service_day.strftime("%Y%m%d")
            for journey_id, journey in journeys.items():
                origin = self.stops.get(journey.origin_stop_id)
                destination = self.stops.get(journey.destination_stop_id)
                if origin is None or destination is None:
                    continue
                for stop_time in self.stop_times.get(journey.origin_stop_id, []):
                    trip = self.trips.get(stop_time.trip_id)
                    if trip is None or trip.service_id not in active_services:
                        continue
                    next_stop = next(
                        (
                            candidate
                            for candidate in destination_times.get(
                                (journey_id, stop_time.trip_id), []
                            )
                            if candidate.sequence > stop_time.sequence
                        ),
                        None,
                    )
                    if next_stop is None or not stop_time.departure_time:
                        continue
                    scheduled = _service_time(
                        service_day, stop_time.departure_time, self.timezone
                    )
                    scheduled_arrival = (
                        _service_time(
                            service_day, next_stop.arrival_time, self.timezone
                        )
                        if next_stop.arrival_time
                        else None
                    )
                    status = realtime.get((trip.trip_id, service_date))
                    if status is None:
                        status = realtime.get((trip.trip_id, ""))
                    origin_update = (
                        status.stops.get(stop_time.stop_id) if status else None
                    )
                    destination_update = (
                        status.stops.get(next_stop.stop_id) if status else None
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
                            trip_delay=status.trip_delay if status else None,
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
                        "headsign": destination.name,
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
                    if status and status.cancelled:
                        item["cancelled"] = True
                    if route.color:
                        item["color"] = route.color
                    if stop_time.platform:
                        item["platform"] = stop_time.platform
                    if origin_update and origin_update.occupancy is not None:
                        item["occupancy"] = origin_update.occupancy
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
    """Convert GTFS time, including values beyond 24:00, to a local timestamp."""
    try:
        hours, minutes, seconds = (int(part) for part in value.split(":"))
    except (ValueError, TypeError) as err:
        raise ValueError(f"Invalid GTFS time: {value}") from err
    if hours < 0 or minutes not in range(60) or seconds not in range(60):
        raise ValueError(f"Invalid GTFS time: {value}")
    midnight = datetime.combine(service_day, time.min, tzinfo=timezone)
    return midnight + timedelta(hours=hours, minutes=minutes, seconds=seconds)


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
            return scheduled + timedelta(seconds=delay)
    if trip_delay is not None:
        return scheduled + timedelta(seconds=trip_delay)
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
        stop_updates: dict[str, RealtimeStopUpdate] = {}
        for stop_update in update.stop_time_update:
            if not stop_update.stop_id:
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
            stop_updates[stop_update.stop_id] = RealtimeStopUpdate(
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
            )
        result[(trip_id, start_date)] = RealtimeTrip(
            cancelled=cancelled,
            trip_delay=trip_delay,
            stops=stop_updates,
        )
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
