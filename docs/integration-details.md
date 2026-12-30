# Integration behavior and data details

This page describes how the integration obtains and updates timetable, realtime, platform, and occupancy data. For installation and journey setup, see the [README](../README.md).

## Journey map data

The bundled **Transport NSW Journey Map** Lovelace card works with the existing Departures journey sensors. It supports every feed configured by this integration: buses, Sydney Trains, Sydney Metro, Sydney Ferries, Inner West Light Rail, CBD & South East Light Rail, and Parramatta Light Rail. Journey configuration and stored config-entry data are unchanged. An existing journey sensor gains map capability after the integration update and Home Assistant restart; the Departures v2 rows keep their existing public format.

Each sensor publishes only a small map extension:

| Attribute | Meaning |
| --- | --- |
| `route_map_version` | Map contract version `1`; indicates that this integration sensor supports the map card. |
| `route_map_status` | `loading`, `ready`, `partial`, or `unavailable`, independently of the timestamp sensor's state. |
| `route_map_revision` | Opaque static catalog revision, present after a catalog is prepared. Realtime updates do not change it. |
| `route_map_departures` | At most 30 current departure IDs mapped to their static route variant IDs. |

The card requests the larger route catalog over Home Assistant's authenticated WebSocket API when it needs a map or the catalog revision changes. The command type is `transportnsw_timetables/route_map`; it takes an `entity_id` and can take a `known_revision` to ask whether the cached catalog is unchanged. It resolves one enabled journey sensor at a time, checks the connected user's read permission, and returns only that feed's journey catalog. Geometry is not repeated in sensor state, and the browser does not call TfNSW directly.

Catalog status is `loading`, `ready`, `partial`, or `unavailable`. A valid GTFS shape is clipped to the exact scheduled trip leg. If that cannot be done safely, straight links between known scheduled stop locations are shown as approximate. If there are too few known locations, stop labels remain available without a drawn path. Trains, metro, trams, and ferries use their scheduled shapes or approximate stop links; the integration does not route them along roads or infer live vehicle positions. A two-dimensional route can omit tunnel depth and parallel-track distinctions. A multi-leg catalog preserves a same-vehicle service continuation, but the configured journey still matches direct trips and does not plan transfers.

Route catalogs are built once per accepted timetable revision and reused during realtime updates. A bounded background worker keeps shape work off Home Assistant's event loop and limits concurrent builds. Schedule refresh failures retain the last accepted schedule and map. A map build failure does not prevent the Departures sensor from publishing scheduled trips. The map card keeps its tiles optional; its default OpenStreetMap raster tiles are fetched by the browser, and `basemap: false` disables those requests.

