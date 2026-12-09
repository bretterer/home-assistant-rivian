"""Rivian (Unofficial)"""

from __future__ import annotations

import asyncio
from functools import partial
import logging
from typing import Any, Final

from rivian import Rivian

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import config_validation as cv, device_registry as dr
from homeassistant.helpers.device_registry import (
    CONNECTION_NETWORK_MAC,
    DeviceEntry,
    format_mac,
)
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.issue_registry import IssueSeverity, async_create_issue
from homeassistant.helpers.typing import ConfigType

from .button import BUTTONS
from .climate import CLIMATE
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
    DriverKeyCoordinator,
    RivianConfigEntry,
    RivianData,
    UserCoordinator,
    VehicleCoordinator,
    WallboxCoordinator,
    is_precondition_schedule,
)
from .cover import COVERS
from .frontend import async_register_cards
from .helpers import (
    KEY_UNPAIRED,
    async_remove_unprovided_entities,
    departure_mutation_succeeded,
    departure_schedules_from_message,
    get_rivian_api_from_entry,
    has_departure_schedules,
    has_vehicle_control,
)
from .lock import LOCKS
from .number import NUMBERS
from .pairing import (
    UNCONFIRMED_POLL_INTERVAL,
    async_forget_bond,
    async_update_pair_issue,
    bond_poll_remaining,
)
from .saved_state import SavedVehicleState, async_remove_saved_state
from .select import SELECTS
from .services import async_setup_services
from .switch import SWITCHES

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
# The description keys of the vehicle controls, which need Home Assistant's
# paired phone key, by platform
CONTROL_KEYS: Final[dict[str, set[str]]] = {
    Platform.BUTTON: {d.key for descriptions in BUTTONS.values() for d in descriptions},
    Platform.CLIMATE: {CLIMATE.key},
    Platform.COVER: {d.key for descriptions in COVERS.values() for d in descriptions},
    Platform.LOCK: {d.key for d in LOCKS},
    Platform.NUMBER: {d.key for d in NUMBERS},
    Platform.SELECT: {d.key for descriptions in SELECTS.values() for d in descriptions},
    Platform.SWITCH: {d.key for d in SWITCHES},
}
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

    saved_state = SavedVehicleState(hass, entry.entry_id)
    await saved_state.async_load()
    # vehicles no longer on the account
    saved_state.async_keep_only(vehicles)
    # Saved now, rather than after the delay, when unloading or if setup fails
    # from here, so a pending save can't recreate the file once it's removed
    entry.async_on_unload(saved_state.async_save)

    vehicle_coordinators: dict[str, VehicleCoordinator] = {}
    for vehicle_id in vehicles:
        coor = VehicleCoordinator(
            hass=hass,
            config_entry=entry,
            client=client,
            vehicle_id=vehicle_id,
            model=vehicles[vehicle_id]["model"],
            supported_features=vehicles[vehicle_id].get("supported_features"),
            saved_state=saved_state,
        )
        # Without data when subscribing failed, until a retry succeeds
        await coor.async_config_entry_first_refresh()
        await coor.charging_coordinator.async_config_entry_first_refresh()
        await coor.drivers_coordinator.async_config_entry_first_refresh()
        vehicle_coordinators[vehicle_id] = coor
        # the Wi-Fi MAC comes with Parallax, often after the entities are set up
        entry.async_on_unload(
            coor.async_add_listener(
                partial(_async_link_mac, hass, entry, coor, vehicles[vehicle_id]["vin"])
            )
        )

    wallbox_coordinator = WallboxCoordinator(
        hass=hass, config_entry=entry, client=client
    )
    await async_load_wallboxes(wallbox_coordinator)

    # ask to pair with each vehicle that has Home Assistant's key but isn't paired
    for vehicle_id, vehicle in vehicles.items():
        drivers = vehicle_coordinators[vehicle_id].drivers_coordinator
        identity_id = vehicle.get("phone_identity_id")
        device = drivers.get_device_details(identity_id)
        # an enrolled key Rivian doesn't list yet isn't paired either
        unpaired = bool(identity_id) and not (device and device["isPaired"])
        # no vehicle controls until the key is paired
        vehicle[KEY_UNPAIRED] = unpaired
        remaining = bond_poll_remaining(hass, vehicle_id) if unpaired else 0
        async_update_pair_issue(
            hass, entry, vehicle_id, vehicle["name"], unpaired, bool(remaining)
        )
        if not unpaired:
            async_forget_bond(hass, vehicle_id)
        elif remaining:
            # Just bonded: Rivian can take minutes to show it, so check often
            drivers.async_set_poll_interval(UNCONFIRMED_POLL_INTERVAL)
            entry.async_on_unload(
                async_call_later(
                    hass,
                    remaining,
                    partial(
                        _async_stop_unconfirmed_polling,
                        hass,
                        entry,
                        drivers,
                        vehicle["name"],
                    ),
                )
            )
        if unpaired:
            # Rivian can confirm a pairing after the flow has ended, so reload
            # once it does, for the vehicle controls
            entry.async_on_unload(
                drivers.async_add_listener(
                    partial(
                        _async_reload_when_paired, hass, entry, drivers, identity_id
                    )
                )
            )

    entry.runtime_data = RivianData(
        api=client,
        vehicles=vehicles,
        user_coordinator=coordinator,
        vehicle_coordinators=vehicle_coordinators,
        wallbox_coordinator=wallbox_coordinator,
        saved_state=saved_state,
    )

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    # remove the controls of vehicles without Home Assistant's paired key
    for vehicle_id, vehicle in vehicles.items():
        if not has_vehicle_control(vehicle):
            async_remove_unprovided_entities(
                hass, entry, vehicle_id, vehicle["vin"], CONTROL_KEYS
            )

    entry.async_on_unload(entry.add_update_listener(update_listener))

    return True


