"""Realtime wire fixtures and service-occurrence matching tests."""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from custom_components.transportnsw_timetables.gtfs import (
    GtfsSchedule,
    Journey,
    RealtimeStopUpdate,
    RealtimeTrip,
    _service_time,
    parse_trip_updates,
)
from custom_components.transportnsw_timetables import realtime_matching
from custom_components.transportnsw_timetables.realtime_matching import (
    RealtimeStopMatcher,
    ScheduledOccurrence,
    match_stop_update,
    resolve_realtime_updates,
)
from tests.helpers import block_schedule_bundle, now_sydney, schedule_bundle


FIXTURES = Path(__file__).parent / "fixtures" / "realtime"
SYDNEY = ZoneInfo("Australia/Sydney")


def test_independent_wire_fixture_preserves_trip_date_and_repeated_calls() -> None:
    """Hand-serialized GTFS-RT wire data retains each stop call independently."""
    parsed = parse_trip_updates((FIXTURES / "undated_repeated_stop.pb").read_bytes())
    trip = parsed[("TRIP_REPEAT", "")]

    assert trip.trip_id == "TRIP_REPEAT"
    assert trip.service_date == ""
    assert set(trip.stops) == {(1, "REP"), (3, "REP"), (4, None)}
    assert trip.stops[(1, "REP")].departure_delay == 60
    assert trip.stops[(3, "REP")].departure_delay == 120
    assert trip.stops[(3, "REP")].occupancy is None
    assert trip.stops[(4, None)].arrival_delay == 180


def test_independent_wire_fixtures_keep_cancellation_skip_and_eight_carriages() -> None:
    """Serialized provider fixtures cover status and predictive occupancy extensions."""
    cancelled = parse_trip_updates((FIXTURES / "exact_cancellation.pb").read_bytes())[
        ("TRIP_REPEAT", "20261230")
    ]
    skipped = parse_trip_updates((FIXTURES / "undated_skip.pb").read_bytes())[
        ("TRIP_REPEAT", "")
    ]
    eight_carriages = parse_trip_updates(
        (FIXTURES / "eight_carriages.pb").read_bytes()
    )[("TRIP_EIGHT", "")].stops[(1, "EPP1")]

    assert cancelled.trip_id == "TRIP_REPEAT"
    assert cancelled.service_date == "20261230"
    assert cancelled.cancelled is True
    assert skipped.stops[(3, "REP")].skipped is True
    assert skipped.stops[(3, "REP")].arrival_delay == 90
    assert len(eight_carriages.occupancy_breakdowns[0]["items"]) == 8


def test_sequence_matches_repeated_stop_and_sequence_only_updates() -> None:
    """Stop sequence distinguishes revisits; a unique sequence works without stop ID."""
    day = "20261230"
    repeated = (
        ScheduledOccurrence("TRIP", day, "REP", 1, None, None),
        ScheduledOccurrence("TRIP", day, "MID", 2, None, None),
        ScheduledOccurrence("TRIP", day, "REP", 3, None, None),
    )
    trip = RealtimeTrip(
        stops={
            (1, "REP"): RealtimeStopUpdate(departure_delay=60),
            (3, "REP"): RealtimeStopUpdate(departure_delay=120),
        }
    )
    sequence_only = RealtimeTrip(
        stops={(3, None): RealtimeStopUpdate(departure_delay=180)}
    )

    first = match_stop_update(trip, repeated[0], repeated)
    third = match_stop_update(trip, repeated[2], repeated)

    assert first is not None and first.departure_delay == 60
    assert third is not None and third.departure_delay == 120
    assert (
        match_stop_update(sequence_only, repeated[2], repeated).departure_delay == 180
    )


