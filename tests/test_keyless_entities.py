"""Tests for removing the keyless precondition controls once a phone is paired."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from custom_components.rivian import button

VEHICLES = {
    "paired": {
        "id": "paired",
        "vin": "PAIRED",
        "phone_identity_id": "phone",
        "name": "R1T",
        "model": "R1T",
    },
    "keyless": {"id": "keyless", "vin": "KEYLESS", "name": "R1S", "model": "R1S"},
    "r2": {"id": "r2", "vin": "R2VIN", "name": "R2", "model": "R2"},
}


def _hass() -> tuple[SimpleNamespace, SimpleNamespace]:
    coordinators = {
        vehicle_id: MagicMock(
            has_paired_phone=lambda identity, paired=vehicle_id == "paired": paired,
            supports_departure_schedules=vehicle_id != "r2",
            drivers_coordinator=MagicMock(
                get_device_details=lambda identity: {"isPaired": True}
            ),
        )
        for vehicle_id in VEHICLES
    }
    entry = SimpleNamespace(
        entry_id="entry",
        runtime_data=SimpleNamespace(
            vehicles=VEHICLES, vehicle_coordinators=coordinators
        ),
    )
    return SimpleNamespace(), entry


def _stale(module: Any, monkeypatch: pytest.MonkeyPatch) -> list[tuple[set, set]]:
    calls: list[tuple[set, set]] = []
    monkeypatch.setattr(
        module,
        "async_remove_stale_entities",
        lambda hass, platform, possible, created: calls.append(
            (set(possible), set(created))
        ),
    )
    return calls


async def test_keyless_button_removed_after_pairing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A paired vehicle's precondition button is removed; an unpaired one's kept."""
    calls = _stale(button, monkeypatch)
    hass, entry = _hass()

    await button.async_setup_entry(hass, entry, MagicMock())

    (possible, created) = calls[-1]
    assert "PAIRED-precondition_cabin" in possible - created
    assert "KEYLESS-precondition_cabin" in created


async def test_keyless_button_not_created_without_departure_schedules(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An R2 has no departure schedules, so a registered button is removed."""
    calls = _stale(button, monkeypatch)
    hass, entry = _hass()

    await button.async_setup_entry(hass, entry, MagicMock())

    (possible, created) = calls[-1]
    assert "R2VIN-precondition_cabin" in possible - created


async def test_pair_button_removed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pairing moved to the options flow, so each vehicle's Pair button is removed."""
    calls = _stale(button, monkeypatch)
    hass, entry = _hass()

    await button.async_setup_entry(hass, entry, MagicMock())

    assert any(
        {"PAIRED-pair", "KEYLESS-pair", "R2VIN-pair"} <= possible - created
        for possible, created in calls
    )
