"""Support for Rivian cover entities."""

from __future__ import annotations

import logging
from typing import Any, Final

from rivian import VehicleCommand

from homeassistant.components.cover import (
    DOMAIN as COVER_DOMAIN,
    CoverDeviceClass,
    CoverEntity,
    CoverEntityFeature,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import RivianConfigEntry
from .data_classes import RivianCoverEntityDescription
from .entity import RivianVehicleControlEntity
from .helpers import async_remove_stale_entities

_LOGGER = logging.getLogger(__name__)

WINDOWS: Final[tuple[str, ...]] = (
    "windowFrontLeftClosed",
    "windowFrontRightClosed",
    "windowRearLeftClosed",
    "windowRearRightClosed",
)

COVERS: Final[dict[str | None, tuple[RivianCoverEntityDescription, ...]]] = {
    None: (
        RivianCoverEntityDescription(
            key="frunk",
            device_class=CoverDeviceClass.DOOR,
            translation_key="frunk",
            is_closed=lambda coor: coor.get("closureFrunkClosed") != "open",
            is_opening=lambda coor: coor.get("closureFrunkNextAction") == "opening",
            is_closing=lambda coor: coor.get("closureFrunkNextAction") == "closing",
            close_cover=lambda coor: coor.send_vehicle_command(
                command=VehicleCommand.CLOSE_FRUNK
            ),
            open_cover=lambda coor: coor.send_vehicle_command(
                command=VehicleCommand.OPEN_FRUNK
            ),
        ),
        RivianCoverEntityDescription(
            key="windows",
            device_class=CoverDeviceClass.WINDOW,
            translation_key="windows",
            # The R2 can't open or close its windows remotely, even from the
            # Rivian app
            models=("R1",),
            is_closed=lambda coor: not any(coor.get(key) == "open" for key in WINDOWS),
            # Not "moving", which doesn't say which way
            is_opening=lambda coor: coor.get("windowsNextAction") == "opening",
            is_closing=lambda coor: coor.get("windowsNextAction") == "closing",
            close_cover=lambda coor: coor.send_vehicle_command(
                command=VehicleCommand.CLOSE_ALL_WINDOWS
            ),
            open_cover=lambda coor: coor.send_vehicle_command(
                command=VehicleCommand.OPEN_ALL_WINDOWS
            ),
        ),
    ),
    "CHARG_PORT_DOOR_COMMAND": (
        RivianCoverEntityDescription(
            key="charge_port",
            device_class=CoverDeviceClass.DOOR,
            translation_key="charge_port",
            is_closed=lambda coor: coor.get("chargePortState") != "open",
            # The next action, not chargePortState, which can stay "opening"
            # until a cable is plugged in
            is_opening=lambda coor: (
                coor.get("closureChargePortDoorNextAction") == "opening"
            ),
            is_closing=lambda coor: (
                coor.get("closureChargePortDoorNextAction") == "closing"
            ),
            can_close=lambda coor: (
                coor.get("closureChargePortDoorNextAction") != "close_not_available"
            ),
            close_cover=lambda coor: coor.send_vehicle_command(
                command=VehicleCommand.CLOSE_CHARGE_PORT_DOOR
            ),
            open_cover=lambda coor: coor.send_vehicle_command(
                command=VehicleCommand.OPEN_CHARGE_PORT_DOOR
            ),
        ),
    ),
    "LIFTGATE_CMD": (
        RivianCoverEntityDescription(
            key="liftgate",
            device_class=CoverDeviceClass.DOOR,
            translation_key="liftgate",
            is_closed=lambda coor: coor.get("closureLiftgateClosed") != "open",
            is_opening=lambda coor: (
                coor.get("closureLiftgateNextAction")
                in ("opening", "opening_pause_not_allowed")
            ),
            is_closing=lambda coor: (
                coor.get("closureLiftgateNextAction")
                in ("closing", "closing_pause_not_allowed")
            ),
            close_cover=lambda coor: coor.send_vehicle_command(
                command=VehicleCommand.CLOSE_LIFTGATE
            ),
            open_cover=lambda coor: coor.send_vehicle_command(
                command=VehicleCommand.OPEN_LIFTGATE_UNLATCH_TAILGATE
            ),
        ),
    ),
    "TONNEAU_CMD": (
        RivianCoverEntityDescription(
            key="tonneau",
            device_class=CoverDeviceClass.DOOR,
            translation_key="tonneau",
            is_closed=lambda coor: coor.get("closureTonneauClosed") != "open",
            close_cover=lambda coor: coor.send_vehicle_command(
                command=VehicleCommand.CLOSE_TONNEAU_COVER
            ),
            open_cover=lambda coor: coor.send_vehicle_command(
                command=VehicleCommand.OPEN_TONNEAU_COVER
            ),
        ),
    ),
}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: RivianConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the cover entities."""
    vehicles = entry.runtime_data.vehicles
    coordinators = entry.runtime_data.vehicle_coordinators

    entities = [
        RivianCoverEntity(coordinators[vehicle_id], entry, description, vehicle)
        for vehicle_id, vehicle in vehicles.items()
        if vehicle.get("phone_identity_id")
        for feature, descriptions in COVERS.items()
        if feature is None or feature in (vehicle.get("supported_features", []))
        for description in descriptions
        if _for_model(description, vehicle["model"])
    ]
    # earlier versions created the windows cover for the R2 too
    async_remove_stale_entities(
        hass,
        COVER_DOMAIN,
        (
            f"{vehicle['vin']}-{description.key}"
            for vehicle in vehicles.values()
            for descriptions in COVERS.values()
            for description in descriptions
            if not _for_model(description, vehicle["model"])
        ),
        (entity.unique_id for entity in entities),
    )
    async_add_entities(entities)


def _for_model(description: RivianCoverEntityDescription, model: str) -> bool:
    """Return whether a cover is created for a vehicle model."""
    return description.models is None or any(m in model for m in description.models)


class RivianCoverEntity(RivianVehicleControlEntity, CoverEntity):
    """Representation of a Rivian cover entity."""

    entity_description: RivianCoverEntityDescription
    _attr_supported_features = CoverEntityFeature.CLOSE | CoverEntityFeature.OPEN

    @property
    def is_closed(self) -> bool:
        """Return if the cover is closed or not."""
        return self.entity_description.is_closed(self.coordinator)

    @property
    def is_opening(self) -> bool | None:
        """Return if the cover is opening or not."""
        if is_opening := self.entity_description.is_opening:
            return is_opening(self.coordinator)
        return super().is_opening

    @property
    def is_closing(self) -> bool | None:
        """Return if the cover is closing or not."""
        if is_closing := self.entity_description.is_closing:
            return is_closing(self.coordinator)
        return super().is_closing

    @property
    def supported_features(self) -> CoverEntityFeature:
        """Flag supported features."""
        if (can_close := self.entity_description.can_close) and not can_close(
            self.coordinator
        ):
            return CoverEntityFeature.OPEN
        return self._attr_supported_features

    async def async_close_cover(self, **kwargs: Any) -> None:
        """Close the cover."""
        await self.entity_description.close_cover(self.coordinator)

    async def async_open_cover(self, **kwargs: Any) -> None:
        """Open the cover."""
        await self.entity_description.open_cover(self.coordinator)
