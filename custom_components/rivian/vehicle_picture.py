"""Each vehicle's picture for the dashboard's Overview, kept in the analytics DB.

The Overview card shows Rivian's own vehicle images (the image entities) when
the image API has them. It returns none for some vehicles (seen for a 2025 R1S
at every image version, for both the vehicle and its order), so a picture can
be set from any image URL with ``rivian.set_vehicle_picture``: it is
downloaded once, saved per VIN, and served by the vehicle's picture entity.
"""

from __future__ import annotations

import ipaddress
import logging
import time
from typing import Any, Final
from urllib.parse import urljoin, urlsplit

import aiohttp
from aiohttp.resolver import ThreadedResolver

from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import (
    SERVER_SOFTWARE,
    async_get_clientsession,
)
from homeassistant.util import ssl as ssl_util

from .analytics_db import VehiclePicture

_LOGGER = logging.getLogger(__name__)

DOWNLOAD_TIMEOUT: Final = aiohttp.ClientTimeout(total=30)
MAX_PICTURE_BYTES: Final = 10 * 1024 * 1024
MAX_REDIRECTS: Final = 5
REDIRECT_STATUSES: Final = frozenset({301, 302, 303, 307, 308})


class PictureRedirectError(ValueError):
    """A picture server redirected somewhere the download won't follow."""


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


def _is_public(host: str) -> bool:
    """Whether an IP address is on the public internet (not local, private, etc.)."""
    return ipaddress.ip_address(host.split("%", 1)[0]).is_global


class _PublicResolver(ThreadedResolver):
    """A resolver that refuses any name with a non-public address.

    The check runs on the very lookup the connection uses, so a server can't
    answer one lookup with a public address and the next with a local one.
    """

    async def resolve(self, host: str, port: int = 0, family: Any = 0) -> list[Any]:
        """Resolve ``host``; raise if any of its addresses isn't public."""
        hosts = await super().resolve(host, port, family)
        if not hosts or not all(_is_public(str(item["host"])) for item in hosts):
            raise PictureRedirectError("redirected to a local network address")
        return hosts


def _public_session() -> aiohttp.ClientSession:
    """A session that only connects to public addresses, for redirect targets."""
    connector = aiohttp.TCPConnector(
        resolver=_PublicResolver(), ssl=ssl_util.client_context()
    )
    return aiohttp.ClientSession(
        connector=connector, headers={"User-Agent": SERVER_SOFTWARE}
    )


def _check_redirect(target: str) -> None:
    """Refuse a redirect to anything but a public http(s) address.

    The administrator chose the first URL, but not where its server redirects:
    a remote host must not be able to point Home Assistant at a service on its
    own network. A name is checked when it's resolved (``_PublicResolver``);
    an IP address skips the resolver, so it's checked here.
    """
    parts = urlsplit(target)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise PictureRedirectError("redirected to a URL that isn't http or https")
    try:
        literal = _is_public(parts.hostname)
    except ValueError:
        return  # a name: checked by the resolver
    if not literal:
        raise PictureRedirectError("redirected to a local network address")


async def download_image(hass: HomeAssistant, url: str) -> tuple[str, bytes] | None:
    """Fetch an image; return (content type, bytes), or None if it isn't one.

    The returned type comes from the bytes (``sniff_image_type``), not the
    response header, so only real JPEG/PNG/GIF/WebP data is ever kept.
    Redirects are followed by hand, only to public addresses: every hop after
    the first goes through a session that connects to nothing else
    (``_public_session``).
    """
    session = async_get_clientsession(hass)
    redirected: aiohttp.ClientSession | None = None
    current = url
    try:
        for _hop in range(MAX_REDIRECTS + 1):
            async with session.get(
                current, timeout=DOWNLOAD_TIMEOUT, allow_redirects=False
            ) as response:
                if response.status in REDIRECT_STATUSES:
                    location = response.headers.get("Location")
                    if not location:
                        return None
                    current = urljoin(current, location)
                    _check_redirect(current)
                    if redirected is None:
                        redirected = session = _public_session()
                    continue
                return await _async_read_image(response, url)
        raise PictureRedirectError("redirected too many times")
    finally:
        if redirected is not None:
            await redirected.close()


async def _async_read_image(
    response: aiohttp.ClientResponse, url: str
) -> tuple[str, bytes] | None:
    """Read a picture response; ``url`` (the one asked for) names it in logs."""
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
    except PictureRedirectError as err:
        raise ValueError(
            f"Couldn't download the picture from {url_host(url)}: its server {err}"
        ) from None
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
