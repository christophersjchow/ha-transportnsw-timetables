"""Shared schedule request, limiter, handoff and cancellation tests."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock

import pytest

from custom_components.transportnsw_timetables.const import FEEDS
from custom_components.transportnsw_timetables.schedule_acquisition import (
    ScheduleAcquisition,
    async_get_schedule_acquisition,
)


class _Client:
    """Schedule client with a controllable response and explicit scope."""

    def __init__(
        self,
        scope: tuple[str, str, str],
        payload: bytes = b"archive",
        *,
        gate: asyncio.Event | None = None,
        started: asyncio.Event | None = None,
    ) -> None:
        self.schedule_scope = scope
        self.payload = payload
        self.gate = gate
        self.started = started
        self.calls = 0

    async def async_get_schedule(self) -> bytes:
        """Count and optionally hold a simulated schedule request."""
        self.calls += 1
        if self.started is not None:
            self.started.set()
        if self.gate is not None:
            await self.gate.wait()
        return self.payload


async def _identity(bundle: bytes) -> bytes:
    """Return bytes unchanged as a small successful archive validator."""
    return bundle


async def test_same_scope_archive_is_validated_and_handed_off(hass) -> None:
    """Wizard and runtime consumers can validate one downloaded revision."""
    service = ScheduleAcquisition(hass)
    client = _Client(("https://provider", "key-hash", "metro"))
    validation_results: list[bytes] = []

    async def validate(bundle: bytes) -> str:
        validation_results.append(bundle)
        return f"selected:{len(validation_results)}"

    wizard = await service.async_acquire(client, validate)
    runtime = await service.async_acquire(client, validate, consume_handoff=True)

    assert client.calls == 1
    assert wizard.bundle == runtime.bundle == b"archive"
    assert wizard.revision == runtime.revision
    assert wizard.fetched_at == runtime.fetched_at
    assert wizard.value == "selected:1"
    assert runtime.value == "selected:2"
    assert validation_results == [b"archive", b"archive"]
    assert service._archives == {}


async def test_concurrent_same_scope_requests_are_coalesced(hass) -> None:
    """Two consumers share the HTTP request but run their own validators."""
    service = ScheduleAcquisition(hass)
    gate = asyncio.Event()
    started = asyncio.Event()
    scope = ("https://provider", "key-hash", "buses")
    first = _Client(scope, gate=gate, started=started)
    second = _Client(scope, b"unused")
    first_result = asyncio.create_task(service.async_acquire(first, _identity))
    second_result = asyncio.create_task(service.async_acquire(second, _identity))

    await asyncio.wait_for(started.wait(), timeout=1)
    gate.set()
    acquired_first, acquired_second = await asyncio.gather(first_result, second_result)

    assert first.calls == 1
    assert second.calls == 0
    assert acquired_first.bundle == acquired_second.bundle == b"archive"
    assert acquired_first.revision == acquired_second.revision


async def test_cancelled_waiter_does_not_cancel_shared_download(hass) -> None:
    """A closed flow cannot cancel a setup waiter sharing its request."""
    service = ScheduleAcquisition(hass)
    gate = asyncio.Event()
    started = asyncio.Event()
    scope = ("https://provider", "key-hash", "trains")
    first = _Client(scope, gate=gate, started=started)
    second = _Client(scope)
    abandoned = asyncio.create_task(service.async_acquire(first, _identity))
    remaining = asyncio.create_task(service.async_acquire(second, _identity))

    await asyncio.wait_for(started.wait(), timeout=1)
    abandoned.cancel()
    with pytest.raises(asyncio.CancelledError):
        await abandoned
    gate.set()

    result = await asyncio.wait_for(remaining, timeout=1)
    await asyncio.sleep(0)
    assert result.bundle == b"archive"
    assert first.calls == 1
    assert second.calls == 0
    assert service._inflight == {}


async def test_failed_validation_is_not_handed_off(hass) -> None:
    """Malformed provider data is retried and never becomes a cache hit."""
    service = ScheduleAcquisition(hass)
    client = _Client(("https://provider", "key-hash", "ferries"), b"broken")

    async def reject_broken(bundle: bytes) -> bytes:
        if bundle == b"broken":
            raise ValueError("invalid archive")
        return bundle

    with pytest.raises(ValueError, match="invalid archive"):
        await service.async_acquire(client, reject_broken)
    assert service._archives == {}

    client.payload = b"valid"
    result = await service.async_acquire(client, reject_broken)
    assert result.bundle == b"valid"
    assert client.calls == 2


async def test_cached_archive_value_error_refreshes_the_archive(hass) -> None:
    """An expected archive validation failure drops and replaces the handoff."""
    service = ScheduleAcquisition(hass)
    client = _Client(("https://provider", "key-hash", "ferries"), b"old")
    await service.async_acquire(client, _identity)

    async def validate_current(bundle: bytes) -> bytes:
        if bundle == b"old":
            raise ValueError("selected data is invalid")
        return bundle

    client.payload = b"new"
    result = await service.async_acquire(client, validate_current)

    assert result.bundle == b"new"
    assert client.calls == 2
    assert len(service._expiry_callbacks) == 1


async def test_unexpected_cached_validator_error_propagates(hass) -> None:
    """Programming failures are not treated as provider archive corruption."""
    service = ScheduleAcquisition(hass)
    client = _Client(("https://provider", "key-hash", "ferries"))
    await service.async_acquire(client, _identity)

    async def fail_unexpectedly(_bundle: bytes) -> bytes:
        raise RuntimeError("bug in validator")

    with pytest.raises(RuntimeError, match="bug in validator"):
        await service.async_acquire(client, fail_unexpectedly)

    assert client.calls == 1
    assert len(service._archives) == 1


async def test_abandoned_handoff_expires_without_another_acquire(hass) -> None:
    """The TTL timer releases bytes after flow abandonment on its own."""
    service = ScheduleAcquisition(hass, handoff_ttl=timedelta(milliseconds=20))
    client = _Client(("https://provider", "key-hash", "metro"))
    scope = client.schedule_scope
    await service.async_acquire(client, _identity)
    assert scope in service._archives
    assert len(service._expiry_callbacks) == 1

    async def wait_for_expiry() -> None:
        while scope in service._archives:
            await asyncio.sleep(0.01)

    await asyncio.wait_for(wait_for_expiry(), timeout=1)

    assert scope not in service._archives
    assert scope not in service._expiry_callbacks
    assert client.calls == 1


async def test_shutdown_cancels_handoff_timers_and_shared_requests(hass) -> None:
    """Stopping HA releases archive bytes and cancels service-owned work."""
    service = ScheduleAcquisition(hass, handoff_ttl=timedelta(minutes=1))
    cached = _Client(("https://provider", "key-hash", "metro"))
    await service.async_acquire(cached, _identity)

    gate = asyncio.Event()
    started = asyncio.Event()
    pending = _Client(
        ("https://provider", "key-hash", "buses"), gate=gate, started=started
    )
    waiter = asyncio.create_task(service.async_acquire(pending, _identity))
    await asyncio.wait_for(started.wait(), timeout=1)

    service._async_shutdown(None)

    with pytest.raises(asyncio.CancelledError):
        await waiter
    await asyncio.sleep(0)
    assert service._archives == {}
    assert service._expiry_callbacks == {}
    assert service._inflight == {}


async def test_handoff_ttl_expires_at_boundary(hass) -> None:
    """Expired flow archives are released and do not suppress a new fetch."""
    clock = [10.0]
    service = ScheduleAcquisition(
        hass,
        monotonic=lambda: clock[0],
        handoff_ttl=timedelta(seconds=30),
    )
    client = _Client(("https://provider", "key-hash", "metro"))

    await service.async_acquire(client, _identity)
    clock[0] = 39.999
    await service.async_acquire(client, _identity)
    assert client.calls == 1

    clock[0] = 40.0
    await service.async_acquire(client, _identity)
    assert client.calls == 2


async def test_old_expiry_callback_preserves_replacement_timer(hass) -> None:
    """A queued stale timer cannot drop a newer archive or its cancel handle."""
    clock = [10.0]
    service = ScheduleAcquisition(
        hass,
        monotonic=lambda: clock[0],
        handoff_ttl=timedelta(seconds=30),
    )
    client = _Client(("https://provider", "key-hash", "metro"), b"old")
    scope = client.schedule_scope
    await service.async_acquire(client, _identity)
    old_archive = service._archives[scope]
    old_expiry = service._expiry_callbacks[scope]

    # Renew the timer without replacing the archive. A queued old timer for the
    # same archive must not remove the replacement timer or expire the archive.
    service._schedule_expiry(scope, old_archive)
    renewed_expiry = service._expiry_callbacks[scope]
    service._expire_archive(scope, old_archive, old_expiry.token)

    assert service._archives[scope] is old_archive
    assert service._expiry_callbacks[scope] is renewed_expiry

    clock[0] = 40.0
    client.payload = b"new"
    await service.async_acquire(client, _identity)
    current_archive = service._archives[scope]
    current_expiry = service._expiry_callbacks[scope]
    assert current_archive is not old_archive

    # Model an expiry callback that was already queued when its timer was
    # canceled during replacement.
    service._expire_archive(scope, old_archive, old_expiry.token)

    assert service._archives[scope] is current_archive
    assert service._expiry_callbacks[scope] is current_expiry
    assert service._expiry_callbacks[scope].archive is current_archive


async def test_provider_credential_and_feed_scope_isolation(hass) -> None:
    """Only equal provider, credential and feed scopes share archive bytes."""
    service = ScheduleAcquisition(hass)
    clients = [
        _Client(("https://provider-a", "same-key", "metro"), b"provider-a"),
        _Client(("https://provider-b", "same-key", "metro"), b"provider-b"),
        _Client(("https://provider-a", "rotated-key", "metro"), b"rotated"),
        _Client(("https://provider-a", "same-key", "buses"), b"buses"),
    ]

    results = [await service.async_acquire(client, _identity) for client in clients]

    assert [result.bundle for result in results] == [
        b"provider-a",
        b"provider-b",
        b"rotated",
        b"buses",
    ]
    assert all(client.calls == 1 for client in clients)


async def test_handoff_revalidates_changed_selected_stops(hass) -> None:
    """One feed archive can be safely parsed for different stop selections."""
    service = ScheduleAcquisition(hass)
    client = _Client(("https://provider", "key-hash", "light-rail"))

    async def validate_origin(origin: str):
        async def validate(bundle: bytes) -> tuple[bytes, str]:
            return bundle, origin

        return await service.async_acquire(client, validate)

    first = await validate_origin("A")
    second = await validate_origin("B")

    assert first.value == (b"archive", "A")
    assert second.value == (b"archive", "B")
    assert first.revision == second.revision
    assert client.calls == 1


async def test_handoff_cache_is_bounded(hass) -> None:
    """Adding a new credential scope evicts the least-recent archive."""
    service = ScheduleAcquisition(hass, max_handoffs=2)
    clients = [
        _Client(("https://provider", f"key-{index}", "metro"), str(index).encode())
        for index in range(3)
    ]

    for client in clients:
        await service.async_acquire(client, _identity)

    assert len(service._archives) == 2
    assert clients[0].schedule_scope not in service._archives
    assert clients[1].schedule_scope in service._archives
    assert clients[2].schedule_scope in service._archives


async def test_service_is_reused_per_home_assistant(hass) -> None:
    """Runtime setup and flows resolve the same HA-owned service instance."""
    assert async_get_schedule_acquisition(hass) is async_get_schedule_acquisition(hass)


def test_client_factory_shares_limiter_without_sharing_keys(hass) -> None:
    """Same-key feed clients share spacing; rotated keys remain isolated."""
    service = ScheduleAcquisition(hass)
    session = object()
    metro = service.create_client(
        session, "secret-one", FEEDS["metro"], base_url="https://api.example/"
    )
    buses = service.create_client(
        session, "secret-one", FEEDS["buses"], base_url="https://api.example"
    )
    rotated = service.create_client(
        session, "secret-two", FEEDS["metro"], base_url="https://api.example"
    )
    alternate_provider = service.create_client(
        session, "secret-one", FEEDS["metro"], base_url="https://other.example"
    )

    assert metro._rate_limiter is buses._rate_limiter
    assert metro._rate_limiter is not rotated._rate_limiter
    assert metro._rate_limiter is not alternate_provider._rate_limiter
    assert "secret-one" not in repr(metro.schedule_scope)
    assert "secret-two" not in repr(rotated.schedule_scope)
    assert metro.schedule_scope != rotated.schedule_scope


async def test_rotated_api_key_cannot_reuse_validated_schedule(hass) -> None:
    """A changed credential contacts TfNSW instead of using the prior handoff."""
    service = ScheduleAcquisition(hass)
    session = object()
    original = service.create_client(
        session, "old-api-key", FEEDS["metro"], base_url="https://api.example"
    )
    rotated = service.create_client(
        session, "new-api-key", FEEDS["metro"], base_url="https://api.example"
    )
    original.async_get_schedule = AsyncMock(return_value=b"old-key-archive")
    rotated.async_get_schedule = AsyncMock(return_value=b"new-key-archive")

    original_result = await service.async_acquire(original, _identity)
    rotated_result = await service.async_acquire(rotated, _identity)

    assert original_result.bundle == b"old-key-archive"
    assert rotated_result.bundle == b"new-key-archive"
    original.async_get_schedule.assert_awaited_once()
    rotated.async_get_schedule.assert_awaited_once()


async def test_separate_feeds_with_same_key_share_request_spacing(hass) -> None:
    """The shared client factory keeps each provider credential under one limiter."""

    class _Response:
        status = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        def raise_for_status(self) -> None:
            return None

        async def read(self) -> bytes:
            return b"ok"

    class _Session:
        def __init__(self) -> None:
            self.request_times: list[float] = []

        def get(self, url: str, **kwargs: Any) -> _Response:
            del url, kwargs
            self.request_times.append(asyncio.get_running_loop().time())
            return _Response()

    service = ScheduleAcquisition(hass)
    session = _Session()
    clients = [
        service.create_client(
            session, "same-secret", FEEDS[feed], base_url="https://api.example"
        )
        for feed in ("metro", "buses", "sydneytrains")
    ]

    await asyncio.gather(*(client.async_get_schedule() for client in clients))

    assert len(session.request_times) == 3
    assert all(
        later - earlier >= 0.20
        for earlier, later in zip(session.request_times, session.request_times[1:])
    )


async def test_schedule_task_name_does_not_include_credential(hass) -> None:
    """The in-flight request task name includes feed identity only."""
    service = ScheduleAcquisition(hass)
    gate = asyncio.Event()
    started = asyncio.Event()
    secret = "never-use-secret-in-task-name"
    client = _Client(("https://provider", secret, "metro"), gate=gate, started=started)
    client.async_get_schedule = AsyncMock(side_effect=client.async_get_schedule)
    waiter = asyncio.create_task(service.async_acquire(client, _identity))

    await asyncio.wait_for(started.wait(), timeout=1)
    request_tasks = [
        task
        for task in asyncio.all_tasks()
        if task.get_name().startswith("transportnsw_timetables schedule")
    ]
    assert len(request_tasks) == 1
    assert "metro" in request_tasks[0].get_name()
    assert secret not in request_tasks[0].get_name()

    gate.set()
    await waiter
