"""Coordinate shared timetables and realtime updates for configured journeys."""

from __future__ import annotations

import asyncio
import base64
import binascii
import logging
from dataclasses import dataclass, field
from datetime import datetime
from time import perf_counter
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import (
    DataUpdateCoordinator,
    UpdateFailed,
)
from homeassistant.util import dt as dt_util

from .api import TfNSWApiError, TfNSWClient
from .const import (
    CONF_FEED_ID,
    DEFAULT_SCAN_INTERVAL,
    DEPARTURE_BOARD_REFRESH_INTERVAL,
    DEPARTURE_BOARD_RETRY_INTERVAL,
    DOMAIN,
    FEEDS,
    SCHEDULE_REFRESH_INTERVAL,
    SCHEDULE_RETRY_INTERVAL,
    VEHICLE_POSITIONS_RETRY_INTERVAL,
)
from .gtfs import (
    GtfsSchedule,
    Journey,
    RealtimeTrip,
    parse_trip_updates,
    parse_vehicle_positions,
)
from .gtfs_route_map import RouteCatalog
from .departure import Departure
from .departure_boards import BoardDeparture, merge_platforms, parse_departure_board
from .ha_compat import start_reauth_if_available
from .schedule_acquisition import (
    ScheduleAcquisition,
    async_get_schedule_acquisition,
)

_LOGGER = logging.getLogger(__name__)
_ROUTE_MAP_BUILD_CONCURRENCY = 2


@dataclass(frozen=True, slots=True)
class DepartureSnapshot:
    """Schedule metadata and typed departures from the same publication."""

    schedule: GtfsSchedule
    departures: dict[str, list[Departure]]
    route_map_statuses: dict[str, str] = field(default_factory=dict)
    route_catalogs: dict[str, RouteCatalog] = field(default_factory=dict)


