"""Tests for the vehicle state saved across restarts, and shown as assumed."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components import rivian
from custom_components.rivian import (
    button,
    const,
    coordinator,
    cover,
    diagnostics,
    lock,
    update,
)
from custom_components.rivian.binary_sensor import RivianBinarySensorEntity
from custom_components.rivian.saved_state import SavedVehicleState

BINARY_SENSORS = {d.key: d for ds in const.BINARY_SENSORS.values() for d in ds}
CLOSURES_RVM = "body.closures.states"
STAMP = datetime(2026, 12, 9, tzinfo=UTC)


def make_coordinator(saved: SavedVehicleState | None) -> coordinator.VehicleCoordinator:
    """A vehicle coordinator whose data updates are kept."""
    coor = coordinator.VehicleCoordinator(
        hass=MagicMock(),
        config_entry=MagicMock(),
        client=MagicMock(),
        vehicle_id="V",
        model="R1T",
        saved_state=saved,
    )
    coor.data = {}

    def set_data(data: dict[str, Any]) -> None:
        coor.data = data

    coor.async_set_updated_data = set_data
    coor.async_update_listeners = MagicMock()
    coor.charging_coordinator = MagicMock()
    return coor


def parallax(
    coor: coordinator.VehicleCoordinator,
    decoded: dict[str, Any],
    rvm: str = CLOSURES_RVM,
) -> None:
    """Deliver a Parallax message that decodes to `decoded`."""
    message = {
        "payload": {
            "data": {"parallaxMessages": {"rvm": rvm, "payload": "", "timestamp": 0}}
        }
    }
    decoded = {"timestamp": STAMP} | decoded
    with patch.object(coordinator, "decode_parallax_message", return_value=decoded):
        coor._process_parallax_data(message)


@pytest.fixture
def saved() -> SavedVehicleState:
    """Saved state from before a restart, with a door open and the frunk closed."""
    state = SavedVehicleState(MagicMock(), "E")
    state._store._data = {
        "V": {
            "doorFrontLeftClosed": {"value": "open", "timeStamp": "2026-12-08"},
            "closureFrunkClosed": {"value": "closed"},
            "chargePortState": {"value": "closed"},
            # not a restored field, so it's left alone
            "gearStatus": {"value": "park"},
        },
        "other": "not a vehicle's fields",
    }
    asyncio.run(state.async_load())
    return state


def test_new_values_are_saved() -> None:
    """Restored fields are saved as they're reported; others aren't."""
    state = SavedVehicleState(MagicMock(), "E")
    coor = make_coordinator(state)
    parallax(coor, {"doorFrontLeftClosed": "closed", "gearStatus": "drive"})

    assert state.get("V") == {
        "doorFrontLeftClosed": {"value": "closed", "timeStamp": STAMP.isoformat()}
    }
    assert state._store._data == {"V": state.get("V")}


def test_fields_left_out_are_restored_as_assumed(saved: SavedVehicleState) -> None:
    """After subscribing, saved values fill in what the snapshot left out."""
    coor = make_coordinator(saved)
    # the snapshot's closures message only has the charge port
    parallax(coor, {"chargePortState": "open"})
    coor._restore_saved_fields()

    assert coor.get("doorFrontLeftClosed") == "open"
    assert coor.get("closureFrunkClosed") == "closed"
    # reported, so not replaced by the saved value
    assert coor.get("chargePortState") == "open"
    assert coor.get("gearStatus") is None
    assert coor.assumed_fields == {"doorFrontLeftClosed", "closureFrunkClosed"}
    assert coor.is_assumed("doorFrontLeftClosed", "chargePortState")
    assert not coor.is_assumed("chargePortState")


def test_restored_only_once(saved: SavedVehicleState) -> None:
    """A later resubscribe doesn't bring back saved values."""
    coor = make_coordinator(saved)
    coor._restore_saved_fields()
    coor.data = {}
    coor.assumed_fields.clear()
    coor._restore_saved_fields()

    assert coor.get("doorFrontLeftClosed") is None
    assert not coor.assumed_fields


def test_reporting_ends_the_assumption(saved: SavedVehicleState) -> None:
    """A reported value is no longer assumed, even if it's the same."""
    coor = make_coordinator(saved)
    coor._restore_saved_fields()

    parallax(coor, {"closureFrunkClosed": "closed"})
    assert coor.assumed_fields == {"doorFrontLeftClosed", "chargePortState"}
    # unchanged, so only the listeners hear of it
    coor.async_update_listeners.assert_called_once()

    parallax(coor, {"doorFrontLeftClosed": "closed"})
    assert coor.assumed_fields == {"chargePortState"}
    assert coor.get("doorFrontLeftClosed") == "closed"
    assert saved.get("V")["doorFrontLeftClosed"]["value"] == "closed"


def test_without_saved_state() -> None:
    """Nothing's restored or saved without a store, as in other tests."""
    coor = make_coordinator(None)
    coor._restore_saved_fields()
    parallax(coor, {"doorFrontLeftClosed": "closed"})
    assert coor.get("doorFrontLeftClosed") == "closed"
    assert not coor.assumed_fields


def test_unreadable_store_starts_empty() -> None:
    """A store that can't be read leaves nothing to restore."""
    state = SavedVehicleState(MagicMock(), "E")
    state._store.async_load.side_effect = coordinator.HomeAssistantError("bad")
    asyncio.run(state.async_load())
    assert state.get("V") == {}


