"""Tests for creating vehicle controls only once Home Assistant's key is paired."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

from custom_components.rivian import lock
from custom_components.rivian.helpers import KEY_UNPAIRED, has_vehicle_control


def test_has_vehicle_control() -> None:
    """Controls need an enrolled key that Rivian doesn't show as unpaired."""
    assert not has_vehicle_control({})
    assert not has_vehicle_control({"phone_identity_id": "id", KEY_UNPAIRED: True})
    assert has_vehicle_control({"phone_identity_id": "id", KEY_UNPAIRED: False})
    # without the key's pairing state, as when it didn't load, keep the controls
    assert has_vehicle_control({"phone_identity_id": "id"})


async def test_controls_wait_for_paired_key() -> None:
    """A vehicle whose key isn't paired yet gets no controls."""
    vehicles = {
        "paired": {
            "id": "paired",
            "vin": "PAIRED",
            "name": "R1T",
            "model": "R1T",
            "phone_identity_id": "id",
            KEY_UNPAIRED: False,
        },
        "unpaired": {
            "id": "unpaired",
            "vin": "UNPAIRED",
            "name": "R1S",
            "model": "R1S",
            "phone_identity_id": "id",
            KEY_UNPAIRED: True,
        },
    }
    entry = SimpleNamespace(
        entry_id="entry",
        runtime_data=SimpleNamespace(
            vehicles=vehicles,
            vehicle_coordinators={vehicle_id: MagicMock() for vehicle_id in vehicles},
        ),
    )
    add_entities = MagicMock()

    await lock.async_setup_entry(SimpleNamespace(), entry, add_entities)

    (entities,) = add_entities.call_args.args
    assert entities
    assert {entity.coordinator for entity in entities} == {
        entry.runtime_data.vehicle_coordinators["paired"]
    }
