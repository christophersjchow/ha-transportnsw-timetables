"""Tests for rejecting incomplete timetables before cache replacement."""

from __future__ import annotations

import csv
import io
import struct
import warnings
import zipfile
from datetime import date
from zoneinfo import ZoneInfo

import pytest

from custom_components.transportnsw_timetables.gtfs import (
    GtfsArchiveError,
    GtfsSchedule,
    Journey,
    _route_mode,
)
from tests.helpers import block_schedule_bundle, now_sydney, schedule_bundle


def _read_csv(bundle: bytes, filename: str) -> tuple[list[str], list[dict[str, str]]]:
    with zipfile.ZipFile(io.BytesIO(bundle)) as archive:
        member = next(name for name in archive.namelist() if name.endswith(filename))
        text = archive.read(member).decode("utf-8-sig")
    reader = csv.DictReader(io.StringIO(text))
    return list(reader.fieldnames or []), list(reader)


def _csv_bytes(headers: list[str], rows: list[dict[str, str]]) -> bytes:
    output = io.StringIO(newline="")
    writer = csv.DictWriter(output, fieldnames=headers)
    writer.writeheader()
    writer.writerows(rows)
    return output.getvalue().encode()


def _rewrite(
    bundle: bytes,
    replacements: dict[str, bytes | None],
    *,
    duplicate: tuple[str, bytes] | None = None,
) -> bytes:
    """Replace or remove feed tables in a small synthetic bundle."""
    output = io.BytesIO()
    found: set[str] = set()
    with zipfile.ZipFile(io.BytesIO(bundle)) as source:
        with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as target:
            for member in source.infolist():
                basename = member.filename.rsplit("/", 1)[-1]
                if basename in replacements:
                    found.add(basename)
                    value = replacements[basename]
                    if value is not None:
                        target.writestr(member.filename, value)
                else:
                    target.writestr(member.filename, source.read(member.filename))
            for filename, value in replacements.items():
                if filename not in found and value is not None:
                    target.writestr(f"feed/{filename}", value)
            if duplicate is not None:
                filename, value = duplicate
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore", UserWarning)
                    target.writestr(f"duplicate/{filename}", value)
    return output.getvalue()


def _replace_rows(
    bundle: bytes,
    filename: str,
    update,
) -> bytes:
    headers, rows = _read_csv(bundle, filename)
    update(rows)
    return _rewrite(bundle, {filename: _csv_bytes(headers, rows)})


@pytest.mark.parametrize(
    "filename", ["stops.txt", "routes.txt", "trips.txt", "stop_times.txt"]
)
def test_from_zip_rejects_missing_required_tables(filename: str) -> None:
    """A missing core table cannot be mistaken for an empty schedule."""
    with pytest.raises(GtfsArchiveError, match="missing"):
        GtfsSchedule.from_zip(_rewrite(schedule_bundle(), {filename: None}), {"EPP"})


def test_from_zip_requires_calendar_or_calendar_dates() -> None:
    """A bundle without either supported service calendar is not usable."""
    bundle = _rewrite(
        schedule_bundle(), {"calendar.txt": None, "calendar_dates.txt": None}
    )
    with pytest.raises(GtfsArchiveError, match="calendar"):
        GtfsSchedule.from_zip(bundle, {"EPP"})


def test_from_zip_rejects_required_tables_with_only_a_header() -> None:
    """An empty table is not treated as a valid no-departure query."""
    bundle = _rewrite(
        schedule_bundle(),
        {"stop_times.txt": b"trip_id,stop_id,stop_sequence,arrival_time\n"},
    )
    with pytest.raises(GtfsArchiveError, match="no stop-time rows"):
        GtfsSchedule.from_zip(bundle, {"EPP"})


def test_from_zip_rejects_missing_required_header() -> None:
    """A table with a header but no required identifiers is rejected."""
    bundle = _rewrite(
        schedule_bundle(),
        {"stop_times.txt": b"trip_id,stop_id,arrival_time,departure_time\n"},
    )
    with pytest.raises(GtfsArchiveError, match="columns"):
        GtfsSchedule.from_zip(bundle, {"EPP"})


