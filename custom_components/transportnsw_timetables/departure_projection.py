"""Project a GTFS revision and live updates into typed departures."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from .const import MAX_DEPARTURES
from .departure import Departure
from .gtfs import (
    GtfsSchedule,
    Journey,
    Stop,
    StopTime,
    _estimated_time,
    _route_mode,
    _service_time,
)
from .matching import JourneyMatch
from .realtime_matching import (
    RealtimeStopMatcher,
    RealtimeStopUpdate,
    RealtimeTrip,
    ScheduledOccurrence,
    resolve_realtime_updates,
)


@dataclass(frozen=True, slots=True)
class _OccurrenceIndex:
    """Prepared schedule occurrences and their realtime match indexes."""

    by_trip_stop: Mapping[tuple[str, str, int, str], ScheduledOccurrence]
    realtime_by_trip_date: Mapping[tuple[str, str], RealtimeTrip]
    stop_matchers: Mapping[tuple[str, str], RealtimeStopMatcher]


@dataclass(frozen=True, slots=True)
class _DepartureTiming:
    """Scheduled and estimated times resolved for one matched trip."""

    scheduled: datetime
    estimated: datetime
    scheduled_arrival: datetime | None
    estimated_arrival: datetime | None
    origin_update: RealtimeStopUpdate | None
    status: RealtimeTrip | None
    arrival_status: RealtimeTrip | None


def project_departures(
    schedule: GtfsSchedule,
    now: datetime,
    realtime: Mapping[tuple[str, str], RealtimeTrip],
    journeys: Mapping[str, Journey],
    vehicle_occupancy: Mapping[tuple[str, str], str] | None = None,
) -> dict[str, list[Departure]]:
    """Build sorted upcoming departures without serializing timestamps."""
    local_now = now.astimezone(schedule.timezone)
    service_days = (
        local_now.date() - timedelta(days=1),
        local_now.date(),
        local_now.date() + timedelta(days=1),
    )
    service_dates = {day: day.strftime("%Y%m%d") for day in service_days}
    active_services = {day: schedule._active_services(day) for day in service_days}
    matches_by_journey, destinations_by_journey = _match_journeys(schedule, journeys)
    relevant_trip_ids = _relevant_trip_ids(matches_by_journey)
    occurrence_index = _build_occurrence_index(
        schedule,
        service_days,
        service_dates,
        active_services,
        relevant_trip_ids,
        realtime,
        journeys,
        local_now,
    )
    results: dict[str, list[tuple[datetime, Departure]]] = {
        journey_id: [] for journey_id in journeys
    }
    for service_day in service_days:
        _project_service_day(
            schedule,
            service_day,
            service_dates[service_day],
            active_services[service_day],
            local_now,
            realtime,
            journeys,
            matches_by_journey,
            destinations_by_journey,
            occurrence_index,
            vehicle_occupancy,
            results,
        )
    return {
        journey_id: [
            departure
            for _, departure in sorted(
                departures, key=lambda value: (value[0], value[1].id)
            )[:MAX_DEPARTURES]
        ]
        for journey_id, departures in results.items()
    }


def _match_journeys(
    schedule: GtfsSchedule, journeys: Mapping[str, Journey]
) -> tuple[dict[str, tuple[JourneyMatch, ...]], dict[str, Stop | None]]:
    """Resolve selected destination rows and matching trips once per journey."""
    matches_by_journey: dict[str, tuple[JourneyMatch, ...]] = {}
    destinations_by_journey: dict[str, Stop | None] = {}
    for journey_id, journey in journeys.items():
        destination = _destination_stop(schedule, journey)
        destinations_by_journey[journey_id] = destination
        matches_by_journey[journey_id] = (
            schedule.match(journey.origin_stop_id, journey.all_destination_stop_ids)
            if journey.origin_stop_id in schedule.stops and destination is not None
            else ()
        )
    return matches_by_journey, destinations_by_journey


def _destination_stop(schedule: GtfsSchedule, journey: Journey) -> Stop | None:
    """Use the configured stop when present, then the first available group member."""
    destination = schedule.stops.get(journey.destination_stop_id)
    if destination is not None:
        return destination
    return next(
        (
            schedule.stops[stop_id]
            for stop_id in journey.all_destination_stop_ids
            if stop_id in schedule.stops
        ),
        None,
    )


def _relevant_trip_ids(
    matches_by_journey: Mapping[str, tuple[JourneyMatch, ...]],
) -> set[str]:
    """Collect the trip IDs needed to match departure and arrival events."""
    return {
        trip.trip_id
        for matches in matches_by_journey.values()
        for match in matches
        for trip in (match.boarding_trip, match.arrival_trip)
    }


def _build_occurrence_index(
    schedule: GtfsSchedule,
    service_days: tuple[date, ...],
    service_dates: Mapping[date, str],
    active_services: Mapping[date, set[str]],
    relevant_trip_ids: set[str],
    realtime: Mapping[tuple[str, str], RealtimeTrip],
    journeys: Mapping[str, Journey],
    local_now: datetime,
) -> _OccurrenceIndex:
    """Prepare only the occurrences needed by configured journeys and live data."""
    if not realtime and len(journeys) == 1:
        return _OccurrenceIndex({}, {}, {})
    occurrences = _scheduled_occurrences(
        schedule,
        service_days,
        service_dates,
        active_services,
        relevant_trip_ids,
    )
    return _index_occurrences(occurrences, realtime, local_now)


def _scheduled_occurrences(
    schedule: GtfsSchedule,
    service_days: tuple[date, ...],
    service_dates: Mapping[date, str],
    active_services: Mapping[date, set[str]],
    relevant_trip_ids: set[str],
) -> list[ScheduledOccurrence]:
    """Build timestamps for selected trips so shared rows only convert once."""
    occurrences: list[ScheduledOccurrence] = []
    for service_day in service_days:
        for trip_id in relevant_trip_ids:
            trip = schedule.trips.get(trip_id)
            if trip is None or trip.service_id not in active_services[service_day]:
                continue
            occurrences.extend(
                _trip_occurrences(
                    schedule,
                    trip_id,
                    service_day,
                    service_dates[service_day],
                )
            )
    return occurrences


def _trip_occurrences(
    schedule: GtfsSchedule,
    trip_id: str,
    service_day: date,
    service_date: str,
) -> list[ScheduledOccurrence]:
    """Convert one trip's scheduled stop times into datetime occurrences."""
    occurrences: list[ScheduledOccurrence] = []
    for stop_time in schedule.trip_stop_times.get(trip_id, ()):
        try:
            arrival = (
                _service_time(service_day, stop_time.arrival_time, schedule.timezone)
                if stop_time.arrival_time
                else None
            )
            departure = (
                _service_time(service_day, stop_time.departure_time, schedule.timezone)
                if stop_time.departure_time
                else None
            )
        except ValueError:
            continue
        occurrences.append(
            ScheduledOccurrence(
                trip_id=trip_id,
                service_date=service_date,
                stop_id=stop_time.stop_id,
                stop_sequence=stop_time.sequence,
                arrival=arrival,
                departure=departure,
            )
        )
    return occurrences


