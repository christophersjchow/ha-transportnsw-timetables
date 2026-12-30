"""Compile selected direct journeys against a static GTFS schedule."""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from itertools import groupby
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .gtfs_models import StopTime, Trip


MapMatchKey = tuple[tuple[str, int, int], ...]


@dataclass(frozen=True)
class JourneyLeg:
    """One continuous trip segment between two scheduled stop occurrences."""

    trip: Trip
    boarding_stop: StopTime
    alighting_stop: StopTime
    stop_times: tuple[StopTime, ...]

    @property
    def map_match_key(self) -> tuple[str, int, int]:
        """Return the stable trip and inclusive stop-sequence interval."""
        return (
            self.trip.trip_id,
            self.boarding_stop.sequence,
            self.alighting_stop.sequence,
        )


@dataclass(frozen=True)
class JourneyMatch:
    """One scheduled boarding occurrence and its first reachable destination."""

    boarding_trip: Trip
    boarding_stop: StopTime
    arrival_trip: Trip
    arrival_stop: StopTime
    legs: tuple[JourneyLeg, ...] = ()

    @property
    def map_match_key(self) -> MapMatchKey:
        """Return the stable ordered trip segments used by the map catalog."""
        return tuple(leg.map_match_key for leg in self.legs)


def _contains_stop_occurrence(
    trip_stop_times: Sequence[StopTime], selected: StopTime
) -> bool:
    """Check an origin index row belongs to the matching trip occurrence."""
    return any(
        stop_time.sequence == selected.sequence
        and stop_time.stop_id == selected.stop_id
        for stop_time in trip_stop_times
    )


