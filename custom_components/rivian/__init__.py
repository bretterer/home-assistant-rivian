"""Rivian (Unofficial)"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from rivian import Rivian

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.device_registry import DeviceEntry
from homeassistant.helpers.issue_registry import IssueSeverity, async_create_issue
from homeassistant.helpers.typing import ConfigType

from .const import (
    CONF_VEHICLE_CONTROL,
    DOMAIN,
    ISSUE_STATE_VALUES_CHANGED,
    ISSUE_URL,
    PRECONDITION_SCHEDULE_NAME,
    VERSION,
)
from .coordinator import (
    DEPARTURE_EMPTY_LIST_HOLD,
    RivianConfigEntry,
    RivianData,
    UserCoordinator,
    VehicleCoordinator,
    WallboxCoordinator,
    is_precondition_schedule,
)
from .frontend import async_register_cards
from .helpers import (
    departure_mutation_succeeded,
    departure_schedules_from_message,
    get_rivian_api_from_entry,
    has_departure_schedules,
)
from .services import async_setup_services

_LOGGER = logging.getLogger(__name__)
PLATFORMS: list[Platform] = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.CAMERA,
    Platform.CLIMATE,
    Platform.COVER,
    Platform.DEVICE_TRACKER,
    Platform.IMAGE,
    Platform.LOCK,
    Platform.NUMBER,
    Platform.SELECT,
    Platform.SENSOR,
    Platform.SWITCH,
    Platform.TIME,
    Platform.UPDATE,
]
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)
# How long to wait for a vehicle's departure schedules when removing the entry
DEPARTURE_SCHEDULES_WAIT = 10


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up the Rivian integration."""
    async_setup_services(hass)
    try:
        await async_register_cards(hass)
    except Exception:  # the vehicles still set up without the dashboard cards
        _LOGGER.exception("Couldn't load the Rivian dashboard cards")
    return True


async def async_setup_entry(hass: HomeAssistant, entry: RivianConfigEntry) -> bool:
    """Load the saved entries."""
    _LOGGER.info(
        "Rivian integration is starting under version %s. Please report issues at %s",
        VERSION,
        ISSUE_URL,
    )

    client = get_rivian_api_from_entry(hass, entry)
    try:
        await client.create_csrf_token()
    except Exception as err:
        _LOGGER.error("Could not update Rivian Data: %s", err, exc_info=1)
        await client.close()
        raise ConfigEntryNotReady("Error communicating with API") from err

    coordinator = UserCoordinator(
        hass=hass, config_entry=entry, client=client, include_phones=True
    )
    await coordinator.async_config_entry_first_refresh()

    vehicle_control = entry.options.get(CONF_VEHICLE_CONTROL)

    vehicles = coordinator.get_vehicles()
    if vehicle_control and (
        enrolled := coordinator.get_enrolled_phone_data(entry.options.get("public_key"))
    ):
        for vehicle_id in vehicles:
            if vehicle_id in enrolled[1]:
                vehicles[vehicle_id]["phone_identity_id"] = enrolled[1][vehicle_id]

    vehicle_coordinators: dict[str, VehicleCoordinator] = {}
    for vehicle_id in vehicles:
        coor = VehicleCoordinator(
            hass=hass,
            config_entry=entry,
            client=client,
            vehicle_id=vehicle_id,
            model=vehicles[vehicle_id]["model"],
            supported_features=vehicles[vehicle_id].get("supported_features"),
        )
        # Without data when subscribing failed, until a retry succeeds
        await coor.async_config_entry_first_refresh()
        await coor.charging_coordinator.async_config_entry_first_refresh()
        await coor.drivers_coordinator.async_config_entry_first_refresh()
        vehicle_coordinators[vehicle_id] = coor

    wallbox_coordinator = WallboxCoordinator(
        hass=hass, config_entry=entry, client=client
    )
    await async_load_wallboxes(wallbox_coordinator)

    entry.runtime_data = RivianData(
        api=client,
        vehicles=vehicles,
        user_coordinator=coordinator,
        vehicle_coordinators=vehicle_coordinators,
        wallbox_coordinator=wallbox_coordinator,
    )

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    entry.async_on_unload(entry.add_update_listener(update_listener))

    return True


