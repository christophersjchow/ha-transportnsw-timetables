# Offline profiling

Run the synthetic parser, direct-journey and Home Assistant lifecycle profiles
with the pinned Python 3.14 test environment:

```sh
python -m tests.profile_offline
```

The command has no network access or live API key. It prints JSON measurements
for 100, 500 and 1,000 trips on one synthetic bus route. A separate fixture
measures four configured journeys across train, metro and bus route types with
100 trips per route, repeated boarding stops and grouped destination stands.
Another fixture covers a same-vehicle block continuation. Static measurements
include median archive parse time, query time, peak tracemalloc memory and
event-loop delay while parsing in a worker thread.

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

The existing integration-wide coverage baseline is 89% across every runtime
module. CI keeps the parser/client group at 95% or higher and separately checks
that full-package coverage does not fall below its recorded baseline. New
modules appear in the full-package report and should gain tests before that
baseline is raised.
