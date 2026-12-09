"""Rivian (Unofficial)"""

from __future__ import annotations

from typing import Any

from rivian import VehicleCommand
from rivian.exceptions import RivianBadRequestError

from homeassistant.components.update import (
    UpdateDeviceClass,
    UpdateEntity,
    UpdateEntityDescription,
    UpdateEntityFeature as Feature,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity import EntityDescription
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import RivianConfigEntry, VehicleCoordinator
from .entity import RivianVehicleEntity
from .helpers import has_vehicle_control

INSTALLING_STATUS = ("install_countdown", "awaiting_install", "installing")
READY_FOR_INSTALL = ("ready_to_install", "scheduled_to_install")

UPDATE_DESCRIPTION = UpdateEntityDescription(
    key="software_ota",
    translation_key="software_ota",
    device_class=UpdateDeviceClass.FIRMWARE,
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: RivianConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the update entities."""
    vehicles = entry.runtime_data.vehicles
    coordinators = entry.runtime_data.vehicle_coordinators

    entities = [
        RivianUpdateEntity(coordinators[vehicle_id], entry, UPDATE_DESCRIPTION, vehicle)
        for vehicle_id, vehicle in vehicles.items()
    ]
    async_add_entities(entities)


class RivianUpdateEntity(RivianVehicleEntity, UpdateEntity):
    """Rivian Update Entity."""

    _attr_auto_update = True
    _attr_supported_features = Feature.PROGRESS | Feature.RELEASE_NOTES
    # The versions are always reported; whether one's installing may be assumed
    _state_fields = ("otaStatus", "otaInstallProgress")

    _rivian_software_url: str

    def __init__(
        self,
        coordinator: VehicleCoordinator,
        config_entry: ConfigEntry,
        description: EntityDescription,
        vehicle: dict[str, Any],
    ) -> None:
        """Construct a Rivian vehicle update entity."""
        super().__init__(coordinator, config_entry, description, vehicle)
        self.can_install = has_vehicle_control(vehicle)
        # A setting while it can install updates, otherwise read-only information
        self._attr_entity_category = (
            EntityCategory.CONFIG if self.can_install else EntityCategory.DIAGNOSTIC
        )
        self._update_version_info()

    def _update_version_info(self) -> None:
        if not (current_version := self._get_value("otaCurrentVersion")):
            return
        if (latest_version := self._get_value("otaAvailableVersion")) in (
            None,
            "0.0.0",
        ):
            latest_version = current_version
        current_hash = self._get_value("otaCurrentVersionGitHash") or ""
        if not (latest_hash := self._get_value("otaAvailableVersionGitHash")):
            latest_hash = current_hash
        # Only needed to tell builds of the same version apart
        show_hash = current_version == latest_version and current_hash != latest_hash

        self._attr_installed_version = current_version + (
            f" ({current_hash})" if show_hash else ""
        )
        self._attr_latest_version = latest_version + (
            f" ({latest_hash})" if show_hash else ""
        )
        # year.week.number -> year-week
        year_week = "-".join(latest_version.split(".")[:2])
        self._rivian_software_url = f"https://riviantrackr.com/{year_week}"

        self._attr_extra_state_attributes = {
            "current_version": {
                "year": self._get_value("otaCurrentVersionYear"),
                "week": self._get_value("otaCurrentVersionWeek"),
                "number": self._get_value("otaCurrentVersionNumber"),
                "git_hash": current_hash,
            },
            "available_version": {
                "year": self._get_value("otaAvailableVersionYear"),
                "week": self._get_value("otaAvailableVersionWeek"),
                "number": self._get_value("otaAvailableVersionNumber"),
                "git_hash": latest_hash,
            },
        }

    @property
    def in_progress(self) -> bool:
        """Return True while an update is installing."""
        return self._get_value("otaStatus") in INSTALLING_STATUS

    @property
    def update_percentage(self) -> int | None:
        """Return the installation progress, if installing and reported."""
        if self.in_progress:
            return self._get_value("otaInstallProgress")
        return None

    def _ready_to_install(self) -> bool:
        """Return True if the vehicle reported an update ready to install.

        Not from a status saved before a restart, which is only shown.
        """
        return self._get_value(
            "otaStatus"
        ) in READY_FOR_INSTALL and not self.coordinator.is_assumed("otaStatus")

    @property
    def supported_features(self) -> Feature:
        """Flag supported features."""
        if (
            self.can_install
            and self._ready_to_install()
            and self._get_value("gearStatus") == "park"
        ):
            return self._attr_supported_features | Feature.INSTALL
        return self._attr_supported_features

    async def async_install(
        self, version: str | None, backup: bool, **kwargs: Any
    ) -> None:
        """Install an update."""
        if not self.can_install:
            raise RivianBadRequestError("Vehicle control is not enabled.")
        if not self._ready_to_install():
            status = self._get_value("otaStatus")
            if self.coordinator.is_assumed("otaStatus"):
                status = "not reported yet"
            raise RivianBadRequestError(
                f"Software update is {status}, please try again later"
            )
        if self._get_value("gearStatus") != "park":
            raise RivianBadRequestError("Vehicle must be in park to install updates")
        await self.coordinator.send_vehicle_command(
            VehicleCommand.OTA_INSTALL_NOW_ACKNOWLEDGE
        )

    async def async_release_notes(self) -> str | None:
        """Return Rivian release notes."""
        vehicle_id = self.coordinator.vehicle_id
        try:
            resp = await self.coordinator.api.get_vehicle_ota_update_details(vehicle_id)
            resp_data = await resp.json()
            data = resp_data["data"]["getVehicle"]
            if details := data["availableOTAUpdateDetails"]:
                url = details["url"]
            else:
                url = data["currentOTAUpdateDetails"]["url"]
        except Exception:  # noqa: BLE001
            url = self._rivian_software_url
        return f"[Read release announcement]({url})"

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        self._update_version_info()
        super()._handle_coordinator_update()
