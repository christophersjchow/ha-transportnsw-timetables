"""Compatibility imports for supported Home Assistant test environments."""

try:
    from pytest_homeassistant.common import MockConfigEntry
except ModuleNotFoundError as err:
    if err.name not in {"pytest_homeassistant", "pytest_homeassistant.common"}:
        raise
    # The historical plugin used this package namespace before it was renamed.
    from pytest_homeassistant_custom_component.common import MockConfigEntry

__all__ = ["MockConfigEntry"]
