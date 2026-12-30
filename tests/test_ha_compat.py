"""Compatibility behavior for supported Home Assistant config entry APIs."""

from types import SimpleNamespace

from custom_components.transportnsw_timetables.ha_compat import (
    get_subentries_of_type,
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
