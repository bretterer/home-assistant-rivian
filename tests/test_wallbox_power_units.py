"""Tests for the units of the wall charger power sensors."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

import pytest

from custom_components.rivian import sensor
from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.const import UnitOfPower

DESCRIPTIONS = {d.key: d for d in sensor.WALLBOX_SENSORS}

# Placeholder identifiers only; no real wall charger data
WALLBOX = {
    "wallboxId": "wallbox",
    "serialNumber": "serial",
    "name": "Wall charger",
    "model": "model",
    "softwareVersion": "1.0",
}


def wallbox_sensor(key: str, **fields: Any) -> sensor.RivianWallboxSensorEntity:
    """A wall charger sensor for one description and the given fields."""
    return sensor.RivianWallboxSensorEntity(
        MagicMock(), DESCRIPTIONS[key], {**WALLBOX, **fields}
    )


def displayed_kw(native_watts: float | None) -> float | None:
    """The state Home Assistant shows in kW for a native value in W."""
    return None if native_watts is None else round(native_watts / 1000, 1)


def test_power_maximum_units_are_unchanged() -> None:
    """The maximum power stays native W, shown in kW, so statistics match."""
    description = DESCRIPTIONS["power_maximum"]

    assert description.field == "maxPower"
    assert description.device_class == SensorDeviceClass.POWER
    assert description.native_unit_of_measurement == UnitOfPower.WATT
    assert description.suggested_unit_of_measurement == UnitOfPower.KILO_WATT
    assert description.suggested_display_precision == 1


@pytest.mark.parametrize(
    ("reported", "watts", "shown_kw"),
    [
        # Reported in kilowatts
        ("11", 11000.0, 11.0),
        ("11.5", 11500.0, 11.5),
        (11, 11000.0, 11.0),
        (11.5, 11500.0, 11.5),
        # Reported in watts
        ("11000", 11000.0, 11.0),
        ("11500", 11500.0, 11.5),
        (11000, 11000.0, 11.0),
        ("1000", 1000.0, 1.0),
        # Zero stays zero
        ("0", 0.0, 0.0),
        (0, 0.0, 0.0),
    ],
)
def test_power_maximum_is_normalized_to_watts(
    reported: Any, watts: float, shown_kw: float
) -> None:
    """Kilowatt and watt reports both give the same value in watts."""
    value = wallbox_sensor("power_maximum", maxPower=reported).native_value

    assert value == watts
    assert isinstance(value, float)
    assert displayed_kw(value) == shown_kw


@pytest.mark.parametrize("reported", [None, "", "unknown", "n/a"])
def test_power_maximum_invalid_is_unknown(reported: Any) -> None:
    """A missing or unparsable maximum power is unknown, not an error."""
    assert wallbox_sensor("power_maximum", maxPower=reported).native_value is None


def test_power_maximum_missing_field_is_unknown() -> None:
    """A wall charger that doesn't report a maximum power is unknown."""
    assert wallbox_sensor("power_maximum").native_value is None


@pytest.mark.parametrize("reported", ["11572.47", "0", None])
def test_power_is_unchanged(reported: Any) -> None:
    """The current power is reported in W and passed through as it is."""
    description = DESCRIPTIONS["power"]

    assert description.native_unit_of_measurement == UnitOfPower.WATT
    assert description.suggested_unit_of_measurement == UnitOfPower.KILO_WATT
    assert description.value_lambda is None
    assert wallbox_sensor("power", power=reported).native_value == reported


def test_other_wallbox_sensors_are_unchanged() -> None:
    """Sensors without a conversion still return the reported value."""
    assert wallbox_sensor("amperage", currentAmps="47.10").native_value == "47.10"
    assert wallbox_sensor("voltage", currentVoltage="245.70").native_value == "245.70"
    assert (
        wallbox_sensor("charging_status", chargingStatus="CHARGING").native_value
        == "charging"
    )
