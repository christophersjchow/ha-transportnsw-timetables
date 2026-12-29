# Offline profiling

Run the synthetic parser, direct-journey and Home Assistant lifecycle profiles
with the pinned Python 3.14 test environment:

```sh
python -m tests.profile_offline
```

The command has no network access or live API key. It prints JSON measurements
for 100, 500 and 1,000 trips per route across train, metro and bus route types.
The fixtures include four configured journeys, a repeated boarding stop,
grouped destination stands and a same-vehicle block continuation. Static
measurements include median archive parse time, four-journey query time, peak
tracemalloc memory and event-loop delay while parsing in a worker thread.

The Home Assistant profile uses a scripted client with synthetic GTFS ZIP,
protobuf and departure-board bytes. It reports request counts and elapsed time
for cold setup, a fresh-cache restart, a stale-cache refresh and a reload. It
also reports time to the first sensor with departures, time to a departure with
platform enrichment, and maximum event-loop delay during cold setup. Request
counts and published attributes are deterministic assertions. Wall-clock
measurements are diagnostic and should only be compared on the same machine.

The existing integration-wide coverage baseline is 89% across every runtime
module. CI keeps the parser/client group at 95% or higher and separately checks
that full-package coverage does not fall below its recorded baseline. New
modules appear in the full-package report and should gain tests before that
baseline is raised.
