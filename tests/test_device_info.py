"""Tests for the vehicle's device info."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from custom_components.rivian import binary_sensor, const
from homeassistant.helpers.device_registry import DeviceInfo

VEHICLE = {"id": "V", "vin": "VIN1", "name": "Truck", "model": "R1T"}


def device_info(data: dict[str, Any]) -> DeviceInfo:
    coordinator = MagicMock()
    coordinator.get = lambda key: (data.get(key) or {}).get("value")
    description = next(iter(const.BINARY_SENSORS.values()))[0]
    entity = binary_sensor.RivianBinarySensorEntity(
        coordinator, MagicMock(), description, VEHICLE
    )
    return entity.device_info


@pytest.mark.parametrize(
    "mac", ["AA:BB:CC:DD:EE:0F", "aa-bb-cc-dd-ee-0f", "aabbccddee0f"]
)
def test_wifi_mac_address_is_a_connection(mac: str) -> None:
    """The vehicle's Wi-Fi MAC address links its device by network connection."""
    info = device_info({"wifiMacAddress": {"value": mac}})
    assert info.connections == {("mac", "aa:bb:cc:dd:ee:0f")}


def test_no_connection_without_a_mac_address() -> None:
    # Left out, not set to None, so the device registry keeps any connections it
    # has (the tests' DeviceInfo is a dict)
    assert "connections" not in device_info({})


@pytest.mark.parametrize(
    ("connections", "updated"),
    [(set(), True), ({("mac", "aa:bb:cc:dd:ee:ff")}, False)],
    ids=["new", "already-linked"],
)
def test_mac_linked_once_it_arrives(
    monkeypatch: pytest.MonkeyPatch, connections: set[Any], updated: bool
) -> None:
    """A MAC that arrives after setup is added to the vehicle's device."""
    from custom_components import rivian as integration

    registry = MagicMock()
    registry.async_get_device_by_identifier.return_value = SimpleNamespace(
        id="device", connections=connections
    )
    monkeypatch.setattr(integration.dr, "async_get", lambda _hass: registry)
    values: dict[str, Any] = {}
    coordinator = SimpleNamespace(get=values.get)
    entry = SimpleNamespace(entry_id="entry")

    integration._async_link_mac(SimpleNamespace(), entry, coordinator, "VIN")
    registry.async_get_device_by_identifier.assert_not_called()  # not known yet

    values["wifiMacAddress"] = "AA:BB:CC:DD:EE:FF"
    integration._async_link_mac(SimpleNamespace(), entry, coordinator, "VIN")
    # this entry's device, as another account's entry can have the same vehicle
    registry.async_get_device_by_identifier.assert_called_once_with(
        (integration.DOMAIN, "VIN"), "entry"
    )
    if updated:
        registry.async_update_device.assert_called_once_with(
            "device", merge_connections={("mac", "aa:bb:cc:dd:ee:ff")}
        )
    else:
        registry.async_update_device.assert_not_called()
