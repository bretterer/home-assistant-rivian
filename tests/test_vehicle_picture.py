"""Tests for the vehicle's saved picture."""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.rivian import image as image_platform
from custom_components.rivian.analytics_db import VehiclePicture
from custom_components.rivian.vehicle_picture import async_picture_from_url

VIN = "7PDSGABA8NN000000"


class _Store:
    def __init__(self, saved: VehiclePicture | None) -> None:
        self.saved = saved
        self.writes: list[VehiclePicture] = []

    async def async_get_vehicle_picture(self) -> VehiclePicture | None:
        return self.saved

    async def async_save_vehicle_picture(self, picture: VehiclePicture) -> None:
        self.writes.append(picture)
        self.saved = picture


def _ok(ts: float) -> VehiclePicture:
    return VehiclePicture("ok", "image/webp", b"img", "https://x", ["manual"], ts)


async def _picture_entities(store: _Store) -> list:
    with patch.object(
        image_platform,
        "RivianVehiclePictureEntity",
        lambda _h, vin, pic: (vin, pic),
    ):
        return await image_platform._async_picture_entities(
            MagicMock(), {"veh-1": {"vin": VIN}}, {"veh-1": store}
        )


@pytest.mark.asyncio
async def test_saved_picture_is_served() -> None:
    store = _Store(_ok(time.time() - 400 * 86400))  # old is fine: it never expires
    entities = await _picture_entities(store)
    assert [(vin, pic.image) for vin, pic in entities] == [(VIN, b"img")]
    assert store.writes == []


@pytest.mark.asyncio
async def test_no_saved_picture_means_no_entity() -> None:
    """Nothing is looked up: the card shows Rivian's own images instead."""
    for saved in (None, VehiclePicture("failed", None, None, None, [], 0.0)):
        store = _Store(saved)
        assert await _picture_entities(store) == []
        assert store.writes == []


@pytest.mark.asyncio
async def test_manual_picture_rejects_something_that_is_not_an_image() -> None:
    with (
        patch(
            "custom_components.rivian.vehicle_picture.download_image",
            AsyncMock(return_value=None),
        ),
        pytest.raises(ValueError) as err,
    ):
        await async_picture_from_url(MagicMock(), "https://example.com/page.html")
    assert "page.html" not in str(err.value)

    with patch(
        "custom_components.rivian.vehicle_picture.download_image",
        AsyncMock(return_value=("image/png", b"png")),
    ):
        picture = await async_picture_from_url(
            MagicMock(), "https://example.com/car.png"
        )
    assert (picture.status, picture.image, picture.options) == (
        "ok",
        b"png",
        ["manual"],
    )


def test_a_set_picture_updates_the_entity_or_adds_one() -> None:
    """rivian.set_vehicle_picture applies live, without a reload."""
    existing = MagicMock()
    added: list = []
    hass = MagicMock()
    entry = SimpleNamespace(
        runtime_data=SimpleNamespace(
            picture_platform={"add": added.extend, "entities": {VIN: existing}}
        )
    )
    picture = _ok(time.time())

    assert image_platform.async_apply_vehicle_picture(hass, [entry], VIN, picture)
    existing.async_set_picture.assert_called_once_with(picture)

    with patch.object(
        image_platform, "RivianVehiclePictureEntity", lambda _h, vin, pic: (vin, pic)
    ):
        assert image_platform.async_apply_vehicle_picture(
            hass, [entry], "OTHERVIN", picture
        )
    assert added == [("OTHERVIN", picture)]

    # The image platform isn't set up for an entry (e.g. vehicle images are off)
    bare = SimpleNamespace(runtime_data=SimpleNamespace(picture_platform={}))
    assert not image_platform.async_apply_vehicle_picture(hass, [bare], VIN, picture)


def test_a_set_picture_reaches_the_registered_entity_of_a_shared_vehicle() -> None:
    """Two accounts share a VIN: each entity is updated, not just the first one.

    Home Assistant rejects the second entity with the same unique ID, so the
    first entry's cached entity may be the one that was never registered.
    """
    rejected, registered = MagicMock(), MagicMock()
    added: list = []
    entries = [
        SimpleNamespace(
            runtime_data=SimpleNamespace(
                picture_platform={"add": added.extend, "entities": {VIN: entity}}
            )
        )
        for entity in (rejected, registered)
    ]
    picture = _ok(time.time())
    assert image_platform.async_apply_vehicle_picture(
        MagicMock(), entries, VIN, picture
    )
    rejected.async_set_picture.assert_called_once_with(picture)
    registered.async_set_picture.assert_called_once_with(picture)
    assert added == []


