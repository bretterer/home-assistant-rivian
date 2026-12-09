"""Support for Rivian button entities."""

from __future__ import annotations

import logging
from typing import Final

from rivian import VehicleCommand

from homeassistant.components.button import DOMAIN as BUTTON_DOMAIN, ButtonEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import RivianConfigEntry
from .data_classes import RivianButtonEntityDescription
from .entity import RivianVehicleControlEntity, RivianVehicleEntity
from .helpers import async_remove_stale_entities, has_vehicle_control

_LOGGER = logging.getLogger(__name__)


BUTTONS: Final[dict[str | None, tuple[RivianButtonEntityDescription, ...]]] = {
    None: (
        RivianButtonEntityDescription(
            key="wake",
            translation_key="wake",
            available=lambda coordinator: coordinator.get("powerState") == "sleep",
            press_fn=lambda coordinator: coordinator.send_vehicle_command(
                command=VehicleCommand.WAKE_VEHICLE
            ),
        ),
    ),
    "SIDE_BIN_NXT_ACT": (
        RivianButtonEntityDescription(
            key="open_gear_tunnel_left",
            translation_key="open_gear_tunnel_left",
            press_fn=lambda coordinator: coordinator.send_vehicle_command(
                command=VehicleCommand.RELEASE_LEFT_SIDE_BIN
            ),
        ),
        RivianButtonEntityDescription(
            key="open_gear_tunnel_right",
            translation_key="open_gear_tunnel_right",
            press_fn=lambda coordinator: coordinator.send_vehicle_command(
                command=VehicleCommand.RELEASE_RIGHT_SIDE_BIN
            ),
        ),
    ),
    "TAILGATE_CMD": (
        RivianButtonEntityDescription(
            key="drop_tailgate",
            translation_key="drop_tailgate",
            available=lambda coordinator: (
                coordinator.reported("closureTailgateClosed") != "open"
            ),
            press_fn=lambda coordinator: coordinator.send_vehicle_command(
                command=VehicleCommand.OPEN_LIFTGATE_UNLATCH_TAILGATE
            ),
        ),
    ),
}


# the removed Pair button's key
PAIR_BUTTON_KEY: Final = "pair"

PRECONDITION_BUTTON: Final[RivianButtonEntityDescription] = (
    RivianButtonEntityDescription(
        key="precondition_cabin",
        translation_key="precondition_cabin",
        press_fn=lambda coordinator: coordinator.precondition_now(),
    )
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: RivianConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the button entities."""
    vehicles = entry.runtime_data.vehicles
    coordinators = entry.runtime_data.vehicle_coordinators

    entities = [
        RivianButtonEntity(coordinators[vehicle_id], entry, description, vehicle)
        for vehicle_id, vehicle in vehicles.items()
        if has_vehicle_control(vehicle)
        for feature, descriptions in BUTTONS.items()
        if feature is None or feature in (vehicle.get("supported_features", []))
        for description in descriptions
    ]
    # pairing moved to the options flow and a repair issue
    async_remove_stale_entities(
        hass,
        BUTTON_DOMAIN,
        (f"{vehicle['vin']}-{PAIR_BUTTON_KEY}" for vehicle in vehicles.values()),
        (),
    )
    precondition_buttons = [
        RivianPreconditionButtonEntity(
            coordinators[vehicle_id],
            entry,
            PRECONDITION_BUTTON,
            vehicle,
        )
        for vehicle_id, vehicle in vehicles.items()
        if coordinators[vehicle_id].supports_departure_schedules
        and not coordinators[vehicle_id].has_paired_phone(
            vehicle.get("phone_identity_id")
        )
    ]
    # the keyless button is only for vehicles with departure schedules and without a
    # paired phone; remove it from the rest (an R2, or a vehicle that has since been
    # paired), so it doesn't linger as unavailable
    async_remove_stale_entities(
        hass,
        BUTTON_DOMAIN,
        (
            f"{vehicle['vin']}-{PRECONDITION_BUTTON.key}"
            for vehicle in vehicles.values()
        ),
        (entity.unique_id for entity in precondition_buttons),
    )
    async_add_entities(precondition_buttons)

    async_add_entities(entities)


class RivianButtonEntity(RivianVehicleControlEntity, ButtonEntity):
    """Representation of a Rivian button entity."""

    entity_description: RivianButtonEntityDescription

    async def async_press(self) -> None:
        """Press the button."""
        await self.entity_description.press_fn(self.coordinator)


class RivianPreconditionButtonEntity(RivianVehicleEntity, ButtonEntity):
    """Keyless cabin preconditioning button.

    Unlike the other vehicle controls this does not need a paired phone, so it is
    created for vehicles without one. It starts preconditioning through a temporary
    departure schedule; see ``VehicleCoordinator.precondition_now``.
    """

    entity_description: RivianButtonEntityDescription

    @property
    def available(self) -> bool:
        """Return availability."""
        return self._available and self.coordinator.departure_schedules is not None

    async def async_press(self) -> None:
        """Press the button."""
        await self.entity_description.press_fn(self.coordinator)
