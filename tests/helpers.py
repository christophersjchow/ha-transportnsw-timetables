"""Reusable GTFS fixtures for integration tests."""

from __future__ import annotations

import csv
import io
import zipfile
from datetime import datetime
from zoneinfo import ZoneInfo

from custom_components.transportnsw_timetables.tfnsw_realtime import FeedMessage


def schedule_bundle(
    *,
    include_route_625: bool = False,
    separate_bus_stands: bool = False,
    separate_bus_origin: bool = False,
) -> bytes:
    """Build a small schedule with station/platform and multiple transport modes."""
    tables = {
        "agency.txt": [
            {
                "agency_id": "TfNSW",
                "agency_name": "Transport for NSW",
                "agency_url": "https://transportnsw.info/",
                "agency_timezone": "Australia/Sydney",
            }
        ],
        "stops.txt": [
            {
                "stop_id": "EPP",
                "stop_name": "Epping Station",
                "stop_code": "EPP",
                "platform_code": "",
                "parent_station": "",
                "location_type": "1",
            },
            {
                "stop_id": "EPP1",
                "stop_name": "Epping Station Platform 1",
                "stop_code": "",
                "platform_code": "1",
                "parent_station": "EPP",
                "location_type": "0",
            },
            {
                "stop_id": "HBR",
                "stop_name": "Hornsby Station",
                "stop_code": "HBR",
                "platform_code": "",
                "parent_station": "",
                "location_type": "1",
            },
            {
                "stop_id": "PAR",
                "stop_name": "Parramatta Station",
                "stop_code": "PAR",
                "platform_code": "",
                "parent_station": "",
                "location_type": "1",
            },
        ],
        "routes.txt": [
            {
                "route_id": "T9",
                "route_short_name": "T9",
                "route_long_name": "Northern Line",
                "route_type": "2",
                "route_color": "F6891F",
            },
            {
                "route_id": "M1",
                "route_short_name": "M1",
                "route_long_name": "Metro North West & Bankstown Line",
                "route_type": "401",
                "route_color": "1189CA",
            },
            {
                "route_id": "550",
                "route_short_name": "550",
                "route_long_name": "Parramatta to Macquarie Park",
                "route_type": "700",
                "route_color": "00B5EF",
            },
            {
                "route_id": "F1",
                "route_short_name": "F1",
                "route_long_name": "Manly",
                "route_type": "4",
                "route_color": "0099CC",
            },
            {
                "route_id": "L4",
                "route_short_name": "L4",
                "route_long_name": "Westmead and Carlingford Line",
                "route_type": "900",
                "route_color": "F0A000",
            },
        ],
        "trips.txt": [
            {
                "route_id": route,
                "service_id": "WEEK",
                "trip_id": f"TRIP_{route}",
                "trip_headsign": destination,
            }
            for route, destination in (
                ("T9", "Central"),
                ("M1", "Chatswood"),
                ("550", "Macquarie Park"),
                ("F1", "Manly"),
                ("L4", "Carlingford"),
            )
        ],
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
    if separate_bus_stands:
        tables["stops.txt"].extend(
            [
                {
                    "stop_id": "PAR_A1",
                    "stop_name": "Parramatta Station, Stand A1",
                    "stop_code": "",
                    "platform_code": "",
                    "parent_station": "",
                    "location_type": "0",
                },
                {
                    "stop_id": "PAR_A2",
                    "stop_name": "Parramatta Station, Stand A2",
                    "stop_code": "",
                    "platform_code": "",
                    "parent_station": "",
                    "location_type": "0",
                },
            ]
        )
    if separate_bus_origin:
        tables["stops.txt"].append(
            {
                "stop_id": "211847",
                "stop_name": "Pennant Hills Rd opp Cumberland High School",
                "stop_code": "",
                "platform_code": "",
                "parent_station": "",
                "location_type": "0",
            }
        )
    if include_route_625:
        tables["routes.txt"].append(
            {
                "route_id": "625",
                "route_short_name": "625",
                "route_long_name": "Parramatta to Pennant Hills",
                "route_type": "700",
                "route_color": "00B5EF",
            }
        )
        tables["trips.txt"].append(
            {
                "route_id": "625",
                "service_id": "WEEK",
                "trip_id": "TRIP_625",
                "trip_headsign": "Parramatta Station",
            }
        )

    route_times = [
        ("T9", "09:10:00", "10:00:00"),
        ("M1", "09:20:00", "10:10:00"),
        ("550", "09:30:00", "10:20:00"),
        ("F1", "09:40:00", "10:30:00"),
        ("L4", "09:50:00", "10:40:00"),
    ]
    if include_route_625:
        route_times.append(("625", "09:35:00", "10:25:00"))
    for index, (route, time_value, arrival_value) in enumerate(route_times, 1):
        if route == "T9":
            tables["stop_times.txt"].append(
                {
                    "trip_id": f"TRIP_{route}",
                    "arrival_time": "08:50:00",
                    "departure_time": "08:50:00",
                    "stop_id": "HBR",
                    "stop_sequence": "0",
                }
            )
        tables["stop_times.txt"].extend(
            [
                {
                    "trip_id": f"TRIP_{route}",
                    "arrival_time": time_value,
                    "departure_time": time_value,
                    "stop_id": (
                        "211847"
                        if separate_bus_origin and route in {"550", "625"}
                        else "EPP1"
                    ),
                    "stop_sequence": str(index * 2 - 1),
                },
                {
                    "trip_id": f"TRIP_{route}",
                    "arrival_time": arrival_value,
                    "departure_time": arrival_value,
                    "stop_id": (
                        "PAR_A1"
                        if separate_bus_stands and route == "550"
                        else "PAR_A2"
                        if separate_bus_stands and route == "625"
                        else "PAR"
                    ),
                    "stop_sequence": str(index * 2),
                },
            ]
        )
    bundle = io.BytesIO()
    with zipfile.ZipFile(bundle, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for filename, rows in tables.items():
            output = io.StringIO(newline="")
            writer = csv.DictWriter(output, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)
            archive.writestr(f"feed/{filename}", output.getvalue())
    return bundle.getvalue()


def block_schedule_bundle(continuation_service_id: str = "WEEK") -> bytes:
    """Build two GTFS trips that continue through the same vehicle block."""
    tables = {
        "agency.txt": [
            {
                "agency_id": "TfNSW",
                "agency_name": "Transport for NSW",
                "agency_url": "https://transportnsw.info/",
                "agency_timezone": "Australia/Sydney",
            }
        ],
        "stops.txt": [
            {
                "stop_id": station,
                "stop_name": name,
                "stop_code": "",
                "platform_code": "",
                "parent_station": "",
                "location_type": "1",
            }
            for station, name in (
                ("PAR", "Parramatta Station"),
                ("CEN", "Central Station"),
                ("TWN", "Town Hall Station"),
            )
        ]
        + [
            {
                "stop_id": platform,
                "stop_name": f"{name}, Platform {number}",
                "stop_code": "",
                "platform_code": number,
                "parent_station": station,
                "location_type": "0",
            }
            for station, name, platform, number in (
                ("PAR", "Parramatta Station", "PAR1", "1"),
                ("CEN", "Central Station", "CEN18", "18"),
                ("TWN", "Town Hall Station", "TWN2", "2"),
            )
        ],
        "routes.txt": [
            {
                "route_id": "T1",
                "route_short_name": "T1",
                "route_long_name": "North Shore & Western Line",
                "route_type": "2",
                "route_color": "F6891F",
            },
            {
                "route_id": "T2",
                "route_short_name": "T2",
                "route_long_name": "Inner West & Leppington Line",
                "route_type": "2",
                "route_color": "00A94F",
            },
        ],
        "trips.txt": [
            {
                "route_id": "T1",
                "service_id": "WEEK",
                "trip_id": "TRIP_TO_CENTRAL",
                "trip_headsign": "Central",
                "block_id": "BLOCK_1",
            },
            {
                "route_id": "T2",
                "service_id": continuation_service_id,
                "trip_id": "TRIP_FROM_CENTRAL",
                "trip_headsign": "Town Hall",
                "block_id": "BLOCK_1",
            },
        ],
        "stop_times.txt": [
            {
                "trip_id": "TRIP_TO_CENTRAL",
                "arrival_time": "09:10:00",
                "departure_time": "09:10:00",
                "stop_id": "PAR1",
                "stop_sequence": "1",
            },
            {
                "trip_id": "TRIP_TO_CENTRAL",
                "arrival_time": "09:38:00",
                "departure_time": "09:38:00",
                "stop_id": "CEN18",
                "stop_sequence": "2",
            },
            {
                "trip_id": "TRIP_FROM_CENTRAL",
                "arrival_time": "09:38:00",
                "departure_time": "09:39:00",
                "stop_id": "CEN18",
                "stop_sequence": "1",
            },
            {
                "trip_id": "TRIP_FROM_CENTRAL",
                "arrival_time": "09:45:00",
                "departure_time": "09:45:00",
                "stop_id": "TWN2",
                "stop_sequence": "2",
            },
        ],
        "calendar.txt": [
            {
                "service_id": service_id,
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
            for service_id in {"WEEK", continuation_service_id}
        ],
    }
    bundle = io.BytesIO()
    with zipfile.ZipFile(bundle, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for filename, rows in tables.items():
            output = io.StringIO(newline="")
            writer = csv.DictWriter(output, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)
            archive.writestr(f"feed/{filename}", output.getvalue())
    return bundle.getvalue()


def empty_realtime_feed() -> bytes:
    """Return a valid empty GTFS Realtime feed."""
    feed = FeedMessage()
    feed.header.gtfs_realtime_version = "2.0"
    return feed.SerializeToString()


def vehicle_positions_feed(
    trip_id: str = "TRIP_T9",
    start_date: str = "20261228",
    occupancy: int = 2,
) -> bytes:
    """Build a minimal GTFS Realtime vehicle-position fixture."""
    feed = FeedMessage()
    feed.header.gtfs_realtime_version = "2.0"
    vehicle = feed.entity.add(id="vehicle").vehicle
    vehicle.trip.trip_id = trip_id
    vehicle.trip.start_date = start_date
    vehicle.occupancy_status = occupancy
    return feed.SerializeToString()


def now_sydney() -> datetime:
    """Return a fixed timestamp used by GTFS parser tests."""
    return datetime(2026, 12, 28, 9, 0, tzinfo=ZoneInfo("Australia/Sydney"))
