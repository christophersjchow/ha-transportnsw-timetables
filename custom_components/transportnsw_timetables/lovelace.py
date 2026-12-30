"""Serve and load the bundled Transport NSW journey map card."""

from __future__ import annotations

from pathlib import Path

from homeassistant.components.frontend import add_extra_js_url, remove_extra_js_url
from homeassistant.components.http import StaticPathConfig
from homeassistant.core import HomeAssistant

from .const import DOMAIN

_CARD_DIRECTORY = Path(__file__).parent / "frontend"
_STATIC_PATH = f"/{DOMAIN}"
CARD_MODULE_URL = f"{_STATIC_PATH}/transportnsw-journey-map-card.js"


async def async_register_card_static_path(hass: HomeAssistant) -> None:
    """Serve the card bundle once during integration setup."""
    await hass.http.async_register_static_paths(
        [StaticPathConfig(_STATIC_PATH, str(_CARD_DIRECTORY), False)]
    )


def register_card_module(hass: HomeAssistant) -> None:
    """Load the bundled card while an integration config entry is active."""
    add_extra_js_url(hass, CARD_MODULE_URL)


def remove_card_module(hass: HomeAssistant) -> None:
    """Remove the card module when the final integration entry unloads."""
    remove_extra_js_url(hass, CARD_MODULE_URL)
