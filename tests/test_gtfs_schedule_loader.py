"""Focused tests for the pure GTFS schedule loader boundary."""

from __future__ import annotations

from custom_components.transportnsw_timetables.gtfs import GtfsSchedule
from custom_components.transportnsw_timetables.gtfs_models import ParsedGtfsSchedule
from custom_components.transportnsw_timetables.gtfs_schedule_loader import load_schedule
from tests.helpers import schedule_bundle


def test_loader_returns_typed_schedule_used_by_compatibility_facade() -> None:
    """The parser returns a typed result and the legacy facade preserves its rows."""
    parsed = load_schedule(schedule_bundle(), {"EPP", "PAR"})
    schedule = GtfsSchedule.from_zip(schedule_bundle(), {"EPP", "PAR"})

    assert isinstance(parsed, ParsedGtfsSchedule)
    assert parsed.stops == schedule.stops
    assert not hasattr(parsed, "stop_options")
    assert not hasattr(schedule, "stop_options")
    assert parsed.routes == schedule.routes
    assert parsed.trips == schedule.trips
    assert parsed.stop_times == schedule.stop_times
    assert parsed.trip_stop_times == schedule.trip_stop_times
    assert parsed.trips_by_block == schedule.trips_by_block
    assert parsed.calendar == schedule.calendar
    assert parsed.calendar_dates == schedule.calendar_dates
    assert parsed.timezone == schedule.timezone
    assert parsed.missing_stop_ids == schedule.missing_stop_ids
