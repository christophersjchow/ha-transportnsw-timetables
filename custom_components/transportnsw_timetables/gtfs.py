"""Read the Sydney Trains GTFS timetable and overlay GTFS Realtime updates."""

from __future__ import annotations

import csv
import io
import zipfile
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, tzinfo
from typing import Any

from google.protobuf.message import DecodeError
from google.transit import gtfs_realtime_pb2

from .const import MAX_DEPARTURES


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
    """One scheduled departure from a platform."""

    trip_id: str
    stop_id: str
    departure_time: str
    sequence: int
    platform: str


@dataclass(frozen=True)
class RealtimeStopUpdate:
    """A realtime estimate for one stop on a trip."""

    timestamp: int | None = None
    delay: int | None = None
    skipped: bool = False


@dataclass(frozen=True)
class RealtimeTrip:
    """Realtime trip-level status and stop updates."""

    cancelled: bool = False
    trip_delay: int | None = None
    stops: dict[str, RealtimeStopUpdate] = field(default_factory=dict)


def _rows(archive: zipfile.ZipFile, filename: str) -> list[dict[str, str]]:
    """Read a GTFS CSV file from a bundle, tolerating a top-level folder."""
    member = next(
        (
            name
            for name in archive.namelist()
            if name.rsplit("/", 1)[-1] == filename
        ),
        None,
    )
    if member is None:
        return []
    with archive.open(member) as raw:
        text = io.TextIOWrapper(raw, encoding="utf-8-sig", newline="")
        return list(csv.DictReader(text))


def _stop(row: dict[str, str]) -> Stop | None:
    """Build a stop record from a GTFS row."""
    stop_id = row.get("stop_id", "").strip()
    name = row.get("stop_name", "").strip()
    if not stop_id or not name:
        return None
    return Stop(
        stop_id=stop_id,
        name=name,
        code=row.get("stop_code", "").strip(),
        platform=row.get("platform_code", "").strip(),
        parent_station=row.get("parent_station", "").strip(),
        location_type=row.get("location_type", "").strip(),
    )


def available_stops(bundle: bytes) -> list[Stop]:
    """Return selectable station rows, preferring station parents to platforms."""
    with zipfile.ZipFile(io.BytesIO(bundle)) as archive:
        all_stops = [
            stop
            for row in _rows(archive, "stops.txt")
            if (stop := _stop(row)) is not None
        ]
    stations = [
        stop
        for stop in all_stops
        if stop.location_type == "1" or not stop.parent_station
    ]
    return sorted(stations, key=lambda stop: (stop.name.casefold(), stop.stop_id))


