"""Rivian vehicle image entity."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import UTC, datetime
import logging
from typing import Any, Final

from homeassistant.components.image import DOMAIN as IMAGE_DOMAIN, ImageEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .analytics_db import VehiclePicture
from .const import (
    CONF_DRIVE_ANALYTICS,
    CONF_VEHICLE_IMAGE_STYLE,
    DEFAULT_DRIVE_ANALYTICS,
    DOMAIN,
    IMAGE_STYLE_CEL,
    IMAGE_STYLE_NONE,
)
from .coordinator import RivianConfigEntry, VehicleImageCoordinator
from .entity import RivianEntity
from .helpers import async_remove_stale_entities

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: RivianConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up Rivian vehicle images using config entry."""
    vehicles = entry.runtime_data.vehicles
    client = entry.runtime_data.api
    drive_stores = entry.runtime_data.drive_stores
    vehicle_image_style = entry.options.get(CONF_VEHICLE_IMAGE_STYLE, IMAGE_STYLE_CEL)
    analytics_on = entry.options.get(CONF_DRIVE_ANALYTICS, DEFAULT_DRIVE_ANALYTICS)
    # Analytics on but not started (a locked or full database): nothing is
    # known about the pictures, so keep their registry entries (entity ID,
    # name, area) until it starts
    analytics_failed = analytics_on and not drive_stores

    if vehicle_image_style == IMAGE_STYLE_NONE:
        if not analytics_on:
            _remove_stale_pictures(hass, entry, vehicles, ())
        return

    pictures = await _async_picture_entities(hass, vehicles, drive_stores)
    # Kept so rivian.set_vehicle_picture can update or add a picture live.
    entry.runtime_data.picture_platform = {
        "add": async_add_entities,
        "entities": {entity.vin: entity for entity in pictures},
    }
    if not analytics_failed:
        _remove_stale_pictures(
            hass, entry, vehicles, (entity.unique_id for entity in pictures)
        )
    # Added first: a failing legacy image request must not hold back the
    # saved pictures, which need no network
    async_add_entities(pictures)
    async_add_entities(
        await _async_legacy_image_entities(
            hass, entry, client, vehicles, vehicle_image_style
        )
    )


def _remove_stale_pictures(
    hass: HomeAssistant,
    entry: RivianConfigEntry,
    vehicles: dict[str, Any],
    created: Iterable[str | None],
) -> None:
    """Drop this entry's picture entities from the registry that aren't created.

    Pictures live in the analytics database, so none exist while analytics is
    off, and a vehicle that was never given one has none. Only this entry's
    are removed: another account sharing the vehicle may still provide one.
    """
    async_remove_stale_entities(
        hass,
        IMAGE_DOMAIN,
        (f"{vehicle['vin']}-picture" for vehicle in vehicles.values()),
        created,
        entry,
    )


@callback
def async_apply_vehicle_picture(
    hass: HomeAssistant,
    entries: Iterable[RivianConfigEntry],
    vin: str,
    picture: VehiclePicture,
) -> bool:
    """Show a newly saved picture: update the vehicle's entities, or add one.

    ``entries`` are the loaded entries that have the vehicle; two accounts can
    share it, and each may hold an entity for it, only one of them registered
    (Home Assistant rejects the other's unique ID). Every one is updated, so
    the registered one always shows the new picture; one is added only when
    none exists. Returns False when no entry has the image platform set up
    (e.g. vehicle images are turned off); the picture is still saved and shows
    after the next start.
    """
    platforms = [
        platform
        for entry in entries
        if (platform := entry.runtime_data.picture_platform)
    ]
    entities = [
        platform["entities"][vin]
        for platform in platforms
        if vin in platform["entities"]
    ]
    for entity in entities:
        entity.async_set_picture(picture)
    if not entities and platforms:
        entity = RivianVehiclePictureEntity(hass, vin, picture)
        platforms[0]["entities"][vin] = entity
        platforms[0]["add"]([entity])
    return bool(platforms)


async def _async_picture_entities(
    hass: HomeAssistant,
    vehicles: dict[str, Any],
    stores: dict[str, Any],
) -> list[RivianVehiclePictureEntity]:
    """Serve each vehicle's saved picture (see vehicle_picture.py)."""
    pictures: dict[str, VehiclePicture] = {}
    for vehicle_id, info in vehicles.items():
        vin = str(info.get("vin") or "")
        store = stores.get(vehicle_id)
        if not vin or store is None:
            continue
        saved = await store.async_get_vehicle_picture()
        if saved is not None and saved.status == "ok" and saved.image:
            pictures[vin] = saved

    return [
        RivianVehiclePictureEntity(hass, vin, picture)
        for vin, picture in pictures.items()
    ]