def test_entities_show_assumed_state(saved: SavedVehicleState) -> None:
    """Sensors, the aggregate, covers and the lock follow it."""
    coor = make_coordinator(saved)
    coor._restore_saved_fields()
    vehicle = {"id": "V", "vin": "VIN", "name": "Truck", "model": "R1T"}

    def binary(key: str) -> RivianBinarySensorEntity:
        return RivianBinarySensorEntity(coor, MagicMock(), BINARY_SENSORS[key], vehicle)

    assert binary("door_front_left_closed").assumed_state
    assert binary("door_state").assumed_state
    assert not binary("door_front_left_locked").assumed_state

    frunk, *_ = (d for ds in cover.COVERS.values() for d in ds if d.key == "frunk")
    assert cover.RivianCoverEntity(coor, MagicMock(), frunk, vehicle).assumed_state
    closures = lock.RivianLockEntity(coor, MagicMock(), lock.LOCKS[0], vehicle)
    assert not closures.assumed_state

    parallax(coor, {"doorFrontLeftClosed": "open", "closureFrunkClosed": "closed"})
    assert not binary("door_front_left_closed").assumed_state


def test_restored_status_doesnt_offer_install() -> None:
    """A saved ready-to-install status is shown, but can't start an install."""
    state = SavedVehicleState(MagicMock(), "E")
    state._vehicles = {"V": {"otaStatus": {"value": "ready_to_install"}}}
    coor = make_coordinator(state)
    coor.data = {"gearStatus": {"value": "park"}, "otaCurrentVersion": {"value": "1"}}
    coor._restore_saved_fields()
    coor.send_vehicle_command = AsyncMock()
    vehicle = {"id": "V", "vin": "VIN", "name": "Truck", "model": "R1T"}
    with patch.object(update, "has_vehicle_control", return_value=True):
        software = update.RivianUpdateEntity(
            coor, MagicMock(), update.UPDATE_DESCRIPTION, vehicle
        )

    assert software.assumed_state
    assert not software.supported_features & update.Feature.INSTALL
    with pytest.raises(update.RivianBadRequestError, match="not reported yet"):
        asyncio.run(software.async_install(None, False))
    coor.send_vehicle_command.assert_not_awaited()

    # reported by the vehicle, it can
    parallax(coor, {"otaStatus": "ready_to_install"}, rvm="ota.deployment.state")
    assert not software.assumed_state
    assert software.supported_features & update.Feature.INSTALL
    asyncio.run(software.async_install(None, False))
    coor.send_vehicle_command.assert_awaited_once()


def test_restored_values_dont_limit_controls() -> None:
    """A saved open tailgate or plugged-in charge port doesn't hide controls."""
    state = SavedVehicleState(MagicMock(), "E")
    state._vehicles = {
        "V": {
            "closureTailgateClosed": {"value": "open"},
            "closureChargePortDoorNextAction": {"value": "close_not_available"},
        }
    }
    coor = make_coordinator(state)
    coor._restore_saved_fields()
    drop_tailgate, *_ = (
        d for ds in button.BUTTONS.values() for d in ds if d.key == "drop_tailgate"
    )
    charge_port, *_ = (
        d for ds in cover.COVERS.values() for d in ds if d.key == "charge_port"
    )

    # shown, as for the binary sensors and the cover's state
    assert coor.get("closureTailgateClosed") == "open"
    assert drop_tailgate.available(coor)
    assert charge_port.can_close(coor)

    parallax(
        coor,
        {
            "closureTailgateClosed": "open",
            "closureChargePortDoorNextAction": "close_not_available",
        },
    )
    assert not drop_tailgate.available(coor)
    assert not charge_port.can_close(coor)


def test_departed_vehicles_are_forgotten(saved: SavedVehicleState) -> None:
    """Only the account's current vehicles keep their saved state."""
    saved.async_keep_only(["other-vehicle"])
    assert saved.get("V") == {}
    assert saved._store._data == {}


def test_removing_a_departed_vehicle_forgets_it(saved: SavedVehicleState) -> None:
    """Its saved state goes with its device; a current vehicle's is kept."""
    entry = SimpleNamespace(
        runtime_data=SimpleNamespace(
            user_coordinator=SimpleNamespace(get_vehicles=lambda: {"W": {}}),
            wallbox_coordinator=SimpleNamespace(data=[]),
            saved_state=saved,
        )
    )

    def remove(vehicle_id: str) -> bool:
        device = SimpleNamespace(identifiers={(const.DOMAIN, vehicle_id)})
        return asyncio.run(
            rivian.async_remove_config_entry_device(MagicMock(), entry, device)
        )

    saved.async_update("W", {"doorFrontLeftClosed": {"value": "closed"}})
    assert not remove("W")
    assert saved.get("W")
    assert remove("V")
    assert saved.get("V") == {}


def test_diagnostics_show_assumed_fields(saved: SavedVehicleState) -> None:
    """The download says which values were saved before the restart."""
    coor = make_coordinator(saved)
    coor._restore_saved_fields()
    coor.charging_coordinator = SimpleNamespace(data={})
    coor.drivers_coordinator = SimpleNamespace(data={})
    entry = SimpleNamespace(
        runtime_data=SimpleNamespace(
            user_coordinator=SimpleNamespace(data={}),
            vehicle_coordinators={"V": coor},
            wallbox_coordinator=SimpleNamespace(data=[]),
        )
    )

    data = asyncio.run(diagnostics.async_get_config_entry_diagnostics(None, entry))

    assert data["assumed_fields"] == [
        ["chargePortState", "closureFrunkClosed", "doorFrontLeftClosed"]
    ]
