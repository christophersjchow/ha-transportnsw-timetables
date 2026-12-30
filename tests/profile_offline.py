"""Run local timetable measurements, then the Home Assistant startup profile."""

from __future__ import annotations

import asyncio
import csv
import hashlib
import io
import json
import os
import statistics
import subprocess
import sys
import time
import tracemalloc
import zipfile
from datetime import datetime
from zoneinfo import ZoneInfo

from custom_components.transportnsw_timetables.gtfs import (
    GtfsSchedule,
    Journey,
    build_stop_search_index,
)
from tests.helpers import block_schedule_bundle, scaling_schedule_bundle

SELECTED_STOPS = {"O", "M", "D"}
SELECTED_ENDPOINTS = {"ORIGIN", "DESTINATION"}
SERVICE_NOW = datetime(2026, 12, 28, 9, 0, tzinfo=ZoneInfo("Australia/Sydney"))
SCALE_JOURNEY = {"bus": Journey("bus", "O", "D", ("D",))}
FOUR_JOURNEYS = {
    "trains": Journey("trains", "O", "D", ("D",)),
    "metro": Journey("metro", "O", "D", ("D",)),
    "bus-primary": Journey("bus-primary", "O", "D", ("D",)),
    "bus-secondary": Journey("bus-secondary", "O", "D", ("D",)),
}


def _measure(callable_, repetitions: int = 3) -> float:
    """Return the median duration of a synchronous callable in milliseconds."""
    samples = []
    for _ in range(repetitions):
        started = time.perf_counter()
        callable_()
        samples.append((time.perf_counter() - started) * 1000)
    return statistics.median(samples)


async def _event_loop_delay(bundle: bytes) -> float:
    """Measure worst scheduling delay while a schedule parses in a worker."""
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    maximum_delay = 0.0

    async def sample_loop() -> None:
        nonlocal maximum_delay
        previous = loop.time()
        while not stop.is_set():
            await asyncio.sleep(0.001)
            current = loop.time()
            maximum_delay = max(maximum_delay, current - previous - 0.001)
            previous = current

    sampler = asyncio.create_task(sample_loop())
    try:
        await asyncio.to_thread(GtfsSchedule.from_zip, bundle, SELECTED_STOPS)
    finally:
        stop.set()
        await sampler
    return maximum_delay * 1000


async def _concurrent_parse_memory(bundles: tuple[bytes, ...]) -> tuple[int, int]:
    """Return retained and peak traced memory for concurrent schedule parses."""
    tracemalloc.start()
    try:
        schedules = await asyncio.gather(
            *(
                asyncio.to_thread(GtfsSchedule.from_zip, bundle, SELECTED_STOPS)
                for bundle in bundles
            )
        )
        retained_bytes, peak_bytes = tracemalloc.get_traced_memory()
        assert len(schedules) == len(bundles)
        return retained_bytes, peak_bytes
    finally:
        tracemalloc.stop()


