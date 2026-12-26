"""Tests for the units of the distance and speed sensors."""

from __future__ import annotations

import pytest

from custom_components.rivian import const, sensor
from homeassistant.const import UnitOfLength

DESCRIPTIONS = {
    description.key: description
    for description in (
        *(d for ds in const.SENSORS.values() for d in ds),
        *sensor.CHARGING_SENSORS,
        *sensor.NAVIGATION_SENSORS,
    )
}


@pytest.mark.parametrize(
    "key",
    [
        "charging_range_added",
        "charging_rate",
        "cold_range_impact",
        "next_stop_distance",
        "vehicle_mileage",
    ],
)
def test_unit_follows_the_unit_system(key: str) -> None:
    """No unit is suggested, so Home Assistant shows km or mi by the unit system."""
    assert DESCRIPTIONS[key].suggested_unit_of_measurement is None


def test_odometer_in_km() -> None:
    """The odometer is reported in meters and shown in km, not m or ft."""
    description = DESCRIPTIONS["vehicle_mileage"]

    assert description.native_unit_of_measurement == UnitOfLength.KILOMETERS
    assert description.value_lambda(12345678) == 12345.678


def test_next_stop_distance_in_km() -> None:
    """The next stop distance is reported in meters and shown in km."""
    assert (
        DESCRIPTIONS["next_stop_distance"].native_unit_of_measurement
        == UnitOfLength.KILOMETERS
    )
    assert sensor._km(1609.3) == pytest.approx(1.6093)
    assert sensor._km(None) is None
