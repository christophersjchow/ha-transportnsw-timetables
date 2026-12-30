"""Small asynchronous client for TfNSW GTFS feeds."""

from __future__ import annotations

import asyncio
import hashlib
from datetime import datetime
from zoneinfo import ZoneInfo

from aiohttp import ClientError, ClientSession, ClientTimeout

from .const import API_BASE_URL, FeedDefinition
from .departure_boards import parse_stop_finder, summarize_stop_finder

_SYDNEY = ZoneInfo("Australia/Sydney")


class TfNSWApiError(Exception):
    """Raised when TfNSW rejects a request or returns an unusable response."""

    def __init__(self, message: str, *, status: int | None = None) -> None:
        """Initialize the API error."""
        super().__init__(message)
        self.status = status


class TfNSWRateLimiter:
    """Keep requests sharing an API key below TfNSW's five-per-second limit."""

    def __init__(self, minimum_interval: float = 0.21) -> None:
        """Initialize a small spacing limiter for one API key."""
        self._minimum_interval = minimum_interval
        self._lock = asyncio.Lock()
        self._last_request = 0.0

    async def async_acquire(self) -> None:
        """Wait until this request is spaced from the previous one."""
        async with self._lock:
            loop = asyncio.get_running_loop()
            wait = self._minimum_interval - (loop.time() - self._last_request)
            if self._last_request and wait > 0:
                await asyncio.sleep(wait)
            self._last_request = loop.time()


class TfNSWClient:
    """Fetch one matching static schedule and realtime trip-updates feed."""

    def __init__(
        self,
        session: ClientSession,
        api_key: str,
        feed: FeedDefinition,
        *,
        base_url: str = API_BASE_URL,
        rate_limiter: TfNSWRateLimiter | None = None,
    ) -> None:
        """Initialize the client."""
        self._session = session
        self._feed = feed
        self._base_url = base_url.rstrip("/")
        self._rate_limiter = rate_limiter or TfNSWRateLimiter()
        self._credential_fingerprint = hashlib.sha256(
            api_key.encode("utf-8")
        ).hexdigest()
        self._departure_stop_ids: dict[str, str] = {}
        self._headers = {
            "Authorization": f"apikey {api_key}",
            "Accept": "application/octet-stream",
        }

    @property
    def schedule_scope(self) -> tuple[str, str, str]:
        """Return a non-secret identity for shared schedule work."""
        return self._base_url, self._credential_fingerprint, self._feed.feed_id

    async def _get(
        self,
        path: str,
        *,
        params: dict[str, str] | None = None,
        accept: str = "application/octet-stream",
        timeout: int = 120,
    ) -> bytes:
        """Return a TfNSW response body."""
        await self._rate_limiter.async_acquire()
        headers = {**self._headers, "Accept": accept}
        try:
            async with self._session.get(
                f"{self._base_url}{path}",
                headers=headers,
                params=params,
                timeout=ClientTimeout(total=timeout),
            ) as response:
                if response.status in (401, 403):
                    raise TfNSWApiError(
                        "TfNSW rejected the API key", status=response.status
                    )
                if response.status == 429:
                    raise TfNSWApiError(
                        "TfNSW rate limit reached", status=response.status
                    )
                response.raise_for_status()
                return await response.read()
        except TfNSWApiError:
            raise
        except (ClientError, TimeoutError) as err:
            raise TfNSWApiError("Could not connect to TfNSW") from err

    async def async_get_schedule(self) -> bytes:
        """Fetch the selected feed's static GTFS archive."""
        return await self._get(self._feed.schedule_path)

    async def async_get_trip_updates(self) -> bytes:
        """Fetch the selected feed's GTFS Realtime trip-updates feed."""
        return await self._get(self._feed.trip_updates_path)

    async def async_get_vehicle_positions(self) -> bytes:
        """Fetch the selected feed's GTFS Realtime vehicle-position feed."""
        return await self._get(self._feed.vehicle_positions_path)

    async def async_get_departure_board(self, stop_name: str, when: datetime) -> bytes:
        """Fetch a station board after resolving its GTFS name to a Trip Planner ID."""
        cache_key = stop_name.strip().casefold()
        stop_id = self._departure_stop_ids.get(cache_key)
        if stop_id is None:
            finder_payload = await self._get(
                "/v1/tp/stop_finder",
                params={
                    "outputFormat": "rapidJSON",
                    "type_sf": "any",
                    "odvSugMacro": "1",
                    "name_sf": stop_name,
                    "coordOutputFormat": "EPSG:4326",
                    "anyMaxSizeHitList": "10",
                    "TfNSWSF": "true",
                },
                accept="application/json",
                timeout=20,
            )
            stop_id = parse_stop_finder(finder_payload, stop_name)
            if stop_id is None:
                results = summarize_stop_finder(finder_payload)
                raise TfNSWApiError(
                    f"Could not resolve station {stop_name!r} in TfNSW Stop Finder "
                    f"(results: {results})"
                )
            self._departure_stop_ids[cache_key] = stop_id

        local_when = when.astimezone(_SYDNEY)
        return await self._get(
            "/v1/tp/departure_mon",
            params={
                "outputFormat": "rapidJSON",
                "coordOutputFormat": "EPSG:4326",
                "mode": "direct",
                "type_dm": "stop",
                "name_dm": stop_id,
                "depArrMacro": "dep",
                "itdDate": local_when.strftime("%Y%m%d"),
                "itdTime": local_when.strftime("%H%M"),
                "TfNSWDM": "true",
            },
            accept="application/json",
            timeout=20,
        )
