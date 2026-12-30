# Transport NSW Timetables

[![Python checks](https://github.com/christophersjchow/ha-transportnsw-timetables/actions/workflows/quality.yaml/badge.svg?branch=main)](https://github.com/christophersjchow/ha-transportnsw-timetables/actions/workflows/quality.yaml)
[![Hassfest](https://github.com/christophersjchow/ha-transportnsw-timetables/actions/workflows/validate.yaml/badge.svg?branch=main)](https://github.com/christophersjchow/ha-transportnsw-timetables/actions/workflows/validate.yaml)
[![HACS](https://img.shields.io/badge/HACS-Custom%20integration-41BDF5.svg)](https://www.hacs.xyz/)
[![Sponsor](https://img.shields.io/badge/Sponsor-GitHub-EA4AAA?logo=githubsponsors)](https://github.com/sponsors/christophersjchow)

A Home Assistant custom integration for direct public transport trips in New South Wales. Add one TfNSW API key, then configure as many journeys as you need. Each journey selects its own transport feed, boarding stop, and destination place. One destination can cover multiple GTFS stop IDs, so route options that arrive at different stands or platforms can appear together.

The integration matches static GTFS timetables with GTFS Realtime updates and exposes one [Departures format](https://github.com/christophersjchow/departures-card/blob/main/docs/departures-format.md) sensor per journey. It shows direct services and does not calculate transfers.

## Supported feeds

- Sydney Trains
- Sydney Metro
- Buses
- Sydney Ferries
- Sydney Light Rail — Inner West
- Sydney Light Rail — CBD & South East
- Parramatta Light Rail

Choose the matching network for each journey. Sydney Light Rail is split into its Inner West (L1) and CBD & South East (L2/L3/LX) feeds; Parramatta Light Rail has its own feed.

All journeys on the same feed share one coordinator. It requests trip updates and vehicle positions once per minute for that feed, regardless of the number of journeys, and refreshes its cached static timetable every 24 hours. This halves realtime requests compared with the previous 30-second cadence; the trade-off is that displayed realtime data can be up to a minute old. Setup and runtime clients for the same provider and API key share request spacing to stay under TfNSW's five-per-second throttle, and simultaneous requests for one feed reuse the same download. A validated schedule fetched while configuring a journey is held briefly so first setup can reuse it without downloading the same feed again. Each feed's timetable remains cached separately in Home Assistant storage, and a changed API key is checked against TfNSW again. The last valid timetable remains available if a scheduled refresh fails.

During setup, each feed publishes scheduled departures as soon as its timetable is ready. Trip updates, occupancy and station platform data are fetched afterward and added as they arrive; failures in these optional endpoints leave scheduled departures available. Feeds load independently, so a stalled feed does not block a healthy one. If every configured feed lacks a usable timetable, Home Assistant retries setup; a credential rejection follows Home Assistant's reauthentication path.

If TfNSW rejects timetable access after a schedule has already been loaded, the integration keeps using that schedule and opens account reauthentication. HTTP 403 usually means the API key needs the corresponding TfNSW timetable product enabled for that network; the reauthentication form checks the replacement key against the affected feed.

Before replacing a cached timetable, the integration checks the required GTFS tables, headers, selected trip and route references, service calendar, and selected-stop times. It rejects duplicate table members and invalid ZIP streams. A stop row without a usable ID or name is skipped only when it is unrelated to configured journeys. Duplicate stop IDs are rejected across the full stops table because they make references ambiguous. Retired selected stop IDs are logged and exposed in the affected sensor's `unavailable_stop_ids` attribute, while other journeys on the feed keep updating.

**Archive size limits are explicitly deferred.** At runtime, the parser receives timetable bytes from the configured TfNSW timetable endpoint. It streams ZIP members and does not extract files to disk; CRC or truncation errors in parsed members reject the bundle before it can replace the cache. No compressed-byte or expanded-byte cap is configured yet. We will choose limits after measuring the largest legitimate provider feed. Until then, an unusually large or highly compressible archive can consume substantial memory and CPU while parsing; this resource-bound limitation remains.

The Trip Planner Departure API supplements platform assignments from the static timetable. GTFS station IDs are different from Trip Planner IDs, so the integration resolves each origin name through Stop Finder once per coordinator, then requests one station board per distinct origin every five minutes (up to 288 board requests per origin per day). It matches services by line and scheduled time. Bus feeds skip station-board lookups and bus stand values are omitted. Static platform data remains available when the live lookup has no match. Departure times and occupancy keep working if the API key lacks Trip Planner API access or the endpoint is unavailable.

The matching vehicle-position feeds are available for buses, Sydney Trains, Metro, ferries, and each supported light-rail network. The integration maps a vehicle's current occupancy to the Departures card's shared labels (empty, low, moderate, high, very_high, full, or unknown). Predictive departure occupancy and per-carriage values from trip updates take precedence when present, especially for trains. If TfNSW does not publish a matching vehicle or occupancy value, the integration omits occupancy rather than estimating it. Vehicle-position access is optional at runtime: if that endpoint rejects the key or is unavailable, departure times continue updating without current-vehicle occupancy.

Add the **Public Transport – Realtime Vehicle Positions** product to the TfNSW API key to receive current occupancy. At the one-minute update interval, using all seven supported feeds makes up to 20,160 realtime requests per day, plus daily schedule refreshes; the default Bronze allowance is 60,000 requests per day. Additional use of the same key also counts against that shared allowance.

The API key also needs access to TfNSW's Trip Planner Departure API to receive live station-board platforms.

## Requirements

- Home Assistant 2025.3 or later, for config subentries
- A TfNSW Open Data API key with timetable and realtime feed access. Trip Planner Departure API access is needed for live platform data, and vehicle-position access is needed for current-vehicle occupancy.

Create an API key in your [TfNSW Open Data Hub account](https://opendata.transport.nsw.gov.au/).

## Install and configure

1. In Home Assistant, open **Settings → Marketplace** and add christophersjchow/ha-transportnsw-timetables as a custom integration repository.
2. Install **Transport NSW Timetables** and restart Home Assistant.
3. Add the integration from **Settings → Devices & services**. Enter your API key and choose the feed for your first journey.
4. Search for and select an origin and destination place in that feed. If the timetable lists several stands, platforms, wharves, or bays for a place, they are grouped together. You can add an optional journey name, such as “To Parramatta Station”.
5. Open the integration entry and choose **Add journey** for every additional origin and destination. The saved API key is reused; select a feed separately for each journey.
6. Add the resulting sensors to the [Departures card](https://github.com/christophersjchow/departures-card).

The stop search matches names, stop codes, and GTFS IDs. It shows at most 100 matching stops at a time. The integration checks that the selected feed contains at least one scheduled service calling at the boarding stop and then at one of the selected destination's stops.

One journey is a boarding stop and destination place, not one route number. The destination can include multiple GTFS stop IDs when a station, bus interchange, or ferry location is listed as separate stands, platforms, or wharves. The sensor includes every direct service in that feed that reaches any of those stops. For example, buses 550 and 625 from stop `211847` to Parramatta Station can appear together even when the timetable assigns them different stands. The same matching works for other transport modes. It does not plan transfers between routes.

## Sensors

Each configured journey creates a timestamp sensor with:

- departures_version: 2
- Boarding stop and destination place IDs, attribution, and journey name
- An ordered list of matching direct trips, with line, mode, trip origin, destination, scheduled and estimated departure times, platform, line colour, delay, cancellation, and occupancy when available
- Scheduled and estimated destination arrival times as additional attributes on each trip

The sensor's unique ID stays tied to its configured journey when the display name changes. Each sensor belongs to its journey subentry, so removing a journey also removes its sensor and device.

## Existing station-board entries

Updating from the earlier station-board version keeps the saved API key but removes the old stop selection. Add journeys to the migrated account after the update; the old station boards do not contain a destination and cannot be converted automatically.

## Development

Install Python 3.14, then set up a virtual environment and run:

    python -m pip install -r requirements_test.txt
    ruff check .
    ruff format --check .
    coverage run -m pytest
    coverage report

A repeatable Home Assistant and dashboard fixture harness lives in [test-harness](test-harness/README.md). GitHub Actions also runs Python checks, Home Assistant hassfest, HACS validation, and Compose validation.

## Releases

Releases are created only when a maintainer manually runs **Actions → Release** on main. The workflow reads the integration version from manifest.json, creates the matching vX.Y.Z tag, and generates GitHub release notes.

## Attribution

Data is provided by Transport for NSW under its Open Data terms. This project is independent and is not endorsed by Transport for NSW. The integration includes the required source attribution on its sensors.

## Support the project

If this integration is useful to you, you can [sponsor its maintainer on GitHub](https://github.com/sponsors/christophersjchow).

## Contributing

Bug reports, documentation improvements, and pull requests are welcome. Read [CONTRIBUTING.md](CONTRIBUTING.md) for the development setup, checks, and pull request guidance.
