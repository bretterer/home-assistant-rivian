"""Tests for finding the vehicle to pair a phone key with."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from custom_components.rivian import button
from custom_components.rivian.button import is_phone_key_advertisement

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
    """Gen 1 vehicles match by name, Gen 2 vehicles by their service UUID."""
    # the client is stubbed in tests, so give it the name Gen 1 vehicles advertise
    monkeypatch.setattr(
        button.rivian_ble, "DEVICE_LOCAL_NAME", "Rivian Phone Key", raising=False
    )
    assert is_phone_key_advertisement(advertisement, SERVICE_UUID) is expected
