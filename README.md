# Transport NSW Timetables

[![Python checks](https://github.com/christophersjchow/ha-transportnsw-timetables/actions/workflows/quality.yaml/badge.svg?branch=main)](https://github.com/christophersjchow/ha-transportnsw-timetables/actions/workflows/quality.yaml)
[![Hassfest](https://github.com/christophersjchow/ha-transportnsw-timetables/actions/workflows/validate.yaml/badge.svg?branch=main)](https://github.com/christophersjchow/ha-transportnsw-timetables/actions/workflows/validate.yaml)
[![HACS](https://img.shields.io/badge/HACS-Custom%20integration-41BDF5.svg)](https://www.hacs.xyz/)
[![Sponsor](https://img.shields.io/badge/Sponsor-GitHub-EA4AAA?logo=githubsponsors)](https://github.com/sponsors/christophersjchow)

A Home Assistant integration for upcoming public transport trips in New South Wales. Add a TfNSW API key, choose an origin and destination, and show the resulting departures in the [Departures card](https://github.com/jesmak/departures-card).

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
5. Add more journeys from the integration entry as needed, then add their sensors to the Departures card or Journey Map card.

Stop search matches names, stop codes, and GTFS IDs. The integration checks that the selected feed has a direct service from the chosen origin to the destination.

## Sensors

Each journey creates a timestamp sensor containing upcoming direct trips in the shared [Departures format](https://github.com/jesmak/departures-card/blob/main/docs/departures-format.md). Trip details can include scheduled and estimated times, platform, delay, cancellation, and occupancy when TfNSW provides them. See [data and integration details](docs/integration-details.md) for the sensor attributes and optional data sources.

## Journey Map card

The integration also provides a map card for configured journeys on buses, Sydney Trains, Sydney Metro, Sydney Ferries, Inner West Light Rail, CBD & South East Light Rail, and Parramatta Light Rail. It reads the same journey sensors as the Departures card, so both cards can stay on the dashboard together. The map displays scheduled route geometry and upcoming departures; it does not track vehicle locations or plan transfers.

The card module is bundled with the integration and loads while an integration entry is active. After installing or updating the integration through Marketplace/HACS, restart Home Assistant. No separate card installation or Lovelace resource entry is needed.

Add one or more configured journey sensor IDs in a Lovelace card:

```yaml
type: custom:transportnsw-journey-map-card
title: My bus trip
entities:
  - sensor.to_parramatta_departures
height: 400
show_intermediate_stops: true
```

The same card can combine journeys from different feeds:

```yaml
type: custom:transportnsw-journey-map-card
title: Getting around Sydney
entities:
  - sensor.to_parramatta_departures
  - sensor.epping_to_central_departures
  - sensor.metro_to_chatswood_departures
  - sensor.circular_quay_to_manly_departures
  - sensor.parramatta_light_rail_departures
height: 460
show_intermediate_stops: true
```

The entity names above are examples; use the IDs Home Assistant assigned to your journey sensors. The visual editor can select supported Transport NSW journey sensors. Mode filters, route selection, pan, zoom, and **Fit routes** work across the selected journeys. When GTFS does not include a usable shape, the card can show a dashed approximate path between known scheduled stop locations; it labels missing route geometry when there is not enough location data to draw a path.

The default basemap uses OpenStreetMap raster tiles in the browser and displays its attribution. Set `basemap: false` for a route-only view, or set `tile_url`, `tile_attribution`, and optionally `tile_attribution_url` to use a tile service whose terms permit your use.

For setup and troubleshooting, see [the test harness guide](test-harness/README.md) and [data and integration details](docs/integration-details.md).

### Upgrading from the station-board version

The saved API key is retained, but old station-board selections cannot be converted because they have no destination. Add journeys to the migrated integration after updating.

## Project information

- [Data and integration details](docs/integration-details.md)
- [Contributing and development](CONTRIBUTING.md)
- [Test harness](test-harness/README.md)

Data is provided by Transport for NSW under its Open Data terms. This project is independent and is not endorsed by Transport for NSW; the integration includes source attribution on its sensors.

If this integration is useful to you, you can [sponsor its maintainer on GitHub](https://github.com/sponsors/christophersjchow).
