"""GTFS ZIP member and CSV validation helpers."""

from __future__ import annotations

import csv
import io
import math
import re
import zipfile
import zlib
from collections.abc import Mapping
from datetime import datetime, tzinfo
from pathlib import PurePosixPath
from typing import Iterator
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .gtfs_models import Stop
from .matching import gtfs_time_seconds
from .platforms import normalize_platform


class GtfsArchiveError(ValueError):
    """A GTFS archive is incomplete or internally inconsistent."""


_GTFS_HEADERS: dict[str, tuple[str, ...]] = {
    "stops.txt": ("stop_id", "stop_name"),
    "routes.txt": ("route_id", "route_type"),
    "trips.txt": ("route_id", "service_id", "trip_id"),
    "stop_times.txt": ("trip_id", "stop_id", "stop_sequence"),
    "calendar.txt": (
        "service_id",
        "monday",
        "tuesday",
        "wednesday",
        "thursday",
        "friday",
        "saturday",
        "sunday",
        "start_date",
        "end_date",
    ),
    "calendar_dates.txt": ("service_id", "date", "exception_type"),
}


def _table_member(archive: zipfile.ZipFile, filename: str) -> str | None:
    """Find one table by basename and reject ambiguous duplicate members."""
    matches = [
        info.filename
        for info in archive.infolist()
        if not info.is_dir() and PurePosixPath(info.filename).name == filename
    ]
    if len(matches) > 1:
        raise GtfsArchiveError(f"The timetable archive contains duplicate {filename}")
    return matches[0] if matches else None


def _rows(
    archive: zipfile.ZipFile,
    filename: str,
    *,
    required: bool = False,
    headers: tuple[str, ...] = (),
) -> Iterator[dict[str, str]]:
    """Stream a GTFS CSV file, checking its header and unambiguous member."""
    member = _table_member(archive, filename)
    if member is None:
        if required:
            raise GtfsArchiveError(f"The timetable archive is missing {filename}")
        return
    with archive.open(member) as raw:
        text = io.TextIOWrapper(raw, encoding="utf-8-sig", newline="")
        reader = csv.DictReader(text)
        fieldnames = reader.fieldnames
        if not fieldnames:
            raise GtfsArchiveError(f"The timetable archive has no header in {filename}")
        if len(fieldnames) != len(set(fieldnames)):
            raise GtfsArchiveError(
                f"The timetable archive has duplicate headers in {filename}"
            )
        missing = set(headers).difference(fieldnames)
        if missing:
            raise GtfsArchiveError(
                f"The timetable archive is missing required {filename} columns"
            )
        if filename == "stop_times.txt" and not {
            "arrival_time",
            "departure_time",
        }.intersection(fieldnames):
            raise GtfsArchiveError(
                "The timetable archive is missing stop_times.txt time columns"
            )
        yield from reader


def _read_stops(
    archive: zipfile.ZipFile,
    *,
    required_stop_ids: set[str] | None = None,
) -> list[Stop]:
    """Read usable stops, rejecting malformed rows only when they are selected."""
    stops: list[Stop] = []
    seen: set[str] = set()
    for row in _rows(
        archive,
        "stops.txt",
        required=True,
        headers=_GTFS_HEADERS["stops.txt"],
    ):
        stop_id = _cell(row, "stop_id")
        if stop_id and stop_id in seen:
            raise GtfsArchiveError("The timetable archive has duplicate stop IDs")
        if stop_id:
            seen.add(stop_id)
        stop = _stop(row)
        if stop is None:
            if required_stop_ids is not None and stop_id in required_stop_ids:
                raise GtfsArchiveError(
                    "The timetable archive has an unusable selected stop"
                )
            continue
        stops.append(stop)
    return stops


