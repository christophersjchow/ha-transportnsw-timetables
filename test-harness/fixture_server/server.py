"""Serve synthetic, feed-paired TfNSW API responses for the HA harness."""

from __future__ import annotations

import csv
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
from urllib.parse import parse_qs, urlsplit
import zipfile


FEEDS = {
    "sydneytrains": {
        "schedule": "/v1/gtfs/schedule/sydneytrains",
        "trip_updates": "/v2/gtfs/realtime/sydneytrains",
        "vehicle_positions": "/v2/gtfs/vehiclepos/sydneytrains",
        "routes": [
            {
                "id": "T1",
                "type": "2",
                "color": "F6891F",
                "headsign": "Central",
                "stops": ["EPP1", "CHT1", "CEN1"],
                "shape": "train_t1",
            },
            {
                "id": "T9",
                "type": "2",
                "color": "D71920",
                "headsign": "Central",
                "stops": ["EPP2", "STR1", "CEN2"],
                "shape": "train_t9",
            },
        ],
        "stops": [
            ("EPP", "Epping Station", "EPP", "", "", "1", -33.772, 151.081),
            (
                "EPP1",
                "Epping Station Platform 1",
                "",
                "1",
                "EPP",
                "0",
                -33.772,
                151.081,
            ),
            (
                "EPP2",
                "Epping Station Platform 2",
                "",
                "2",
                "EPP",
                "0",
                -33.772,
                151.081,
            ),
            ("CHT", "Chatswood Station", "CHT", "", "", "1", -33.798, 151.180),
            (
                "CHT1",
                "Chatswood Station Platform 1",
                "",
                "1",
                "CHT",
                "0",
                -33.798,
                151.180,
            ),
            ("STR", "Strathfield Station", "STR", "", "", "1", -33.871, 151.094),
            (
                "STR1",
                "Strathfield Station Platform 1",
                "",
                "1",
                "STR",
                "0",
                -33.871,
                151.094,
            ),
            ("CEN", "Central Station", "CEN", "", "", "1", -33.883, 151.207),
            (
                "CEN1",
                "Central Station Platform 1",
                "",
                "1",
                "CEN",
                "0",
                -33.883,
                151.207,
            ),
            (
                "CEN2",
                "Central Station Platform 2",
                "",
                "2",
                "CEN",
                "0",
                -33.883,
                151.207,
            ),
        ],
        "shapes": {
            "train_t1": [
                (-33.772, 151.081),
                (-33.798, 151.180),
                (-33.841, 151.193),
                (-33.883, 151.207),
            ],
            "train_t9": [
                (-33.772, 151.081),
                (-33.817, 151.102),
                (-33.871, 151.094),
                (-33.883, 151.207),
            ],
        },
    },
    "metro": {
        "schedule": "/v2/gtfs/schedule/metro",
        "trip_updates": "/v2/gtfs/realtime/metro",
        "vehicle_positions": "/v2/gtfs/vehiclepos/metro",
        "routes": [
            {
                "id": "M1",
                "type": "401",
                "color": "1189CA",
                "headsign": "Chatswood",
                "stops": ["TAL1", "MQU1", "CHAT1"],
                "shape": "metro_m1",
            }
        ],
        "stops": [
            ("TAL", "Tallawong Station", "TAL", "", "", "1", -33.693, 150.925),
            (
                "TAL1",
                "Tallawong Station Platform 1",
                "",
                "1",
                "TAL",
                "0",
                -33.693,
                150.925,
            ),
            (
                "MQU",
                "Macquarie University Station",
                "MQU",
                "",
                "",
                "1",
                -33.773,
                151.117,
            ),
            (
                "MQU1",
                "Macquarie University Station Platform 1",
                "",
                "1",
                "MQU",
                "0",
                -33.773,
                151.117,
            ),
            ("CHAT", "Chatswood Station", "CHAT", "", "", "1", -33.798, 151.180),
            (
                "CHAT1",
                "Chatswood Station Platform 1",
                "",
                "1",
                "CHAT",
                "0",
                -33.798,
                151.180,
            ),
        ],
        "shapes": {
            "metro_m1": [
                (-33.693, 150.925),
                (-33.744, 151.064),
                (-33.773, 151.117),
                (-33.798, 151.180),
            ]
        },
    },
    "buses": {
        "schedule": "/v1/gtfs/schedule/buses",
        "trip_updates": "/v1/gtfs/realtime/buses",
        "vehicle_positions": "/v1/gtfs/vehiclepos/buses",
        "routes": [
            {
                "id": "550",
                "type": "700",
                "color": "00B5EF",
                "headsign": "Parramatta Station",
                "stops": ["211847", "BUS550", "PAR-A"],
                "shape": "bus_550",
            },
            {
                "id": "625",
                "type": "700",
                "color": "00B5EF",
                "headsign": "Parramatta Station",
                "stops": ["211847", "BUS625", "PAR-B"],
                "shape": "",
            },
        ],
        "stops": [
            (
                "211847",
                "Pennant Hills Rd Opp Cumberland High School",
                "211847",
                "",
                "",
                "0",
                -33.773,
                151.073,
            ),
            ("BUS550", "Pennant Hills Rd, Stand A", "", "A", "", "0", -33.789, 151.053),
            ("BUS625", "Pennant Hills Rd, Stand B", "", "B", "", "0", -33.789, 151.053),
            ("PAR", "Parramatta Station", "PAR", "", "", "1", -33.817, 151.004),
            (
                "PAR-A",
                "Parramatta Station, Stand A",
                "",
                "A",
                "PAR",
                "0",
                -33.817,
                151.004,
            ),
            (
                "PAR-B",
                "Parramatta Station, Stand B",
                "",
                "B",
                "PAR",
                "0",
                -33.817,
                151.004,
            ),
        ],
        "shapes": {
            "bus_550": [
                (-33.773, 151.073),
                (-33.780, 151.063),
                (-33.789, 151.053),
                (-33.802, 151.028),
                (-33.817, 151.004),
            ]
        },
    },
    "sydneyferries": {
        "schedule": "/v1/gtfs/schedule/ferries/sydneyferries",
        "trip_updates": "/v1/gtfs/realtime/ferries/sydneyferries",
        "vehicle_positions": "/v1/gtfs/vehiclepos/ferries/sydneyferries",
        "routes": [
            {
                "id": "F1",
                "type": "4",
                "color": "0099CC",
                "headsign": "Manly",
                "stops": ["CQ3", "TAR", "MAN"],
                "shape": "",
            }
        ],
        "stops": [
            ("CQ3", "Circular Quay Wharf 3", "CQ3", "3", "", "0", -33.861, 151.211),
            ("TAR", "Taronga Zoo Wharf", "TAR", "", "", "0", -33.843, 151.242),
            ("MAN", "Manly Wharf", "MAN", "", "", "1", -33.797, 151.285),
        ],
        "shapes": {},
    },
    "sydney_lightrail_innerwest": {
        "schedule": "/v1/gtfs/schedule/lightrail/innerwest",
        "trip_updates": "/v2/gtfs/realtime/lightrail/innerwest",
        "vehicle_positions": "/v2/gtfs/vehiclepos/lightrail/innerwest",
        "routes": [
            {
                "id": "L1",
                "type": "900",
                "color": "009B77",
                "headsign": "Central Chalmers Street",
                "stops": ["LILY", "FISH", "CENL"],
                "shape": "light_rail_l1",
            }
        ],
        "stops": [
            ("LILY", "Lilyfield Light Rail", "LILY", "", "", "0", -33.875, 151.165),
            ("FISH", "Fish Market Light Rail", "FISH", "", "", "0", -33.883, 151.194),
            ("CENL", "Central Chalmers Street", "CENL", "", "", "0", -33.883, 151.207),
        ],
        "shapes": {
            "light_rail_l1": [
                (-33.875, 151.165),
                (-33.880, 151.181),
                (-33.883, 151.194),
                (-33.883, 151.207),
            ]
        },
    },
    "sydney_lightrail_cbdandsoutheast": {
        "schedule": "/v1/gtfs/schedule/lightrail/cbdandsoutheast",
        "trip_updates": "/v1/gtfs/realtime/lightrail/cbdandsoutheast",
        "vehicle_positions": "/v1/gtfs/vehiclepos/lightrail/cbdandsoutheast",
        "routes": [
            {
                "id": "L2",
                "type": "900",
                "color": "009B77",
                "headsign": "Randwick",
                "stops": ["CENL", "MOOR", "RAND"],
                "shape": "light_rail_l2",
            }
        ],
        "stops": [
            ("CENL", "Central Chalmers Street", "CENL", "", "", "0", -33.883, 151.207),
            ("MOOR", "Moore Park Light Rail", "MOOR", "", "", "0", -33.891, 151.221),
            ("RAND", "Randwick Light Rail", "RAND", "", "", "0", -33.911, 151.241),
        ],
        "shapes": {
            "light_rail_l2": [
                (-33.883, 151.207),
                (-33.891, 151.221),
                (-33.901, 151.232),
                (-33.911, 151.241),
            ]
        },
    },
    "parramatta_lightrail": {
        "schedule": "/v1/gtfs/schedule/lightrail/parramatta",
        "trip_updates": "/v1/gtfs/realtime/lightrail/parramatta",
        "vehicle_positions": "/v1/gtfs/vehiclepos/lightrail/parramatta",
        "routes": [
            {
                "id": "PL1",
                "type": "900",
                "color": "9B4393",
                "headsign": "Carlingford",
                "stops": ["WEST", "PARRA", "CARL"],
                "shape": "light_rail_pl1",
            }
        ],
        "stops": [
            ("WEST", "Westmead Light Rail", "WEST", "", "", "0", -33.806, 150.989),
            (
                "PARRA",
                "Parramatta Square Light Rail",
                "PARRA",
                "",
                "",
                "0",
                -33.812,
                151.003,
            ),
            ("CARL", "Carlingford Light Rail", "CARL", "", "", "0", -33.782, 151.046),
        ],
        "shapes": {
            "light_rail_pl1": [
                (-33.806, 150.989),
                (-33.812, 151.003),
                (-33.801, 151.027),
                (-33.782, 151.046),
            ]
        },
    },
}

