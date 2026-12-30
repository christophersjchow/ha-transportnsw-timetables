"""Run local timetable measurements, then the Home Assistant startup profile."""

from __future__ import annotations

import asyncio
import csv
import hashlib
import io
import json
import os
import statistics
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

    _profile_selected_stop_time_validation()
    _profile_concurrent_parse_memory()
    _profile_repeated_stop_index_builds()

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
    """Measure parsing selected rows at scales useful for loader comparisons."""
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
                    "scenario": "selected-stop-time-validation",
                    "trips_per_route": trip_count,
                    "selected_stops": len(SELECTED_STOPS),
                    "parse_median_ms": round(parse_ms, 3),
                    "query_median_ms": round(query_ms, 3),
                    "returned_departures": sum(map(len, departures.values())),
                    "retained_tracemalloc_bytes": retained_bytes,
                    "peak_tracemalloc_bytes": peak_bytes,
                    "schedule_sha256": hashlib.sha256(
                        repr(measured_schedule).encode()
                    ).hexdigest(),
                    "matches_warm_schedule": measured_schedule == schedule,
                    "http_requests": 0,
                },
                sort_keys=True,
            )
        )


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
    _profile_static()
    os.environ["HA_TIMETABLE_PROFILE"] = "1"
    import pytest

    return pytest.main(["-q", "-s", "tests/test_profile_runtime.py"])


if __name__ == "__main__":
    raise SystemExit(main())
