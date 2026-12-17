"""Tests for the trip route card's backend: attributes, recording and serving."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.rivian import frontend, sensor

START = datetime(2026, 10, 12, 18, 0, tzinfo=UTC)
ARRIVAL = datetime(2026, 10, 12, 20, 0, tzinfo=UTC)


def coordinator(values: dict[str, Any]) -> MagicMock:
    coor = MagicMock()
    coor.get.side_effect = values.get
    coor.data = {key: {"value": value} for key, value in values.items()}
    return coor


def test_destination_includes_route() -> None:
    """The Destination sensor carries the route and timing for the card."""
    coor = coordinator(
        {
            "waypoints": [
                {
                    "type": "place",
                    "name": "Trailhead",
                    "latitude": 40.0,
                    "longitude": -105.3,
                    "arrivalTime": ARRIVAL,
                }
            ],
            "overviewPolyline": "_p~iF~ps|U_ulLnnqC_mqNvxq`@",
            "originTime": START,
        }
    )

    attributes = sensor._destination_attributes(coor)

    assert attributes["route"] == "_p~iF~ps|U_ulLnnqC_mqNvxq`@"
    assert attributes["stops"] == [
        {
            "name": "Trailhead",
            "latitude": 40.0,
            "longitude": -105.3,
            "charging": False,
            "arrival": ARRIVAL,
            "next": True,
            "arrival_state_of_charge": None,
        }
    ]
    assert attributes["trip_start"] == START
    assert attributes["arrival"] == ARRIVAL
    assert attributes["latitude"] == 40.0


def test_stops_show_live_arrivals() -> None:
    """The next stop and the destination carry their live arrival times."""
    planned = [
        datetime(2026, 10, 12, 19, 0, tzinfo=UTC),
        datetime(2026, 10, 12, 19, 30, tzinfo=UTC),
        ARRIVAL,
    ]
    live_next = datetime(2026, 10, 12, 19, 10, tzinfo=UTC)
    live_end = datetime(2026, 10, 12, 20, 15, tzinfo=UTC)
    waypoints = [
        {"type": "place", "name": name, "latitude": 40.0, "longitude": -105.0}
        | {"arrivalTime": time}
        for name, time in zip(("Lunch", "Viewpoint", "Trailhead"), planned)
    ]
    coor = MagicMock()
    coor.data = {
        "waypoints": {"value": waypoints, "timeStamp": "2026-10-12T18:00:00+00:00"},
        "nextWaypointArrivalTime": {
            "value": live_next,
            "timeStamp": "2026-10-12T18:05:00+00:00",
        },
        "finalDestinationArrivalTime": {
            "value": live_end,
            "timeStamp": "2026-10-12T18:05:00+00:00",
        },
    }
    coor.get.side_effect = lambda key: coor.data.get(key, {}).get("value")

    attributes = sensor._destination_attributes(coor)

    assert [stop["arrival"] for stop in attributes["stops"]] == [
        live_next,
        planned[1],
        live_end,
    ]
    assert attributes["arrival"] == live_end


def test_destination_without_trip() -> None:
    """Not navigating: no attributes at all."""
    assert sensor._destination_attributes(coordinator({})) is None


def test_stop_values_are_rounded() -> None:
    """Charge is in whole percent and coordinates to 6 decimals; None stays None."""
    coor = coordinator(
        {
            "waypoints": [
                {
                    "type": "chargingStop",
                    "label": "Supercharger",
                    "latitude": 40.123456789,
                    "longitude": -105.987654321,
                    "arrivalStateOfCharge": 18.6,
                    "departureStateOfCharge": None,
                },
                {
                    "type": "place",
                    "name": "Trailhead",
                    "latitude": 40.0,
                    "longitude": -105.3,
                    "stateOfCharge": 67.36445617675781,
                },
            ]
        }
    )

    attributes = sensor._destination_attributes(coor)
    assert attributes["arrival_state_of_charge"] == 67
    assert attributes["stops"][0]["latitude"] == 40.123457
    assert attributes["stops"][0]["longitude"] == -105.987654

    assert attributes["stops"][0]["arrival_state_of_charge"] == 19
    assert attributes["stops"][1]["arrival_state_of_charge"] == 67

    charging = sensor._waypoint_attributes(coor.get("waypoints")[0])
    assert charging["arrival_state_of_charge"] == 19
    assert charging["departure_state_of_charge"] is None
    assert charging["latitude"] == 40.123457


def test_charging_stop_has_its_charge() -> None:
    """A charging stop lists the charge it arrives and leaves with, and for how long."""
    coor = coordinator(
        {
            "waypoints": [
                {
                    "type": "chargingStop",
                    "label": "Main Street [Tesla]",
                    "latitude": 40.5,
                    "longitude": -105.0,
                    "arrivalTime": START,
                    "arrivalStateOfCharge": 19.6,
                    "departureStateOfCharge": 80.2,
                    "chargeDuration": 1800.0,
                },
                {
                    "type": "place",
                    "name": "Trailhead",
                    "latitude": 40.0,
                    "longitude": -105.3,
                },
            ]
        }
    )

    charging, place = sensor._destination_attributes(coor)["stops"]
    assert charging["charging"] is True
    assert charging["arrival_state_of_charge"] == 20
    assert charging["departure_state_of_charge"] == 80
    assert charging["charge_duration"] == 1800.0
    assert place.keys().isdisjoint({"departure_state_of_charge", "charge_duration"})


def test_charging_stop_without_its_charge() -> None:
    """A charging stop the vehicle sent no charge for lists it as unknown."""
    coor = coordinator(
        {
            "waypoints": [
                {
                    "type": "chargingStop",
                    "label": "Main Street [Tesla]",
                    "latitude": 40.5,
                    "longitude": -105.0,
                },
                {
                    "type": "place",
                    "name": "Trailhead",
                    "latitude": 40.0,
                    "longitude": -105.3,
                },
            ]
        }
    )

    charging = sensor._destination_attributes(coor)["stops"][0]
    assert charging["arrival_state_of_charge"] is None
    assert charging["departure_state_of_charge"] is None
    assert charging["charge_duration"] is None


def test_route_is_not_recorded() -> None:
    """The route can be larger than the recorder allows; stop times churn."""
    unrecorded = sensor.RivianNavigationSensorEntity._unrecorded_attributes
    assert unrecorded >= {"route", "stops", "arrival"}


async def test_card_is_served_and_loaded() -> None:
    """The card is served from the integration and added to the frontend."""
    hass = MagicMock()
    hass.config.components = {"frontend", "http"}
    hass.async_add_executor_job = AsyncMock(side_effect=lambda func, *args: func(*args))
    hass.http.async_register_static_paths = AsyncMock()
    with (
        patch.object(frontend, "StaticPathConfig", lambda *args: args),
        patch.object(frontend, "add_extra_js_url") as add_js,
    ):
        await frontend.async_register_cards(hass)

    (paths,) = hass.http.async_register_static_paths.call_args.args
    assert paths == [(frontend.TRIP_CARD_URL, str(frontend.TRIP_CARD_PATH), True)]
    assert frontend.TRIP_CARD_PATH.is_file()
    url = add_js.call_args.args[1]
    assert (
        url.startswith(f"{frontend.TRIP_CARD_URL}?v=") and len(url.split("=")[1]) == 8
    )


async def test_card_skipped_without_frontend() -> None:
    """Headless installs don't load the frontend, so there's nothing to add."""
    hass = MagicMock()
    hass.config.components = {"http"}
    hass.http.async_register_static_paths = AsyncMock()
    with patch.object(frontend, "add_extra_js_url") as add_js:
        await frontend.async_register_cards(hass)
    hass.http.async_register_static_paths.assert_not_called()
    add_js.assert_not_called()


async def test_setup_continues_when_the_cards_fail(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A card that can't be registered doesn't stop the vehicles setting up."""
    from custom_components import rivian

    with patch.object(
        rivian, "async_register_cards", AsyncMock(side_effect=OSError("missing"))
    ):
        assert await rivian.async_setup(MagicMock(), {}) is True
    assert "Couldn't load the Rivian dashboard cards" in caplog.text