SCHEDULES = {spec["schedule"]: spec for spec in FEEDS.values()}
TRIP_UPDATES = {spec["trip_updates"] for spec in FEEDS.values()}
VEHICLE_POSITIONS = {spec["vehicle_positions"] for spec in FEEDS.values()}
EMPTY_REALTIME_FEED = b"\x0a\x05\x0a\x03" + b"2.0"


def _schedule_bundle(spec: dict[str, object]) -> bytes:
    """Create one valid feed-matched GTFS bundle with synthetic journeys."""
    routes = spec["routes"]
    stops = spec["stops"]
    shapes = spec["shapes"]
    assert isinstance(routes, list)
    assert isinstance(stops, list)
    assert isinstance(shapes, dict)

    tables: dict[str, list[dict[str, str]]] = {
        "agency.txt": [
            {
                "agency_id": "HARNESS",
                "agency_name": "Synthetic Transport NSW Harness",
                "agency_url": "http://fixture-server:8080/",
                "agency_timezone": "Australia/Sydney",
            }
        ],
        "stops.txt": [
            {
                "stop_id": stop_id,
                "stop_name": name,
                "stop_code": code,
                "platform_code": platform,
                "parent_station": parent,
                "location_type": location_type,
                "stop_lat": str(latitude),
                "stop_lon": str(longitude),
            }
            for (
                stop_id,
                name,
                code,
                platform,
                parent,
                location_type,
                latitude,
                longitude,
            ) in stops
        ],
        "routes.txt": [
            {
                "route_id": route["id"],
                "route_short_name": route["id"],
                "route_long_name": route["id"],
                "route_type": route["type"],
                "route_color": route["color"],
            }
            for route in routes
        ],
        "trips.txt": [],
        "stop_times.txt": [],
        "calendar.txt": [
            {
                "service_id": "DAILY",
                "monday": "1",
                "tuesday": "1",
                "wednesday": "1",
                "thursday": "1",
                "friday": "1",
                "saturday": "1",
                "sunday": "1",
                "start_date": "20200101",
                "end_date": "20391231",
            }
        ],
    }
    if shapes:
        tables["shapes.txt"] = [
            {
                "shape_id": shape_id,
                "shape_pt_lat": str(latitude),
                "shape_pt_lon": str(longitude),
                "shape_pt_sequence": str(index),
            }
            for shape_id, points in shapes.items()
            for index, (latitude, longitude) in enumerate(points, start=1)
        ]

    for route in routes:
        shape_id = route["shape"]
        for departure_minutes in range(5 * 60, 23 * 60 + 1, 30):
            trip_id = f"{route['id']}_{departure_minutes:04d}"
            tables["trips.txt"].append(
                {
                    "route_id": route["id"],
                    "service_id": "DAILY",
                    "trip_id": trip_id,
                    "trip_headsign": route["headsign"],
                    "shape_id": shape_id,
                }
            )
            for index, stop_id in enumerate(route["stops"], start=1):
                trip_minutes = departure_minutes + (index - 1) * 8
                hours, minutes = divmod(trip_minutes, 60)
                gtfs_time = f"{hours:02d}:{minutes:02d}:00"
                tables["stop_times.txt"].append(
                    {
                        "trip_id": trip_id,
                        "arrival_time": gtfs_time,
                        "departure_time": gtfs_time,
                        "stop_id": stop_id,
                        "stop_sequence": str(index),
                    }
                )

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for filename, rows in tables.items():
            output = io.StringIO(newline="")
            writer = csv.DictWriter(output, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)
            archive.writestr(f"synthetic/{filename}", output.getvalue())
    return buffer.getvalue()