class JourneyMatcher:
    """Build immutable direct-journey matches once for one schedule revision."""

    def __init__(
        self,
        trips: Mapping[str, Trip],
        stop_times: Mapping[str, list[StopTime]],
        trip_stop_times: Mapping[str, list[StopTime]],
        trips_by_block: Mapping[tuple[str, str], list[Trip]],
    ) -> None:
        """Index block continuations once; destination indexes are per selection."""
        self._trips = trips
        self._stop_times = stop_times
        self._trip_stop_times = trip_stop_times
        block_starts: dict[tuple[str, str, str], list[tuple[int, int, Trip, int]]] = {}
        self._block_starts: dict[
            tuple[str, str, str], tuple[tuple[int, int, Trip, int], ...]
        ] = {}
        self._matches: dict[tuple[str, tuple[str, ...]], tuple[JourneyMatch, ...]] = {}

        for (service_id, block_id), block_trips in trips_by_block.items():
            for ordinal, trip in enumerate(block_trips):
                times = trip_stop_times.get(trip.trip_id, ())
                if not times:
                    continue
                first = times[0]
                station_id = first.station_id or first.stop_id
                start_seconds = gtfs_time_seconds(
                    first.departure_time or first.arrival_time
                )
                if start_seconds is None:
                    continue
                key = (service_id, block_id, station_id)
                block_starts.setdefault(key, []).append(
                    (start_seconds, ordinal, trip, first.sequence)
                )

        self._block_starts = {
            key: tuple(sorted(starts, key=lambda item: item[:2]))
            for key, starts in block_starts.items()
        }

    def match(
        self, origin_stop_id: str, destination_stop_ids: Sequence[str]
    ) -> tuple[JourneyMatch, ...]:
        """Return ordered immutable matches for one origin and destination set."""
        # Preserve selection order for equal-sequence destination calls while
        # removing duplicate IDs. That matches the old stable sorting behaviour.
        destinations = tuple(dict.fromkeys(destination_stop_ids))
        key = (origin_stop_id, destinations)
        cached = self._matches.get(key)
        if cached is not None:
            return cached

        destination_rank = {
            stop_id: index for index, stop_id in enumerate(destinations)
        }
        destination_by_trip: dict[str, tuple[StopTime, ...]] = {}
        for trip_id, trip_rows in self._trip_stop_times.items():
            selected_rows = [
                row
                for row in trip_rows
                if (row.station_id or row.stop_id) in destination_rank
            ]
            if not selected_rows:
                continue
            # `trip_stop_times` is already ordered by sequence. Only reorder
            # equal-sequence rows so tied destination calls retain selection order.
            destination_by_trip[trip_id] = tuple(
                row
                for _, same_sequence in groupby(
                    selected_rows, key=lambda item: item.sequence
                )
                for row in sorted(
                    same_sequence,
                    key=lambda item: destination_rank[item.station_id or item.stop_id],
                )
            )
        sequences_by_trip: dict[str, tuple[int, ...]] = {}
        for trip_id, rows in destination_by_trip.items():
            sequences_by_trip[trip_id] = tuple(row.sequence for row in rows)

        matches: list[JourneyMatch] = []
        for boarding_stop in self._stop_times.get(origin_stop_id, ()):
            boarding_trip = self._trips.get(boarding_stop.trip_id)
            if boarding_trip is None:
                continue
            if not _contains_stop_occurrence(
                self._trip_stop_times.get(boarding_trip.trip_id, ()), boarding_stop
            ):
                continue
            arrival = self._find_arrival(
                boarding_trip,
                boarding_stop,
                boarding_stop.sequence,
                destination_by_trip,
                sequences_by_trip,
            )
            if arrival is None:
                continue
            arrival_trip, arrival_stop, legs = arrival
            matches.append(
                JourneyMatch(
                    boarding_trip=boarding_trip,
                    boarding_stop=boarding_stop,
                    arrival_trip=arrival_trip,
                    arrival_stop=arrival_stop,
                    legs=legs,
                )
            )

        result = tuple(matches)
        self._matches[key] = result
        return result

    def _find_arrival(
        self,
        boarding_trip: Trip,
        boarding_stop: StopTime,
        sequence_after: int,
        destination_by_trip: Mapping[str, tuple[StopTime, ...]],
        sequences_by_trip: Mapping[str, tuple[int, ...]],
    ) -> tuple[Trip, StopTime, tuple[JourneyLeg, ...]] | None:
        """Find the earliest destination and retain the exact trip segments."""
        trip = boarding_trip
        leg_boarding_stop = boarding_stop
        legs: list[JourneyLeg] = []
        visited: set[str] = set()
        while True:
            visited.add(trip.trip_id)
            destination_times = destination_by_trip.get(trip.trip_id, ())
            sequences = sequences_by_trip.get(trip.trip_id, ())
            position = bisect_right(sequences, sequence_after)
            if position < len(destination_times):
                arrival_stop = destination_times[position]
                legs.append(self._journey_leg(trip, leg_boarding_stop, arrival_stop))
                return trip, arrival_stop, tuple(legs)

            if not trip.block_id:
                return None
            current_times = self._trip_stop_times.get(trip.trip_id, ())
            if not current_times:
                return None
            terminal = current_times[-1]
            terminal_station = terminal.station_id or terminal.stop_id
            terminal_seconds = gtfs_time_seconds(
                terminal.arrival_time or terminal.departure_time
            )
            if terminal_seconds is None:
                return None

            legs.append(self._journey_leg(trip, leg_boarding_stop, terminal))

            candidates = self._block_starts.get(
                (trip.service_id, trip.block_id, terminal_station), ()
            )
            candidate_position = bisect_left(candidates, (terminal_seconds, -1))
            next_trip: Trip | None = None
            next_start_sequence = 0
            for _, _, candidate, first_sequence in candidates[candidate_position:]:
                if candidate.trip_id not in visited:
                    next_trip = candidate
                    next_start_sequence = first_sequence
                    break
            if next_trip is None:
                return None

            trip = next_trip
            leg_boarding_stop = self._trip_stop_times[trip.trip_id][0]
            sequence_after = next_start_sequence - 1

    def _journey_leg(
        self, trip: Trip, boarding_stop: StopTime, alighting_stop: StopTime
    ) -> JourneyLeg:
        """Build an inclusive segment from the trip's validated stop sequence."""
        trip_stop_times = self._trip_stop_times.get(trip.trip_id, ())
        boarding_index = next(
            index
            for index, stop_time in enumerate(trip_stop_times)
            if stop_time.sequence == boarding_stop.sequence
            and stop_time.stop_id == boarding_stop.stop_id
        )
        alighting_index = next(
            index
            for index, stop_time in enumerate(trip_stop_times)
            if stop_time.sequence == alighting_stop.sequence
            and stop_time.stop_id == alighting_stop.stop_id
        )
        stop_times = tuple(trip_stop_times[boarding_index : alighting_index + 1])
        return JourneyLeg(trip, boarding_stop, alighting_stop, stop_times)


def gtfs_time_seconds(value: str) -> int | None:
    """Parse a GTFS service time into seconds after service-day midnight."""
    try:
        hours, minutes, seconds = (int(part) for part in value.split(":"))
    except (ValueError, TypeError):
        return None
    if hours < 0 or minutes not in range(60) or seconds not in range(60):
        return None
    return hours * 3600 + minutes * 60 + seconds