def test_from_zip_rejects_required_table_without_header() -> None:
    """An empty required CSV is malformed rather than a valid empty result."""
    bundle = _rewrite(schedule_bundle(), {"stops.txt": b""})
    with pytest.raises(GtfsArchiveError, match="no header"):
        GtfsSchedule.from_zip(bundle, {"EPP"})


def test_from_zip_rejects_duplicate_headers() -> None:
    """Duplicate GTFS columns cannot be read consistently by DictReader."""
    bundle = _rewrite(
        schedule_bundle(),
        {"stops.txt": b"stop_id,stop_id,stop_name\nEPP,EPP,Epping\n"},
    )
    with pytest.raises(GtfsArchiveError, match="duplicate headers"):
        GtfsSchedule.from_zip(bundle, {"EPP"})


def test_from_zip_rejects_stop_times_without_time_columns() -> None:
    """A stop-time file must include at least one supported time column."""
    bundle = _rewrite(
        schedule_bundle(),
        {"stop_times.txt": b"trip_id,stop_id,stop_sequence\nTRIP_T9,EPP1,1\n"},
    )
    with pytest.raises(GtfsArchiveError, match="time columns"):
        GtfsSchedule.from_zip(bundle, {"EPP"})


def test_from_zip_rejects_a_stops_table_without_usable_rows() -> None:
    """A header-only stops table is not a usable timetable archive."""
    bundle = _rewrite(schedule_bundle(), {"stops.txt": b"stop_id,stop_name\n"})
    with pytest.raises(GtfsArchiveError, match="no usable stops"):
        GtfsSchedule.from_zip(bundle, {"EPP"})


def test_from_zip_rejects_stop_times_table_without_rows() -> None:
    """A header-only stop-times table cannot replace a populated cache."""
    bundle = _rewrite(
        schedule_bundle(),
        {
            "stop_times.txt": (
                b"trip_id,stop_id,stop_sequence,arrival_time,departure_time\n"
            )
        },
    )
    with pytest.raises(GtfsArchiveError, match="no stop-time rows"):
        GtfsSchedule.from_zip(bundle, {"EPP"})


@pytest.mark.parametrize("endpoint_stop_id", ["HBR", "PAR"])
def test_from_zip_rejects_blank_times_at_trip_endpoints(
    endpoint_stop_id: str,
) -> None:
    """TfNSW requires arrival and departure times at each trip endpoint."""

    def clear_endpoint_times(rows: list[dict[str, str]]) -> None:
        for row in rows:
            if row["trip_id"] == "TRIP_T9" and row["stop_id"] == endpoint_stop_id:
                row["arrival_time"] = ""
                row["departure_time"] = ""

    bundle = _replace_rows(schedule_bundle(), "stop_times.txt", clear_endpoint_times)

    with pytest.raises(GtfsArchiveError, match="endpoint times"):
        GtfsSchedule.from_zip(bundle, {"EPP", "PAR"})


def test_from_zip_rejects_duplicate_required_table_names() -> None:
    """Nested archive paths do not make duplicate GTFS tables ambiguous."""
    original = _read_csv(schedule_bundle(), "stops.txt")
    duplicate = _csv_bytes(*original)
    with pytest.raises(GtfsArchiveError, match="duplicate stops.txt"):
        GtfsSchedule.from_zip(
            _rewrite(schedule_bundle(), {}, duplicate=("stops.txt", duplicate)),
            {"EPP"},
        )


def test_from_zip_rejects_truncated_archive_as_validation_error() -> None:
    """Truncated ZIP metadata fails with the parser's controlled archive error."""
    with pytest.raises(GtfsArchiveError, match="malformed"):
        GtfsSchedule.from_zip(schedule_bundle()[:-16], {"EPP"})


def test_from_zip_rejects_corrupt_compressed_table_stream() -> None:
    """A table stream with a bad checksum cannot replace the cached schedule."""
    bundle = bytearray(schedule_bundle())
    with zipfile.ZipFile(io.BytesIO(bundle)) as archive:
        member = archive.getinfo("feed/stops.txt")
    filename_size, extra_size = struct.unpack_from(
        "<HH", bundle, member.header_offset + 26
    )
    data_start = member.header_offset + 30 + filename_size + extra_size
    corrupt_offset = data_start + member.compress_size // 2
    bundle[corrupt_offset] ^= 0xFF

    with pytest.raises(GtfsArchiveError):
        GtfsSchedule.from_zip(bytes(bundle), {"EPP"})


