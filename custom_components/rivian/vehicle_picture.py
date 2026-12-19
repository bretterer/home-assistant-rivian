"""Each vehicle's picture for the dashboard's Overview, kept in the analytics DB.

The Overview card shows Rivian's own vehicle images (the image entities) when
the image API has them. It returns none for some vehicles (seen for a 2025 R1S
at every image version, for both the vehicle and its order), so a picture can
be set from any image URL with ``rivian.set_vehicle_picture``: it is
downloaded once, saved per VIN, and served by the vehicle's picture entity.
"""

from __future__ import annotations

import logging
import time
from typing import Final
from urllib.parse import urlsplit

import aiohttp

from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .analytics_db import VehiclePicture

_LOGGER = logging.getLogger(__name__)

DOWNLOAD_TIMEOUT: Final = aiohttp.ClientTimeout(total=30)
MAX_PICTURE_BYTES: Final = 10 * 1024 * 1024


def sniff_image_type(data: bytes) -> str | None:
    """The raster image type ``data`` really is (by its magic bytes), or None.

    Only JPEG, PNG, GIF and WebP are accepted. The stored picture is served
    from Home Assistant's own origin by the image entity, so a document type
    that can carry script (SVG, HTML) must never be stored, whatever the
    server's Content-Type said.
    """
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def url_host(url: str) -> str:
    """Return only a URL's host, for logs and errors.

    A picture URL can be signed (a token in its path or query), so the whole
    URL is never logged.
    """
    return urlsplit(url).hostname or "an unknown host"


async def download_image(hass: HomeAssistant, url: str) -> tuple[str, bytes] | None:
    """Fetch an image; return (content type, bytes), or None if it isn't one.

    The returned type comes from the bytes (``sniff_image_type``), not the
    response header, so only real JPEG/PNG/GIF/WebP data is ever kept.
    """
    session = async_get_clientsession(hass)
    async with session.get(url, timeout=DOWNLOAD_TIMEOUT) as response:
        if response.status != 200 or not response.content_type.startswith("image/"):
            _LOGGER.debug(
                "Picture request to %s returned HTTP %s (%s)",
                url_host(url),
                response.status,
                response.content_type,
            )
            return None
        chunks: list[bytes] = []
        size = 0
        async for chunk in response.content.iter_chunked(64 * 1024):
            size += len(chunk)
            if size > MAX_PICTURE_BYTES:
                _LOGGER.warning(
                    "Picture from %s is larger than 10 MB; not saved", url_host(url)
                )
                return None
            chunks.append(chunk)
        data = b"".join(chunks)
        kind = sniff_image_type(data)
        if kind is None:
            _LOGGER.warning(
                "Picture from %s is not a JPEG, PNG, GIF or WebP image; not saved",
                url_host(url),
            )
            return None
        return kind, data


async def async_picture_from_url(hass: HomeAssistant, url: str) -> VehiclePicture:
    """Download a user-chosen picture; raise ValueError if it isn't a usable image."""
    try:
        downloaded = await download_image(hass, url)
    except (aiohttp.ClientError, TimeoutError, ValueError) as err:
        # Raised without the original error, whose text can hold the URL
        raise ValueError(
            f"Couldn't download the picture from {url_host(url)} ({type(err).__name__})"
        ) from None
    if downloaded is None:
        raise ValueError(
            f"The picture URL on {url_host(url)} did not return a JPEG, PNG, GIF "
            "or WebP image of at most 10 MB"
        )
    content_type, data = downloaded
    return VehiclePicture("ok", content_type, data, url, ["manual"], time.time())
