# Offline profiling

Run the synthetic parser, direct-journey and Home Assistant lifecycle profiles
with the pinned Python 3.14 test environment:

```sh
PYTHONHASHSEED=0 python -m tests.profile_offline
```

The command has no network access or live API key. It prints JSON measurements
for 100, 500 and 1,000 trips on one synthetic bus route. A separate fixture
measures four configured journeys across train, metro and bus route types with
100 trips per route, repeated boarding stops and grouped destination stands.
Another fixture covers a same-vehicle block continuation. Static measurements
include median archive parse time, query time, peak tracemalloc memory and
event-loop delay while parsing in a worker thread.

The loader comparison includes an upper-bound fixture with three selected
stop rows per trip and a representative route with two selected endpoint
stations and four unselected intermediate stops per trip. It parses 1,000,
5,000 and 10,000 trips, queries schedules down to the 30-row sensor limit,
measures three concurrent 10,000-trip feed parses, rebuilds a stop search index
from the same synthetic archive seven times, and profiles schedule retention
with 10,000 additional stops. These synthetic paths make zero HTTP requests.
`PYTHONHASHSEED=0` keeps schedule signatures comparable across runs.

The Home Assistant profile uses a scripted client with synthetic GTFS ZIP,
protobuf and departure-board bytes. It reports request counts and elapsed time
for cold setup, a fresh-cache restart, steady-state refresh, adding a journey,
stale-cache restart, the 24-hour schedule refresh, and reload. It also reports
time to the first sensor with departures, time to platform enrichment, and
maximum event-loop delay during startup. Request counts and published
attributes are deterministic assertions. Wall-clock measurements are
diagnostic and should only be compared on the same machine.
Currently, Home Assistant does not expose the sensors until the initial
coordinator refresh has completed, including optional enrichment. The first
usable and enriched timings can therefore both equal total setup time. They are
upper-bound observations of the current startup path, not separate readiness
milestones; publishing scheduled departures before optional data lands is a
later coordinator change.

## Targeted loader results

Run the paired comparison with the same Python 3.14 environment from the
repository root. Copying the profile script into the baseline worktree keeps
the fixture and measurement code identical; only the production loader differs.

```bash
set -euo pipefail

profile_tmp="$(mktemp -d "${TMPDIR:-/tmp}/ha-timetables-i-profile.XXXXXX")"
baseline_worktree="${profile_tmp}/baseline"
cleanup() {
  if [[ -e "${baseline_worktree}/.git" ]]; then
    git worktree remove --force "${baseline_worktree}"
  fi
  rm -rf "${profile_tmp}"
}
trap cleanup EXIT

git worktree add --detach "${baseline_worktree}" 57b88ec
cp tests/profile_offline.py "${baseline_worktree}/tests/profile_offline.py"
(
  cd "${baseline_worktree}"
  PYTHONHASHSEED=0 PYTHONPATH=. python -m tests.profile_offline --loader-comparison
)
PYTHONHASHSEED=0 PYTHONPATH=. python -m tests.profile_offline --loader-comparison
PYTHONHASHSEED=0 PYTHONPATH=. python -m tests.profile_offline --loader-comparison
(
  cd "${baseline_worktree}"
  PYTHONHASHSEED=0 PYTHONPATH=. python -m tests.profile_offline --loader-comparison
)
(
  cd "${baseline_worktree}"
  PYTHONHASHSEED=0 PYTHONPATH=. python -m tests.profile_offline --loader-comparison
)
PYTHONHASHSEED=0 PYTHONPATH=. python -m tests.profile_offline --loader-comparison
```