@pytest.mark.parametrize("bad_time", ["25:60:00", "9:00", "bad"])
def test_from_zip_rejects_invalid_selected_stop_times(bad_time: str) -> None:
    """Nonblank selected stop times must use the GTFS time format."""

    def update(rows: list[dict[str, str]]) -> None:
        row = next(
            row
            for row in rows
            if row["trip_id"] == "TRIP_T9" and row["stop_id"] == "EPP1"
        )
        row["departure_time"] = bad_time

    bundle = _replace_rows(schedule_bundle(), "stop_times.txt", update)
    with pytest.raises(GtfsArchiveError, match="time"):
        GtfsSchedule.from_zip(bundle, {"EPP", "PAR"})


def test_from_zip_rejects_a_selected_stop_time_with_missing_trip_reference() -> None:
    """A selected stop-time row cannot refer to a trip omitted from trips.txt."""
    bundle = _replace_rows(
        schedule_bundle(),
        "trips.txt",
        lambda rows: rows.__setitem__(
            slice(None), [row for row in rows if row["trip_id"] != "TRIP_T9"]
        ),
    )
    with pytest.raises(GtfsArchiveError, match="missing trips"):
        GtfsSchedule.from_zip(bundle, {"EPP", "PAR"})


def test_from_zip_rejects_duplicate_stop_ids() -> None:
    """Duplicate stop identifiers make station references ambiguous."""

    def update(rows: list[dict[str, str]]) -> None:
        rows.append(rows[0].copy())

    bundle = _replace_rows(schedule_bundle(), "stops.txt", update)
    with pytest.raises(GtfsArchiveError, match="duplicate stop IDs"):
        GtfsSchedule.from_zip(bundle, {"EPP"})


def test_from_zip_rejects_invalid_selected_stop_sequence() -> None:
    """Selected stop times require an integer sequence."""

    def update(rows: list[dict[str, str]]) -> None:
        next(row for row in rows if row["trip_id"] == "TRIP_T9")["stop_sequence"] = (
            "first"
        )

    bundle = _replace_rows(schedule_bundle(), "stop_times.txt", update)
    with pytest.raises(GtfsArchiveError, match="stop sequence"):
        GtfsSchedule.from_zip(bundle, {"EPP"})


def test_from_zip_rejects_duplicate_stop_sequences_for_a_trip() -> None:
    """Stop sequences must uniquely order every referenced trip's stops."""

    def duplicate_sequence(rows: list[dict[str, str]]) -> None:
        first = next(row for row in rows if row["trip_id"] == "TRIP_T9")
        origin = next(
            row
            for row in rows
            if row["trip_id"] == "TRIP_T9" and row["stop_id"] == "EPP1"
        )
        origin["stop_sequence"] = first["stop_sequence"]

    bundle = _replace_rows(schedule_bundle(), "stop_times.txt", duplicate_sequence)
    with pytest.raises(GtfsArchiveError, match="duplicate stop sequences"):
        GtfsSchedule.from_zip(bundle, {"EPP", "PAR"})


@pytest.mark.parametrize("invalid_timepoint", ["2", "bogus"])
def test_from_zip_rejects_invalid_timepoint_values(invalid_timepoint: str) -> None:
    """The optional timepoint flag accepts only blank, zero or one."""
    headers, rows = _read_csv(schedule_bundle(), "stop_times.txt")
    headers.append("timepoint")
    for row in rows:
        row["timepoint"] = ""
    origin = next(
        row for row in rows if row["trip_id"] == "TRIP_T9" and row["stop_id"] == "EPP1"
    )
    origin["timepoint"] = invalid_timepoint
    bundle = _rewrite(schedule_bundle(), {"stop_times.txt": _csv_bytes(headers, rows)})

    with pytest.raises(GtfsArchiveError, match="invalid timepoint"):
        GtfsSchedule.from_zip(bundle, {"EPP", "PAR"})


