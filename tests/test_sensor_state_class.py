"""Tests for the state class of the battery limit and driver temperature sensors."""

from __future__ import annotations

import pytest

from custom_components.rivian import const

DESCRIPTIONS = {d.key: d for ds in const.SENSORS.values() for d in ds}


@pytest.mark.parametrize("key", ["battery_limit", "driver_temperature"])
def test_measurement_state_class(key: str) -> None:
    """These sensors are measurements, so long-term statistics are recorded."""
    assert DESCRIPTIONS[key].state_class == const.SensorStateClass.MEASUREMENT


def test_battery_limit_units() -> None:
    """The battery limit stays a percentage."""
    assert DESCRIPTIONS["battery_limit"].native_unit_of_measurement == const.PERCENTAGE


def test_driver_temperature_units() -> None:
    """The driver temperature stays a temperature in degrees Celsius."""
    description = DESCRIPTIONS["driver_temperature"]

    assert description.device_class == const.SensorDeviceClass.TEMPERATURE
    assert description.native_unit_of_measurement == const.UnitOfTemperature.CELSIUS