@dataclass
class GtfsSchedule:
    """The timetable rows needed to build boards for selected stations."""

    stops: dict[str, Stop]
    stop_options: list[Stop]
    routes: dict[str, Route]
    trips: dict[str, Trip]
    stop_times: dict[str, list[StopTime]]
    calendar: dict[str, dict[str, str]]
    calendar_dates: dict[date, dict[str, int]]

    @classmethod
    def from_zip(cls, bundle: bytes, selected_stop_ids: set[str]) -> GtfsSchedule:
        """Parse selected stations' stop times and their referenced GTFS rows."""
        try:
            with zipfile.ZipFile(io.BytesIO(bundle)) as archive:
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
                    raise ValueError("One or more selected station IDs are not in the feed")

                # A station board includes stop times at its child platforms.
                platform_to_station = {
                    stop_id: station_id
                    for station_id in selected_stop_ids
                    for stop_id in (station_id,)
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
                    trip_ids.add(trip_id)
                    source_stop = stop_lookup[source_stop_id]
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
                        headsign=row.get("trip_headsign", "").strip(),
                    )
                    route_ids.add(route_id)
                    service_ids.add(service_id)

                routes = {}
                for row in _rows(archive, "routes.txt"):
                    route_id = row.get("route_id", "")
                    if route_id not in route_ids:
                        continue
                    raw_color = row.get("route_color", "").strip()
                    routes[route_id] = Route(
                        route_id=route_id,
                        short_name=row.get("route_short_name", "").strip(),
                        long_name=row.get("route_long_name", "").strip(),
                        route_type=int(row.get("route_type", "3") or 3),
                        color=f"#{raw_color}" if raw_color else "",
                    )

                calendar = {
                    row["service_id"]: row
                    for row in _rows(archive, "calendar.txt")
                    if row.get("service_id") in service_ids
                }
                calendar_dates: dict[date, dict[str, int]] = {}
                for row in _rows(archive, "calendar_dates.txt"):
                    service_id = row.get("service_id", "")
                    if service_id not in service_ids:
                        continue
                    exception_date = datetime.strptime(row["date"], "%Y%m%d").date()
                    calendar_dates.setdefault(exception_date, {})[service_id] = int(
                        row.get("exception_type", "0")
                    )
        except (zipfile.BadZipFile, csv.Error, UnicodeDecodeError, KeyError) as err:
            raise ValueError("The timetable archive is malformed") from err

        for rows in stop_times.values():
            rows.sort(key=lambda item: item.sequence)
        return cls(
            stops=stops,
            stop_options=options,
            routes=routes,
            trips=trips,
            stop_times=stop_times,
            calendar=calendar,
            calendar_dates=calendar_dates,
        )

    def departures(
        self,
        now: datetime,
        timezone: tzinfo,
        realtime: dict[tuple[str, str], RealtimeTrip],
    ) -> dict[str, list[dict[str, Any]]]:
        """Build upcoming departures for every configured station."""
        results: dict[str, list[tuple[datetime, dict[str, Any]]]] = {
            stop_id: [] for stop_id in self.stops
        }
        service_days = (
            now.date() - timedelta(days=1),
            now.date(),
            now.date() + timedelta(days=1),
        )
        for service_day in service_days:
            active_services = self._active_services(service_day)
            service_date = service_day.strftime("%Y%m%d")
            for station_id, times in self.stop_times.items():
                for stop_time in times:
                    trip = self.trips.get(stop_time.trip_id)
                    if trip is None or trip.service_id not in active_services:
                        continue
                    if not stop_time.departure_time:
                        continue
                    scheduled = _service_time(
                        service_day, stop_time.departure_time, timezone
                    )
                    if scheduled < now - timedelta(minutes=1):
                        continue

                    status = realtime.get((trip.trip_id, service_date))
                    if status is None:
                        status = realtime.get((trip.trip_id, ""))
                    stop_update = status.stops.get(stop_time.stop_id) if status else None
                    if stop_update and stop_update.skipped:
                        continue

                    estimated = scheduled
                    if stop_update and stop_update.timestamp is not None:
                        estimated = datetime.fromtimestamp(
                            stop_update.timestamp, tz=timezone
                        )
                    elif stop_update and stop_update.delay is not None:
                        estimated += timedelta(seconds=stop_update.delay)
                    elif status and status.trip_delay is not None:
                        estimated += timedelta(seconds=status.trip_delay)
                    if estimated < now - timedelta(minutes=1):
                        continue

                    route = self.routes.get(trip.route_id)
                    if route is None:
                        continue
                    item: dict[str, Any] = {
                        "id": (
                            f"tfnsw:{station_id}:{trip.trip_id}:"
                            f"{service_date}:{stop_time.sequence}"
                        ),
                        "line": route.short_name or route.long_name,
                        "mode": _route_mode(route.route_type),
                        "headsign": trip.headsign,
                        "scheduled": scheduled.isoformat(),
                        "estimated": estimated.isoformat(),
                        "realtime": bool(
                            status
                            and (stop_update or status.trip_delay is not None or status.cancelled)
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
                    results[station_id].append((estimated, item))

        return {
            station_id: [
                item
                for _, item in sorted(departures, key=lambda value: value[0])[
                    :MAX_DEPARTURES
                ]
            ]
            for station_id, departures in results.items()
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
    hours, minutes, seconds = (int(part) for part in value.split(":"))
    midnight = datetime.combine(service_day, time.min, tzinfo=timezone)
    return midnight + timedelta(hours=hours, minutes=minutes, seconds=seconds)


def _route_mode(route_type: int) -> str:
    """Map common base and TfNSW extended GTFS route types to card modes."""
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


def parse_trip_updates(payload: bytes) -> dict[tuple[str, str], RealtimeTrip]:
    """Decode the binary GTFS Realtime trip-updates feed."""
    message = gtfs_realtime_pb2.FeedMessage()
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
        cancelled = (
            trip_descriptor.schedule_relationship
            == gtfs_realtime_pb2.TripDescriptor.CANCELED
        )
        trip_delay = update.delay if update.HasField("delay") else None
        stop_updates: dict[str, RealtimeStopUpdate] = {}
        for stop_update in update.stop_time_update:
            if not stop_update.stop_id:
                continue
            event = None
            if stop_update.HasField("departure"):
                event = stop_update.departure
            elif stop_update.HasField("arrival"):
                event = stop_update.arrival
            timestamp = event.time if event and event.HasField("time") else None
            delay = event.delay if event and event.HasField("delay") else None
            stop_updates[stop_update.stop_id] = RealtimeStopUpdate(
                timestamp=timestamp,
                delay=delay,
                skipped=(
                    stop_update.schedule_relationship
                    == gtfs_realtime_pb2.StopTimeUpdate.SKIPPED
                ),
            )
        result[(trip_id, start_date)] = RealtimeTrip(
            cancelled=cancelled,
            trip_delay=trip_delay,
            stops=stop_updates,
        )
    return result
