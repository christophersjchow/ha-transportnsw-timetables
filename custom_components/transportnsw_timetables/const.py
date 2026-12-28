"""Constants for the Transport NSW Timetables integration."""

from datetime import timedelta

DOMAIN = "transportnsw_timetables"

CONF_API_KEY = "api_key"
CONF_STOP_IDS = "stop_ids"

SCHEDULE_URL = "https://api.transport.nsw.gov.au/v1/gtfs/schedule/sydneytrains"
TRIP_UPDATES_URL = "https://api.transport.nsw.gov.au/v2/gtfs/realtime/sydneytrains"

DEFAULT_SCAN_INTERVAL = timedelta(seconds=30)
SCHEDULE_REFRESH_INTERVAL = timedelta(hours=24)
SCHEDULE_RETRY_INTERVAL = timedelta(hours=1)
MAX_DEPARTURES = 30

ATTRIBUTION = "Data provided by Transport for NSW Open Data"
DEPARTURES_VERSION = 1
