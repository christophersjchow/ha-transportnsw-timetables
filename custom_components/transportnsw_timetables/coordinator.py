"""Coordinate persisted schedules and realtime departure refreshes."""

from __future__ import annotations

import base64
import binascii
import logging
from datetime import datetime

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import (
    DataUpdateCoordinator,
    UpdateFailed,
)
from homeassistant.util import dt as dt_util

from .api import TfNSWApiError, TfNSWClient
from .const import (
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    SCHEDULE_REFRESH_INTERVAL,
    SCHEDULE_RETRY_INTERVAL,
)
from .gtfs import GtfsSchedule, parse_trip_updates

_LOGGER = logging.getLogger(__name__)


class TransportNSWCoordinator(DataUpdateCoordinator[dict[str, list[dict]]]):
    """Share one cached timetable and one realtime request among station entities."""

    def __init__(
        self,
        hass: HomeAssistant,
        client: TfNSWClient,
        stop_ids: set[str],
        entry_id: str,
    ) -> None:
        """Initialize the coordinator."""
        super().__init__(
            hass,
            logger=_LOGGER,
            name="Transport NSW Timetables",
            update_interval=DEFAULT_SCAN_INTERVAL,
        )
        self.client = client
        self.stop_ids = stop_ids
        self.schedule: GtfsSchedule | None = None
        self._schedule_loaded_at: datetime | None = None
        self._schedule_retry_after: datetime | None = None
        self._store: Store[dict[str, str]] = Store(
            hass, 1, f"{DOMAIN}_{entry_id}_schedule"
        )
        self._cache_loaded = False

    async def _async_load_cached_schedule(self) -> None:
        """Restore a stored timetable before the first realtime refresh."""
        if self._cache_loaded:
            return
        self._cache_loaded = True
        cached = await self._store.async_load()
        if not isinstance(cached, dict):
            return
        encoded = cached.get("bundle")
        loaded_at = cached.get("loaded_at")
        if not isinstance(encoded, str) or not isinstance(loaded_at, str):
            return
        try:
            bundle = base64.b64decode(encoded, validate=True)
            timestamp = dt_util.parse_datetime(loaded_at)
            if timestamp is None:
                raise ValueError("Invalid stored timetable timestamp")
            self.schedule = await self.hass.async_add_executor_job(
                GtfsSchedule.from_zip, bundle, self.stop_ids
            )
            self._schedule_loaded_at = timestamp
        except (ValueError, binascii.Error, OSError) as err:
            _LOGGER.warning("Ignoring an invalid cached TfNSW timetable: %s", err)

    async def _async_update_data(self) -> dict[str, list[dict]]:
        """Refresh realtime data and only redownload the timetable once a day."""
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
                bundle = await self.client.async_get_schedule()
                schedule = await self.hass.async_add_executor_job(
                    GtfsSchedule.from_zip, bundle, self.stop_ids
                )
                loaded_at = dt_util.now()
                self.schedule = schedule
                self._schedule_loaded_at = loaded_at
                self._schedule_retry_after = None
                try:
                    await self._store.async_save(
                        {
                            "bundle": base64.b64encode(bundle).decode("ascii"),
                            "loaded_at": loaded_at.isoformat(),
                        }
                    )
                except OSError, TypeError:
                    _LOGGER.warning("Could not persist the TfNSW timetable cache")
            except (TfNSWApiError, ValueError, OSError) as err:
                self._schedule_retry_after = now + SCHEDULE_RETRY_INTERVAL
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

        if self.schedule is None:
            raise UpdateFailed("The TfNSW timetable is not available")
        return self.schedule.departures(dt_util.now(), self.schedule.timezone, realtime)
