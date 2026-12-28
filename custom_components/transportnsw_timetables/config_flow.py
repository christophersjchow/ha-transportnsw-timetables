"""Config flow for Transport NSW Timetables."""

from __future__ import annotations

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
    CONF_ADD_MORE,
    CONF_API_KEY,
    CONF_FEED_ID,
    CONF_REMOVE_STOP_IDS,
    CONF_REPLACE_SELECTION,
    CONF_STOP_IDS,
    CONF_STOP_QUERY,
    DOMAIN,
    FEEDS,
    MAX_STOP_SEARCH_RESULTS,
)
from .gtfs import Stop, available_stops, search_stops

_LOGGER = logging.getLogger(__name__)


def _feed_selector() -> selector.SelectSelector:
    """Build a selector for the available matching timetable feeds."""
    return selector.SelectSelector(
        selector.SelectSelectorConfig(
            options=[
                selector.SelectOptionDict(value=feed_id, label=feed.name)
                for feed_id, feed in FEEDS.items()
            ]
        )
    )


def _stop_selector(stops: list[Stop]) -> selector.SelectSelector:
    """Build a selector for a bounded list of matching stops."""
    return selector.SelectSelector(
        selector.SelectSelectorConfig(
            options=[
                selector.SelectOptionDict(
                    value=stop.stop_id,
                    label=f"{stop.name} ({stop.code})" if stop.code else stop.name,
                )
                for stop in stops
            ],
            multiple=True,
        )
    )


def _ids(value: Any) -> set[str]:
    """Normalize a multi-select result."""
    if isinstance(value, str):
        return {value} if value else set()
    if isinstance(value, list):
        return {item for item in value if isinstance(item, str)}
    return set()


class TransportNSWConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Set up one TfNSW feed and its station boards."""

    VERSION = 1

    def __init__(self) -> None:
        """Initialize the flow."""
        self._api_key: str | None = None
        self._feed_id: str | None = None
        self._stops: list[Stop] = []
        self._matching_stops: list[Stop] = []
        self._selected_stop_ids: set[str] = set()

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Validate the API key and download the selected feed's stop list."""
        errors: dict[str, str] = {}
        if user_input is not None:
            self._api_key = user_input[CONF_API_KEY].strip()
            self._feed_id = user_input[CONF_FEED_ID]
            feed = FEEDS[self._feed_id]
            client = TfNSWClient(
                async_get_clientsession(self.hass),
                self._api_key,
                feed,
                base_url=os.environ.get(
                    "TFNSW_API_BASE_URL", "https://api.transport.nsw.gov.au"
                ),
            )
            try:
                bundle = await client.async_get_schedule()
                self._stops = await self.hass.async_add_executor_job(
                    available_stops, bundle
                )
            except TfNSWApiError as err:
                errors["base"] = (
                    "invalid_auth" if err.status in (401, 403) else "cannot_connect"
                )
            except (OSError, ValueError, zipfile.BadZipFile) as err:
                errors["base"] = "invalid_feed"
                _LOGGER.debug("Could not read TfNSW schedule: %s", err)
            else:
                if not self._stops:
                    errors["base"] = "invalid_feed"
                else:
                    return await self.async_step_stop_search()

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_FEED_ID): _feed_selector(),
                    vol.Required(CONF_API_KEY): str,
                }
            ),
            errors=errors,
        )

    async def async_step_stop_search(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Search a large feed's stops without sending thousands of options."""
        errors: dict[str, str] = {}
        if user_input is not None:
            query = user_input[CONF_STOP_QUERY].strip()
            self._matching_stops = search_stops(
                self._stops, query, MAX_STOP_SEARCH_RESULTS
            )
            if not self._matching_stops:
                errors["base"] = "no_stops_match"
            else:
                return await self.async_step_stops()
        return self.async_show_form(
            step_id="stop_search",
            data_schema=vol.Schema({vol.Required(CONF_STOP_QUERY): str}),
            errors=errors,
        )

    async def async_step_stops(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Collect matching stops, allowing more than one search."""
        errors: dict[str, str] = {}
        if user_input is not None:
            self._selected_stop_ids.update(_ids(user_input.get(CONF_STOP_IDS)))
            if user_input.get(CONF_ADD_MORE, False):
                return await self.async_step_stop_search()
            if not self._selected_stop_ids:
                errors["base"] = "no_stops"
            else:
                feed_id = self._feed_id
                if feed_id is None or self._api_key is None:
                    return self.async_abort(reason="cannot_connect")
                await self.async_set_unique_id(feed_id)
                self._abort_if_unique_id_configured()
                return self.async_create_entry(
                    title=f"Transport NSW Timetables - {FEEDS[feed_id].name}",
                    data={
                        CONF_API_KEY: self._api_key,
                        CONF_FEED_ID: feed_id,
                        CONF_STOP_IDS: sorted(self._selected_stop_ids),
                    },
                )
        return self.async_show_form(
            step_id="stops",
            data_schema=vol.Schema(
                {
                    vol.Optional(CONF_STOP_IDS, default=[]): _stop_selector(
                        self._matching_stops
                    ),
                    vol.Optional(CONF_ADD_MORE, default=False): bool,
                }
            ),
            errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> TransportNSWOptionsFlow:
        """Return the station selection options flow."""
        return TransportNSWOptionsFlow(config_entry)


class TransportNSWOptionsFlow(config_entries.OptionsFlow):
    """Search and change the stops exposed by the integration."""

    def __init__(self, config_entry: config_entries.ConfigEntry) -> None:
        """Initialize the options flow."""
        self.config_entry = config_entry
        self._stops: list[Stop] = []
        self._matching_stops: list[Stop] = []
        self._selected_stop_ids: set[str] = set()

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Choose whether to add stops or replace the current selection."""
        errors: dict[str, str] = {}
        if user_input is not None:
            coordinator = self.config_entry.runtime_data.coordinator
            if coordinator.schedule is None:
                return self.async_abort(reason="cannot_connect")
            self._stops = coordinator.schedule.stop_options
            current = set(
                self.config_entry.options.get(
                    CONF_STOP_IDS, self.config_entry.data[CONF_STOP_IDS]
                )
            )
            self._selected_stop_ids = (
                set() if user_input.get(CONF_REPLACE_SELECTION, False) else current
            )
            query = user_input[CONF_STOP_QUERY].strip()
            self._matching_stops = search_stops(
                self._stops, query, MAX_STOP_SEARCH_RESULTS
            )
            if not self._matching_stops:
                errors["base"] = "no_stops_match"
            else:
                return await self.async_step_stops()
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_STOP_QUERY): str,
                    vol.Optional(CONF_REPLACE_SELECTION, default=False): bool,
                }
            ),
            errors=errors,
        )

    async def async_step_stop_search(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Search for another stop to add to the selection."""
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
                return await self.async_step_stops()
        return self.async_show_form(
            step_id="stop_search",
            data_schema=vol.Schema({vol.Required(CONF_STOP_QUERY): str}),
            errors=errors,
        )

    async def async_step_stops(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Apply searched stops and optionally remove prior selections."""
        errors: dict[str, str] = {}
        if user_input is not None:
            self._selected_stop_ids.update(_ids(user_input.get(CONF_STOP_IDS)))
            self._selected_stop_ids.difference_update(
                _ids(user_input.get(CONF_REMOVE_STOP_IDS))
            )
            if user_input.get(CONF_ADD_MORE, False):
                return await self.async_step_stop_search()
            if not self._selected_stop_ids:
                errors["base"] = "no_stops"
            else:
                return self.async_create_entry(
                    title="",
                    data={CONF_STOP_IDS: sorted(self._selected_stop_ids)},
                )
        selected_stops = [
            stop for stop in self._stops if stop.stop_id in self._selected_stop_ids
        ]
        return self.async_show_form(
            step_id="stops",
            data_schema=vol.Schema(
                {
                    vol.Optional(CONF_STOP_IDS, default=[]): _stop_selector(
                        self._matching_stops
                    ),
                    vol.Optional(CONF_REMOVE_STOP_IDS, default=[]): _stop_selector(
                        selected_stops
                    ),
                    vol.Optional(CONF_ADD_MORE, default=False): bool,
                }
            ),
            errors=errors,
        )
