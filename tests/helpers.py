"""Reusable GTFS fixtures for integration tests."""

from __future__ import annotations

import csv
import io
import zipfile
from datetime import datetime
from zoneinfo import ZoneInfo

from custom_components.transportnsw_timetables.tfnsw_realtime import FeedMessage


def schedule_bundle() -> bytes:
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
    for index, (route, time_value, arrival_value) in enumerate(
        (
            ("T9", "09:10:00", "10:00:00"),
            ("M1", "09:20:00", "10:10:00"),
            ("550", "09:30:00", "10:20:00"),
            ("F1", "09:40:00", "10:30:00"),
            ("L4", "09:50:00", "10:40:00"),
        ),
        1,
    ):
        tables["stop_times.txt"].extend(
            [
                {
                    "trip_id": f"TRIP_{route}",
                    "arrival_time": time_value,
                    "departure_time": time_value,
                    "stop_id": "EPP1",
                    "stop_sequence": str(index * 2 - 1),
                },
                {
                    "trip_id": f"TRIP_{route}",
                    "arrival_time": arrival_value,
                    "departure_time": arrival_value,
                    "stop_id": "PAR",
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


def empty_realtime_feed() -> bytes:
    """Return a valid empty GTFS Realtime feed."""
    feed = FeedMessage()
    feed.header.gtfs_realtime_version = "2.0"
    return feed.SerializeToString()


def now_sydney() -> datetime:
    """Return a fixed timestamp used by GTFS parser tests."""
    return datetime(2026, 12, 28, 9, 0, tzinfo=ZoneInfo("Australia/Sydney"))
