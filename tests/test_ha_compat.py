"""Compatibility behavior for supported Home Assistant config entry APIs."""

from types import SimpleNamespace

from custom_components.transportnsw_timetables.ha_compat import (
    get_subentries_of_type,
    start_reauth_if_available,
)


def test_get_subentries_of_type_uses_subentries_mapping() -> None:
    """Filter the stable subentries mapping without a newer convenience method."""
    journey = SimpleNamespace(subentry_type="journey")
    account_settings = SimpleNamespace(subentry_type="account_settings")
    entry = SimpleNamespace(
        subentries={"journey": journey, "account_settings": account_settings}
    )

    assert not hasattr(entry, "get_subentries_of_type")
    assert get_subentries_of_type(entry, "journey") == [journey]


def test_start_reauth_if_available_falls_back_to_legacy_api() -> None:
    """Use HA 2025.3's async_start_reauth when the newer method is absent."""
    calls = []
    hass = object()
    data = {"feed_id": "buses"}

    def async_start_reauth(received_hass, *, data):
        calls.append((received_hass, data))

    entry = SimpleNamespace(async_start_reauth=async_start_reauth)

    start_reauth_if_available(entry, hass, data=data)

    assert calls == [(hass, data)]


def test_start_reauth_if_available_prefers_current_api() -> None:
    """Prefer the current API where available."""
    calls = []
    hass = object()
    data = {"feed_id": "metro"}

    def async_start_reauth_if_available(received_hass, *, data):
        calls.append(("current", received_hass, data))

    def async_start_reauth(received_hass, *, data):
        calls.append(("legacy", received_hass, data))

    entry = SimpleNamespace(
        async_start_reauth_if_available=async_start_reauth_if_available,
        async_start_reauth=async_start_reauth,
    )

    start_reauth_if_available(entry, hass, data=data)

    assert calls == [("current", hass, data)]
