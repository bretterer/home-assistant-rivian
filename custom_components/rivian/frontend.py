"""Serve the integration's dashboard cards."""

from __future__ import annotations

import hashlib
import logging
from pathlib import Path
from typing import Final

from homeassistant.components.frontend import add_extra_js_url, remove_extra_js_url
from homeassistant.components.http import StaticPathConfig
from homeassistant.core import HomeAssistant, callback

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

FRONTEND_DIR: Final = Path(__file__).parent / "frontend"
TRIP_CARD_FILENAME = "rivian-trip-card.js"
TRIP_CARD_URL = f"/rivian/{TRIP_CARD_FILENAME}"
TRIP_CARD_PATH = FRONTEND_DIR / TRIP_CARD_FILENAME

# The drive analytics cards, served from one folder: a card imports the shared
# rivian-vehicle-bar.js relative to its own URL, with its own query string.
CARDS_URL: Final = "/rivian_static"
CARD_MODULES: Final = (
    "rivian-drive-explorer-card.js",
    "rivian-overview-card.js",
    "rivian-places-card.js",
    "rivian-routes-card.js",
    "rivian-charging-card.js",
    "rivian-efficiency-card.js",
    # Shared by the cards above (imported dynamically) and a tiny card for
    # tabs without a panel header
    "rivian-vehicle-bar.js",
    "rivian-vehicle-bar-card.js",
)
# The card URLs added to the frontend while drive analytics runs
_LOADED_CARDS_KEY: Final = "_loaded_card_urls"


def _file_hash(path: Path) -> str:
    """Return a short hash of a file, so browsers refetch it when it changes."""
    return hashlib.sha256(path.read_bytes()).hexdigest()[:8]


def _card_urls(frontend_dir: Path = FRONTEND_DIR) -> list[str]:
    """Return each card's URL, all with one version: a hash of every card.

    The cards import ``rivian-vehicle-bar.js`` with their own ``?v=``, so every
    module must carry the same one, and a change to any of them refreshes them
    all. Executor-bound (reads the files).
    """
    digest = hashlib.sha256()
    names = []
    for name in CARD_MODULES:
        path = frontend_dir / name
        if not path.is_file():
            continue
        names.append(name)
        digest.update(name.encode() + b"\0" + path.read_bytes())
    version = digest.hexdigest()[:8]
    return [f"{CARDS_URL}/{name}?v={version}" for name in names]


async def async_register_cards(hass: HomeAssistant) -> None:
    """Serve the cards and load the trip card in the frontend.

    The drive analytics cards are only served here; they're loaded while drive
    analytics runs (``async_load_analytics_cards``). Serving them always means
    a browser that still has one of their URLs never gets a 404.
    """
    if "frontend" not in hass.config.components:
        return
    version = await hass.async_add_executor_job(_file_hash, TRIP_CARD_PATH)
    await hass.http.async_register_static_paths(
        [
            StaticPathConfig(TRIP_CARD_URL, str(TRIP_CARD_PATH), True),
            StaticPathConfig(CARDS_URL, str(FRONTEND_DIR), True),
        ]
    )
    add_extra_js_url(hass, f"{TRIP_CARD_URL}?v={version}")


async def async_load_analytics_cards(hass: HomeAssistant) -> None:
    """Load the drive analytics cards in the frontend, once."""
    if "frontend" not in hass.config.components:
        return
    domain_data = hass.data.setdefault(DOMAIN, {})
    if _LOADED_CARDS_KEY in domain_data:
        return
    try:
        urls = await hass.async_add_executor_job(_card_urls)
    except OSError:
        # An unreadable card file must not keep the vehicles from setting up;
        # the next entry to start analytics tries again
        _LOGGER.exception("Couldn't load the Rivian drive analytics cards")
        return
    domain_data[_LOADED_CARDS_KEY] = urls
    for url in urls:
        add_extra_js_url(hass, url)


@callback
def async_unload_analytics_cards(hass: HomeAssistant) -> None:
    """Stop loading the drive analytics cards (drive analytics has stopped)."""
    for url in hass.data.get(DOMAIN, {}).pop(_LOADED_CARDS_KEY, None) or []:
        try:
            remove_extra_js_url(hass, url)
        except (KeyError, ValueError):
            pass