async def async_load_wallboxes(coordinator: WallboxCoordinator) -> None:
    """Load the account's wallboxes without letting a failure block setup.

    Many accounts have no wallbox. If the wallboxes fail to load, set up the
    vehicles anyway and carry on with no wallboxes until the entry is next
    loaded. A failed login still asks the user to log in again.
    """
    try:
        await coordinator.async_config_entry_first_refresh()
    except ConfigEntryNotReady as err:
        _LOGGER.warning(
            "Could not load Rivian wallboxes, continuing without them: %s",
            err.__cause__ or err,
        )
        coordinator.data = []


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Migrate an old config entry."""
    if entry.version > 1:
        # Downgraded from a future version
        return False

    if entry.minor_version < 2:
        # Sensor states changed from formatted text to lowercase API values,
        # which automations and templates comparing them need updating for
        async_create_issue(
            hass,
            DOMAIN,
            ISSUE_STATE_VALUES_CHANGED,
            is_fixable=True,
            is_persistent=True,
            severity=IssueSeverity.WARNING,
            translation_key=ISSUE_STATE_VALUES_CHANGED,
        )
        hass.config_entries.async_update_entry(entry, minor_version=2)

    return True


async def async_unload_entry(hass: HomeAssistant, entry: RivianConfigEntry) -> bool:
    """Unload a config entry."""
    if not await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        return False

    # Stop the vehicles' background work, such as a precondition cleanup, before
    # closing the client it uses. Home Assistant shuts them down again after this
    # returns, which does nothing more
    data = entry.runtime_data
    for coordinator in data.vehicle_coordinators.values():
        try:
            await coordinator.async_shutdown()
        except Exception:
            # the others still stop, and the client still closes
            _LOGGER.exception("Error stopping vehicle %s", coordinator.vehicle_id)
    await data.api.close()
    return True


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Handle removal of an entry.

    Deletes HA's temporary precondition schedules, which nothing would delete once
    the integration is gone, so they'd precondition again every week, then
    disenrolls the phone.
    """
    client = get_rivian_api_from_entry(hass, entry)
    coordinator = UserCoordinator(
        hass=hass, config_entry=entry, client=client, include_phones=True
    )
    try:
        # The entry is no longer in setup, so first_refresh isn't allowed here
        await coordinator.async_refresh()
        if not coordinator.last_update_success:
            _LOGGER.warning(
                "Unable to fetch user data to clean up; delete any departure "
                "schedules named %s in the Rivian app",
                PRECONDITION_SCHEDULE_NAME,
            )
            return

        async def remove_preconditions(vehicle_id: str) -> None:
            try:
                await _async_remove_preconditions(client, vehicle_id)
            except Exception:
                _LOGGER.exception(
                    "Unable to delete vehicle %s's precondition schedules", vehicle_id
                )

        try:
            # schedule changes need it; disenrolling the phone doesn't
            await client.create_csrf_token()
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning(
                "Unable to delete precondition schedules; delete any named %s in the "
                "Rivian app: %s",
                PRECONDITION_SCHEDULE_NAME,
                type(err).__name__,
            )
        else:
            # at once, as each waits for its vehicle's schedule list
            await asyncio.gather(
                *(
                    remove_preconditions(vehicle_id)
                    for vehicle_id, vehicle in coordinator.get_vehicles().items()
                    if has_departure_schedules(
                        vehicle["model"], vehicle.get("supported_features")
                    )
                )
            )
        if (public_key := entry.options.get("public_key")) and (
            enrolled_data := coordinator.get_enrolled_phone_data(public_key)
        ):
            for identity_id in enrolled_data[1].values():
                await client.disenroll_phone(identity_id=identity_id)
    except Exception as err:  # noqa: BLE001
        _LOGGER.warning("Unable to clean up after removal: %s", err)
    finally:
        await client.close()


async def _async_remove_preconditions(client: Rivian, vehicle_id: str) -> None:
    """Delete a vehicle's temporary precondition schedules."""
    if (schedules := await _async_departure_schedules(client, vehicle_id)) is None:
        _LOGGER.warning(
            "Unable to get vehicle %s's departure schedules; delete any named %s "
            "in the Rivian app",
            vehicle_id,
            PRECONDITION_SCHEDULE_NAME,
        )
        return
    for schedule in schedules:
        if not is_precondition_schedule(schedule):
            continue
        try:
            response = await client.delete_departure_schedule(
                vehicle_id, schedule["id"]
            )
            if not departure_mutation_succeeded(
                await response.json(), "deleteDepartureSchedule"
            ):
                raise ValueError("not deleted")
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning(
                "Unable to delete vehicle %s's precondition schedule; delete it in "
                "the Rivian app: %s",
                vehicle_id,
                type(err).__name__,
            )


async def _async_departure_schedules(
    client: Rivian, vehicle_id: str
) -> list[dict[str, Any]] | None:
    """Return a vehicle's departure schedules, which are only sent by subscription.

    Rivian can send an empty list just before the full one, so like the
    coordinator, an empty list only counts if no other list follows within
    DEPARTURE_EMPTY_LIST_HOLD. Returns None if no list arrived within
    DEPARTURE_SCHEDULES_WAIT, or subscribing failed.
    """
    received: asyncio.Future[list[dict[str, Any]]] = (
        asyncio.get_running_loop().create_future()
    )
    empty = asyncio.Event()

    def on_schedules(data: dict[str, Any]) -> None:
        if (schedules := departure_schedules_from_message(data)) is None:
            return
        if schedules and not received.done():
            received.set_result(schedules)
        elif not schedules:
            empty.set()

    unsubscribe = await client.subscribe_for_departure_schedules(
        vehicle_id, on_schedules
    )
    if not unsubscribe:
        return None
    try:
        async with asyncio.timeout(DEPARTURE_SCHEDULES_WAIT):
            # a full list, or an empty one that nothing follows within the hold
            empty_wait = asyncio.ensure_future(empty.wait())
            try:
                await asyncio.wait(
                    (received, empty_wait), return_when=asyncio.FIRST_COMPLETED
                )
            finally:
                empty_wait.cancel()
        if received.done():
            return received.result()
        try:
            return await asyncio.wait_for(received, DEPARTURE_EMPTY_LIST_HOLD)
        except TimeoutError:
            return []
    except TimeoutError:
        return None
    finally:
        await unsubscribe()


async def update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Handle options update."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_remove_config_entry_device(
    hass: HomeAssistant, config_entry: RivianConfigEntry, device_entry: DeviceEntry
) -> bool:
    """Remove a config entry from a device."""
    data = config_entry.runtime_data
    vehicles = data.user_coordinator.get_vehicles().keys()
    wallboxes = {x["wallboxId"] for x in data.wallbox_coordinator.data}

    return not any(
        identifier
        for identifier in device_entry.identifiers
        if identifier[0] == DOMAIN and identifier[1] in vehicles | wallboxes
    )
