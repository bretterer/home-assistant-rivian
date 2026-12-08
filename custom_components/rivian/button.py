"""Support for Rivian button entities."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import contextlib
import logging
import platform
from typing import Final

from bleak import BleakClient, BLEDevice
from bleak_retry_connector import establish_connection
from home_assistant_bluetooth import BluetoothServiceInfoBleak
from rivian import VehicleCommand
import rivian.ble as rivian_ble

from homeassistant.components import bluetooth
from homeassistant.components.bluetooth import BluetoothScanningMode
from homeassistant.components.button import (
    DOMAIN as BUTTON_DOMAIN,
    ButtonEntity,
    ButtonEntityDescription,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, HomeAssistantError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import RivianConfigEntry
from .data_classes import RivianButtonEntityDescription
from .entity import RivianVehicleControlEntity, RivianVehicleEntity
from .helpers import async_remove_stale_entities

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
                coordinator.get("closureTailgateClosed") != "open"
            ),
            press_fn=lambda coordinator: coordinator.send_vehicle_command(
                command=VehicleCommand.OPEN_LIFTGATE_UNLATCH_TAILGATE
            ),
        ),
    ),
}


# Sent to Gen 2 R1s and R2s in place of a phone's device model
PAIRING_DEVICE_MODEL: Final = "Home Assistant"


# Rivian's Bluetooth company ID, under which each of the vehicle's radios
# ("sensors") advertises its role
RIVIAN_MANUFACTURER_ID: Final = 2369
SENSOR_LOCATIONS: Final = ("none", "exterior", "interior")
SENSOR_ROLES: Final = ("none", "primary", "secondary")


def decode_sensor(
    service_info: BluetoothServiceInfoBleak,
) -> tuple[str, str, int | None] | None:
    """Return the role, location and node ID of the radio that advertised.

    The first byte's top bit marks the compact layout: then bit 6 is set for the
    primary radio, bits 4-5 give its location (0 exterior, 1 interior) and bits
    0-3 its node ID. Otherwise the first three bytes give location, role and node.
    None if the advertisement has no Rivian manufacturer data.
    """
    if not (data := service_info.manufacturer_data.get(RIVIAN_MANUFACTURER_ID)):
        return None
    if data[0] & 0x80:
        return (
            "primary" if data[0] & 0x40 else "secondary",
            {0: "exterior", 1: "interior"}.get((data[0] >> 4) & 3, "none"),
            data[0] & 0x0F,
        )
    return (
        SENSOR_ROLES[data[1]] if len(data) > 1 and data[1] < 3 else "none",
        SENSOR_LOCATIONS[data[0]] if data[0] < 3 else "none",
        data[2] if len(data) > 2 else None,
    )


def describe_sensor(service_info: BluetoothServiceInfoBleak) -> str:
    """Describe which of the vehicle's radios sent an advertisement."""
    if (sensor := decode_sensor(service_info)) is None:
        return "no Rivian manufacturer data"
    role, location, node = sensor
    data = service_info.manufacturer_data[RIVIAN_MANUFACTURER_ID]
    return f"{role} {location} radio, node {node} ({data.hex()})"


def is_phone_key_advertisement(
    service_info: BluetoothServiceInfoBleak, service_uuid: str
) -> bool:
    """Return whether an advertisement may be a vehicle to pair with.

    Gen 1 R1s advertise the "Rivian Phone Key" name while in Set Up. Gen 2 R1s
    and R2s advertise no name, only their vehicle service UUID (`service_uuid`),
    and from several radios. Only the primary one bonds; the others reject
    pairing, so an advertisement from one of them is skipped. One without the
    radio's role is still taken.
    """
    if service_info.advertisement.local_name == rivian_ble.DEVICE_LOCAL_NAME:
        return True
    return service_uuid in service_info.service_uuids and (
        (sensor := decode_sensor(service_info)) is None or sensor[0] == "primary"
    )


def log_matching_advertisements(hass: HomeAssistant, service_uuid: str) -> None:
    """Log every recent advertisement from the vehicle, from each of its radios."""
    now = bluetooth.MONOTONIC_TIME()
    for service_info in bluetooth.async_discovered_service_info(hass, connectable=True):
        if (
            service_info.advertisement.local_name == rivian_ble.DEVICE_LOCAL_NAME
            or service_uuid in service_info.service_uuids
        ):
            _LOGGER.debug(
                "Advertising: %s (RSSI: %s, %.0f s ago, source: %s): %s",
                service_info.address,
                service_info.rssi,
                now - service_info.time,
                service_info.source,
                describe_sensor(service_info),
            )


