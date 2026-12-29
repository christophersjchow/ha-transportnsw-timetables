"""Tests for TfNSW station-board platform data."""

from __future__ import annotations

import json
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from custom_components.transportnsw_timetables.departure_boards import (
    BoardDeparture,
    merge_platforms,
    parse_departure_board,
)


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


def test_parse_departure_board_rejects_invalid_json_or_shape() -> None:
    """Malformed API responses fail as provider-data errors."""
    with pytest.raises(ValueError, match="not valid JSON"):
        parse_departure_board(b"{")
    with pytest.raises(ValueError, match="not valid JSON"):
        parse_departure_board(b"\xff")
    with pytest.raises(ValueError, match="missing stop events"):
        parse_departure_board(b"[]")
    assert parse_departure_board(b'{"stopEvents": []}') == []


def test_merge_platforms_uses_only_unambiguous_matching_route_and_time() -> None:
    """The closest matching board event updates a trip without guessing between platforms."""
    departures = [
        {
            "line": "T1",
            "mode": "train",
            "scheduled": "2026-12-29T13:14:00+11:00",
            "platform": "1",
        },
        {
            "line": "T1",
            "mode": "train",
            "scheduled": "2026-12-29T13:21:00+11:00",
        },
        {
            "line": "M1",
            "mode": "metro",
            "scheduled": "2026-12-29T13:14:00+11:00",
        },
        {"line": "X1", "scheduled": "2026-12-29T13:14:00+11:00"},
        {"line": None, "scheduled": "2026-12-29T13:14:00+11:00"},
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

    assert [item.get("platform") for item in actual] == ["1", "4", "5", None, None]
    assert departures[0]["platform"] == "1"


def test_merge_platforms_with_no_board_leaves_departures_unchanged() -> None:
    """No platform data means the existing timetable values pass through."""
    departures = [{"line": "T1", "platform": "1"}]

    assert merge_platforms(departures, []) is departures
