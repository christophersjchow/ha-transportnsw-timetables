"""Tests for the bundled Lovelace module resource lifecycle."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from custom_components.transportnsw_timetables.lovelace import (
    CARD_MODULE_URL,
    async_register_card_static_path,
    register_card_module,
    remove_card_module,
)
from custom_components.transportnsw_timetables import async_setup


@pytest.mark.asyncio
async def test_static_card_path_uses_packaged_module_without_cache_headers() -> None:
    register_paths = AsyncMock()
    hass = SimpleNamespace(
        http=SimpleNamespace(async_register_static_paths=register_paths)
    )

    await async_register_card_static_path(hass)

    register_paths.assert_awaited_once()
    (paths,) = register_paths.await_args.args
    assert paths[0].url_path == "/transportnsw_timetables"
    assert paths[0].cache_headers is False
    assert Path(paths[0].path, "transportnsw-journey-map-card.js").is_file()


def test_card_module_is_added_and_removed_by_the_integration() -> None:
    hass = object()

    with (
        patch(
            "custom_components.transportnsw_timetables.lovelace.add_extra_js_url"
        ) as add_module,
        patch(
            "custom_components.transportnsw_timetables.lovelace.remove_extra_js_url"
        ) as remove_module,
    ):
        register_card_module(hass)
        remove_card_module(hass)

    add_module.assert_called_once_with(hass, CARD_MODULE_URL)
    remove_module.assert_called_once_with(hass, CARD_MODULE_URL)


@pytest.mark.asyncio
async def test_integration_setup_registers_static_resource_and_websocket_api() -> None:
    hass = object()
    register_static = AsyncMock()

    with (
        patch(
            "custom_components.transportnsw_timetables.async_register_card_static_path",
            new=register_static,
        ),
        patch(
            "custom_components.transportnsw_timetables.async_register_route_map_command"
        ) as register_websocket,
    ):
        assert await async_setup(hass, {})

    register_static.assert_awaited_once_with(hass)
    register_websocket.assert_called_once_with(hass)
