"""Share schedule requests and short-lived wizard-to-runtime archive handoff."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
import hashlib
import time
from typing import Any, Generic, TypeVar

from aiohttp import ClientSession
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.event import async_call_later
from homeassistant.util import dt as dt_util

from .api import TfNSWClient, TfNSWRateLimiter
from .const import DOMAIN, FeedDefinition

_T = TypeVar("_T")
_HANDOFF_TTL = timedelta(minutes=15)
_MAX_HANDOFFS = 7


@dataclass(frozen=True)
class AcquiredSchedule(Generic[_T]):
    """A parsed archive and the revision metadata needed by its caller."""

    bundle: bytes
    value: _T
    fetched_at: datetime
    revision: str


@dataclass(frozen=True)
class _Archive:
    """A validated archive retained briefly for a later setup consumer."""

    bundle: bytes
    fetched_at: datetime
    revision: str
    expires_at: float


@dataclass(frozen=True)
class _ArchiveExpiry:
    """Timer cancellation handle tied to the archive it expires."""

    archive: _Archive
    token: object
    cancel: Callable[[], None]


class ScheduleAcquisition:
    """Own shared TfNSW request spacing and validated archive handoff state."""

    def __init__(
        self,
        hass: HomeAssistant,
        *,
        monotonic: Callable[[], float] = time.monotonic,
        handoff_ttl: timedelta = _HANDOFF_TTL,
        max_handoffs: int = _MAX_HANDOFFS,
    ) -> None:
        """Initialize request scopes, in-flight work and bounded handoffs."""
        self._hass = hass
        self._monotonic = monotonic
        self._handoff_ttl = handoff_ttl.total_seconds()
        self._max_handoffs = max_handoffs
        self._rate_limiters: dict[tuple[str, str], TfNSWRateLimiter] = {}
        self._archives: OrderedDict[tuple[str, str, str], _Archive] = OrderedDict()
        self._expiry_callbacks: dict[tuple[str, str, str], _ArchiveExpiry] = {}
        self._inflight: dict[tuple[str, str, str], asyncio.Task[_Archive]] = {}
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, self._async_shutdown)

    def create_client(
        self,
        session: ClientSession,
        api_key: str,
        feed: FeedDefinition,
        *,
        base_url: str,
    ) -> TfNSWClient:
        """Create a client sharing spacing with this provider and credential."""
        fingerprint = hashlib.sha256(api_key.encode("utf-8")).hexdigest()
        rate_scope = (base_url.rstrip("/"), fingerprint)
        limiter = self._rate_limiters.get(rate_scope)
        if limiter is None:
            limiter = TfNSWRateLimiter()
            self._rate_limiters[rate_scope] = limiter
        return TfNSWClient(
            session,
            api_key,
            feed,
            base_url=base_url,
            rate_limiter=limiter,
        )

    async def async_acquire(
        self,
        client: TfNSWClient,
        validator: Callable[[bytes], Awaitable[_T]],
        *,
        consume_handoff: bool = False,
    ) -> AcquiredSchedule[_T]:
        """Get and validate an archive, joining matching requests when possible."""
        scope = self._scope(client)
        self._prune_expired()
        cached = self._archives.get(scope)
        if cached is not None:
            self._archives.move_to_end(scope)
            try:
                value = await validator(cached.bundle)
            except ValueError:
                self._drop_archive(scope, cached)
            else:
                if consume_handoff:
                    self._drop_archive(scope, cached)
                return AcquiredSchedule(
                    cached.bundle, value, cached.fetched_at, cached.revision
                )

        archive = await self._async_fetch_once(scope, client)
        value = await validator(archive.bundle)
        if consume_handoff:
            return AcquiredSchedule(
                archive.bundle, value, archive.fetched_at, archive.revision
            )
        self._drop_archive(scope)
        refreshed = _Archive(
            archive.bundle,
            archive.fetched_at,
            archive.revision,
            self._monotonic() + self._handoff_ttl,
        )
        self._archives[scope] = refreshed
        self._archives.move_to_end(scope)
        self._schedule_expiry(scope, refreshed)
        while len(self._archives) > self._max_handoffs:
            oldest_scope = next(iter(self._archives))
            self._drop_archive(oldest_scope)
        return AcquiredSchedule(
            refreshed.bundle, value, refreshed.fetched_at, refreshed.revision
        )

    async def _async_fetch_once(
        self, scope: tuple[str, str, str], client: TfNSWClient
    ) -> _Archive:
        """Share the network request without sharing cancellation with waiters."""
        task = self._inflight.get(scope)
        if task is None:
            task = self._hass.async_create_task(
                self._async_fetch(client),
                name=f"{DOMAIN} schedule {scope[2]}",
            )
            self._inflight[scope] = task
            task.add_done_callback(
                lambda finished: self._remove_inflight(scope, finished)
            )
        try:
            return await asyncio.shield(task)
        finally:
            if task.done():
                self._remove_inflight(scope, task)

    async def _async_fetch(self, client: TfNSWClient) -> _Archive:
        """Fetch the raw bundle and calculate an opaque content revision."""
        bundle = await client.async_get_schedule()
        return _Archive(
            bundle=bundle,
            fetched_at=dt_util.now(),
            revision=hashlib.sha256(bundle).hexdigest(),
            expires_at=0,
        )

    def _scope(self, client: TfNSWClient) -> tuple[str, str, str]:
        """Read the client's secret-free scope, isolating unscoped test doubles."""
        scope = getattr(client, "schedule_scope", None)
        if isinstance(scope, tuple) and len(scope) == 3:
            return scope
        return ("unscoped-client", str(id(client)), "unknown-feed")

    def _prune_expired(self) -> None:
        """Release old wizard archives before another acquisition begins."""
        now = self._monotonic()
        for scope, archive in tuple(self._archives.items()):
            if archive.expires_at <= now:
                self._drop_archive(scope, archive)

    def _schedule_expiry(
        self,
        scope: tuple[str, str, str],
        archive: _Archive,
    ) -> None:
        """Schedule release of an abandoned wizard archive at its TTL boundary."""
        self._cancel_expiry(scope)
        delay = max(0.0, archive.expires_at - self._monotonic())
        token = object()
        cancel = async_call_later(
            self._hass,
            delay,
            lambda _now: self._expire_archive(scope, archive, token),
        )
        self._expiry_callbacks[scope] = _ArchiveExpiry(archive, token, cancel)

    @callback
    def _expire_archive(
        self,
        scope: tuple[str, str, str],
        archive: _Archive,
        token: object,
    ) -> None:
        """Release the same archive instance when its timer expires."""
        expiry = self._expiry_callbacks.get(scope)
        if expiry is None or expiry.archive is not archive or expiry.token is not token:
            return
        if self._archives.get(scope) is not archive:
            return
        self._expiry_callbacks.pop(scope, None)
        self._archives.pop(scope, None)

    def _drop_archive(
        self,
        scope: tuple[str, str, str],
        expected: _Archive | None = None,
    ) -> None:
        """Remove an archive and cancel its outstanding TTL callback."""
        if expected is None or self._archives.get(scope) is expected:
            self._archives.pop(scope, None)
            self._cancel_expiry(scope)

    def _cancel_expiry(self, scope: tuple[str, str, str]) -> None:
        """Cancel the timer for an archive removed before its TTL expires."""
        expiry = self._expiry_callbacks.pop(scope, None)
        if expiry is not None:
            expiry.cancel()

    @callback
    def _async_shutdown(self, _event: Any) -> None:
        """Release archives and stop shared requests when Home Assistant stops."""
        for expiry in self._expiry_callbacks.values():
            expiry.cancel()
        self._expiry_callbacks.clear()
        self._archives.clear()
        for task in self._inflight.values():
            task.cancel()
        self._inflight.clear()

    def _remove_inflight(
        self,
        scope: tuple[str, str, str],
        task: asyncio.Task[_Archive],
    ) -> None:
        """Drop the completed task reference without exposing its response data."""
        if self._inflight.get(scope) is task:
            self._inflight.pop(scope, None)
        if not task.cancelled():
            task.exception()


def async_get_schedule_acquisition(hass: HomeAssistant) -> ScheduleAcquisition:
    """Return the Home Assistant-owned shared schedule acquisition service."""
    domain_data = hass.data.setdefault(DOMAIN, {})
    acquisition = domain_data.get("schedule_acquisition")
    if not isinstance(acquisition, ScheduleAcquisition):
        acquisition = ScheduleAcquisition(hass)
        domain_data["schedule_acquisition"] = acquisition
    return acquisition
