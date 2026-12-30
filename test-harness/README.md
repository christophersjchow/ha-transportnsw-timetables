# Home Assistant harness

This runs an isolated Home Assistant container with synthetic Departures sensors for trains, metro, buses, ferries and light rail. The examples include delays, an eight-car train, carriage occupancy, ferry decks, multiple trips, and routes 550 and 625 departing the same stop for Parramatta. These template sensors are UI fixtures; they are not entities created by the integration or values read from Transport for NSW. The ferry-deck occupancy example is illustrative only and does not represent a supported provider field. The integration source is mounted read-only so source changes can be loaded by restarting this test container.

The synthetic sensors let you check card layout without sending live requests or storing an API key. The repository's pytest suite separately loads the real integration inside Home Assistant's test fixtures and checks config flow, schedule parsing and realtime handling.

## Start

Run Docker Compose with test-harness/compose.yaml and open http://localhost:8124. Complete the local Home Assistant onboarding.

Install the Departures card from the Marketplace in this test instance, then add its resource if it is not added automatically:

    /hacsfiles/departures-card/departures-card.js

Open the **Transport test** dashboard. It has one card per mode and eight-carriage train and illustrative ferry-deck examples.

The integration is already available from its mounted source at `/config/custom_components/transportnsw_timetables`. To load source edits, restart the Home Assistant container. If you choose to add the integration in this harness, open **Settings → Devices & services → Add integration** and select **Transport NSW Timetables**; do not install the integration from the Marketplace. This interactive setup requires a TfNSW API key and makes live provider requests. The Departures card is separate and can be installed from the Marketplace as described above. The offline pytest fixtures documented below make no provider requests.

## Offline integration checks

The pytest fixtures exercise Home Assistant setup with synthetic GTFS, realtime and board responses. They do not call Transport for NSW and need no API key. From the repository root, run the complete config flow, subentry setup and sensor contract check:

```sh
python -m pytest -q tests/test_integration.py::test_config_flow_reuses_one_key_for_multiple_mode_journeys
```

To reproduce a warm restart with the last valid timetable and recovery from a partial provider outage, run:

```sh
python -m pytest -q \
  tests/test_schedule_cache_validation.py::test_failed_refresh_and_restart_keep_the_last_valid_timetable \
  tests/test_integration.py::test_trip_update_access_failure_keeps_scheduled_departures
```

The first test saves a synthetic timetable, fails a refresh, and verifies the saved timetable survives setup again. The second verifies scheduled departures remain available when the optional trip update endpoint fails. The Compose dashboard itself remains a card-layout fixture; these pytest commands exercise the integration.

## Stop

Run docker compose down from test-harness.

This harness uses a separate Home Assistant config in this directory. It does not mount or modify the production Home Assistant configuration.