Run the commands with the same Python 3.14 environment activated in both
worktrees. The three pairs alternate baseline/current, current/baseline, then
baseline/current. The trap removes only the worktree created under its unique
temporary directory. Copying the profile script into that baseline keeps the
fixture and measurement code identical; only the production loader differs.
Each parse timing is the median of seven calls. The loader no longer validates
selected stop-time values in the endpoint-discovery pass; `_load_stop_times`
still validates every row of each referenced trip before the schedule is
published. The original three-row fixture selected all three rows, so it is an
upper-bound synthetic case rather than a representative route. The second
fixture has six stop-time rows per trip: one origin platform, four unselected
intermediate stops and one destination stand. It selects the origin and
destination stations only.

| Trips | Upper-bound baseline median (range) | Updated median (range) | Median paired saving (range) |
| ---: | ---: | ---: | ---: |
| 1,000 | 19.831 ms (19.652–21.167) | 14.728 ms (14.639–14.989) | 25.7% (23.7–30.8%) |
| 5,000 | 99.600 ms (99.223–101.156) | 75.378 ms (74.707–76.197) | 24.0% (23.5–26.1%) |
| 10,000 | 202.069 ms (196.951–202.641) | 154.209 ms (152.591–156.690) | 22.7% (21.7–24.5%) |

| Trips | Representative baseline median (range) | Updated median (range) | Median paired saving (range) |
| ---: | ---: | ---: | ---: |
| 1,000 | 30.677 ms (30.601–30.863) | 27.340 ms (26.976–27.781) | 10.7% (10.0–12.1%) |
| 5,000 | 156.867 ms (154.302–157.068) | 140.161 ms (140.039–140.578) | 10.5% (9.2–10.7%) |
| 10,000 | 316.939 ms (312.484–320.504) | 288.559 ms (286.442–312.413) | 9.0% (0.0–10.6%) |

Both fixture families produced matching schedule signatures at all three sizes.
The representative route showed consistent 9–12% savings through 5,000 trips.
The 10,000-trip comparison varied from no measurable change to 10.6% faster,
so this profile does not establish a stable 10,000-trip benefit. The larger
upper-bound gains apply only when every stop-time row is also selected.
Invalid selected times, invalid stop sequences, incomplete selected stop
times, and missing endpoint times raised the same `GtfsArchiveError` messages
on both revisions. Per-parse peak allocations were unchanged within 1 KB. Three
concurrent 10,000-trip parses peaked at 64,498,686 traced bytes on the baseline
and 60,038,316 bytes in one updated run; retained allocations were effectively
identical at about 52.8 MB. Updated runs ranged from 60.0 to 66.9 MB as worker
overlap varied, so there is no reliable peak-memory improvement claim. Traced
memory excludes interpreter and native allocator overhead.

The one-journey query still returns 30 departures after considering the
synthetic schedule's trips. Its median was 15.8, 89.8 and 184.8 ms at 1,000,
5,000 and 10,000 trips on the baseline; after the parser change it was 15.5,
91.4 and 189.7 ms. That query path was not changed, and these separate-run
measurements are within normal timing noise. A top-k projection change is
deferred until a separate profile can demonstrate a semantics-preserving gain.

Repeated stop-index builds from identical bytes took about 4.4 ms with 1,000
stops and 46.1 ms with 10,000 stops; these measurements include seven
independent builds for the median and made no provider calls. The 10,000-stop
stress case retained about 5.6 MB in the resulting search index. A fresh
production-reference audit found no reader for the schedule's `stop_options`
list. I2 removes that retained list from `ParsedGtfsSchedule` and
`GtfsSchedule`; config flow still builds its independent `StopSearchIndex` from
`available_stops` and retains all 10,003 searchable stops.

Reproduce the before/after memory and output comparison from the I2 worktree
with the pinned Python 3.14 environment:

```bash
set -euo pipefail

profile_tmp="$(mktemp -d "${TMPDIR:-/tmp}/ha-timetables-i2-profile.XXXXXX")"
baseline_worktree="${profile_tmp}/baseline"
cleanup() {
  if [[ -e "${baseline_worktree}/.git" ]]; then
    git worktree remove --force "${baseline_worktree}"
  fi
  rm -rf "${profile_tmp}"
}
trap cleanup EXIT

git worktree add --detach "${baseline_worktree}" aeddb00
cp tests/profile_offline.py "${baseline_worktree}/tests/profile_offline.py"
baseline_results="${profile_tmp}/baseline.jsonl"
updated_results="${profile_tmp}/updated.jsonl"
run_baseline() {
  (
    cd "${baseline_worktree}"
    PYTHONHASHSEED=0 PYTHONPATH=. python -m tests.profile_offline --schedule-retention
  ) >> "${baseline_results}"
}
run_updated() {
  PYTHONHASHSEED=0 PYTHONPATH=. python -m tests.profile_offline --schedule-retention \
    >> "${updated_results}"
}
for pair in 1 2 3; do
  if (( pair % 2 )); then
    run_baseline
    run_updated
  else
    run_updated
    run_baseline
  fi
done
python - "${baseline_results}" "${updated_results}" <<'PY'
import json
import sys
from statistics import median
from pathlib import Path

baseline_runs, updated_runs = [
    [json.loads(line) for line in Path(path).read_text().splitlines()]
    for path in sys.argv[1:]
]
signatures = ("schedule_rows_sha256", "departures_sha256", "config_search_sha256")
if any(
    baseline[key] != updated[key]
    for baseline, updated in zip(baseline_runs, updated_runs, strict=True)
    for key in signatures
):
    raise SystemExit("Schedule, departure, or config-search results changed")
baseline_retained = median(run["retained_tracemalloc_bytes"] for run in baseline_runs)
updated_retained = median(run["retained_tracemalloc_bytes"] for run in updated_runs)
saved = baseline_retained - updated_retained
baseline_peak = median(run["peak_tracemalloc_bytes"] for run in baseline_runs)
updated_peak = median(run["peak_tracemalloc_bytes"] for run in updated_runs)
peak_saved = baseline_peak - updated_peak
print(json.dumps({
    "baseline_retained_bytes_median": baseline_retained,
    "updated_retained_bytes_median": updated_retained,
    "retained_bytes_saved": saved,
    "retained_percent_saved": round(saved * 100 / baseline_retained, 1),
    "baseline_peak_bytes_median": baseline_peak,
    "updated_peak_bytes_median": updated_peak,
    "peak_bytes_saved": peak_saved,
    "peak_percent_saved": round(peak_saved * 100 / baseline_peak, 1),
    "signatures_match_in_all_pairs": True,
    "departures": updated_runs[-1]["departure_rows"],
    "config_searchable_stops": updated_runs[-1]["config_searchable_stops"],
}, sort_keys=True))
PY
```

Three alternating baseline/current runs on Python 3.14.10, arm64 macOS, gave
median retained allocations of 2,781,152 bytes at `aeddb00` and 253,822 bytes
after I2, a saving of 2,527,330 bytes (90.9%). Peak traced allocations fell
from 4,542,715 to 3,135,818 bytes (31.0%). The 10,003-stop fixture returned the
same 30 departures and one matching config-search result in one destination
group. Schedule-row SHA-256 was
`11d30030fd94df6cb3ab96a1d330544bcd3dfd39d10c94ca5edf06428b6075b8`, departure
SHA-256 was `23f2a667c20f067a084ef1107ba1aac32ddb77e332eb7bab3a3ec128de705d8f`,
and config-search SHA-256 was
`e732aacb621f5df50fc5ae237b31bfaa2649ed5b18d1ca7328736f6f346014d9` in both
worktrees. Traced memory excludes interpreter and native allocator overhead.
The same-archive index work was not cached because the measured cost is local
CPU work and no credential-safe eviction design is justified by this profile.