class TransportNSWCoordinator(DataUpdateCoordinator[dict[str, list[Departure]]]):
    """Share one timetable and realtime request across journeys on a feed."""

    def __init__(
        self,
        hass: HomeAssistant,
        client: TfNSWClient,
        journeys: dict[str, Journey],
        entry_id: str,
        feed_id: str,
        *,
        schedule_acquisition: ScheduleAcquisition | None = None,
        config_entry: ConfigEntry | None = None,
    ) -> None:
        """Initialize the coordinator."""
        super().__init__(
            hass,
            logger=_LOGGER,
            name="Transport NSW Timetables",
            config_entry=config_entry,
            update_interval=DEFAULT_SCAN_INTERVAL,
        )
        self.client = client
        self.schedule_acquisition = schedule_acquisition or (
            async_get_schedule_acquisition(hass)
        )
        self.feed_name = FEEDS[feed_id].name
        self.feed_id = feed_id
        self.journeys = journeys
        self.origin_stop_ids = {journey.origin_stop_id for journey in journeys.values()}
        self.stop_ids = {
            stop_id
            for journey in journeys.values()
            for stop_id in (
                journey.origin_stop_id,
                *journey.all_destination_stop_ids,
            )
        }
        self.schedule: GtfsSchedule | None = None
        self.snapshot: DepartureSnapshot | None = None
        self.route_catalogs: dict[str, RouteCatalog] = {}
        self.route_map_statuses: dict[str, str] = {}
        self._route_map_generation = -1
        self._route_map_started_generation: int | None = None
        self._route_map_pending: tuple[int, GtfsSchedule] | None = None
        self._route_map_task: asyncio.Task[None] | None = None
        self._schedule_loaded_at: datetime | None = None
        self._cached_bundle: bytes | None = None
        self._cached_loaded_at: datetime | None = None
        self._schedule_retry_after: datetime | None = None
        self._vehicle_positions_retry_after: datetime | None = None
        self._departure_boards: dict[str, list[BoardDeparture]] = {}
        self._departure_boards_updated_at: dict[str, datetime] = {}
        self._departure_boards_retry_after: dict[str, datetime] = {}
        self._realtime: dict[tuple[str, str], RealtimeTrip] = {}
        self._vehicle_occupancy: dict[tuple[str, str], str] = {}
        self._schedule_generation = 0
        self._stopped = False
        self._initial_refresh_task: asyncio.Task[Exception | None] | None = None
        self._optional_refresh_task: asyncio.Task[None] | None = None
        self._store: Store[dict[str, str]] = Store(
            hass, 1, f"{DOMAIN}_{entry_id}_{feed_id}_schedule"
        )
        self._cache_loaded = False

    def _log_missing_stop_ids(self, schedule: GtfsSchedule) -> None:
        """Report configured stops that the latest feed no longer includes."""
        if schedule.missing_stop_ids:
            _LOGGER.warning(
                "The %s timetable no longer contains selected stop IDs %s; "
                "journeys using those stops will have no departures",
                self.feed_name,
                sorted(schedule.missing_stop_ids),
            )

    async def _async_load_cached_schedule(self) -> None:
        """Restore a stored timetable before the first realtime refresh."""
        if self._cache_loaded:
            return
        try:
            cached = await self._store.async_load()
        except (HomeAssistantError, OSError, ValueError, TypeError, KeyError) as err:
            # Storage failures should fall through to the provider.
            _LOGGER.warning(
                "Could not read the cached TfNSW timetable (%s)",
                type(err).__name__,
            )
            return
        self._cache_loaded = True
        if not isinstance(cached, dict):
            return
        encoded = cached.get("bundle")
        loaded_at = cached.get("loaded_at")
        if not isinstance(encoded, str) or not isinstance(loaded_at, str):
            return
        try:
            bundle = await self.hass.async_add_executor_job(
                _decode_schedule_bundle, encoded
            )
            timestamp = dt_util.parse_datetime(loaded_at)
            if (
                timestamp is None
                or timestamp.tzinfo is None
                or timestamp.utcoffset() is None
            ):
                raise ValueError("Invalid or timezone-naive stored timetable timestamp")
            now = dt_util.now()
            if timestamp > now:
                _LOGGER.warning(
                    "The cached TfNSW timetable timestamp is in the future; "
                    "the timetable will refresh now"
                )
                timestamp = now - SCHEDULE_REFRESH_INTERVAL
            self._schedule_loaded_at = timestamp
            self._cached_loaded_at = timestamp
            self._cached_bundle = bundle
            if now - timestamp < SCHEDULE_REFRESH_INTERVAL:
                self.schedule = await self.hass.async_add_executor_job(
                    GtfsSchedule.from_zip, bundle, self.stop_ids
                )
                self._cached_bundle = None
                self._cached_loaded_at = None
                self._log_missing_stop_ids(self.schedule)
        except (ValueError, binascii.Error, OSError, EOFError, RuntimeError) as err:
            _LOGGER.warning("Ignoring an invalid cached TfNSW timetable: %s", err)
            self._cached_bundle = None
            self._cached_loaded_at = None
            self._schedule_loaded_at = None
            self.schedule = None

    async def _async_restore_cached_schedule(self) -> None:
        """Parse the prior archive only when a replacement cannot be used."""
        if self.schedule is not None or self._cached_bundle is None:
            return
        try:
            self.schedule = await self.hass.async_add_executor_job(
                GtfsSchedule.from_zip, self._cached_bundle, self.stop_ids
            )
            self._schedule_generation += 1
            self._schedule_loaded_at = self._cached_loaded_at
            self._cached_bundle = None
            self._cached_loaded_at = None
            self._log_missing_stop_ids(self.schedule)
        except (ValueError, OSError, EOFError, RuntimeError) as err:
            _LOGGER.warning("Ignoring an invalid cached TfNSW timetable: %s", err)
            self._cached_bundle = None
            self._cached_loaded_at = None
            self._schedule_loaded_at = None

    async def _async_update_data(self) -> dict[str, list[Departure]]:
        """Publish current schedule data and start optional live enrichment."""
        await self._async_refresh_schedule_if_due()
        if self.schedule is None:
            raise UpdateFailed("The TfNSW timetable is not available")
        generation = self._schedule_generation
        self._prepare_route_map_state(generation)
        departures = await self._async_build_departures()
        self._publish_snapshot(departures)
        self._async_start_optional_refresh(generation)
        self._async_start_route_map_build(generation, self.schedule)
        return departures

    async def _async_refresh_schedule_if_due(self) -> None:
        """Load a valid schedule before any optional endpoint work starts."""
        await self._async_load_cached_schedule()
        now = dt_util.now()
        refresh_due = (
            self.schedule is None
            or self._schedule_loaded_at is None
            or now - self._schedule_loaded_at >= SCHEDULE_REFRESH_INTERVAL
        )
        retry_ready = (
            self._schedule_retry_after is None or now >= self._schedule_retry_after
        )
        if not refresh_due or not retry_ready:
            return

        started = perf_counter()
        try:
            acquired = await self.schedule_acquisition.async_acquire(
                self.client, self._async_parse_schedule, consume_handoff=True
            )
            loaded_at = acquired.fetched_at.astimezone(dt_util.now().tzinfo)
            self.schedule = acquired.value
            self._schedule_generation += 1
            self._log_missing_stop_ids(self.schedule)
            self._schedule_loaded_at = loaded_at
            self._cached_bundle = None
            self._cached_loaded_at = None
            self._schedule_retry_after = None
            self._realtime = {}
            self._vehicle_occupancy = {}
            # A successful provider result supersedes any older stored cache
            # even if the Store read or write failed.
            self._cache_loaded = True
            try:
                cache = await self.hass.async_add_executor_job(
                    _encode_schedule_bundle, acquired.bundle, loaded_at
                )
                await self._store.async_save(cache)
            except (HomeAssistantError, OSError, TypeError, ValueError) as err:
                _LOGGER.warning(
                    "Could not persist the TfNSW timetable cache (%s)",
                    type(err).__name__,
                )
        except (TfNSWApiError, ValueError, OSError) as err:
            self._schedule_retry_after = now + SCHEDULE_RETRY_INTERVAL
            await self._async_restore_cached_schedule()
            if self.schedule is None:
                if _is_auth_failure(err):
                    raise ConfigEntryAuthFailed(
                        f"TfNSW rejected the credentials for {self.feed_name}"
                    ) from err
                raise UpdateFailed(
                    f"Could not load the TfNSW timetable for {self.feed_name}: {err}",
                    retry_after=SCHEDULE_RETRY_INTERVAL.total_seconds(),
                ) from err
            if _is_auth_failure(err):
                self._start_reauth()
                _LOGGER.error(
                    "TfNSW timetable authentication failed for %s; using the "
                    "cached schedule while waiting for credentials to be fixed",
                    self.feed_name,
                )
            else:
                _LOGGER.warning(
                    "Could not refresh the TfNSW timetable for %s; "
                    "using the cached copy: %s",
                    self.feed_name,
                    err,
                )
        finally:
            _log_stage_duration(self.feed_name, "schedule", started)

    async def _async_parse_schedule(self, bundle: bytes) -> GtfsSchedule:
        """Parse one archive away from Home Assistant's event loop."""
        return await self.hass.async_add_executor_job(
            GtfsSchedule.from_zip, bundle, self.stop_ids
        )

    async def _async_build_departures(
        self, now: datetime | None = None
    ) -> dict[str, list[Departure]]:
        """Project the current schedule and optional state into card rows."""
        if self.schedule is None:
            return {}
        started = perf_counter()
        departures = await self.hass.async_add_executor_job(
            self.schedule.departure_values,
            now or dt_util.now(),
            self._realtime,
            self.journeys,
            self._vehicle_occupancy,
        )
        self._merge_departure_board_platforms(departures)
        _log_stage_duration(self.feed_name, "departure projection", started)
        return departures

    def _merge_departure_board_platforms(
        self, departures: dict[str, list[Departure]]
    ) -> None:
        """Apply the last valid optional station-board data to each journey."""
        for journey_id, items in departures.items():
            origin_stop_id = self.journeys[journey_id].origin_stop_id
            board = self._departure_boards.get(origin_stop_id, [])
            enriched = merge_platforms(items, board)
            live_matches = sum(
                1
                for original, updated in zip(items, enriched, strict=True)
                if updated.platform and updated.platform != original.platform
            )
            _LOGGER.debug(
                "Added %d live platform(s) to %d departures on %s from origin stop %s",
                live_matches,
                len(enriched),
                self.feed_name,
                origin_stop_id,
            )
            _LOGGER.debug(
                "Platform lookup for %s origin stop %s: board lines=%s; "
                "upcoming trips=%s",
                self.feed_name,
                origin_stop_id,
                sorted({event.line for event in board}),
                [f"{item.line}@{item.scheduled.isoformat()}" for item in items[:5]],
            )
            departures[journey_id] = enriched

    def _async_start_optional_refresh(self, generation: int) -> None:
        """Start a single entry-owned sequence for optional live endpoints."""
        task = self._optional_refresh_task
        if self._stopped or (task is not None and not task.done()):
            return
        refresh = self._async_refresh_optional_data(generation)
        if self.config_entry is not None:
            task = self.config_entry.async_create_background_task(
                self.hass,
                refresh,
                name=f"{DOMAIN} {self.feed_id} optional refresh",
                eager_start=False,
            )
        else:
            task = self.hass.async_create_background_task(
                refresh,
                f"{DOMAIN} {self.feed_id} optional refresh",
                eager_start=False,
            )
        self._optional_refresh_task = task
        task.add_done_callback(self._async_optional_refresh_finished)

    async def _async_refresh_optional_data(self, generation: int) -> None:
        """Refresh live trip, occupancy and platform data in bounded order."""
        await self._async_refresh_trip_updates(generation)
        if not self._is_generation_current(generation):
            return
        await self._async_refresh_vehicle_positions(generation)
        if not self._is_generation_current(generation):
            return
        departures = await self._async_build_departures()
        await self._async_refresh_departure_boards(generation, departures)

    async def _async_refresh_trip_updates(self, generation: int) -> None:
        """Fetch realtime trip estimates without blocking scheduled rows."""
        started = perf_counter()
        try:
            payload = await self.client.async_get_trip_updates()
            realtime = await self.hass.async_add_executor_job(
                parse_trip_updates, payload
            )
        except (TfNSWApiError, ValueError, OSError) as err:
            if not self._is_generation_current(generation):
                return
            self._realtime = {}
            self._log_optional_failure("trip updates", err)
        else:
            if not self._is_generation_current(generation):
                return
            self._realtime = realtime
        finally:
            _log_stage_duration(self.feed_name, "trip updates", started)
        await self._async_publish_generation(generation)

    async def _async_refresh_vehicle_positions(self, generation: int) -> None:
        """Fetch optional vehicle occupancy on its slower retry interval."""
        now = dt_util.now()
        if (
            self._vehicle_positions_retry_after is not None
            and now < self._vehicle_positions_retry_after
        ):
            return
        started = perf_counter()
        try:
            payload = await self.client.async_get_vehicle_positions()
            occupancy = await self.hass.async_add_executor_job(
                parse_vehicle_positions, payload
            )
        except (TfNSWApiError, ValueError, OSError) as err:
            if not self._is_generation_current(generation):
                return
            self._vehicle_occupancy = {}
            self._vehicle_positions_retry_after = now + VEHICLE_POSITIONS_RETRY_INTERVAL
            self._log_optional_failure("vehicle positions", err)
        else:
            if not self._is_generation_current(generation):
                return
            self._vehicle_occupancy = occupancy
            self._vehicle_positions_retry_after = None
        finally:
            _log_stage_duration(self.feed_name, "vehicle positions", started)
        await self._async_publish_generation(generation)

    async def _async_publish_generation(self, generation: int) -> None:
        """Publish an optional update only if its refresh cycle is still current."""
        if not self._is_generation_current(generation):
            return
        departures = await self._async_build_departures()
        if self._is_generation_current(generation):
            self._publish_snapshot(departures)
            self.async_set_updated_data(departures)

    def _publish_snapshot(self, departures: dict[str, list[Departure]]) -> None:
        """Pair the published output with its schedule metadata revision."""
        if self.schedule is not None:
            self.snapshot = DepartureSnapshot(
                self.schedule,
                departures,
                dict(self.route_map_statuses),
                dict(self.route_catalogs),
            )

    def _prepare_route_map_state(self, generation: int) -> None:
        """Invalidate old map data as soon as a schedule revision is accepted."""
        if generation == self._route_map_generation:
            return
        self._route_map_generation = generation
        self.route_catalogs = {}
        self.route_map_statuses = {
            journey_id: "loading" for journey_id in self.journeys
        }

    def _async_start_route_map_build(
        self, generation: int, schedule: GtfsSchedule
    ) -> None:
        """Queue at most one latest-revision geometry build per coordinator."""
        if self._stopped or self._route_map_started_generation == generation:
            return
        self._route_map_started_generation = generation
        self._route_map_pending = (generation, schedule)
        task = self._route_map_task
        if task is not None and not task.done():
            return
        self._route_map_task = self._create_background_task(
            self._async_run_route_map_builds(),
            f"{DOMAIN} {self.feed_id} route map build",
        )
        self._route_map_task.add_done_callback(self._async_route_map_build_finished)

    async def _async_run_route_map_builds(self) -> None:
        """Build current catalogs under the process-wide geometry limit."""
        while self._route_map_pending is not None and not self._stopped:
            generation, schedule = self._route_map_pending
            self._route_map_pending = None
            if not self._is_generation_current(generation):
                continue
            semaphore = _route_map_build_semaphore(self.hass)
            async with semaphore:
                if not self._is_generation_current(generation):
                    continue
                started = perf_counter()
                try:
                    catalogs, failed_journeys = await self.hass.async_add_executor_job(
                        _build_route_catalogs,
                        schedule,
                        self.journeys,
                        self.feed_id,
                        self.feed_name,
                    )
                except Exception as err:  # Optional map work cannot break departures.
                    if self._is_generation_current(generation):
                        self.route_catalogs = {}
                        self.route_map_statuses = {
                            journey_id: "unavailable" for journey_id in self.journeys
                        }
                        _LOGGER.warning(
                            "Could not prepare route maps for %s (%s)",
                            self.feed_name,
                            type(err).__name__,
                        )
                else:
                    if self._is_generation_current(generation):
                        self.route_catalogs = catalogs
                        self.route_map_statuses = {
                            journey_id: (
                                catalogs[journey_id].status
                                if journey_id in catalogs
                                else "unavailable"
                            )
                            for journey_id in self.journeys
                        }
                        if failed_journeys:
                            _LOGGER.warning(
                                "Could not prepare %d route map(s) for %s",
                                len(failed_journeys),
                                self.feed_name,
                            )
                finally:
                    _log_stage_duration(self.feed_name, "route map", started)
            if self._is_generation_current(generation) and self.snapshot is not None:
                departures = self.snapshot.departures
                self._publish_snapshot(departures)
                self.async_set_updated_data(departures)

    def _async_route_map_build_finished(self, task: asyncio.Task[None]) -> None:
        """Release the task reference and report unexpected build failures."""
        if self._route_map_task is task:
            self._route_map_task = None
        if task.cancelled():
            return
        if (err := task.exception()) is not None:
            _LOGGER.error(
                "Unexpected route-map build failure for %s",
                self.feed_name,
                exc_info=(type(err), err, err.__traceback__),
            )

    def _create_background_task(self, coroutine: Any, name: str) -> asyncio.Task[None]:
        """Create a coordinator-owned task across supported HA releases."""
        if self.config_entry is not None:
            return self.config_entry.async_create_background_task(
                self.hass,
                coroutine,
                name=name,
                eager_start=False,
            )
        return self.hass.async_create_background_task(
            coroutine,
            name,
            eager_start=False,
        )

    def _is_generation_current(self, generation: int) -> bool:
        """Check that a result still belongs to the active timetable revision."""
        return generation == self._schedule_generation and not self._stopped

    def _start_reauth(self) -> None:
        """Prompt the account flow to replace credentials rejected by TfNSW."""
        if self.config_entry is not None:
            start_reauth_if_available(
                self.config_entry,
                self.hass,
                data={CONF_FEED_ID: self.feed_id},
            )

    def _log_optional_failure(self, endpoint: str, err: Exception) -> None:
        """Log an optional endpoint failure without hiding scheduled departures."""
        if _is_auth_failure(err):
            status = err.status if isinstance(err, TfNSWApiError) else "unknown"
            if status == 403:
                _LOGGER.warning(
                    "TfNSW denied %s access for %s (HTTP 403); check the API "
                    "products enabled for this key. Scheduled departures will "
                    "remain available without this live data.",
                    endpoint,
                    self.feed_name,
                )
                return
            self._start_reauth()
            _LOGGER.warning(
                "TfNSW rejected authentication for %s on %s (HTTP %s); "
                "scheduled departures will remain available without this live data",
                endpoint,
                self.feed_name,
                status,
            )
        else:
            _LOGGER.warning(
                "Could not refresh TfNSW %s for %s; scheduled departures will "
                "remain available without this live data: %s",
                endpoint,
                self.feed_name,
                err,
            )

    def _async_optional_refresh_finished(self, task: asyncio.Task[None]) -> None:
        """Release a finished task and report unexpected stage failures."""
        if self._optional_refresh_task is task:
            self._optional_refresh_task = None
        if task.cancelled():
            return
        if (err := task.exception()) is not None:
            _LOGGER.error(
                "Unexpected optional TfNSW refresh failure for %s",
                self.feed_name,
                exc_info=(type(err), err, err.__traceback__),
            )

    async def _async_refresh_departure_boards(
        self,
        generation: int,
        departures: dict[str, list[Departure]],
    ) -> None:
        """Refresh due origin boards sequentially to bound optional requests."""
        if self.feed_id == "buses":
            return
        if not callable(getattr(self.client, "async_get_departure_board", None)):
            return
        now = dt_util.now()
        for stop_id in sorted(self.origin_stop_ids):
            if not self._is_generation_current(generation):
                return
            if not self._departure_board_is_due(stop_id, now):
                continue
            query_at = _departure_board_query_time(
                stop_id, now, self.journeys, departures
            )
            await self._async_refresh_departure_board(
                stop_id, now, query_at, generation
            )

    def _departure_board_is_due(self, stop_id: str, now: datetime) -> bool:
        """Return whether one origin's station board can be refreshed now."""
        updated_at = self._departure_boards_updated_at.get(stop_id)
        retry_after = self._departure_boards_retry_after.get(stop_id)
        return (
            updated_at is None or now - updated_at >= DEPARTURE_BOARD_REFRESH_INTERVAL
        ) and (retry_after is None or now >= retry_after)

    async def _async_refresh_departure_board(
        self,
        stop_id: str,
        now: datetime,
        query_at: datetime,
        generation: int,
    ) -> None:
        """Fetch one origin's platform assignments, keeping failures optional."""
        if self.schedule is None or stop_id not in self.schedule.stops:
            return
        started = perf_counter()
        try:
            stop_name = self.schedule.stops[stop_id].name
            payload = await self.client.async_get_departure_board(stop_name, query_at)
            if not self._is_generation_current(generation):
                return
            board = await self.hass.async_add_executor_job(
                parse_departure_board, payload
            )
            if not self._is_generation_current(generation):
                return
        except (TfNSWApiError, ValueError, OSError) as err:
            if not self._is_generation_current(generation):
                return
            self._departure_boards.pop(stop_id, None)
            self._departure_boards_retry_after[stop_id] = (
                now + DEPARTURE_BOARD_RETRY_INTERVAL
            )
            if _is_auth_failure(err):
                if isinstance(err, TfNSWApiError) and err.status == 403:
                    _LOGGER.warning(
                        "TfNSW denied station-board access for %s (HTTP 403); "
                        "check that the Trip Planner Departure API product is "
                        "enabled for this key. Departures continue without live "
                        "platform data.",
                        self.feed_name,
                    )
                else:
                    self._start_reauth()
                    _LOGGER.warning(
                        "TfNSW rejected authentication for station-board data "
                        "for %s; departures continue without live platform data",
                        self.feed_name,
                    )
            else:
                _LOGGER.warning(
                    "Could not refresh the TfNSW departure board for %s at origin "
                    "stop %s; departures continue without live platform data: %s",
                    self.feed_name,
                    stop_id,
                    err,
                )
        else:
            self._departure_boards[stop_id] = board
            self._departure_boards_updated_at[stop_id] = now
            self._departure_boards_retry_after.pop(stop_id, None)
            _log_departure_board_summary(self.feed_name, stop_id, query_at, board)
        finally:
            _log_stage_duration(self.feed_name, "departure board", started)
        await self._async_publish_generation(generation)

    async def async_shutdown(self) -> None:
        """Cancel the optional sequence before the config entry unloads."""
        self._stopped = True
        self._schedule_generation += 1
        self._route_map_pending = None
        if self._route_map_task is not None and not self._route_map_task.done():
            # Do not release the shared semaphore while executor work is still
            # running. The worker sees the stale generation and discards output.
            try:
                await self._route_map_task
            except asyncio.CancelledError:
                pass
        await self._async_cancel_task(self._optional_refresh_task)
        await self._async_cancel_task(self._initial_refresh_task)
        await super().async_shutdown()

    async def _async_cancel_task(self, task: asyncio.Task[Any] | None) -> None:
        """Cancel and await one coordinator task during entry unload."""
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass


