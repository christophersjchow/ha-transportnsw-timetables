"""Focused tests for GTFS service-time conversion and realtime estimates."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from custom_components.transportnsw_timetables.gtfs_time import (
    _estimated_time,
    _service_time,
)
from custom_components.transportnsw_timetables.realtime_matching import (
    RealtimeStopUpdate,
)


SYDNEY = ZoneInfo("Australia/Sydney")


@pytest.mark.parametrize(
    ("service_day", "value", "expected"),
    (
        (date(2026, 10, 4), "02:30:00", "2026-10-04T01:30:00+10:00"),
        (date(2026, 10, 4), "03:30:00", "2026-10-04T03:30:00+11:00"),
        (date(2026, 4, 5), "01:30:00", "2026-04-05T02:30:00+11:00"),
        (date(2026, 4, 5), "02:30:00", "2026-04-05T02:30:00+10:00"),
        (date(2026, 12, 30), "24:45:00", "2026-12-31T00:45:00+11:00"),
    ),
)
def test_service_time_preserves_sydney_dst_and_extended_hours(
    service_day: date, value: str, expected: str
) -> None:
    """Noon-minus-12h conversion preserves DST folds and next-day GTFS times."""
    assert _service_time(service_day, value, SYDNEY).isoformat() == expected


@pytest.mark.parametrize(
    "value",
    ("", "25:60:00", "-1:00:00", "1:00", "one:00:00", "01:00:60"),
)
def test_service_time_rejects_malformed_values(value: str) -> None:
    """Invalid timetable times fail with the existing controlled error."""
    with pytest.raises(ValueError, match="Invalid GTFS time"):
        _service_time(date(2026, 12, 30), value, SYDNEY)


def test_estimated_time_prefers_matching_event_timestamp_and_delay() -> None:
    """Departure and arrival choose their corresponding live event first."""
    scheduled = datetime(2026, 12, 30, 9, tzinfo=timezone.utc)
    update = RealtimeStopUpdate(
        arrival_timestamp=int(
            datetime(2026, 12, 30, 9, 3, tzinfo=timezone.utc).timestamp()
        ),
        arrival_delay=60,
        departure_timestamp=int(
            datetime(2026, 12, 30, 9, 2, tzinfo=timezone.utc).timestamp()
        ),
        departure_delay=120,
    )

    departure = _estimated_time(
        scheduled, update, event="departure", trip_delay=300, timezone=timezone.utc
    )
    arrival = _estimated_time(
        scheduled, update, event="arrival", trip_delay=300, timezone=timezone.utc
    )

    assert departure.isoformat() == "2026-12-30T09:02:00+00:00"
    assert arrival.isoformat() == "2026-12-30T09:03:00+00:00"


def test_estimated_time_falls_back_from_stop_delay_to_trip_delay() -> None:
    """Missing event estimates fall back to trip delay, then scheduled time."""
    scheduled = datetime(2026, 12, 30, 9, tzinfo=timezone.utc)
    stop_update = RealtimeStopUpdate(arrival_delay=45)

    assert _estimated_time(
        scheduled,
        stop_update,
        event="departure",
        trip_delay=300,
        timezone=timezone.utc,
    ) == scheduled + timedelta(seconds=45)
    assert _estimated_time(
        scheduled,
        None,
        event="departure",
        trip_delay=300,
        timezone=timezone.utc,
    ) == scheduled + timedelta(seconds=300)
    assert (
        _estimated_time(
            scheduled,
            None,
            event="arrival",
            trip_delay=None,
            timezone=timezone.utc,
        )
        is scheduled
    )