def _profile_static() -> None:
    """Report parse, query, memory and loop measurements for synthetic archives."""
    for trip_count in (100, 500, 1000):
        bundle = scaling_schedule_bundle(
            trip_count, route_ids=("550",), repeated_origin=False
        )

        def parse() -> GtfsSchedule:
            return GtfsSchedule.from_zip(bundle, SELECTED_STOPS)

        parse_ms = _measure(parse)

        tracemalloc.start()
        schedule = parse()
        _, peak_bytes = tracemalloc.get_traced_memory()
        tracemalloc.stop()

        departures = schedule.journeys(SERVICE_NOW, {}, SCALE_JOURNEY)
        query_ms = _measure(lambda: schedule.journeys(SERVICE_NOW, {}, SCALE_JOURNEY))
        loop_delay_ms = asyncio.run(_event_loop_delay(bundle))
        print(
            json.dumps(
                {
                    "scenario": "static",
                    "trips_per_route": trip_count,
                    "routes": 1,
                    "journeys": len(SCALE_JOURNEY),
                    "repeated_origin_calls": False,
                    "grouped_destination_stands": True,
                    "parse_median_ms": round(parse_ms, 3),
                    "query_median_ms": round(query_ms, 3),
                    "peak_tracemalloc_bytes": peak_bytes,
                    "event_loop_max_delay_ms": round(loop_delay_ms, 3),
                    "returned_departures": sum(map(len, departures.values())),
                    "http_requests": 0,
                },
                sort_keys=True,
            )
        )

    _profile_loader_comparison()
    _profile_concurrent_parse_memory()
    _profile_repeated_stop_index_builds()
    _profile_schedule_retention()

    feature_bundle = scaling_schedule_bundle(100)
    feature_schedule = GtfsSchedule.from_zip(feature_bundle, SELECTED_STOPS)
    feature_departures = feature_schedule.journeys(SERVICE_NOW, {}, FOUR_JOURNEYS)
    print(
        json.dumps(
            {
                "scenario": "four-journey-features",
                "routes": 3,
                "journeys": len(FOUR_JOURNEYS),
                "repeated_origin_calls": True,
                "grouped_destination_stands": True,
                "query_median_ms": round(
                    _measure(
                        lambda: feature_schedule.journeys(
                            SERVICE_NOW, {}, FOUR_JOURNEYS
                        )
                    ),
                    3,
                ),
                "returned_departures": sum(map(len, feature_departures.values())),
                "http_requests": 0,
            },
            sort_keys=True,
        )
    )

    block_stops = {"PAR", "CEN", "TWN"}
    block_schedule = GtfsSchedule.from_zip(block_schedule_bundle(), block_stops)
    block_journey = {"block": Journey("block", "PAR", "TWN")}
    print(
        json.dumps(
            {
                "scenario": "block-continuation",
                "direct_journey": block_schedule.has_direct_journey("PAR", "TWN"),
                "query_median_ms": round(
                    _measure(
                        lambda: block_schedule.journeys(SERVICE_NOW, {}, block_journey)
                    ),
                    3,
                ),
                "http_requests": 0,
            },
            sort_keys=True,
        )
    )


def _profile_selected_stop_time_validation() -> None:
    """Measure an upper-bound case where every trip stop is selected."""
    for trip_count in (1000, 5000, 10000):
        bundle = scaling_schedule_bundle(
            trip_count, route_ids=("550",), repeated_origin=False
        )

        def parse() -> GtfsSchedule:
            return GtfsSchedule.from_zip(bundle, SELECTED_STOPS)

        schedule = parse()
        parse_ms = _measure(parse, repetitions=7)
        query_ms = _measure(
            lambda: schedule.journeys(SERVICE_NOW, {}, SCALE_JOURNEY),
            repetitions=5,
        )
        departures = schedule.journeys(SERVICE_NOW, {}, SCALE_JOURNEY)
        tracemalloc.start()
        measured_schedule = parse()
        retained_bytes, peak_bytes = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        print(
            json.dumps(
                {
                    "scenario": "upper-bound-selected-stop-time-validation",
                    "trips_per_route": trip_count,
                    "selected_stops": len(SELECTED_STOPS),
                    "stop_times_per_trip": 3,
                    "parse_median_ms": round(parse_ms, 3),
                    "query_median_ms": round(query_ms, 3),
                    "returned_departures": sum(map(len, departures.values())),
                    "retained_tracemalloc_bytes": retained_bytes,
                    "peak_tracemalloc_bytes": peak_bytes,
                    "schedule_sha256": _schedule_rows_signature(measured_schedule),
                    "matches_warm_schedule": measured_schedule == schedule,
                    "http_requests": 0,
                },
                sort_keys=True,
            )
        )


