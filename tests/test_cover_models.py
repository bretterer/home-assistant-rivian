"""Tests for which covers a vehicle gets from its supported features."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

from custom_components.rivian import cover


def setup(
    features: list[str], *, model: str = "R1T", paired: bool = True
) -> tuple[set[str], set[str]]:
    """Set up covers for one vehicle; return the added keys and the stale IDs."""
    vehicle = {
        "id": "V",
        "vin": "VIN1",
        "name": "Vehicle",
        "model": model,
        "phone_identity_id": "P" if paired else None,
        "supported_features": features,
    }
    entry = MagicMock(entry_id="E")
    entry.runtime_data = SimpleNamespace(
        vehicles={"V": vehicle}, vehicle_coordinators={"V": MagicMock()}
    )
    added: list[Any] = []
    remove_stale = MagicMock()
    with patch.object(cover, "async_remove_stale_entities", remove_stale):
        asyncio.run(cover.async_setup_entry(MagicMock(), entry, added.extend))
    _, _, possible, created = remove_stale.call_args.args
    return (
        {entity.entity_description.key for entity in added},
        set(possible) - set(created),
    )


def test_windows_cmd_adds_windows() -> None:
    """A vehicle that reports WINDOWS_CMD gets the windows cover."""
    assert setup(["PVS_BD_CMD", "WINDOWS_CMD"]) == ({"frunk", "windows"}, set())


def test_no_windows_cmd_removes_windows() -> None:
    """Without WINDOWS_CMD, like the R2, an earlier windows cover is removed.

    The Rivian app then shows the windows' state only, with no control.
    """
    assert setup(["PVS_BD_CMD", "LIFTGATE_CMD"], model="R2") == (
        {"frunk", "liftgate"},
        {"VIN1-windows"},
    )


def test_unpaired_vehicle_keeps_its_windows_cover() -> None:
    """An unpaired vehicle gets no covers, but its windows cover isn't removed."""
    assert setup(["WINDOWS_CMD"], paired=False) == (set(), set())


def test_no_features_keeps_windows_cover() -> None:
    """Without a feature list, the windows cover isn't created or removed."""
    assert setup([]) == ({"frunk"}, set())