def test_from_zip_rejects_incomplete_selected_stop_time() -> None:
    """A selected stop-time row cannot omit its trip ID."""

    def update(rows: list[dict[str, str]]) -> None:
        next(row for row in rows if row["stop_id"] == "EPP1")["trip_id"] = ""

    bundle = _replace_rows(schedule_bundle(), "stop_times.txt", update)
    with pytest.raises(GtfsArchiveError, match="incomplete selected stop time"):
        GtfsSchedule.from_zip(bundle, {"EPP"})


def test_from_zip_rejects_incomplete_selected_trip() -> None:
    """A selected trip must reference both a route and a service."""

    def update(rows: list[dict[str, str]]) -> None:
        next(row for row in rows if row["trip_id"] == "TRIP_T9")["route_id"] = ""

    bundle = _replace_rows(schedule_bundle(), "trips.txt", update)
    with pytest.raises(GtfsArchiveError, match="incomplete selected trip"):
        GtfsSchedule.from_zip(bundle, {"EPP"})


def test_from_zip_reports_retired_selected_stop_ids_without_rejecting_feed() -> None:
    """A removed stop is reported by ID while available schedule rows remain."""
    schedule = GtfsSchedule.from_zip(schedule_bundle(), {"EPP", "RETIRED"})

    assert schedule.missing_stop_ids == {"RETIRED"}
    assert "EPP" in schedule.stops
    assert (
        schedule.journeys(
            now_sydney(), {}, {"affected": Journey("affected", "EPP", "RETIRED")}
        )["affected"]
        == []
    )


def test_child_platform_ids_are_not_reported_as_retired_stops() -> None:
    """Grouped journey IDs can include valid child platforms outside stop_options."""
    schedule = GtfsSchedule.from_zip(schedule_bundle(), {"EPP", "EPP1"})

    assert schedule.missing_stop_ids == frozenset()


def test_from_zip_skips_unusable_unrelated_stop_rows() -> None:
    """An unreferenced stop without a name does not reject selected journeys."""

    def update(rows: list[dict[str, str]]) -> None:
        rows.append(
            {
                "stop_id": "UNRELATED",
                "stop_name": "",
                "stop_code": "",
                "platform_code": "",
                "parent_station": "",
                "location_type": "0",
            }
        )

    schedule = GtfsSchedule.from_zip(
        _replace_rows(schedule_bundle(), "stops.txt", update), {"EPP", "PAR"}
    )
    assert schedule.missing_stop_ids == frozenset()


def test_from_zip_rejects_selected_stop_row_without_name() -> None:
    """A selected stop with no usable name is malformed, not silently missing."""

    def update(rows: list[dict[str, str]]) -> None:
        next(row for row in rows if row["stop_id"] == "EPP")["stop_name"] = ""

    with pytest.raises(GtfsArchiveError, match="unusable selected stop"):
        GtfsSchedule.from_zip(
            _replace_rows(schedule_bundle(), "stops.txt", update), {"EPP", "PAR"}
        )


def test_from_zip_accepts_calendar_dates_only_and_empty_service_dates() -> None:
    """Calendar-dates-only feeds can represent a date with no active trips."""
    calendar_dates = b"service_id,date,exception_type\nWEEK,20261228,2\n"
    bundle = _rewrite(
        schedule_bundle(),
        {"calendar.txt": None, "calendar_dates.txt": calendar_dates},
    )
    schedule = GtfsSchedule.from_zip(bundle, {"EPP", "PAR"})

    assert schedule._active_services(date(2026, 12, 28)) == set()
    assert (
        schedule.journeys(
            now_sydney(), {}, {"journey": Journey("journey", "EPP", "PAR")}
        )["journey"]
        == []
    )