The scripted Home Assistant profile measures cold setup, fresh-cache restart,
steady-state refresh, adding one journey, stale-cache restart, the 24-hour
refresh path, and config-entry reload. One run measured about 28.7 ms for cold
setup (11 requests: 3 schedule, 3 trip-update, 3 vehicle-position, 2
departure-board), 15.8 ms for fresh-cache restart (8 live-only requests), 9.8
ms for steady state (6 live-only requests), 17.7 ms for adding one journey (8
live-only requests), 17.4 ms for stale-cache restart (11 requests), 12.6 ms for
daily refresh (9 requests: 3 each schedule, trip-update and vehicle-position),
and 17.3 ms for reload (8 live-only requests). The steady-state and daily
refresh cases make no board request because board data is still fresh; adding a
journey, stale-cache restart, and entry reload refresh the two train/metro
boards. Fresh restart, steady state, journey add, and reload make no schedule
requests. The daily case ages the loaded timestamp by one day plus one second,
then calls the coordinators' regular refresh method. The journey-add case uses
Home Assistant's subentry API and triggers the normal config-entry reload. The
profile uses a scripted client and makes no live provider calls; each scenario
asserts its request counts. Wall-clock values are diagnostic and should only be
compared on the same machine.

The departure-board debug summary builds before its debug log call, but an
isolated synthetic timing was 0.023 ms for 30 events and 0.068 ms for 1,000
events. That cost did not justify adding a guard in this change. A bounded
executor queue was also left unchanged: the three-feed 10,000-trip stress case
is an upper bound with every synthetic trip retained, and does not establish
that the real feeds need queued parsing.
## Current local snapshot

The 30 December 2026 run used Python 3.14.10 on arm64 macOS. The static profile
uses three timing samples per median; the lifecycle figures are one diagnostic
run. These numbers describe only the synthetic fixtures and are not CI timing
thresholds.

| Trips per route | Parse median | Query median | Peak traced memory | Event-loop max delay |
| ---: | ---: | ---: | ---: | ---: |
| 100 | 1.623 ms | 1.701 ms | 245,587 bytes | 0.147 ms |
| 500 | 7.341 ms | 7.765 ms | 952,712 bytes | 2.520 ms |
| 1,000 | 14.549 ms | 15.558 ms | 1,842,900 bytes | 8.782 ms |

The four-journey fixture returned 120 departures in 21.953 ms across three
synthetic route types; the block-continuation query took 0.354 ms. The lifecycle
fixture's cold setup took about 27 ms and made three schedule, three trip-update,
three vehicle-position and two board requests. A fresh-cache restart made no
schedule requests and kept the same optional request counts. Stale-cache setup
requested three schedules again. Reload made no schedule requests. These counts
came from the scripted client; no provider traffic occurred.

The same run measured about 16.2 ms for a fresh-cache restart (eight live-only
requests), 9.8 ms for steady state (six live-only requests), 17.4 ms for adding
a journey (eight live-only requests), 17.2 ms for stale-cache restart (11
requests), 12.8 ms for the 24-hour refresh (nine requests: three each for
schedule, trip updates and vehicle positions), and 17.7 ms for reload (eight
live-only requests). Steady state and daily refresh skipped board requests
because the board cache was fresh; adding a journey, stale-cache restart and
reload refreshed the two train/metro boards.

Failure handling preserves scheduled service: a valid saved timetable survives
a failed refresh and restart, while realtime, vehicle-position and board
endpoint failures leave scheduled departures available. A cold setup with no
usable timetable follows Home Assistant's setup retry path. The corresponding
offline checks are `test_failed_refresh_and_restart_keep_the_last_valid_timetable`,
`test_trip_update_access_failure_keeps_scheduled_departures`,
`test_vehicle_position_failure_does_not_hide_departures`,
`test_departure_board_access_failure_does_not_hide_departures` and
`test_all_cold_feed_failures_preserve_home_assistant_setup_retry`.

The existing integration-wide coverage baseline is 89% across every runtime
module. CI keeps the parser/client group at 95% or higher and separately checks
that full-package coverage does not fall below its recorded baseline. New
modules appear in the full-package report and should gain tests before that
baseline is raised.
