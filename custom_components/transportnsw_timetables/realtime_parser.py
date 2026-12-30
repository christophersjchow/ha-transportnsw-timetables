"""Decode TfNSW GTFS Realtime payloads into normalized trip updates."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from google.protobuf.message import DecodeError

from .realtime_matching import RealtimeStopUpdate, RealtimeTrip
from .tfnsw_realtime import (
    CARRIAGE_PREDICTIVE_OCCUPANCY,
    FeedMessage,
    STOP_SKIPPED,
    TRIP_CANCELED,
)


def _occupancy(value: int | None) -> str | None:
    """Map TfNSW occupancy values to the card's shared normalized scale."""
    if value is None:
        return None
    return {
        0: "empty",
        1: "low",
        2: "moderate",
        3: "high",
        4: "very_high",
        5: "full",
        6: "full",
    }.get(value, "unknown")


def _carriage_details(stop_update: Any) -> list[dict[str, Any]]:
    """Return normalized occupancy details for a train's carriages."""
    details: list[dict[str, Any]] = []
    for carriage in stop_update.Extensions[CARRIAGE_PREDICTIVE_OCCUPANCY]:
        occupancy_value = None
        if carriage.HasField("departure_occupancy_status"):
            occupancy_value = carriage.departure_occupancy_status
        elif carriage.HasField("occupancy_status"):
            occupancy_value = carriage.occupancy_status
        occupancy = _occupancy(occupancy_value)
        if occupancy is None:
            continue
        position = (
            carriage.position_in_consist
            if carriage.HasField("position_in_consist")
            else len(details) + 1
        )
        detail: dict[str, Any] = {
            "id": position,
            "label": (
                carriage.name
                if carriage.HasField("name") and carriage.name
                else f"Carriage {position}"
            ),
            "occupancy": occupancy,
        }
        details.append(detail)
    return sorted(details, key=lambda item: int(item["id"]))


def parse_trip_updates(payload: bytes) -> dict[tuple[str, str], RealtimeTrip]:
    """Decode the binary GTFS Realtime trip-updates feed."""
    message = FeedMessage()
    try:
        message.ParseFromString(payload)
    except DecodeError as err:
        raise ValueError("The realtime feed is not valid GTFS Realtime") from err

    result: dict[tuple[str, str], RealtimeTrip] = {}
    for entity in message.entity:
        if not entity.HasField("trip_update"):
            continue
        update = entity.trip_update
        trip_descriptor = update.trip
        trip_id = trip_descriptor.trip_id
        if not trip_id:
            continue
        start_date = trip_descriptor.start_date
        cancelled = trip_descriptor.schedule_relationship == TRIP_CANCELED
        trip_delay = update.delay if update.HasField("delay") else None
        stop_updates: dict[tuple[int | None, str | None], RealtimeStopUpdate] = {}
        for stop_update in update.stop_time_update:
            stop_id = stop_update.stop_id or None
            stop_sequence = (
                stop_update.stop_sequence
                if stop_update.HasField("stop_sequence")
                else None
            )
            if stop_id is None and stop_sequence is None:
                continue
            arrival_timestamp, arrival_delay = _event_values(
                stop_update.arrival if stop_update.HasField("arrival") else None
            )
            departure_timestamp, departure_delay = _event_values(
                stop_update.departure if stop_update.HasField("departure") else None
            )
            occupancy = (
                _occupancy(stop_update.departure_occupancy_status)
                if stop_update.HasField("departure_occupancy_status")
                else None
            )
            stop_updates[(stop_sequence, stop_id)] = RealtimeStopUpdate(
                arrival_timestamp=arrival_timestamp,
                arrival_delay=arrival_delay,
                departure_timestamp=departure_timestamp,
                departure_delay=departure_delay,
                skipped=(stop_update.schedule_relationship == STOP_SKIPPED),
                occupancy=occupancy,
                occupancy_breakdowns=(
                    [
                        {
                            "type": "carriage",
                            "label": "Carriages",
                            "items": carriages,
                        }
                    ]
                    if (carriages := _carriage_details(stop_update))
                    else []
                ),
                stop_sequence=stop_sequence,
                stop_id=stop_id,
            )
        result[(trip_id, start_date)] = RealtimeTrip(
            cancelled=cancelled,
            trip_delay=trip_delay,
            stops=stop_updates,
            trip_id=trip_id,
            service_date=start_date,
        )
    return result


def parse_vehicle_positions(payload: bytes) -> dict[tuple[str, str], str]:
    """Decode current vehicle occupancy, keyed by GTFS trip and service date."""
    message = FeedMessage()
    try:
        message.ParseFromString(payload)
    except DecodeError as err:
        raise ValueError(
            "The vehicle-position feed is not valid GTFS Realtime"
        ) from err

    result: dict[tuple[str, str], str] = {}
    for entity in message.entity:
        if not entity.HasField("vehicle"):
            continue
        vehicle = entity.vehicle
        trip = vehicle.trip
        if not trip.trip_id or not vehicle.HasField("occupancy_status"):
            continue
        occupancy = _occupancy(vehicle.occupancy_status)
        if occupancy is not None:
            start_date = trip.start_date if trip.HasField("start_date") else ""
            result[(trip.trip_id, start_date)] = occupancy
    return result


def _event_values(event: Any) -> tuple[int | None, int | None]:
    """Extract a validated GTFS Realtime stop-event time and delay."""
    timestamp = event.time if event is not None and event.HasField("time") else None
    if timestamp is not None:
        if timestamp < 0:
            timestamp = None
        else:
            try:
                datetime.fromtimestamp(timestamp, tz=timezone.utc)
            except (OverflowError, OSError, ValueError):
                timestamp = None
    delay = event.delay if event is not None and event.HasField("delay") else None
    return timestamp, delay