async def _async_legacy_image_entities(
    hass: HomeAssistant,
    entry: RivianConfigEntry,
    client: Any,
    vehicles: dict[str, Any],
    vehicle_image_style: str,
) -> list[ImageEntity]:
    """Images from Rivian's legacy image API, trying each image version."""
    preferred = "3" if vehicle_image_style == IMAGE_STYLE_CEL else "2"
    coordinator: VehicleImageCoordinator | None = None
    images: list[dict[str, Any]] = []
    tried: list[str] = []
    for version in _version_candidates(preferred):
        candidate = VehicleImageCoordinator(
            hass=hass, config_entry=entry, client=client, version=version
        )
        # Only the configured version may fail setup; fallbacks are best effort.
        try:
            await candidate.async_config_entry_first_refresh()
        except Exception as err:
            if not tried:
                raise
            _LOGGER.debug("Vehicle image version %s failed: %s", version, err)
            tried.append(version)
            continue
        tried.append(version)
        coordinator = candidate
        images = _vehicle_images(candidate.data, vehicles)
        if images:
            break

    if not images or coordinator is None:
        _LOGGER.debug(
            "Rivian's image API returned no vehicle images (versions tried: %s)",
            ", ".join(tried),
        )
        return []
    if tried[-1] != preferred:
        _LOGGER.info(
            "Rivian returned no images for image version %s; using version %s",
            preferred,
            tried[-1],
        )
    return [
        RivianVehicleImageEntity(
            coordinator=coordinator, vin=vehicles[image["vehicleId"]]["vin"], data=image
        )
        for image in images
    ]


# Rivian's image API knows versions "1" and "2"; any other value returns v1
# images. A version can come back empty for a vehicle (seen for "2" on a 2025
# R1S), so the configured version is tried first, then the others.
_IMAGE_VERSIONS: Final[tuple[str, ...]] = ("2", "1")


def _version_candidates(preferred: str) -> list[str]:
    """Return image versions to try, the configured one first."""
    return [preferred, *(v for v in _IMAGE_VERSIONS if v != preferred)]


def _vehicle_images(data: Any, vehicles: dict[str, Any]) -> list[dict[str, Any]]:
    """Return the large images that belong to one of this entry's vehicles."""
    if not isinstance(data, list):
        return []
    return [
        image
        for image in data
        if isinstance(image, dict)
        and image.get("size") == "large"
        and image.get("vehicleId") in vehicles
    ]


class RivianVehicleImageEntity(RivianEntity, ImageEntity):
    """Rivian vehicle image entity."""

    _attr_content_type = "image/png"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(
        self,
        coordinator: VehicleImageCoordinator,
        vin: str,
        data: dict[str, str],
    ) -> None:
        """Initialize the entity."""
        super().__init__(coordinator)
        ImageEntity.__init__(self, coordinator.hass)

        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, vin)})
        self._attr_image_url = data["url"]
        self._attr_name = f"{data['placement'].capitalize()} {data['design']}"
        self._attr_unique_id = f"{vin}-{data['design']}-{data['placement']}"

    @property
    def image_last_updated(self) -> datetime | None:
        """The time when the image was last updated."""
        return self.coordinator._last_updated  # pylint: disable=protected-access


class RivianVehiclePictureEntity(ImageEntity):
    """The vehicle's saved picture, served from the analytics DB copy."""

    _attr_has_entity_name = True
    _attr_name = "Picture"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, hass: HomeAssistant, vin: str, picture: VehiclePicture) -> None:
        """Initialize the entity from a saved picture."""
        super().__init__(hass)
        self.vin = vin
        self._attr_unique_id = f"{vin}-picture"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, vin)})
        # False while not added to Home Assistant, e.g. a disabled entity
        self._added = False
        self._set_picture(picture)

    async def async_added_to_hass(self) -> None:
        """Note that the entity is in Home Assistant."""
        await super().async_added_to_hass()
        self._added = True

    async def async_will_remove_from_hass(self) -> None:
        """Note that the entity is leaving Home Assistant."""
        self._added = False
        await super().async_will_remove_from_hass()

    def _set_picture(self, picture: VehiclePicture) -> None:
        self._picture = picture
        # Only raster types are ever served from HA's origin (an SVG could
        # carry script); anything else falls back to WebP, the render type.
        self._attr_content_type = (
            picture.content_type
            if picture.content_type
            in ("image/jpeg", "image/png", "image/gif", "image/webp")
            else "image/webp"
        )
        self._attr_image_last_updated = datetime.fromtimestamp(picture.fetched_ts, UTC)

    @callback
    def async_set_picture(self, picture: VehiclePicture) -> None:
        """Replace the picture (e.g. set by the user) and refresh the frontend."""
        self._set_picture(picture)
        if self._added:
            self.async_write_ha_state()

    async def async_image(self) -> bytes | None:
        """Return the saved image bytes; no network access."""
        return self._picture.image
