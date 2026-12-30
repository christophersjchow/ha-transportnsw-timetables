# Home Assistant harness

This Compose project runs a separate Home Assistant instance and a small local synthetic TfNSW API fixture server. The Home Assistant container points `TFNSW_API_BASE_URL` at that fixture server, so adding Transport NSW Timetables here uses only generated GTFS and empty GTFS Realtime responses. Enter any placeholder API key, such as `harness-only`; the server accepts it and does not contact Transport for NSW.

The fixture server exposes the schedule and realtime paths for all seven feeds. Its synthetic schedules include two same-colour bus routes to different Parramatta stands, all-stops and limited-stop Sydney Train patterns, a metro alignment, schematic ferry stops, and separate Inner West, CBD & South East, and Parramatta light rail routes. The default map cards turn the basemap off, so the dashboard does not request external map tiles. Existing template sensors remain on the Board fixtures view for Departures card layout checks; they are not integration entities and cannot answer the route-map WebSocket command.

## Start

From this directory:

```sh
docker compose up -d
```

Open <http://localhost:8124> and complete the local Home Assistant onboarding. The integration source is mounted read-only at `/config/custom_components/transportnsw_timetables`; restart the container after source edits. Open the **Transport test** dashboard. Its **Board fixtures** view shows the existing template sensor examples.

The Board fixtures view uses the separate [Departures card](https://github.com/jesmak/departures-card). Install that card from Marketplace/HACS and add `/hacsfiles/departures-card/departures-card.js` as a dashboard resource if it was not registered automatically. The Journey Map card is bundled with this integration and loads automatically after its first configured entry starts.

## Configure synthetic journeys

Add **Transport NSW Timetables** from **Settings → Devices & services → Add integration**. Use any placeholder key; the local fixture server handles the request. Add these journey names, feeds, origins, and destinations:

| Journey name | Feed | Origin | Destination |
| --- | --- | --- | --- |
| Map Bus Parramatta | Buses | Pennant Hills Rd Opp Cumberland High School | Parramatta Station |
| Map Train Central | Sydney Trains | Epping Station | Central Station |
| Map Metro Chatswood | Sydney Metro | Tallawong Station | Chatswood Station |
| Map Ferry Manly | Sydney Ferries | Circular Quay Wharf 3 | Manly Wharf |
| Map Inner West Central | Sydney Light Rail — Inner West | Lilyfield Light Rail | Central Chalmers Street |
| Map CBD Light Rail Randwick | Sydney Light Rail — CBD & South East | Central Chalmers Street | Randwick Light Rail |
| Map Parramatta Light Rail Carlingford | Parramatta Light Rail | Westmead Light Rail | Carlingford Light Rail |

The card examples use entity IDs based on those journey names. If Home Assistant generates a different ID, replace it in `config/dashboards.yaml`. The integration automatically loads the map card while at least one integration entry is active. The **Journey maps** view has a mixed-mode map and a separate example for each feed.

The map data comes from the scheduled synthetic GTFS shapes and stop coordinates. The ferry and one bus service have no shape and use dashed stop-to-stop paths. The route IDs, stops, departures, and coordinates are fictional. Timetables repeat through the day and contain no live delay or vehicle-position data.

## Offline integration checks

Repository tests exercise Home Assistant setup, config flow, route matching, sensor publication, catalog responses, and permission checks with synthetic schedule and realtime payloads. They do not call Transport for NSW and need no API key. From the repository root:

```sh
python -m pytest -q tests/test_route_map_ws.py tests/test_lovelace.py
```

The existing schedule cache and independent-feed checks remain useful for verifying failure recovery:

```sh
python -m pytest -q \
  tests/test_schedule_cache_validation.py::test_failed_refresh_and_restart_keep_the_last_valid_timetable \
  tests/test_integration.py::test_trip_update_access_failure_keeps_scheduled_departures
```

Validate the Compose file without starting containers:

```sh
docker compose config --quiet
```

## Stop

```sh
docker compose down
```

The harness uses `test-harness/config` and its own Compose network. It does not mount or modify another Home Assistant configuration. The fixture server is only reachable on the Compose network and is not published on the host.
