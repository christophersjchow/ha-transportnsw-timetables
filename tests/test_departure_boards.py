"""Tests for TfNSW station-board platform data."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from custom_components.transportnsw_timetables.departure import Departure
from custom_components.transportnsw_timetables.departure import format_departures_v2
from custom_components.transportnsw_timetables.departure_boards import (
    BoardDeparture,
    merge_platforms,
    parse_departure_board,
    parse_stop_finder,
    summarize_stop_finder,
)
from custom_components.transportnsw_timetables.platforms import normalize_platform


def _event(
    line: str,
    when: str,
    platform: str,
    destination: str = "City Circle",
) -> dict[str, object]:
    """Build a rapidJSON Departure API event."""
    return {
        "departureTimePlanned": when,
        "transportation": {"number": line, "destination": {"name": destination}},
        "location": {
            "disassembledName": f"Parramatta Station, Platform {platform}",
            "properties": {"platform": platform},
        },
    }


def _departure(
    line: str,
    mode: str,
    when: str,
    platform: str | None = None,
) -> Departure:
    """Build a typed fixture for platform-enrichment tests."""
    scheduled = datetime.fromisoformat(when)
    return Departure(
        id=f"tfnsw:test:{line}",
        line=line,
        mode=mode,
        origin="Epping Station",
        headsign="Parramatta Station",
        scheduled=scheduled,
        estimated=scheduled,
        realtime=False,
        platform=platform,
    )


def test_parse_departure_board_reads_platform_and_ignores_incomplete_events() -> None:
    """Only upcoming services with a usable platform are retained."""
    payload = json.dumps(
        {
            "stopEvents": [
                _event("T1", "2026-12-29T13:14:00+11:00", "3"),
                None,
                {"transportation": None, "location": {}},
                {
                    "departureTimePlanned": "not a time",
                    "transportation": {"number": "T1"},
                    "location": {"properties": {"platform": "4"}},
                },
                {
                    "departureTimePlanned": None,
                    "transportation": {
                        "number": "T1",
                        "destination": {"name": 42},
                    },
                    "location": {
                        "properties": {"platform": " "},
                        "name": "Location with no platform",
                    },
                },
            ]
        }
    ).encode()

    assert parse_departure_board(payload) == [
        BoardDeparture(
            line="T1",
            destination="City Circle",
            scheduled=datetime(
                2026, 12, 29, 13, 14, tzinfo=ZoneInfo("Australia/Sydney")
            ),
            platform="3",
        )
    ]


@pytest.mark.parametrize(
    ("api_line", "expected"),
    [
        ("T1 North Shore & Western Line", "T1"),
        ("M1 Metro North West & Bankstown Line", "M1"),
        ("550", "550"),
    ],
)
def test_parse_departure_board_normalizes_route_name_to_line_code(
    api_line: str, expected: str
) -> None:
    """Trip Planner long names match the timetable's route short name."""
    event = _event(api_line, "2026-12-29T13:14:00+11:00", "6")

    assert (
        parse_departure_board(json.dumps({"stopEvents": [event]}).encode())[0].line
        == expected
    )


def test_parse_departure_board_falls_back_to_platform_in_location_name() -> None:
    """A location label still supplies its platform when properties omit it."""
    event = _event("M1", "2026-12-29T13:14:00+11:00", "6")
    event["location"] = {"disassembledName": "Epping Station, Platform 6"}

    assert (
        parse_departure_board(json.dumps({"stopEvents": [event]}).encode())[0].platform
        == "6"
    )


def test_parse_departure_board_strips_platform_prefix_from_property() -> None:
    """A property containing a label is normalized to its concise platform code."""
    event = _event("M1", "2026-12-29T13:14:00+11:00", "Platform 6")

    assert (
        parse_departure_board(json.dumps({"stopEvents": [event]}).encode())[0].platform
        == "6"
    )


@pytest.mark.parametrize(
    ("api_platform", "expected"),
    [("PTA3", "3"), ("EPG6", "6"), ("WHF3", "WHF3"), ("A1", "A1")],
)
def test_parse_departure_board_strips_station_prefix_from_platform_code(
    api_platform: str, expected: str
) -> None:
    """TfNSW platform IDs include a station code before the rider-facing number."""
    event = _event("T1", "2026-12-29T13:14:00+11:00", api_platform)

    assert (
        parse_departure_board(json.dumps({"stopEvents": [event]}).encode())[0].platform
        == expected
    )


def test_platform_normalization_keeps_named_wharf_labels() -> None:
    """Only known station prefixes and explicit platform labels are shortened."""
    assert normalize_platform("Cockatoo Island Wharf") == "Cockatoo Island Wharf"
    assert normalize_platform("Platform Wharf 4") == "Wharf 4"


