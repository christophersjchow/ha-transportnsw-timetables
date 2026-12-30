"""Direct tests for the normalized TfNSW realtime parser boundary."""

from __future__ import annotations

from pathlib import Path

from custom_components.transportnsw_timetables.realtime_parser import (
    _occupancy,
    parse_trip_updates,
)


FIXTURES = Path(__file__).parent / "fixtures" / "realtime"


def test_parser_module_decodes_independent_cancellation_and_carriage_fixtures() -> None:
    """The parser boundary maps wire status and carriage extensions itself."""
    cancelled = parse_trip_updates((FIXTURES / "exact_cancellation.pb").read_bytes())[
        ("TRIP_REPEAT", "20261230")
    ]
    eight_carriages = parse_trip_updates(
        (FIXTURES / "eight_carriages.pb").read_bytes()
    )[("TRIP_EIGHT", "")].stops[(1, "EPP1")]

    assert cancelled.cancelled is True
    assert len(eight_carriages.occupancy_breakdowns[0]["items"]) == 8


def test_parser_module_preserves_unmapped_occupancy_as_unknown() -> None:
    """Unknown provider enum values stay explicit instead of being guessed."""
    assert _occupancy(999) == "unknown"
