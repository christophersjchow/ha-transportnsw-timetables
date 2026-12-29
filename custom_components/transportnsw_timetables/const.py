"""Constants and feed definitions for Transport NSW Timetables."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta


DOMAIN = "transportnsw_timetables"
SUBENTRY_TYPE_JOURNEY = "journey"
CONF_API_KEY = "api_key"
CONF_FEED_ID = "feed_id"
CONF_JOURNEY_NAME = "journey_name"
CONF_ORIGIN_STOP_ID = "origin_stop_id"
CONF_DESTINATION_STOP_ID = "destination_stop_id"
CONF_DESTINATION_STOP_IDS = "destination_stop_ids"
CONF_DESTINATION_NAME = "destination_name"
CONF_STOP_QUERY = "stop_query"

API_BASE_URL = "https://api.transport.nsw.gov.au"


@dataclass(frozen=True)
class FeedDefinition:
    """A matching static timetable and realtime feed set."""

    feed_id: str
    name: str
    schedule_path: str
    trip_updates_path: str
    vehicle_positions_path: str


FEEDS: dict[str, FeedDefinition] = {
    "sydneytrains": FeedDefinition(
        "sydneytrains",
        "Sydney Trains",
        "/v1/gtfs/schedule/sydneytrains",
        "/v2/gtfs/realtime/sydneytrains",
        "/v2/gtfs/vehiclepos/sydneytrains",
    ),
    "metro": FeedDefinition(
        "metro",
        "Sydney Metro",
        "/v2/gtfs/schedule/metro",
        "/v2/gtfs/realtime/metro",
        "/v2/gtfs/vehiclepos/metro",
    ),
    "buses": FeedDefinition(
        "buses",
        "Buses",
        "/v1/gtfs/schedule/buses",
        "/v1/gtfs/realtime/buses",
        "/v1/gtfs/vehiclepos/buses",
    ),
    "sydneyferries": FeedDefinition(
        "sydneyferries",
        "Sydney Ferries",
        "/v1/gtfs/schedule/ferries/sydneyferries",
        "/v1/gtfs/realtime/ferries/sydneyferries",
        "/v1/gtfs/vehiclepos/ferries/sydneyferries",
    ),
    "sydney_lightrail_innerwest": FeedDefinition(
        "sydney_lightrail_innerwest",
        "Sydney Light Rail — Inner West",
        "/v1/gtfs/schedule/lightrail/innerwest",
        "/v2/gtfs/realtime/lightrail/innerwest",
        "/v2/gtfs/vehiclepos/lightrail/innerwest",
    ),
    "sydney_lightrail_cbdandsoutheast": FeedDefinition(
        "sydney_lightrail_cbdandsoutheast",
        "Sydney Light Rail — CBD & South East",
        "/v1/gtfs/schedule/lightrail/cbdandsoutheast",
        "/v1/gtfs/realtime/lightrail/cbdandsoutheast",
        "/v1/gtfs/vehiclepos/lightrail/cbdandsoutheast",
    ),
    "parramatta_lightrail": FeedDefinition(
        "parramatta_lightrail",
        "Parramatta Light Rail",
        "/v1/gtfs/schedule/lightrail/parramatta",
        "/v1/gtfs/realtime/lightrail/parramatta",
        "/v1/gtfs/vehiclepos/lightrail/parramatta",
    ),
}

DEFAULT_SCAN_INTERVAL = timedelta(minutes=1)
DEPARTURE_BOARD_REFRESH_INTERVAL = timedelta(minutes=5)
DEPARTURE_BOARD_RETRY_INTERVAL = timedelta(minutes=15)
VEHICLE_POSITIONS_RETRY_INTERVAL = timedelta(minutes=5)
SCHEDULE_REFRESH_INTERVAL = timedelta(hours=24)
SCHEDULE_RETRY_INTERVAL = timedelta(hours=1)
MAX_DEPARTURES = 30
MAX_STOP_SEARCH_RESULTS = 100

ATTRIBUTION = "Transport for NSW"
DEPARTURES_VERSION = 2
