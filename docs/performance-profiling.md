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

The loader comparison also parses 1,000, 5,000 and 10,000 trips with three
selected stops, queries each schedule down to the 30-row sensor limit, measures
three concurrent 10,000-trip feed parses, and rebuilds a stop search index from
the same synthetic archive seven times. These synthetic paths make zero HTTP
requests. `PYTHONHASHSEED=0` keeps schedule signatures comparable across runs.

The Home Assistant profile uses a scripted client with synthetic GTFS ZIP,
protobuf and departure-board bytes. It reports request counts and elapsed time
for cold setup, a fresh-cache restart, a stale-cache refresh and a reload. It
also reports time to the first sensor with departures, time to a departure with
platform enrichment, and maximum event-loop delay during cold setup. Request
counts and published attributes are deterministic assertions. Wall-clock
measurements are diagnostic and should only be compared on the same machine.
Currently, Home Assistant does not expose the sensors until the initial
coordinator refresh has completed, including optional enrichment. The first
usable and enriched timings can therefore both equal total setup time. They are
upper-bound observations of the current startup path, not separate readiness
milestones; publishing scheduled departures before optional data lands is a
later coordinator change.

## Targeted loader results

Measured locally on Python 3.14.4 on the same machine, with the offline fixture
and profile script unchanged between baseline `57b88ec` and the loader change.
Each parse timing is the median of seven calls. The parser no longer validates
selected stop-time values in the endpoint-discovery pass; `_load_stop_times`
still validates every row of each referenced trip before the schedule is
published.

| Trips | Baseline parse | Updated parse | Change |
| ---: | ---: | ---: | ---: |
| 1,000 | 19.568 ms | 14.579 ms | −25.5% |
| 5,000 | 98.224 ms | 75.769 ms | −22.9% |
| 10,000 | 198.754 ms | 159.356 ms | −19.8% |

The same fixtures produced matching schedule signatures at all three sizes.
Invalid selected times, invalid stop sequences, incomplete selected stop
times, and missing endpoint times raised the same `GtfsArchiveError` messages
on both revisions. Per-parse peak allocations were unchanged within 1 KB. Three
concurrent 10,000-trip parses peaked at 64,498,686 traced bytes on the baseline
and 60,038,316 bytes after the change; retained allocations were effectively
identical at about 52.8 MB. Traced memory excludes interpreter and native
allocator overhead. A separate updated run peaked at 63,083,223 bytes, so the
concurrent peak is a diagnostic rather than a precise regression threshold.

The one-journey query still returns 30 departures after considering the
synthetic schedule's trips. Its median was 15.8, 89.8 and 184.8 ms at 1,000,
5,000 and 10,000 trips on the baseline; after the parser change it was 15.5,
91.4 and 189.7 ms. That query path was not changed, and these separate-run
measurements are within normal timing noise. A top-k projection change is
deferred until a separate profile can demonstrate a semantics-preserving gain.

Repeated stop-index builds from identical bytes took 4.2 ms with 1,000 stops
and 44.8 ms with 10,000 stops; these measurements include seven independent
builds for the median and made no provider calls. The 10,000-stop stress case
retained about 5.6 MB in the resulting search index. A separate 10,003-option
schedule retained about 2.7 MB in total, including its `stop_options` list.
That field has no production consumer in the current tree and is a candidate
for a separate review; it is outside the loader change here. The same-archive
index work was not cached because the measured cost is local CPU work and no
credential-safe eviction design is justified by this profile.

The offline Home Assistant lifecycle profile measured 28.3 ms for cold setup
with 11 scripted requests (3 schedule, 3 trip-update, 3 vehicle-position, 2
departure-board), 16.1 ms for a fresh-cache restart with 8 live-only requests,
16.9 ms for stale-cache setup with 11 requests, and 16.9 ms for reload with 8
live-only requests. Fresh restart and reload made no schedule requests. Adding
or changing a journey follows the same config-entry reload listener. The
profile did not call a live provider; request counts are asserted by the
scripted client.

The departure-board debug summary builds before its debug log call, but an
isolated synthetic timing was 0.023 ms for 30 events and 0.068 ms for 1,000
events. That cost did not justify adding a guard in this change. A bounded
executor queue was also left unchanged: the three-feed 10,000-trip stress case
is an upper bound with every synthetic trip retained, and does not establish
that the real feeds need queued parsing.

The existing integration-wide coverage baseline is 89% across every runtime
module. CI keeps the parser/client group at 95% or higher and separately checks
that full-package coverage does not fall below its recorded baseline. New
modules appear in the full-package report and should gain tests before that
baseline is raised.