def _index_occurrences(
    occurrences: list[ScheduledOccurrence],
    realtime: Mapping[tuple[str, str], RealtimeTrip],
    local_now: datetime,
) -> _OccurrenceIndex:
    """Index stop occurrences and prepare realtime event matchers."""
    realtime_by_trip_date = resolve_realtime_updates(realtime, occurrences, local_now)
    occurrence_lists: dict[tuple[str, str], list[ScheduledOccurrence]] = {}
    by_trip_stop: dict[tuple[str, str, int, str], ScheduledOccurrence] = {}
    for occurrence in occurrences:
        occurrence_lists.setdefault(
            (occurrence.trip_id, occurrence.service_date), []
        ).append(occurrence)
        by_trip_stop.setdefault(
            (
                occurrence.trip_id,
                occurrence.service_date,
                occurrence.stop_sequence,
                occurrence.stop_id,
            ),
            occurrence,
        )
    occurrences_by_trip_date = {
        key: tuple(values) for key, values in occurrence_lists.items()
    }
    stop_matchers = {
        key: RealtimeStopMatcher(status, occurrences_by_trip_date[key])
        for key, status in realtime_by_trip_date.items()
        if key in occurrences_by_trip_date and status.stops
    }
    return _OccurrenceIndex(by_trip_stop, realtime_by_trip_date, stop_matchers)


def _project_service_day(
    schedule: GtfsSchedule,
    service_day: date,
    service_date: str,
    active_services: set[str],
    local_now: datetime,
    realtime: Mapping[tuple[str, str], RealtimeTrip],
    journeys: Mapping[str, Journey],
    matches_by_journey: Mapping[str, tuple[JourneyMatch, ...]],
    destinations_by_journey: Mapping[str, Stop | None],
    occurrence_index: _OccurrenceIndex,
    vehicle_occupancy: Mapping[tuple[str, str], str] | None,
    results: dict[str, list[tuple[datetime, Departure]]],
) -> None:
    """Append all selected departures from one service day."""
    for journey_id, journey in journeys.items():
        _project_journey_day(
            schedule,
            service_day,
            service_date,
            active_services,
            local_now,
            realtime,
            journey_id,
            journey,
            matches_by_journey[journey_id],
            destinations_by_journey[journey_id],
            occurrence_index,
            vehicle_occupancy,
            results[journey_id],
        )


