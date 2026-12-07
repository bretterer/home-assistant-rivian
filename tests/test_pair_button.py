"""Tests for finding the vehicle to pair a phone key with."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from custom_components.rivian import button
from custom_components.rivian.button import (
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
