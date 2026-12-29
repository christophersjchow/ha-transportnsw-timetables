"""Tests for the asynchronous TfNSW HTTP client."""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from aiohttp import ClientError
import pytest

from custom_components.transportnsw_timetables.api import (
    TfNSWApiError,
    TfNSWClient,
    TfNSWRateLimiter,
)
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


class _QueueSession:
    """A session fake that returns successive bodies for a multi-step lookup."""

    def __init__(self, responses: list[_Response]) -> None:
        self.responses = responses
        self.requests: list[tuple[str, dict[str, Any]]] = []

    def get(self, url: str, **kwargs: Any) -> _Response:
        self.requests.append((url, kwargs))
        return self.responses.pop(0)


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

    assert await client.async_get_vehicle_positions() == b"payload"
    assert session.request[0] == "http://mock/v2/gtfs/vehiclepos/sydneytrains"


@pytest.mark.asyncio
async def test_client_requests_departure_board_with_station_and_local_time() -> None:
    """A GTFS stop name resolves to the Trip Planner ID before querying its board."""
    session = _QueueSession(
        [
            _Response(
                200,
                b'{"locations":[{"id":"10101229","name":"Parramatta Station, Parramatta",'
                b'"disassembledName":"Parramatta Station","type":"stop","isBest":true}]}',
            ),
            _Response(200),
            _Response(200),
        ]
    )
    client = TfNSWClient(
        session, "secret", FEEDS["sydneytrains"], base_url="http://mock/"
    )

    assert (
        await client.async_get_departure_board(
            "Parramatta Station",
            datetime(2026, 12, 29, 13, 14, tzinfo=ZoneInfo("Australia/Sydney")),
        )
        == b"payload"
    )

    assert session.requests[0][0] == "http://mock/v1/tp/stop_finder"
    assert session.requests[0][1]["params"] == {
        "outputFormat": "rapidJSON",
        "type_sf": "any",
        "odvSugMacro": "1",
        "name_sf": "Parramatta Station",
        "coordOutputFormat": "EPSG:4326",
        "anyMaxSizeHitList": "10",
        "TfNSWSF": "true",
    }
    assert session.requests[1][0] == "http://mock/v1/tp/departure_mon"
    assert session.requests[1][1]["headers"]["Authorization"] == "apikey secret"
    assert session.requests[1][1]["headers"]["Accept"] == "application/json"
    assert session.requests[1][1]["params"] == {
        "outputFormat": "rapidJSON",
        "coordOutputFormat": "EPSG:4326",
        "mode": "direct",
        "type_dm": "stop",
        "name_dm": "10101229",
        "depArrMacro": "dep",
        "itdDate": "20261229",
        "itdTime": "1314",
        "TfNSWDM": "true",
    }
    assert session.requests[1][1]["timeout"].total == 20

    await client.async_get_departure_board(
        "Parramatta Station",
        datetime(2026, 12, 29, 13, 19, tzinfo=ZoneInfo("Australia/Sydney")),
    )
    assert len(session.requests) == 3
    assert session.requests[2][1]["params"]["name_dm"] == "10101229"


@pytest.mark.asyncio
async def test_client_reports_unresolved_station_with_safe_candidates() -> None:
    """An unresolved station error includes concise, credential-free candidates."""
    session = _QueueSession(
        [
            _Response(
                200,
                b'{"locations":[{"id":"poi-1","name":"Parramatta","type":"poi"}]}',
            )
        ]
    )
    client = TfNSWClient(
        session, "secret", FEEDS["sydneytrains"], base_url="http://mock/"
    )

    with pytest.raises(
        TfNSWApiError,
        match="results: poi id=poi-1 name=Parramatta",
    ):
        await client.async_get_departure_board(
            "Parramatta Station",
            datetime(2026, 12, 29, 13, 14, tzinfo=ZoneInfo("Australia/Sydney")),
        )


@pytest.mark.parametrize(
    ("feed_id", "schedule_path", "realtime_path", "vehicle_positions_path"),
    [
        (
            "sydneytrains",
            "/v1/gtfs/schedule/sydneytrains",
            "/v2/gtfs/realtime/sydneytrains",
            "/v2/gtfs/vehiclepos/sydneytrains",
        ),
        (
            "metro",
            "/v2/gtfs/schedule/metro",
            "/v2/gtfs/realtime/metro",
            "/v2/gtfs/vehiclepos/metro",
        ),
        (
            "buses",
            "/v1/gtfs/schedule/buses",
            "/v1/gtfs/realtime/buses",
            "/v1/gtfs/vehiclepos/buses",
        ),
        (
            "sydneyferries",
            "/v1/gtfs/schedule/ferries/sydneyferries",
            "/v1/gtfs/realtime/ferries/sydneyferries",
            "/v1/gtfs/vehiclepos/ferries/sydneyferries",
        ),
        (
            "sydney_lightrail_innerwest",
            "/v1/gtfs/schedule/lightrail/innerwest",
            "/v2/gtfs/realtime/lightrail/innerwest",
            "/v2/gtfs/vehiclepos/lightrail/innerwest",
        ),
        (
            "sydney_lightrail_cbdandsoutheast",
            "/v1/gtfs/schedule/lightrail/cbdandsoutheast",
            "/v1/gtfs/realtime/lightrail/cbdandsoutheast",
            "/v1/gtfs/vehiclepos/lightrail/cbdandsoutheast",
        ),
        (
            "parramatta_lightrail",
            "/v1/gtfs/schedule/lightrail/parramatta",
            "/v1/gtfs/realtime/lightrail/parramatta",
            "/v1/gtfs/vehiclepos/lightrail/parramatta",
        ),
    ],
)
@pytest.mark.asyncio
async def test_mode_feed_endpoints(
    feed_id: str,
    schedule_path: str,
    realtime_path: str,
    vehicle_positions_path: str,
) -> None:
    """Each mode selector uses matching schedule and realtime endpoints."""
    session = _Session(_Response(200))
    client = TfNSWClient(session, "secret", FEEDS[feed_id], base_url="http://mock/")

    await client.async_get_schedule()
    assert session.request is not None
    assert session.request[0] == f"http://mock{schedule_path}"

    await client.async_get_trip_updates()
    assert session.request is not None
    assert session.request[0] == f"http://mock{realtime_path}"

    await client.async_get_vehicle_positions()
    assert session.request is not None
    assert session.request[0] == f"http://mock{vehicle_positions_path}"


@pytest.mark.asyncio
async def test_clients_share_a_request_rate_limiter() -> None:
    """Concurrent feeds space requests under TfNSW's five-per-second limit."""

    class TimedSession:
        def __init__(self) -> None:
            self.request_times: list[float] = []

        def get(self, url: str, **kwargs: Any) -> _Response:
            self.request_times.append(asyncio.get_running_loop().time())
            return _Response(200)

    session = TimedSession()
    rate_limiter = TfNSWRateLimiter(minimum_interval=0.21)
    clients = [
        TfNSWClient(session, "secret", FEEDS[feed_id], rate_limiter=rate_limiter)
        for feed_id in ("buses", "metro", "sydneytrains", "sydneyferries")
    ]

    await asyncio.gather(*(client.async_get_vehicle_positions() for client in clients))

    assert len(session.request_times) == 4
    assert all(
        later - earlier >= 0.20
        for earlier, later in zip(session.request_times, session.request_times[1:])
    )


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