def test_compiled_matcher_matches_slow_helper_and_normalizes_once(monkeypatch) -> None:
    """A reusable index preserves helper results without rescanning updates per call."""
    day = "20261230"
    occurrences = (
        ScheduledOccurrence("TRIP", day, "A", 1, None, None),
        ScheduledOccurrence("TRIP", day, "B", 2, None, None),
        ScheduledOccurrence("TRIP", day, "A", 3, None, None),
    )
    trip = RealtimeTrip(
        stops={
            (1, None): RealtimeStopUpdate(departure_delay=60),
            "B": RealtimeStopUpdate(arrival_delay=90),
            (3, "A"): RealtimeStopUpdate(occupancy="low"),
        }
    )
    expected = tuple(
        match_stop_update(trip, target, occurrences) for target in occurrences
    )
    normalize = realtime_matching._normalized_stop_updates
    calls = 0

    def counted_normalize(value):
        nonlocal calls
        calls += 1
        return normalize(value)

    monkeypatch.setattr(
        realtime_matching, "_normalized_stop_updates", counted_normalize
    )
    matcher = RealtimeStopMatcher(trip, occurrences)

    assert calls == 1
    assert tuple(matcher.match(target) for target in occurrences) == expected
    assert calls == 1


def test_duplicate_sequence_is_ambiguous_without_unique_combined_identity() -> None:
    """Sequence-only duplicates and duplicate sequence/ID pairs cannot pick a call."""
    day = "20261230"
    duplicate_sequence = (
        ScheduledOccurrence("TRIP", day, "A", 7, None, None),
        ScheduledOccurrence("TRIP", day, "B", 7, None, None),
    )
    sequence_only = RealtimeTrip(
        stops={(7, None): RealtimeStopUpdate(departure_delay=60)}
    )

    assert (
        match_stop_update(sequence_only, duplicate_sequence[0], duplicate_sequence)
        is None
    )
    assert (
        match_stop_update(sequence_only, duplicate_sequence[1], duplicate_sequence)
        is None
    )

    pair_duplicate = (
        ScheduledOccurrence("TRIP", day, "A", 7, None, None),
        ScheduledOccurrence("TRIP", day, "A", 7, None, None),
    )
    sequence_and_id = RealtimeTrip(
        stops={(7, "A"): RealtimeStopUpdate(departure_delay=60)}
    )

    assert match_stop_update(sequence_and_id, pair_duplicate[0], pair_duplicate) is None


def test_sequence_and_id_disambiguate_reused_sequence() -> None:
    """A unique sequence/ID pair remains usable when sequence alone repeats."""
    day = "20261230"
    occurrences = (
        ScheduledOccurrence("TRIP", day, "A", 7, None, None),
        ScheduledOccurrence("TRIP", day, "B", 7, None, None),
    )
    update = RealtimeTrip(stops={(7, "B"): RealtimeStopUpdate(departure_delay=60)})

    assert match_stop_update(update, occurrences[0], occurrences) is None
    matched = match_stop_update(update, occurrences[1], occurrences)
    assert matched is not None and matched.departure_delay == 60


def test_undated_sequence_only_event_with_duplicate_sequence_is_unresolved() -> None:
    """Absolute time does not legitimize an ambiguous sequence-only provider record."""
    service_day = "20261228"
    occurrences = (
        ScheduledOccurrence(
            "TRIP",
            service_day,
            "A",
            7,
            None,
            datetime(2026, 12, 28, 9, 10, tzinfo=SYDNEY),
        ),
        ScheduledOccurrence(
            "TRIP",
            service_day,
            "B",
            7,
            None,
            datetime(2026, 12, 28, 9, 12, tzinfo=SYDNEY),
        ),
    )
    update = RealtimeTrip(
        stops={
            (7, None): RealtimeStopUpdate(
                departure_timestamp=int(
                    datetime(2026, 12, 28, 9, 12, tzinfo=SYDNEY).timestamp()
                )
            )
        }
    )

    assert (
        resolve_realtime_updates(
            {("TRIP", ""): update},
            occurrences,
            datetime(2026, 12, 28, 9, tzinfo=SYDNEY),
        )
        == {}
    )


def test_repeated_stop_id_without_sequence_is_rejected() -> None:
    """A station-only update cannot choose between two calls on one trip."""
    day = "20261230"
    repeated = (
        ScheduledOccurrence("TRIP", day, "REP", 1, None, None),
        ScheduledOccurrence("TRIP", day, "REP", 3, None, None),
    )

    assert (
        match_stop_update(
            RealtimeTrip(stops={"REP": RealtimeStopUpdate(departure_delay=60)}),
            repeated[0],
            repeated,
        )
        is None
    )


