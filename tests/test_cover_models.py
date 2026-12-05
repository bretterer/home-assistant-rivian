"""Tests for which covers each vehicle model gets."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from custom_components.rivian import cover


def setup(model: str, *, paired: bool = True) -> tuple[set[str], set[str]]:
    """Set up covers for one vehicle; return the added keys and the stale IDs."""
    vehicle = {
        "id": "V",
        "vin": "VIN1",
        "name": "Vehicle",
        "model": model,
        "phone_identity_id": "P" if paired else None,
        "supported_features": [],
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


@pytest.mark.parametrize("model", ["R1T", "R1S"])
def test_r1_has_windows(model: str) -> None:
    """R1s get the frunk and windows covers."""
    assert setup(model) == ({"frunk", "windows"}, set())


def test_r2_has_no_windows_cover() -> None:
    """The R2 has no windows cover, and one earlier versions created is removed.

    It can't open or close its windows remotely, even from the Rivian app.
    """
    assert setup("R2") == ({"frunk"}, {"VIN1-windows"})


def test_unpaired_r1_keeps_its_windows_cover() -> None:
    """An unpaired R1 gets no covers, but its windows cover isn't removed."""
    assert setup("R1T", paired=False) == (set(), set())
