# Transport NSW Timetables

[![Python checks](https://github.com/christophersjchow/ha-transportnsw-timetables/actions/workflows/quality.yaml/badge.svg?branch=main)](https://github.com/christophersjchow/ha-transportnsw-timetables/actions/workflows/quality.yaml)
[![Hassfest](https://github.com/christophersjchow/ha-transportnsw-timetables/actions/workflows/validate.yaml/badge.svg?branch=main)](https://github.com/christophersjchow/ha-transportnsw-timetables/actions/workflows/validate.yaml)
[![HACS](https://img.shields.io/badge/HACS-Custom%20integration-41BDF5.svg)](https://www.hacs.xyz/)
[![Sponsor](https://img.shields.io/badge/Sponsor-GitHub-EA4AAA?logo=githubsponsors)](https://github.com/sponsors/christophersjchow)

A Home Assistant integration for upcoming public transport trips in New South Wales. Add a TfNSW API key, choose an origin and destination, and show the resulting departures in the [Departures card](https://github.com/christophersjchow/departures-card).

Journeys show direct services only; they do not plan transfers. A destination can include multiple stops, so services arriving at different stands or platforms can appear together.

## Supported services

- Sydney Trains
- Sydney Metro
- Buses
- Sydney Ferries
- Sydney Light Rail: Inner West (L1)
- Sydney Light Rail: CBD & South East (L2/L3/LX)
- Parramatta Light Rail

## Requirements

- Home Assistant 2025.3 or later.
- A [TfNSW Open Data Hub API key](https://opendata.transport.nsw.gov.au/).

Timetable access is required. Trip Planner Departure API access enables live platform information, and Realtime Vehicle Positions access enables current vehicle occupancy. See [data and integration details](docs/integration-details.md) for feed behavior and API usage.

## Install and configure

1. In Home Assistant, open **Settings → Marketplace** and add `christophersjchow/ha-transportnsw-timetables` as a custom integration repository.
2. Install **Transport NSW Timetables** and restart Home Assistant.
3. Add the integration from **Settings → Devices & services** and enter your API key.
4. Choose a transport feed, then select an origin and destination. Add an optional journey name such as “To Parramatta Station”.
5. Add more journeys from the integration entry as needed, then add their sensors to the Departures card.

Stop search matches names, stop codes, and GTFS IDs. The integration checks that the selected feed has a direct service from the chosen origin to the destination.

## Sensors

Each journey creates a timestamp sensor containing upcoming direct trips in the shared [Departures format](https://github.com/christophersjchow/departures-card/blob/main/docs/departures-format.md). Trip details can include scheduled and estimated times, platform, delay, cancellation, and occupancy when TfNSW provides them. See [data and integration details](docs/integration-details.md) for the sensor attributes and optional data sources.

### Upgrading from the station-board version

The saved API key is retained, but old station-board selections cannot be converted because they have no destination. Add journeys to the migrated integration after updating.

## Project information

- [Data and integration details](docs/integration-details.md)
- [Contributing and development](CONTRIBUTING.md)
- [Test harness](test-harness/README.md)

Data is provided by Transport for NSW under its Open Data terms. This project is independent and is not endorsed by Transport for NSW; the integration includes source attribution on its sensors.

If this integration is useful to you, you can [sponsor its maintainer on GitHub](https://github.com/sponsors/christophersjchow).