@pytest.mark.asyncio
async def test_set_picture_fails_when_the_database_cant_save_it() -> None:
    """A read-only database rejects the action instead of showing a lost picture."""
    from custom_components import rivian
    from homeassistant.exceptions import HomeAssistantError

    store = SimpleNamespace(
        vin=VIN, async_save_vehicle_picture=AsyncMock(return_value=False)
    )
    entry = SimpleNamespace(runtime_data=SimpleNamespace(drive_stores={VIN: store}))
    hass = SimpleNamespace(
        data={},
        config_entries=SimpleNamespace(async_loaded_entries=lambda domain: [entry]),
    )
    call = SimpleNamespace(data={"url": "https://example.com/car.png"})
    with (
        patch.object(
            rivian, "async_picture_from_url", AsyncMock(return_value=_ok(1.0))
        ),
        patch.object(rivian, "async_apply_vehicle_picture") as apply,
        pytest.raises(HomeAssistantError, match="read-only"),
    ):
        await rivian._async_handle_set_vehicle_picture(hass, call)
    apply.assert_not_called()


def _shared_vin_hass(save: AsyncMock) -> tuple[SimpleNamespace, list[Any]]:
    """Two account entries that both have the vehicle VIN."""
    entries = [
        SimpleNamespace(
            runtime_data=SimpleNamespace(
                drive_stores={
                    "veh": SimpleNamespace(vin=VIN, async_save_vehicle_picture=save)
                },
                picture_platform={},
            )
        )
        for _ in range(2)
    ]
    hass = SimpleNamespace(
        data={},
        config_entries=SimpleNamespace(async_loaded_entries=lambda domain: entries),
    )
    return hass, entries


@pytest.mark.asyncio
async def test_set_picture_for_a_vehicle_two_accounts_share() -> None:
    """The same VIN under two entries is one vehicle: saved once, shown once."""
    from custom_components import rivian

    save = AsyncMock(return_value=True)
    hass, entries = _shared_vin_hass(save)
    entity = MagicMock()
    entries[1].runtime_data.picture_platform = {"entities": {VIN: entity}}
    call = SimpleNamespace(data={"url": "https://example.com/car.png", "vin": VIN})
    picture = _ok(1.0)
    with patch.object(
        rivian, "async_picture_from_url", AsyncMock(return_value=picture)
    ):
        await rivian._async_handle_set_vehicle_picture(hass, call)
    save.assert_awaited_once()
    # Shown by the entity the other entry already has; none added
    entity.async_set_picture.assert_called_once_with(picture)


@pytest.mark.asyncio
async def test_set_picture_skips_an_entry_that_unloaded_during_the_download() -> None:
    """The entries showing the picture are looked up after the save."""
    from custom_components import rivian

    save = AsyncMock(return_value=True)
    hass, entries = _shared_vin_hass(save)
    loaded = list(entries)
    hass.config_entries.async_loaded_entries = lambda domain: list(loaded)
    entity = MagicMock()
    entries[1].runtime_data.picture_platform = {"entities": {VIN: entity}}
    picture = _ok(1.0)

    async def fetch(_hass: Any, _url: str) -> Any:
        # Entry 0 unloads meanwhile: Home Assistant drops its runtime_data
        loaded.remove(entries[0])
        del entries[0].runtime_data
        return picture

    with patch.object(rivian, "async_picture_from_url", side_effect=fetch):
        await rivian._async_handle_set_vehicle_picture(
            hass, SimpleNamespace(data={"url": "https://e.com/car.png", "vin": VIN})
        )
    save.assert_awaited_once()
    entity.async_set_picture.assert_called_once_with(picture)


@pytest.mark.asyncio
async def test_overlapping_picture_saves_show_the_last_one_saved() -> None:
    """The picture shown is the one the database kept, even when saves overlap."""
    from custom_components import rivian

    saved: list[float] = []
    shown: list[float] = []
    first_saving = asyncio.Event()
    release_first = asyncio.Event()

    async def save(picture: Any) -> bool:
        saved.append(picture.fetched_ts)
        if picture.fetched_ts == 1.0:
            first_saving.set()
            await release_first.wait()
        return True

    hass, _entries = _shared_vin_hass(AsyncMock(side_effect=save))
    pictures = {"https://e.com/1.png": _ok(1.0), "https://e.com/2.png": _ok(2.0)}

    async def fetch(_hass: Any, url: str) -> Any:
        return pictures[url]

    with (
        patch.object(rivian, "async_picture_from_url", side_effect=fetch),
        patch.object(
            rivian,
            "async_apply_vehicle_picture",
            side_effect=lambda hass, entries, vin, picture: (
                shown.append(picture.fetched_ts) or True
            ),
        ),
    ):
        first = asyncio.create_task(
            rivian._async_handle_set_vehicle_picture(
                hass, SimpleNamespace(data={"url": "https://e.com/1.png"})
            )
        )
        await first_saving.wait()
        second = asyncio.create_task(
            rivian._async_handle_set_vehicle_picture(
                hass, SimpleNamespace(data={"url": "https://e.com/2.png"})
            )
        )
        await asyncio.sleep(0)
        release_first.set()
        await asyncio.gather(first, second)
    assert saved == [1.0, 2.0]
    assert shown == [1.0, 2.0]