class FixtureHandler(BaseHTTPRequestHandler):
    """Handle only known local synthetic API paths."""

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        request = urlsplit(self.path)
        if request.path == "/health":
            self._send(200, b"ok", "text/plain")
            return
        if request.path in SCHEDULES:
            self._send(
                200,
                _schedule_bundle(SCHEDULES[request.path]),
                "application/zip",
            )
            return
        if request.path in TRIP_UPDATES or request.path in VEHICLE_POSITIONS:
            self._send(200, EMPTY_REALTIME_FEED, "application/octet-stream")
            return
        if request.path == "/v1/tp/stop_finder":
            query = parse_qs(request.query).get("name_sf", ["Harness stop"])[0]
            response = {
                "locations": [
                    {
                        "type": "stop",
                        "id": "HARNESS_STOP",
                        "name": query,
                        "disassembledName": query,
                        "isBest": True,
                    }
                ]
            }
            self._send(200, json.dumps(response).encode(), "application/json")
            return
        if request.path == "/v1/tp/departure_mon":
            self._send(200, b'{"stopEvents": []}', "application/json")
            return
        self._send(404, b"unknown synthetic endpoint", "text/plain")

    def log_message(self, _format: str, *_args: object) -> None:
        """Avoid noisy request logging in the harness container."""

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", 8080), FixtureHandler).serve_forever()