@callback
def _async_link_mac(
    hass: HomeAssistant,
    entry: RivianConfigEntry,
    coordinator: VehicleCoordinator,
    vin: str,
) -> None:
    """Link the vehicle's device by its Wi-Fi MAC once it's known.

    The entities add it when it's known at setup; this adds one that came later.
    """
    if not (mac := coordinator.get("wifiMacAddress")):
        return
    connection = (CONNECTION_NETWORK_MAC, format_mac(mac))
    registry = dr.async_get(hass)
    if (
        device := registry.async_get_device_by_identifier((DOMAIN, vin), entry.entry_id)
    ) and connection not in device.connections:
        registry.async_update_device(device.id, merge_connections={connection})


@callback
def _async_reload_when_paired(
    hass: HomeAssistant,
    entry: RivianConfigEntry,
    drivers: DriverKeyCoordinator,
    identity_id: str,
) -> None:
    """Reload the entry once Rivian shows its unpaired key as paired."""
    if (device := drivers.get_device_details(identity_id)) and device["isPaired"]:
        _LOGGER.debug("Rivian now shows the key as paired, reloading")
        hass.config_entries.async_schedule_reload(entry.entry_id)


@callback
def _async_stop_unconfirmed_polling(
    hass: HomeAssistant,
    entry: RivianConfigEntry,
    drivers: DriverKeyCoordinator,
    vehicle_name: str,
    _now: Any,
) -> None:
    """Go back to the usual polling once Rivian still hasn't shown the bond.

    The repair issue goes back to asking to pair, as the bond may not have taken.
    """
    if remaining := bond_poll_remaining(hass, drivers.vehicle_id):
        # Paired again since, so keep checking often until that bond's time is up
        entry.async_on_unload(
            async_call_later(
                hass,
                remaining,
                partial(
                    _async_stop_unconfirmed_polling, hass, entry, drivers, vehicle_name
                ),
            )
        )
        return
    _LOGGER.debug("Rivian still doesn't show the key as paired, checking less often")
    async_forget_bond(hass, drivers.vehicle_id)
    drivers.async_set_poll_interval(None)
    async_update_pair_issue(hass, entry, drivers.vehicle_id, vehicle_name, True)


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

    Cleans up at Rivian first, then deletes the saved vehicle state, so the
    local file never stands in the way of the vehicle-side cleanup.
    """
    try:
        await _async_remove_from_rivian(hass, entry)
    finally:
        try:
            await async_remove_saved_state(hass, entry.entry_id)
        except OSError as err:
            _LOGGER.warning(
                "Unable to delete entry %s's saved vehicle state: %s",
                entry.entry_id,
                err,
            )


async def _async_remove_from_rivian(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Undo what the entry set up at Rivian.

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
                "schedules named %s in the Rivian app%s",
                PRECONDITION_SCHEDULE_NAME,
                # its phone key isn't removed either
                ", and remove Home Assistant's phone key in the vehicle or the "
                "Rivian app"
                if entry.options.get("public_key")
                else "",
            )
            return

        async def remove_preconditions(vehicle_id: str) -> None:
            try:
                await _async_remove_preconditions(client, vehicle_id)
            except Exception:
                _LOGGER.exception(
                    "Unable to delete vehicle %s's precondition schedules; delete any "
                    "named %s in the Rivian app",
                    vehicle_id,
                    PRECONDITION_SCHEDULE_NAME,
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
        for vehicle_id in coordinator.get_vehicles():
            async_update_pair_issue(hass, entry, vehicle_id, "", False)
        if (public_key := entry.options.get("public_key")) and (
            enrolled_data := coordinator.get_enrolled_phone_data(public_key)
        ):
            names = {
                vehicle_id: vehicle.get("name")
                for vehicle_id, vehicle in coordinator.get_vehicles().items()
            }
            # each on its own, so one failing doesn't leave the others' keys
            for vehicle_id, identity_id in enrolled_data[1].items():
                try:
                    removed = await client.disenroll_phone(identity_id=identity_id)
                except Exception as err:  # noqa: BLE001
                    _LOGGER.debug("Disenrolling failed: %s", err)
                    removed = False
                if not removed:
                    _LOGGER.warning(
                        "Unable to remove Home Assistant's phone key from %s; "
                        "remove it in the vehicle or the Rivian app",
                        names.get(vehicle_id) or vehicle_id,
                    )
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
    # None once subscribing fails
    received: asyncio.Future[list[dict[str, Any]] | None] = (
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

    def on_error(_data: dict[str, Any]) -> None:
        # Rivian refused the subscription, so no list is coming
        if not received.done():
            received.set_result(None)

    unsubscribe = await client.subscribe_for_departure_schedules(
        vehicle_id, on_schedules, on_error=on_error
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
    if not hasattr(config_entry, "runtime_data"):
        # not loaded, so whether the device is still in use isn't known
        return False
    data = config_entry.runtime_data
    vehicles = data.user_coordinator.get_vehicles().keys()
    wallboxes = {x["wallboxId"] for x in data.wallbox_coordinator.data}

    ids = {
        identifier[1]
        for identifier in device_entry.identifiers
        if identifier[0] == DOMAIN
    }
    if ids & (vehicles | wallboxes):
        return False
    if data.saved_state:
        # a vehicle no longer on the account
        data.saved_state.async_forget(ids)
    return True
