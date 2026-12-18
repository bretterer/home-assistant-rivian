"""Tests for dropping impossible tire pressures (#399)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from custom_components.rivian import coordinator

TIRES = ("FrontLeft", "FrontRight", "RearLeft", "RearRight")


@pytest.fixture
def coor() -> coordinator.VehicleCoordinator:
    """A vehicle coordinator whose data updates are kept."""
    coor = coordinator.VehicleCoordinator(
        hass=MagicMock(),
        config_entry=MagicMock(),
        client=MagicMock(),
        vehicle_id="V",
        model="R1S",
    )
    coor.data = {}

    def set_data(data: dict[str, Any]) -> None:
        coor.data = data

    coor.async_set_updated_data = set_data
    coor.charging_coordinator = MagicMock()
    return coor


def tires(coor: coordinator.VehicleCoordinator, pressure: float) -> None:
    """Deliver a dynamics.tires.state message with every tire at `pressure`."""
    message = {
        "payload": {
            "data": {
                "parallaxMessages": {
                    "rvm": "dynamics.tires.state",
                    "payload": "",
                    "timestamp": 0,
                }
            }
        }
    }
    decoded: dict[str, Any] = {"timestamp": datetime(2026, 12, 7, tzinfo=UTC)}
    for tire in TIRES:
        decoded[f"tirePressure{tire}"] = pressure
        decoded[f"tirePressureStatusValid{tire}"] = "valid"
    with patch.object(coordinator, "decode_parallax_message", return_value=decoded):
        coor._process_parallax_data(message)


def test_impossible_pressure_keeps_previous(
    coor: coordinator.VehicleCoordinator,
) -> None:
    """The 6.38 bar fill value is dropped; the next real reading is shown."""
    tires(coor, 2.93)
    tires(coor, 6.38)
    for tire in TIRES:
        assert coor.get(f"tirePressure{tire}") == 2.93
        assert coor.get(f"tirePressureStatusValid{tire}") == "valid"

    tires(coor, 2.95)
    for tire in TIRES:
        assert coor.get(f"tirePressure{tire}") == 2.95


def test_impossible_pressure_first(coor: coordinator.VehicleCoordinator) -> None:
    """With no previous reading, the fill value leaves the pressure unknown."""
    tires(coor, 6.38)
    for tire in TIRES:
        assert coor.get(f"tirePressure{tire}") is None


def test_high_real_pressure_shown(coor: coordinator.VehicleCoordinator) -> None:
    """A pressure at the ceiling is still shown."""
    tires(coor, coordinator.MAX_PLAUSIBLE_TIRE_PRESSURE)
    for tire in TIRES:
        assert coor.get(f"tirePressure{tire}") == (
            coordinator.MAX_PLAUSIBLE_TIRE_PRESSURE
        )
