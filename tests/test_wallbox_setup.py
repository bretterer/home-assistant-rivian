"""Tests for setting up the entry when the wallboxes can't be loaded."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.rivian import async_load_wallboxes
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady

WALLBOX = {"wallboxId": "wallbox"}


def wallbox_coordinator(refresh: AsyncMock) -> SimpleNamespace:
    """A wallbox coordinator whose first refresh does what `refresh` does."""
    return SimpleNamespace(data=None, async_config_entry_first_refresh=refresh)


async def test_loaded_wallboxes_are_kept() -> None:
    """Wallboxes that load are left as the coordinator fetched them."""
    coordinator = wallbox_coordinator(AsyncMock())

    async def refresh() -> None:
        coordinator.data = [WALLBOX]

    coordinator.async_config_entry_first_refresh.side_effect = refresh
    await async_load_wallboxes(coordinator)
    assert coordinator.data == [WALLBOX]


async def test_failed_wallboxes_do_not_block_setup() -> None:
    """A failing charging API leaves no wallboxes instead of retrying setup."""
    error = ConfigEntryNotReady()
    error.__cause__ = Exception("404, message='Attempt to decode JSON'")
    coordinator = wallbox_coordinator(AsyncMock(side_effect=error))
    await async_load_wallboxes(coordinator)
    assert coordinator.data == []


async def test_failed_login_still_asks_to_log_in_again() -> None:
    """An expired login is not swallowed with the wallboxes."""
    coordinator = wallbox_coordinator(AsyncMock(side_effect=ConfigEntryAuthFailed))
    with pytest.raises(ConfigEntryAuthFailed):
        await async_load_wallboxes(coordinator)
    assert coordinator.data is None
