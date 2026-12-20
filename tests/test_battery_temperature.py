"""Tests for the battery temperature and power output sensors."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from custom_components.rivian import const, coordinator

DESCRIPTIONS = {d.key: d for ds in const.SENSORS.values() for d in ds}


@pytest.fixture
def coor() -> coordinator.VehicleCoordinator:
    """A vehicle coordinator whose data updates are kept."""
    coor = coordinator.VehicleCoordinator(
        hass=MagicMock(),
        config_entry=MagicMock(),
        client=MagicMock(),
        vehicle_id="V",
        model="R2",
    )
    coor.data = {}

    def set_data(data: dict[str, Any]) -> None:
        coor.data = data

    coor.async_set_updated_data = set_data
    coor.charging_coordinator = MagicMock()
    return coor


def battery_state(
    coor: coordinator.VehicleCoordinator,
    temperatures: tuple[float, float, float] | None = None,
    **fields: Any,
) -> None:
    """Deliver a battery state message with (min, mid, max) temperatures."""
    message = {
        "payload": {
            "data": {
                "parallaxMessages": {
                    "rvm": "energy.high_voltage.battery_state",
                    "payload": "",
                    "timestamp": 0,
                }
            }
        }
    }
    decoded: dict[str, Any] = {"timestamp": datetime(2026, 12, 20, tzinfo=UTC)} | fields
    if temperatures:
        names = ("batteryTempMin", "batteryTempMid", "batteryTempMax")
        decoded |= dict(zip(names, temperatures, strict=True))
    with patch.object(coordinator, "decode_parallax_message", return_value=decoded):
        coor._process_parallax_data(message)


def shown(coor: coordinator.VehicleCoordinator) -> tuple[float | None, ...]:
    """Get the (min, mid, max) temperatures from the sensors' fields."""
    return tuple(
        coor.get(DESCRIPTIONS[key].field)
        for key in (
            "battery_temperature_minimum",
            "battery_temperature",
            "battery_temperature_maximum",
        )
    )


def test_temperatures(coor: coordinator.VehicleCoordinator) -> None:
    """Each temperature reaches its own sensor's field."""
    battery_state(coor, (18.5, 19.2, 20.1))
    assert shown(coor) == (18.5, 19.2, 20.1)


@pytest.mark.parametrize("status", ["nominal", "cold"])
def test_power_output_status(coor: coordinator.VehicleCoordinator, status: str) -> None:
    """Both statuses are among the sensor's options."""
    battery_state(coor, batteryPowerOutputStatus=status)

    description = DESCRIPTIONS["battery_power_output_status"]
    assert coor.get(description.field) == status
    assert status in description.options


@pytest.mark.parametrize(
    "key",
    [
        "battery_temperature",
        "battery_temperature_minimum",
        "battery_temperature_maximum",
        "battery_power_output_status",
    ],
)
def test_disabled_by_default(key: str) -> None:
    """The new diagnostic entities are created disabled."""
    assert DESCRIPTIONS[key].entity_registry_enabled_default is False