def is_local_bluez_device(device: BLEDevice) -> bool:
    """Return whether a local BlueZ adapter found the device.

    Only then can BlueZ be set to pairable. A device found by a local adapter
    carries BlueZ's properties in its details; one found by a Bluetooth proxy
    carries only the proxy's source and the address type.
    """
    return isinstance(details := device.details, dict) and "props" in details


# Older ESPHome versions never answer an unpair request
PROXY_UNPAIR_TIMEOUT: Final = 5
# Each connect attempt can wait 20 seconds for the vehicle, and pairing reports a
# vehicle it can't reach anyway, so the bond removal tries only once
PROXY_UNPAIR_CONNECT_ATTEMPTS: Final = 1


async def async_forget_proxy_bond(device: BLEDevice) -> None:
    """Make the Bluetooth proxy that found the vehicle forget its bond with it.

    A proxy keeps the bond from an earlier pairing. Once that key is removed from
    the vehicle, the vehicle no longer has the bond, and pairing through the proxy
    fails until the proxy forgets it too. The bond is removed while connected, as
    the proxy may only match the vehicle's changing address to it then. Having no
    bond to remove is fine.
    """
    client: BleakClient | None = None
    try:
        client = await establish_connection(
            BleakClient,
            device,
            device.name or device.address,
            max_attempts=PROXY_UNPAIR_CONNECT_ATTEMPTS,
        )
        async with asyncio.timeout(PROXY_UNPAIR_TIMEOUT):
            await client.unpair()
    except Exception as ex:  # noqa: BLE001
        _LOGGER.debug("No earlier bond with %s removed: %r", device, ex)
    else:
        _LOGGER.debug("Removed an earlier bond with %s", device)
    finally:
        if client is not None:
            with contextlib.suppress(Exception):
                await client.disconnect()


# How long to look for a vehicle in Set Up, and how recent its advertisement must be.
# Home Assistant replays the last advertisement it stored, however old, and Gen 2
# R1s and R2s change their address, so an old one can point at an address the
# vehicle no longer uses.
PAIRING_SEARCH_TIMEOUT: Final = 30
VEHICLE_ADVERTISEMENT_MAX_AGE: Final = 10
# Home Assistant doesn't pass on a repeat of an identical advertisement, so the
# search also checks its latest advertisements this often
PAIRING_SEARCH_POLL_INTERVAL: Final = 1


