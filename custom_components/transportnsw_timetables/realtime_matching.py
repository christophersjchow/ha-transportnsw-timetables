"""Pure matching of GTFS Realtime events to scheduled trip occurrences."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any


@dataclass(frozen=True)
class RealtimeStopUpdate:
    """One decoded stop event, retaining its provider identity and payload."""

    arrival_timestamp: int | None = None
    arrival_delay: int | None = None
    departure_timestamp: int | None = None
    departure_delay: int | None = None
    skipped: bool = False
    occupancy: str | None = None
    occupancy_breakdowns: list[dict[str, Any]] = field(default_factory=list)
    stop_sequence: int | None = None
    stop_id: str | None = None


@dataclass(frozen=True)
class RealtimeTrip:
    """One decoded trip update with its optional provider service date."""

    cancelled: bool = False
    trip_delay: int | None = None
    stops: Mapping[tuple[int | None, str | None] | str, RealtimeStopUpdate] = field(
        default_factory=dict
    )
    trip_id: str = ""
    service_date: str = ""


@dataclass(frozen=True)
class ScheduledOccurrence:
    """A stop call on one concrete service-date instance of a trip."""

    trip_id: str
    service_date: str
    stop_id: str
    stop_sequence: int
    arrival: datetime | None
    departure: datetime | None


# Live event times may be slightly early, but a stale day's event must not
# be shifted onto the next daily copy merely because it is closer in time.
_MIN_PLAUSIBLE_EVENT_OFFSET = timedelta(hours=-1).total_seconds()
_MAX_PLAUSIBLE_EVENT_OFFSET = timedelta(hours=6).total_seconds()


def _normalized_stop_updates(
    trip: RealtimeTrip,
) -> tuple[RealtimeStopUpdate, ...]:
    """Return updates with stop identity filled from legacy mapping keys."""
    result = []
    for key, update in trip.stops.items():
        stop_sequence = update.stop_sequence
        stop_id = update.stop_id
        if isinstance(key, tuple):
            key_sequence, key_stop_id = key
            if stop_sequence is None:
                stop_sequence = key_sequence
            if stop_id is None:
                stop_id = key_stop_id
        elif isinstance(key, str) and stop_id is None:
            stop_id = key
        if stop_sequence != update.stop_sequence or stop_id != update.stop_id:
            update = replace(update, stop_sequence=stop_sequence, stop_id=stop_id)
        result.append(update)
    return tuple(result)


class RealtimeStopMatcher:
    """An O(1) stop-update lookup compiled for one trip/service-date occurrence set."""

    def __init__(
        self,
        trip: RealtimeTrip,
        trip_occurrences: Iterable[ScheduledOccurrence],
    ) -> None:
        occurrences = tuple(trip_occurrences)
        by_sequence: dict[int, list[ScheduledOccurrence]] = {}
        by_stop_id: dict[str, list[ScheduledOccurrence]] = {}
        by_pair: dict[tuple[int, str], list[ScheduledOccurrence]] = {}
        for occurrence in occurrences:
            by_sequence.setdefault(occurrence.stop_sequence, []).append(occurrence)
            by_stop_id.setdefault(occurrence.stop_id, []).append(occurrence)
            by_pair.setdefault(
                (occurrence.stop_sequence, occurrence.stop_id), []
            ).append(occurrence)

        updates_by_occurrence: dict[
            tuple[str, str, int, str], list[RealtimeStopUpdate]
        ] = {}
        for update in _normalized_stop_updates(trip):
            if update.stop_sequence is None and update.stop_id is None:
                continue
            if update.stop_sequence is not None and update.stop_id is not None:
                candidates = by_pair.get((update.stop_sequence, update.stop_id), ())
            elif update.stop_sequence is not None:
                candidates = by_sequence.get(update.stop_sequence, ())
            else:
                candidates = by_stop_id.get(update.stop_id, ())
            if len(candidates) != 1:
                continue
            occurrence = candidates[0]
            key = (
                occurrence.trip_id,
                occurrence.service_date,
                occurrence.stop_sequence,
                occurrence.stop_id,
            )
            updates_by_occurrence.setdefault(key, []).append(update)
        self._updates_by_occurrence = {
            key: tuple(updates) for key, updates in updates_by_occurrence.items()
        }

    def match(self, target: ScheduledOccurrence) -> RealtimeStopUpdate | None:
        """Return the unique update compiled for this exact scheduled call."""
        updates = self._updates_by_occurrence.get(
            (
                target.trip_id,
                target.service_date,
                target.stop_sequence,
                target.stop_id,
            ),
            (),
        )
        return updates[0] if len(updates) == 1 else None


def match_stop_update(
    trip: RealtimeTrip | None,
    target: ScheduledOccurrence,
    trip_occurrences: Iterable[ScheduledOccurrence],
) -> RealtimeStopUpdate | None:
    """Pure convenience matcher for one lookup; journeys should reuse a compiled index."""
    if trip is None:
        return None
    occurrences = tuple(
        occurrence
        for occurrence in trip_occurrences
        if occurrence.trip_id == target.trip_id
        and occurrence.service_date == target.service_date
    )
    return RealtimeStopMatcher(trip, occurrences).match(target)


def _event_times(
    update: RealtimeStopUpdate,
    target: ScheduledOccurrence,
) -> tuple[tuple[int, datetime | None], ...]:
    """Pair absolute provider times with the corresponding scheduled events."""
    values = []
    if update.arrival_timestamp is not None:
        values.append((update.arrival_timestamp, target.arrival or target.departure))
    if update.departure_timestamp is not None:
        values.append((update.departure_timestamp, target.departure or target.arrival))
    return tuple((timestamp, expected) for timestamp, expected in values if expected)


def _event_occurrences_by_service_date(
    update: RealtimeStopUpdate,
    occurrences: tuple[ScheduledOccurrence, ...],
) -> dict[str, list[ScheduledOccurrence]]:
    """Group occurrences that match one provider stop identity by service date."""
    matched_by_date: dict[str, list[ScheduledOccurrence]] = {}
    for target in occurrences:
        if (
            update.stop_sequence is not None
            and target.stop_sequence != update.stop_sequence
        ):
            continue
        if update.stop_id is not None and target.stop_id != update.stop_id:
            continue
        matched_by_date.setdefault(target.service_date, []).append(target)
    return matched_by_date


def _event_offsets_by_service_date(
    update: RealtimeStopUpdate,
    matched_by_date: Mapping[str, list[ScheduledOccurrence]],
) -> dict[str, tuple[float, float]]:
    """Keep the closest absolute event offset for each unique service date."""
    best_by_date: dict[str, tuple[float, float]] = {}
    for service_date, targets in matched_by_date.items():
        target = targets[0]
        for timestamp, expected in _event_times(update, target):
            offset = timestamp - expected.timestamp()
            candidate = (abs(offset), offset)
            current = best_by_date.get(service_date)
            if current is None or candidate[0] < current[0]:
                best_by_date[service_date] = candidate
    return best_by_date


def _closest_event_service_dates(
    best_by_date: Mapping[str, tuple[float, float]],
) -> set[str]:
    """Return dates whose event offset is within one second of the closest."""
    best_delta = min(delta for delta, _ in best_by_date.values())
    return {
        service_date
        for service_date, (delta, _) in best_by_date.items()
        if abs(delta - best_delta) < 1
    }


def _candidate_event_service_date(
    update: RealtimeStopUpdate,
    occurrences: tuple[ScheduledOccurrence, ...],
) -> tuple[bool, str | None]:
    """Return ambiguity and the unique plausible date for one absolute event."""
    matched_by_date = _event_occurrences_by_service_date(update, occurrences)
    if any(len(matches) != 1 for matches in matched_by_date.values()):
        return True, None

    best_by_date = _event_offsets_by_service_date(update, matched_by_date)
    if not best_by_date:
        return False, None
    best_dates = _closest_event_service_dates(best_by_date)
    if len(best_dates) != 1:
        return True, None

    service_date = next(iter(best_dates))
    offset = best_by_date[service_date][1]
    if not _MIN_PLAUSIBLE_EVENT_OFFSET <= offset <= _MAX_PLAUSIBLE_EVENT_OFFSET:
        return True, None
    return False, service_date


def _candidate_event_service_dates(
    trip: RealtimeTrip,
    occurrences: tuple[ScheduledOccurrence, ...],
) -> set[str] | None:
    """Collect absolute-event dates, returning ``None`` for any ambiguity."""
    service_dates: set[str] = set()
    for update in _normalized_stop_updates(trip):
        if update.arrival_timestamp is None and update.departure_timestamp is None:
            continue
        if update.stop_sequence is None and update.stop_id is None:
            continue
        ambiguous, service_date = _candidate_event_service_date(update, occurrences)
        if ambiguous:
            return None
        if service_date is not None:
            service_dates.add(service_date)
    return service_dates


def _resolve_unique_service_date(service_dates: set[str] | None) -> str | None:
    """Return a date only when all absolute events agree on exactly one."""
    if service_dates is None or len(service_dates) != 1:
        return None
    return next(iter(service_dates))


def _undated_event_service_date(
    trip: RealtimeTrip,
    occurrences: tuple[ScheduledOccurrence, ...],
) -> str | None:
    """Choose the only service date supported by absolute event timestamps."""
    return _resolve_unique_service_date(
        _candidate_event_service_dates(trip, occurrences)
    )


def _undated_context_service_date(
    trip: RealtimeTrip,
    occurrences: tuple[ScheduledOccurrence, ...],
    local_now: datetime,
) -> str | None:
    """Match timestamp-free status only to a unique occurrence happening today."""
    updates = _normalized_stop_updates(trip)
    today_dates: set[str] = set()
    if updates:
        for update in updates:
            if update.stop_sequence is None and update.stop_id is None:
                continue
            matches = [
                target
                for target in occurrences
                if (
                    update.stop_sequence is None
                    or target.stop_sequence == update.stop_sequence
                )
                and (update.stop_id is None or target.stop_id == update.stop_id)
            ]
            by_date: dict[str, list[ScheduledOccurrence]] = {}
            for target in matches:
                by_date.setdefault(target.service_date, []).append(target)
            for service_date, dated_matches in by_date.items():
                # Neither identity field can choose between duplicate calls;
                # the pair must identify exactly one scheduled occurrence.
                if len(dated_matches) != 1:
                    continue
                if any(
                    event is not None and event.date() == local_now.date()
                    for target in dated_matches
                    for event in (target.arrival, target.departure)
                ):
                    today_dates.add(service_date)
    else:
        # Trip-level delay or cancellation has no stop identity. It can only be
        # attached when a unique first-stop occurrence is physically today.
        first_stops: dict[str, ScheduledOccurrence] = {}
        for target in occurrences:
            current = first_stops.get(target.service_date)
            if current is None or target.stop_sequence < current.stop_sequence:
                first_stops[target.service_date] = target
        today_dates = {
            service_date
            for service_date, target in first_stops.items()
            if any(
                event is not None and event.date() == local_now.date()
                for event in (target.arrival, target.departure)
            )
        }
    return next(iter(today_dates)) if len(today_dates) == 1 else None


def resolve_realtime_updates(
    realtime: Mapping[tuple[str, str], RealtimeTrip],
    scheduled_occurrences: Iterable[ScheduledOccurrence],
    local_now: datetime,
) -> dict[tuple[str, str], RealtimeTrip]:
    """Resolve exact and uniquely plausible undated records to service dates.

    Dated records are preserved as-is. An undated record is assigned to at most
    one service date, first using absolute event timestamps and then, when none
    exist, the unique scheduled occurrence on the current physical local date.
    """
    by_trip: dict[str, list[ScheduledOccurrence]] = {}
    for occurrence in scheduled_occurrences:
        by_trip.setdefault(occurrence.trip_id, []).append(occurrence)
    occurrences_by_trip = {
        trip_id: tuple(
            sorted(items, key=lambda item: (item.service_date, item.stop_sequence))
        )
        for trip_id, items in by_trip.items()
    }

    resolved: dict[tuple[str, str], RealtimeTrip] = {}
    undated: dict[str, list[RealtimeTrip]] = {}
    for (key_trip_id, key_service_date), update in realtime.items():
        trip_id = update.trip_id or key_trip_id
        service_date = update.service_date or key_service_date
        if service_date:
            resolved[(trip_id, service_date)] = update
        else:
            undated.setdefault(trip_id, []).append(update)

    for trip_id, trip_updates in undated.items():
        occurrences = occurrences_by_trip.get(trip_id, ())
        for update in trip_updates:
            has_absolute_time = any(
                stop.arrival_timestamp is not None
                or stop.departure_timestamp is not None
                for stop in _normalized_stop_updates(update)
            )
            service_date = _undated_event_service_date(update, occurrences)
            if service_date is None and not has_absolute_time:
                service_date = _undated_context_service_date(
                    update, occurrences, local_now
                )
            key = (trip_id, service_date) if service_date else None
            if key is not None and key not in resolved:
                resolved[key] = replace(
                    update, trip_id=trip_id, service_date=service_date
                )
    return resolved
