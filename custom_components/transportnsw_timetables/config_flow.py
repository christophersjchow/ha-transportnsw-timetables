"""Set up a Transport NSW account and its origin-to-destination journeys."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import time
import zipfile
from dataclasses import dataclass, field
from functools import partial
from typing import Any, Mapping

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.helpers import selector
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import TfNSWApiError
from .const import (
    CONF_API_KEY,
    CONF_DESTINATION_NAME,
    CONF_DESTINATION_STOP_ID,
    CONF_DESTINATION_STOP_IDS,
    CONF_FEED_ID,
    CONF_JOURNEY_NAME,
    CONF_ORIGIN_STOP_ID,
    CONF_STOP_QUERY,
    DOMAIN,
    FEEDS,
    MAX_STOP_SEARCH_RESULTS,
    SUBENTRY_TYPE_JOURNEY,
)
from .gtfs import (
    DestinationStopGroup,
    GtfsSchedule,
    StopSearchIndex,
    Stop,
    build_stop_search_index,
)
from .ha_compat import get_subentries_of_type
from .schedule_acquisition import async_get_schedule_acquisition

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class _RouteCheckKey:
    """Identity of one direct-service validation against a schedule revision."""

    archive_revision: str
    feed_id: str
    origin_stop_id: str
    destination_stop_ids: tuple[str, ...]


@dataclass(frozen=True)
class _RouteCheckResult:
    """Result of checking one route key, suitable for caching and reuse."""

    key: _RouteCheckKey
    has_direct_service: bool | None = None
    error: str | None = None


@dataclass
class _JourneyDraft:
    """Mutable choices for one in-progress journey configuration."""

    api_key_value: str | None = None
    feed_id: str | None = None
    bundle: bytes | None = None
    archive_revision: str | None = None
    stop_index: StopSearchIndex | None = None
    matching_origin_stops: list[Stop] = field(default_factory=list)
    matching_destination_groups: list[DestinationStopGroup] = field(
        default_factory=list
    )
    origin_stop_id: str | None = None
    destination_stop_id: str | None = None
    destination_group: DestinationStopGroup | None = None
    origin_query: str = ""
    destination_query: str = ""
    journey_name: str = ""
    is_reconfigure: bool = False
    route_checks: dict[_RouteCheckKey, _RouteCheckResult] = field(default_factory=dict)


def _check_direct_service(bundle: bytes, key: _RouteCheckKey) -> _RouteCheckResult:
    """Parse and validate a direct service as one executor-thread operation."""
    selected_stop_ids = {key.origin_stop_id, *key.destination_stop_ids}
    schedule = GtfsSchedule.from_zip(bundle, selected_stop_ids)
    return _RouteCheckResult(
        key=key,
        has_direct_service=schedule.has_direct_journey(
            key.origin_stop_id, key.destination_stop_ids
        ),
    )


def _is_definitive_route_check(result: _RouteCheckResult) -> bool:
    """Whether a route result can safely be reused for this archive revision."""
    return result.error is None and result.has_direct_service is not None


def _feed_selector() -> selector.SelectSelector:
    """Build a selector for available Transport NSW mode feeds."""
    return selector.SelectSelector(
        selector.SelectSelectorConfig(
            options=[
                selector.SelectOptionDict(value=feed_id, label=feed.name)
                for feed_id, feed in FEEDS.items()
            ]
        )
    )


def _api_key_selector() -> selector.TextSelector:
    """Use a password input for the TfNSW API key."""
    return selector.TextSelector(
        selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
    )


def _stop_selector(stops: list[Stop]) -> selector.SelectSelector:
    """Build a selector for a bounded list of station search results."""
    return selector.SelectSelector(
        selector.SelectSelectorConfig(
            options=[
                selector.SelectOptionDict(
                    value=stop.stop_id,
                    label=f"{stop.name} ({stop.code})" if stop.code else stop.name,
                )
                for stop in stops
            ]
        )
    )


def _destination_selector(
    groups: list[DestinationStopGroup],
) -> selector.SelectSelector:
    """Build a selector whose options represent whole destination places."""
    return selector.SelectSelector(
        selector.SelectSelectorConfig(
            options=[
                selector.SelectOptionDict(
                    value=group.stop_id,
                    label=(
                        f"{group.name} ({len(group.stop_ids)} stops)"
                        if len(group.stop_ids) > 1
                        else group.name
                    ),
                )
                for group in groups
            ]
        )
    )


class _JourneyFlowMixin:
    """Share feed search and navigation between setup and subentry flows."""

    hass: Any
    _draft: _JourneyDraft
    _route_check_task: asyncio.Task[_RouteCheckResult] | None
    _route_check_task_key: _RouteCheckKey | None

    def _init_journey_flow(self) -> None:
        """Initialize shared state for adding or changing a journey."""
        self._draft = _JourneyDraft()
        self._route_check_task = None
        self._route_check_task_key = None

    def _clear_destination_search(self, *, clear_query: bool = False) -> None:
        """Drop route results when the selected origin or feed changes."""
        task = self._route_check_task
        if task is not None and not task.done():
            task.cancel()
        self._route_check_task = None
        self._route_check_task_key = None
        self._draft.matching_destination_groups = []
        self._draft.destination_stop_id = None
        self._draft.destination_group = None
        if clear_query:
            self._draft.destination_query = ""

    async def _async_prepare_feed(
        self, api_key: str, feed_id: str, *, force_refresh: bool = False
    ) -> str | None:
        """Download a feed and prepare searchable stations."""
        api_key = api_key.strip()
        if not api_key:
            return "invalid_auth"

        started = time.perf_counter()
        feed = FEEDS[feed_id]
        schedule_acquisition = async_get_schedule_acquisition(self.hass)
        client = schedule_acquisition.create_client(
            async_get_clientsession(self.hass),
            api_key,
            feed,
            base_url=os.environ.get(
                "TFNSW_API_BASE_URL", "https://api.transport.nsw.gov.au"
            ),
        )
        try:

            async def parse_stops(bundle: bytes) -> StopSearchIndex:
                return await self.hass.async_add_executor_job(
                    build_stop_search_index, bundle
                )

            if force_refresh:
                bundle = await client.async_get_schedule()
                index = await parse_stops(bundle)
                revision = hashlib.sha256(bundle).hexdigest()
            else:
                acquired = await schedule_acquisition.async_acquire(client, parse_stops)
                index = acquired.value
                bundle = acquired.bundle
                revision = acquired.revision
        except TfNSWApiError as err:
            _LOGGER.debug(
                "TfNSW feed %s connection check failed (HTTP %s)",
                feed_id,
                err.status,
            )
            if err.status == 401:
                return "invalid_auth"
            if err.status == 403:
                return "product_access"
            return "cannot_connect"
        except (OSError, ValueError, zipfile.BadZipFile) as err:
            _LOGGER.debug(
                "Could not read the TfNSW schedule for feed %s: %s", feed_id, err
            )
            return "invalid_feed"

        previous_feed_id = self._draft.feed_id
        previous_revision = self._draft.archive_revision
        self._draft.api_key_value = api_key
        self._draft.feed_id = feed_id
        self._draft.bundle = bundle
        self._draft.archive_revision = revision
        self._draft.stop_index = index
        if previous_revision != revision:
            self._draft.route_checks.clear()
        if previous_feed_id is not None and previous_feed_id != feed_id:
            self._draft.origin_stop_id = None
            self._draft.origin_query = ""
            self._draft.matching_origin_stops = []
            self._clear_destination_search(clear_query=True)
            self._draft.route_checks.clear()
        _LOGGER.debug(
            "Prepared TfNSW feed %s (%d bytes, %d stations) in %.2f seconds",
            feed_id,
            len(bundle),
            len(index.stops),
            time.perf_counter() - started,
        )
        return None

    def _selected_stop_name(self, stop_id: str | None) -> str:
        """Return a readable label for a selected station."""
        index = self._draft.stop_index
        if index is None:
            return "Not selected"
        return next(
            (stop.name for stop in index.stops if stop.stop_id == stop_id),
            "Not selected",
        )

    def _journey_placeholders(self) -> dict[str, str]:
        """Describe the current route in navigation and review menus."""
        feed = FEEDS.get(self._draft.feed_id or "")
        return {
            "feed": feed.name if feed else "Not selected",
            "origin": self._selected_stop_name(self._draft.origin_stop_id),
            "origin_query": self._draft.origin_query or "Not selected",
            "destination": (
                self._draft.destination_group.name
                if self._draft.destination_group
                else f"stops matching '{self._draft.destination_query}'"
                if self._draft.destination_query
                else "a matching stop"
            ),
            "destination_query": self._draft.destination_query or "Not selected",
            "journey_name": self._draft.journey_name.strip() or "Automatic name",
        }

    def _destination_search_schema(self) -> vol.Schema:
        """Build a search form that keeps the user's last query."""
        return vol.Schema(
            {vol.Required(CONF_STOP_QUERY, default=self._draft.destination_query): str}
        )

    def _destination_candidates(self) -> list[DestinationStopGroup]:
        """Return places not already checked as having no direct service."""
        return [
            group
            for group in self._draft.matching_destination_groups
            if (
                (result := self._route_check_result(group)) is None
                or result.has_direct_service is not False
            )
        ]

    def _route_check_key(
        self, group: DestinationStopGroup | None = None
    ) -> _RouteCheckKey | None:
        """Build the canonical validation key for the current journey draft."""
        destination = group or self._draft.destination_group
        if (
            self._draft.archive_revision is None
            or self._draft.feed_id is None
            or self._draft.origin_stop_id is None
            or destination is None
        ):
            return None
        return _RouteCheckKey(
            archive_revision=self._draft.archive_revision,
            feed_id=self._draft.feed_id,
            origin_stop_id=self._draft.origin_stop_id,
            destination_stop_ids=tuple(sorted(set(destination.stop_ids))),
        )

    def _route_check_result(
        self, group: DestinationStopGroup | None = None
    ) -> _RouteCheckResult | None:
        """Return only a validation made for the draft's exact archive revision."""
        key = self._route_check_key(group)
        return self._draft.route_checks.get(key) if key is not None else None

    def _show_destination_menu(
        self, step_id: str, *, include_destination_select: bool = False
    ) -> Any:
        """Show destination actions with paths back to earlier choices."""
        menu_options = ["destination_search", "origin_search", "journey_settings"]
        if include_destination_select and self._destination_candidates():
            menu_options.insert(0, "destination_select")
        return self.async_show_menu(
            step_id=step_id,
            menu_options=menu_options,
            description_placeholders=self._journey_placeholders(),
        )

    async def async_step_origin_search(
        self, user_input: dict[str, Any] | None = None
    ) -> Any:
        """Search for the station where the rider boards."""
        errors: dict[str, str] = {}
        if user_input is not None:
            self._draft.origin_query = user_input[CONF_STOP_QUERY].strip()
            index = self._draft.stop_index
            if index is None:
                return self.async_abort(reason="cannot_connect")
            self._draft.matching_origin_stops = await self.hass.async_add_executor_job(
                index.search, self._draft.origin_query, MAX_STOP_SEARCH_RESULTS
            )
            if not self._draft.matching_origin_stops:
                errors["base"] = "no_stops_match"
            else:
                return await self.async_step_origin_select()
        return self.async_show_form(
            step_id="origin_search",
            data_schema=vol.Schema(
                {vol.Required(CONF_STOP_QUERY, default=self._draft.origin_query): str}
            ),
            errors=errors,
            description_placeholders={"feed": self._journey_placeholders()["feed"]},
            last_step=False,
        )

    async def async_step_origin_select(
        self, user_input: dict[str, Any] | None = None
    ) -> Any:
        """Choose where the rider boards."""
        if user_input is not None:
            self._draft.origin_stop_id = user_input[CONF_ORIGIN_STOP_ID]
            self._clear_destination_search(clear_query=True)
            return await self.async_step_journey_navigation()
        origin_field = (
            vol.Required(
                CONF_ORIGIN_STOP_ID,
                default=self._draft.origin_stop_id,
            )
            if self._draft.origin_stop_id
            in {stop.stop_id for stop in self._draft.matching_origin_stops}
            else vol.Required(CONF_ORIGIN_STOP_ID)
        )
        return self.async_show_form(
            step_id="origin_select",
            data_schema=vol.Schema(
                {origin_field: _stop_selector(self._draft.matching_origin_stops)}
            ),
            description_placeholders=self._journey_placeholders(),
            last_step=False,
        )

    async def async_step_journey_navigation(
        self, user_input: dict[str, Any] | None = None
    ) -> Any:
        """Offer a clear way to continue or revisit earlier journey settings."""
        return self.async_show_menu(
            step_id="journey_navigation",
            menu_options=[
                "destination_search",
                "origin_search",
                "journey_settings",
            ],
            description_placeholders=self._journey_placeholders(),
        )

    async def async_step_destination_search(
        self, user_input: dict[str, Any] | None = None
    ) -> Any:
        """Search for a destination in the selected mode feed."""
        errors: dict[str, str] = {}
        if user_input is not None:
            query = user_input[CONF_STOP_QUERY].strip()
            if (
                query == self._draft.destination_query
                and self._draft.matching_destination_groups
            ):
                if not self._destination_candidates():
                    return self._show_destination_menu("destination_search_empty")
                return self._show_destination_menu(
                    "destination_matches_menu", include_destination_select=True
                )
            self._clear_destination_search()
            self._draft.destination_query = query
            index = self._draft.stop_index
            if index is None:
                return self.async_abort(reason="cannot_connect")
            matches, groups = await self.hass.async_add_executor_job(
                partial(
                    index.search_destinations,
                    query,
                    MAX_STOP_SEARCH_RESULTS,
                    exclude_stop_id=self._draft.origin_stop_id,
                )
            )
            self._draft.matching_destination_groups = groups
            if not matches:
                errors["base"] = "no_stops_match"
            elif not self._draft.matching_destination_groups:
                errors["base"] = "same_stops"
            elif self._draft.bundle is None or self._draft.origin_stop_id is None:
                return self.async_abort(reason="cannot_connect")
            elif not self._destination_candidates():
                return self._show_destination_menu("destination_search_empty")
            else:
                return self._show_destination_menu(
                    "destination_matches_menu", include_destination_select=True
                )

        return self.async_show_form(
            step_id="destination_search",
            data_schema=self._destination_search_schema(),
            errors=errors,
            description_placeholders=self._journey_placeholders(),
            last_step=False,
        )

    async def async_step_check_direct_services(
        self, user_input: dict[str, Any] | None = None
    ) -> Any:
        """Check the selected station pair in a visible progress step."""
        key = self._route_check_key()
        if key is None or self._draft.bundle is None:
            return self._show_destination_menu("destination_search_failed")
        if self._draft.route_checks.get(key) is not None:
            return await self.async_step_destination_result()

        task = self._route_check_task
        if task is not None and self._route_check_task_key != key:
            task.cancel()
            self._route_check_task = None
            self._route_check_task_key = None

        started_search = False
        if self._route_check_task is None:
            destination = self._draft.destination_group
            if destination is None:
                return self._show_destination_menu("destination_search_empty")
            self._route_check_task = self.hass.async_create_task(
                self._async_check_direct_service(
                    key, self._draft.bundle, destination.name
                )
            )
            self._route_check_task_key = key
            started_search = True

        task = self._route_check_task
        if not task.done():
            return self.async_show_progress(
                step_id="check_direct_services",
                progress_action="checking_direct_services",
                description_placeholders=self._journey_placeholders(),
                progress_task=task,
            )
        if started_search:
            return await self.async_step_destination_result()
        return self.async_show_progress_done(next_step_id="destination_result")

    async def async_step_destination_matches_menu(
        self, user_input: dict[str, Any] | None = None
    ) -> Any:
        """Choose a matching destination or return to an earlier choice."""
        if not self._destination_candidates():
            return self._show_destination_menu("destination_search_empty")
        return self._show_destination_menu(
            "destination_matches_menu", include_destination_select=True
        )

    async def async_step_destination_search_empty(
        self, user_input: dict[str, Any] | None = None
    ) -> Any:
        """Offer corrections when no direct route matched the destination."""
        return self._show_destination_menu("destination_search_empty")

    async def async_step_destination_search_failed(
        self, user_input: dict[str, Any] | None = None
    ) -> Any:
        """Offer retry and navigation choices when route validation fails."""
        return self._show_destination_menu("destination_search_failed")

    async def async_step_destination_result(
        self, user_input: dict[str, Any] | None = None
    ) -> Any:
        """Show a useful result after the background route check completes."""
        task = self._route_check_task
        if task is not None:
            result = await self._async_finish_route_check_task(task)
            if result is not None:
                return result
        if self._draft.destination_group is None:
            return self._show_destination_menu("destination_search_empty")
        result = self._route_check_result()
        if result is None:
            return await self.async_step_check_direct_services()
        if result.error:
            return self._show_destination_menu("destination_search_failed")
        if result.has_direct_service is not True:
            return self._show_destination_menu(
                "destination_search_empty", include_destination_select=True
            )
        return await self.async_step_journey_review()

    async def _async_finish_route_check_task(
        self, task: asyncio.Task[_RouteCheckResult]
    ) -> Any | None:
        """Store a completed route check or handle a stale or failed result."""
        task_key = self._route_check_task_key
        try:
            result = task.result()
        except asyncio.CancelledError:
            result = None
        except Exception:  # noqa: BLE001 - keep errors inside the flow
            _LOGGER.exception(
                "Unexpected error checking TfNSW route for feed %s",
                self._draft.feed_id,
            )
            result = (
                _RouteCheckResult(task_key, error="invalid_feed")
                if task_key is not None
                else None
            )
        self._route_check_task = None
        self._route_check_task_key = None
        current_key = self._route_check_key()
        if result is not None and result.key == current_key:
            if not _is_definitive_route_check(result):
                return self._show_destination_menu("destination_search_failed")
            self._draft.route_checks[result.key] = result
        elif current_key is not None:
            return await self.async_step_check_direct_services()
        return None

    async def _async_check_direct_service(
        self,
        key: _RouteCheckKey,
        bundle: bytes,
        destination_name: str,
    ) -> _RouteCheckResult:
        """Parse a schedule and check one route away from the event loop."""
        started = time.perf_counter()
        try:
            result = await self.hass.async_add_executor_job(
                _check_direct_service, bundle, key
            )
        except (OSError, ValueError, zipfile.BadZipFile) as err:
            _LOGGER.debug(
                "Could not check TfNSW route for feed %s from %s to %s (%s)",
                key.feed_id,
                key.origin_stop_id,
                destination_name,
                type(err).__name__,
            )
            return _RouteCheckResult(key, error="invalid_feed")
        _LOGGER.debug(
            "Checked TfNSW route for feed %s from %s to %s: %s in %.2f seconds",
            key.feed_id,
            key.origin_stop_id,
            destination_name,
            "direct service found"
            if result.has_direct_service
            else "no direct service",
            time.perf_counter() - started,
        )
        return result

    async def async_step_destination_select(
        self, user_input: dict[str, Any] | None = None
    ) -> Any:
        """Choose a destination place and check all its matching stops."""
        candidates = self._destination_candidates()
        if not candidates:
            return self._show_destination_menu("destination_search_empty")
        if user_input is not None:
            destination_id = user_input[CONF_DESTINATION_STOP_ID]
            candidate_ids = {group.stop_id for group in candidates}
            if destination_id not in candidate_ids:
                return self.async_show_form(
                    step_id="destination_select",
                    data_schema=vol.Schema(
                        {
                            vol.Required(
                                CONF_DESTINATION_STOP_ID
                            ): _destination_selector(candidates)
                        }
                    ),
                    errors={"base": "invalid_destination"},
                    last_step=False,
                )
            self._draft.destination_stop_id = destination_id
            self._draft.destination_group = next(
                group for group in candidates if group.stop_id == destination_id
            )
            if self._route_check_result() is not None:
                return await self.async_step_destination_result()
            self._route_check_task = None
            self._route_check_task_key = None
            return await self.async_step_check_direct_services()
        destination_field = (
            vol.Required(
                CONF_DESTINATION_STOP_ID,
                default=self._draft.destination_stop_id,
            )
            if self._draft.destination_stop_id
            in {group.stop_id for group in candidates}
            else vol.Required(CONF_DESTINATION_STOP_ID)
        )
        return self.async_show_form(
            step_id="destination_select",
            data_schema=vol.Schema(
                {destination_field: _destination_selector(candidates)}
            ),
            description_placeholders=self._journey_placeholders(),
            last_step=False,
        )

    async def async_step_journey_review(
        self, user_input: dict[str, Any] | None = None
    ) -> Any:
        """Review the selected route and offer edit paths before saving."""
        if self._draft.origin_stop_id is None or self._draft.destination_group is None:
            return await self.async_step_journey_navigation()
        result = self._route_check_result()
        if result is not None and result.has_direct_service is False:
            return self._show_destination_menu(
                "destination_search_empty", include_destination_select=True
            )
        if result is None:
            self._route_check_task = None
            self._route_check_task_key = None
            return await self.async_step_check_direct_services()
        if result.error:
            return self._show_destination_menu("destination_search_failed")
        if result.has_direct_service is not True:
            self._route_check_task = None
            self._route_check_task_key = None
            return self._show_destination_menu("destination_search_failed")
        return self.async_show_menu(
            step_id="journey_review",
            menu_options=[
                "finish_journey",
                "destination_search",
                "origin_search",
                "journey_settings",
            ],
            description_placeholders=self._journey_placeholders(),
        )

    async def async_step_finish_journey(
        self, user_input: dict[str, Any] | None = None
    ) -> Any:
        """Save only after the user confirms the reviewed journey."""
        result = self._route_check_result()
        if (
            self._draft.origin_stop_id is None
            or self._draft.destination_group is None
            or result is None
            or result.error is not None
            or result.has_direct_service is not True
        ):
            return self.async_abort(reason="incomplete_journey")
        return await self._async_finish_journey(self._draft.destination_group)

    async def async_step_journey_settings(
        self, user_input: dict[str, Any] | None = None
    ) -> Any:
        """Change the mode or display name without losing the selected route."""
        errors: dict[str, str] = {}
        if user_input is not None:
            selected_feed_id = user_input[CONF_FEED_ID]
            selected_name = user_input.get(CONF_JOURNEY_NAME, "").strip()
            if selected_feed_id == self._draft.feed_id:
                self._draft.journey_name = selected_name
                if self._draft.destination_group is not None:
                    return await self.async_step_journey_review()
                return await self.async_step_journey_navigation()

            if self._draft.api_key_value is None:
                return self.async_abort(reason="cannot_connect")
            error = await self._async_prepare_feed(
                self._draft.api_key_value, selected_feed_id
            )
            if error:
                errors["base"] = error
            else:
                self._draft.journey_name = selected_name
                return await self.async_step_origin_search()

        user_input = user_input or {}
        return self.async_show_form(
            step_id="journey_settings",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_FEED_ID,
                        default=user_input.get(CONF_FEED_ID, self._draft.feed_id),
                    ): _feed_selector(),
                    vol.Optional(
                        CONF_JOURNEY_NAME,
                        default=user_input.get(
                            CONF_JOURNEY_NAME, self._draft.journey_name
                        ),
                    ): str,
                }
            ),
            errors=errors,
            last_step=False,
        )

    def _journey_data(
        self, destination: DestinationStopGroup
    ) -> tuple[str, dict[str, Any], str]:
        """Build stable journey data, unique ID, and display title."""
        if self._draft.stop_index is None:
            raise ValueError("The transport feed has no selectable stops")
        origin = next(
            stop
            for stop in self._draft.stop_index.stops
            if stop.stop_id == self._draft.origin_stop_id
        )
        feed_id = self._draft.feed_id
        if feed_id is None:
            raise ValueError("The transport feed has not been selected")
        title = (
            self._draft.journey_name.strip() or f"{origin.name} to {destination.name}"
        )
        unique_id = f"{feed_id}:{origin.stop_id}:{destination.stop_id}"
        data = {
            CONF_FEED_ID: feed_id,
            CONF_ORIGIN_STOP_ID: origin.stop_id,
            CONF_DESTINATION_STOP_ID: destination.stop_id,
            CONF_DESTINATION_STOP_IDS: list(destination.stop_ids),
            CONF_DESTINATION_NAME: destination.name,
            CONF_JOURNEY_NAME: self._draft.journey_name.strip(),
        }
        return title, data, unique_id

    async def _async_finish_journey(self, destination: DestinationStopGroup) -> Any:
        """Finish the account or subentry after validating the selected route."""
        raise NotImplementedError