def test_from_zip_accepts_over_midnight_gtfs_times() -> None:
    """Hours greater than 24 remain valid GTFS service times."""

    def update(rows: list[dict[str, str]]) -> None:
        row = next(
            row
            for row in rows
            if row["trip_id"] == "TRIP_T9" and row["stop_id"] == "EPP1"
        )
        row["departure_time"] = "23:50:00"
        row["arrival_time"] = "23:50:00"
        destination = next(
            row
            for row in rows
            if row["trip_id"] == "TRIP_T9" and row["stop_id"] == "PAR"
        )
        destination["departure_time"] = "25:00:00"
        destination["arrival_time"] = "25:00:00"

    schedule = GtfsSchedule.from_zip(
        _replace_rows(schedule_bundle(), "stop_times.txt", update), {"EPP", "PAR"}
    )

    assert (
        next(
            item
            for item in schedule.trip_stop_times["TRIP_T9"]
            if item.stop_id == "PAR"
        ).arrival_time
        == "25:00:00"
    )


def test_from_zip_maps_blank_route_type_to_other() -> None:
    """A blank provider route type does not get fabricated as a bus."""
    bundle = _replace_rows(
        schedule_bundle(),
        "routes.txt",
        lambda rows: next(row for row in rows if row["route_id"] == "T9").__setitem__(
            "route_type", ""
        ),
    )
    schedule = GtfsSchedule.from_zip(bundle, {"EPP", "PAR"})

    assert _route_mode(schedule.routes["T9"].route_type) == "other"


def test_from_zip_rejects_selected_trip_with_missing_route() -> None:
    """A selected trip cannot be published without its route definition."""
    bundle = _replace_rows(
        schedule_bundle(),
        "routes.txt",
        lambda rows: rows.__setitem__(
            slice(None), [row for row in rows if row["route_id"] != "T9"]
        ),
    )
    with pytest.raises(GtfsArchiveError, match="missing routes"):
        GtfsSchedule.from_zip(bundle, {"EPP", "PAR"})


def test_from_zip_uses_feed_timezone_after_validation() -> None:
    """Schedule validation leaves the GTFS agency timezone intact."""
    schedule = GtfsSchedule.from_zip(schedule_bundle(), {"EPP", "PAR"})
    assert schedule.timezone == ZoneInfo("Australia/Sydney")


def test_from_zip_rejects_duplicate_selected_trip_rows() -> None:
    """The endpoint trip phase rejects ambiguous selected identifiers."""

    def duplicate_first(rows: list[dict[str, str]]) -> None:
        rows.append(rows[0].copy())

    with pytest.raises(GtfsArchiveError, match="duplicate selected trip IDs"):
        GtfsSchedule.from_zip(
            _replace_rows(schedule_bundle(), "trips.txt", duplicate_first), {"EPP"}
        )


def test_from_zip_rejects_trips_table_without_rows() -> None:
    """The selected endpoint phase requires at least one trip row."""
    bundle = _rewrite(
        schedule_bundle(), {"trips.txt": b"route_id,service_id,trip_id\n"}
    )
    with pytest.raises(GtfsArchiveError, match="no trip rows"):
        GtfsSchedule.from_zip(bundle, {"EPP"})


def test_from_zip_rejects_incomplete_referenced_block_continuation() -> None:
    """A referenced block trip must carry its route and service identifiers."""

    def clear_continuation_route(rows: list[dict[str, str]]) -> None:
        next(row for row in rows if row["trip_id"] == "TRIP_FROM_CENTRAL")[
            "route_id"
        ] = ""

    bundle = _replace_rows(
        block_schedule_bundle(), "trips.txt", clear_continuation_route
    )
    with pytest.raises(GtfsArchiveError, match="incomplete referenced trip"):
        GtfsSchedule.from_zip(bundle, {"PAR"})


def test_from_zip_rejects_duplicate_referenced_block_continuation() -> None:
    """The block scan rejects duplicate continuation identifiers."""

    def duplicate_continuation(rows: list[dict[str, str]]) -> None:
        row = next(row for row in rows if row["trip_id"] == "TRIP_FROM_CENTRAL")
        rows.append(row.copy())

    bundle = _replace_rows(block_schedule_bundle(), "trips.txt", duplicate_continuation)
    with pytest.raises(GtfsArchiveError, match="duplicate referenced trip IDs"):
        GtfsSchedule.from_zip(bundle, {"PAR"})


