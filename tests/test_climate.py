"""Tests for the cabin climate entity."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest

from custom_components.rivian import climate


def entity(values: dict[str, object]) -> climate.RivianClimateEntity:
    """A climate entity reading the given vehicle values."""
    climate_entity = object.__new__(climate.RivianClimateEntity)
    climate_entity._get_value = MagicMock(side_effect=values.get)  # type: ignore[method-assign]
    climate_entity.entity_id = "climate.cabin"
    climate_entity.hass = MagicMock()
    # background tasks run when the test awaits them
    climate_entity.tasks = []  # type: ignore[attr-defined]
    climate_entity.hass.async_create_background_task.side_effect = lambda coro, name: (
        climate_entity.tasks.append(coro)
    )
    return climate_entity


def test_native_unit_is_celsius() -> None:
    """The native unit is °C; Home Assistant converts it for display."""
    assert (
        climate.RivianClimateEntity._attr_native_temperature_unit
        == climate.UnitOfTemperature.CELSIUS
    )


def test_lo_hi_presets_read_celsius() -> None:
    """LO and HI are the vehicle's 0 °C and 63.5 °C set points."""
    for target, preset in ((0, "LO"), (63.5, "HI"), (21, None)):
        cabin = entity({"defrostDefogStatus": "off", "hvacTargetTemperature": target})
        assert cabin.preset_mode == preset


def test_on_during_pet_mode_and_climate_hold() -> None:
    """Pet mode and climate hold show as on, as the vehicle reports no precondition."""
    off = {"defrostDefogStatus": "off", "cabinPreconditioningType": "none"}
    assert entity(off).hvac_mode == climate.HVACMode.OFF
    assert entity(off | {"petModeStatus": "on"}).hvac_mode == climate.HVACMode.HEAT_COOL
    assert (
        entity(off | {"climateHoldStatus": "on"}).hvac_mode
        == climate.HVACMode.HEAT_COOL
    )


class TranslatedError(Exception):
    """Stands in for Home Assistant's errors, keeping their translation."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__()
        self.translation_key = kwargs.get("translation_key")


def commanded(values: dict[str, object]) -> climate.RivianClimateEntity:
    """A climate entity whose commands are recorded."""
    cabin = entity({"defrostDefogStatus": "off"} | values)
    cabin.coordinator = MagicMock(
        send_parallax_command=AsyncMock(),
        send_vehicle_command=AsyncMock(),
        stop_climate_hold=AsyncMock(),
        climate_hold_requested=False,
    )
    return cabin


@pytest.fixture(autouse=True)
def encoders() -> Any:
    """Readable stand-ins for the Parallax encoders and translated errors."""
    with (
        patch.object(climate, "VehicleCommand"),
        patch.object(climate, "ServiceValidationError", TranslatedError),
        # Home Assistant's value, which conftest mocks
        patch.object(climate, "ATTR_TEMPERATURE", "temperature"),
    ):
        yield


async def test_off_keeps_pet_comfort() -> None:
    """Turning off leaves pet comfort on and says to use its switch."""
    cabin = commanded({"petModeStatus": "on", "climateHoldStatus": "on"})
    with pytest.raises(TranslatedError) as err:
        await cabin.async_set_hvac_mode(climate.HVACMode.OFF)
    assert err.value.translation_key == "pet_comfort_on"
    cabin.coordinator.send_parallax_command.assert_not_awaited()
    cabin.coordinator.send_vehicle_command.assert_not_awaited()
    cabin.coordinator.stop_climate_hold.assert_not_awaited()


async def test_off_ends_climate_hold() -> None:
    """Turning off ends a climate hold, which preconditioning doesn't."""
    cabin = commanded({"climateHoldStatus": "on"})
    await cabin.async_set_hvac_mode(climate.HVACMode.OFF)
    cabin.coordinator.stop_climate_hold.assert_awaited_once()
    cabin.coordinator.send_vehicle_command.assert_awaited_once_with(
        command=climate.VehicleCommand.VEHICLE_CABIN_PRECONDITION_DISABLE
    )