class TransportNSWConfigFlow(
    _JourneyFlowMixin, config_entries.ConfigFlow, domain=DOMAIN
):
    """Set up one TfNSW API key and its first journey."""

    VERSION = 2

    def __init__(self) -> None:
        """Initialize the config flow."""
        self._init_journey_flow()
        self._reauth_feed_id: str | None = None

    @classmethod
    @callback
    def async_get_supported_subentry_types(
        cls, config_entry: config_entries.ConfigEntry
    ) -> dict[str, type[config_entries.ConfigSubentryFlow]]:
        """Return the journey subentry flow supported by this account."""
        return {SUBENTRY_TYPE_JOURNEY: TransportNSWJourneySubentryFlow}

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Configure the API key and the first mode-specific journey."""
        errors: dict[str, str] = {}
        if user_input is not None:
            self._draft.journey_name = user_input.get(CONF_JOURNEY_NAME, "")
            error = await self._async_prepare_feed(
                user_input[CONF_API_KEY], user_input[CONF_FEED_ID]
            )
            if error:
                errors["base"] = error
            else:
                return await self.async_step_origin_search()
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_API_KEY): _api_key_selector(),
                    vol.Required(CONF_FEED_ID): _feed_selector(),
                    vol.Optional(CONF_JOURNEY_NAME, default=""): str,
                }
            ),
            errors=errors,
            last_step=False,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Update the shared TfNSW API key."""
        entry = self._get_reconfigure_entry()
        existing_subentry = next(iter(entry.subentries.values()), None)
        existing_feed = (
            existing_subentry.data.get(CONF_FEED_ID)
            if existing_subentry
            else next(iter(FEEDS))
        )
        errors: dict[str, str] = {}
        if user_input is not None:
            api_key = user_input[CONF_API_KEY].strip()
            selected_feed = user_input[CONF_FEED_ID]
            error = await self._async_prepare_feed(api_key, selected_feed)
            if error:
                errors["base"] = error
            else:
                return self.async_update_and_abort(
                    entry,
                    data_updates={CONF_API_KEY: api_key},
                    unique_id=hashlib.sha256(api_key.encode()).hexdigest(),
                )
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_API_KEY): _api_key_selector(),
                    vol.Required(CONF_FEED_ID, default=existing_feed): _feed_selector(),
                }
            ),
            errors=errors,
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> config_entries.ConfigFlowResult:
        """Start reauthentication for the feed that rejected the API key."""
        entry = self._get_reauth_entry()
        feed_id = entry_data.get(CONF_FEED_ID)
        configured_feeds = {
            subentry.data.get(CONF_FEED_ID)
            for subentry in get_subentries_of_type(entry, SUBENTRY_TYPE_JOURNEY)
        }
        if not isinstance(feed_id, str) or feed_id not in FEEDS:
            feed_id = next(
                iter(
                    sorted(
                        candidate
                        for candidate in configured_feeds
                        if candidate in FEEDS
                    )
                ),
                next(iter(FEEDS)),
            )
        self._reauth_feed_id = feed_id
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Validate and save a replacement TfNSW API key."""
        entry = self._get_reauth_entry()
        feed_id = self._reauth_feed_id or next(iter(FEEDS))
        errors: dict[str, str] = {}
        if user_input is not None:
            api_key = user_input[CONF_API_KEY].strip()
            error = await self._async_prepare_feed(api_key, feed_id, force_refresh=True)
            if error:
                errors["base"] = error
            else:
                return self.async_update_reload_and_abort(
                    entry,
                    unique_id=hashlib.sha256(api_key.encode()).hexdigest(),
                    data_updates={CONF_API_KEY: api_key},
                )
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema({vol.Required(CONF_API_KEY): _api_key_selector()}),
            errors=errors,
            description_placeholders={"feed": FEEDS[feed_id].name},
        )

    async def _async_finish_journey(self, destination: DestinationStopGroup) -> Any:
        """Create an account entry containing its initial journey subentry."""
        api_key = self._draft.api_key_value
        if api_key is None:
            return self.async_abort(reason="cannot_connect")
        title, journey_data, journey_unique_id = self._journey_data(destination)
        await self.async_set_unique_id(hashlib.sha256(api_key.encode()).hexdigest())
        self._abort_if_unique_id_configured()
        return self.async_create_entry(
            title="Transport NSW Timetables",
            data={CONF_API_KEY: api_key},
            subentries=[
                {
                    "subentry_type": SUBENTRY_TYPE_JOURNEY,
                    "title": title,
                    "data": journey_data,
                    "unique_id": journey_unique_id,
                }
            ],
        )


class TransportNSWJourneySubentryFlow(
    _JourneyFlowMixin, config_entries.ConfigSubentryFlow
):
    """Add or change one direct origin-to-destination journey."""

    def __init__(self) -> None:
        """Initialize the subentry flow."""
        self._init_journey_flow()

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.SubentryFlowResult:
        """Add a journey using the saved API key."""
        errors: dict[str, str] = {}
        if user_input is not None:
            self._draft.journey_name = user_input.get(CONF_JOURNEY_NAME, "")
            error = await self._async_prepare_feed(
                self._get_entry().data[CONF_API_KEY], user_input[CONF_FEED_ID]
            )
            if error:
                errors["base"] = error
            else:
                return await self.async_step_origin_search()
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_FEED_ID): _feed_selector(),
                    vol.Optional(CONF_JOURNEY_NAME, default=""): str,
                }
            ),
            errors=errors,
            last_step=False,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.SubentryFlowResult:
        """Change the feed, display name, or stops of a journey."""
        subentry = self._get_reconfigure_subentry()
        errors: dict[str, str] = {}
        if user_input is not None:
            self._draft.journey_name = user_input.get(CONF_JOURNEY_NAME, "")
            error = await self._async_prepare_feed(
                self._get_entry().data[CONF_API_KEY], user_input[CONF_FEED_ID]
            )
            if error:
                errors["base"] = error
            else:
                self._draft.is_reconfigure = True
                return await self.async_step_origin_search()
        schema = vol.Schema(
            {
                vol.Required(
                    CONF_FEED_ID, default=subentry.data[CONF_FEED_ID]
                ): _feed_selector(),
                vol.Optional(
                    CONF_JOURNEY_NAME,
                    default=subentry.data.get(CONF_JOURNEY_NAME, ""),
                ): str,
            }
        )
        return self.async_show_form(
            step_id="reconfigure", data_schema=schema, errors=errors
        )

    async def _async_finish_journey(self, destination: DestinationStopGroup) -> Any:
        """Create or update the selected journey subentry."""
        entry = self._get_entry()
        title, journey_data, journey_unique_id = self._journey_data(destination)
        if self._draft.is_reconfigure:
            current_subentry = self._get_reconfigure_subentry()
            if any(
                subentry.unique_id == journey_unique_id
                and subentry.subentry_id != current_subentry.subentry_id
                for subentry in entry.subentries.values()
            ):
                return self.async_abort(reason="already_configured")
            return self.async_update_and_abort(
                entry,
                current_subentry,
                title=title,
                data=journey_data,
                unique_id=journey_unique_id,
            )
        if any(
            subentry.unique_id == journey_unique_id
            for subentry in entry.subentries.values()
        ):
            return self.async_abort(reason="already_configured")
        return self.async_create_entry(
            title=title,
            data=journey_data,
            unique_id=journey_unique_id,
        )