async def async_wait_for_vehicle(
    hass: HomeAssistant,
    accept: Callable[[BluetoothServiceInfoBleak], bool],
    timeout: float = PAIRING_SEARCH_TIMEOUT,
) -> BluetoothServiceInfoBleak:
    """Return the first recent connectable advertisement that `accept` takes.

    Raises TimeoutError if none arrives within `timeout` seconds.
    """
    found: asyncio.Future[BluetoothServiceInfoBleak] = hass.loop.create_future()

    def _check(service_info: BluetoothServiceInfoBleak) -> None:
        if (
            not found.done()
            and bluetooth.MONOTONIC_TIME() - service_info.time
            <= VEHICLE_ADVERTISEMENT_MAX_AGE
            and accept(service_info)
        ):
            found.set_result(service_info)

    unregister = bluetooth.async_register_callback(
        hass,
        lambda service_info, _change: _check(service_info),
        {"connectable": True},
        BluetoothScanningMode.ACTIVE,
    )
    active_scan = hass.async_create_task(
        bluetooth.async_request_active_scan(hass, timeout)
    )
    try:
        async with asyncio.timeout(timeout):
            while not found.done():
                for service_info in bluetooth.async_discovered_service_info(
                    hass, connectable=True
                ):
                    _check(service_info)
                if not found.done():
                    await asyncio.wait({found}, timeout=PAIRING_SEARCH_POLL_INTERVAL)
            return found.result()
    finally:
        unregister()
        active_scan.cancel()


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
        if vehicle.get("phone_identity_id")
        for feature, descriptions in BUTTONS.items()
        if feature is None or feature in (vehicle.get("supported_features", []))
        for description in descriptions
    ]
    entities.extend(
        RivianPairPhoneButtonEntity(
            coordinators[vehicle_id],
            entry,
            ButtonEntityDescription(
                key="pair",
                translation_key="pair",
                entity_category=EntityCategory.CONFIG,
            ),
            vehicle,
        )
        for vehicle_id, vehicle in vehicles.items()
        if (
            device := coordinators[vehicle_id].drivers_coordinator.get_device_details(
                vehicle.get("phone_identity_id")
            )
        )
        and not device["isPaired"]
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


class RivianPairPhoneButtonEntity(RivianVehicleControlEntity, ButtonEntity):
    """Representation of a Rivian pair phone button entity."""

    _pairing: bool = False

    async def async_press(self) -> None:
        """Press the button."""
        if self._pairing:
            raise HomeAssistantError(
                "Either a pairing process is currently under way or pairing is already complete. Please try again later"
            )

        self._pairing = True

        data = self.coordinator.config_entry.runtime_data
        vehicle = data.vehicles[self.coordinator.vehicle_id]
        phone_info = data.user_coordinator.get_enrolled_phone_data(
            self._config_entry.options.get("public_key")
        )

        rivian_phone_keys = set()
        service_uuid = rivian_ble.vehicle_service_uuid(vehicle["vas_id"])

        def _process_more_advertisements(
            service_info: BluetoothServiceInfoBleak,
        ) -> bool:
            if service_info.address in rivian_phone_keys or (
                not is_phone_key_advertisement(service_info, service_uuid)
            ):
                return False
            _LOGGER.debug("Found %s (RSSI: %s)", service_info.device, service_info.rssi)
            rivian_phone_keys.add(service_info.address)
            return True

        async def _find_phone_key() -> tuple[BLEDevice, bool] | None:
            _LOGGER.debug(
                "Searching for %s or a vehicle advertising %s",
                rivian_ble.DEVICE_LOCAL_NAME,
                service_uuid,
            )
            try:
                # matched in _process_more_advertisements: Gen 1 R1s by name,
                # Gen 2 R1s and R2s by service UUID
                service_info = await async_wait_for_vehicle(
                    self.hass, _process_more_advertisements
                )
                log_matching_advertisements(self.hass, service_uuid)
                return (
                    service_info.device,
                    service_uuid in service_info.service_uuids,
                )
            except Exception as ex:  # noqa: BLE001
                _LOGGER.error(
                    "No vehicle in Set Up for this key found%s",
                    ("" if isinstance(ex, asyncio.TimeoutError) else f": {ex}"),
                )
                return None

        while search_result := await _find_phone_key():
            if not is_local_bluez_device(search_result[0]):
                await async_forget_proxy_bond(search_result[0])
            elif platform.system() == "Linux":
                _LOGGER.debug("Making sure BT controller can be paired")
                if not await rivian_ble.set_bluez_pairable(search_result[0]):
                    _LOGGER.warning(
                        "Couldn't set BT controller to pairable, phone pairing may fail"
                    )
            if await rivian_ble.pair_phone(
                search_result[0],
                phone_info[0],
                vehicle["vas_id"],
                vehicle["public_key"],
                self._config_entry.options.get("private_key"),
                device_model=PAIRING_DEVICE_MODEL,
            ):
                _LOGGER.debug("Querying API to validate vehicle pairing was successful")
                await asyncio.sleep(10)
                await (coor := self.coordinator.drivers_coordinator).async_refresh()
                if (
                    device := coor.get_device_details(phone_info[1].get(vehicle["id"]))
                ) and device["isPaired"]:
                    _LOGGER.debug("Success, pairing is now complete")
                    self._available = False
                    self.async_write_ha_state()
                    return
                _LOGGER.warning(
                    "Unable to validate pairing was successful. "
                    "If the vehicle shows that your phone key is ready, then vehicle controls will be enabled shortly. "
                    "You may also manually reload the integration to force a refresh. "
                    "Otherwise, you will need to try the pairing process again."
                )
                self._pairing = False
                return
            if search_result[1]:
                # we found the appropriate key but pairing didn't work, so no need to continue
                if is_local_bluez_device(search_result[0]):
                    _LOGGER.warning(
                        "Couldn't pair with the vehicle. Gen 2 R1s and R2s can't pair "
                        "through a Bluetooth adapter on the Home Assistant machine; "
                        "use an ESPHome Bluetooth proxy near the vehicle instead"
                    )
                else:
                    _LOGGER.warning(
                        "Couldn't pair with the vehicle through the Bluetooth proxy. "
                        "Make sure the vehicle is still in Set Up for this key and "
                        "press Pair again. If it keeps failing, make sure the proxy "
                        "runs a current ESPHome version and is near the vehicle"
                    )
                break

        _LOGGER.debug("Unable to complete pairing")
        self._pairing = False

    def _handle_driver_update(self) -> None:
        """Handle driver update."""
        # This is purposefully blank to keep from disabling the entity pending BLE pairing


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