See [the README card examples](../README.md#journey-map-card) for single-feed and mixed-mode YAML.

## Journey matching and stop search

A journey is a boarding stop and destination place, not a route number. A destination can contain several GTFS stop IDs when a station or interchange has separate stands, platforms, or wharves. The sensor includes every direct service in the selected feed that reaches any of those stops. For example, buses 550 and 625 from stop `211847` to Parramatta Station can appear together even if the timetable assigns them different stands. The same matching applies to other transport modes; transfers are not planned.

Stop search matches names, stop codes, and GTFS IDs, and displays up to 100 matches at a time. Before accepting a journey, the integration checks that the timetable contains a service calling at the boarding stop and then at one of the destination's stops.

## Feed and timetable lifecycle

Each configured journey selects a transport feed. Journeys on the same feed share a coordinator, which requests trip updates and vehicle positions once per minute and refreshes that feed's static timetable every 24 hours. Realtime data can therefore be up to a minute old. Timetable data is cached separately for each feed in Home Assistant storage. If a scheduled refresh fails, the last valid timetable remains available.

Setup and runtime clients using the same provider and API key share request spacing to stay within TfNSW's five-requests-per-second throttle. Simultaneous requests for the same feed reuse one download. A validated schedule fetched while configuring a journey is held briefly so first setup can reuse it.

When the API key changes, the integration validates it against TfNSW again.

During setup, the integration publishes scheduled departures as soon as a timetable is ready. Trip updates, occupancy, and platform data are fetched afterward and added when available. A failure in an optional endpoint leaves scheduled departures available. Feeds load independently, so a stalled feed does not block a healthy one. If no configured feed has a usable timetable, Home Assistant retries setup.

Credential failures use Home Assistant's reauthentication flow. If TfNSW rejects timetable access after a schedule is loaded, that schedule remains available while the integration asks for replacement credentials. HTTP 403 usually means the API key needs the corresponding timetable product for the selected feed; the reauthentication form checks the replacement key against that feed.

## Timetable validation and archive limits

Before replacing a cached timetable, the integration checks the required GTFS tables and headers, selected trip and route references, service calendar, and selected-stop times. Duplicate table members and invalid ZIP streams are rejected. A stop row without a usable ID or name is skipped only when it is unrelated to configured journeys. Duplicate stop IDs are rejected across the full stops table because their references would be ambiguous.

Retired selected stop IDs are logged and exposed in the affected sensor's `unavailable_stop_ids` attribute. Other journeys on that feed continue to update.

**Archive size limits are not configured yet.** The parser streams ZIP members and does not extract files to disk; CRC or truncation errors in parsed members reject the bundle before it replaces the cache. There is no compressed-byte or expanded-byte cap. Limits are deferred until the largest legitimate provider feed has been measured, so an unusually large or highly compressible archive can consume substantial memory and CPU while parsing.

## Platforms

The Trip Planner Departure API supplements platform assignments from the static timetable. GTFS station IDs differ from Trip Planner IDs, so the integration resolves each origin name through Stop Finder once per coordinator. It requests one station board per distinct origin every five minutes (up to 288 board requests per origin per day) and matches services by line and scheduled time.

Bus feeds skip station-board lookups and bus stand values are omitted. Static platform data remains available when a live lookup has no match. Departure times and occupancy continue to work if the API key lacks Trip Planner access or the endpoint is unavailable.

The API key needs access to TfNSW's Trip Planner Departure API to receive live station-board platforms.

## Occupancy

Vehicle-position feeds are available for buses, Sydney Trains, Metro, ferries, and the supported light-rail networks. The integration maps current vehicle occupancy to the shared Departures labels: `empty`, `low`, `moderate`, `high`, `very_high`, `full`, or `unknown`.

Predictive departure occupancy and per-carriage values from trip updates take precedence when present, especially for trains. If TfNSW does not publish a matching vehicle or occupancy value, the integration omits occupancy rather than estimating it. Vehicle-position access is optional; if that endpoint rejects the key or is unavailable, departure times continue updating without current-vehicle occupancy.

Add the **Public Transport – Realtime Vehicle Positions** product to the TfNSW API key to receive current occupancy. At the one-minute update interval, all seven supported feeds can make up to 20,160 realtime requests per day, plus daily schedule refreshes. The default Bronze allowance is 60,000 requests per day. Other uses of the same API key count against that shared allowance.

## Sensor data

Each configured journey creates one timestamp sensor with:

- `departures_version: 2`.
- Boarding stop and destination place IDs, attribution, and journey name.
- An ordered list of matching direct trips with line, mode, trip origin, destination, scheduled and estimated departure times, platform, line colour, delay, cancellation, and occupancy when available.
- Scheduled and estimated destination arrival times as additional attributes on each trip.

The sensor's unique ID remains tied to the configured journey when its display name changes. Each sensor belongs to its journey subentry, so removing a journey also removes its sensor and device.

The map extension is additive to these attributes and does not alter the Departures card's `departures_version: 2` rows. Its exact fields and authenticated route catalog contract are documented in the [journey map implementation plan](journey-map-card-plan.md).