def _decode_schedule_bundle(encoded: str) -> bytes:
    """Decode a stored schedule away from Home Assistant's event loop."""
    return base64.b64decode(encoded, validate=True)


def _encode_schedule_bundle(bundle: bytes, loaded_at: datetime) -> dict[str, str]:
    """Encode a schedule archive for the existing HA Store payload format."""
    return {
        "bundle": base64.b64encode(bundle).decode("ascii"),
        "loaded_at": loaded_at.isoformat(),
    }


def _is_auth_failure(err: Exception) -> bool:
    """Return whether the provider rejected credentials or product access."""
    return isinstance(err, TfNSWApiError) and err.status in {401, 403}


def _log_stage_duration(feed_name: str, stage: str, started: float) -> None:
    """Record the duration of one feed-owned refresh stage."""
    _LOGGER.debug(
        "TfNSW %s stage for %s took %.1f ms",
        stage,
        feed_name,
        (perf_counter() - started) * 1000,
    )


def _departure_board_query_time(
    stop_id: str,
    now: datetime,
    journeys: dict[str, Journey],
    departures: dict[str, list[Departure]],
) -> datetime:
    """Choose the next scheduled time for a selected origin's station board."""
    query_times = [
        scheduled
        for journey_id, journey in journeys.items()
        if journey.origin_stop_id == stop_id
        for item in departures.get(journey_id, [])
        if (scheduled := item.scheduled) >= now
    ]
    return min(query_times, default=now)


