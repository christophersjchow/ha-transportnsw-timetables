"""Shared fixtures for the Home Assistant test suites."""

import pytest


@pytest.fixture(autouse=True)
def enable_custom_integration_tests(enable_custom_integrations):
    """Allow the legacy test plugin to load this repository's integration."""
    yield
