# Contributing

Thanks for helping improve Transport NSW Timetables. Bug fixes, new feed support, documentation updates, and test improvements are welcome.

## Before you start

- Check existing issues and pull requests to avoid duplicating work.
- For a significant change, open an issue first to discuss the approach.
- Keep changes focused and explain the user problem they solve.

## Development setup

Use Python 3.14 and a virtual environment:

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
