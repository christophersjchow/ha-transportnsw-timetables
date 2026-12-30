"""Parse TfNSW Departure API platform data and match it to timetable trips."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
import json
import re
from typing import Any
from zoneinfo import ZoneInfo


_SYDNEY = ZoneInfo("Australia/Sydney")

_ROUTE_CODE = re.compile(r"^\s*([A-Za-z]{1,3}\s*\d{1,4}|\d{1,4})(?:\b|$)")
_MAX_MATCH_DIFFERENCE = timedelta(seconds=90)
_PLATFORM_SUFFIX = re.compile(r"(?:platform|track)\s+(.+)$", re.IGNORECASE)
_STATION_PLATFORM_CODE = re.compile(r"^[A-Z]{3,4}(\d+[A-Z]?)$", re.IGNORECASE)


@dataclass(frozen=True)
class BoardDeparture:
    """One service on a TfNSW station departure board."""

    line: str
    destination: str
    scheduled: datetime
    platform: str


def _line_code(value: str) -> str:
    """Reduce a Trip Planner route label to its GTFS route short name."""
    text = value.strip()
    match = _ROUTE_CODE.match(text)
    return re.sub(r"\s+", "", match.group(1)).upper() if match else text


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
        line_value = transportation.get("number")
        destination = transportation.get("destination")
        destination_name = (
            destination.get("name") if isinstance(destination, dict) else ""
        )
        scheduled = _datetime(event.get("departureTimePlanned"))
        platform = _platform(location)
        if (
            not isinstance(line_value, str)
            or not line_value.strip()
            or scheduled is None
            or not platform
        ):
            continue
        board.append(
            BoardDeparture(
                line=_line_code(line_value),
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


def _stop_finder_candidate(
    location: object,
) -> tuple[dict[str, Any], dict[str, Any], str] | None:
    """Normalize a stop or platform result to its usable parent stop ID."""
    if not isinstance(location, dict):
        return None
    if location.get("type") == "stop":
        stop = location
    elif location.get("type") == "platform":
        parent = location.get("parent")
        if not isinstance(parent, dict) or parent.get("type") != "stop":
            return None
        stop = parent
    else:
        return None

    stop_id = stop.get("id")
    if not isinstance(stop_id, (str, int)) or not str(stop_id).strip():
        return None
    return location, stop, str(stop_id)


def _stop_finder_candidates(
    locations: list[Any],
) -> list[tuple[dict[str, Any], dict[str, Any], str]]:
    """Keep valid station and child-platform results in provider order."""
    return [
        candidate
        for location in locations
        if (candidate := _stop_finder_candidate(location)) is not None
    ]


def _single_stop_id(stop_ids: set[str]) -> str | None:
    """Return an ID only when the candidate set identifies one stop."""
    return next(iter(stop_ids)) if len(stop_ids) == 1 else None


def _select_stop_finder_candidate(
    candidates: list[tuple[dict[str, Any], dict[str, Any], str]], query: str
) -> str | None:
    """Resolve exact names first, then the provider best flag, then uniqueness."""
    exact_ids = {
        stop_id
        for _, stop, stop_id in candidates
        if any(
            _normalized_name(stop.get(key, "")) == query
            for key in ("name", "disassembledName")
            if isinstance(stop.get(key), str)
        )
    }
    exact_match = _single_stop_id(exact_ids)
    if exact_match is not None:
        return exact_match

    best_ids = {
        stop_id
        for location, stop, stop_id in candidates
        if _is_best(location.get("isBest")) or _is_best(stop.get("isBest"))
    }
    best_match = _single_stop_id(best_ids)
    if best_match is not None:
        return best_match
    return _single_stop_id({stop_id for _, _, stop_id in candidates})


def parse_stop_finder(payload: bytes, stop_name: str) -> str | None:
    """Resolve a GTFS station name to the Trip Planner API's stop ID."""
    try:
        document = json.loads(payload)
    except (UnicodeDecodeError, json.JSONDecodeError) as err:
        raise ValueError("TfNSW stop-finder response is not valid JSON") from err
    if not isinstance(document, dict) or not isinstance(
        document.get("locations"), list
    ):
        raise ValueError("TfNSW stop-finder response is missing locations")
    candidates = _stop_finder_candidates(document["locations"])
    if not candidates:
        return None
    return _select_stop_finder_candidate(candidates, _normalized_name(stop_name))


