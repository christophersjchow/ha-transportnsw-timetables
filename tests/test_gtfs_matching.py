"""Tests for the schedule-scoped direct journey matcher."""

from __future__ import annotations

from types import SimpleNamespace
from zoneinfo import ZoneInfo

from custom_components.transportnsw_timetables.const import (
    CONF_DESTINATION_NAME,
    CONF_DESTINATION_STOP_IDS,
    CONF_DESTINATION_STOP_ID,
    CONF_FEED_ID,
    CONF_JOURNEY_NAME,
    CONF_ORIGIN_STOP_ID,
)
from custom_components.transportnsw_timetables.gtfs import (
    GtfsSchedule,
    Journey,
    Route,
    Stop,
    StopTime,
    Trip,
)
from custom_components.transportnsw_timetables.matching import JourneyMatcher
from custom_components.transportnsw_timetables.sensor import TransportNSWJourneySensor
from tests.helpers import block_schedule_bundle, now_sydney, schedule_bundle


def _schedule(trips: list[Trip], trip_rows: dict[str, list[StopTime]]) -> GtfsSchedule:
    """Build a tiny in-memory schedule for matching edge cases."""
    trips_by_block: dict[tuple[str, str], list[Trip]] = {}
    for trip in trips:
        if trip.block_id:
            trips_by_block.setdefault((trip.service_id, trip.block_id), []).append(trip)
    stop_times: dict[str, list[StopTime]] = {}
    for rows in trip_rows.values():
        for row in rows:
            stop_times.setdefault(row.station_id or row.stop_id, []).append(row)
    for rows in stop_times.values():
        rows.sort(key=lambda row: row.sequence)

    return GtfsSchedule(
        stops={
            stop_id: Stop(stop_id, stop_id, "", "", "", "1") for stop_id in stop_times
        },
        stop_options=[],
        routes={"R": Route("R", "R", "Route", 3, "")},
        trips={trip.trip_id: trip for trip in trips},
        stop_times=stop_times,
        trip_stop_times=trip_rows,
        trips_by_block=trips_by_block,
        calendar={},
        calendar_dates={},
        timezone=ZoneInfo("Australia/Sydney"),
    )


def _stop_time(trip_id: str, stop_id: str, sequence: int, value: str) -> StopTime:
    return StopTime(
        trip_id=trip_id,
        stop_id=stop_id,
        departure_time=value,
        sequence=sequence,
        platform="",
        arrival_time=value,
        station_id=stop_id,
    )


def test_grouped_destinations_match_each_bus_to_its_own_stand() -> None:
    """A grouped destination retains separate 550 and 625 stand matches."""
    schedule = GtfsSchedule.from_zip(
        schedule_bundle(
            include_route_625=True,
            separate_bus_stands=True,
            separate_bus_origin=True,
        ),
        {"211847", "PAR_A1", "PAR_A2"},
    )

    matches = schedule.match("211847", ("PAR_A1", "PAR_A2"))

    assert {
        match.boarding_trip.route_id: match.arrival_stop.stop_id for match in matches
    } == {"550": "PAR_A1", "625": "PAR_A2"}
    assert schedule.has_direct_journey("211847", ("PAR_A1", "PAR_A2"))


def test_alternate_group_destination_survives_primary_stop_retirement() -> None:
    """A retired representative stand does not hide an available group member."""
    schedule = GtfsSchedule.from_zip(
        schedule_bundle(
            include_route_625=True,
            separate_bus_stands=True,
            separate_bus_origin=True,
        ),
        {"211847", "PAR_A1", "PAR_A2"},
    )
    schedule.stops.pop("PAR_A1")
    schedule.stop_times.pop("PAR_A1")
    schedule.trip_stop_times = {
        trip_id: [row for row in rows if row.stop_id != "PAR_A1"]
        for trip_id, rows in schedule.trip_stop_times.items()
    }
    journey = Journey(
        "bus-to-parramatta",
        "211847",
        "PAR_A1",
        ("PAR_A1", "PAR_A2"),
        "Parramatta Station",
    )

    departures = schedule.journeys(now_sydney(), {}, {journey.journey_id: journey})[
        journey.journey_id
    ]

    assert departures
    assert {item["line"] for item in departures} == {"625"}
    assert all(item["headsign"] == "Parramatta Station" for item in departures)

    sensor = TransportNSWJourneySensor(
        SimpleNamespace(
            schedule=schedule,
            data={journey.journey_id: departures},
        ),
        SimpleNamespace(
            subentry_id=journey.journey_id,
            title="To Parramatta Station",
            data={
                CONF_FEED_ID: "buses",
                CONF_ORIGIN_STOP_ID: journey.origin_stop_id,
                CONF_DESTINATION_STOP_ID: journey.destination_stop_id,
                CONF_DESTINATION_STOP_IDS: list(journey.all_destination_stop_ids),
                CONF_DESTINATION_NAME: journey.destination_name,
                CONF_JOURNEY_NAME: "",
            },
        ),
    )

    attributes = sensor.extra_state_attributes
    assert attributes["destination_stop_id"] == "PAR_A1"
    assert attributes["destination_stop_ids"] == ["PAR_A1", "PAR_A2"]
    assert attributes["destination_name"] == "Parramatta Station"
    assert attributes["departures"] == departures