def _project_journey_day(
    schedule: GtfsSchedule,
    service_day: date,
    service_date: str,
    active_services: set[str],
    local_now: datetime,
    realtime: Mapping[tuple[str, str], RealtimeTrip],
    journey_id: str,
    journey: Journey,
    matches: tuple[JourneyMatch, ...],
    destination: Stop | None,
    occurrence_index: _OccurrenceIndex,
    vehicle_occupancy: Mapping[tuple[str, str], str] | None,
    results: list[tuple[datetime, Departure]],
) -> None:
    """Append one journey's departures for one service day."""
    origin = schedule.stops.get(journey.origin_stop_id)
    if origin is None or destination is None:
        return
    for match in matches:
        if match.boarding_trip.service_id not in active_services:
            continue
        timing = _departure_timing(
            schedule,
            service_day,
            service_date,
            local_now,
            match,
            occurrence_index,
        )
        if timing is None:
            continue
        departure = _typed_departure(
            schedule,
            journey_id,
            journey,
            origin.name,
            destination.name,
            match,
            timing,
            service_date,
            vehicle_occupancy,
            local_now,
        )
        if departure is not None:
            results.append((departure.estimated, departure))


def _departure_timing(
    schedule: GtfsSchedule,
    service_day: date,
    service_date: str,
    local_now: datetime,
    match: JourneyMatch,
    occurrence_index: _OccurrenceIndex,
) -> _DepartureTiming | None:
    """Resolve stop events, canceled/skipped status and estimated datetimes."""
    stop_time = match.boarding_stop
    trip = match.boarding_trip
    if not stop_time.departure_time:
        return None
    arrival_trip = match.arrival_trip
    next_stop = match.arrival_stop
    origin_occurrence = _origin_occurrence(
        schedule, service_day, service_date, stop_time, occurrence_index
    )
    destination_occurrence = _destination_occurrence(
        schedule,
        service_day,
        service_date,
        next_stop,
        arrival_trip.trip_id,
        occurrence_index,
    )
    status = occurrence_index.realtime_by_trip_date.get((trip.trip_id, service_date))
    arrival_status = occurrence_index.realtime_by_trip_date.get(
        (arrival_trip.trip_id, service_date)
    )
    origin_update = _stop_update(
        occurrence_index, (trip.trip_id, service_date), origin_occurrence
    )
    destination_update = _stop_update(
        occurrence_index,
        (arrival_trip.trip_id, service_date),
        destination_occurrence,
    )
    if _is_skipped(origin_update, destination_update):
        return None
    estimated = _estimated_time(
        origin_occurrence.departure,
        origin_update,
        event="departure",
        trip_delay=status.trip_delay if status else None,
        timezone=schedule.timezone,
    )
    if estimated < local_now - timedelta(minutes=1):
        return None
    estimated_arrival = _estimated_arrival(
        schedule, destination_occurrence, destination_update, arrival_status, status
    )
    return _DepartureTiming(
        scheduled=origin_occurrence.departure,
        estimated=estimated,
        scheduled_arrival=destination_occurrence.arrival,
        estimated_arrival=estimated_arrival,
        origin_update=origin_update,
        status=status,
        arrival_status=arrival_status,
    )


def _origin_occurrence(
    schedule: GtfsSchedule,
    service_day: date,
    service_date: str,
    stop_time: StopTime,
    occurrence_index: _OccurrenceIndex,
) -> ScheduledOccurrence:
    """Return the indexed boarding occurrence or build its static fallback."""
    occurrence = occurrence_index.by_trip_stop.get(
        (
            stop_time.trip_id,
            service_date,
            stop_time.sequence,
            stop_time.stop_id,
        )
    )
    if occurrence is not None and occurrence.departure is not None:
        return occurrence
    scheduled = _service_time(service_day, stop_time.departure_time, schedule.timezone)
    return ScheduledOccurrence(
        trip_id=stop_time.trip_id,
        service_date=service_date,
        stop_id=stop_time.stop_id,
        stop_sequence=stop_time.sequence,
        arrival=None,
        departure=scheduled,
    )


def _destination_occurrence(
    schedule: GtfsSchedule,
    service_day: date,
    service_date: str,
    stop_time: StopTime,
    trip_id: str,
    occurrence_index: _OccurrenceIndex,
) -> ScheduledOccurrence:
    """Return the indexed arrival occurrence or build its static fallback."""
    occurrence = occurrence_index.by_trip_stop.get(
        (trip_id, service_date, stop_time.sequence, stop_time.stop_id)
    )
    if occurrence is not None and occurrence.arrival is not None:
        return occurrence
    scheduled_arrival = (
        _service_time(service_day, stop_time.arrival_time, schedule.timezone)
        if stop_time.arrival_time
        else None
    )
    return ScheduledOccurrence(
        trip_id=trip_id,
        service_date=service_date,
        stop_id=stop_time.stop_id,
        stop_sequence=stop_time.sequence,
        arrival=scheduled_arrival,
        departure=None,
    )


