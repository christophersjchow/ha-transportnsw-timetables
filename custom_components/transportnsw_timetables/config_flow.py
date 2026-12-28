"""Set up a Transport NSW account and its origin-to-destination journeys."""

from __future__ import annotations

import hashlib
import logging
import os
import zipfile
from typing import Any

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.helpers import selector
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import TfNSWApiError, TfNSWClient
from .const import (
    CONF_API_KEY,
    CONF_DESTINATION_STOP_ID,
    CONF_FEED_ID,
    CONF_JOURNEY_NAME,
    CONF_ORIGIN_STOP_ID,
    CONF_STOP_QUERY,
    DOMAIN,
    FEEDS,
    MAX_STOP_SEARCH_RESULTS,
    SUBENTRY_TYPE_JOURNEY,
)
from .gtfs import GtfsSchedule, Stop, available_stops, search_stops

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


class _JourneyFlowMixin:
    """Share feed search and validation steps between setup and subentry flows."""

    hass: Any
    _api_key_value: str | None
    _feed_id: str | None
    _bundle: bytes | None
    _stops: list[Stop]
    _matching_stops: list[Stop]
    _origin_stop_id: str | None
    _journey_name: str
    _is_reconfigure: bool

    def _init_journey_flow(self) -> None:
        """Initialize shared state for adding or changing a journey."""
        self._api_key_value = None
        self._feed_id = None
        self._bundle = None
        self._stops = []
        self._matching_stops = []
        self._origin_stop_id = None
        self._journey_name = ""
        self._is_reconfigure = False

    async def _async_prepare_feed(self, api_key: str, feed_id: str) -> str | None:
        """Download a feed to validate credentials and search station names."""
        self._api_key_value = api_key.strip()
        self._feed_id = feed_id
        if not self._api_key_value:
            return "invalid_auth"
        feed = FEEDS[feed_id]
        client = TfNSWClient(
            async_get_clientsession(self.hass),
            self._api_key_value,
            feed,
            base_url=os.environ.get(
                "TFNSW_API_BASE_URL", "https://api.transport.nsw.gov.au"
            ),
        )
        try:
            self._bundle = await client.async_get_schedule()
            self._stops = await self.hass.async_add_executor_job(
                available_stops, self._bundle
            )
        except TfNSWApiError as err:
            return "invalid_auth" if err.status in (401, 403) else "cannot_connect"
        except (OSError, ValueError, zipfile.BadZipFile) as err:
            _LOGGER.debug("Could not read TfNSW schedule: %s", err)
            return "invalid_feed"
        return None if self._stops else "invalid_feed"

    async def async_step_origin_search(
        self, user_input: dict[str, Any] | None = None
    ) -> Any:
        """Search the selected feed for the journey's origin station."""
        errors: dict[str, str] = {}
        if user_input is not None:
            self._matching_stops = search_stops(
                self._stops,
                user_input[CONF_STOP_QUERY].strip(),
                MAX_STOP_SEARCH_RESULTS,
            )
            if not self._matching_stops:
                errors["base"] = "no_stops_match"
            else:
                return await self.async_step_origin_select()
        return self.async_show_form(
            step_id="origin_search",
            data_schema=vol.Schema({vol.Required(CONF_STOP_QUERY): str}),
            errors=errors,
        )

    async def async_step_origin_select(
        self, user_input: dict[str, Any] | None = None
    ) -> Any:
        """Choose one of the matching origin stations."""
        if user_input is not None:
            self._origin_stop_id = user_input[CONF_ORIGIN_STOP_ID]
            return await self.async_step_destination_search()
        return self.async_show_form(
            step_id="origin_select",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_ORIGIN_STOP_ID): _stop_selector(
                        self._matching_stops
                    )
                }
            ),
        )

    async def async_step_destination_search(
        self, user_input: dict[str, Any] | None = None
    ) -> Any:
        """Search the selected feed for the journey's destination station."""
        errors: dict[str, str] = {}
        if user_input is not None:
            self._matching_stops = search_stops(
                self._stops,
                user_input[CONF_STOP_QUERY].strip(),
                MAX_STOP_SEARCH_RESULTS,
            )
            if not self._matching_stops:
                errors["base"] = "no_stops_match"
            else:
                return await self.async_step_destination_select()
        return self.async_show_form(
            step_id="destination_search",
            data_schema=vol.Schema({vol.Required(CONF_STOP_QUERY): str}),
            errors=errors,
        )

    async def async_step_destination_select(
        self, user_input: dict[str, Any] | None = None
    ) -> Any:
        """Choose a destination and confirm a direct service exists."""
        errors: dict[str, str] = {}
        if user_input is not None:
            destination_id = user_input[CONF_DESTINATION_STOP_ID]
            if destination_id == self._origin_stop_id:
                errors["base"] = "same_stops"
            elif self._bundle is None or self._origin_stop_id is None:
                return self.async_abort(reason="cannot_connect")
            else:
                try:
                    schedule = await self.hass.async_add_executor_job(
                        GtfsSchedule.from_zip,
                        self._bundle,
                        {self._origin_stop_id, destination_id},
                    )
                except ValueError as err:
                    _LOGGER.debug("Could not validate TfNSW journey: %s", err)
                    errors["base"] = "invalid_feed"
                else:
                    if not schedule.has_direct_journey(
                        self._origin_stop_id, destination_id
                    ):
                        errors["base"] = "no_direct_trips"
                    else:
                        return await self._async_finish_journey(destination_id)
        return self.async_show_form(
            step_id="destination_select",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_DESTINATION_STOP_ID): _stop_selector(
                        self._matching_stops
                    )
                }
            ),
            errors=errors,
        )

    def _journey_data(
        self, destination_stop_id: str
    ) -> tuple[str, dict[str, str], str]:
        """Build stable journey data, unique ID, and display title."""
        origin = next(
            stop for stop in self._stops if stop.stop_id == self._origin_stop_id
        )
        destination = next(
            stop for stop in self._stops if stop.stop_id == destination_stop_id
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
            CONF_JOURNEY_NAME: self._journey_name.strip(),
        }
        return title, data, unique_id

    async def _async_finish_journey(self, destination_stop_id: str) -> Any:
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
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Update the shared TfNSW API key."""
        entry = self._get_reconfigure_entry()
        feed_id = next(iter(entry.subentries.values()), None)
        existing_feed = feed_id.data.get(CONF_FEED_ID) if feed_id else next(iter(FEEDS))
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

    async def _async_finish_journey(self, destination_stop_id: str) -> Any:
        """Create an account entry containing its initial journey subentry."""
        api_key = self._api_key_value
        if api_key is None:
            return self.async_abort(reason="cannot_connect")
        title, journey_data, journey_unique_id = self._journey_data(destination_stop_id)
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

    async def _async_finish_journey(self, destination_stop_id: str) -> Any:
        """Create or update the selected journey subentry."""
        entry = self._get_entry()
        title, journey_data, journey_unique_id = self._journey_data(destination_stop_id)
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
