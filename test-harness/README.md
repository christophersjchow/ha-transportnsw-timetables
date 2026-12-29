# Home Assistant harness

This runs an isolated Home Assistant container with synthetic Departures sensors for trains, metro, buses, ferries and light rail. The examples include delays, an eight-car train, carriage occupancy, ferry decks, multiple trips, and routes 550 and 625 departing the same stop for Parramatta. The integration source is mounted read-only so changes can be loaded by restarting this test container.

The synthetic sensors let you check card layout without sending live requests or storing an API key. The repository's pytest suite separately loads the real integration inside Home Assistant's test fixtures and checks config flow, schedule parsing and realtime handling.

## Start

Run docker compose with test-harness/compose.yaml and open http://localhost:8124. Complete the local Home Assistant onboarding.

Install the Departures card from the Marketplace in this test instance, then add its resource if it is not added automatically:

    /hacsfiles/departures-card/departures-card.js

Open the **Transport test** dashboard. It has one card per mode and eight-carriage train and ferry deck examples.

To try the live integration in this isolated instance, add its repository in the Marketplace, install it, restart the container, then add a feed through **Settings → Devices & services** using your own TfNSW API key. The synthetic boards can stay in place while you compare the live boards.

## Stop

Run docker compose down from test-harness.

This harness uses a separate Home Assistant config in this directory. It does not mount or modify the production Home Assistant configuration.
