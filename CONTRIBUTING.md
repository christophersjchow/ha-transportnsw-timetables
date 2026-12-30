# Contributing

Thanks for helping improve Transport NSW Timetables. Bug fixes, new feed support, documentation updates, and test improvements are welcome.

## Before you start

- Check existing issues and pull requests to avoid duplicating work.
- For a significant change, open an issue first to discuss the approach.
- Keep changes focused and explain the user problem they solve.

## Development setup

The integration supports Python 3.13 and later, matching the Home Assistant 2025.3 minimum. CI runs the full test and coverage suite on Python 3.14, then runs config-flow and subentry-setup smoke tests on Python 3.13 with the minimum-only legacy package `pytest-homeassistant-custom-component==0.13.221`. That package targets Home Assistant 2025.3.0 and pins pytest 8.3.4; the full suite continues to use the current `pytest-homeassistant` package.

Use Python 3.14 for the full development suite:

```sh
python -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements_test.txt
```

Run the checks before opening a pull request:

```sh
ruff check --select C901 .
ruff check .
ruff format --check .
coverage run -m pytest
coverage report --include='custom_components/transportnsw_timetables/api.py,custom_components/transportnsw_timetables/departure*.py,custom_components/transportnsw_timetables/gtfs*.py,custom_components/transportnsw_timetables/platforms.py,custom_components/transportnsw_timetables/realtime*.py,custom_components/transportnsw_timetables/tfnsw_realtime.py' --fail-under=95
coverage report --fail-under=89
docker compose -f test-harness/compose.yaml config --quiet
```

The first coverage report keeps parser, projection and client modules at 95% or higher.
The second report covers every integration runtime module and enforces the
current 89% full-package baseline. The profiling guide includes a separate
offline command for performance measurements.

Ruff's C901 rule keeps function cyclomatic complexity at 10 or below. A few
existing functions have narrow, documented `# noqa: C901` baseline exceptions;
remove each exception when its function is refactored. Do not add module-wide
complexity ignores or use an exception for new code.

The tests use synthetic GTFS archives and protobuf messages. They do not need a TfNSW API key or network access. The test harness has its own [setup guide](test-harness/README.md).

To verify the minimum supported runtime locally, create a Python 3.13 environment and install `requirements_test_min_ha.txt`, then run:

```sh
python -m pytest -q \
  tests/test_config_flow.py::test_flow_compiles_search_once_and_checks_routes_in_executor \
  tests/test_integration.py::test_setup_entry_creates_direct_journey_sensor \
  tests/test_integration.py::test_auth_failed_feed_starts_reauth_while_healthy_feed_loads
```

This smoke check imports the integration, executes a config flow, and sets up a real Home Assistant config entry with a journey subentry and sensor using synthetic data. It makes no provider requests.

## Implementation guidance

- Add new transport feeds through the shared feed definitions. Include the matching official schedule and realtime paths, and endpoint tests for both.
- Keep the feed selection and stop search in the integration. Sensors should expose the generic [Departures format](https://github.com/christophersjchow/departures-card/blob/main/docs/departures-format.md).
- Map Transport for NSW fields to that shared format at the integration boundary; avoid adding TfNSW-specific rendering behavior to the card.
- Keep tests offline and deterministic. Never commit API keys, credentials, personal data, or real `.env` files.
- When changing Home Assistant setup or config flow text, keep `strings.json` and `translations/en.json` in sync.

## Pull requests

1. Create a focused branch from `main` and use a Conventional Commit title, such as `feat: add Sydney light rail feeds` or `fix: handle missing trip updates`.
2. Describe the user-visible change and note any feed/API behavior that matters.
3. Include relevant test and validation output. GitHub Actions runs the Python checks, Home Assistant and HACS validation, and Compose configuration validation.
4. Keep the pull request free of unrelated formatting changes and secrets.

The maintainer will review changes before merging. Releases are triggered manually by the maintainer after changes are merged.
