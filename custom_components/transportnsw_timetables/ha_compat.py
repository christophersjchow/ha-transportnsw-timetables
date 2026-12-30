"""Small compatibility helpers for supported Home Assistant releases."""

from homeassistant.config_entries import ConfigEntry, ConfigSubentry


def get_subentries_of_type(
    entry: ConfigEntry, subentry_type: str
) -> list[ConfigSubentry]:
    """Return subentries of one type using the stable mapping API."""
    return [
        subentry
        for subentry in entry.subentries.values()
        if subentry.subentry_type == subentry_type
    ]
