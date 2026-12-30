# Transport NSW journey map card

**Status:** A–F implementation has landed in the shared working tree; integrated acceptance review is still pending.

**Local evidence:** The frontend build and 9 Node tests pass. Python syntax compilation, manifest JSON parsing, `git diff --check`, and `docker compose -f test-harness/compose.yaml config --quiet` pass. The Python test suite, Ruff, coverage, Home Assistant 2025.3 smoke setup, and live harness screenshots were not run here because pytest, Ruff, coverage, and Home Assistant are unavailable in this environment. The existing hassfest and HACS GitHub workflows are configured but have not run for this working-tree change.

**Baseline:** [32a6c32](https://github.com/christophersjchow/ha-transportnsw-timetables/tree/32a6c323f67c70d0d6935aea8fca0b8afaae5fb1), reviewed 30 December 2026 at kickoff. Follow [AGENTS.md](../AGENTS.md) and [CONTRIBUTING.md](../CONTRIBUTING.md).

## 1. Goal and first release

Add a Home Assistant dashboard card that accepts one or more configured Transport NSW journey sensors and displays the routes serving those journeys on a geographic map. For example, a journey from Pennant Hills Road to Parramatta Station may have direct services on the 550 and 625, with different paths and destination stands. Another configured journey might follow a Sydney Trains line, a Metro service, a ferry crossing or a light rail line. The card should let the user view those journeys together, choose a route, inspect its stops, and see its next scheduled or estimated departures.

The existing [Departures card](https://github.com/jesmak/departures-card) and the new map card should work side by side from the same journey sensors. The timetable, realtime data and configured journeys remain owned by the integration.

### First release requirements

- Choose one or more journey sensors from any of the seven supported feeds, with mixed transport modes on the same map. The integration serves and loads the bundled frontend module when the integration entry is set up, so no manual Lovelace resource registration is required.
- Display the part of each direct service between the actual boarding and alighting locations. Show separate route variants where the same line takes different paths, makes different stops, or uses different stands, platforms, wharves or bays.
- Display service routes from the loaded timetable even when the sensor has no upcoming departures within its current departure window. Annotate them with upcoming services when available.
- Show boarding and destination markers, optionally show intermediate stops, fit the map to the selected routes, and allow users to hide or highlight routes.
- Distinguish provider-supplied route geometry from an approximate path joining scheduled stops. Provide meaningful feedback when geometry is missing or incomplete.
- Reuse existing departure estimates, cancellations, platform information, arrival estimates and occupancy if displayed. Clearly identify the route alignment as scheduled timetable data; live vehicle positions and detours remain future capabilities.
- Support Home Assistant 2025.3 and later, desktop and mobile dashboards, both light and dark themes, and the existing Marketplace/HACS integration distribution.

### Supported feeds and mode-specific requirements

The first release supports the full existing `FEEDS` registry in `const.py`. Preserve the existing GTFS route-type mapping to Departures modes (`train`, `metro`, `bus`, `ferry`, `tram`, `other`). The chosen feed identifies the network and schedule source; an absent or unsupported route type is still `other` and receives a generic route presentation.

| Feed | Departures mode | Map requirements and representative synthetic scenario |
| --- | --- | --- |
| Sydney Trains (`sydneytrains`) | `train` | Rail alignment with a mid-line boarding stop, all-stops and limited-stops patterns, alternative destination platforms and a same-vehicle continuation whose line label changes. |
| Sydney Metro (`metro`) | `metro` | Metro corridor including an underground section, station/child-platform coordinates and overlapping directions. The map shows the horizontal scheduled alignment, with a schematic fallback if unavailable. |
| Buses (`buses`) | `bus` | Routes 550 and 625 serving a common destination place, different stands, branching paths and a repeated-stop loop. |
| Sydney Ferries (`sydneyferries`) | `ferry` | A harbour route using provider-supplied water geometry, multiple wharves grouped at a destination, and an absent-shape case with clearly labelled schematic stop-to-stop links. |
| Sydney Light Rail — Inner West (`sydney_lightrail_innerwest`) | `tram` | L1 corridor with actual tram stop/platform locations and a journey that uses only an interior section of the route. |
| Sydney Light Rail — CBD & South East (`sydney_lightrail_cbdandsoutheast`) | `tram` | Shared trunk and branching light rail lines, including services with different line labels or different stop patterns on common track. |
| Parramatta Light Rail (`parramatta_lightrail`) | `tram` | Distinct network identity, its own GTFS shapes and stop IDs, with shared location names or potentially overlapping identifiers from another feed. |

Each configured journey remains within its selected feed and retains its existing direct-service meaning. Selecting sensors from different feeds displays their independent routes together. Intersections and shared stations on the map do not imply a transfer itinerary. The same-vehicle continuation rules apply exactly as they do in Departures within each feed.

## 2. Current integration and required changes

The integration already has the primary relationships needed for a map. Its runtime schedule is shared per configured feed, and it creates a single timestamp sensor for each journey subentry. It validates direct services using ordered GTFS stop-time records, including same-vehicle block continuations. At present, the public `departures` attribute has no coordinates or shape data, and the parser does not read the optional geographic fields or `shapes.txt`. The map therefore requires new integration support.

| Area | Today | Proposed change |
| --- | --- | --- |
| Configuration (`config_flow.py`, `__init__.py`, `gtfs_models.py`) | Account API key, feed, boarding stop, destination stop group and optional journey name | Reuse the existing journey schema and subentry. Card configuration selects sensor entity IDs. |
| GTFS archive (`gtfs_archive.py`, `gtfs_schedule_loader.py`) | Reads selected stops, relevant trips and ordered stop times | Parse optional geographic fields, retain coordinates for relevant intermediate stops, and load only shapes needed by matching configured journeys in each feed. |
| Direct matching (`matching.py`, `gtfs.py`) | A match describes boarding and arrival occurrences, potentially in different trips | Record the ordered sequence of trip legs followed by the same vehicle, including their boarding/alighting boundaries. |
| Departure projection (`departure_projection.py`, `departure.py`) | Projects matches into typed upcoming departures and serializes Departures v2 rows | Associate each typed departure with its scheduled match internally, so it can be linked to its exact map route variant. |
| Coordinator (`coordinator.py`) | Publishes a snapshot of the selected schedule and upcoming departures | Build a route catalog per configured journey and timetable revision in each feed. Publish a small map capability/revision and departure-to-variant index with the sensor. |
| HA wrappers (`sensor.py`, `__init__.py`, `manifest.json`) | Expose the Departures sensor and manage feed lifecycle | Register the bundled map resource and an authenticated read-only WebSocket command for map data. |
| Frontend | Existing third-party Departures card | Add a separate custom Lovelace card that reads the same sensor, fetches map data on demand, and renders it. |

The changes preserve the following existing behaviour.

- One account, one coordinator per selected feed, one sensor per journey. Keep the existing config entry version and subentry schema, stable entity unique IDs, reconfiguration flow and journey removal behaviour. No data migration is expected.
- Preserve the [Departures v2 format](https://github.com/jesmak/departures-card/blob/main/docs/departures-format.md), including row IDs, times, ordering, 30-row cap, timestamp state, cancellation and occupancy semantics, grouped destination stops and arrival time extensions.
- Both cards use the same direct-service matcher, including same-vehicle continuations and the current destination grouping rules. A map-specific matcher would risk showing a path that the sensor does not consider a direct journey.
- Retain the feed-specific timetable and realtime endpoints, the existing shared session/download handling and HA Store, and the 60-second realtime, 5-minute eligible station-board and 24-hour timetable intervals. Geometry requires no extra TfNSW API requests or credentials.
- All modes continue to publish Departures independently of optional map processing. Optional shape data, missing coordinates, map errors and absence of the map card must not prevent scheduled departures from loading.

## 3. Journeys, trips, occurrences and route variants

Use the following domain model in both the runtime design and frontend contract. Names for new Python types are illustrative.

| Concept | Identity | Usage |
| --- | --- | --- |
| Configured journey (`Journey`) | Journey subentry ID, within its account/feed | User's intent: board at one stop and alight at any selected destination stop. |
| Scheduled route (`Route`) | GTFS route ID within the loaded feed | The service brand/line, e.g. 550, T1, M1, F1 or L1. A route can have several paths. |
| Scheduled trip (`Trip`) | GTFS trip ID within the loaded feed | One timetable service pattern/occurrence definition on its designated service dates. |
| Journey match (`JourneyMatch`) | Boarding trip ID and boarding stop sequence within a configured journey, with resolved arrival trip and sequence | The portion of a scheduled service that satisfies the user's journey. Includes all traversed same-vehicle legs. |
| Departure occurrence (`Departure`) | Existing public departure ID, including the scheduled trip, service date and boarding sequence | The particular timed departure displayed on the sensor, potentially enriched with realtime updates. |
| Map route variant (`RouteVariant`) | Deterministic opaque ID derived from the route and normalized journey path | A geographic itinerary shared by equivalent journey matches. Many scheduled trips/departure occurrences can map to one variant. |

```mermaid
flowchart LR
    J[Configured journey] --> M[Direct journey matches]
    T[GTFS trips and stop sequences] --> M
    M --> D[Departure occurrences]
    R[Realtime trip updates] --> D
    M --> V[Map route variants]
    G[GTFS stop coordinates and shapes] --> V
    D --> S[Existing journey sensor]
    V --> C[Revisioned route catalog]
    S --> A[Departures card]
    S --> B[Journey map card]
    C --> B
```

### Matching and variant rules

- Extend `JourneyMatch` with ordered immutable leg information. Each leg references a trip and inclusive start/end `StopTime` occurrences. Preserve existing boarding/arrival accessors and the existing earliest-reachable-destination decision. Capture the exact block chain as the matcher follows it, including any intervening trips and actual terminal/starting calls. Do not reconstruct a chain later by guessing from its endpoints.
- Different trip IDs that share the same route, boarding/alighting occurrences in the stop pattern, ordered intermediate stops, leg transitions and normalized clipped geometry should collapse into one route variant. The signature uses actual stop IDs in sequence (including repetitions) and geometry; equivalent trips may have different absolute GTFS stop sequence numbers. Distinguish different itineraries even when their route names are identical.
- Keep raw GTFS route, trip, stop and shape IDs scoped to one coordinator/feed. Assign variant IDs deterministically from a canonical representation, with a stable ordering and collision-resistant digest. IDs must not depend on trip service dates, input row order, or the current next departure. Scope frontend variant identity to `(entity_id, variant_id)` when multiple sensors are shown. Map layers with identical line names or stop IDs from different networks must remain independently selectable.
- Use a typed internal match reference on `Departure` (or an equivalent typed projection result) to connect a departure occurrence to a variant. Do not split or parse the public departure ID to recover a GTFS trip ID. Keep this internal reference distinct from the serialized Departures v2 fields.
- A route catalog describes every direct variant represented in the current accepted schedule for its configured journey. An empty departure list, cancelled services, out-of-window services and realtime delays leave its static routes intact. Route-specific next departure information is derived from the exact departure-to-variant index, never inferred from the line label alone. Same-track rail or tram variants with different stopping patterns remain distinguishable in the route details and departure association even if their drawn alignment overlaps.
- Preserve the actual timetable boarding and arrival stops in each match for every mode. Station parents and named destination places are configuration-level grouping concepts, while physical stands, platforms and wharves are part of the itinerary. Optional Trip Planner platform enrichment continues to update departure text when available; it does not establish a different physical GTFS stop or route geometry. A platform change can be presented alongside the scheduled map stop without moving its marker unless a future data source supplies an unambiguous stop identity.

## 4. Geographic data and path construction

### Static GTFS inputs

Extend the existing pure parser at its current module seams.

- `stops.txt`: parse `stop_lat` and `stop_lon` as optional paired coordinates. Preserve stop IDs, names, parent relationships, location type and static platform/stand information already read by the integration. Store one coordinate/name record per referenced physical stop (including intermediate stops), plus a parent record when needed for fallback, not a duplicate on every `StopTime`. Keep the existing selected-station dictionary semantics.
- `trips.txt`: retain optional `shape_id` and `direction_id` for referenced trips. A direction ID is additional metadata and has no implicit compass meaning.
- `stop_times.txt`: retain optional `shape_dist_traveled`, retaining sequence and actual physical stop ID. Selected places can resolve to a physical platform, stop, stand, wharf or bay; use the actual matched stop's coordinate first, with the parent coordinate only when the physical stop lacks a usable location. Mark parent-derived locations as approximate when surfaced.
- `shapes.txt`: use the same accepted feed-specific timetable archive as the other tables. Stream and collect only shape IDs used by relevant direct matches, sort by `shape_pt_sequence`, and validate optional distance units/ordering. This table may be missing from feeds or incomplete for particular trips.

See the [GTFS shapes and stop-time reference](https://gtfs.org/documentation/schedule/reference/) and [GTFS best practices](https://gtfs.org/documentation/schedule/schedule-best-practices/).

Invalid optional geographic fields cannot become valid coordinates by defaulting to zero. Reject non-finite values, latitude outside ±90, longitude outside ±180, negative or invalid distances, invalid sequences and duplicate point sequences within a shape. Handle missing/malformed shapes at the narrowest viable scope, falling back to available stop data. Preserve existing rejection rules for required timetable members and validate optional member ambiguity and integrity before using it. Malformed map-only data should be reported as a map diagnostic without replacing a working timetable with unusable required data or discarding valid departure rows.

### Clip to the configured journey

For each matched leg:

1. Collect the inclusive ordered stop occurrences from the matching trip and the exact boarding/alighting sequences. Use the actual boarding and destination stop/platform/wharf occurrences selected by the matcher.
2. Use valid, monotonic `shape_dist_traveled` values at the stop calls and in the provider shape when available. Interpolate boarding/alighting points between the adjacent shape vertices using those distances. Reject inconsistent units/ranges or endpoints that cannot be reconciled with the corresponding stops.
3. Otherwise project known stop locations onto the shape in travel order. Use the intervening stop occurrences as anchors, not simply the closest point for each endpoint independently. Use a bounded distance tolerance (initially 100 metres, subject to fixture/profile review) and require a consistent, unambiguous increasing path along the shape. Repeated stops, loop crossings and overlapping alignments must not select a reversed or incorrect branch.
4. If the shape is missing, invalid or cannot be clipped confidently, produce a dashed schematic path made of straight segments between consecutive known scheduled stop locations in travel order. Missing intermediate locations may split the path into separate parts; never fill missing coordinates with fabricated positions. A leg with insufficient coordinates has no drawable path and still has its available stop names/markers.
5. Preserve the start/end markers and ordered stop occurrences. Simplify very detailed provider geometry in geographic distance units after clipping, preserving important stop anchors and endpoints. Keep separate paths/legs when the provider does not establish a continuous geometry between them.

### Mode-specific geometry and stop presentation

- Use the same shape clipping algorithm for all modes. Treat valid provider shapes as geographic alignments for the particular trip, independent of whether they follow streets, tracks, tunnels or waterways. Never route a train, metro, tram or ferry along a road network, and never use a routing API to fill a missing transit shape.
- For rail, metro and light rail, retain branches, bypassed intermediate stations and distinct platform stops from the GTFS service pattern. Metro tunnels or parallel tracks may be indistinguishable in a two-dimensional map. Keep the itinerary association and stops accurate without claiming track assignment, elevation or tunnel depth. Where boarding is configured at the parent station, use the actual platform call if available. Project parent-derived coordinates conservatively onto shapes; do not relax the tolerance solely to force an ambiguous station or tunnel alignment.
- For ferries, use the scheduled wharf coordinates and provider water alignment. If only stop coordinates are known, display the straight links as a schematic itinerary even if a line crosses land on the basemap. This is not a navigation or vessel-track display.
- For buses and street-running trams, route variants can diverge and rejoin or serve repeated/overlapping stops. Preserve exact traversal order and expose the intermediate stops for each route. The same treatment applies to overlapping rail and ferry alignments.
- Support multiple paths per variant and multiple route legs, including a change of service line on a same-vehicle journey. Style source geometry and approximate segments consistently across modes. A match can have one leg with a usable shape and another with only schematic or unavailable geometry.

Use a focused pure geometry module (for example `gtfs_geometry.py`) and a pure journey catalog module (for example `gtfs_route_map.py`). The HA layer should receive an already prepared catalog and should never need to understand GTFS distance or sequence mechanics.

### Performance limits and cache

- Keep shape loading and clipping off the Home Assistant event loop. Use the existing executor pattern. The config-flow stop search/direct-service check should remain lightweight; it need not read or clip shapes.
- Build catalogs once for each accepted timetable revision and set of configured journeys within each individual feed, then reuse across realtime updates. Reuse clipped paths for repeated combinations of shape and actual ordered stops/leg boundaries so hundreds of timetable trips do not each cause identical clipping work. Scope shape records, indexes and caches by feed and accepted schedule; identical GTFS IDs across networks do not share geometry.
- Bound shape parsing and path construction before allocating unbounded collections. Set explicit limits on optional shape member processing (expanded size/row count), retained referenced shapes/points, and path matching work; determine upstream parsing limits with synthetic scaling measurements and review actual provider file-size metadata only if available through authorized means.
- Proposed response budget for the initial implementation is at most 50 variants per journey, 2,000 simplified points per leg and 512 KiB of serialized map data per journey. Treat these as engineering starting values. Validate with representative fixtures, adjust deliberately and document the final values before release. Keep the catalog/cache bounded in memory and return deterministic partial results with a clear truncation indicator if limits are hit. Do not truncate a polyline abruptly in the middle of a journey or silently imply that omitted routes are absent from the schedule.
- Bound optional geometry execution across concurrently loading feeds and accounts, with at most one catalog build active per coordinator and a deliberately measured shared concurrency limit for expensive shape processing. Prioritize normal timetable and realtime publication. Queued work must be discarded when its coordinator or revision is obsolete, and retained archive bytes released promptly. A large bus or train archive must not prevent another feed's scheduled departures or previously prepared map from being displayed.
- Measure cold and cached startup, scheduled refresh, geometry compilation, memory, payload size, and steady-state departure updates using `tests/profile_offline.py` and a shapes-specific synthetic profile. Include an all-seven-feed setup, independent refresh failures, repeated road/rail geometry, and long ferry/rail polylines. Realtime refresh must not repeat geometry processing; the config flow should avoid shape compilation altogether.

## 5. Data contract and Home Assistant lifecycle

Large, relatively static polylines should be fetched when a map card needs them. Sending them in sensor attributes would repeat geometry in realtime state events across dashboards, increase initial state payloads and risk oversized recorder attributes. Use a small sensor extension and a separate read-only WebSocket response. The sensor remains the authoritative reference to the configured journey.

### 5.1 Additive sensor attributes

Proposed attributes on journey sensors for all supported feeds:

| Attribute | Meaning |
| --- | --- |
| `route_map_version: 1` | Supported map contract version. Also marks journey sensors while geometry is loading or unavailable. |
| `route_map_status` | `loading`, `ready`, `partial`, or `unavailable`, distinct from the timestamp sensor's HA availability. |
| `route_map_revision` | Opaque identifier of the corresponding published catalog. Omitted until a catalog is available. A new version of the map data or a change to the journey invalidates the previous revision. |
| `route_map_departures` | Object mapping an existing `departures[*].id` to its route variant ID. At most the existing 30 departures. Entries without a known/displayed variant are omitted. |

Keep map-specific attributes outside the shared Departures v2 `departures` array. Mark the map extension attributes that need not be recorded, particularly `route_map_departures`, in `_unrecorded_attributes`. No geometry is included in sensor state. Existing pre-upgrade sensors and unrelated entities may have no map fields; the frontend displays a clear compatibility state. A configured sensor from any supported feed advertises map capability even when its schedule contains no usable geometry.

For example, these are selected attributes from a sensor after the map catalog is ready. The `departures` row uses the existing format and both cards can consume it.

```json
{
  "departures_version": 2,
  "journey_name": "To Parramatta",
  "departures": [
    {
      "id": "tfnsw:journey-1:trip-550-am:20261230:8",
      "line": "550",
      "mode": "bus",
      "origin": "Boarding stop",
      "headsign": "Parramatta",
      "scheduled": "2026-12-30T09:00:00+11:00",
      "estimated": "2026-12-30T09:02:00+11:00",
      "realtime": true,
      "delay": 120
    }
  ],
  "route_map_version": 1,
  "route_map_status": "ready",
  "route_map_revision": "catalog-revision-1",
  "route_map_departures": {
    "tfnsw:journey-1:trip-550-am:20261230:8": "variant-550-a"
  }
}
```

### 5.2 Read-only route catalog command

Register a Home Assistant WebSocket command, proposed type `transportnsw_timetables/route_map`. It accepts only a single configured sensor entity ID per request. Example request and response below use fictional coordinates and identifiers.

```json
{
  "type": "transportnsw_timetables/route_map",
  "entity_id": "sensor.to_parramatta_departures",
  "known_revision": "optional-cached-revision"
}
```

```json
{
  "version": 1,
  "entity_id": "sensor.to_parramatta_departures",
  "revision": "catalog-revision-1",
  "status": "ready",
  "attribution": "Transport for NSW",
  "journey": {
    "name": "To Parramatta",
    "feed_id": "buses",
    "feed_name": "Buses",
    "origin": { "stop_id": "O", "name": "Boarding stop" },
    "destination": { "stop_ids": ["D1", "D2"], "name": "Parramatta" }
  },
  "variants": [
    {
      "id": "variant-550-a",
      "mode": "bus",
      "legs": [
        {
          "route_id": "route-550",
          "line": "550",
          "mode": "bus",
          "color": "#00B5EF",
          "geometry_source": "shape",
          "paths": [[[-33.779, 151.040], [-33.788, 151.026], [-33.812, 151.005]]],
          "stops": [
            { "stop_id": "O", "name": "Boarding stop", "coordinates": [-33.779, 151.040] },
            { "stop_id": "M", "name": "Intermediate stop", "coordinates": [-33.788, 151.026] },
            { "stop_id": "D1", "name": "Parramatta, Stand A", "coordinates": [-33.812, 151.005] }
          ]
        }
      ]
    }
  ],
  "truncated": false,
  "omitted_variant_count": 0
}
```

Contract conventions:

- Coordinate order is explicitly `[latitude, longitude]` throughout this contract. `paths` contains zero or more polylines; each line contains at least two valid points. `stops` is the inclusive ordered list of actual stopping occurrences for a leg, with missing locations represented by `coordinates: null`. Repeated stops remain separate occurrences in this list. First/last stops of the overall variant identify its boarding and alighting markers. Stop records can additionally include `parent_stop_id` and `platform` when present in the schedule, plus `coordinate_source: "stop"` or `"parent"` when a location is supplied. Omit unknown values. The `name` retains the actual stop, platform or wharf label because GTFS does not always supply a separate platform field.
- Each leg can have `geometry_source: "shape"`, `"stops"` (approximate) or `"none"`. The route label comes from the GTFS route short name with the existing long-name fallback. Derive leg modes from the same route-type mapping as Departures (`train`, `metro`, `bus`, `ferry`, `tram`, `other`), using `other` for unknown types; the variant mode describes its boarding leg. Validate colour values; omit unusable colours. Multiple legs may have different route IDs/labels.
- The configured journey's `feed_id` is the integration feed ID from `FEEDS` and `feed_name` is its display name. This distinguishes the three light rail networks and scopes raw GTFS identifiers. Feed identity is derived from the authorized entity's loaded configuration, rather than accepted from arbitrary client input. A route's mode comes from the GTFS route type and can be unknown even when its feed is recognized.
- Preserve distinct actual boarding and alighting stands, platforms, wharves and bays and use the configured destination name for the journey title. Stable variant IDs follow section 3. Where several physical stops share coordinates or parent identity, the response retains each physical stop and the frontend may cluster their markers.
- `partial` covers incomplete/missing geometry for a subset of variants or truncation; `unavailable` covers a catalog without usable route geography. Still provide any valid labels and stops when available. A successful empty catalog has a meaningful status rather than a transport/API exception.
- A request carrying `known_revision` matching the current authorized catalog may return only `version`, `entity_id`, `revision`, `status` and `unchanged: true`. The frontend can reuse its cached full response. A catalog that is still loading returns `status: "loading"` with no revision/variants and can be requested again when sensor metadata changes.
- Resolve the entity through Home Assistant's entity registry and active config entry/subentry/coordinator. Confirm the entity is a sensor provided by this integration, is a current enabled journey, and belongs to its loaded account/feed. Use the existing unique ID/subentry ID relationship; do not use a friendly name or parse a sensor entity ID. The command must check the requesting user's read permission for that entity before returning data, including on a cache hit. Use HA's standard request validation and error handling for malformed requests, unknown entities, unavailable entries, unsupported sensor types and access denied.
- The command must never return API keys, credential fingerprints, request headers, unrelated feed data, raw archives or full config entries. Use the existing HA authenticated connection and public WebSocket extension interface. No new unauthenticated data endpoint or direct browser-to-TfNSW request. Verify registration and entity permissions on both minimum and current HA versions.

### 5.3 Publication and refresh

Extend `DepartureSnapshot` to publish map metadata/catalogs for the corresponding accepted schedule revision. Prefer a dedicated revision-scoped route catalog with bounded storage; do not cache across unrelated accounts or feeds. The revision must identify the actual static catalog and its configured journey, remain stable across realtime-only changes, and change if the map result is different after a restart, refresh or reconfiguration.

The required timetable parser should continue to publish scheduled departures as soon as a schedule is ready. Compile geography for each supported feed as separate optional executor work from the exact accepted archive (including a restored cached archive). Temporarily hand the accepted archive to that work, release it when finished, and keep the archive persistence mechanism unchanged. This stage should use an immutable view of the relevant timetable/matches or an independent instance of the same matcher; avoid concurrent mutation of `JourneyMatcher`'s caches during departure projection. Feed and account lifecycle ownership remain independent, with the shared optional-work limits in section 4 preventing seven simultaneous catalog builds from monopolising the executor or memory.

Publish `loading` without a catalog revision for the newly accepted schedule until its catalog is ready. Guard completion with the existing schedule generation plus coordinator shutdown/entry ownership. If a newer schedule is accepted, reconfiguration occurs, or the coordinator is unloaded, discard any stale result. Optional geometry failure publishes `partial` or `unavailable` with existing departure rows. Failure to refresh the required schedule keeps the last valid schedule and its map catalog. A warm restart rebuilds route catalogs from the same stored archive without a provider request when the existing cache is fresh.

Real-time publication and geometry completion can finish in either order. Both need to publish snapshots with the latest applicable departures and map data for a single schedule revision, without overwriting newer fields. The sensor builds `route_map_departures` from that snapshot's internal match references and catalog. The card may receive a state event before or after the WebSocket response; it only joins departure IDs to a matching catalog revision. This prevents a new timetable's departures from being drawn on an older path.

## 6. Card design and configuration

Proposed card name: **Transport NSW Journey Map** (`custom:transportnsw-journey-map-card`).

Example Lovelace YAML:

```yaml
type: custom:transportnsw-journey-map-card
title: My transport journeys
entities:
  - sensor.to_parramatta_departures
  - sensor.epping_to_central_train_departures
  - sensor.metro_to_chatswood_departures
  - sensor.circular_quay_to_manly_departures
  - sensor.parramatta_light_rail_departures
height: 400
show_intermediate_stops: true
```

Only `entities` is required; `title`, `height` (pixels), `show_intermediate_stops` and basemap settings are optional. Support the visual card editor/picker, with the entity selector highlighting journey sensors from any configured feed that advertise map support, and a stub configuration when at least one such sensor exists. Display the available sensor/journey name and network or mode in the picker where known. Store the selected entity IDs using normal Lovelace configuration.

### Layout and interaction

```text
╭─────────────────────────────────────────────╮
│ My transport journeys                       │
│ [All] [Bus] [Train] [Metro] [Ferry] [Tram]   │
│       ● Boarding                [Fit routes]│
│       ╰━━━━ 550 ━━━━━● Parramatta           │
│          ╰━━━━ T1 ━━━━━━● Central           │
│                     ●━━ F1 ━━● Manly       │
│                           Map attribution   │
│                                             │
│ [Bus 550]  To Parramatta         5 min      │
│ [Train T1] To Central            9 min      │
│ [Ferry F1] To Manly             14 min      │
╰─────────────────────────────────────────────╯
```

- Use a real interactive map as the main area, with zoom, pan and a fit-routes action. Fit once initially and when the user changes selected entities or routes; retain the viewport on routine realtime state updates.
- Display a grouped route legend below the map. Group by journey, identify its transport mode and network, and distinguish variants with the same route label by actual destination stop/platform/wharf, stopping pattern or a meaningful variant label. Use familiar HA transit icons alongside text (bus, train, metro, ferry, tram and generic for `other`). Provide mode filters when several modes are present, defaulting to all, with route selection and fit controls applying to the visible routes. Tapping a row toggles or highlights that variant and can fit to its route. Expose a route detail showing ordered stops, boarding, alighting, leg transitions, and upcoming departures for that exact variant.
- Use TfNSW route colours when usable. Several routes and overlapping light rail, metro or rail services may share colours or track, so assign distinguishable consistent styling where needed and reflect it in the legend. The selected route has a contrasting outline and is brought forward, without spatially offsetting the underlying geographic route. Use mode icons, route labels and accessible controls alongside colour. Preserve each itinerary's interactive identity even when paths are identical or coincide across networks.
- Show distinct boarding, alighting and optional intermediate stop markers with mode-appropriate labels (bus stop/stand, station/platform, wharf, light rail stop). Group coincident markers visually, retain repeated stops in route details, and preserve different actual arrival locations. Present the currently reported departure platform in departure details when the sensor provides it, with scheduled stop information separately if necessary. Style approximate segments as dashed lines and label them accordingly for every mode.
- Use Home Assistant theme variables and a responsive card height. Implement keyboard-accessible controls and text equivalents for routes, relative times, statuses and stops. Include touch targets and empty/loading/error states. For a sensor with `unknown` timestamp and valid map metadata, show static routes with no upcoming departures. For unavailable or removed sensors, unsupported versions, denied access and WebSocket errors, show per-journey feedback; other configured sensors should remain usable.
- Provide source attribution on the card and basemap. A tile failure should leave route and stop layers, fit controls, and the route list available.

### Frontend implementation and distribution

- Use a custom card ES module with a standards-based map renderer. The first implementation may use a dependency-free SVG overlay and tile renderer if it satisfies pan, zoom, projection, fit, route interaction, accessibility and mobile requirements. A packaged public map library is also acceptable if its bundle and licence are included. Do not depend on HA private map elements, internal frontend bundle imports or runtime CDN JavaScript. Use Home Assistant's documented card configuration and `hass` interface to observe entity states and call the authenticated WebSocket command. See [Home Assistant custom cards](https://developers.home-assistant.io/docs/frontend/custom-ui/custom-card/) and [WebSocket API](https://developers.home-assistant.io/docs/api/websocket/).
- Keep editable source, tests and a locked build under a new repository-level `frontend/` directory. Pin supported Node/build/runtime/test versions and vendor the bundled JS and required CSS/assets into `custom_components/transportnsw_timetables/frontend/`. Build output should be reproducible and checked in CI. Use an ES module, with no runtime CDN JavaScript dependency.
- Recommend the standard OSM raster basemap for initial personal dashboards, with a configurable tile URL/attribution and an option to disable the basemap for offline or privacy-sensitive use. Browser requests should only load visible map tiles through the renderer, respect normal cache/referer behaviour, and show [OpenStreetMap attribution](https://www.openstreetmap.org/copyright) and a report-map-issue link when using those tiles. Respect the [tile usage policy](https://operations.osmfoundation.org/policies/tiles/). External tile providers receive normal requests for the visible map area; no GTFS trip IDs or TfNSW credentials are sent to them. Review provider choice if distribution/use expands.
- Register the static directory once per HA instance in the integration's `async_setup` using `hass.http.async_register_static_paths` and `StaticPathConfig`, with cache headers disabled or a versioned resource URL. Declare `frontend` and `http` in manifest dependencies. Load the ES module through Home Assistant's `frontend.add_extra_js_url` while at least one integration entry is loaded, and remove it when the final entry unloads. Account for multiple config entries and ensure the URL is registered/removed once. The proposed path is `/transportnsw_timetables/transportnsw-journey-map-card.js`. Verify the static HTTP and WebSocket APIs on HA 2025.3 and current HA. This auto-load path requires no dashboard resource edit or generated `.storage` change. See [Home Assistant's custom integration frontend guidance](https://developers.home-assistant.io/docs/operating-system/marketplace/guides/integrations/).
- Keep distribution in this integration repository. Home Assistant Marketplace/HACS installs the integration and bundled frontend assets together. The active integration loads the card module automatically. A separately listed HACS Dashboard plugin could be considered later if it needs an independent release lifecycle. The existing repo remains an [integration repository](https://www.hacs.xyz/docs/publish/integration/), with one integration directory and its installable assets inside it.

### Client update behaviour

Fetch catalog geometry once per entity/revision on first visible use or when an entity's revision changes. Cache within the card (or a bounded shared frontend cache scoped to the authenticated HA connection) and deduplicate simultaneous requests. Use `hass.states[entity_id].attributes.departures` and `route_map_departures` for realtime text updates. Ignore responses from superseded configuration/revision or disconnected sessions. If the catalog and sensor metadata differ, wait for consistent metadata or retry with a bounded backoff; do not apply mismatching departure associations. Clear map layers and cached private data when an entity leaves the config or authorization is lost. Dispose of map listeners, observers and pending updates when the card is removed.

## 7. Implementation work packages for subagents

Each package should be a focused branch/worktree with Conventional Commits. Identify the same base revision at kickoff, read this plan, and use the specified file ownership to avoid overlapping edits. Any change to the contract or a cross-package public interface must be communicated before dependent work proceeds. The lead owns this plan and resolves integration changes.

At kickoff the lead should freeze the first version of the shared synthetic contract fixture (suggested `tests/fixtures/route_map/v1/`, containing examples of both the sensor state and catalog responses). Include a catalog and sensor for each feed from section 1, a mixed-mode card, a shared alignment with different stopping patterns, and partial/absent geometry. C can build against those responses during wave 1. D and E then exercise the same fixture through pure serialization and the HA command. Coordinate changes to this fixture centrally.

| Wave | Agent/package | Dependencies | Primary ownership |
| --- | --- | --- | --- |
| 1 | A. Schedule geography and geometry | Agreed contract | `gtfs_models.py` geographic fields, `gtfs_archive.py`, `gtfs_schedule_loader.py`, new `gtfs_geometry.py`, focused parser/geometry tests |
| 1 | B. Journey paths and occurrence identity | Agreed contract and typed shape/geo field names from A | `matching.py`, `departure.py`, `departure_projection.py`, focused matching and departure tests |
| 1 | C. Map frontend | Section 5 fixture contract, no backend implementation dependency for initial UI | `frontend/` source, build, tests, packaged asset under the component `frontend/` |
| 2 | D. Route catalog construction | A and B | New `gtfs_route_map.py`, small schedule-facade wiring in `gtfs.py`, catalog tests and scaling profile |
| 3 | E. HA publication, access and resources | D, resource name from C | `coordinator.py`, `sensor.py`, `__init__.py`, `manifest.json`, new `route_map_ws.py` and resource registration module, HA lifecycle/API tests |
| 4 | F. Harness, release checks and documentation | A–E | `test-harness/`, `README.md`, `docs/integration-details.md`, build/validation workflows, cross-layer acceptance evidence |

### A. Schedule geography and geometry

- Establish typed optional coordinates, shape references, distances and validated geometry records for every feed. Preserve backward-compatible constructors and timetable parsing behaviour. B has already added the proposed geography fields to `gtfs_models.py` in the shared worktree. Freeze those names and ask the lead to coordinate any needed field edits while B and A work in parallel. Keep synthetic test fixtures for valid/missing/malformed `shapes.txt`, stop coordinates, unsorted point sequences, parent stations, wharves and repeated stops.
- Implement the pure path clipping, ordered projection, schematic fallback and simplification operations in section 4. Provide deterministic test examples for loops, crossings, off-shape stops, invalid values, exact distance clipping, parent locations, incomplete legs, common rail/tram alignments, underground metro stations and ferry geometry crossing water or using a schematic fallback.
- Expose a pure optional shape loader that consumes the accepted ZIP bytes plus relevant trip/shape/stop identities. Integrate coordinate/reference retention into the existing schedule loader. Coordinate the new parsed-schedule fields with D, which owns the facade wiring.

**Accept when** synthetic shapes for each supported mode are clipped to their correct boarding/alighting segments and absent or bad optional geography leaves the timetable valid. Tests exercise coordinate validation, shape limits, ambiguous matching, deterministic clipping, physical/parent location handling and preservation of stop order. Existing parser tests pass.

### B. Journey paths and occurrence identity

- Capture the full same-vehicle chain inside the existing journey matcher. Define immutable match/leg identity used consistently by departure projection and D's route catalog.
- Preserve departure serialization exactly. Ensure the internal match reference is retained through platform enrichment and present for repeated boarding calls, service-date variants and grouped-destination matches.
- Exercise a multi-leg block with line change, a loop with repeated origin stops, competing destination stands/platforms/wharves, rail and tram all-stops/limited-stops patterns, identical line labels and duplicated service patterns. Verify service dates, cancellation and occupancy behaviour are unaffected and compare public departure rows with existing expected values. Ensure a live platform label cannot incorrectly change the static matched stop identity.

**Accept when** the same direct-service match can supply both the original departure and an exact ordered itinerary, and all original Departures tests continue to pass.

### C. Map frontend

- Implement the card, config editor, map layers, fit/selection behaviour and accessible route legend/details using synthetic versions of the documented WebSocket and state fixtures. Include each of the seven networks, mixed transport mode filters, overlapping routes, same-line variants, mode-specific markers and labels, scheduled/live platform text, schedule fallback (including schematic ferry and rail paths), unknown/unavailable states, and dark/mobile layouts.
- Implement typed response validation, revision-aware fetching, cache disposal and connection/configuration race handling. Treat provider-derived labels as text, validate coordinates/colour/URLs and display errors safely.
- Set up pinned build and test commands and a reproducible installable JS/CSS bundle. Supply visual screenshots or a short screen recording from synthetic data, plus browser tests for route selection, fit, and minute-by-minute changes with no repeat geometry fetches.

**Accept when** the independently built card renders and interacts correctly from mock HA data matching section 5 across every supported feed and a mixed-mode view, and the resource can be loaded as a self-contained ES module.

### D. Route catalog

- Build deterministic map variants for all feeds from `JourneyMatch` legs and the optional geometry loader, including actual boarding/destination locations and valid fallback paths. Create the occurrence-key-to-variant lookup before projection into sensor metadata.
- Deduplicate equivalent paths without merging different stop patterns, legs, stands, platforms or wharves. Preserve network identity and mode labels; identical route/trip/stop/shape IDs in separate feeds must resolve independently. Enforce proposed limits, specify stable revisions and status/partial results, and define a typed catalog serialization boundary for E.
- Profile repeated timetable trips sharing shapes, overlapping journeys, distinct patterns, many stops/vertices and malformed oversized optional geometry. Include rail/tram shared alignments, long train/ferry trips and a combined seven-feed synthetic workload. Provide measurements of peak memory/processing and serialized response size.

**Accept when** the representative synthetic scenarios for each supported feed in section 1 build the correct variants and lookup, equivalent scheduled trips map to one static path, distinct stopping patterns/feeds remain separate, misses and limits are explicit, and geometry work scales with relevant distinct paths rather than repeated departures.

### E. HA lifecycle and integration

- Extend coordinator publication, cached archive restoration, generation guards and shutdown behaviour to support optional geometry compilation across all seven feeds. Implement and verify the bounded shared geometry work described in section 4. Ensure scheduled data and independent feeds remain available while map data loads. Keep the existing minute polling, eligible station-board refreshes, and timetable storage paths.
- Add the sensor's small versioned map fields and the authenticated catalog command. Resolve real entity registry/subentry mappings, validate requests, authorize each entity read, and register command/resource once at integration setup. Confirm supported HA versions and HACS resource layout.
- Add end-to-end HA tests with the real integration and synthetic feed bytes covering configuration, sensor attributes, route map API, permissions, retry/cached startup, the seven feeds together, conflicting IDs across feeds, entity rename, reconfiguration, removal and stale async results. Verify a stalled or failed geometry stage, malformed/absent map data and live platform updates do not break Departures or another feed's map. Assert no additional provider requests across all feed types.

**Accept when** existing and new card contracts are simultaneously available from one configured journey for each feed, the endpoint returns only authorized revision-consistent data, maps work after a restart with existing persisted timetables, and failure of one feed does not block healthy maps or departures.

### F. Harness and release readiness

- Add one synthetic journey-map scenario for every feed in section 1 to the isolated harness, with a mixed-mode dashboard alongside the mode-specific examples. Include a branching multi-route bus journey, train platforms and a limited-stops pattern, a metro station, ferry wharves, shared-trunk light rail routes, distinct light rail networks and a missing-shape leg. The existing template sensors are layout fixtures and cannot exercise a real integration WebSocket command. Extend the harness with an isolated local fixture HTTP server (using `TFNSW_API_BASE_URL`) or equivalent real-integration fixture path, so a tester can configure each synthetic journey with a dummy key through the actual config flow. Serve separate feed-paired archive and realtime fixture endpoints for all seven feeds and scripted Trip Planner fixtures where appropriate. Keep fixtures and any overrides confined to the harness, separate from live setup. Use only synthetic GTFS/protobuf data, a pinned container image and no provider access.
- Document the steps for installing/updating the integration via Marketplace/HACS, confirming the automatically loaded card, choosing configured sensors across all supported feeds, and setting up the map and Departures cards side by side. Include single- and mixed-mode YAML examples and troubleshooting for missing integration/card module, geometry, schematic rail/ferry paths, old sensors and tile failures.
- Add reproducible frontend build/lint/test steps to CI and verify the bundled asset is up to date. Keep existing required Python, hassfest and HACS release checks and full commit SHA pins. If a new required check is introduced, update `scripts/release_gate.py` and its tests/workflow consistently with the existing release policy.
- Run the integrated acceptance matrix in section 8. Capture screenshots from the desktop and mobile harness, report dependency/API compatibility, and include a review of schema compatibility, permission handling, performance, error isolation and degradation states.

**Accept when** a user can follow the README from a clean harness setup to real configured synthetic sensors for all seven feeds feeding both cards, including a mixed-mode map, without a live API key, and the full validation matrix has passing evidence.

## 8. Validation and acceptance matrix

All runtime and test dependencies must be pinned, GitHub Actions use full commit SHAs, and the Python integration follows the existing complexity and coverage gates. Tests are synthetic and deterministic. A card screenshot alone does not prove schedule/geometry correctness.

| Scenario | Required result |
| --- | --- |
| Buses (550 and 625) | Both direct routes are shown from the selected origin to their actual destination stands. Same provider colour remains distinguishable. |
| Sydney Trains (all-stops and limited-stops patterns) | Both rail variants follow their clipped scheduled alignment, have distinct stops and platforms, and map departure occurrences correctly. Same-vehicle line changes preserve the full itinerary. |
| Sydney Metro (station parent and underground alignment) | The correct platform/station markers and ordered metro shape are shown in geographic projection. Parent fallback and missing underground geometry are explicit. |
| Sydney Ferries (grouped wharves) | Actual boarding and destination wharves map to the correct water alignment. An absent or ambiguous shape falls back to labelled schematic links and valid wharf markers. |
| Inner West Light Rail (L1) | The map displays only the selected segment of the correct feed's tram line, including intermediate stops. |
| CBD & South East Light Rail (shared trunk and branches) | Shared-track routes with different branches and stop patterns remain separately selectable and retain exact departure associations. |
| Parramatta Light Rail | Correct local-network route and stopping pattern, with a separate catalog and network identity from the other light rail feeds. |
| Same line, different shapes/stops; repeated trips | Distinct variants remain visible; repeated equivalent services collapse to one variant, with exact departure associations. |
| Origin midway through a trip | Geometry excludes its earlier/later route sections. |
| Loop, repeated stop, same-vehicle multiple legs | Correct travel order and clipping, no skipped continuation, reversed route or spurious connection. |
| No distance fields; absent or invalid shape | Ordered clipping when possible, otherwise explicit schematic paths, markers or missing-path state. Departure rows continue to load. |
| Grouped or retired destination stops | Show actual available arrival stands, platforms, wharves and bays; unavailable/missing paths are explicit and healthy journeys remain usable. |
| No upcoming trips, cancellation, realtime delay, live platform change, occupancy | Static routes remain visible. Departure cards and times retain their existing semantics; estimates and platform/occupancy details update without a geometry refetch or an invented marker movement. |
| Multiple configured sensors/feeds | All seven supported feeds can be configured together and shown on one map. Every journey's map builds from its own accepted feed archive; conflicting GTFS IDs, identical line names, and geographically overlapping paths remain scoped to their own journeys. No cross-feed trip association or implied transfer itinerary. |
| Unknown GTFS route type | `other` mode in the departure and map contracts; generic route icon and valid geometry from the configured feed remain available. |
| One slow or failed geometry stage amid healthy feeds | Optional geometry work is bounded; healthy feeds' sensors and map data remain responsive, and the failing route degrades with explicit status. |
| Refresh failure, new revision, warm restart, unload | Retain last valid matching catalog on required feed failure; reject stale work; restore from cached archive when fresh; no leaks or orphan maps. |
| Account/entity permission and malformed request | Authorized reader gets only that configured journey. Unauthorized, unknown or wrong-domain entities and invalid input cannot expose map or config data. |
| Frontend failure states | Old integration, missing entity/resource, pending geometry, malformed reply, version mismatch, tile outage and disconnected session receive usable feedback. |
| Map usability | Desktop/mobile, light/dark, keyboard/touch, mode filtering, individual route selections including overlapping routes, marker popovers, fit, theme, and stable viewport during realtime updates. |
| Payload and timing | Bounded geometry input/work/response and aggregate processing on an all-seven-feed setup, acceptable initial cost and memory on synthetic scale profiles, no increased API call count, no recurring clipping or geometry transfer on minute refresh. |

### Repository checks

Use the commands from [CONTRIBUTING.md](../CONTRIBUTING.md) and [the performance profiling guide](performance-profiling.md). The implemented frontend should document its own locked install and check commands (e.g. `npm ci`, build, lint, and browser/unit tests), and CI should compare the generated bundle against the checked-in resource. Run the Python suite on Python 3.14 and the supported-minimum smoke suite on Python 3.13.

```sh
ruff check --select C901 .
ruff check .
ruff format --check .
coverage run -m pytest
coverage report --include='custom_components/transportnsw_timetables/api.py,custom_components/transportnsw_timetables/departure*.py,custom_components/transportnsw_timetables/gtfs*.py,custom_components/transportnsw_timetables/platforms.py,custom_components/transportnsw_timetables/realtime*.py,custom_components/transportnsw_timetables/tfnsw_realtime.py' --fail-under=95
coverage report --fail-under=89
docker compose -f test-harness/compose.yaml config --quiet
```

HA 2025.3 smoke setup from `requirements_test_min_ha.txt` must also exercise automatic module registration, static file serving and the WebSocket command on configured bus and non-bus journeys, with the full seven-feed acceptance suite on current HA. Run GitHub Actions hassfest and HACS validation for the combined change. Follow the existing manual release workflow after review. For any subsequent live Home Assistant installation, use Marketplace/HACS, confirm the real upgraded sensors work, then add the new card alongside existing references.

## 9. Handoff and implementation decisions

At kickoff, the first-release behaviour and resource/API contract in sections 3–6 were used to coordinate A–F. The implementation proceeded in the shared checkout, with A, B and C started in parallel, then D and E, followed by F. The estimates/limits in section 4 remain subject to measurement and the integrated acceptance review. The remaining validation gaps are recorded at the top of this plan.

Each agent should return its package ID, base revision, changed files/interfaces, tests performed and results, measured costs where relevant, open questions, and any risks to dependent work. Maintain one authoritative contract fixture shared between backend API tests and frontend tests, with an explicit version. The lead should review compatibility and functional correctness before integrating packages, then run the combined acceptance matrix. Update this plan's status only when the relevant work and evidence are ready for review.

Implementation decisions:

- Deliver the map card within this integration repository, installed together with the backend. Choose a separate frontend repository only if independent distribution is a product requirement.
- Default to all direct variants from each accepted feed's timetable. Use the departure sensors to show current upcoming services, and let users focus on particular modes, journeys and variants through map/legend selection.
- Retain the existing journey configuration and the existing Departures v2 rows; add revisioned map metadata and an entity-authorized catalog command.
- Prefer official GTFS shapes clipped to the selected journey; use explicitly approximate scheduled-stop paths when shape information is missing or unreliable.
- Ship route alignments and departure details for all seven already supported feeds in the first release, with configurable basemap, intermediate stops and mixed-mode display. Live vehicle location is a separate feature, with its own data quality requirements.

## 10. Follow-up capabilities

The first release already includes the complete current feed registry. A future additional transport feed can use the same model when the integration gains its matching static and realtime endpoint definitions and validates that network's stop grouping and geometry.

If live vehicle markers are requested for any supported mode, the existing paired Realtime Vehicle Positions endpoint is already polled for occupancy. Extend the typed parser to capture valid latitude, longitude, vehicle/trip identity, service date and provider timestamp where those fields are actually present for that feed. Validate availability separately for buses, trains, metro, ferries and each light rail network, and preserve the existing optional endpoint/access behaviour. Resolve scheduled-service identity using the same conservative realtime matching rules scoped to that feed, require an unambiguous match and freshness window, and omit unreliable/stale coordinates. Keep geometry static and deliver positions as small dynamic map data; do not request another copy of the feed or fabricate positions by interpolating scheduled departures. Realtime detours and actual travelled paths would require separate provider evidence and are a distinct feature from static map geometry.
