"""Tests for the units of the wall charger power sensors."""

from __future__ import annotations

import pytest

from custom_components.rivian import sensor
from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.const import UnitOfPower

DESCRIPTIONS = {d.key: d for d in sensor.WALLBOX_SENSORS}


def test_power_maximum_is_reported_in_kilowatts() -> None:
    """The maximum power is reported in kW, so its native unit is kW."""
    description = DESCRIPTIONS["power_maximum"]

    assert description.field == "maxPower"
    assert description.device_class == SensorDeviceClass.POWER
    assert description.native_unit_of_measurement == UnitOfPower.KILO_WATT
    # No conversion to suggest: the native unit is already kW
    assert description.suggested_unit_of_measurement is None


def test_power_is_reported_in_watts() -> None:
    """The current power is reported in W, and shown in kW."""
    description = DESCRIPTIONS["power"]

    assert description.field == "power"
    assert description.native_unit_of_measurement == UnitOfPower.WATT
    assert description.suggested_unit_of_measurement == UnitOfPower.KILO_WATT


@pytest.mark.parametrize("key", ["power", "power_maximum"])
def test_power_sensors_keep_one_decimal(key: str) -> None:
    """Both power sensors are shown with one decimal."""
    assert DESCRIPTIONS[key].suggested_display_precision == 1