def test_from_zip_rejects_stop_time_for_unselected_missing_stop() -> None:
    """Relevant trips cannot contain a row referencing an unknown stop."""

    def replace_nonselected_stop(rows: list[dict[str, str]]) -> None:
        next(row for row in rows if row["stop_id"] == "HBR")["stop_id"] = "UNKNOWN"

    bundle = _replace_rows(
        schedule_bundle(), "stop_times.txt", replace_nonselected_stop
    )
    with pytest.raises(GtfsArchiveError, match="stop time for a missing stop"):
        GtfsSchedule.from_zip(bundle, {"EPP"})


def test_from_zip_rejects_routes_table_without_rows() -> None:
    """The referenced route phase rejects a header-only table."""
    bundle = _rewrite(schedule_bundle(), {"routes.txt": b"route_id,route_type\n"})
    with pytest.raises(GtfsArchiveError, match="no route rows"):
        GtfsSchedule.from_zip(bundle, {"EPP"})


def test_from_zip_rejects_duplicate_selected_route_rows() -> None:
    """A route referenced by multiple trips must still occur only once."""

    def duplicate_first(rows: list[dict[str, str]]) -> None:
        rows.append(rows[0].copy())

    with pytest.raises(GtfsArchiveError, match="duplicate selected route"):
        GtfsSchedule.from_zip(
            _replace_rows(schedule_bundle(), "routes.txt", duplicate_first), {"EPP"}
        )


def test_from_zip_rejects_calendar_tables_without_rows() -> None:
    """At least one supported calendar table must provide a data row."""
    bundle = _rewrite(
        schedule_bundle(),
        {
            "calendar.txt": (
                b"service_id,monday,tuesday,wednesday,thursday,friday,saturday,"
                b"sunday,start_date,end_date\n"
            ),
            "calendar_dates.txt": b"service_id,date,exception_type\n",
        },
    )
    with pytest.raises(GtfsArchiveError, match="no usable calendar rows"):
        GtfsSchedule.from_zip(bundle, {"EPP"})


def test_from_zip_rejects_trips_without_calendar_definition() -> None:
    """Calendar rows for unrelated services do not validate selected trips."""
    bundle = _rewrite(
        schedule_bundle(),
        {
            "calendar.txt": (
                b"service_id,monday,tuesday,wednesday,thursday,friday,saturday,"
                b"sunday,start_date,end_date\n"
                b"OTHER,1,1,1,1,1,1,1,20261201,20270131\n"
            ),
            "calendar_dates.txt": b"service_id,date,exception_type\n",
        },
    )
    with pytest.raises(GtfsArchiveError, match="trips without a calendar definition"):
        GtfsSchedule.from_zip(bundle, {"EPP"})


def test_from_zip_rejects_duplicate_calendar_service_rows() -> None:
    """Selected weekly service IDs may not be defined more than once."""

    def duplicate_first(rows: list[dict[str, str]]) -> None:
        rows.append(rows[0].copy())

    with pytest.raises(GtfsArchiveError, match="duplicate calendar service IDs"):
        GtfsSchedule.from_zip(
            _replace_rows(schedule_bundle(), "calendar.txt", duplicate_first), {"EPP"}
        )


def test_from_zip_rejects_duplicate_calendar_exceptions() -> None:
    """A service cannot be added or removed twice on the same date."""
    payload = b"service_id,date,exception_type\nWEEK,20261228,1\nWEEK,20261228,1\n"
    bundle = _rewrite(schedule_bundle(), {"calendar_dates.txt": payload})
    with pytest.raises(GtfsArchiveError, match="duplicate calendar exceptions"):
        GtfsSchedule.from_zip(bundle, {"EPP"})


@pytest.mark.parametrize(
    ("date_value", "exception_type"),
    [("invalid", "1"), ("20261228", "invalid"), ("20261228", "3")],
)
def test_from_zip_rejects_invalid_calendar_exceptions(
    date_value: str, exception_type: str
) -> None:
    """Exception dates and kinds must use supported GTFS values."""
    payload = (
        f"service_id,date,exception_type\nWEEK,{date_value},{exception_type}\n"
    ).encode()
    bundle = _rewrite(schedule_bundle(), {"calendar_dates.txt": payload})
    with pytest.raises(GtfsArchiveError, match="calendar exception"):
        GtfsSchedule.from_zip(bundle, {"EPP"})
