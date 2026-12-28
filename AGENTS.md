# Agent instructions

This repository is a Home Assistant custom integration for Transport for NSW. Keep changes aligned with the stop-based Departures format.

## Commit messages

Use Conventional Commits for all new commit messages (for example, `fix(gtfs): reject invalid times`).

## Code

- Keep the API client, feed definitions, timetable parser, realtime parser, and Home Assistant wrappers as separate responsibilities.
- Never log API keys, request headers, or full config-entry data.
- Use Home Assistant's shared HTTP session and storage helper; do not read or edit .storage files directly.
- Keep static schedule and realtime endpoints paired for the same TfNSW feed. Do not mix the complete timetable bundle with a realtime feed.
- Treat provider data as untrusted. Validate archives, timestamps, identifiers, and protobuf payloads.
- Preserve unknown modes or occupancy values safely; do not invent live data that the feed omits.
- Keep feed refresh intervals deliberate and documented.
- Pin runtime and test dependencies. Pin GitHub Actions to full commit SHAs.

## Tests and validation

- Add parser tests using small synthetic GTFS bundles; never commit an API key or private live feed data.
- Keep pure parsing and API code close to full branch coverage.
- Run ruff check ., ruff format --check ., and coverage run -m pytest.
- Validate the integration with hassfest and HACS validation.
- Validate the test harness with docker compose -f test-harness/compose.yaml config --quiet.

## Changes to live Home Assistant

- Do not edit Home Assistant's generated .storage files.
- Install the custom component through the Home Assistant Marketplace/HACS flow.
- Test the new sensor before changing dashboard references.
