"""Support for Rivian climate entities."""

from __future__ import annotations

import logging
from typing import Any, Final

from rivian import VehicleCommand
from rivian.exceptions import RivianApiException

from homeassistant.components.climate import (
    ClimateEntity,
    ClimateEntityDescription,
    ClimateEntityFeature,
    HVACMode,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_TEMPERATURE, PRECISION_WHOLE, UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import DOMAIN
from .coordinator import RivianConfigEntry, VehicleCoordinator
from .entity import RivianVehicleControlEntity
from .helpers import has_vehicle_control

_LOGGER = logging.getLogger(__name__)

CLIMATE: Final[ClimateEntityDescription] = ClimateEntityDescription(
    key="cabin_climate", translation_key="cabin_climate"
)

DEFROST_DEFOG = "Defrost/Defog"
PET_COMFORT = "pet_comfort"
CLIMATE_HOLD = "climate_hold"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: RivianConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the climate entity."""
    vehicles = entry.runtime_data.vehicles
    coordinators = entry.runtime_data.vehicle_coordinators

    entities = [
        RivianClimateEntity(coordinators[vehicle_id], entry, CLIMATE, vehicle)
        for vehicle_id, vehicle in vehicles.items()
        if has_vehicle_control(vehicle)
    ]
    async_add_entities(entities)


class RivianClimateEntity(RivianVehicleControlEntity, ClimateEntity):
    """Representation of a Rivian climate entity."""

    _attr_hvac_mode = HVACMode.OFF
    _attr_hvac_modes = [HVACMode.OFF, HVACMode.HEAT_COOL, HVACMode.HEAT]
    _attr_max_temp = 29
    _attr_min_temp = 16
    _attr_precision = PRECISION_WHOLE
    _attr_supported_features = (
        ClimateEntityFeature.TARGET_TEMPERATURE
        | ClimateEntityFeature.PRESET_MODE
        | ClimateEntityFeature.TURN_OFF
        | ClimateEntityFeature.TURN_ON
    )
    _attr_target_temperature_step = PRECISION_WHOLE
    _attr_native_temperature_unit = UnitOfTemperature.CELSIUS

    def __init__(
        self,
        coordinator: VehicleCoordinator,
        config_entry: ConfigEntry,
        description: ClimateEntityDescription,
        vehicle: dict[str, Any],
    ) -> None:
        """Create the climate entity, with the presets the vehicle supports."""
        super().__init__(coordinator, config_entry, description, vehicle)
        features = vehicle.get("supported_features", [])
        self._has_pet_comfort = "PET_COMFORT_CONTROL" in features
        self._has_climate_hold = "CLM_HOLD" in features

    @property
    def preset_modes(self) -> list[str]:
        """Return the presets the vehicle supports.

        Pet comfort is listed only while it's on, to show why the cabin is
        running: its switch turns it on and off.
        """
        pet_comfort = self._has_pet_comfort and self._get_value("petModeStatus") == "on"
        return [
            "LO",
            "HI",
            DEFROST_DEFOG,
            *([PET_COMFORT] if pet_comfort else []),
            *([CLIMATE_HOLD] if self._has_climate_hold else []),
        ]

    @property
    def native_current_temperature(self) -> float | None:
        """Return the current temperature."""
        return self._get_value("cabinClimateInteriorTemperature")

    @property
    def native_target_temperature(self) -> float | None:
        """Return the temperature we try to reach."""
        return self._get_value("hvacTargetTemperature")

    @property
    def hvac_mode(self) -> HVACMode | None:
        """Return hvac operation mode."""
        if self._defrosting:
            return HVACMode.HEAT
        if (
            self._get_value("cabinPreconditioningType") != "none"
            # Pet mode and climate hold keep the cabin conditioned too
            or self._get_value("petModeStatus") == "on"
            or self._get_value("climateHoldStatus") == "on"
        ):
            return HVACMode.HEAT_COOL
        return HVACMode.OFF

    @property
    def preset_mode(self) -> str | None:
        """Return the current preset mode."""
        if self._get_value("petModeStatus") == "on":
            return PET_COMFORT
        if self._get_value("climateHoldStatus") == "on":
            return CLIMATE_HOLD
        if self._defrosting:
            return DEFROST_DEFOG
        return {0: "LO", 63.5: "HI"}.get(self.native_target_temperature)

    @property
    def _defrosting(self) -> bool:
        """Return whether defrost/defog is on."""
        return self._get_value("defrostDefogStatus") != "off"

    def _check_pet_comfort_off(self) -> None:
        """Raise if pet comfort is on: only its switch turns it off.

        The Rivian app asks to confirm there are no pets inside first.
        """
        if self._get_value("petModeStatus") == "on":
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="pet_comfort_on"
            )

    async def _end_climate_hold(self) -> bool:
        """End a climate hold, which stopping preconditioning leaves running.

        Return whether one was running.
        """
        if self._get_value("climateHoldStatus") != "on":
            if self.coordinator.climate_hold_requested:
                # Started but not on yet, which it may still come on. Stopped in
                # the background, as its result can take a while and the rest is
                # turned off whatever it is
                self.hass.async_create_background_task(
                    self._stop_starting_hold(), f"{self.entity_id} climate hold stop"
                )
            else:
                # One may still be waiting to be sent again
                self.coordinator.cancel_climate_hold_resend()
            return False
        await self.coordinator.stop_climate_hold()
        return True

    async def _stop_starting_hold(self) -> None:
        """Stop a climate hold that doesn't show as on yet, logging a failure."""
        try:
            await self.coordinator.stop_climate_hold()
        except (HomeAssistantError, RivianApiException) as err:
            _LOGGER.warning("Couldn't stop a climate hold still starting: %s", err)

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        """Set new target hvac mode."""
        if hvac_mode == HVACMode.HEAT:
            await self.async_set_preset_mode(DEFROST_DEFOG)
            return
        if hvac_mode == HVACMode.OFF:
            self._check_pet_comfort_off()
            await self._end_climate_hold()
        await self.coordinator.send_vehicle_command(
            command=VehicleCommand.VEHICLE_CABIN_PRECONDITION_DISABLE
            if hvac_mode == HVACMode.OFF
            else VehicleCommand.VEHICLE_CABIN_PRECONDITION_ENABLE
        )

    async def async_set_preset_mode(self, preset_mode: str) -> None:
        """Set new preset mode."""
        if preset_mode == PET_COMFORT:
            # Only listed while pet comfort is already on
            return
        self._check_pet_comfort_off()
        if preset_mode == CLIMATE_HOLD:
            await self.coordinator.start_climate_hold()
            return
        ended_hold = await self._end_climate_hold()
        if preset_mode == DEFROST_DEFOG:
            await self.coordinator.send_vehicle_command(
                command=VehicleCommand.CABIN_HVAC_DEFROST_DEFOG, params={"level": 1}
            )
            return
        if ended_hold:
            # The hold kept the cabin conditioned, without preconditioning
            await self.coordinator.send_vehicle_command(
                command=VehicleCommand.VEHICLE_CABIN_PRECONDITION_ENABLE
            )
        if (temperature := {"LO": 0, "HI": 63.5}.get(preset_mode)) is not None:
            # Enabled already after a hold, which can still read as off
            await self._set_temperature(temperature, enabled=ended_hold)

    async def async_set_temperature(self, **kwargs) -> None:
        """Set new target temperature."""
        if (temperature := kwargs.get(ATTR_TEMPERATURE)) is not None:
            await self._set_temperature(temperature)

    async def _set_temperature(self, temperature: float, enabled: bool = False) -> None:
        """Set the target temperature, turning preconditioning on unless `enabled`."""
        if self._defrosting:
            # need to turn off defrost/defog before we can adjust
            await self.coordinator.send_vehicle_command(
                command=VehicleCommand.CABIN_HVAC_DEFROST_DEFOG, params={"level": 0}
            )
        if not enabled and self.hvac_mode == HVACMode.OFF:
            # must turn on preconditioning to adjust temperature
            await self.coordinator.send_vehicle_command(
                command=VehicleCommand.VEHICLE_CABIN_PRECONDITION_ENABLE
            )
        await self.coordinator.send_vehicle_command(
            command=VehicleCommand.CABIN_PRECONDITIONING_SET_TEMP,
            params={"HVAC_set_temp": temperature},
        )