def _validated_stop_time_values(row: Mapping[str, str | None]) -> tuple[int, str, str]:
    """Validate identifiers, sequence and any times present on a stop-time row."""
    trip_id = _cell(row, "trip_id")
    stop_id = _cell(row, "stop_id")
    sequence_value = _cell(row, "stop_sequence")
    try:
        sequence = int(sequence_value)
    except ValueError as err:
        raise GtfsArchiveError(
            "The timetable archive has an invalid stop sequence"
        ) from err
    if not trip_id or not stop_id or sequence < 0:
        raise GtfsArchiveError("The timetable archive has an unusable stop-time row")

    timepoint = _cell(row, "timepoint")
    if timepoint not in {"", "0", "1"}:
        raise GtfsArchiveError("The timetable archive has an invalid timepoint value")
    arrival_time = _cell(row, "arrival_time")
    departure_time = _cell(row, "departure_time")
    if timepoint == "1" and (not arrival_time or not departure_time):
        raise GtfsArchiveError(
            "The timetable archive has a timepoint stop without required times"
        )
    for value in (arrival_time, departure_time):
        if value and (
            not re.fullmatch(r"\d+:[0-5]\d:[0-5]\d", value)
            or gtfs_time_seconds(value) is None
        ):
            raise GtfsArchiveError("The timetable archive has an invalid GTFS time")
    return sequence, arrival_time, departure_time


def _cell(row: Mapping[str, str | None], name: str) -> str:
    """Return a trimmed text cell, tolerating missing values in provider CSVs."""
    value = row.get(name)
    return value.strip() if isinstance(value, str) else ""


def _calendar_row(row: Mapping[str, str | None]) -> dict[str, str] | None:
    """Return a valid weekly service row, skipping truncated provider records."""
    service_id = _cell(row, "service_id")
    start_date = _cell(row, "start_date")
    end_date = _cell(row, "end_date")
    weekdays = {
        day: _cell(row, day)
        for day in (
            "monday",
            "tuesday",
            "wednesday",
            "thursday",
            "friday",
            "saturday",
            "sunday",
        )
    }
    if (
        not service_id
        or not start_date
        or not end_date
        or any(value not in {"0", "1"} for value in weekdays.values())
    ):
        return None
    try:
        datetime.strptime(start_date, "%Y%m%d")
        datetime.strptime(end_date, "%Y%m%d")
    except ValueError:
        return None
    return {
        "service_id": service_id,
        **weekdays,
        "start_date": start_date,
        "end_date": end_date,
    }


def _feed_timezone(archive: zipfile.ZipFile) -> tzinfo:
    """Read the GTFS agency timezone, with TfNSW's NSW timezone as fallback."""
    for row in _rows(archive, "agency.txt"):
        name = _cell(row, "agency_timezone")
        if not name:
            continue
        try:
            return ZoneInfo(name)
        except ZoneInfoNotFoundError:
            continue
    return ZoneInfo("Australia/Sydney")


def _stop(row: dict[str, str]) -> Stop | None:
    """Build a stop record from a GTFS row."""
    stop_id = _cell(row, "stop_id")
    name = _cell(row, "stop_name")
    if not stop_id or not name:
        return None
    latitude, longitude = _stop_coordinates(row)
    return Stop(
        stop_id=stop_id,
        name=name,
        code=_cell(row, "stop_code"),
        platform=normalize_platform(_cell(row, "platform_code")),
        parent_station=_cell(row, "parent_station"),
        location_type=_cell(row, "location_type"),
        latitude=latitude,
        longitude=longitude,
    )


def _stop_coordinates(
    row: Mapping[str, str | None],
) -> tuple[float | None, float | None]:
    """Return a valid WGS84 coordinate pair or an absent map location."""
    latitude = _coordinate(_cell(row, "stop_lat"), -90, 90)
    longitude = _coordinate(_cell(row, "stop_lon"), -180, 180)
    if latitude is None or longitude is None:
        return None, None
    return latitude, longitude


def _coordinate(value: str, minimum: int, maximum: int) -> float | None:
    """Parse a finite coordinate within one inclusive WGS84 axis range."""
    if not value:
        return None
    try:
        coordinate = float(value)
    except ValueError:
        return None
    if not math.isfinite(coordinate) or not minimum <= coordinate <= maximum:
        return None
    return coordinate


def available_stops(bundle: bytes) -> list[Stop]:
    """Return selectable station rows, preferring station parents to platforms."""
    try:
        with zipfile.ZipFile(io.BytesIO(bundle)) as archive:
            all_stops = _read_stops(archive)
    except (
        zipfile.BadZipFile,
        csv.Error,
        UnicodeDecodeError,
        OSError,
        EOFError,
        zlib.error,
    ) as err:
        raise ValueError("The timetable archive is malformed") from err
    stations = [
        stop
        for stop in all_stops
        if stop.location_type == "1" or not stop.parent_station
    ]
    return sorted(stations, key=lambda stop: (stop.name.casefold(), stop.stop_id))
