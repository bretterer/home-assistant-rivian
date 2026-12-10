"""Vehicle state saved across restarts, for the fields in RESTORED_FIELDS."""

from __future__ import annotations

from collections.abc import Collection, Mapping
import logging
from typing import Any, Final

from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.storage import Store

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

STORAGE_VERSION: Final = 1
# Closures and locks change in bursts (a door opens, then the locks follow)
SAVE_DELAY: Final = 10


def storage_key(entry_id: str) -> str:
    """Return the storage key of a config entry's saved vehicle state."""
    return f"{DOMAIN}.{entry_id}.vehicle_state"


async def async_remove_saved_state(hass: HomeAssistant, entry_id: str) -> None:
    """Delete a config entry's saved vehicle state."""
    await Store[dict[str, Any]](
        hass, STORAGE_VERSION, storage_key(entry_id)
    ).async_remove()


class SavedVehicleState:
    """The last reported values of a config entry's vehicles, by vehicle ID.

    One store per entry, shared by its vehicles, so their saves don't overwrite
    each other.
    """

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        """Create the store; nothing is read until async_load."""
        self._store = Store[dict[str, dict[str, Any]]](
            hass, STORAGE_VERSION, storage_key(entry_id)
        )
        self._vehicles: dict[str, dict[str, Any]] = {}

    async def async_load(self) -> None:
        """Read the saved state, starting without any if it can't be read."""
        try:
            data = await self._store.async_load()
        except HomeAssistantError as err:
            _LOGGER.warning("Unable to read the saved vehicle state: %s", err)
            return
        if isinstance(data, dict):
            self._vehicles = {
                vehicle_id: fields
                for vehicle_id, fields in data.items()
                if isinstance(fields, dict)
            }

    def get(self, vehicle_id: str) -> dict[str, Any]:
        """Return a vehicle's saved fields, as {field: {"value": ...}}."""
        return dict(self._vehicles.get(vehicle_id, {}))

    @callback
    def async_update(
        self,
        vehicle_id: str,
        fields: Mapping[str, Any],
        removed: Collection[str] = (),
    ) -> None:
        """Save a vehicle's new values, and forget ones that no longer apply."""
        saved = self._vehicles.setdefault(vehicle_id, {})
        changed = False
        for key, value in fields.items():
            if saved.get(key) != value:
                saved[key] = value
                changed = True
        for key in removed:
            if saved.pop(key, None) is not None:
                changed = True
        if changed:
            self._store.async_delay_save(lambda: self._vehicles, SAVE_DELAY)

    @callback
    def async_keep_only(self, vehicle_ids: Collection[str]) -> None:
        """Forget the saved state of vehicles not among these."""
        self.async_forget(self._vehicles.keys() - set(vehicle_ids))

    @callback
    def async_forget(self, vehicle_ids: Collection[str]) -> None:
        """Forget the saved state of these vehicles."""
        if gone := self._vehicles.keys() & set(vehicle_ids):
            for vehicle_id in gone:
                del self._vehicles[vehicle_id]
            self._store.async_delay_save(lambda: self._vehicles, SAVE_DELAY)

    async def async_save(self) -> None:
        """Save now, such as on unload, rather than after the delay."""
        await self._store.async_save(self._vehicles)