def test_undated_absolute_estimate_matches_one_recurring_occurrence() -> None:
    """An event timestamp selects today's occurrence and leaves tomorrow scheduled."""
    schedule = GtfsSchedule.from_zip(schedule_bundle(), {"EPP", "PAR"})
    now = now_sydney()
    departure = next(
        stop_time
        for stop_time in schedule.trip_stop_times["TRIP_T9"]
        if stop_time.stop_id == "EPP1"
    )
    event = datetime(2026, 12, 28, 9, 12, tzinfo=SYDNEY)
    realtime = {
        ("TRIP_T9", ""): RealtimeTrip(
            stops={
                (departure.sequence, "EPP1"): RealtimeStopUpdate(
                    departure_timestamp=int(event.timestamp())
                )
            }
        )
    }

    departures = schedule.journeys(
        now, realtime, {"commute": Journey("commute", "EPP", "PAR")}
    )["commute"]
    today = next(item for item in departures if item["line"] == "T9")
    tomorrow = next(
        item
        for item in departures
        if item["line"] == "T9" and item["scheduled"].startswith("2026-12-29")
    )

    assert today["scheduled"].startswith("2026-12-28")
    assert today["estimated"] == "2026-12-28T09:12:00+11:00"
    assert today["realtime"] is True
    assert tomorrow["estimated"] == tomorrow["scheduled"]
    assert tomorrow["realtime"] is False


def test_undated_delay_only_matches_current_local_occurrence() -> None:
    """Delay-only status has no timestamp, so it attaches only to today's stop call."""
    schedule = GtfsSchedule.from_zip(schedule_bundle(), {"EPP", "PAR"})
    departure = next(
        stop_time
        for stop_time in schedule.trip_stop_times["TRIP_T9"]
        if stop_time.stop_id == "EPP1"
    )
    realtime = {
        ("TRIP_T9", ""): RealtimeTrip(
            stops={
                (departure.sequence, "EPP1"): RealtimeStopUpdate(departure_delay=120)
            }
        )
    }

    departures = schedule.journeys(
        now_sydney(), realtime, {"commute": Journey("commute", "EPP", "PAR")}
    )["commute"]
    today = next(
        item
        for item in departures
        if item["line"] == "T9" and item["scheduled"].startswith("2026-12-28")
    )
    tomorrow = next(
        item
        for item in departures
        if item["line"] == "T9" and item["scheduled"].startswith("2026-12-29")
    )

    assert today["delay"] == 120
    assert today["realtime"] is True
    assert tomorrow["estimated"] == tomorrow["scheduled"]
    assert tomorrow["realtime"] is False


def test_ambiguous_undated_absolute_event_is_not_assigned() -> None:
    """An event exactly between daily copies remains unresolved."""
    first = ScheduledOccurrence(
        "TRIP", "20261228", "REP", 1, None, datetime(2026, 12, 28, 9, 10, tzinfo=SYDNEY)
    )
    second = ScheduledOccurrence(
        "TRIP", "20261229", "REP", 1, None, datetime(2026, 12, 29, 9, 10, tzinfo=SYDNEY)
    )
    update = RealtimeTrip(
        trip_id="TRIP",
        stops={
            (1, "REP"): RealtimeStopUpdate(
                departure_timestamp=int(
                    datetime(2026, 12, 28, 21, 10, tzinfo=SYDNEY).timestamp()
                )
            )
        },
    )

    assert (
        resolve_realtime_updates(
            {("TRIP", ""): update},
            (first, second),
            datetime(2026, 12, 28, 20, tzinfo=SYDNEY),
        )
        == {}
    )


def test_event_candidate_generation_selects_the_matching_service_date() -> None:
    """Candidate generation keeps the unique date nearest an absolute event."""
    occurrences = (
        ScheduledOccurrence(
            "TRIP",
            "20261228",
            "REP",
            1,
            None,
            datetime(2026, 12, 28, 9, 10, tzinfo=SYDNEY),
        ),
        ScheduledOccurrence(
            "TRIP",
            "20261229",
            "REP",
            1,
            None,
            datetime(2026, 12, 29, 9, 10, tzinfo=SYDNEY),
        ),
    )
    trip = RealtimeTrip(
        trip_id="TRIP",
        stops={
            (1, "REP"): RealtimeStopUpdate(
                departure_timestamp=int(
                    datetime(2026, 12, 29, 9, 10, tzinfo=SYDNEY).timestamp()
                )
            )
        },
    )

    candidates = realtime_matching._candidate_event_service_dates(trip, occurrences)

    assert candidates == {"20261229"}
    assert realtime_matching._resolve_unique_service_date(candidates) == "20261229"


