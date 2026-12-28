"""Tests for the asynchronous TfNSW HTTP client."""

from __future__ import annotations

from typing import Any

from aiohttp import ClientError
import pytest

from custom_components.transportnsw_timetables.api import TfNSWApiError, TfNSWClient
from custom_components.transportnsw_timetables.const import FEEDS


class _Response:
    """Minimal aiohttp response fake."""

    def __init__(self, status: int, body: bytes = b"payload") -> None:
        self.status = status
        self.body = body

    async def __aenter__(self) -> _Response:
        return self

    async def __aexit__(self, *args: Any) -> None:
        return None

    def raise_for_status(self) -> None:
        if self.status >= 400:
            raise ClientError(f"HTTP {self.status}")

    async def read(self) -> bytes:
        return self.body


class _Session:
    """Minimal aiohttp session fake."""

    def __init__(self, response: _Response | Exception) -> None:
        self.response = response
        self.request: tuple[str, dict[str, Any]] | None = None

    def get(self, url: str, **kwargs: Any) -> _Response:
        self.request = (url, kwargs)
        if isinstance(self.response, Exception):
            raise self.response
        return self.response


@pytest.mark.asyncio
async def test_client_requests_matching_feed_endpoints() -> None:
    """The schedule and realtime paths use the chosen feed and API key."""
    session = _Session(_Response(200))
    client = TfNSWClient(
        session, "secret", FEEDS["sydneytrains"], base_url="http://mock/"
    )

    assert await client.async_get_schedule() == b"payload"
    assert session.request is not None
    assert session.request[0] == "http://mock/v1/gtfs/schedule/sydneytrains"
    assert session.request[1]["headers"]["Authorization"] == "apikey secret"
    assert session.request[1]["timeout"].total == 120

    assert await client.async_get_trip_updates() == b"payload"
    assert session.request[0] == "http://mock/v2/gtfs/realtime/sydneytrains"


@pytest.mark.parametrize(
    ("feed_id", "schedule_path", "realtime_path"),
    [
        (
            "sydney_lightrail_innerwest",
            "/v1/gtfs/schedule/lightrail/innerwest",
            "/v2/gtfs/realtime/lightrail/innerwest",
        ),
        (
            "sydney_lightrail_cbdandsoutheast",
            "/v1/gtfs/schedule/lightrail/cbdandsoutheast",
            "/v1/gtfs/realtime/lightrail/cbdandsoutheast",
        ),
        (
            "parramatta_lightrail",
            "/v1/gtfs/schedule/lightrail/parramatta",
            "/v1/gtfs/realtime/lightrail/parramatta",
        ),
    ],
)
@pytest.mark.asyncio
async def test_light_rail_feed_endpoint_pairs(
    feed_id: str, schedule_path: str, realtime_path: str
) -> None:
    """Each light rail selector uses its matching official schedule/RT pair."""
    session = _Session(_Response(200))
    client = TfNSWClient(session, "secret", FEEDS[feed_id], base_url="http://mock/")

    await client.async_get_schedule()
    assert session.request is not None
    assert session.request[0] == f"http://mock{schedule_path}"

    await client.async_get_trip_updates()
    assert session.request is not None
    assert session.request[0] == f"http://mock{realtime_path}"


@pytest.mark.parametrize("status", [401, 403])
@pytest.mark.asyncio
async def test_client_reports_auth_error(status: int) -> None:
    """Authentication errors remain distinguishable for the config flow."""
    client = TfNSWClient(_Session(_Response(status)), "secret", FEEDS["metro"])

    with pytest.raises(TfNSWApiError) as error:
        await client.async_get_schedule()

    assert error.value.status == status


@pytest.mark.asyncio
async def test_client_reports_rate_limit() -> None:
    """A 429 response has an explicit rate-limit message."""
    client = TfNSWClient(_Session(_Response(429)), "secret", FEEDS["buses"])

    with pytest.raises(TfNSWApiError, match="rate limit"):
        await client.async_get_trip_updates()


@pytest.mark.parametrize("error", [ClientError("broken"), TimeoutError()])
@pytest.mark.asyncio
async def test_client_wraps_network_errors(error: Exception) -> None:
    """Network and timeout failures have a stable integration error."""
    client = TfNSWClient(_Session(error), "secret", FEEDS["sydneyferries"])

    with pytest.raises(TfNSWApiError, match="Could not connect"):
        await client.async_get_schedule()
