"""Run local timetable measurements, then the Home Assistant startup profile."""

from __future__ import annotations

import asyncio
import json
import os
import statistics
import time
import tracemalloc
from datetime import datetime
from zoneinfo import ZoneInfo

from custom_components.transportnsw_timetables.gtfs import GtfsSchedule, Journey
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


def main() -> int:
    """Run synthetic static profiles and the isolated HA lifecycle profile."""
    _profile_static()
    os.environ["HA_TIMETABLE_PROFILE"] = "1"
    import pytest

    return pytest.main(["-q", "-s", "tests/test_profile_runtime.py"])


if __name__ == "__main__":
    raise SystemExit(main())
