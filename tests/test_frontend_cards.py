"""Tests for loading the drive analytics cards in the frontend."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from custom_components.rivian import frontend
from custom_components.rivian.const import DOMAIN


def _hass(components: set[str] | None = None) -> MagicMock:
    hass = MagicMock()
    hass.config.components = {"frontend", "http"} if components is None else components
    hass.data = {}
    hass.async_add_executor_job = AsyncMock(side_effect=lambda func, *args: func(*args))
    return hass


def test_every_card_shares_one_version() -> None:
    """The cards import the vehicle bar with their own ?v=, so it must match."""
    urls = frontend._card_urls()
    assert [url.split("?")[0] for url in urls] == [
        f"{frontend.CARDS_URL}/{name}" for name in frontend.CARD_MODULES
    ]
    assert len({url.split("?v=")[1] for url in urls}) == 1


def test_version_follows_the_cards_content(tmp_path: Path) -> None:
    for name in frontend.CARD_MODULES:
        (tmp_path / name).write_text("// card", encoding="utf-8")
    before = frontend._card_urls(tmp_path)
    (tmp_path / frontend.CARD_MODULES[-1]).write_text("// changed", encoding="utf-8")
    after = frontend._card_urls(tmp_path)
    assert before != after
    assert frontend._card_urls(tmp_path) == after


def test_missing_cards_are_skipped(tmp_path: Path) -> None:
    (tmp_path / frontend.CARD_MODULES[0]).write_text("// card", encoding="utf-8")
    urls = frontend._card_urls(tmp_path)
    assert [url.split("?")[0] for url in urls] == [
        f"{frontend.CARDS_URL}/{frontend.CARD_MODULES[0]}"
    ]


async def test_cards_load_once_and_unload() -> None:
    """Loaded while analytics runs; nothing is left in the frontend afterwards."""
    hass = _hass()
    with (
        patch.object(frontend, "add_extra_js_url") as add_js,
        patch.object(frontend, "remove_extra_js_url") as remove_js,
    ):
        await frontend.async_load_analytics_cards(hass)
        await frontend.async_load_analytics_cards(hass)
        added = [call.args[1] for call in add_js.call_args_list]
        assert added == frontend._card_urls()

        frontend.async_unload_analytics_cards(hass)
        frontend.async_unload_analytics_cards(hass)
        assert [call.args[1] for call in remove_js.call_args_list] == added
    assert frontend._LOADED_CARDS_KEY not in hass.data[DOMAIN]


async def test_unloading_a_url_already_gone_is_harmless() -> None:
    hass = _hass()
    with patch.object(frontend, "add_extra_js_url"):
        await frontend.async_load_analytics_cards(hass)
    with patch.object(frontend, "remove_extra_js_url", side_effect=ValueError):
        frontend.async_unload_analytics_cards(hass)
    assert frontend._LOADED_CARDS_KEY not in hass.data[DOMAIN]


async def test_cards_not_loaded_without_frontend() -> None:
    hass = _hass({"http"})
    with patch.object(frontend, "add_extra_js_url") as add_js:
        await frontend.async_load_analytics_cards(hass)
    add_js.assert_not_called()
    assert hass.data == {}


async def test_an_unreadable_card_does_not_fail_setup() -> None:
    """Logged and skipped, so the vehicles still set up; the next start retries."""
    hass = _hass()
    with (
        patch.object(frontend, "_card_urls", side_effect=PermissionError),
        patch.object(frontend, "add_extra_js_url") as add_js,
    ):
        await frontend.async_load_analytics_cards(hass)
    add_js.assert_not_called()
    assert frontend._LOADED_CARDS_KEY not in hass.data[DOMAIN]
