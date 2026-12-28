"""Coordinate timetable caching and realtime refreshes."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import (
    DataUpdateCoordinator,
    UpdateFailed,
)
from homeassistant.util import dt as dt_util

from .api import TfNSWApiError, TfNSWClient
from .const import (
    DEFAULT_SCAN_INTERVAL,
    SCHEDULE_REFRESH_INTERVAL,
    SCHEDULE_RETRY_INTERVAL,
)
from .gtfs import GtfsSchedule, parse_trip_updates

_LOGGER = logging.getLogger(__name__)


class TransportNSWCoordinator(DataUpdateCoordinator[dict[str, list[dict]]]):
    """Share one daily timetable cache and one realtime request among station entities."""

    def __init__(
        self,
        hass: HomeAssistant,
        client: TfNSWClient,
        stop_ids: set[str],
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

    async def _async_update_data(self) -> dict[str, list[dict]]:
        """Refresh realtime data and only redownload the timetable once a day."""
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
                self.schedule = await self.hass.async_add_executor_job(
                    GtfsSchedule.from_zip, bundle, self.stop_ids
                )
                self._schedule_loaded_at = now
                self._schedule_retry_after = None
            except (TfNSWApiError, ValueError, OSError) as err:
                if self.schedule is None:
                    raise UpdateFailed(
                        f"Could not load the TfNSW timetable: {err}"
                    ) from err
                self._schedule_retry_after = now + SCHEDULE_RETRY_INTERVAL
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
            raise UpdateFailed(
                f"Could not refresh TfNSW realtime data: {err}"
            ) from err

        timezone = dt_util.get_time_zone(self.hass.config.time_zone)
        if timezone is None:
            timezone = ZoneInfo("Australia/Sydney")
        return self.schedule.departures(now, timezone, realtime)
