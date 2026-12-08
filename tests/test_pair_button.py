"""Tests for finding the vehicle to pair a phone key with."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Self

import pytest

from custom_components.rivian import button
from custom_components.rivian.button import (
    async_forget_proxy_bond,
    async_wait_for_vehicle,
    is_local_bluez_device,
    is_phone_key_advertisement,
)

SERVICE_UUID = "01234567-89ab-cdef-0123-456789abcdef"


def _advertisement(name: str | None, service_uuids: list[str]) -> SimpleNamespace:
    return SimpleNamespace(
        advertisement=SimpleNamespace(local_name=name), service_uuids=service_uuids
    )


@pytest.mark.parametrize(
    ("advertisement", "expected"),
    [
        (_advertisement("Rivian Phone Key", []), True),
        (_advertisement(None, [SERVICE_UUID]), True),
        (_advertisement(None, ["00000000-89ab-cdef-0123-456789abcdef"]), False),
        (_advertisement("Rivian Phone", []), False),
        (_advertisement(None, []), False),
    ],
    ids=["gen1-name", "gen2-service", "other-vehicle", "other-name", "nothing"],
)
def test_is_phone_key_advertisement(
    monkeypatch: pytest.MonkeyPatch, advertisement: SimpleNamespace, expected: bool
) -> None:
    """Gen 1 R1s match by name, Gen 2 R1s and R2s by their service UUID."""
    # the client is stubbed in tests, so give it the name Gen 1 R1s advertise
    monkeypatch.setattr(
        button.rivian_ble, "DEVICE_LOCAL_NAME", "Rivian Phone Key", raising=False
    )
    assert is_phone_key_advertisement(advertisement, SERVICE_UUID) is expected


@pytest.mark.parametrize(
    ("details", "expected"),
    [
        (
            {
                "source": "00:11:22:33:44:55",
                "path": "/org/bluez/hci0/dev_AA_BB_CC_DD_EE_FF",
                "props": {"Adapter": "/org/bluez/hci0"},
            },
            True,
        ),
        ({"source": "66:77:88:99:AA:BB", "address_type": 1}, False),
        (None, False),
    ],
    ids=["local-adapter", "proxy", "no-details"],
)
def test_is_local_bluez_device(details: object, expected: bool) -> None:
    """Only a device found by a local BlueZ adapter gets BlueZ set to pairable."""
    assert is_local_bluez_device(SimpleNamespace(details=details)) is expected


class _FakeBluetooth:
    """Stands in for Home Assistant's Bluetooth API in the vehicle search."""

    def __init__(self, now: float, history: list[SimpleNamespace]) -> None:
        self.now = now
        self.history = history
        self.callback = None
        self.unregistered = False

    def MONOTONIC_TIME(self) -> float:
        return self.now

    def async_register_callback(self, hass, callback, match_dict, mode):
        self.callback = callback
        # like Home Assistant, replay the stored advertisements at once
        for service_info in self.history:
            callback(service_info, None)

        def _unregister() -> None:
            self.unregistered = True

        return _unregister

    async def async_request_active_scan(self, hass, duration) -> None:
        await asyncio.sleep(duration)

    def async_discovered_service_info(self, hass, connectable=True):
        return list(self.history)


def _service_info(address: str, time: float) -> SimpleNamespace:
    return SimpleNamespace(address=address, time=time)


@pytest.fixture(autouse=True)
def _scanning_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    """Give the stubbed Bluetooth component its scanning modes."""
    monkeypatch.setattr(
        button, "BluetoothScanningMode", SimpleNamespace(ACTIVE="active")
    )


def _hass() -> SimpleNamespace:
    loop = asyncio.get_running_loop()
    return SimpleNamespace(loop=loop, async_create_task=loop.create_task)


