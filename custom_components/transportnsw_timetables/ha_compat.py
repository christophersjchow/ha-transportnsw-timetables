"""Small compatibility helpers for supported Home Assistant releases."""

from typing import Any

from homeassistant.config_entries import ConfigEntry, ConfigSubentry
from homeassistant.core import HomeAssistant


def get_subentries_of_type(
    entry: ConfigEntry, subentry_type: str
) -> list[ConfigSubentry]:
    """Return subentries of one type using the stable mapping API."""
    return [
        subentry
        for subentry in entry.subentries.values()
        if subentry.subentry_type == subentry_type
    ]


def start_reauth_if_available(
    entry: ConfigEntry, hass: HomeAssistant, *, data: dict[str, Any]
) -> None:
    """Start reauthentication across HA versions with different method names."""
    start_reauth = getattr(entry, "async_start_reauth_if_available", None)
    if start_reauth is None:
        start_reauth = entry.async_start_reauth
    start_reauth(hass, data=data)