def _profile_representative_stop_time_validation() -> None:
    """Measure endpoint selection with four unselected intermediate stops."""
    for trip_count in (1000, 5000, 10000):
        bundle = _representative_route_bundle(trip_count)

        def parse() -> GtfsSchedule:
            return GtfsSchedule.from_zip(bundle, SELECTED_ENDPOINTS)

        schedule = parse()
        journey = {"route": Journey("route", "ORIGIN", "DESTINATION")}
        parse_ms = _measure(parse, repetitions=7)
        query_ms = _measure(
            lambda: schedule.journeys(SERVICE_NOW, {}, journey), repetitions=5
        )
        departures = schedule.journeys(SERVICE_NOW, {}, journey)
        tracemalloc.start()
        measured_schedule = parse()
        retained_bytes, peak_bytes = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        print(
            json.dumps(
                {
                    "scenario": "representative-stop-time-validation",
                    "trips_per_route": trip_count,
                    "selected_stops": len(SELECTED_ENDPOINTS),
                    "unselected_intermediate_stops": 4,
                    "stop_times_per_trip": 6,
                    "parse_median_ms": round(parse_ms, 3),
                    "query_median_ms": round(query_ms, 3),
                    "returned_departures": sum(map(len, departures.values())),
                    "retained_tracemalloc_bytes": retained_bytes,
                    "peak_tracemalloc_bytes": peak_bytes,
                    "schedule_sha256": _schedule_rows_signature(measured_schedule),
                    "matches_warm_schedule": measured_schedule == schedule,
                    "http_requests": 0,
                },
                sort_keys=True,
            )
        )


def _representative_route_bundle(trip_count: int) -> bytes:
    """Build a bus route with endpoint platforms and unselected intermediate stops."""
    stops = [
        _stop_row("ORIGIN", "Origin Station", location_type="1"),
        _stop_row(
            "ORIGIN_PLATFORM",
            "Origin Station, Platform 1",
            parent_station="ORIGIN",
        ),
        *(
            _stop_row(f"MID_{index}", f"Intermediate Stop {index + 1}")
            for index in range(4)
        ),
        _stop_row("DESTINATION", "Destination Station", location_type="1"),
        _stop_row(
            "DESTINATION_PLATFORM",
            "Destination Station, Stand A1",
            parent_station="DESTINATION",
        ),
    ]
    tables: dict[str, list[dict[str, str]]] = {
        "agency.txt": [
            {
                "agency_id": "TfNSW",
                "agency_name": "Transport for NSW",
                "agency_url": "https://transportnsw.info/",
                "agency_timezone": "Australia/Sydney",
            }
        ],
        "stops.txt": stops,
        "routes.txt": [
            {
                "route_id": "550",
                "route_short_name": "550",
                "route_long_name": "Origin Station to Destination Station",
                "route_type": "700",
                "route_color": "",
            }
        ],
        "trips.txt": [],
        "stop_times.txt": [],
        "calendar.txt": [
            {
                "service_id": "WEEK",
                "monday": "1",
                "tuesday": "1",
                "wednesday": "1",
                "thursday": "1",
                "friday": "1",
                "saturday": "1",
                "sunday": "1",
                "start_date": "20261201",
                "end_date": "20270131",
            }
        ],
    }
    for index in range(trip_count):
        trip_id = f"550_{index:05d}"
        start_minutes = 5 * 60 + index
        tables["trips.txt"].append(
            {
                "route_id": "550",
                "service_id": "WEEK",
                "trip_id": trip_id,
                "trip_headsign": "Destination Station",
            }
        )
        stop_events = [
            ("ORIGIN_PLATFORM", start_minutes),
            *(
                (f"MID_{stop_index}", start_minutes + 3 * (stop_index + 1))
                for stop_index in range(4)
            ),
            ("DESTINATION_PLATFORM", start_minutes + 20),
        ]
        for sequence, (stop_id, minutes) in enumerate(stop_events, start=1):
            timestamp = _gtfs_time(minutes)
            tables["stop_times.txt"].append(
                {
                    "trip_id": trip_id,
                    "arrival_time": timestamp,
                    "departure_time": timestamp,
                    "stop_id": stop_id,
                    "stop_sequence": str(sequence),
                }
            )
    return _tables_bundle(tables)


def _stop_row(
    stop_id: str,
    name: str,
    *,
    parent_station: str = "",
    location_type: str = "0",
) -> dict[str, str]:
    """Return one stop-table row for the representative profile fixture."""
    return {
        "stop_id": stop_id,
        "stop_name": name,
        "stop_code": "",
        "platform_code": "",
        "parent_station": parent_station,
        "location_type": location_type,
    }


