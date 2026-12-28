# Contributing

## Local checks

Use Python 3.14 and a virtual environment:

    python -m venv .venv
    source .venv/bin/activate
    python -m pip install -r requirements_test.txt
    ruff check .
    ruff format --check .
    coverage run -m pytest
    coverage report
    docker compose -f test-harness/compose.yaml config --quiet

Tests use a synthetic GTFS archive and protobuf messages. They do not need a TfNSW API key or network access.

## Design notes

The config flow stores one matching feed and a set of stops. Each sensor lists all upcoming services for its stop. Static GTFS data is retained through Home Assistant's storage helper, while realtime trip updates are polled every 30 seconds.

Keep the card contract generic: map TfNSW values into the Departures format at the integration boundary. Do not add Transport NSW-specific rendering logic to the card.

## Pull requests

Use Conventional Commit titles, explain user-visible changes, and include the output of relevant checks. Do not include secrets or unredacted feed credentials.
