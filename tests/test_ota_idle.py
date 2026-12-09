"""Tests for the OTA progress of a deployment without a pending update."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from custom_components.rivian import coordinator

DEPLOYMENT_RVM = "ota.deployment.state"
# What the client decodes from a deployment without its progress_wrapper
AT_REST = {
    "otaSoftwareCategory": "firmware",
    "otaCurrentVersion": "2026.41.0",
}


@pytest.fixture
def coor() -> coordinator.VehicleCoordinator:
    """A vehicle coordinator whose data updates are kept."""
    coor = coordinator.VehicleCoordinator(
        hass=MagicMock(),
        config_entry=MagicMock(),
        client=MagicMock(),
        vehicle_id="V",
        model="R1T",
    )
    coor.data = {}

    def set_data(data: dict[str, Any]) -> None:
        coor.data = data

    coor.async_set_updated_data = set_data
    coor.charging_coordinator = MagicMock()
    return coor


def deployment(coor: coordinator.VehicleCoordinator, decoded: dict[str, Any]) -> None:
    """Deliver an ota.deployment.state message that decodes to `decoded`."""
    message = {
        "payload": {
            "data": {
                "parallaxMessages": {
                    "rvm": DEPLOYMENT_RVM,
                    "payload": "",
                    "timestamp": 0,
                }
            }
        }
    }
    decoded = {"timestamp": datetime(2026, 12, 9, tzinfo=UTC)} | decoded
    with patch.object(coordinator, "decode_parallax_message", return_value=decoded):
        coor._process_parallax_data(message)


def test_no_pending_update_is_idle(coor: coordinator.VehicleCoordinator) -> None:
    """Without its progress, the deployment reads as no update pending."""
    deployment(coor, AT_REST)

    assert coor.get("otaStatus") == "idle"
    assert coor.get("otaInstallReady") == "ota_not_available"
    assert coor.get("otaDownloadProgress") == 0
    assert coor.get("otaInstallProgress") == 0
    assert coor.get("otaInstallDuration") == 0
    assert coor.get("otaAvailableVersion") == "0.0.0"
    assert coor.get("otaCurrentVersion") == "2026.41.0"


def test_pending_update_keeps_its_progress(
    coor: coordinator.VehicleCoordinator,
) -> None:
    """Reported progress wins over the defaults, which clear it afterwards."""
    deployment(
        coor,
        AT_REST
        | {
            "otaStatus": "downloading",
            "otaDownloadProgress": 40,
            "otaInstallReady": "ota_not_available",
            "otaInstallDuration": 25,
        },
    )
    assert coor.get("otaStatus") == "downloading"
    assert coor.get("otaDownloadProgress") == 40
    assert coor.get("otaInstallDuration") == 25

    # installed: the deployment no longer has progress
    deployment(coor, AT_REST)
    assert coor.get("otaStatus") == "idle"
    assert coor.get("otaDownloadProgress") == 0
    assert coor.get("otaInstallDuration") == 0