def test_parse_departure_board_rejects_invalid_json_or_shape() -> None:
    """Malformed API responses fail as provider-data errors."""
    with pytest.raises(ValueError, match="not valid JSON"):
        parse_departure_board(b"{")
    with pytest.raises(ValueError, match="not valid JSON"):
        parse_departure_board(b"\xff")
    with pytest.raises(ValueError, match="missing stop events"):
        parse_departure_board(b"[]")
    assert parse_departure_board(b'{"stopEvents": []}') == []


def test_parse_stop_finder_prefers_an_exact_stop_match_over_other_results() -> None:
    """A Trip Planner stop ID differs from the separate GTFS station ID."""
    payload = json.dumps(
        {
            "locations": [
                {
                    "id": "215020",
                    "name": "Parramatta Interchange",
                    "type": "stop",
                    "isBest": True,
                },
                {
                    "id": "10101229",
                    "name": "Parramatta Station, Parramatta",
                    "disassembledName": "Parramatta Station",
                    "type": "stop",
                },
                {"id": "platform-1", "name": "Platform 1", "type": "platform"},
            ]
        }
    ).encode()

    assert parse_stop_finder(payload, "Parramatta Station") == "10101229"


def test_parse_stop_finder_uses_best_match_when_station_label_differs() -> None:
    """The API's best-match flag handles a station name with a suburb suffix."""
    payload = json.dumps(
        {
            "locations": [
                {
                    "id": "10101229",
                    "name": "Parramatta Station, Parramatta",
                    "type": "stop",
                    "isBest": True,
                }
            ]
        }
    ).encode()

    assert parse_stop_finder(payload, "Parramatta Station") == "10101229"


def test_parse_stop_finder_resolves_best_platform_to_parent_stop() -> None:
    """A best platform result resolves to its parent station for departure boards."""
    payload = json.dumps(
        {
            "locations": [
                {
                    "id": "platform-1",
                    "name": "Platform 1",
                    "type": "platform",
                    "isBest": True,
                    "parent": {
                        "id": "10101229",
                        "name": "Parramatta Station, Parramatta",
                        "disassembledName": "Parramatta Station",
                        "type": "stop",
                    },
                }
            ]
        }
    ).encode()

    assert parse_stop_finder(payload, "Parramatta Station") == "10101229"


def test_parse_stop_finder_deduplicates_platforms_by_parent_stop_id() -> None:
    """Multiple matching platforms at one place resolve to one station ID."""
    payload = json.dumps(
        {
            "locations": [
                {
                    "id": "platform-1",
                    "name": "Platform 1",
                    "type": "platform",
                    "parent": {
                        "id": 10101229,
                        "name": "Parramatta Station",
                        "type": "stop",
                    },
                },
                {
                    "id": "platform-2",
                    "name": "Platform 2",
                    "type": "platform",
                    "parent": {
                        "id": 10101229,
                        "disassembledName": "Parramatta Station",
                        "type": "stop",
                    },
                },
            ]
        }
    ).encode()

    assert parse_stop_finder(payload, "Parramatta Station") == "10101229"


def test_parse_stop_finder_accepts_string_best_flag() -> None:
    """A string true flag still identifies the API's sole best stop."""
    payload = json.dumps(
        {
            "locations": [
                {
                    "id": "10101229",
                    "name": "Parramatta Station, Parramatta",
                    "type": "stop",
                    "isBest": "true",
                },
                {
                    "id": "other",
                    "name": "Another stop",
                    "type": "stop",
                },
            ]
        }
    ).encode()

    assert parse_stop_finder(payload, "Parramatta") == "10101229"


def test_summarize_stop_finder_reports_types_and_parent_stop() -> None:
    """Unresolved lookups can be debugged without logging credentials or full payloads."""
    payload = json.dumps(
        {
            "locations": [
                {
                    "id": "platform-1",
                    "name": "Platform 1",
                    "type": "platform",
                    "parent": {
                        "id": "10101229",
                        "name": "Parramatta Station",
                        "type": "stop",
                    },
                }
            ]
        }
    ).encode()

    assert summarize_stop_finder(payload) == (
        "platform id=platform-1 name=Platform 1 "
        "parent=stop id=10101229 name=Parramatta Station"
    )


def test_parse_stop_finder_rejects_invalid_and_unusable_responses() -> None:
    """Malformed responses and ambiguous or unsupported matches are not guessed."""
    with pytest.raises(ValueError, match="not valid JSON"):
        parse_stop_finder(b"{", "Parramatta Station")
    with pytest.raises(ValueError, match="missing locations"):
        parse_stop_finder(b"[]", "Parramatta Station")

    unusable = json.dumps(
        {
            "locations": [
                None,
                {"id": "place", "name": "Parramatta", "type": "poi"},
                {
                    "id": "platform-1",
                    "name": "Platform 1",
                    "type": "platform",
                    "parent": {"id": "locality-1", "type": "locality"},
                },
                {"id": " ", "name": "Parramatta", "type": "stop"},
            ]
        }
    ).encode()
    assert parse_stop_finder(unusable, "Parramatta Station") is None

    ambiguous = json.dumps(
        {
            "locations": [
                {"id": "one", "name": "Parramatta West", "type": "stop"},
                {"id": "two", "name": "Parramatta East", "type": "stop"},
            ]
        }
    ).encode()
    assert parse_stop_finder(ambiguous, "Parramatta Station") is None