def test_event_candidate_generation_rejects_duplicate_occurrence_identity() -> None:
    """Two occurrences with the same identity on one date remain ambiguous."""
    first = ScheduledOccurrence(
        "TRIP",
        "20261228",
        "REP",
        1,
        None,
        datetime(2026, 12, 28, 9, 10, tzinfo=SYDNEY),
    )
    duplicate = ScheduledOccurrence(
        "TRIP",
        "20261228",
        "REP",
        1,
        None,
        datetime(2026, 12, 28, 9, 11, tzinfo=SYDNEY),
    )
    trip = RealtimeTrip(
        trip_id="TRIP",
        stops={
            (1, "REP"): RealtimeStopUpdate(
                departure_timestamp=int(
                    datetime(2026, 12, 28, 9, 10, tzinfo=SYDNEY).timestamp()
                )
            )
        },
    )

    assert (
        realtime_matching._candidate_event_service_dates(trip, (first, duplicate))
        is None
    )


def test_unique_service_date_resolution_rejects_conflicting_candidates() -> None:
    """Different event dates cannot be combined into one trip service date."""
    assert (
        realtime_matching._resolve_unique_service_date({"20261228", "20261229"}) is None
    )


def test_exact_service_date_takes_precedence_over_undated_update() -> None:
    """A less-specific undated record cannot replace an exact dated record."""
    occurrence = ScheduledOccurrence(
        "TRIP", "20261228", "REP", 1, None, datetime(2026, 12, 28, 9, 10, tzinfo=SYDNEY)
    )
    exact = RealtimeTrip(trip_delay=60, trip_id="TRIP", service_date="20261228")
    undated = RealtimeTrip(
        stops={
            (1, "REP"): RealtimeStopUpdate(
                departure_timestamp=int(
                    datetime(2026, 12, 28, 9, 12, tzinfo=SYDNEY).timestamp()
                )
            )
        }
    )

    resolved = resolve_realtime_updates(
        {("TRIP", "20261228"): exact, ("TRIP", ""): undated},
        (occurrence,),
        datetime(2026, 12, 28, 9, tzinfo=SYDNEY),
    )

    assert resolved[("TRIP", "20261228")] is exact


def test_stale_absolute_time_does_not_shift_to_next_daily_copy() -> None:
    """An implausibly late event cannot be rebound to tomorrow's occurrence."""
    occurrences = (
        ScheduledOccurrence(
            "TRIP",
            "20261228",
            "REP",
            1,
            None,
            datetime(2026, 12, 28, 9, 10, tzinfo=SYDNEY),
        ),
        ScheduledOccurrence(
            "TRIP",
            "20261229",
            "REP",
            1,
            None,
            datetime(2026, 12, 29, 9, 10, tzinfo=SYDNEY),
        ),
    )
    update = RealtimeTrip(
        stops={
            (1, "REP"): RealtimeStopUpdate(
                departure_timestamp=int(
                    datetime(2026, 12, 28, 22, 10, tzinfo=SYDNEY).timestamp()
                )
            )
        }
    )

    assert (
        resolve_realtime_updates(
            {("TRIP", ""): update},
            occurrences,
            datetime(2026, 12, 28, 20, tzinfo=SYDNEY),
        )
        == {}
    )


def test_undated_skip_and_cancellation_are_scoped_to_one_service_day() -> None:
    """Date-less cancellation and skip signals cannot remove recurring copies."""
    schedule = GtfsSchedule.from_zip(schedule_bundle(), {"EPP", "PAR"})
    bus_stop = next(
        stop_time
        for stop_time in schedule.trip_stop_times["TRIP_550"]
        if stop_time.stop_id == "EPP1"
    )
    realtime = {
        ("TRIP_550", ""): RealtimeTrip(
            cancelled=True,
            stops={(bus_stop.sequence, "EPP1"): RealtimeStopUpdate(skipped=True)},
        )
    }

    departures = schedule.journeys(
        now_sydney(), realtime, {"commute": Journey("commute", "EPP", "PAR")}
    )["commute"]
    buses = [item for item in departures if item["line"] == "550"]

    assert len(buses) == 1
    assert buses[0]["scheduled"].startswith("2026-12-29")
    assert buses[0].get("cancelled") is not True