async def test_off_without_a_hold_cancels_a_waiting_one() -> None:
    """Turning off with no hold on stops one still waiting to be sent again."""
    cabin = commanded({"climateHoldStatus": "off"})
    await cabin.async_set_hvac_mode(climate.HVACMode.OFF)
    cabin.coordinator.cancel_climate_hold_resend.assert_called_once()
    cabin.coordinator.stop_climate_hold.assert_not_awaited()


async def test_off_stops_a_hold_still_starting() -> None:
    """A hold started but not yet showing as on is stopped, not left to come on.

    In the background, so preconditioning is turned off without waiting for it.
    """
    cabin = commanded({"climateHoldStatus": "off"})
    cabin.coordinator.climate_hold_requested = True
    await cabin.async_set_hvac_mode(climate.HVACMode.OFF)
    cabin.coordinator.send_vehicle_command.assert_awaited_once()
    (stop,) = cabin.tasks
    await stop
    cabin.coordinator.stop_climate_hold.assert_awaited_once()


@pytest.mark.parametrize(
    "error",
    [climate.HomeAssistantError(), climate.RivianApiException("timed out")],
    ids=["command", "client"],
)
async def test_failed_stop_of_a_starting_hold_is_logged(error: Exception) -> None:
    """A failed stop of a starting hold is logged, not raised from its task."""
    cabin = commanded({"climateHoldStatus": "off"})
    cabin.coordinator.climate_hold_requested = True
    cabin.coordinator.stop_climate_hold.side_effect = error
    await cabin.async_set_hvac_mode(climate.HVACMode.OFF)
    with patch.object(climate, "_LOGGER") as logger:
        await cabin.tasks[0]
    logger.warning.assert_called_once()


def test_preset_order() -> None:
    """Pet comfort shows first, then climate hold, defrost/defog, LO/HI."""
    values = {"defrostDefogStatus": "on", "hvacTargetTemperature": 0}
    assert entity(values).preset_mode == climate.DEFROST_DEFOG
    values |= {"climateHoldStatus": "on"}
    assert entity(values).preset_mode == climate.CLIMATE_HOLD
    values |= {"petModeStatus": "on"}
    assert entity(values).preset_mode == climate.PET_COMFORT
    # Defrost/defog still shows as heat under pet comfort
    assert entity(values).hvac_mode == climate.HVACMode.HEAT


def test_presets_follow_supported_features() -> None:
    """Pet comfort and climate hold are offered only when the vehicle has them."""

    def presets(features: list[str], pet_mode: str = "off") -> list[str]:
        vehicle = {
            "id": "id",
            "vin": "vin",
            "name": "name",
            "model": "R1S",
            "supported_features": features,
        }
        cabin = climate.RivianClimateEntity(
            MagicMock(), MagicMock(), climate.CLIMATE, vehicle
        )
        cabin._get_value = {"petModeStatus": pet_mode}.get  # type: ignore[method-assign]
        return cabin.preset_modes

    assert presets([]) == ["LO", "HI", climate.DEFROST_DEFOG]
    assert presets([], "on") == ["LO", "HI", climate.DEFROST_DEFOG]
    assert presets(["PET_COMFORT_CONTROL", "CLM_HOLD"]) == [
        "LO",
        "HI",
        climate.DEFROST_DEFOG,
        climate.CLIMATE_HOLD,
    ]


def test_pet_comfort_listed_only_while_on() -> None:
    """Pet comfort is turned on from its switch, so it's listed only while on."""
    vehicle = {
        "id": "id",
        "vin": "vin",
        "name": "name",
        "model": "R1S",
        "supported_features": ["PET_COMFORT_CONTROL", "CLM_HOLD"],
    }
    cabin = climate.RivianClimateEntity(
        MagicMock(), MagicMock(), climate.CLIMATE, vehicle
    )
    values = {"petModeStatus": "off"}
    cabin._get_value = values.get  # type: ignore[method-assign]
    assert climate.PET_COMFORT not in cabin.preset_modes
    values["petModeStatus"] = "on"
    assert cabin.preset_modes == [
        "LO",
        "HI",
        climate.DEFROST_DEFOG,
        climate.PET_COMFORT,
        climate.CLIMATE_HOLD,
    ]
    values["petModeStatus"] = "off"
    assert climate.PET_COMFORT not in cabin.preset_modes


