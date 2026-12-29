"""Parse TfNSW Departure API platform data and match it to timetable trips."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
import json
import re
from typing import Any
from zoneinfo import ZoneInfo


_SYDNEY = ZoneInfo("Australia/Sydney")
_MAX_MATCH_DIFFERENCE = timedelta(seconds=90)
_PLATFORM_SUFFIX = re.compile(r"(?:platform|track)\s+(.+)$", re.IGNORECASE)


@dataclass(frozen=True)
class BoardDeparture:
    """One service on a TfNSW station departure board."""

    line: str
    destination: str
    scheduled: datetime
    platform: str


def parse_departure_board(payload: bytes) -> list[BoardDeparture]:
    """Parse platform assignments from a TfNSW rapidJSON station board."""
    try:
        document = json.loads(payload)
    except (UnicodeDecodeError, json.JSONDecodeError) as err:
        raise ValueError("TfNSW departure-board response is not valid JSON") from err
    if not isinstance(document, dict) or not isinstance(
        document.get("stopEvents"), list
    ):
        raise ValueError("TfNSW departure-board response is missing stop events")

    board: list[BoardDeparture] = []
    for event in document["stopEvents"]:
        if not isinstance(event, dict):
            continue
        transportation = event.get("transportation")
        location = event.get("location")
        if not isinstance(transportation, dict) or not isinstance(location, dict):
            continue
        line = transportation.get("number")
        destination = transportation.get("destination")
        destination_name = (
            destination.get("name") if isinstance(destination, dict) else ""
        )
        scheduled = _datetime(event.get("departureTimePlanned"))
        platform = _platform(location)
        if (
            not isinstance(line, str)
            or not line.strip()
            or scheduled is None
            or not platform
        ):
            continue
        board.append(
            BoardDeparture(
                line=line.strip(),
                destination=(
                    destination_name.strip()
                    if isinstance(destination_name, str)
                    else ""
                ),
                scheduled=scheduled,
                platform=platform,
            )
        )
    return board


def merge_platforms(
    departures: list[dict[str, Any]], board: list[BoardDeparture]
) -> list[dict[str, Any]]:
    """Attach an unambiguous live station-board platform to each scheduled trip."""
    if not board:
        return departures

    by_line: dict[str, list[BoardDeparture]] = {}
    for event in board:
        by_line.setdefault(event.line.casefold(), []).append(event)

    enriched: list[dict[str, Any]] = []
    for departure in departures:
        item = dict(departure)
        line = item.get("line")
        scheduled = _datetime(item.get("scheduled"))
        if isinstance(line, str) and scheduled is not None:
            candidates = [
                (abs(event.scheduled - scheduled), event)
                for event in by_line.get(line.strip().casefold(), [])
                if abs(event.scheduled - scheduled) <= _MAX_MATCH_DIFFERENCE
            ]
            if candidates:
                closest_difference = min(difference for difference, _ in candidates)
                closest = [
                    event
                    for difference, event in candidates
                    if difference == closest_difference
                ]
                platforms = {event.platform for event in closest}
                if len(platforms) == 1:
                    item["platform"] = platforms.pop()
        enriched.append(item)
    return enriched


def _datetime(value: object) -> datetime | None:
    """Parse an ISO timestamp and use NSW local time for an unzoned value."""
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.replace(tzinfo=_SYDNEY) if parsed.tzinfo is None else parsed


def _platform(location: dict[str, Any]) -> str:
    """Read the explicit platform property or the board's displayed location."""
    properties = location.get("properties")
    if isinstance(properties, dict):
        platform = properties.get("platform")
        if isinstance(platform, (str, int)) and str(platform).strip():
            value = str(platform).strip()
            suffix = _PLATFORM_SUFFIX.search(value)
            return suffix.group(1).strip() if suffix else value

    for key in ("disassembledName", "name"):
        label = location.get(key)
        if isinstance(label, str):
            suffix = _PLATFORM_SUFFIX.search(label.strip())
            if suffix:
                return suffix.group(1).strip()
    return ""