def test_matches_are_cached_and_immutable_for_the_schedule_revision() -> None:
    """Validation and repeated polling reuse one immutable match tuple."""
    schedule = GtfsSchedule.from_zip(schedule_bundle(), {"EPP", "PAR"})

    first = schedule.match("EPP", ("PAR",))
    assert first is schedule.match("EPP", ("PAR",))
    assert schedule.has_direct_journey("EPP", "PAR")
    assert first is schedule.match("EPP", "PAR")
    assert isinstance(first, tuple)


def test_multiple_calls_at_a_looping_station_keep_each_boarding_occurrence() -> None:
    """A looping route uses the next destination after each separate boarding."""
    trip = Trip("loop", "R", "weekday", "Destination")
    rows = [
        _stop_time("loop", "A", 1, "08:00:00"),
        _stop_time("loop", "B", 2, "08:10:00"),
        _stop_time("loop", "A", 3, "08:20:00"),
        _stop_time("loop", "B", 4, "08:30:00"),
    ]
    schedule = _schedule([trip], {"loop": rows})

    matches = schedule.match("A", ("B",))

    assert [
        (match.boarding_stop.sequence, match.arrival_stop.sequence) for match in matches
    ] == [
        (1, 2),
        (3, 4),
    ]


def test_destination_group_order_breaks_equal_sequence_ties() -> None:
    """Equal sequence calls retain the configured destination order."""
    trip = Trip("trip", "R", "weekday", "Destination")
    rows = [
        _stop_time("trip", "A", 1, "08:00:00"),
        _stop_time("trip", "B2", 2, "08:10:00"),
        _stop_time("trip", "B1", 2, "08:10:00"),
    ]
    schedule = _schedule([trip], {"trip": rows})

    matches = schedule.match("A", ("B2", "B1"))

    assert len(matches) == 1
    assert matches[0].arrival_stop.stop_id == "B2"


def test_same_block_cycle_is_visited_once_per_boarding_occurrence() -> None:
    """Malformed cyclic block references terminate without inventing a match."""
    first = Trip("first", "R", "weekday", "", "block")
    second = Trip("second", "R", "weekday", "", "block")
    rows = {
        "first": [
            _stop_time("first", "B", 1, "08:00:00"),
            _stop_time("first", "A", 2, "08:00:00"),
        ],
        "second": [
            _stop_time("second", "A", 1, "08:00:00"),
            _stop_time("second", "B", 2, "08:00:00"),
        ],
    }
    schedule = _schedule([first, second], rows)

    assert schedule.match("A", ("C",)) == ()


def test_missing_origin_trip_and_incomplete_block_rows_do_not_match() -> None:
    """Missing trip references and incomplete block members stay unavailable."""
    missing_origin = _stop_time("missing", "A", 1, "08:00:00")
    schedule = _schedule([], {"missing": [missing_origin]})
    assert schedule.match("A", ("D",)) == ()

    direct_only = Trip("direct-only", "R", "weekday", "")
    schedule = _schedule(
        [direct_only],
        {
            "direct-only": [
                _stop_time("direct-only", "A", 1, "08:00:00"),
                _stop_time("direct-only", "C", 2, "09:00:00"),
            ]
        },
    )
    assert schedule.match("A", ("D",)) == ()

    origin = Trip("origin", "R", "weekday", "", "block")
    no_times = Trip("no-times", "R", "weekday", "", "block")
    invalid_start = Trip("invalid-start", "R", "weekday", "", "block")
    schedule = _schedule(
        [origin, no_times, invalid_start],
        {
            "origin": [
                _stop_time("origin", "A", 1, "08:00:00"),
                _stop_time("origin", "C", 2, "09:00:00"),
            ],
            "no-times": [],
            "invalid-start": [
                _stop_time("invalid-start", "C", 1, "bad-time"),
                _stop_time("invalid-start", "D", 2, "10:00:00"),
            ],
        },
    )
    assert schedule.match("A", ("D",)) == ()


def test_block_match_rejects_missing_or_invalid_trip_times() -> None:
    """A broken block endpoint cannot manufacture a destination match."""
    trip = Trip("trip", "R", "weekday", "", "block")
    schedule = _schedule([trip], {"trip": []})
    schedule.stop_times["A"] = [_stop_time("trip", "A", 1, "08:00:00")]
    assert schedule.match("A", ("D",)) == ()

    rows = [
        _stop_time("trip", "A", 1, "08:00:00"),
        _stop_time("trip", "C", 2, "bad-time"),
    ]
    schedule = _schedule([trip], {"trip": rows})
    assert schedule.match("A", ("D",)) == ()


def test_warm_polls_do_not_repeat_block_path_discovery(monkeypatch) -> None:
    """Path discovery is paid once, then the cached matches serve each poll."""
    calls = 0
    original = JourneyMatcher._find_arrival

    def count_find_arrival(self, *args, **kwargs):
        nonlocal calls
        calls += 1
        return original(self, *args, **kwargs)

    monkeypatch.setattr(JourneyMatcher, "_find_arrival", count_find_arrival)
    schedule = GtfsSchedule.from_zip(block_schedule_bundle(), {"PAR", "TWN"})

    schedule.match("PAR", ("TWN",))
    build_calls = calls
    assert build_calls > 0
    for _ in range(3):
        schedule.match("PAR", ("TWN",))

    assert calls == build_calls


def test_match_cache_is_schedule_scoped_not_global() -> None:
    """Different archive revisions compile independent matches."""
    first = GtfsSchedule.from_zip(schedule_bundle(), {"EPP", "PAR"})
    second = GtfsSchedule.from_zip(schedule_bundle(), {"EPP", "PAR"})

    assert first.match("EPP", ("PAR",)) is not second.match("EPP", ("PAR",))