@pytest.mark.asyncio
async def test_a_picture_entity_not_in_home_assistant_writes_no_state() -> None:
    """A disabled picture entity (never added) keeps the new picture quietly."""
    entity = image_platform.RivianVehiclePictureEntity(MagicMock(), VIN, _ok(1.0))
    replacement = VehiclePicture(
        "ok", "image/png", b"new", "https://x", ["manual"], 2.0
    )
    with patch.object(entity, "async_write_ha_state", create=True) as write:
        entity.async_set_picture(replacement)
        write.assert_not_called()
        assert await entity.async_image() == b"new"
        assert entity._attr_content_type == "image/png"

        entity._added = True  # what async_added_to_hass sets
        entity.async_set_picture(_ok(3.0))
        write.assert_called_once_with()


@pytest.mark.asyncio
async def test_saved_pictures_are_added_even_if_rivian_images_fail() -> None:
    """A failing legacy image request doesn't hold back the saved pictures."""
    added: list = []
    entry = SimpleNamespace(
        options={"drive_analytics": True},
        runtime_data=SimpleNamespace(
            vehicles={"veh-1": {"vin": VIN}},
            api=MagicMock(),
            drive_stores={"veh-1": _Store(_ok(1.0))},
            picture_platform=None,
        ),
    )
    with (
        patch.object(
            image_platform,
            "_async_picture_entities",
            AsyncMock(return_value=[SimpleNamespace(vin=VIN, unique_id="u")]),
        ),
        patch.object(image_platform, "_remove_stale_pictures"),
        patch.object(
            image_platform,
            "_async_legacy_image_entities",
            AsyncMock(side_effect=RuntimeError("Rivian down")),
        ),
        pytest.raises(RuntimeError),
    ):
        await image_platform.async_setup_entry(MagicMock(), entry, added.extend)
    assert [e.vin for e in added] == [VIN]


@pytest.mark.asyncio
async def test_a_signed_picture_url_never_reaches_logs_or_errors(caplog) -> None:
    """Only the host is logged or shown: the URL's token stays private."""
    import aiohttp

    from custom_components.rivian import vehicle_picture

    url = "https://cdn.example.com/car.jpg?X-Amz-Signature=SECRET"

    class _Content:
        async def iter_chunked(self, _size: int):
            yield b"<html>" * 10

    response = MagicMock(status=200, content_type="image/jpeg", content=_Content())
    session = MagicMock()
    session.get.return_value.__aenter__ = AsyncMock(return_value=response)
    session.get.return_value.__aexit__ = AsyncMock(return_value=False)
    with (
        patch.object(vehicle_picture, "async_get_clientsession", return_value=session),
        pytest.raises(ValueError) as err,
    ):
        await async_picture_from_url(MagicMock(), url)
    assert "SECRET" not in str(err.value) and "cdn.example.com" in str(err.value)

    session.get.side_effect = aiohttp.InvalidURL(url)
    with (
        patch.object(vehicle_picture, "async_get_clientsession", return_value=session),
        pytest.raises(ValueError) as err,
    ):
        await async_picture_from_url(MagicMock(), url)
    assert "SECRET" not in str(err.value)
    assert err.value.__cause__ is None and err.value.__suppress_context__
    assert "SECRET" not in caplog.text
    assert "cdn.example.com" in caplog.text


def _redirecting_session(responses: list[Any]) -> MagicMock:
    """A client session answering each GET with the next of ``responses``."""
    session = MagicMock()
    calls: list[str] = []

    def _get(url: str, **kwargs: Any) -> Any:
        assert kwargs.get("allow_redirects") is False
        calls.append(url)
        ctx = MagicMock()
        ctx.__aenter__ = AsyncMock(return_value=responses[len(calls) - 1])
        ctx.__aexit__ = AsyncMock(return_value=False)
        return ctx

    session.get.side_effect = _get
    session.calls = calls
    return session


def _redirect(location: str) -> Any:
    return MagicMock(status=302, headers={"Location": location})


def _jpeg() -> Any:
    class _Content:
        async def iter_chunked(self, _size: int):
            yield b"\xff\xd8\xff" + b"0" * 10

    return MagicMock(status=200, content_type="image/jpeg", content=_Content())


