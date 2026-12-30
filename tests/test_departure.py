"""Typed departure values and the public card format contract."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime

import pytest

from custom_components.transportnsw_timetables.departure import (
    Departure,
    format_departures_v2,
)


@pytest.fixture
def departure() -> Departure:
    """Provide a typed departure with all optional values absent."""
    scheduled = datetime.fromisoformat("2026-12-29T09:10:00+11:00")
    return Departure(
        id="tfnsw:journey:trip:20261229:1",
        line="T9",
        mode="train",
        origin="Epping Station",
        headsign="Parramatta Station",
        scheduled=scheduled,
        estimated=scheduled,
        realtime=False,
    )


def test_departures_v2_serializes_required_fields_once(departure: Departure) -> None:
    """The formatter preserves stable identity and serializes timezone-aware dates."""
    rows = format_departures_v2([departure])

    assert rows == [
        {
            "id": "tfnsw:journey:trip:20261229:1",
            "line": "T9",
            "mode": "train",
            "origin": "Epping Station",
            "headsign": "Parramatta Station",
            "scheduled": "2026-12-29T09:10:00+11:00",
            "estimated": "2026-12-29T09:10:00+11:00",
            "realtime": False,
        }
    ]


def test_departures_v2_omits_unavailable_values(departure: Departure) -> None:
    """Unknown optional information is not guessed into the card output."""
    row = format_departures_v2([departure])[0]

    assert "occupancy" not in row
    assert "occupancy_breakdowns" not in row
    assert "platform" not in row
    assert "delay" not in row
    assert "cancelled" not in row
    assert "color" not in row
    assert "arrival_scheduled" not in row
    assert "arrival_estimated" not in row


def test_departures_v2_keeps_internal_map_match_key_private(
    departure: Departure,
) -> None:
    """The map identity stays on typed departures and outside the v2 row."""
    mapped = replace(departure, map_match_key=(("trip-1", 2, 8),))

    assert mapped.map_match_key == (("trip-1", 2, 8),)
    assert "map_match_key" not in format_departures_v2([mapped])[0]


def test_departures_v2_omits_bus_stands_but_keeps_other_platforms(
    departure: Departure,
) -> None:
    """The card never receives generic bus stands, while train platforms remain."""
    bus = replace(departure, mode="bus", platform="X1")
    train = replace(departure, platform="6")

    bus_row, train_row = format_departures_v2([bus, train])

    assert "platform" not in bus_row
    assert train_row["platform"] == "6"


def test_departures_v2_keeps_optional_fields_and_cancelled_marker(
    departure: Departure,
) -> None:
    """Known enrichment values retain the existing v2 field names and shapes."""
    scheduled_arrival = datetime.fromisoformat("2026-12-29T10:00:00+11:00")
    estimated_arrival = datetime.fromisoformat("2026-12-29T10:01:00+11:00")
    enriched = replace(
        departure,
        delay=60,
        cancelled=True,
        color="F6891F",
        platform="2",
        occupancy="moderate",
        occupancy_breakdowns=(
            {"type": "carriage", "label": "Carriages", "items": ["low"]},
        ),
        arrival_scheduled=scheduled_arrival,
        arrival_estimated=estimated_arrival,
    )

    row = format_departures_v2([enriched])[0]

    assert row["delay"] == 60
    assert row["cancelled"] is True
    assert row["color"] == "F6891F"
    assert row["platform"] == "2"
    assert row["occupancy"] == "moderate"
    assert row["occupancy_breakdowns"] == [
        {"type": "carriage", "label": "Carriages", "items": ["low"]}
    ]
    assert row["arrival_scheduled"] == "2026-12-29T10:00:00+11:00"
    assert row["arrival_estimated"] == "2026-12-29T10:01:00+11:00"


def test_departures_v2_supports_zero_departures() -> None:
    """A valid empty schedule becomes an empty card list."""
    assert format_departures_v2([]) == []
