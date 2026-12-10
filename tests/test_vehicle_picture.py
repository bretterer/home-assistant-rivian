"""Tests for the vehicle's saved picture."""

from __future__ import annotations

import time
from types import SimpleNamespace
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
        pytest.raises(ValueError),
    ):
        await async_picture_from_url(MagicMock(), "https://example.com/page.html")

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

    assert image_platform.async_apply_vehicle_picture(hass, entry, VIN, picture)
    existing.async_set_picture.assert_called_once_with(picture)

    with patch.object(
        image_platform, "RivianVehiclePictureEntity", lambda _h, vin, pic: (vin, pic)
    ):
        assert image_platform.async_apply_vehicle_picture(
            hass, entry, "OTHERVIN", picture
        )
    assert added == [("OTHERVIN", picture)]

    # The image platform isn't set up for an entry (e.g. vehicle images are off)
    bare = SimpleNamespace(runtime_data=SimpleNamespace(picture_platform={}))
    assert not image_platform.async_apply_vehicle_picture(hass, bare, VIN, picture)