async def test_climate_hold_preset_turns_it_on() -> None:
    """Choosing climate hold turns it on, like its switch."""
    cabin = commanded({})
    cabin.coordinator.start_climate_hold = AsyncMock()
    await cabin.async_set_preset_mode(climate.CLIMATE_HOLD)
    cabin.coordinator.start_climate_hold.assert_awaited_once()


async def test_pet_comfort_preset_while_on_does_nothing() -> None:
    """Choosing pet comfort, listed only while on, sends nothing and keeps a hold."""
    cabin = commanded({"petModeStatus": "on", "climateHoldStatus": "on"})
    await cabin.async_set_preset_mode(climate.PET_COMFORT)
    cabin.coordinator.send_parallax_command.assert_not_awaited()
    cabin.coordinator.send_vehicle_command.assert_not_awaited()
    cabin.coordinator.stop_climate_hold.assert_not_awaited()


async def test_other_presets_keep_pet_comfort() -> None:
    """While pet comfort is on, choosing another preset raises like turning off."""
    for preset in ("LO", climate.DEFROST_DEFOG, climate.CLIMATE_HOLD):
        cabin = commanded({"petModeStatus": "on", "climateHoldStatus": "on"})
        with pytest.raises(TranslatedError) as err:
            await cabin.async_set_preset_mode(preset)
        assert err.value.translation_key == "pet_comfort_on"
        cabin.coordinator.send_parallax_command.assert_not_awaited()
        cabin.coordinator.send_vehicle_command.assert_not_awaited()
        cabin.coordinator.stop_climate_hold.assert_not_awaited()


async def test_other_presets_end_climate_hold() -> None:
    """LO and HI end a hold and turn the cabin on."""
    # A hold keeps the cabin conditioned without reporting preconditioning
    hold = {"climateHoldStatus": "on", "cabinPreconditioningType": "none"}
    cabin = commanded(hold)
    values = cabin._get_value.side_effect.__self__

    async def stop() -> None:
        # it reads as off by the time the stop is confirmed
        values["climateHoldStatus"] = "off"

    cabin.coordinator.stop_climate_hold.side_effect = stop
    await cabin.async_set_preset_mode("HI")
    cabin.coordinator.stop_climate_hold.assert_awaited_once()
    # turned on once, not again for the temperature
    command = climate.VehicleCommand
    assert cabin.coordinator.send_vehicle_command.await_args_list == [
        call(command=command.VEHICLE_CABIN_PRECONDITION_ENABLE),
        call(
            command=command.CABIN_PRECONDITIONING_SET_TEMP,
            params={"HVAC_set_temp": 63.5},
        ),
    ]


async def test_heat_is_the_defrost_preset() -> None:
    """Heat (defrost/defog) is refused with pet comfort on and ends a hold."""
    cabin = commanded({"petModeStatus": "on"})
    with pytest.raises(TranslatedError):
        await cabin.async_set_hvac_mode(climate.HVACMode.HEAT)
    cabin.coordinator.send_vehicle_command.assert_not_awaited()

    cabin = commanded({"climateHoldStatus": "on"})
    await cabin.async_set_hvac_mode(climate.HVACMode.HEAT)
    cabin.coordinator.stop_climate_hold.assert_awaited_once()
    assert cabin.coordinator.send_vehicle_command.await_args_list == [
        call(
            command=climate.VehicleCommand.CABIN_HVAC_DEFROST_DEFOG,
            params={"level": 1},
        )
    ]
