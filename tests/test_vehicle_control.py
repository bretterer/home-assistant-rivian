"""Tests for creating vehicle controls only once Home Assistant's key is paired."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from custom_components.rivian import helpers, lock
from custom_components.rivian.const import CONF_VEHICLE_CONTROL, DOMAIN
from custom_components.rivian.helpers import (
    KEY_UNPAIRED,
    has_vehicle_control,
    vehicle_control_ids,
)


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


def test_user_vehicle_without_nickname_named_by_model() -> None:
    """A vehicle without a nickname is named by its model, as its device is."""
    from custom_components.rivian.coordinator import UserCoordinator

    user = object.__new__(UserCoordinator)
    user.data = {
        "vehicles": [
            {"id": "named", "name": "Truck", "vehicle": {"model": "R1T"}},
            {"id": "unnamed", "name": None, "vehicle": {"model": "R2"}},
            {"id": "empty", "name": "", "vehicle": {"model": "R1S"}},
            {"id": "missing", "vehicle": {"model": "R1T"}},
        ]
    }
    vehicles = user.get_vehicles()
    assert vehicles["named"]["name"] == "Truck"
    assert vehicles["unnamed"]["name"] == "R2"
    assert vehicles["empty"]["name"] == "R1S"
    assert vehicles["missing"]["name"] == "R1T"


def test_control_unavailable_once_key_unenrolled() -> None:
    """Once Home Assistant's key is no longer enrolled, controls are unavailable.

    As when the key is removed in the Rivian app.
    """
    from custom_components.rivian.entity import RivianVehicleControlEntity

    entity = object.__new__(RivianVehicleControlEntity)
    user = MagicMock()
    user.get_enrolled_phone_data.return_value = None
    entity.coordinator = MagicMock(vehicle_id="vehicle")
    entity.coordinator.config_entry.runtime_data.user_coordinator = user
    entity._config_entry = SimpleNamespace(options={"public_key": "key"})
    entity._available = True
    entity.async_write_ha_state = MagicMock()

    entity._handle_driver_update()

    assert entity._available is False
    entity.coordinator.has_paired_phone.assert_not_called()
    # shown at once, not on the next vehicle update
    entity.async_write_ha_state.assert_called_once()


def test_key_availability_written_only_when_it_changes() -> None:
    """A key enabled again in the Rivian app is shown; an unchanged one isn't rewritten."""
    from custom_components.rivian.entity import RivianVehicleControlEntity

    entity = object.__new__(RivianVehicleControlEntity)
    user = MagicMock()
    user.get_enrolled_phone_data.return_value = ("phone", {"vehicle": "identity"})
    entity.coordinator = MagicMock(vehicle_id="vehicle")
    entity.coordinator.config_entry.runtime_data.user_coordinator = user
    entity.coordinator.has_paired_phone.return_value = True
    entity._config_entry = SimpleNamespace(options={"public_key": "key"})
    entity._available = False
    entity.async_write_ha_state = MagicMock()

    entity._handle_driver_update()
    entity._handle_driver_update()

    assert entity._available is True
    entity.async_write_ha_state.assert_called_once()


def test_vehicle_control_ids() -> None:
    """Vehicle control is per vehicle, matched by each vehicle's device."""
    registry = MagicMock()
    devices = {
        "truck-device": MagicMock(identifiers={(DOMAIN, "truck"), (DOMAIN, "VIN1")}),
        "other-device": MagicMock(identifiers={("other", "suv")}),
    }
    registry.async_get.side_effect = devices.get
    entry = SimpleNamespace(
        options={CONF_VEHICLE_CONTROL: ["truck-device", "other-device", "gone"]}
    )
    with patch.object(helpers.dr, "async_get", return_value=registry):
        controlled = vehicle_control_ids(MagicMock(), entry)
    assert "truck" in controlled
    assert "suv" not in controlled
    with patch.object(helpers.dr, "async_get", return_value=registry):
        assert vehicle_control_ids(MagicMock(), SimpleNamespace(options={})) == set()