def _log_departure_board_summary(
    feed_name: str,
    stop_id: str,
    query_at: datetime,
    board: list[BoardDeparture],
) -> None:
    """Log compact timing and line counts for one parsed station board."""
    board_lines: dict[str, list[datetime]] = {}
    for event in board:
        board_lines.setdefault(event.line, []).append(event.scheduled)
    board_summary = [
        (f"{line} ({len(times)}; {min(times).isoformat()}..{max(times).isoformat()})")
        for line, times in sorted(board_lines.items())
    ]
    _LOGGER.debug(
        "Parsed %d live platform event(s) for %s origin stop %s at %s: %s",
        len(board),
        feed_name,
        stop_id,
        query_at.isoformat(),
        board_summary,
    )


def _route_map_build_semaphore(hass: HomeAssistant) -> asyncio.Semaphore:
    """Share one bounded geometry-work queue across every account and feed."""
    domain_data = hass.data.setdefault(DOMAIN, {})
    semaphore = domain_data.get("route_map_build_semaphore")
    if not isinstance(semaphore, asyncio.Semaphore):
        semaphore = asyncio.Semaphore(_ROUTE_MAP_BUILD_CONCURRENCY)
        domain_data["route_map_build_semaphore"] = semaphore
    return semaphore


def _build_route_catalogs(
    schedule: GtfsSchedule,
    journeys: dict[str, Journey],
    feed_id: str,
    feed_name: str,
) -> tuple[dict[str, RouteCatalog], set[str]]:
    """Build catalogs with a private matcher and isolate per-journey failures."""
    map_schedule = GtfsSchedule(
        stops=schedule.stops,
        routes=schedule.routes,
        trips=schedule.trips,
        stop_times=schedule.stop_times,
        trip_stop_times=schedule.trip_stop_times,
        trips_by_block=schedule.trips_by_block,
        calendar=schedule.calendar,
        calendar_dates=schedule.calendar_dates,
        timezone=schedule.timezone,
        missing_stop_ids=schedule.missing_stop_ids,
        stop_details=schedule.stop_details,
        shapes=schedule.shapes,
    )
    catalogs: dict[str, RouteCatalog] = {}
    failed_journeys: set[str] = set()
    for journey_id, journey in journeys.items():
        try:
            catalogs[journey_id] = map_schedule.route_catalog(
                journey, feed_id, feed_name
            )
        except Exception:
            failed_journeys.add(journey_id)
    return catalogs, failed_journeys