def test_summarize_stop_finder_handles_invalid_and_empty_results() -> None:
    """Diagnostic formatting stays bounded and handles sparse result records."""
    assert summarize_stop_finder(b"{") == "invalid JSON"
    assert summarize_stop_finder(b"[]") == "no locations list"
    assert summarize_stop_finder(b'{"locations": []}') == "empty locations"

    payload = json.dumps(
        {
            "locations": [
                None,
                {"type": {}, "id": None, "name": None, "parent": "unknown"},
                {"type": "stop", "id": "next", "name": "Ignored after limit"},
            ]
        }
    ).encode()
    assert summarize_stop_finder(payload, limit=1) == "? id=? name=?"


def test_merge_platforms_uses_only_unambiguous_matching_route_and_time() -> None:
    """The closest matching board event updates a trip without guessing between platforms."""
    departures = [
        _departure("T1", "train", "2026-12-29T13:14:00+11:00", "1"),
        _departure("T1", "train", "2026-12-29T13:21:00+11:00"),
        _departure("M1", "metro", "2026-12-29T13:14:00+11:00"),
        _departure("X1", "other", "2026-12-29T13:14:00+11:00"),
        _departure("T1", "train", "2026-12-29T13:14:00+11:00"),
    ]
    board = [
        BoardDeparture(
            "T1",
            "City Circle",
            datetime(2026, 12, 29, 13, 14, tzinfo=ZoneInfo("Australia/Sydney")),
            "3",
        ),
        BoardDeparture(
            "T1",
            "Hornsby",
            datetime(2026, 12, 29, 13, 21, tzinfo=ZoneInfo("Australia/Sydney")),
            "4",
        ),
        BoardDeparture(
            "M1",
            "Chatswood",
            datetime(2026, 12, 29, 13, 14, tzinfo=ZoneInfo("Australia/Sydney")),
            "5",
        ),
        BoardDeparture(
            "T1",
            "Another route at the same time",
            datetime(2026, 12, 29, 13, 14, tzinfo=ZoneInfo("Australia/Sydney")),
            "6",
        ),
    ]

    actual = merge_platforms(departures, board)

    assert [item.platform for item in actual] == ["1", "4", "5", None, None]
    assert departures[0].platform == "1"


def test_platform_enrichment_preserves_map_match_key() -> None:
    """A realtime platform replacement retains the map's static match link."""
    scheduled = replace(
        _departure("T1", "train", "2026-12-29T13:14:00+11:00"),
        map_match_key=(("trip-1", 1, 4),),
    )
    board = [
        BoardDeparture(
            "T1",
            "City Circle",
            datetime(2026, 12, 29, 13, 14, tzinfo=ZoneInfo("Australia/Sydney")),
            "3",
        )
    ]

    enriched = merge_platforms([scheduled], board)[0]

    assert enriched.platform == "3"
    assert enriched.map_match_key == (("trip-1", 1, 4),)


def test_merge_platforms_with_no_board_leaves_departures_unchanged() -> None:
    """No platform data means the existing timetable values pass through."""
    departures = [_departure("T1", "train", "2026-12-29T13:14:00+11:00", "1")]

    assert merge_platforms(departures, []) is departures


def test_departures_v2_suppresses_bus_stands_without_changing_typed_data() -> None:
    """The output boundary suppresses bus stands while typed data stays intact."""
    departures = [
        _departure("550", "bus", "2026-12-29T13:14:00+11:00", "X1"),
        _departure("T1", "train", "2026-12-29T13:14:00+11:00", "1"),
    ]

    actual = merge_platforms(departures, [])

    assert [item.platform for item in actual] == ["X1", "1"]
    rows = format_departures_v2(actual)
    assert "platform" not in rows[0]
    assert rows[1]["platform"] == "1"


def test_merge_platforms_does_not_add_a_bus_stand_from_live_board() -> None:
    """A departure board's generic platform field is ignored for bus routes."""
    departures = [_departure("550", "bus", "2026-12-29T13:14:00+11:00")]
    board = [
        BoardDeparture(
            "550",
            "Macquarie Park",
            datetime(2026, 12, 29, 13, 14, tzinfo=ZoneInfo("Australia/Sydney")),
            "X1",
        )
    ]

    assert merge_platforms(departures, board)[0].platform is None