def test_undated_event_on_over_24_hour_trip_does_not_match_next_service_day() -> None:
    """The local timestamp selects yesterday's 24:45 service, not tomorrow's copy."""
    schedule = GtfsSchedule.from_zip(schedule_bundle(), {"EPP", "PAR"})
    schedule.stop_times["EPP"] = [
        replace(stop_time, departure_time="24:45:00")
        if stop_time.trip_id == "TRIP_550"
        else stop_time
        for stop_time in schedule.stop_times["EPP"]
    ]
    schedule.stop_times["PAR"] = [
        replace(stop_time, arrival_time="25:30:00", departure_time="25:30:00")
        if stop_time.trip_id == "TRIP_550"
        else stop_time
        for stop_time in schedule.stop_times["PAR"]
    ]
    schedule.trip_stop_times["TRIP_550"] = [
        replace(
            stop_time,
            departure_time="24:45:00"
            if stop_time.stop_id == "EPP1"
            else stop_time.departure_time,
            arrival_time="25:30:00"
            if stop_time.stop_id == "PAR"
            else stop_time.arrival_time,
        )
        for stop_time in schedule.trip_stop_times["TRIP_550"]
    ]
    departure = next(
        stop_time
        for stop_time in schedule.trip_stop_times["TRIP_550"]
        if stop_time.stop_id == "EPP1"
    )
    actual = datetime(2026, 12, 29, 0, 47, tzinfo=SYDNEY)
    realtime = {
        ("TRIP_550", ""): RealtimeTrip(
            stops={
                (departure.sequence, "EPP1"): RealtimeStopUpdate(
                    departure_timestamp=int(actual.timestamp())
                )
            }
        )
    }

    departures = schedule.journeys(
        datetime(2026, 12, 29, 0, 30, tzinfo=SYDNEY),
        realtime,
        {"commute": Journey("commute", "EPP", "PAR")},
    )["commute"]
    buses = [item for item in departures if item["line"] == "550"]

    assert buses[0]["scheduled"] == "2026-12-29T00:45:00+11:00"
    assert buses[0]["estimated"] == "2026-12-29T00:47:00+11:00"
    assert buses[1]["scheduled"] == "2026-12-30T00:45:00+11:00"
    assert buses[1]["estimated"] == buses[1]["scheduled"]


def test_undated_continuation_arrival_uses_arrival_trip_occurrence() -> None:
    """Through-service destination estimates resolve against the continuation trip."""
    schedule = GtfsSchedule.from_zip(block_schedule_bundle(), {"PAR", "TWN"})
    arrival_trip = "TRIP_FROM_CENTRAL"
    arrival_stop = next(
        stop_time
        for stop_time in schedule.trip_stop_times[arrival_trip]
        if stop_time.stop_id == "TWN2"
    )
    actual = datetime(2026, 12, 28, 9, 47, tzinfo=SYDNEY)
    realtime = {
        (arrival_trip, ""): RealtimeTrip(
            stops={
                (arrival_stop.sequence, "TWN2"): RealtimeStopUpdate(
                    arrival_timestamp=int(actual.timestamp())
                )
            }
        )
    }

    departures = schedule.journeys(
        now_sydney(),
        realtime,
        {"commute": Journey("commute", "PAR", "TWN")},
    )["commute"]
    current = next(
        item for item in departures if item["scheduled"].startswith("2026-12-28")
    )

    assert current["arrival_estimated"] == "2026-12-28T09:47:00+11:00"


