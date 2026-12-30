# Transport NSW Timetables review and implementation plan

Reviewed 30 December 2026 against [7bb2d8f](https://github.com/christophersjchow/ha-transportnsw-timetables/tree/7bb2d8f83f9fb644a5af06f8e08362015ea1c226). Paths to Python modules below are relative to `custom_components/transportnsw_timetables/`. Line numbers refer to that revision. Implementation status is tracked below; tasks remain open until their PRs are merged.

**Start with A, B and C in separate worktrees.** A protects existing behaviour and measures costs. B prevents a broken download from replacing working data. C removes the largest measured source of repeated computation. The other tasks build on these changes. Each agent should take one ID, read its dependencies, reproduce the issue at the public interface, and return a focused diff with evidence. Recheck the cited code if the base has advanced.

## Implementation status

The following work is implemented in the current proposed stack. Every listed PR is still open; none is marked merged.

- **K · GTFS decomposition:** implemented across stacked PRs #15–#18 (open).
- **I · Profiled optimisations:** implemented in PR #19 (open).
- **I2 · Remove unused retained stop options:** implemented in PR #20 (open).
- **J · Minimum-version compatibility, harness and release checks:** implemented in PR #21 (open), stacked after PR #20.

## What to preserve

- One account per API key, one coordinator per feed, one sensor per journey subentry. Keep stable entity identity, stored journey fields, migration from version 1, and the existing seven feed definitions.
- Direct journeys can use different lines, grouped destination stands and same-vehicle continuations. Keep the selected boarding stop as `origin`, the configured destination as the current `headsign`, and the optional journey name. No transfer planning.
- Preserve the [Departures v2 interface](https://github.com/christophersjchow/departures-card/blob/49b5f0b45979dba395f73b2b49c5318bae868151/docs/departures-format.md), stable row IDs, time zone offsets, order by estimate then ID, 30-row cap, and timestamp of the first non-cancelled service. Document the local headsign convention, as the card spec recommends the vehicle headsign. Keep extra arrival fields, attribution and omission of unknown live values.
- Keep the shared HA session, HA Store, the private protobuf descriptor pool, and concurrent feed startup. Preserve the existing 60 s realtime, 5 min station board and 24 h timetable cadences, plus retry windows. No additional polling to improve latency.
- Use synthetic data and the isolated harness. No production updates, real keys, live feeds, direct `.storage` edits, release or tag operations are needed for this work.

## Standards review

1. **High · Cache integrity (B).** AGENTS.md requires archive and timestamp validation. `gtfs.py:120–130,328–354,480–527` silently treats missing members as empty iterators. A ZIP containing the selected stops but no stop times can be accepted and persisted at `coordinator.py:123–138`. Bad time strings can survive until rendering. A naive cached timestamp can reach subtraction against an aware time at `coordinator.py:98–117`.
2. **Medium · Unknown modes (B).** Missing route types become bus at `gtfs.py:473`. This can strip a platform in `departure_boards.py:199–218`. AGENTS.md requires safe handling of unknown modes.
3. **High · Performance and separation of responsibilities (C, D, G, H).** `GtfsSchedule` builds an archive index, follows trip blocks, applies live data and constructs card dictionaries. `config_flow.py:345–357,484–500` groups stops and checks connectivity on the event loop. `coordinator.py:85–226` mixes storage, retry policy, I/O, queries and presentation. These are design findings. The measured repeated work below justifies specific changes.
4. **High · Test visibility (A, J).** The existing 129-test run passed, but its 96% branch-inclusive report only measured `api.py`, `departure_boards.py`, `gtfs.py` and `tfnsw_realtime.py` (`pyproject.toml:15–26`). Setup, flows, coordinator and sensors have some tests but no coverage measurement. `tests/test_integration.py:349–370` expects departures without setting a date, while the weekly service fixture expires on 31 January 2027.

## Behaviour review against the README

1. **High · Availability (B, F).** README lines 24–28 promise a last valid schedule and optional enrichment. The current first refresh awaits vehicle positions (120 s request timeout), then may await Stop Finder and a board (20 s each). A single slow feed delays sensor creation for all feeds. A required failure cancels peers, and `__init__.py:84–93` propagates just the first grouped error. These are possible waits, not measured startup times.
2. **High · Matching the right trip (E).** `gtfs.py:635–675,938–997` looks up undated updates on each of three service days. A daily trip can receive one absolute timestamp, cancellation or carriage prediction multiple times. Stop updates use only stop ID, so later calls at the same stop overwrite earlier ones. The undated vehicle fallback has a separate date guard. README line 28 promises matching occupancy.
3. **Medium · Shared limits (D).** README line 24 describes spacing per key. Runtime clients share a limiter, but `config_flow.py:154–172` creates another client with its own limiter. An add-journey flow can overlap polling. A successful initial wizard also has no handoff of its downloaded ZIP to first setup.
4. **Medium · Runtime and harness (J).** `hacs.json` and the README advertise HA 2025.3, whose supported Python minimum is 3.13. The full suite previously ran only on Python 3.14 and HA 2026.12.3; three unparenthesized multi-exception handlers in `matching.py`, `realtime_parser.py` and `departure_boards.py` were Python 3.14-only. The harness README directed users to install the integration from the Marketplace even though its source is mounted read-only. Its template sensors exercise card layout independently of the integration.

## Performance evidence and reproduction

Local profile on arm64 macOS, Python 3.14.10, run 30 December 2026 with `python -m tests.profile_offline`. Static timings are medians of three `perf_counter` samples; peak traced memory and loop delay are measured separately. Synthetic input, no live provider traffic. These measurements compare algorithm costs and cannot estimate a real installation's startup duration. See `docs/performance-profiling.md` for the current snapshot and lifecycle request counts.

| Trips per route | Parse ZIP | Query one journey | Event-loop delay |
| ---: | ---: | ---: | ---: |
| 100 | 2.125 | 1.748 | 0.151 |
| 500 | 9.858 | 7.820 | 4.022 |
| 1,000 | 19.533 | 15.418 | 11.180 |

- The `tests.profile_offline` profile uses synthetic deflated ZIPs, one bus route and 100, 500 or 1,000 trips, selected stops O/M/D, and a fixed 09:00 Sydney service time. Query median is measured after parsing and each query returns up to 30 rows. Peak traced memory and maximum event-loop delay are also printed. See `docs/performance-profiling.md` for the exact command and a separate lifecycle profile.
- Separate stop search profile used names `Example {i // 2}, Stand {i % 2}`, string ID i, no parents, query `example 456`, limit 100. Search plus grouping took 25.01 ms at 10,000 stops and 130.95 ms at 50,000. The wizard runs both synchronously. No live feed sizes are assumed.
- The earlier `_destination_time` sort finding predates the sequence-ordered matching implementation. In the current profile, query median grows 1.97× from 500 to 1,000 trips. Treat comparisons with earlier timings as non-equivalent because the fixtures and measurement method changed. Two passes over trips and stop times during parsing remain measured work; preserve block discovery unless a same-fixture comparison justifies changing them.

## Proposed interfaces

| Caller | Interface | Responsibility behind the interface |
| --- | --- | --- |
| Wizard and runtime | `await schedules.acquire(feed, credentials)` | Obtain a validated archive revision. Share downloads and request spacing. Keep credentials internal to the client. |
| Wizard and coordinator | `schedule.match(origin, destination_ids)` | Find ordered boarding and alighting occurrences once. Both callers use the same direct-service rules. |
| Feed refresh | `project(matches, now, updates, positions)` | Resolve service days and live events into typed, ordered departures. Pass the clock explicitly. |
| HA sensor | `to_departures_v2(snapshot)` | Produce stable attributes and optional fields, leaving the sensor to expose the timestamp and HA identity. |

Names are illustrative. Keep pure code callable without HA. Use an injected client for provider I/O, a controllable clock for retry decisions, and the real HA fixtures for lifecycle and storage behaviour.

## Work order and ownership

| Wave | Ready work | Coordination |
| --- | --- | --- |
| 1 | A test infrastructure, B safe validation, C matching index | B owns archive reading and validation in `gtfs.py`. C owns query methods and a new matching module. Use separate test files. Merge A, B, C in that order. |
| 2 | D shared acquisition after A+B, E realtime after A+C, G wizard after A+C | D owns client creation, storage and runtime wiring. G owns wizard navigation and search. D and G agree on a feed-loading function before touching `config_flow.py`. Land D before G wires it in. |
| 3 | F independent refresh after D, H typed output after C+E | H owns the formatter and sensor. F owns task lifetime and the coordinator. Agree on the result shape first. H wires its result into the coordinator after F lands. |
| 4 | K split the remaining GTFS responsibilities after G+H | Keep the compatibility facade while moving archive loading, schedule time, and realtime decoding into focused pure modules. Record complexity scores before and after each extraction. |
| 5 | I targeted optimisations after F+G+H+K, J final checks after I | J can investigate compatibility earlier. Rebase and rerun the entire matrix on the combined changes. |

Work in small commits. Each owner supplies tests for their behaviour, updates affected docs, and records assumptions, before/after evidence and remaining risk. Keep the plan file under one owner's control to avoid concurrent checklist edits.

### [ ] A · Make regressions observable

**Own** `tests/helpers.py`, new fixture and benchmark files, `pyproject.toml`, coverage steps in `.github/workflows/quality.yaml` and the two brittle integration tests.

- Fix the calendar dependency in `test_vehicle_position_failure_does_not_hide_departures`. Use a fixed service clock and a separate monotonic clock for waits. Replace the 250 ms scheduling assumption in the startup test with explicit start/release events and a generous deadlock guard. Release and await all tasks in cleanup.
- Introduce a small scripted feed client with requested feed, endpoint, counts, response gates and errors. Use real synthetic ZIP, protobuf and board bytes. Keep a real HA setup test and a small number of end-to-end flow tests. Move route decisions and retry scenarios to faster tests that do not patch private methods.
- Measure the whole package, including newly extracted modules. Keep the current ≥95% aggregate gate for the parser and client group, track moved code, and publish a separate full report. Record its initial value and prevent regression before raising that gate incrementally. Do not present the four-module number as integration-wide coverage.
- Provide one documented offline profiling command covering the table above, four journeys on three feeds, repeated stops, grouped stands and a block continuation. Report parse time, query time, peak memory, event-loop delay, request counts, time to first usable state and time to enriched state, separating cold, fresh-cache, stale-cache and reload cases.

**Accept when** the same suite works with the host clock outside the fixture calendar, the serial implementation fails the concurrency check, and the report includes every runtime module. Put deterministic result and work-count assertions in CI. Keep wall-clock comparisons on the same machine outside pass/fail gates.

### [ ] B · Protect the last valid timetable

**Own** `gtfs.py:120–223,328–527`, cache validation in `coordinator.py:85–150`, new archive/cache tests.

- Validate required members, headers, identifiers, usable referenced rows, time fields and a supported calendar source before publishing a replacement. Allow calendar-dates-only feeds, over-midnight times, optional fields and valid days with no active departures. Distinguish a missing table from a valid empty query. Use explicit errors instead of testing exception message prefixes.
- Distinguish stop retirement from a broken archive. Report a missing selected stop for the affected journey, without silently substituting another stop or invalidating unrelated journeys. Treat unknown route types as `other` or skip malformed rows with a documented policy. Reject malformed or timezone-naive cache metadata, and handle future timestamps without suppressing refresh indefinitely.
- Before choosing archive size limits, measure legitimate large feeds. Define safe handling of duplicate table names, oversized input and truncated streams. Keep the existing HA Store format readable.

**Accept when** a good load followed by a missing-table or invalid-time refresh and restart recovers the good schedule, broken cold input triggers a controlled retry, and a real calendar with no service returns an empty list. Include failed Store reads/writes, a removed stop and a blank route type.

### [ ] C · Index direct journeys once per schedule

**Own** `gtfs.py:529–669`, a pure matching module and matching tests. No HA dependencies.

- Replace the all-destination sort with the existing sequence-ordered `trip_stop_times`. Match station IDs against the selected destination set strictly after the boarding occurrence. Reuse the same matching function for wizard validation and polling.
- Compile each configured origin and destination set into immutable matches containing boarding trip and sequence plus arrival trip and sequence. Scope reuse to a schedule revision. Avoid an all-pairs index. Preserve the earliest valid same-service, same-block continuation at the same station, including cycle protection. Retain distinct boarding occurrences at repeated stops.
- Reuse matches across service days and polls. Keep calendar eligibility, cancellations and estimated ordering dynamic. Leave top-30 selection until after realtime adjustments. Remove the duplicate station-row sort at `gtfs.py:512` once equivalence is established.

**Accept when** old and new rows agree on valid fixtures including 550/625 to separate stands, reverse direction, missed stops, looping routes, midnight, linked trips and ties. Warm polls perform zero destination-wide sorts or repeated path discovery. Target under 2.5× median query growth from 500 to 1,000 trips and at least a 2× speedup at 1,000 on the same machine. Report index build time and memory alongside any gain.

### [ ] D · Share feed downloads, validation and request spacing

**Own** `api.py`, `__init__.py` client construction, coordinator cache code, the client acquisition part of `config_flow.py:154–204`, and new storage tests.

- Give the wizard and runtime a shared module for obtaining a validated feed archive. Keep HTTP in `TfNSWClient` and persistence in an HA Store adapter. Scope request spacing to the credential and provider, and cached or in-flight archives to that scope plus feed. Never log credentials or attach them to task names. Revalidating a changed key must contact the provider.
- Coalesce simultaneous downloads. Hand off a validated archive from setup to the first coordinator with bounded lifetime. Reuse a parsed selection only when the archive revision and covered stops match. Keep storage keys compatible. A cancelled waiter must not cancel another caller's download, and abandoned flows must release memory.
- Move base64 work off the event loop. Avoid parsing an expired archive and a successful replacement back-to-back when only one is needed. Keep the old archive available for fallback. Measure parsing on warm restart before adding a persistent parsed index. Account for memory when several feeds start together.

**Accept when** a wizard followed by cold setup of the same feed needs one schedule download, a fresh restart needs zero, concurrent flows and polling share the existing 210 ms spacing, and different keys never share validated results. Cover cancellation, 429, credential rotation, TTL boundaries, selected-stop changes, stale fallback and reload. Keep retry state effective across the lifecycle it is meant to protect.

### [ ] E · Match realtime events to one occurrence

**Own** `gtfs.py:99–117,668–715,758–782,893–1037`, a pure realtime module and fixtures. Leave the private schema in `tfnsw_realtime.py`.

- Decode wire records separately from matching and presentation. Preserve trip ID, service date, optional sequence and stop ID. Prefer an exact service date, then a unique plausible occurrence using event time and local service-day context. If an undated update is ambiguous, retain scheduled information. Do not spread an estimate, cancellation or occupancy across repeated days.
- Use sequence to distinguish repeated calls and support sequence-only records where unambiguous. Resolve continuation arrivals against the arrival trip. Keep predictive occupancy ahead of vehicle data, and keep occupancy-only updates from marking a scheduled time as live.
- Preserve the existing isolated protobuf pool. Exercise import order and provider extensions with independent serialized fixtures, including absent and unknown values. Avoid generating every fixture from the same descriptor used to decode it.

**Accept when** one undated absolute event cannot create three copies of the same estimate, tomorrow's copy stays scheduled, and two visits to the same station receive distinct updates. Cover undated delay-only cases, >24-hour trips, Sydney daylight-saving transitions, skip, cancellation, a through service, and eight carriages.

### [ ] F · Publish usable departures without waiting for optional data

**Own** `__init__.py:45–112`, `coordinator.py:109–326`, endpoint timeout settings in `api.py` and lifecycle tests. Reduce the complexity of `DataUpdateCoordinator._async_update_data` as refresh responsibilities move into focused helpers.

- Separate required schedule availability from live trip updates and optional vehicle and board requests. Use one feed-owned refresh sequence with a generation identifier. With a valid schedule, calculate scheduled results promptly, mark scheduled estimates accurately and add live data as it arrives. Treat an unavailable feed explicitly. Keep auth failures distinct from temporary outages.
- Agree on failure semantics before changing HA setup. Under the proposed policy, healthy feeds publish independently, a failed feed retries on its own, and a wholly unusable cold entry follows HA setup retry. Preserve the real HA setup exception and account for sibling errors. Check how retry state survives coordinator recreation. Ensure migrated entries with zero journeys remain configurable.
- Bound optional work and keep at most one outstanding refresh per endpoint and origin. Own background tasks through the entry. Cancel and await them on unload, reject late results after reload, and never let an old result overwrite a newer generation. Do not bypass coordinator setup lifecycle checks. Record debug durations per stage and feed without response bodies, headers or keys.

**Accept when** a held vehicle or board response cannot delay the first usable state or another feed, a stalled required feed leaves a healthy feed usable, and releasing an old response cannot restore stale data. Test all-feeds-offline recovery, disabled polling, reload during fetch, unload with no pending tasks, optional 403 and retry deadlines. Compare request counts with A. Document the proposed availability change when implemented, and remove the coordinator's C901 baseline exception once the extracted refresh helpers bring it under the configured limit.

### [ ] G · Make the wizard responsive and predictable

**Own** the flow state, forms and menus in `config_flow.py`, search/grouping in `gtfs.py:205–310`, `parse_stop_finder` in `departure_boards.py`, translations and wizard tests.

- Build searchable stops and destination groups once per acquired archive revision within a flow. Index labels by ID, stop after the configured result limit, and preserve all members of matched groups. Move parsing and direct-service validation into executor work. Use C for matching and D for archive acquisition. Leave reuse across separate add/reconfigure flows to I, where the cost and retained-memory tradeoff will be measured first.
- Replace repeated route-check keys and scattered mutable fields with a journey draft and one validation result keyed by archive revision, feed, origin and canonical destination IDs. Let HA own form and progress rendering. Invalidate results on relevant edits, ignore superseded completions, and reuse validation on name-only changes. Do not commit a failed feed selection into the draft.
- Test transitions independently of form rendering. Keep end-to-end HA checks for onboarding, add, back, change network, abort, reconfigure, duplicate journeys, key changes and preserving sensor identity. Keep `strings.json` and `translations/en.json` synchronized.

**Accept when** repeated searches do not regroup the feed, unrelated event-loop work can progress during a large no-match check, a previous route cannot be saved after changing endpoints, and the 100-result cap and grouped stands still work. Remove the `parse_stop_finder` C901 baseline exception once parsing and grouping are separated into focused helpers.

### [ ] H · Give the card format one owner

**Own** a typed departure result and a single v2 formatter, `gtfs.py:715–797`, `departure_boards.py:195–240`, `sensor.py` and output contract tests.

- Keep typed dates, station metadata, trip identity and optional occupancy through matching and enrichment. Serialize dates and optional fields once at the sensor interface. Today board matching reparses ISO strings and the sensor parses the estimate back to a datetime. Keep `BoardDeparture` and existing journey types where useful. Introduce no generic repository hierarchy.
- Read subentry fields once. Give the sensor one consistent snapshot of metadata and departures from the same revision. Handle absent stops safely. Move feed icon and board eligibility to feed definitions if that removes duplicated mode switches. Centralize bus platform suppression and normalize station-prefixed platform codes consistently on live and static paths without stripping legitimate wharf or alphanumeric names.
- Keep ambiguous platform matches conservative. Compare close departures on the same line in opposite directions. The rider's destination can differ from the vehicle terminus, so require evidence before using a destination name as a tie-breaker.

**Accept when** synthetic fixtures go through the real sensor and yield the documented v2 attributes, including zero departures, cancelled first trip, all modes, a numeric train platform, no bus stand, no guessed occupancy, no false live flag and stable entity IDs after rename. Compare with the pinned card format and preserve the existing dashboard contract.

### [ ] K · Split GTFS parsing and schedule logic into testable modules

**Own** the remaining parsing, schedule construction and realtime decoding in `gtfs.py`, after G has settled stop search/grouping and H has moved typed departure projection. Work in small stacked changes, with a focused test file for each new responsibility.

- Keep `gtfs.py` as the compatibility facade while callers migrate. Preserve `GtfsSchedule.from_zip`, `.match`, `.has_direct_journey` and `.journeys`, plus existing imports from `.gtfs`, until their consumers have moved. Do not change the stored journey schema, sensor output, feed behavior or polling cadence as part of this extraction.
- Establish a typed `ParsedGtfsSchedule` value for the validated archive result. Move the immutable GTFS row/value types into `gtfs_models.py`; keep the error type near the archive boundary. Avoid a generic repository, dependency container or builder framework.
- Move ZIP member lookup, CSV streaming, header and row validation into `gtfs_archive.py`. Keep the ZIP lifetime inside one parser operation. Split schedule construction into named table phases in `gtfs_schedule_loader.py`: selected stops and endpoint trips, referenced/block continuation trips, stop times, routes, and service calendars. `GtfsSchedule.from_zip` should delegate to this loader and construct the schedule from its typed result.
- Move service-day timestamp conversion and scheduled/live estimate helpers into `gtfs_time.py`. Preserve the noon-minus-12-hour rule, offsets, daylight-saving gap/fold behavior and times after 24:00. Do not duplicate `gtfs_time_seconds` from `matching.py`.
- Reduce the remaining branching in `GtfsSchedule.journeys` by moving occurrence preparation and per-match departure projection into named pure helpers or the typed projection module introduced by H. Keep `.journeys` as a compatibility facade with identical ordering, cancellation, occupancy and row-limit behavior.
- Split `_undated_event_service_date` into focused candidate generation and unique-date resolution helpers in `realtime_matching.py`. Preserve conservative behavior for ambiguous undated updates.
- Move protobuf payload decoding and occupancy translation into `realtime_parser.py`, using the isolated descriptor module and the occurrence types from `realtime_matching.py`. Keep occurrence selection in `realtime_matching.py`; keep typed departure projection in the module introduced by H. If G already moved stop search/grouping, leave it there; otherwise move those pure search functions to `gtfs_search.py` as their own small step.
- For each extraction, run the existing behavior tests and add focused tests around the new module boundary. Cover required and duplicate archive members, headers and malformed rows, selected-stop retirement, grouped stands, block continuations, service calendars, DST and over-midnight time, independent realtime wire fixtures, and the `.gtfs` compatibility facade. Keep the end-to-end synthetic HA journey test as the contract check.
- Use the PR complexity gate introduced by the quality work to record before/after scores for each moved or changed function. Reduce complexity in the archive loader by splitting along table/validation responsibilities; keep the global threshold fixed, add no new suppressions, and remove the existing baseline suppressions for `GtfsSchedule.from_zip`, `GtfsSchedule.journeys` and `_undated_event_service_date` as those functions are split. Do not create trivial wrappers just to lower a score.

**Accept when** the facade and integration tests produce the same schedule, realtime matches and Departures v2 rows as before; new parser modules can be tested without Home Assistant; each archive table phase has a focused test; complexity reports show lower scores for the extracted hotspots without worsening the PR baseline; and full CI, coverage, harness configuration and the independent behavior/standards reviews pass.

### [ ] I · Reduce remaining work only where profiles support it

**Own** focused follow-ups in the measured hot modules after their owners finish.

- Compare cold start, fresh restart, daily refresh, steady state and adding one journey. Measure peak memory across concurrent feed parses, and determine whether a bounded executor queue would help. Profile the two archive passes and creation of every row before truncating to 30. The measured unused `stop_options` list is removed in I2; see the paired 10,003-stop memory and signature comparison in `docs/performance-profiling.md`.
- Measure repeated stop-index parsing/grouping across independent add/reconfigure flows when D reuses the same cached archive revision. Add a bounded parsed-index cache only if the repeated work is material; key it by acquisition scope, archive revision and selected-stop coverage, and include its memory/eviction behavior and credential isolation in tests.
- If justified, try filtering decoded realtime objects to relevant trip IDs including continuations, bounded top-k selection before serialization, or per-origin board lookup indexes. Measure each separately. Avoid computing full board summaries or sorted debug lists when debug logging is off (`coordinator.py:205–225,283–303`).
- Check whether an unchanged journey update reloads all feeds through `__init__.py:96–112`. If costly, reuse unchanged schedule indexes through D before considering a custom reload lifecycle.

**Accept when** each retained change has a before/after profile on identical fixtures, identical output for unaffected journeys, and no increase in API use. Record rejected alternatives too. Skip optimisations with negligible benefit.

### [ ] J · Close the integration and release gaps

**Own** harness, compatibility, contributor docs, integration-wide CI and final review.

- Verify the advertised minimum HA version using a compatible Python interpreter, import, config flow and subentry setup. Home Assistant 2025.3 requires Python 3.13; keep the full suite on Python 3.14 and run the Python 3.13 smoke check with the minimum-only legacy package `pytest-homeassistant-custom-component==0.13.221`, which targets HA 2025.3.0 and pins pytest 8.3.4. Keep checks and dependencies pinned.
- Correct `test-harness/README.md` to use its mounted integration directly. Keep synthetic card examples labelled as UI fixtures. Add offline commands for synthetic provider bytes through real HA setup and sensor output, a warm restart and partial outage recovery. Clearly distinguish illustrative ferry decks from provider values.
- Review `.github/workflows/release.yaml`. Require exactly the Python, hassfest and HACS checks on the selected commit, using the latest applicable attempt. Wait for missing or pending checks, fail on required failures, and ignore unrelated runs. Exercise these cases and reruns with saved synthetic check data. Keep releases manual.
- Reconcile docs with measured timings, API counts and failure policy. Review the combined diff twice, first for data correctness and lifecycle, then for performance and tests. Capture per-module coverage and a list of any unverified environment assumptions.

**Accept when** a fresh checkout has one documented verification path and the results demonstrate an offline journey from configuration to sensor, a warm restart, a partial outage and recovery. The three required CI checks must pass before release consideration.

## Handoff checklist

Each implementation agent should report its task ID, base revision, changed files, behaviour protected, validation results, before/after measurements where applicable, and any remaining dependency. Keep runtime changes separate from unrelated formatting. Follow AGENTS.md and CONTRIBUTING.md. Use Python 3.14 with `requirements_test.txt` for the full check set and Python 3.13 with `requirements_test_min_ha.txt` for the Home Assistant 2025.3 smoke check; that isolated smoke environment uses the legacy `pytest-homeassistant-custom-component` package because the versioned official package is not published on PyPI.

```sh
ruff check .
ruff format --check .
coverage run -m pytest
coverage report --include='custom_components/transportnsw_timetables/api.py,custom_components/transportnsw_timetables/departure*.py,custom_components/transportnsw_timetables/gtfs*.py,custom_components/transportnsw_timetables/platforms.py,custom_components/transportnsw_timetables/realtime*.py,custom_components/transportnsw_timetables/tfnsw_realtime.py' --fail-under=95
coverage report --fail-under=89
docker compose -f test-harness/compose.yaml config --quiet
```

Minimum-version smoke check:

```sh
python -m pip install -r requirements_test_min_ha.txt
python -m pytest -q \
  tests/test_config_flow.py::test_flow_compiles_search_once_and_checks_routes_in_executor \
  tests/test_integration.py::test_setup_entry_creates_direct_journey_sensor \
  tests/test_integration.py::test_auth_failed_feed_starts_reauth_while_healthy_feed_loads
```

After A changes coverage scope, use its documented split reports and gates. Include GitHub Actions Python checks, hassfest and HACS results. A passing Compose configuration check alone does not exercise setup, rendering or live provider behaviour.