def _sessions(first: Any, redirected: Any) -> Any:
    """Patch the shared session and the public-only one used after a redirect."""
    from contextlib import ExitStack

    from custom_components.rivian import vehicle_picture

    redirected.close = AsyncMock()
    stack = ExitStack()
    stack.enter_context(
        patch.object(vehicle_picture, "async_get_clientsession", return_value=first)
    )
    stack.enter_context(
        patch.object(vehicle_picture, "_public_session", return_value=redirected)
    )
    return stack


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "address", ["192.168.1.5", "127.0.0.1", "169.254.169.254", "fd00::1", "::1"]
)
async def test_a_name_resolving_to_a_local_address_is_refused(address: str) -> None:
    """The check runs on the lookup the connection itself uses."""
    from custom_components.rivian import vehicle_picture

    resolver = vehicle_picture._PublicResolver()
    found = [{"host": address, "port": 443}]
    with (
        patch.object(
            vehicle_picture.ThreadedResolver, "resolve", AsyncMock(return_value=found)
        ),
        pytest.raises(vehicle_picture.PictureRedirectError, match="local network"),
    ):
        await resolver.resolve("inside.example", 443)


@pytest.mark.asyncio
async def test_a_name_with_one_local_address_among_public_ones_is_refused() -> None:
    from custom_components.rivian import vehicle_picture

    resolver = vehicle_picture._PublicResolver()
    found = [{"host": "93.184.216.34", "port": 443}, {"host": "10.0.0.2", "port": 443}]
    with (
        patch.object(
            vehicle_picture.ThreadedResolver, "resolve", AsyncMock(return_value=found)
        ),
        pytest.raises(vehicle_picture.PictureRedirectError),
    ):
        await resolver.resolve("mixed.example", 443)
    public = [{"host": "93.184.216.34", "port": 443}]
    with patch.object(
        vehicle_picture.ThreadedResolver, "resolve", AsyncMock(return_value=public)
    ):
        assert await resolver.resolve("cdn.example.com", 443) == public


@pytest.mark.asyncio
async def test_the_public_session_resolves_through_the_public_resolver() -> None:
    from custom_components.rivian import vehicle_picture

    # The test harness stubs homeassistant.util.ssl
    ssl_stub = SimpleNamespace(client_context=lambda: True)
    with patch.object(vehicle_picture, "ssl_util", ssl_stub):
        session = vehicle_picture._public_session()
    try:
        assert isinstance(
            session.connector._resolver,
            vehicle_picture._PublicResolver,
        )
    finally:
        await session.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "target", ["https://192.168.1.5/x", "http://127.0.0.1:8123/x", "https://[::1]/x"]
)
async def test_a_redirect_to_a_local_ip_address_is_refused(target: str) -> None:
    """An IP address skips the resolver, so it's checked before the request."""
    first = _redirecting_session([_redirect(target)])
    redirected = _redirecting_session([_jpeg()])
    with _sessions(first, redirected), pytest.raises(ValueError, match="local network"):
        await async_picture_from_url(MagicMock(), "https://cdn.example.com/car.jpg")
    # Refused before any session for the redirect was made
    assert redirected.calls == []
    redirected.close.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_redirect_is_followed_only_through_the_public_session() -> None:
    first = _redirecting_session([_redirect("/images/car.jpg")])
    redirected = _redirecting_session([_redirect("https://img.example.net/c"), _jpeg()])
    with _sessions(first, redirected):
        picture = await async_picture_from_url(
            MagicMock(), "https://cdn.example.com/car"
        )
    assert picture.content_type == "image/jpeg"
    assert first.calls == ["https://cdn.example.com/car"]
    assert redirected.calls == [
        "https://cdn.example.com/images/car.jpg",
        "https://img.example.net/c",
    ]
    redirected.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_redirect_off_http_or_a_redirect_loop_is_refused() -> None:
    from custom_components.rivian import vehicle_picture

    first = _redirecting_session([_redirect("file:///etc/passwd")])
    with (
        _sessions(first, _redirecting_session([])),
        pytest.raises(ValueError, match="isn't http or https"),
    ):
        await async_picture_from_url(MagicMock(), "https://cdn.example.com/car")

    first = _redirecting_session([_redirect("https://cdn.example.com/0")])
    loop = _redirecting_session(
        [_redirect(f"https://cdn.example.com/{n}") for n in range(1, 10)]
    )
    with _sessions(first, loop), pytest.raises(ValueError, match="too many times"):
        await async_picture_from_url(MagicMock(), "https://cdn.example.com/car")
    assert len(first.calls) + len(loop.calls) == vehicle_picture.MAX_REDIRECTS + 1
    loop.close.assert_awaited_once()