def _gtfs_time(minutes: int) -> str:
    """Format minutes from the service-day start as a GTFS time string."""
    hour, minute = divmod(minutes, 60)
    return f"{hour:02d}:{minute:02d}:00"


def _tables_bundle(tables: dict[str, list[dict[str, str]]]) -> bytes:
    """Write deterministic CSV tables to a compressed synthetic GTFS archive."""
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for filename, rows in tables.items():
            table = io.StringIO(newline="")
            writer = csv.DictWriter(table, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)
            archive.writestr(f"feed/{filename}", table.getvalue())
    return output.getvalue()


def _profile_concurrent_parse_memory() -> None:
    """Measure three concurrent parses with a synthetic 10,000-trip feed each."""
    bundles = tuple(
        scaling_schedule_bundle(10_000, route_ids=(route_id,))
        for route_id in ("T1", "M1", "550")
    )
    retained_bytes, peak_bytes = asyncio.run(_concurrent_parse_memory(bundles))
    print(
        json.dumps(
            {
                "scenario": "concurrent-feed-parse-memory",
                "feeds": len(bundles),
                "trips_per_feed": 10_000,
                "retained_tracemalloc_bytes": retained_bytes,
                "peak_tracemalloc_bytes": peak_bytes,
                "http_requests": 0,
            },
            sort_keys=True,
        )
    )


def _profile_repeated_stop_index_builds() -> None:
    """Measure independent wizard flows rebuilding an index from one archive."""
    for stop_count in (1000, 10_000):
        bundle = _stop_index_bundle(stop_count)
        index = build_stop_search_index(bundle)
        build_ms = _measure(lambda: build_stop_search_index(bundle), repetitions=7)
        tracemalloc.start()
        measured_index = build_stop_search_index(bundle)
        retained_bytes, peak_bytes = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        print(
            json.dumps(
                {
                    "scenario": "repeated-stop-index-build",
                    "selectable_stops": len(index.stops),
                    "independent_flow_build_median_ms": round(build_ms, 3),
                    "retained_tracemalloc_bytes": retained_bytes,
                    "peak_tracemalloc_bytes": peak_bytes,
                    "index_size_matches": len(measured_index.stops) == len(index.stops),
                    "http_requests": 0,
                },
                sort_keys=True,
            )
        )


def _profile_schedule_retention() -> None:
    """Measure the schedule and config-search results on 10,003 stop rows."""
    if os.getenv("HA_TIMETABLE_RETENTION_PROFILE_CHILD") != "1":
        child_env = os.environ.copy()
        child_env["HA_TIMETABLE_RETENTION_PROFILE_CHILD"] = "1"
        subprocess.run(
            [sys.executable, "-m", "tests.profile_offline", "--schedule-retention"],
            check=True,
            env=child_env,
        )
        return

    base_bundle = scaling_schedule_bundle(
        100, route_ids=("550",), repeated_origin=False
    )
    bundle = _add_selectable_stops(base_bundle, 10_000)
    tracemalloc.start()
    schedule = GtfsSchedule.from_zip(bundle, SELECTED_STOPS)
    retained_bytes, peak_bytes = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    schedule_signature = _schedule_rows_signature(schedule)
    departures = schedule.journeys(SERVICE_NOW, {}, SCALE_JOURNEY)
    departure_signature = hashlib.sha256(repr(departures).encode()).hexdigest()
    index = build_stop_search_index(bundle)
    matches, groups = index.search_destinations("example 4999, stand 0", 10)
    config_signature = hashlib.sha256(
        repr(
            (
                tuple((stop.stop_id, stop.name) for stop in matches),
                tuple((group.stop_id, group.name, group.stop_ids) for group in groups),
            )
        ).encode()
    ).hexdigest()
    stop_options = getattr(schedule, "stop_options", None)
    if len(index.stops) != 10_003 or (
        stop_options is not None and len(stop_options) != 10_003
    ):
        raise AssertionError("The stop-retention profile must contain 10,003 stops")
    print(
        json.dumps(
            {
                "scenario": "schedule-retention-10k",
                "added_selectable_stops": 10_000,
                "config_searchable_stops": len(index.stops),
                "retained_stop_options": (
                    len(stop_options) if stop_options is not None else None
                ),
                "retained_tracemalloc_bytes": retained_bytes,
                "peak_tracemalloc_bytes": peak_bytes,
                "schedule_rows_sha256": schedule_signature,
                "departure_rows": sum(map(len, departures.values())),
                "departures_sha256": departure_signature,
                "config_search_matches": len(matches),
                "config_search_groups": len(groups),
                "config_search_sha256": config_signature,
                "http_requests": 0,
            },
            sort_keys=True,
        )
    )


