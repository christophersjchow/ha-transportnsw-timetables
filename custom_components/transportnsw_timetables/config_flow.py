"""Set up a Transport NSW account and its origin-to-destination journeys."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import time
import zipfile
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
    Stop,
    available_stops,
    group_destination_stops,
    search_stops,
)
from .schedule_acquisition import async_get_schedule_acquisition

_LOGGER = logging.getLogger(__name__)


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
    _api_key_value: str | None
    _feed_id: str | None
    _bundle: bytes | None
    _stops: list[Stop]
    _matching_origin_stops: list[Stop]
    _matching_destination_groups: list[DestinationStopGroup]
    _origin_stop_id: str | None
    _destination_stop_id: str | None
    _destination_group: DestinationStopGroup | None
    _origin_query: str
    _destination_query: str
    _journey_name: str
    _is_reconfigure: bool
    _route_check_task: asyncio.Task[None] | None
    _route_check_error: str | None
    _route_check_cache: dict[tuple[str, str, tuple[str, ...]], bool]

    def _init_journey_flow(self) -> None:
        """Initialize shared state for adding or changing a journey."""
        self._api_key_value = None
        self._feed_id = None
        self._bundle = None
        self._stops = []
        self._matching_origin_stops = []
        self._matching_destination_groups = []
        self._origin_stop_id = None
        self._destination_stop_id = None
        self._destination_group = None
        self._origin_query = ""
        self._destination_query = ""
        self._journey_name = ""
        self._is_reconfigure = False
        self._route_check_task = None
        self._route_check_error = None
        self._route_check_cache = {}

    def _clear_destination_search(self, *, clear_query: bool = False) -> None:
        """Drop route results when the selected origin or feed changes."""
        task = self._route_check_task
        if task is not None and not task.done():
            task.cancel()
        self._route_check_task = None
        self._route_check_error = None
        self._matching_destination_groups = []
        self._destination_stop_id = None
        self._destination_group = None
        if clear_query:
            self._destination_query = ""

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

            async def parse_stops(bundle: bytes) -> list[Stop]:
                stops = await self.hass.async_add_executor_job(available_stops, bundle)
                if not stops:
                    raise ValueError("The timetable archive has no selectable stops")
                return stops

            if force_refresh:
                bundle = await client.async_get_schedule()
                stops = await parse_stops(bundle)
            else:
                acquired = await schedule_acquisition.async_acquire(client, parse_stops)
                bundle = acquired.bundle
                stops = acquired.value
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

        previous_feed_id = self._feed_id
        self._api_key_value = api_key
        self._feed_id = feed_id
        self._bundle = bundle
        self._stops = stops
        if previous_feed_id is not None and previous_feed_id != feed_id:
            self._origin_stop_id = None
            self._origin_query = ""
            self._matching_origin_stops = []
            self._clear_destination_search(clear_query=True)
            self._route_check_cache.clear()
        _LOGGER.debug(
            "Prepared TfNSW feed %s (%d bytes, %d stations) in %.2f seconds",
            feed_id,
            len(bundle),
            len(stops),
            time.perf_counter() - started,
        )
        return None if stops else "invalid_feed"

    def _selected_stop_name(self, stop_id: str | None) -> str:
        """Return a readable label for a selected station."""
        return next(
            (stop.name for stop in self._stops if stop.stop_id == stop_id),
            "Not selected",
        )

    def _journey_placeholders(self) -> dict[str, str]:
        """Describe the current route in navigation and review menus."""
        feed = FEEDS.get(self._feed_id or "")
        return {
            "feed": feed.name if feed else "Not selected",
            "origin": self._selected_stop_name(self._origin_stop_id),
            "origin_query": self._origin_query or "Not selected",
            "destination": (
                self._destination_group.name
                if self._destination_group
                else f"stops matching '{self._destination_query}'"
                if self._destination_query
                else "a matching stop"
            ),
            "destination_query": self._destination_query or "Not selected",
            "journey_name": self._journey_name.strip() or "Automatic name",
        }

    def _destination_search_schema(self) -> vol.Schema:
        """Build a search form that keeps the user's last query."""
        return vol.Schema(
            {vol.Required(CONF_STOP_QUERY, default=self._destination_query): str}
        )

    def _destination_candidates(self) -> list[DestinationStopGroup]:
        """Return places not already checked as having no direct service."""
        if self._origin_stop_id is None:
            return self._matching_destination_groups
        feed_id = self._feed_id or ""
        return [
            group
            for group in self._matching_destination_groups
            if self._route_check_cache.get(
                (feed_id, self._origin_stop_id, group.stop_ids)
            )
            is not False
        ]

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
            self._origin_query = user_input[CONF_STOP_QUERY].strip()
            self._matching_origin_stops = search_stops(
                self._stops,
                self._origin_query,
                MAX_STOP_SEARCH_RESULTS,
            )
            if not self._matching_origin_stops:
                errors["base"] = "no_stops_match"
            else:
                return await self.async_step_origin_select()
        return self.async_show_form(
            step_id="origin_search",
            data_schema=vol.Schema(
                {vol.Required(CONF_STOP_QUERY, default=self._origin_query): str}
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
            self._origin_stop_id = user_input[CONF_ORIGIN_STOP_ID]
            self._clear_destination_search(clear_query=True)
            return await self.async_step_journey_navigation()
        origin_field = (
            vol.Required(
                CONF_ORIGIN_STOP_ID,
                default=self._origin_stop_id,
            )
            if self._origin_stop_id
            in {stop.stop_id for stop in self._matching_origin_stops}
            else vol.Required(CONF_ORIGIN_STOP_ID)
        )
        return self.async_show_form(
            step_id="origin_select",
            data_schema=vol.Schema(
                {origin_field: _stop_selector(self._matching_origin_stops)}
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
            if query == self._destination_query and self._matching_destination_groups:
                if not self._destination_candidates():
                    return self._show_destination_menu("destination_search_empty")
                return self._show_destination_menu(
                    "destination_matches_menu", include_destination_select=True
                )
            self._clear_destination_search()
            self._destination_query = query
            matches = search_stops(
                self._stops,
                query,
                MAX_STOP_SEARCH_RESULTS,
            )
            self._matching_destination_groups = [
                group
                for group in group_destination_stops(
                    self._stops, {stop.stop_id for stop in matches}
                )
                if self._origin_stop_id not in group.stop_ids
            ]
            if not matches:
                errors["base"] = "no_stops_match"
            elif not self._matching_destination_groups:
                errors["base"] = "same_stops"
            elif self._bundle is None or self._origin_stop_id is None:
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
        started_search = False
        if self._route_check_task is None:
            self._route_check_task = self.hass.async_create_task(
                self._async_check_direct_service()
            )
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
            try:
                task.result()
            except Exception:  # noqa: BLE001 - keep errors inside the flow
                self._route_check_error = "invalid_feed"
                _LOGGER.exception(
                    "Unexpected error checking TfNSW route for feed %s",
                    self._feed_id,
                )
            self._route_check_task = None
        if self._route_check_error:
            error_step = (
                "destination_search_empty"
                if self._route_check_error == "no_direct_trips"
                else "destination_search_failed"
            )
            return self._show_destination_menu(
                error_step,
                include_destination_select=(
                    self._route_check_error == "no_direct_trips"
                ),
            )
        if self._destination_group is None:
            return self._show_destination_menu("destination_search_empty")
        route_cache_key = (
            self._feed_id or "",
            self._origin_stop_id or "",
            self._destination_group.stop_ids,
        )
        if self._route_check_cache.get(route_cache_key) is not True:
            return self._show_destination_menu("destination_search_failed")
        return await self.async_step_journey_review()

    async def _async_check_direct_service(self) -> None:
        """Check one selected station pair without blocking the config flow UI."""
        if self._bundle is None or self._origin_stop_id is None:
            self._route_check_error = "invalid_feed"
            return

        started = time.perf_counter()
        destination = self._destination_group
        if destination is None:
            self._route_check_error = "invalid_feed"
            return
        route_cache_key = (
            self._feed_id or "",
            self._origin_stop_id,
            destination.stop_ids,
        )
        if route_cache_key in self._route_check_cache:
            self._route_check_error = (
                None if self._route_check_cache[route_cache_key] else "no_direct_trips"
            )
            return
        selected_stop_ids = {self._origin_stop_id, *destination.stop_ids}
        try:
            schedule = await self.hass.async_add_executor_job(
                GtfsSchedule.from_zip, self._bundle, selected_stop_ids
            )
        except (OSError, ValueError, zipfile.BadZipFile) as err:
            self._route_check_error = "invalid_feed"
            _LOGGER.debug(
                "Could not check TfNSW route for feed %s from %s to %s (%s)",
                self._feed_id,
                self._origin_stop_id,
                destination.name,
                type(err).__name__,
            )
            return

        has_direct_service = schedule.has_direct_journey(
            self._origin_stop_id, destination.stop_ids
        )
        self._route_check_cache[route_cache_key] = has_direct_service
        self._route_check_error = None if has_direct_service else "no_direct_trips"
        _LOGGER.debug(
            "Checked TfNSW route for feed %s from %s to %s: %s in %.2f seconds",
            self._feed_id,
            self._origin_stop_id,
            destination.name,
            "direct service found" if has_direct_service else "no direct service",
            time.perf_counter() - started,
        )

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
            self._destination_stop_id = destination_id
            self._destination_group = next(
                group for group in candidates if group.stop_id == destination_id
            )
            route_cache_key = (
                self._feed_id or "",
                self._origin_stop_id or "",
                self._destination_group.stop_ids,
            )
            if route_cache_key in self._route_check_cache:
                self._route_check_error = (
                    None
                    if self._route_check_cache[route_cache_key]
                    else "no_direct_trips"
                )
                return await self.async_step_destination_result()
            self._route_check_error = None
            self._route_check_task = None
            return await self.async_step_check_direct_services()
        destination_field = (
            vol.Required(
                CONF_DESTINATION_STOP_ID,
                default=self._destination_stop_id,
            )
            if self._destination_stop_id in {group.stop_id for group in candidates}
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
        if self._origin_stop_id is None or self._destination_group is None:
            return await self.async_step_journey_navigation()
        route_cache_key = (
            self._feed_id or "",
            self._origin_stop_id,
            self._destination_group.stop_ids,
        )
        route_check = self._route_check_cache.get(route_cache_key)
        if route_check is False:
            return self._show_destination_menu(
                "destination_search_empty", include_destination_select=True
            )
        if route_check is None:
            self._route_check_error = None
            self._route_check_task = None
            return await self.async_step_check_direct_services()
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
        if (
            self._origin_stop_id is None
            or self._destination_group is None
            or self._route_check_cache.get(
                (
                    self._feed_id or "",
                    self._origin_stop_id,
                    self._destination_group.stop_ids,
                )
            )
            is not True
        ):
            return self.async_abort(reason="incomplete_journey")
        return await self._async_finish_journey(self._destination_group)

    async def async_step_journey_settings(
        self, user_input: dict[str, Any] | None = None
    ) -> Any:
        """Change the mode or display name without losing the selected route."""
        errors: dict[str, str] = {}
        if user_input is not None:
            selected_feed_id = user_input[CONF_FEED_ID]
            selected_name = user_input.get(CONF_JOURNEY_NAME, "").strip()
            if selected_feed_id == self._feed_id:
                self._journey_name = selected_name
                if self._destination_group is not None:
                    return await self.async_step_journey_review()
                return await self.async_step_journey_navigation()

            if self._api_key_value is None:
                return self.async_abort(reason="cannot_connect")
            error = await self._async_prepare_feed(
                self._api_key_value, selected_feed_id
            )
            if error:
                errors["base"] = error
            else:
                self._journey_name = selected_name
                return await self.async_step_origin_search()

        user_input = user_input or {}
        return self.async_show_form(
            step_id="journey_settings",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_FEED_ID,
                        default=user_input.get(CONF_FEED_ID, self._feed_id),
                    ): _feed_selector(),
                    vol.Optional(
                        CONF_JOURNEY_NAME,
                        default=user_input.get(CONF_JOURNEY_NAME, self._journey_name),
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
        origin = next(
            stop for stop in self._stops if stop.stop_id == self._origin_stop_id
        )
        feed_id = self._feed_id
        if feed_id is None:
            raise ValueError("The transport feed has not been selected")
        title = self._journey_name.strip() or f"{origin.name} to {destination.name}"
        unique_id = f"{feed_id}:{origin.stop_id}:{destination.stop_id}"
        data = {
            CONF_FEED_ID: feed_id,
            CONF_ORIGIN_STOP_ID: origin.stop_id,
            CONF_DESTINATION_STOP_ID: destination.stop_id,
            CONF_DESTINATION_STOP_IDS: list(destination.stop_ids),
            CONF_DESTINATION_NAME: destination.name,
            CONF_JOURNEY_NAME: self._journey_name.strip(),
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
            self._journey_name = user_input.get(CONF_JOURNEY_NAME, "")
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
            for subentry in entry.get_subentries_of_type(SUBENTRY_TYPE_JOURNEY)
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
        api_key = self._api_key_value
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
            self._journey_name = user_input.get(CONF_JOURNEY_NAME, "")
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
            self._journey_name = user_input.get(CONF_JOURNEY_NAME, "")
            error = await self._async_prepare_feed(
                self._get_entry().data[CONF_API_KEY], user_input[CONF_FEED_ID]
            )
            if error:
                errors["base"] = error
            else:
                self._is_reconfigure = True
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
        if self._is_reconfigure:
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