def _stop_update(
    occurrence_index: _OccurrenceIndex,
    trip_key: tuple[str, str],
    occurrence: ScheduledOccurrence,
) -> RealtimeStopUpdate | None:
    """Match the stop update associated with one scheduled occurrence."""
    matcher = occurrence_index.stop_matchers.get(trip_key)
    return matcher.match(occurrence) if matcher else None


def _is_skipped(
    origin_update: RealtimeStopUpdate | None,
    destination_update: RealtimeStopUpdate | None,
) -> bool:
    """Reject the departure when either required stop is marked skipped."""
    return bool(
        (origin_update and origin_update.skipped)
        or (destination_update and destination_update.skipped)
    )


def _estimated_arrival(
    schedule: GtfsSchedule,
    occurrence: ScheduledOccurrence,
    update: RealtimeStopUpdate | None,
    arrival_status: RealtimeTrip | None,
    status: RealtimeTrip | None,
) -> datetime | None:
    """Estimate arrival while preferring destination and then trip delays."""
    if occurrence.arrival is None:
        return None
    trip_delay = (
        arrival_status.trip_delay
        if arrival_status and arrival_status.trip_delay is not None
        else status.trip_delay
        if status
        else None
    )
    return _estimated_time(
        occurrence.arrival,
        update,
        event="arrival",
        trip_delay=trip_delay,
        timezone=schedule.timezone,
    )


def _typed_departure(
    schedule: GtfsSchedule,
    journey_id: str,
    journey: Journey,
    origin_name: str,
    destination_name: str,
    match: JourneyMatch,
    timing: _DepartureTiming,
    service_date: str,
    vehicle_occupancy: Mapping[tuple[str, str], str] | None,
    local_now: datetime,
) -> Departure | None:
    """Project one matched trip into a value with no serialized fields."""
    trip = match.boarding_trip
    route = schedule.routes.get(trip.route_id)
    if route is None:
        return None
    occupancy = _vehicle_occupancy(
        vehicle_occupancy, trip.trip_id, service_date, timing.scheduled, local_now
    )
    if timing.origin_update and timing.origin_update.occupancy is not None:
        occupancy = timing.origin_update.occupancy
    return Departure(
        id=(
            f"tfnsw:{journey_id}:{trip.trip_id}:"
            f"{service_date}:{match.boarding_stop.sequence}"
        ),
        line=route.short_name or route.long_name,
        mode=_route_mode(route.route_type),
        origin=origin_name,
        headsign=journey.destination_name or destination_name,
        scheduled=timing.scheduled,
        estimated=timing.estimated,
        realtime=_has_realtime_departure(timing),
        delay=(int((timing.estimated - timing.scheduled).total_seconds()) or None),
        cancelled=bool(
            (timing.status and timing.status.cancelled)
            or (timing.arrival_status and timing.arrival_status.cancelled)
        ),
        color=route.color or None,
        platform=match.boarding_stop.platform or None,
        occupancy=occupancy,
        occupancy_breakdowns=(
            tuple(timing.origin_update.occupancy_breakdowns)
            if timing.origin_update
            else ()
        ),
        arrival_scheduled=(
            timing.scheduled_arrival if timing.estimated_arrival is not None else None
        ),
        arrival_estimated=timing.estimated_arrival,
        map_match_key=match.map_match_key,
    )


def _vehicle_occupancy(
    vehicle_occupancy: Mapping[tuple[str, str], str] | None,
    trip_id: str,
    service_date: str,
    scheduled: datetime,
    local_now: datetime,
) -> str | None:
    """Use today's vehicle result when start_date is absent, never guess ahead."""
    if vehicle_occupancy is None:
        return None
    occupancy = vehicle_occupancy.get((trip_id, service_date))
    if occupancy is None and scheduled.date() <= local_now.date():
        return vehicle_occupancy.get((trip_id, ""))
    return occupancy


def _has_realtime_departure(timing: _DepartureTiming) -> bool:
    """Report live data only when a relevant realtime field was supplied."""
    update = timing.origin_update
    status = timing.status
    return bool(
        status
        and (
            (
                update
                and (
                    update.departure_timestamp is not None
                    or update.arrival_timestamp is not None
                    or update.departure_delay is not None
                    or update.arrival_delay is not None
                )
            )
            or status.trip_delay is not None
            or status.cancelled
        )
    )
