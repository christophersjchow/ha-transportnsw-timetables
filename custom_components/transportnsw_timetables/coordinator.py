"""Coordinate shared timetables and realtime updates for configured journeys."""

from __future__ import annotations

import asyncio
import base64
import binascii
import logging
from datetime import datetime
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import (
    DataUpdateCoordinator,
    UpdateFailed,
)
from homeassistant.util import dt as dt_util

from .api import TfNSWApiError, TfNSWClient
from .const import (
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
    parse_trip_updates,
    parse_vehicle_positions,
)
from .departure_boards import BoardDeparture, merge_platforms, parse_departure_board
from .schedule_acquisition import (
    ScheduleAcquisition,
    async_get_schedule_acquisition,
)

_LOGGER = logging.getLogger(__name__)


class TransportNSWCoordinator(DataUpdateCoordinator[dict[str, list[dict[str, Any]]]]):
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
    ) -> None:
        """Initialize the coordinator."""
        super().__init__(
            hass,
            logger=_LOGGER,
            name="Transport NSW Timetables",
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
        self._schedule_loaded_at: datetime | None = None
        self._cached_bundle: bytes | None = None
        self._cached_loaded_at: datetime | None = None
        self._schedule_retry_after: datetime | None = None
        self._vehicle_positions_retry_after: datetime | None = None
        self._departure_boards: dict[str, list[BoardDeparture]] = {}
        self._departure_boards_updated_at: dict[str, datetime] = {}
        self._departure_boards_retry_after: dict[str, datetime] = {}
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
        except HomeAssistantError, OSError, ValueError, TypeError, KeyError:
            # Storage failures should fall through to the provider.
            _LOGGER.warning("Could not read the cached TfNSW timetable")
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
            self._schedule_loaded_at = self._cached_loaded_at
            self._cached_bundle = None
            self._cached_loaded_at = None
            self._log_missing_stop_ids(self.schedule)
        except (ValueError, OSError, EOFError, RuntimeError) as err:
            _LOGGER.warning("Ignoring an invalid cached TfNSW timetable: %s", err)
            self._cached_bundle = None
            self._cached_loaded_at = None
            self._schedule_loaded_at = None

    # TODO: Remove this baseline exception when refresh stages are extracted (task F).
    async def _async_update_data(  # noqa: C901
        self,
    ) -> dict[str, list[dict[str, Any]]]:
        """Refresh realtime data and download each timetable at most daily."""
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
        if refresh_due and retry_ready:
            try:

                async def parse_schedule(bundle: bytes) -> GtfsSchedule:
                    return await self.hass.async_add_executor_job(
                        GtfsSchedule.from_zip, bundle, self.stop_ids
                    )

                acquired = await self.schedule_acquisition.async_acquire(
                    self.client, parse_schedule, consume_handoff=True
                )
                loaded_at = acquired.fetched_at.astimezone(dt_util.now().tzinfo)
                self.schedule = acquired.value
                self._log_missing_stop_ids(self.schedule)
                self._schedule_loaded_at = loaded_at
                self._cached_bundle = None
                self._cached_loaded_at = None
                self._schedule_retry_after = None
                # A successful provider result supersedes any older stored
                # cache even if a prior Store read failed and this write does too.
                self._cache_loaded = True
                try:
                    cache = await self.hass.async_add_executor_job(
                        _encode_schedule_bundle, acquired.bundle, loaded_at
                    )
                    await self._store.async_save(cache)
                except HomeAssistantError, OSError, TypeError, ValueError:
                    # A write failure must not discard the fresh schedule.
                    _LOGGER.warning("Could not persist the TfNSW timetable cache")
            except (TfNSWApiError, ValueError, OSError) as err:
                self._schedule_retry_after = now + SCHEDULE_RETRY_INTERVAL
                await self._async_restore_cached_schedule()
                if self.schedule is None:
                    raise UpdateFailed(
                        f"Could not load the TfNSW timetable: {err}"
                    ) from err
                _LOGGER.warning(
                    "Could not refresh the TfNSW timetable; using the cached copy: %s",
                    err,
                )

        try:
            payload = await self.client.async_get_trip_updates()
            realtime = await self.hass.async_add_executor_job(
                parse_trip_updates, payload
            )
        except (TfNSWApiError, ValueError, OSError) as err:
            raise UpdateFailed(f"Could not refresh TfNSW realtime data: {err}") from err

        vehicle_occupancy: dict[tuple[str, str], str] = {}
        if (
            self._vehicle_positions_retry_after is None
            or now >= self._vehicle_positions_retry_after
        ):
            try:
                position_payload = await self.client.async_get_vehicle_positions()
                vehicle_occupancy = await self.hass.async_add_executor_job(
                    parse_vehicle_positions, position_payload
                )
                self._vehicle_positions_retry_after = None
            except (TfNSWApiError, ValueError, OSError) as err:
                self._vehicle_positions_retry_after = (
                    now + VEHICLE_POSITIONS_RETRY_INTERVAL
                )
                if isinstance(err, TfNSWApiError) and err.status in {401, 403}:
                    _LOGGER.warning(
                        "TfNSW vehicle positions are unavailable for %s "
                        "(HTTP %s); check API product access and request limits. "
                        "Departures will continue without this occupancy data.",
                        self.feed_name,
                        err.status,
                    )
                else:
                    _LOGGER.warning(
                        "Could not refresh TfNSW vehicle positions for %s; "
                        "departures will continue without this occupancy data: %s",
                        self.feed_name,
                        err,
                    )

        if self.schedule is None:
            raise UpdateFailed("The TfNSW timetable is not available")
        departures = await self.hass.async_add_executor_job(
            self.schedule.journeys,
            dt_util.now(),
            realtime,
            self.journeys,
            vehicle_occupancy,
        )
        await self._async_refresh_departure_boards(now, departures)
        for journey_id, items in departures.items():
            origin_stop_id = self.journeys[journey_id].origin_stop_id
            enriched = merge_platforms(
                items, self._departure_boards.get(origin_stop_id, [])
            )
            live_matches = sum(
                1
                for original, updated in zip(items, enriched, strict=True)
                if updated.get("platform")
                and updated.get("platform") != original.get("platform")
            )
            _LOGGER.debug(
                "Added %d live platform(s) to %d departures on %s from origin stop %s",
                live_matches,
                len(enriched),
                self.feed_name,
                origin_stop_id,
            )
            board = self._departure_boards.get(origin_stop_id, [])
            _LOGGER.debug(
                "Platform lookup for %s origin stop %s: board lines=%s; "
                "upcoming trips=%s",
                self.feed_name,
                origin_stop_id,
                sorted({event.line for event in board}),
                [f"{item.get('line')}@{item.get('scheduled')}" for item in items[:5]],
            )
            departures[journey_id] = enriched
        return departures

    async def _async_refresh_departure_boards(
        self,
        now: datetime,
        departures: dict[str, list[dict[str, Any]]],
    ) -> None:
        """Refresh one shared station board per distinct journey origin when due."""
        if self.feed_id == "buses":
            return
        fetch_board = getattr(self.client, "async_get_departure_board", None)
        if not callable(fetch_board):
            return
        due: list[tuple[str, datetime]] = []
        for stop_id in sorted(self.origin_stop_ids):
            updated_at = self._departure_boards_updated_at.get(stop_id)
            retry_after = self._departure_boards_retry_after.get(stop_id)
            if (
                updated_at is None
                or now - updated_at >= DEPARTURE_BOARD_REFRESH_INTERVAL
            ) and (retry_after is None or now >= retry_after):
                query_times = []
                for journey_id, journey in self.journeys.items():
                    if journey.origin_stop_id != stop_id:
                        continue
                    for item in departures.get(journey_id, []):
                        scheduled_value = item.get("scheduled")
                        if (
                            isinstance(scheduled_value, str)
                            and (scheduled := dt_util.parse_datetime(scheduled_value))
                            is not None
                            and scheduled >= now
                        ):
                            query_times.append(scheduled)
                query_at = min(query_times, default=now)
                due.append((stop_id, query_at))
        await asyncio.gather(
            *(
                self._async_refresh_departure_board(stop_id, now, query_at)
                for stop_id, query_at in due
            )
        )

    async def _async_refresh_departure_board(
        self, stop_id: str, now: datetime, query_at: datetime
    ) -> None:
        """Fetch and parse one origin's platform assignments, keeping failures optional."""
        try:
            if self.schedule is None or stop_id not in self.schedule.stops:
                return
            stop_name = self.schedule.stops[stop_id].name
            payload = await self.client.async_get_departure_board(stop_name, query_at)
            board = await self.hass.async_add_executor_job(
                parse_departure_board, payload
            )
            board_lines: dict[str, list[datetime]] = {}
            for event in board:
                board_lines.setdefault(event.line, []).append(event.scheduled)
            board_summary = [
                (
                    f"{line} ({len(times)}; "
                    f"{min(times).isoformat()}..{max(times).isoformat()})"
                )
                for line, times in sorted(board_lines.items())
            ]
            _LOGGER.debug(
                "Parsed %d live platform event(s) for %s origin stop %s at %s: %s",
                len(board),
                self.feed_name,
                stop_id,
                query_at.isoformat(),
                board_summary,
            )
        except (TfNSWApiError, ValueError, OSError) as err:
            self._departure_boards.pop(stop_id, None)
            self._departure_boards_retry_after[stop_id] = (
                now + DEPARTURE_BOARD_RETRY_INTERVAL
            )
            if isinstance(err, TfNSWApiError) and err.status in {401, 403}:
                _LOGGER.warning(
                    "TfNSW departure-board data is unavailable for %s (HTTP %s); "
                    "check Trip Planner API access. Departures continue without "
                    "live platform data.",
                    self.feed_name,
                    err.status,
                )
            else:
                _LOGGER.warning(
                    "Could not refresh the TfNSW departure board for %s at origin "
                    "stop %s; departures continue without live platform data: %s",
                    self.feed_name,
                    stop_id,
                    err,
                )
            return

        self._departure_boards[stop_id] = board
        self._departure_boards_updated_at[stop_id] = now
        self._departure_boards_retry_after.pop(stop_id, None)


def _decode_schedule_bundle(encoded: str) -> bytes:
    """Decode a stored schedule away from Home Assistant's event loop."""
    return base64.b64decode(encoded, validate=True)


def _encode_schedule_bundle(bundle: bytes, loaded_at: datetime) -> dict[str, str]:
    """Encode a schedule archive for the existing HA Store payload format."""
    return {
        "bundle": base64.b64encode(bundle).decode("ascii"),
        "loaded_at": loaded_at.isoformat(),
    }
