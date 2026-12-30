"""Convert GTFS service times and apply live estimates."""

from __future__ import annotations

from datetime import date, datetime, time, tzinfo

from .realtime_matching import RealtimeStopUpdate


def _service_time(service_day: date, value: str, timezone: tzinfo) -> datetime:
    """Convert GTFS time from noon-minus-12h, including times beyond 24:00."""
    try:
        hours, minutes, seconds = (int(part) for part in value.split(":"))
    except (ValueError, TypeError) as err:
        raise ValueError(f"Invalid GTFS time: {value}") from err
    if hours < 0 or minutes not in range(60) or seconds not in range(60):
        raise ValueError(f"Invalid GTFS time: {value}")
    local_noon = datetime.combine(service_day, time(12), tzinfo=timezone)
    seconds_from_start = hours * 3600 + minutes * 60 + seconds
    timestamp = local_noon.timestamp() - 12 * 3600 + seconds_from_start
    return datetime.fromtimestamp(timestamp, tz=timezone)


def _estimated_time(
    scheduled: datetime,
    update: RealtimeStopUpdate | None,
    *,
    event: str,
    trip_delay: int | None,
    timezone: tzinfo,
) -> datetime:
    """Apply the matching realtime stop event, falling back to trip delay."""
    if update is not None:
        if event == "departure":
            timestamps = (update.departure_timestamp, update.arrival_timestamp)
            delays = (update.departure_delay, update.arrival_delay)
        else:
            timestamps = (update.arrival_timestamp, update.departure_timestamp)
            delays = (update.arrival_delay, update.departure_delay)
        if (
            timestamp := next(
                (value for value in timestamps if value is not None), None
            )
        ) is not None:
            return datetime.fromtimestamp(timestamp, tz=timezone)
        if (
            delay := next((value for value in delays if value is not None), None)
        ) is not None:
            return datetime.fromtimestamp(scheduled.timestamp() + delay, tz=timezone)
    if trip_delay is not None:
        return datetime.fromtimestamp(scheduled.timestamp() + trip_delay, tz=timezone)
    return scheduled