def test_occupancy_only_updates_are_not_live_and_predictive_wins() -> None:
    """Occupancy updates remain non-live and beat vehicle-position occupancy."""
    schedule = GtfsSchedule.from_zip(schedule_bundle(), {"EPP", "PAR"})
    departure = next(
        stop_time
        for stop_time in schedule.trip_stop_times["TRIP_T9"]
        if stop_time.stop_id == "EPP1"
    )
    realtime = {
        ("TRIP_T9", ""): RealtimeTrip(
            stops={(departure.sequence, "EPP1"): RealtimeStopUpdate(occupancy="low")}
        )
    }
    departures = schedule.journeys(
        now_sydney(),
        realtime,
        {"commute": Journey("commute", "EPP", "PAR")},
        {("TRIP_T9", ""): "very_high"},
    )["commute"]
    train = next(item for item in departures if item["line"] == "T9")

    assert train["realtime"] is False
    assert train["occupancy"] == "low"


def test_gtfs_service_time_uses_noon_minus_twelve_hours_across_sydney_dst() -> None:
    """Sydney gap and fold times map to unambiguous elapsed service timestamps."""
    spring = date(2026, 10, 4)
    fall = date(2026, 4, 5)

    spring_0230 = _service_time(spring, "02:30:00", SYDNEY)
    spring_0330 = _service_time(spring, "03:30:00", SYDNEY)
    fall_0130 = _service_time(fall, "01:30:00", SYDNEY)
    fall_0230 = _service_time(fall, "02:30:00", SYDNEY)

    assert spring_0230.isoformat() == "2026-10-04T01:30:00+10:00"
    assert spring_0330.isoformat() == "2026-10-04T03:30:00+11:00"
    assert fall_0130.isoformat() == "2026-04-05T02:30:00+11:00"
    assert fall_0230.isoformat() == "2026-04-05T02:30:00+10:00"
    assert (fall_0230.timestamp() - fall_0130.timestamp()) == 3600


def test_realtime_delay_preserves_second_sydney_fall_back_occurrence() -> None:
    """Realtime delays add elapsed time without losing the second 02:30 fold."""
    schedule = GtfsSchedule.from_zip(schedule_bundle(), {"EPP", "PAR"})
    schedule.calendar["WEEK"]["start_date"] = "20260405"
    schedule.calendar["WEEK"]["end_date"] = "20260405"
    schedule.stop_times["EPP"] = [
        replace(stop_time, departure_time="02:30:00", arrival_time="02:30:00")
        if stop_time.trip_id == "TRIP_T9"
        else stop_time
        for stop_time in schedule.stop_times["EPP"]
    ]
    schedule.stop_times["PAR"] = [
        replace(stop_time, departure_time="03:30:00", arrival_time="03:30:00")
        if stop_time.trip_id == "TRIP_T9"
        else stop_time
        for stop_time in schedule.stop_times["PAR"]
    ]
    schedule.trip_stop_times["TRIP_T9"] = [
        replace(
            stop_time,
            departure_time=("02:30:00" if stop_time.stop_id == "EPP1" else "03:30:00"),
            arrival_time=("02:30:00" if stop_time.stop_id == "EPP1" else "03:30:00"),
        )
        for stop_time in schedule.trip_stop_times["TRIP_T9"]
    ]
    departure = next(
        stop_time
        for stop_time in schedule.trip_stop_times["TRIP_T9"]
        if stop_time.stop_id == "EPP1"
    )
    local_now = datetime(2026, 4, 5, 2, 0, tzinfo=SYDNEY, fold=1)

    for delay, expected in (
        (0, "2026-04-05T02:30:00+10:00"),
        (600, "2026-04-05T02:40:00+10:00"),
    ):
        for status in (
            RealtimeTrip(
                stops={
                    (departure.sequence, "EPP1"): RealtimeStopUpdate(
                        departure_delay=delay
                    )
                }
            ),
            RealtimeTrip(trip_delay=delay),
        ):
            realtime = {("TRIP_T9", "20260405"): status}
            departures = schedule.journeys(
                local_now,
                realtime,
                {"commute": Journey("commute", "EPP", "PAR")},
            )["commute"]
            train = next(item for item in departures if item["line"] == "T9")
            scheduled = datetime.fromisoformat(train["scheduled"])
            estimated = datetime.fromisoformat(train["estimated"])

            assert train["scheduled"] == "2026-04-05T02:30:00+10:00"
            assert train["estimated"] == expected
            assert estimated.timestamp() - scheduled.timestamp() == delay
