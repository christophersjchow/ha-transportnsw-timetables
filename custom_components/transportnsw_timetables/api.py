"""Small asynchronous client for the TfNSW GTFS feeds."""

from __future__ import annotations

from aiohttp import ClientError, ClientSession, ClientTimeout

from .const import SCHEDULE_URL, TRIP_UPDATES_URL


class TfNSWApiError(Exception):
    """Raised when TfNSW rejects a request or returns an unusable response."""

    def __init__(self, message: str, *, status: int | None = None) -> None:
        """Initialize the API error."""
        super().__init__(message)
        self.status = status


class TfNSWClient:
    """Fetch the timetable bundle and its matching realtime trip updates."""

    def __init__(self, session: ClientSession, api_key: str) -> None:
        """Initialize the client."""
        self._session = session
        self._headers = {
            "Authorization": f"apikey {api_key}",
            "Accept": "application/octet-stream",
        }

    async def _get(self, url: str) -> bytes:
        """Return a binary TfNSW response."""
        try:
            async with self._session.get(
                url,
                headers=self._headers,
                timeout=ClientTimeout(total=120),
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
        """Fetch the Sydney Trains GTFS schedule archive."""
        return await self._get(SCHEDULE_URL)

    async def async_get_trip_updates(self) -> bytes:
        """Fetch the matching Sydney Trains GTFS Realtime trip-updates feed."""
        return await self._get(TRIP_UPDATES_URL)
