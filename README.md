# Transport NSW Timetables

[![Python checks](https://github.com/christophersjchow/ha-transportnsw-timetables/actions/workflows/quality.yaml/badge.svg?branch=main)](https://github.com/christophersjchow/ha-transportnsw-timetables/actions/workflows/quality.yaml)
[![Hassfest](https://github.com/christophersjchow/ha-transportnsw-timetables/actions/workflows/validate.yaml/badge.svg?branch=main)](https://github.com/christophersjchow/ha-transportnsw-timetables/actions/workflows/validate.yaml)
[![HACS](https://img.shields.io/badge/HACS-Custom%20integration-41BDF5.svg)](https://www.hacs.xyz/)
[![Sponsor](https://img.shields.io/badge/Sponsor-GitHub-EA4AAA?logo=githubsponsors)](https://github.com/sponsors/christophersjchow)

A Home Assistant custom integration for Transport for NSW departure boards. It reads a mode-specific GTFS timetable, matches it with that feed's GTFS Realtime trip updates, and exposes one [Departures format](https://github.com/christophersjchow/departures-card/blob/main/docs/departures-format.md) sensor per stop.

It is built around stops and their service lines. Each sensor lists the upcoming lines leaving one stop; it does not plan journeys.

## Supported feeds

- Sydney Trains
- Sydney Metro
- Buses
- Sydney Ferries
- Sydney Light Rail — Inner West
- Sydney Light Rail — CBD & South East
- Parramatta Light Rail

Sydney Light Rail is split into its Inner West (L1) and CBD & South East (L2/L3/LX) feeds. Add a separate integration entry for each network you want to monitor. Each selector choice uses its matching timetable and realtime endpoints; the timetable is parsed once per feed entry and persisted with Home Assistant's storage helper. It refreshes every 24 hours; realtime trip updates refresh every 30 seconds. The latest cached timetable is used if a scheduled refresh fails.

TfNSW publishes realtime data about every 15 seconds and static schedules daily. A 30-second poll keeps requests modest while giving boards fresh estimates. Each configured mode entry makes one realtime request per interval, regardless of how many stops are selected in it. For the feed endpoints and update guidance, see [TfNSW API documentation](https://opendata.transport.nsw.gov.au/developers/documentation) and its [FAQ](https://opendata.transport.nsw.gov.au/faqs).

Sydney Trains feeds can provide predictive occupancy at the stop, including per-carriage values. The integration maps TfNSW's 0–6 statuses to the Departures card's shared labels (`empty`, `low`, `moderate`, `high`, `very_high`, `full`, or `unknown`). Per-carriage values use typed `occupancy_breakdowns`; occupancy is omitted when TfNSW does not provide it.

## Requirements

- Home Assistant 2024.10 or later
- A TfNSW Open Data API key with access to the Public Transport timetable and realtime feeds

Create an API key in your [TfNSW Open Data Hub account](https://opendata.transport.nsw.gov.au/).

## Install

1. In Home Assistant, open **Settings → Marketplace** and add christophersjchow/ha-transportnsw-timetables as a custom integration repository.
2. Install **Transport NSW Timetables** and restart Home Assistant.
3. Add the integration from **Settings → Devices & services**.
4. Choose a feed, enter the API key, then search for and select one or more stops. Search again to add stops from another area.
5. Add the resulting sensors to the [Departures card](https://github.com/christophersjchow/departures-card).

For a bus feed with many stops, search by name, stop code, or GTFS stop ID; the form only displays the matching results.

## Sensors

For each selected stop, the integration creates a timestamp sensor with:

- departures_version: 2
- stop_name, stop_id, stop_code, and attribution
- An ordered departures list with line, mode, headsign, scheduled and estimated times, platform, line colour, delays, cancellations, and occupancy when available

A station board includes its child platforms. Entity IDs use the feed and GTFS stop ID as their unique identifier, so renaming a display name does not change the board's identity.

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