def _schedule_rows_signature(schedule: GtfsSchedule) -> str:
    """Hash every retained schedule field except the removed UI-only options."""
    rows = (
        tuple(sorted(schedule.stops.items())),
        tuple(sorted(schedule.routes.items())),
        tuple(sorted(schedule.trips.items())),
        tuple(
            (key, tuple(values)) for key, values in sorted(schedule.stop_times.items())
        ),
        tuple(
            (key, tuple(values))
            for key, values in sorted(schedule.trip_stop_times.items())
        ),
        tuple(
            (key, tuple(values))
            for key, values in sorted(schedule.trips_by_block.items())
        ),
        tuple(
            (key, tuple(sorted(values.items())))
            for key, values in sorted(schedule.calendar.items())
        ),
        tuple(
            (key.isoformat(), tuple(sorted(values.items())))
            for key, values in sorted(schedule.calendar_dates.items())
        ),
        str(schedule.timezone),
        tuple(sorted(schedule.missing_stop_ids)),
    )
    return hashlib.sha256(repr(rows).encode()).hexdigest()


def _add_selectable_stops(bundle: bytes, stop_count: int) -> bytes:
    """Add unreferenced stand rows to a valid synthetic schedule archive."""
    output = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(bundle)) as source:
        with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as target:
            for member in source.infolist():
                content = source.read(member.filename)
                if member.filename.endswith("stops.txt"):
                    text = content.decode("utf-8")
                    reader = csv.DictReader(io.StringIO(text))
                    fieldnames = list(reader.fieldnames or ())
                    rows = list(reader)
                    rows.extend(
                        {
                            "stop_id": f"EXTRA_{index:05d}",
                            "stop_name": f"Example {index // 2}, Stand {index % 2}",
                            "stop_code": "",
                            "platform_code": "",
                            "parent_station": "",
                            "location_type": "0",
                        }
                        for index in range(stop_count)
                    )
                    table = io.StringIO(newline="")
                    writer = csv.DictWriter(table, fieldnames=fieldnames)
                    writer.writeheader()
                    writer.writerows(rows)
                    content = table.getvalue().encode("utf-8")
                target.writestr(member, content)
    return output.getvalue()


def _stop_index_bundle(stop_count: int) -> bytes:
    """Build an offline ZIP containing selectable stand rows."""
    table = io.StringIO(newline="")
    writer = csv.writer(table)
    writer.writerow(
        (
            "stop_id",
            "stop_name",
            "stop_code",
            "platform_code",
            "parent_station",
            "location_type",
        )
    )
    writer.writerows(
        (
            str(index),
            f"Example {index // 2}, Stand {index % 2}",
            "",
            "",
            "",
            "0",
        )
        for index in range(stop_count)
    )
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("feed/stops.txt", table.getvalue())
    return output.getvalue()


def main() -> int:
    """Run synthetic static profiles and the isolated HA lifecycle profile."""
    if sys.argv[1:] == ["--loader-comparison"]:
        _profile_loader_comparison()
        return 0
    if sys.argv[1:] == ["--schedule-retention"]:
        _profile_schedule_retention()
        return 0
    _profile_static()
    os.environ["HA_TIMETABLE_PROFILE"] = "1"
    import pytest

    return pytest.main(["-q", "-s", "tests/test_profile_runtime.py"])


def _profile_loader_comparison() -> None:
    """Run only deterministic parser comparisons for paired baseline runs."""
    _profile_selected_stop_time_validation()
    _profile_representative_stop_time_validation()


if __name__ == "__main__":
    raise SystemExit(main())
