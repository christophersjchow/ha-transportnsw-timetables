"""Config flow for Transport NSW Timetables."""

from __future__ import annotations

import zipfile
from typing import Any

import voluptuous as vol
from aiohttp import ClientTimeout
from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.helpers import selector
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import TfNSWApiError, TfNSWClient
from .const import CONF_API_KEY, CONF_STOP_IDS, DOMAIN
from .gtfs import Stop, available_stops


def _stop_selector(stops: list[Stop]) -> selector.SelectSelector:
    """Build a selector for stations in the current timetable."""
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


class TransportNSWConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Set up the Sydney Trains feed."""

    VERSION = 1

    def __init__(self) -> None:
        """Initialize the flow."""
        self._api_key: str | None = None
        self._stops: list[Stop] = []

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Validate the API key and load available stations."""
        errors: dict[str, str] = {}
        if user_input is not None:
            self._api_key = user_input[CONF_API_KEY].strip()
            session = async_get_clientsession(
                self.hass, timeout=ClientTimeout(total=120)
            )
            client = TfNSWClient(session, self._api_key)
            try:
                bundle = await client.async_get_schedule()
                self._stops = await self.hass.async_add_executor_job(
                    available_stops, bundle
                )
            except TfNSWApiError as err:
                errors["base"] = (
                    "invalid_auth"
                    if err.status in (401, 403)
                    else "cannot_connect"
                )
            except (OSError, ValueError, zipfile.BadZipFile) as err:
                errors["base"] = "invalid_feed"
                self.hass.logger.debug("Could not read TfNSW schedule: %s", err)
            else:
                if not self._stops:
                    errors["base"] = "invalid_feed"
                else:
                    return await self.async_step_stops()

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema({vol.Required(CONF_API_KEY): str}),
            errors=errors,
        )

    async def async_step_stops(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Let the user choose the stations that will get departure sensors."""
        if user_input is not None:
            stop_ids = user_input[CONF_STOP_IDS]
            if not stop_ids:
                return self.async_show_form(
                    step_id="stops",
                    data_schema=vol.Schema(
                        {vol.Required(CONF_STOP_IDS): _stop_selector(self._stops)}
                    ),
                    errors={"base": "no_stops"},
                )
            await self.async_set_unique_id("sydneytrains")
            self._abort_if_unique_id_configured()
            return self.async_create_entry(
                title="Transport NSW Timetables",
                data={CONF_API_KEY: self._api_key, CONF_STOP_IDS: stop_ids},
            )

        return self.async_show_form(
            step_id="stops",
            data_schema=vol.Schema(
                {vol.Required(CONF_STOP_IDS): _stop_selector(self._stops)}
            ),
        )

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> TransportNSWOptionsFlow:
        """Return the station selection options flow."""
        return TransportNSWOptionsFlow(config_entry)


class TransportNSWOptionsFlow(config_entries.OptionsFlow):
    """Change the stations exposed by the integration."""

    def __init__(self, config_entry: config_entries.ConfigEntry) -> None:
        """Initialize the options flow."""
        self.config_entry = config_entry
        self._stops: list[Stop] = []

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Load station names and save the updated selection."""
        coordinator = self.config_entry.runtime_data.coordinator
        if coordinator.schedule is None:
            return self.async_abort(reason="cannot_connect")
        self._stops = coordinator.schedule.stop_options
        if user_input is not None:
            if not user_input[CONF_STOP_IDS]:
                return self.async_show_form(
                    step_id="init",
                    data_schema=self._schema(),
                    errors={"base": "no_stops"},
                )
            return self.async_create_entry(title="", data=user_input)
        return self.async_show_form(step_id="init", data_schema=self._schema())

    def _schema(self) -> vol.Schema:
        """Return a station selector with the current selection prefilled."""
        current = self.config_entry.options.get(
            CONF_STOP_IDS, self.config_entry.data[CONF_STOP_IDS]
        )
        return vol.Schema(
            {
                vol.Required(
                    CONF_STOP_IDS, default=current
                ): _stop_selector(self._stops)
            }
        )
