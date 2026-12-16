"""Pair Home Assistant's phone key with a vehicle over Bluetooth.

The vehicle must be in Set up for the key, which the user selects in the vehicle.
The config entry's options flow and the "pair" repair issue run
`async_pair_vehicle` as a progress task, so closing the dialog cancels it.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
import contextlib
from dataclasses import dataclass
from enum import StrEnum
import logging
import platform
import time
from typing import TYPE_CHECKING, Any, Final

from bleak import BleakClient, BLEDevice
from bleak_retry_connector import establish_connection
from home_assistant_bluetooth import BluetoothServiceInfoBleak
import rivian.ble as rivian_ble

from homeassistant.components import bluetooth
from homeassistant.components.bluetooth import BluetoothScanningMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir

from .const import DOMAIN, ISSUE_PAIR_UNCONFIRMED, ISSUE_PAIR_VEHICLE
from .coordinator import DriverKeyCoordinator
from .helpers import get_rivian_api_from_entry

if TYPE_CHECKING:
    from .coordinator import UserCoordinator

_LOGGER = logging.getLogger(__name__)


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

    Gen 1 R1s advertise the "Rivian Phone Key" name while in Set up. Gen 2 R1s
    and R2s advertise no name, only their vehicle service UUID (`service_uuid`),
    and from several radios. Only the primary one bonds; the secondary ones
    reject pairing, so an advertisement from one of them is skipped. One without
    the radio's role is still taken.
    """
    if service_info.advertisement.local_name == rivian_ble.DEVICE_LOCAL_NAME:
        return True
    return service_uuid in service_info.service_uuids and (
        (sensor := decode_sensor(service_info)) is None or sensor[0] != "secondary"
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


# How long to look for a vehicle in Set up, and how recent its advertisement must be.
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


# A connection attempt waits up to 20 seconds, and the vehicle can change its address
# meanwhile: pairing looks for it again up to this many times
VEHICLE_ADDRESS_FOLLOWS: Final = 2


def is_primary_radio(service_info: BluetoothServiceInfoBleak) -> bool:
    """Return whether a Rivian vehicle's primary radio sent the advertisement."""
    sensor = decode_sensor(service_info)
    return sensor is not None and sensor[0] == "primary"


def primary_radio_addresses(hass: HomeAssistant) -> set[str]:
    """Return the addresses of the Rivian primary radios Home Assistant has heard."""
    return {
        info.address
        for info in bluetooth.async_discovered_service_info(hass, connectable=True)
        if is_primary_radio(info)
    }


async def async_pair_unless_moved(
    hass: HomeAssistant, known: set[str], pairing: Coroutine[Any, Any, bool]
) -> bool | str:
    """Return whether `pairing` paired, or the new address if a vehicle moved.

    A move is a primary radio at an address not in `known`. A proxy hears it between
    connection attempts, without the vehicle's service UUID, so the caller's search
    checks it is this vehicle. Cancelling it cancels `pairing`.
    """
    moved: asyncio.Future[str] = hass.loop.create_future()

    def _check(
        info: BluetoothServiceInfoBleak, _change: bluetooth.BluetoothChange
    ) -> None:
        if not moved.done() and info.address not in known and is_primary_radio(info):
            moved.set_result(info.address)

    unregister = bluetooth.async_register_callback(
        hass,
        _check,
        {"connectable": True, "manufacturer_id": RIVIAN_MANUFACTURER_ID},
        BluetoothScanningMode.ACTIVE,
    )
    task = hass.async_create_task(pairing)
    try:
        await asyncio.wait({task, moved}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        unregister()
        if not task.done():
            task.cancel()
            await asyncio.wait({task})
    if not task.cancelled():
        return task.result()
    if moved.done():
        return moved.result()
    raise asyncio.CancelledError


class PairingResult(StrEnum):
    """How an attempt to pair with a vehicle ended."""

    PAIRED = "paired"
    # no vehicle in Set up for the key was found
    NOT_FOUND = "not_found"
    # found the vehicle, but pairing with it failed
    FAILED = "failed"
    # a Gen 2 R1 or R2 found by a Bluetooth adapter on the Home Assistant machine,
    # which can't pair with one
    LOCAL_ADAPTER = "local_adapter"
    # another attempt to pair with this vehicle is running
    IN_PROGRESS = "in_progress"
    # paired, but Rivian doesn't show the key as paired yet
    UNCONFIRMED = "unconfirmed"


# vehicles being paired with, so two flows can't pair with the same one at once
_PAIRING: set[str] = set()


# Reports what pairing is doing: a status to show and the share of the work done
StatusCallback = Callable[[str, float], None]


def _no_status(status: str, progress: float) -> None:
    """Ignore pairing status."""


async def async_pair_vehicle(
    hass: HomeAssistant,
    vehicle_id: str,
    vas_vehicle_id: str,
    vehicle_public_key: str,
    phone_id: str,
    private_key: str,
    on_status: StatusCallback = _no_status,
) -> PairingResult:
    """Find the vehicle in Set up for the phone key and pair with it.

    Cancelling it stops the search or pairing and disconnects from the vehicle.
    """
    if vehicle_id in _PAIRING:
        return PairingResult.IN_PROGRESS
    _PAIRING.add(vehicle_id)
    try:
        result = await _async_pair_vehicle(
            hass, vas_vehicle_id, vehicle_public_key, phone_id, private_key, on_status
        )
    finally:
        _PAIRING.discard(vehicle_id)
    if result is PairingResult.PAIRED:
        async_mark_bonded(hass, vehicle_id)
    return result


async def _async_pair_vehicle(
    hass: HomeAssistant,
    vas_vehicle_id: str,
    vehicle_public_key: str,
    phone_id: str,
    private_key: str,
    on_status: StatusCallback,
) -> PairingResult:
    """Pair with the vehicle, trying each Gen 1 R1 in Set up until one pairs."""
    service_uuid = rivian_ble.vehicle_service_uuid(vas_vehicle_id)
    tried: set[str] = set()

    def _accept(service_info: BluetoothServiceInfoBleak) -> bool:
        # the address the vehicle moved away from is back if it advertises again,
        # as when another vehicle's radio was the one that moved
        retried = service_info.address == moved_from and service_info.time > moved_at
        if (
            service_info.address in tried and not retried
        ) or not is_phone_key_advertisement(service_info, service_uuid):
            return False
        _LOGGER.debug("Found %s (RSSI: %s)", service_info.device, service_info.rssi)
        tried.add(service_info.address)
        return True

    def _pair(device: BLEDevice) -> Coroutine[Any, Any, bool]:
        return rivian_ble.pair_phone(
            device,
            phone_id,
            vas_vehicle_id,
            vehicle_public_key,
            private_key,
            device_model=PAIRING_DEVICE_MODEL,
        )

    result = PairingResult.NOT_FOUND
    follows = 0
    moved_from: str | None = None
    moved_at = 0.0
    while True:
        if not moved_from:
            on_status("Looking for the vehicle in Set up…", 0.1)
        _LOGGER.debug(
            "Searching for %s or a vehicle advertising %s",
            rivian_ble.DEVICE_LOCAL_NAME,
            service_uuid,
        )
        # a primary radio first heard after this, other than the vehicle's, is the
        # vehicle moving to a new address
        heard = primary_radio_addresses(hass)
        try:
            # Gen 1 R1s match by name, Gen 2 R1s and R2s by service UUID
            service_info = await async_wait_for_vehicle(hass, _accept)
        except TimeoutError:
            _LOGGER.debug("No vehicle in Set up for this key found")
            return result
        moved_from = None
        log_matching_advertisements(hass, service_uuid)
        device = service_info.device
        # a Gen 2 R1 or R2, matched by its service UUID; any other match is a
        # Gen 1 R1 in Set up, which may be another vehicle. A Gen 1 R1 in Set
        # up also advertises the service UUID, along with its name.
        this_vehicle = service_uuid in service_info.service_uuids
        gen1 = service_info.advertisement.local_name == rivian_ble.DEVICE_LOCAL_NAME
        watch = this_vehicle and not gen1 and follows < VEHICLE_ADDRESS_FOLLOWS
        if not is_local_bluez_device(device):
            on_status(
                f"Found the vehicle (signal {service_info.rssi} dBm). Clearing an "
                "earlier pairing from the Bluetooth proxy…",
                0.3,
            )
            await async_forget_proxy_bond(device)
        elif platform.system() == "Linux":
            _LOGGER.debug("Making sure BT controller can be paired")
            if not await rivian_ble.set_bluez_pairable(device):
                _LOGGER.warning(
                    "Couldn't set BT controller to pairable, phone pairing may fail"
                )
        on_status("Connecting to the vehicle and pairing…", 0.5)
        if watch:
            paired = await async_pair_unless_moved(
                hass, heard | {device.address}, _pair(device)
            )
            if isinstance(paired, str):
                follows += 1
                result = PairingResult.FAILED
                moved_from = device.address
                moved_at = bluetooth.MONOTONIC_TIME()
                _LOGGER.debug(
                    "%s appeared while connecting to %s; looking for the vehicle again",
                    paired,
                    moved_from,
                )
                on_status("The vehicle changed address, looking for it again…", 0.4)
                continue
        else:
            paired = await _pair(device)
        if paired:
            return PairingResult.PAIRED
        if this_vehicle:
            return (
                PairingResult.LOCAL_ADAPTER
                if is_local_bluez_device(device) and not gen1
                else PairingResult.FAILED
            )
        result = PairingResult.FAILED


@dataclass(frozen=True)
class PairTarget:
    """A vehicle with Home Assistant's phone key enrolled, to pair with."""

    vehicle_id: str
    name: str
    vas_vehicle_id: str
    vehicle_public_key: str
    phone_id: str
    identity_id: str


def get_pair_target(
    user: UserCoordinator, public_key: str | None, vehicle_id: str
) -> PairTarget | None:
    """Return the vehicle to pair with, if Home Assistant's key is enrolled to it."""
    if not public_key or not (enrolled := user.get_enrolled_phone_data(public_key)):
        return None
    phone_id, identities = enrolled
    vehicle = user.get_vehicles().get(vehicle_id)
    if not vehicle or vehicle_id not in identities:
        return None
    return PairTarget(
        vehicle_id=vehicle_id,
        name=vehicle["name"],
        vas_vehicle_id=vehicle["vas_id"],
        vehicle_public_key=vehicle["public_key"],
        phone_id=phone_id,
        identity_id=identities[vehicle_id],
    )


# Rivian can take minutes to show a key as paired once the vehicle has bonded with
# it, so check the key this often for a while after a bond, until it's confirmed
UNCONFIRMED_POLL_INTERVAL: Final = 60
UNCONFIRMED_POLL_DURATION: Final = 30 * 60
# When each vehicle last bonded with Home Assistant's key (monotonic seconds)
DATA_BONDED: Final = f"{DOMAIN}_bonded"


def async_mark_bonded(hass: HomeAssistant, vehicle_id: str) -> None:
    """Note that the vehicle has just bonded with Home Assistant's key."""
    hass.data.setdefault(DATA_BONDED, {})[vehicle_id] = time.monotonic()


def bond_poll_remaining(hass: HomeAssistant, vehicle_id: str) -> float:
    """Return how much longer to check often for the vehicle's key, in seconds."""
    if (bonded := hass.data.get(DATA_BONDED, {}).get(vehicle_id)) is None:
        return 0
    return max(0.0, bonded + UNCONFIRMED_POLL_DURATION - time.monotonic())


def async_forget_bond(hass: HomeAssistant, vehicle_id: str) -> None:
    """Stop checking often for the vehicle's key."""
    hass.data.get(DATA_BONDED, {}).pop(vehicle_id, None)


# How long Rivian takes to show a key as paired once the vehicle has paired with it
# can take over 30 seconds, so check this often until the timeout
PAIRING_CONFIRM_INTERVAL: Final = 5
PAIRING_CONFIRM_TIMEOUT: Final = 60


async def async_is_key_paired(
    hass: HomeAssistant, entry: ConfigEntry, vehicle_id: str, identity_id: str
) -> bool | None:
    """Return whether Rivian shows the key as paired, or None if not enrolled."""
    api = get_rivian_api_from_entry(hass, entry)
    try:
        # without the entry, which would keep each one until it unloads
        drivers = DriverKeyCoordinator(hass, None, api, vehicle_id)  # type: ignore[arg-type]
        await drivers.async_refresh()
        if not (device := drivers.get_device_details(identity_id)):
            return None
        return bool(device["isPaired"])
    finally:
        await api.close()


async def async_pair_and_confirm(
    hass: HomeAssistant,
    entry: ConfigEntry,
    target: PairTarget,
    on_status: StatusCallback = _no_status,
) -> PairingResult:
    """Pair with the vehicle, then check that Rivian shows the key as paired."""
    result = await async_pair_vehicle(
        hass,
        target.vehicle_id,
        target.vas_vehicle_id,
        target.vehicle_public_key,
        target.phone_id,
        entry.options["private_key"],
        on_status,
    )
    if result is not PairingResult.PAIRED:
        return result
    # say it's waiting for Rivian now, in case the dialog is closed before then
    async_update_pair_issue(
        hass, entry, target.vehicle_id, target.name, True, unconfirmed=True
    )
    try:
        return await async_confirm_paired(hass, entry, target, on_status)
    except asyncio.CancelledError:
        # closed before Rivian confirmed: reload, which keeps checking with
        # Rivian and adds the vehicle controls once it confirms
        _LOGGER.debug("Closed before Rivian confirmed the key for %s", target.name)
        hass.config_entries.async_schedule_reload(entry.entry_id)
        raise


async def async_confirm_paired(
    hass: HomeAssistant,
    entry: ConfigEntry,
    target: PairTarget,
    on_status: StatusCallback = _no_status,
) -> PairingResult:
    """Wait for Rivian to show the key as paired, checking every few seconds."""
    _LOGGER.debug("Querying API to validate vehicle pairing was successful")
    loop = asyncio.get_running_loop()
    start = loop.time()
    deadline = start + PAIRING_CONFIRM_TIMEOUT
    while True:
        elapsed = loop.time() - start
        on_status(
            "Paired. Waiting for Rivian to confirm the key, which can take a minute…",
            0.8 + 0.2 * min(elapsed / PAIRING_CONFIRM_TIMEOUT, 1),
        )
        await asyncio.sleep(
            max(0, min(PAIRING_CONFIRM_INTERVAL, deadline - loop.time()))
        )
        if await async_is_key_paired(
            hass, entry, target.vehicle_id, target.identity_id
        ):
            _LOGGER.debug("Success, pairing is now complete")
            return PairingResult.PAIRED
        if loop.time() >= deadline:
            break
    _LOGGER.warning(
        "Paired with %s, but Rivian doesn't show the key as paired yet", target.name
    )
    return PairingResult.UNCONFIRMED


def pair_issue_id(entry: ConfigEntry, vehicle_id: str) -> str:
    """Return the ID of the repair issue to pair an entry's key with a vehicle.

    Per entry, as another account's entry can have the same vehicle.
    """
    return f"{ISSUE_PAIR_VEHICLE}_{entry.entry_id}_{vehicle_id}"


def async_update_pair_issue(
    hass: HomeAssistant,
    entry: ConfigEntry,
    vehicle_id: str,
    vehicle_name: str,
    needed: bool,
    unconfirmed: bool = False,
) -> None:
    """Raise or clear the repair issue asking to pair with a vehicle.

    With `unconfirmed`, the vehicle has bonded with the key and Rivian has yet
    to confirm it, so the issue says to wait instead.
    """
    issue_id = pair_issue_id(entry, vehicle_id)
    if not needed:
        ir.async_delete_issue(hass, DOMAIN, issue_id)
        return
    ir.async_create_issue(
        hass,
        DOMAIN,
        issue_id,
        # Removed with the entry, even when removing it can't reach Rivian
        config_entry_id=entry.entry_id,
        data={
            "entry_id": entry.entry_id,
            "vehicle_id": vehicle_id,
            "unconfirmed": unconfirmed,
        },
        is_fixable=True,
        is_persistent=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key=ISSUE_PAIR_UNCONFIRMED if unconfirmed else ISSUE_PAIR_VEHICLE,
        translation_placeholders={"vehicle": vehicle_name},
    )


# The steps that end a pairing attempt that didn't pair
PAIR_FAILED_STEPS: Final = {
    PairingResult.NOT_FOUND: "pair_not_found",
    PairingResult.FAILED: "pair_failed",
    PairingResult.LOCAL_ADAPTER: "pair_local_adapter",
    PairingResult.IN_PROGRESS: "pair_in_progress",
}


async def _async_log_cancel(
    pairing: Coroutine[Any, Any, PairingResult], name: str
) -> PairingResult:
    """Run the pairing, logging if it's cancelled, as by closing the dialog."""
    try:
        return await pairing
    except asyncio.CancelledError:
        _LOGGER.debug("Pairing with %s was cancelled", name)
        raise


class PairingFlowMixin:
    """Flow steps that walk through pairing with one vehicle.

    The flow sets `_pair_entry` and `_pair_target`, then goes to
    `async_step_pair_instructions`. Closing the dialog while pairing removes the
    flow, which cancels the pairing task. The flow implements
    `_async_pair_finished` and `_async_pair_later`.
    """

    hass: HomeAssistant
    _pair_entry: ConfigEntry
    _pair_target: PairTarget
    _pair_task: asyncio.Task[PairingResult] | None = None
    _pair_result: PairingResult | None = None
    _pair_status: str = ""
    # check with Rivian only, without pairing again
    _pair_check_only: bool = False
    # the vehicle bonded, so the entry reloads when the flow ends
    _pair_bonded: bool = False

    def _pair_placeholders(self) -> dict[str, str]:
        return {
            "vehicle": self._pair_target.name,
            "key": self.hass.config.location_name,
            "status": self._pair_status,
        }

    def _on_pair_status(self, status: str, progress: float) -> None:
        """Show what pairing is doing, as the dialog shows the step again."""
        self._pair_status = status
        self.async_update_progress(progress)  # type: ignore[attr-defined]
        self.async_notify_flow_changed()  # type: ignore[attr-defined]

    async def async_step_pair_instructions(
        self, user_input: dict[str, Any] | None = None
    ) -> Any:
        """Ask the user to put the vehicle in Set up for the key."""
        if user_input is not None:
            return await self.async_step_pair()
        return self.async_show_form(  # type: ignore[attr-defined]
            step_id="pair_instructions",
            description_placeholders=self._pair_placeholders(),
        )

    async def async_step_pair(self, user_input: dict[str, Any] | None = None) -> Any:
        """Pair with the vehicle while showing progress."""
        if self._pair_task is None:
            self._pair_status = ""
            confirm = (
                async_confirm_paired
                if self._pair_check_only
                else async_pair_and_confirm
            )
            self._pair_check_only = False
            self._pair_task = self.hass.async_create_task(
                _async_log_cancel(
                    confirm(
                        self.hass,
                        self._pair_entry,
                        self._pair_target,
                        self._on_pair_status,
                    ),
                    self._pair_target.name,
                )
            )
        if not self._pair_task.done():
            return self.async_show_progress(  # type: ignore[attr-defined]
                step_id="pair",
                progress_action="pair",
                progress_task=self._pair_task,
                description_placeholders=self._pair_placeholders(),
            )
        task, self._pair_task = self._pair_task, None
        try:
            self._pair_result = task.result()
        except Exception:
            _LOGGER.exception("Error pairing with %s", self._pair_target.name)
            self._pair_result = PairingResult.FAILED
        if self._pair_result in (PairingResult.PAIRED, PairingResult.UNCONFIRMED):
            self._pair_bonded = True
            # update the issue now, rather than once the entry has reloaded
            async_update_pair_issue(
                self.hass,
                self._pair_entry,
                self._pair_target.vehicle_id,
                self._pair_target.name,
                self._pair_result is PairingResult.UNCONFIRMED,
                unconfirmed=True,
            )
        next_step = PAIR_FAILED_STEPS.get(self._pair_result, "pair_done")
        if self._pair_result is PairingResult.UNCONFIRMED:
            next_step = "pair_unconfirmed"
        return self.async_show_progress_done(next_step_id=next_step)  # type: ignore[attr-defined]

    async def async_step_pair_done(
        self, user_input: dict[str, Any] | None = None
    ) -> Any:
        """Finish after pairing, reloading the entry for the vehicle controls."""
        self._async_reload_if_bonded()
        return await self._async_pair_finished()

    async def async_step_pair_check(
        self, user_input: dict[str, Any] | None = None
    ) -> Any:
        """Check with Rivian again, without pairing again."""
        self._pair_check_only = True
        return await self.async_step_pair()

    def _async_reload_if_bonded(self) -> None:
        """Reload the entry once, so it picks up a key the vehicle accepted."""
        if self._pair_bonded:
            self._pair_bonded = False
            self.hass.config_entries.async_schedule_reload(self._pair_entry.entry_id)

    def async_remove(self) -> None:
        """Reload after a bond when the flow ends, even if it's closed."""
        self._async_reload_if_bonded()
        super().async_remove()  # type: ignore[misc]

    async def async_step_pair_unconfirmed(
        self, user_input: dict[str, Any] | None = None
    ) -> Any:
        """Paired, but Rivian hasn't confirmed it: try again while in Set up."""
        return self.async_show_menu(  # type: ignore[attr-defined]
            step_id="pair_unconfirmed",
            menu_options=["pair_check", "pair", "pair_done"],
            description_placeholders=self._pair_placeholders(),
        )

    def _show_pair_failed(self, step_id: str) -> Any:
        return self.async_show_menu(  # type: ignore[attr-defined]
            step_id=step_id,
            # straight back to pairing; the description says what to check
            menu_options=["pair", "pair_later"],
            description_placeholders=self._pair_placeholders(),
        )

    async def async_step_pair_not_found(
        self, user_input: dict[str, Any] | None = None
    ) -> Any:
        """No vehicle in Set up for the key was found."""
        return self._show_pair_failed("pair_not_found")

    async def async_step_pair_failed(
        self, user_input: dict[str, Any] | None = None
    ) -> Any:
        """The vehicle was found, but pairing failed."""
        return self._show_pair_failed("pair_failed")

    async def async_step_pair_local_adapter(
        self, user_input: dict[str, Any] | None = None
    ) -> Any:
        """A Gen 2 R1 or R2 was found by a local adapter, which can't pair."""
        return self._show_pair_failed("pair_local_adapter")

    async def async_step_pair_in_progress(
        self, user_input: dict[str, Any] | None = None
    ) -> Any:
        """Another flow is pairing with the vehicle."""
        return self._show_pair_failed("pair_in_progress")

    async def async_step_pair_later(
        self, user_input: dict[str, Any] | None = None
    ) -> Any:
        """Leave the key enrolled, to pair later from the repair issue."""
        return await self._async_pair_later()

    async def _async_pair_finished(self) -> Any:
        raise NotImplementedError

    async def _async_pair_later(self) -> Any:
        raise NotImplementedError