def summarize_stop_finder(payload: bytes, limit: int = 5) -> str:
    """Summarize public Stop Finder candidates without exposing response details."""
    try:
        document = json.loads(payload)
    except UnicodeDecodeError, json.JSONDecodeError:
        return "invalid JSON"
    if not isinstance(document, dict) or not isinstance(
        document.get("locations"), list
    ):
        return "no locations list"

    summaries: list[str] = []
    for location in document["locations"]:
        if not isinstance(location, dict):
            continue
        location_type = _summary_value(location.get("type"))
        location_id = _summary_value(location.get("id"))
        name = _summary_value(location.get("disassembledName") or location.get("name"))
        summary = f"{location_type} id={location_id} name={name}"
        parent = location.get("parent")
        if isinstance(parent, dict):
            parent_type = _summary_value(parent.get("type"))
            parent_id = _summary_value(parent.get("id"))
            parent_name = _summary_value(
                parent.get("disassembledName") or parent.get("name")
            )
            summary += f" parent={parent_type} id={parent_id} name={parent_name}"
        summaries.append(summary)
        if len(summaries) >= limit:
            break
    return "; ".join(summaries) if summaries else "empty locations"


def _summary_value(value: object) -> str:
    """Return a short, one-line public value suitable for an error message."""
    if isinstance(value, (str, int, float, bool)):
        return str(value).replace("\n", " ")[:80]
    return "?"


def _is_best(value: object) -> bool:
    """Accept the common boolean forms used by rapidJSON Stop Finder."""
    if value is True:
        return True
    return (
        isinstance(value, (str, int))
        and not isinstance(value, bool)
        and str(value).strip().casefold() in {"true", "1"}
    )


def merge_platforms(
    departures: list[dict[str, Any]], board: list[BoardDeparture]
) -> list[dict[str, Any]]:
    """Attach an unambiguous live station-board platform to each scheduled trip."""
    if not board:
        if not any(
            item.get("mode") == "bus" and item.get("platform") for item in departures
        ):
            return departures

    by_line: dict[str, list[BoardDeparture]] = {}
    for event in board:
        by_line.setdefault(event.line.casefold(), []).append(event)

    enriched: list[dict[str, Any]] = []
    for departure in departures:
        item = dict(departure)
        if item.get("mode") == "bus":
            # TfNSW reports bus stands using the API's generic platform field;
            # the card should not present those as bus platforms.
            item.pop("platform", None)
            enriched.append(item)
            continue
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


def _normalized_name(value: str) -> str:
    """Ignore whitespace and punctuation when comparing station labels."""
    return re.sub(r"[^\w]", "", value.casefold())


def _platform(location: dict[str, Any]) -> str:
    """Read a human-readable platform number from the board location."""
    properties = location.get("properties")
    if isinstance(properties, dict):
        platform = properties.get("platform")
        if isinstance(platform, (str, int)) and str(platform).strip():
            return _normalize_platform(str(platform))

    for key in ("disassembledName", "name"):
        label = location.get(key)
        if isinstance(label, str):
            suffix = _PLATFORM_SUFFIX.search(label.strip())
            if suffix:
                return _normalize_platform(suffix.group(1))
    return ""


def _normalize_platform(value: str) -> str:
    """Remove display labels and TfNSW's station prefix from platform codes."""
    text = value.strip()
    suffix = _PLATFORM_SUFFIX.search(text)
    if suffix:
        text = suffix.group(1).strip()
    code = _STATION_PLATFORM_CODE.fullmatch(text)
    return code.group(1) if code else text