async def test_wait_for_vehicle_skips_old_advertisement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A replayed advertisement from minutes ago isn't taken; a new one is."""
    fake = _FakeBluetooth(1000.0, [_service_info("old", 1000.0 - 245)])
    monkeypatch.setattr(button, "bluetooth", fake)
    hass = _hass()

    async def _advertise_later() -> None:
        await asyncio.sleep(0.01)
        fake.callback(_service_info("new", 1000.0), None)

    hass.loop.create_task(_advertise_later())
    found = await async_wait_for_vehicle(hass, lambda _info: True, timeout=1)
    assert found.address == "new"
    assert fake.unregistered


async def test_wait_for_vehicle_finds_repeat_in_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A vehicle whose advertisement only refreshed the history is still found."""
    fake = _FakeBluetooth(1000.0, [_service_info("car", 1000.0 - 245)])
    monkeypatch.setattr(button, "bluetooth", fake)
    monkeypatch.setattr(button, "PAIRING_SEARCH_POLL_INTERVAL", 0.01)
    hass = _hass()

    async def _refresh_history() -> None:
        await asyncio.sleep(0.02)
        # an identical repeat: the history is updated, but no callback is made
        fake.history = [_service_info("car", 1000.0)]

    hass.loop.create_task(_refresh_history())
    found = await async_wait_for_vehicle(hass, lambda _info: True, timeout=1)
    assert found.address == "car"


async def test_wait_for_vehicle_times_out(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without a recent advertisement the search gives up."""
    fake = _FakeBluetooth(1000.0, [_service_info("old", 1000.0 - 245)])
    monkeypatch.setattr(button, "bluetooth", fake)
    monkeypatch.setattr(button, "PAIRING_SEARCH_POLL_INTERVAL", 0.01)
    with pytest.raises(TimeoutError):
        await async_wait_for_vehicle(_hass(), lambda _info: True, timeout=0.05)
    assert fake.unregistered


class _FakeBleakClient:
    """Bleak client whose unpair does what the test asks."""

    connected = 0
    disconnected = 0

    def __init__(self, unpair: object, *, connect_error: Exception | None = None):
        self._unpair = unpair
        self._connect_error = connect_error
        self.unpaired = False

    def __call__(self, device: object, timeout: float) -> _FakeBleakClient:
        return self

    async def __aenter__(self) -> Self:
        if self._connect_error:
            raise self._connect_error
        self.connected += 1
        return self

    async def __aexit__(self, *exc: object) -> None:
        self.disconnected += 1

    async def unpair(self) -> None:
        if isinstance(self._unpair, Exception):
            raise self._unpair
        if self._unpair == "hang":
            await asyncio.Event().wait()
        self.unpaired = True


@pytest.mark.parametrize(
    ("unpair", "unpaired"),
    [(None, True), (RuntimeError("no bond"), False), ("hang", False)],
    ids=["removed", "no-bond", "no-reply"],
)
async def test_forget_proxy_bond(
    monkeypatch: pytest.MonkeyPatch, unpair: object, unpaired: bool
) -> None:
    """The bond is removed while connected; failures and silence are ignored."""
    client = _FakeBleakClient(unpair)
    monkeypatch.setattr(button, "BleakClient", client)
    monkeypatch.setattr(button, "PROXY_UNPAIR_TIMEOUT", 0.01)
    monkeypatch.setattr(button.rivian_ble, "CONNECT_TIMEOUT", 10, raising=False)
    await async_forget_proxy_bond(SimpleNamespace())
    assert client.unpaired is unpaired
    assert client.connected == client.disconnected == 1


async def test_forget_proxy_bond_no_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Not reaching the vehicle is left to pairing to report."""
    client = _FakeBleakClient(None, connect_error=TimeoutError())
    monkeypatch.setattr(button, "BleakClient", client)
    monkeypatch.setattr(button.rivian_ble, "CONNECT_TIMEOUT", 10, raising=False)
    await async_forget_proxy_bond(SimpleNamespace())
    assert not client.unpaired
