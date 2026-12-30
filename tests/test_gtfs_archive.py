"""Focused tests for GTFS archive member and CSV validation."""

from __future__ import annotations

from io import BytesIO
from zipfile import ZipFile

import pytest

from custom_components.transportnsw_timetables.gtfs_archive import (
    GtfsArchiveError,
    _rows,
    _table_member,
    _validated_stop_time_values,
)


def _archive(entries: list[tuple[str, bytes]]) -> BytesIO:
    """Return an in-memory ZIP with the provided member payloads."""
    output = BytesIO()
    with ZipFile(output, "w") as archive:
        for name, payload in entries:
            archive.writestr(name, payload)
    output.seek(0)
    return output


def test_table_member_matches_nested_basename_and_rejects_duplicate_names() -> None:
    """Nested feed paths are valid, but repeated table basenames are ambiguous."""
    with ZipFile(_archive([("feed/stops.txt", b"stop_id,stop_name\n")])) as archive:
        assert _table_member(archive, "stops.txt") == "feed/stops.txt"

    with (
        ZipFile(
            _archive(
                [
                    ("feed/stops.txt", b"stop_id,stop_name\n"),
                    ("backup/stops.txt", b"stop_id,stop_name\n"),
                ]
            )
        ) as archive,
        pytest.raises(GtfsArchiveError, match="duplicate stops.txt"),
    ):
        _table_member(archive, "stops.txt")


def test_rows_checks_required_headers_and_streams_valid_rows() -> None:
    """Required fields are validated before DictReader rows are exposed."""
    with ZipFile(
        _archive(
            [
                (
                    "feed/stops.txt",
                    b"stop_id,stop_name\nEPP,Epping Station\n",
                )
            ]
        )
    ) as archive:
        assert list(
            _rows(archive, "stops.txt", required=True, headers=("stop_id", "stop_name"))
        ) == [{"stop_id": "EPP", "stop_name": "Epping Station"}]
        with pytest.raises(
            GtfsArchiveError, match="missing required stops.txt columns"
        ):
            list(
                _rows(archive, "stops.txt", required=True, headers=("parent_station",))
            )


def test_rows_rejects_missing_required_table() -> None:
    """A required GTFS table cannot silently become an empty iterator."""
    with (
        ZipFile(_archive([])) as archive,
        pytest.raises(GtfsArchiveError, match="missing stops.txt"),
    ):
        list(_rows(archive, "stops.txt", required=True))


def test_stop_time_validator_accepts_blank_untimed_intermediate_rows() -> None:
    """A timepoint-zero row may omit both times for later interpolation."""
    assert _validated_stop_time_values(
        {
            "trip_id": "TRIP",
            "stop_id": "MID",
            "stop_sequence": "2",
            "timepoint": "0",
            "arrival_time": "",
            "departure_time": "",
        }
    ) == (2, "", "")
