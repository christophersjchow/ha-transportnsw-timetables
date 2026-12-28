# Transport NSW Timetables

A Home Assistant integration for live departure boards at Transport NSW stops and stations. The first implementation covers Sydney Trains and is built around stations, routes and individual services. It does not plan origin-to-destination journeys.

## First implementation

- Downloads the Sydney Trains GTFS timetable and keeps the selected station data in memory for 24 hours.
- Polls the matching GTFS Realtime trip-updates feed every 30 seconds and overlays estimates, skipped stops and cancellations.
- Lets you select one or more stations during setup, then change the selection in the integration options.
- Creates one departures-format sensor per station, with every route at that station in time order. The [Departures card](https://github.com/christophersjchow/departures-card) can display those sensors.
- Keeps the TfNSW HTTP client and feed parsing inside this integration for now. A separate Python library can be extracted if another project needs the same client.

The static feed is downloaded again after a Home Assistant restart. Persistent caching and other feed families are follow-up work.

## Requirements

- Home Assistant 2024.1 or later
- A TfNSW Open Data API key. Create one in your [Open Data Hub account](https://opendata.transport.nsw.gov.au/).

## Install

This repository is structured as a HACS custom integration. Add it as a custom integration repository in HACS, install Transport NSW Timetables, and restart Home Assistant.

Then open **Settings → Devices & services → Add integration**, search for **Transport NSW Timetables**, enter your API key, and choose the stations to create boards for.

## Data and refreshes

The integration pairs the Sydney Trains schedule endpoint with its corresponding realtime trip-updates endpoint. TfNSW publishes schedule data overnight and recommends refreshing realtime feeds every 15 seconds. This integration polls every 30 seconds to keep API use modest and align with the Departures source format guidance.

Schedule and realtime service identifiers must match. Do not substitute the all-services GTFS bundle for a mode-specific realtime timetable without applying TfNSW's agency mapping rules.

## Development status

This is an early implementation. It currently covers Sydney Trains station boards. Other modes, persistent schedule caching, service alerts, occupancy and vehicle positions are not implemented yet.

TfNSW data is provided under the terms of its Open Data program. Source attribution is included on each sensor.
