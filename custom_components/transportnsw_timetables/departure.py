"""Typed departures and the public Departures v2 serialization boundary."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any


@dataclass(frozen=True, slots=True)
class Departure:
    """A scheduled service with its identity and optional live enrichments."""

    id: str
    line: str
    mode: str
    origin: str
    headsign: str
    scheduled: datetime
    estimated: datetime
    realtime: bool
    delay: int | None = None
    cancelled: bool = False
    color: str | None = None
    platform: str | None = None
    occupancy: str | None = None
    occupancy_breakdowns: tuple[dict[str, Any], ...] = ()
    arrival_scheduled: datetime | None = None
    arrival_estimated: datetime | None = None
    map_match_key: tuple[tuple[str, int, int], ...] | None = None


def format_departures_v2(departures: list[Departure]) -> list[dict[str, Any]]:
    """Serialize typed departures into the stable Departures v2 row format."""
    return [_format_departure_v2(departure) for departure in departures]


def _format_departure_v2(departure: Departure) -> dict[str, Any]:
    """Serialize one departure, omitting values the card contract treats as absent."""
    item: dict[str, Any] = {
        "id": departure.id,
        "line": departure.line,
        "mode": departure.mode,
        "origin": departure.origin,
        "headsign": departure.headsign,
        "scheduled": departure.scheduled.isoformat(),
        "estimated": departure.estimated.isoformat(),
        "realtime": departure.realtime,
    }
    if departure.delay:
        item["delay"] = departure.delay
    if departure.cancelled:
        item["cancelled"] = True
    if departure.color:
        item["color"] = departure.color
    if departure.mode != "bus" and departure.platform:
        item["platform"] = departure.platform
    if departure.occupancy is not None:
        item["occupancy"] = departure.occupancy
    if departure.occupancy_breakdowns:
        item["occupancy_breakdowns"] = [
            dict(breakdown) for breakdown in departure.occupancy_breakdowns
        ]
    if (
        departure.arrival_scheduled is not None
        and departure.arrival_estimated is not None
    ):
        item["arrival_scheduled"] = departure.arrival_scheduled.isoformat()
        item["arrival_estimated"] = departure.arrival_estimated.isoformat()
    return item
