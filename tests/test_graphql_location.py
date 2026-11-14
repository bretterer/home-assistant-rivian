"""Tests for GraphQL position fixes alongside Parallax's."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
import re
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.rivian import coordinator

T0 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
# What Rivian sends when a subscription asks for a field it doesn't accept
VALIDATION_ERROR = {
    "id": "subscription",
    "type": "error",
    "payload": [
        {
            "message": 'Cannot query field "gnssLocation" on type "VehicleState".',
            "locations": [{"line": 1, "column": 70}],
        }
    ],
}


@pytest.fixture
def coor() -> coordinator.VehicleCoordinator:
    """A vehicle coordinator whose data is set directly."""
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


def graphql_fix(
    coor: coordinator.VehicleCoordinator,
    at: datetime,
    lat: float = 40.1,
    lon: float = -111.9,
    **extra: Any,
) -> None:
    """Deliver a GraphQL position fix taken at `at`."""
    location = {
        "latitude": lat,
        "longitude": lon,
        "timeStamp": at.isoformat().replace("+00:00", "Z"),
        "isAuthorized": True,
    } | extra
    coor._process_graphql_position(
        {
            "type": "next",
            "payload": {"data": {"vehicleState": {"gnssLocation": location}}},
        }
    )


def parallax_fix(
    coor: coordinator.VehicleCoordinator,
    at: datetime,
    lat: float = 40.2,
    speed: float = 12.5,
) -> None:
    """Deliver a dynamics.vehicle.gnss fix taken at `at`."""
    decoded = {
        "timestamp": at,
        "gnssLocation": {"latitude": lat, "longitude": -111.8, "timeStamp": at},
        "gnssSpeed": speed,
        "gnssBearing": 90.0,
    }
    message = {
        "payload": {
            "data": {
                "parallaxMessages": {
                    "rvm": "dynamics.vehicle.gnss",
                    "payload": "",
                    "timestamp": at.timestamp() * 1000,
                }
            }
        }
    }
    with patch.object(coordinator, "decode_parallax_message", return_value=decoded):
        coor._process_parallax_data(message)


def test_newer_graphql_fix_is_used(coor: coordinator.VehicleCoordinator) -> None:
    parallax_fix(coor, T0)

    graphql_fix(coor, T0 + timedelta(seconds=5), lat=40.1234567)

    assert coor.data["gnssLocation"] == {
        "latitude": 40.123457,
        "longitude": -111.9,
        "timeStamp": T0 + timedelta(seconds=5),
    }


def test_stale_graphql_fix_is_ignored(coor: coordinator.VehicleCoordinator) -> None:
    """Some vehicles send an old GraphQL position (#274); Parallax's stays."""
    parallax_fix(coor, T0)

    graphql_fix(coor, T0 - timedelta(hours=3))

    assert coor.data["gnssLocation"]["latitude"] == 40.2
    assert coor.data["gnssLocation"]["timeStamp"] == T0


def test_parallax_keeps_speed_and_bearing_current(
    coor: coordinator.VehicleCoordinator,
) -> None:
    """GraphQL's newer position stays, but Parallax's speed and bearing update."""
    parallax_fix(coor, T0, speed=10.0)
    graphql_fix(coor, T0 + timedelta(seconds=55))

    parallax_fix(coor, T0 + timedelta(seconds=50), lat=40.3, speed=20.0)

    assert coor.data["gnssLocation"]["timeStamp"] == T0 + timedelta(seconds=55)
    assert coor.data["gnssSpeed"]["value"] == 20.0


def test_older_parallax_speed_is_ignored(coor: coordinator.VehicleCoordinator) -> None:
    parallax_fix(coor, T0, speed=10.0)

    parallax_fix(coor, T0 - timedelta(minutes=1), lat=40.3, speed=20.0)

    assert coor.data["gnssSpeed"]["value"] == 10.0
    assert coor.data["gnssLocation"]["latitude"] == 40.2


def test_impossible_parallax_speed_is_ignored(
    coor: coordinator.VehicleCoordinator,
) -> None:
    parallax_fix(coor, T0, speed=10.0)

    parallax_fix(coor, T0 + timedelta(minutes=1), lat=40.3, speed=80.02)

    assert coor.data["gnssSpeed"]["value"] == 10.0
    assert coor.data["gnssLocation"]["latitude"] == 40.3


def test_newer_parallax_fix_replaces_graphql(
    coor: coordinator.VehicleCoordinator,
) -> None:
    """When GraphQL's fixes stop, Parallax's take over again."""
    graphql_fix(coor, T0)

    parallax_fix(coor, T0 + timedelta(minutes=1), lat=40.3)

    assert coor.data["gnssLocation"]["latitude"] == 40.3


def navigation_fix(
    coor: coordinator.VehicleCoordinator,
    at: datetime,
    lat: float,
    speed: float = 25.0,
    bearing: float = 180.0,
) -> None:
    """Deliver a trip_progress fix taken at `at`, received then."""
    with patch.object(coordinator.dt_util, "utcnow", return_value=at):
        navigation_fix_resent(coor, at, lat, speed, bearing)


def navigation_fix_resent(
    coor: coordinator.VehicleCoordinator,
    at: datetime,
    lat: float,
    speed: float = 25.0,
    bearing: float = 180.0,
) -> None:
    """Deliver a trip_progress fix taken at `at`, received at the current time."""
    decoded = {
        "timestamp": coordinator.dt_util.utcnow(),
        "latitude": lat,
        "longitude": -111.7,
        "locationTime": at,
        "speed": speed,
        "bearing": bearing,
    }
    message = {
        "payload": {
            "data": {
                "parallaxMessages": {
                    "rvm": "navigation.navigation_service.trip_progress",
                    "payload": "",
                    "timestamp": coordinator.dt_util.utcnow().timestamp() * 1000,
                }
            }
        }
    }
    with patch.object(coordinator, "decode_parallax_message", return_value=decoded):
        coor._process_parallax_data(message)


def navigating(coor: coordinator.VehicleCoordinator) -> None:
    """Navigation fixes every 5 s, the last at T0 + 10 s."""
    for seconds, lat in ((0, 40.10), (5, 40.11), (10, 40.12)):
        navigation_fix(coor, T0 + timedelta(seconds=seconds), lat=lat)


def test_parallax_position_is_ignored_while_navigating(
    coor: coordinator.VehicleCoordinator,
) -> None:
    """Seen on an R2 (2026.41.0): Parallax's fix can arrive ~10 s late, so an
    old position can carry a time after navigation's latest. The position
    stays; speed and bearing still update from a newer fix."""
    navigating(coor)

    with patch.object(
        coordinator.dt_util, "utcnow", return_value=T0 + timedelta(seconds=11)
    ):
        parallax_fix(coor, T0 + timedelta(seconds=11), lat=40.10, speed=20.0)

    assert coor.data["gnssLocation"]["latitude"] == 40.12
    assert coor.data["gnssLocation"]["timeStamp"] == T0 + timedelta(seconds=10)
    assert coor.data["gnssSpeed"]["value"] == 20.0


def test_impossible_navigation_speed_is_ignored(
    coor: coordinator.VehicleCoordinator,
) -> None:
    """Seen on a Gen 1 R1S (#397): one fix mid-drive said 231.57 m/s, while
    its position and bearing were fine. The speed before it stays; the next
    fix's speed is used again."""
    navigating(coor)

    navigation_fix(
        coor, T0 + timedelta(seconds=15), lat=40.13, speed=231.57, bearing=283.9
    )

    assert coor.data["gnssLocation"]["latitude"] == 40.13
    assert coor.data["gnssSpeed"]["value"] == 25.0
    assert coor.data["gnssBearing"]["value"] == 283.9

    navigation_fix(coor, T0 + timedelta(seconds=20), lat=40.14, speed=7.2)

    assert coor.data["gnssSpeed"]["value"] == 7.2


# Degrees of latitude in a meter
METER = 1 / 111_195


def test_navigation_speed_too_fast_for_the_distance_is_ignored(
    coor: coordinator.VehicleCoordinator,
) -> None:
    """Seen on a Gen 1 R1S (#397): 48.24 m/s between slow fixes ~4 s apart.
    Reaching that takes over 100 m; the vehicle moved 30 m."""
    navigation_fix(coor, T0, lat=40.1, speed=4.7)

    navigation_fix(coor, T0 + timedelta(seconds=4), lat=40.1 + 30 * METER, speed=48.24)

    assert coor.data["gnssSpeed"]["value"] == 4.7
    assert coor.data["gnssLocation"]["latitude"] == round(40.1 + 30 * METER, 6)


@pytest.mark.parametrize(
    ("previous_speed", "meters", "speed"),
    [
        # Highway driving
        (35.0, 175, 35.0),
        # Pulling away hard from a stop
        (0.0, 50, 20.0),
        # Stopped
        (0.0, 0, 0.0),
    ],
)
def test_navigation_speed_that_fits_the_distance_is_used(
    coor: coordinator.VehicleCoordinator,
    previous_speed: float,
    meters: float,
    speed: float,
) -> None:
    navigation_fix(coor, T0, lat=40.1, speed=previous_speed)

    navigation_fix(
        coor, T0 + timedelta(seconds=5), lat=40.1 + meters * METER, speed=speed
    )

    assert coor.data["gnssSpeed"]["value"] == speed


def test_navigation_speed_is_not_checked_against_an_old_fix(
    coor: coordinator.VehicleCoordinator,
) -> None:
    """Between fixes far apart, a short distance doesn't rule out a speed."""
    navigation_fix(coor, T0, lat=40.1, speed=0.0)

    navigation_fix(coor, T0 + timedelta(seconds=30), lat=40.1 + 30 * METER, speed=30.0)

    assert coor.data["gnssSpeed"]["value"] == 30.0


@pytest.mark.parametrize(
    ("speed", "seconds", "meters"),
    [
        # Long enough to have been going that fast throughout
        (48.0, 4, 104.0),
        (22.0, 1, 16.5),
        # Reachable from a stop
        (11.0, 2, 5.5),
        (0.0, 5, 0.0),
    ],
)
def test_min_distance_for_speed(speed: float, seconds: float, meters: float) -> None:
    assert coordinator.min_distance_for_speed(speed, seconds) == pytest.approx(meters)


def test_graphql_position_is_ignored_while_navigating(
    coor: coordinator.VehicleCoordinator,
) -> None:
    """GraphQL resends Parallax's position stamped with the time it sends it,
    so a ~10 s old position looks newer than navigation's latest fix."""
    navigating(coor)

    with patch.object(
        coordinator.dt_util, "utcnow", return_value=T0 + timedelta(seconds=12)
    ):
        graphql_fix(coor, T0 + timedelta(seconds=11, milliseconds=500), lat=40.10)

    assert coor.data["gnssLocation"]["latitude"] == 40.12


@pytest.mark.parametrize(
    ("deliver", "source"),
    [(parallax_fix, "Parallax GNSS"), (graphql_fix, "GraphQL")],
)
def test_positions_ignored_while_navigating_are_logged(
    coor: coordinator.VehicleCoordinator,
    caplog: pytest.LogCaptureFixture,
    deliver: Any,
    source: str,
) -> None:
    """Positions kept out while navigating say why in the debug log."""
    caplog.set_level("DEBUG", logger=coordinator.__name__)
    navigating(coor)

    with patch.object(
        coordinator.dt_util, "utcnow", return_value=T0 + timedelta(seconds=12)
    ):
        deliver(coor, T0 + timedelta(seconds=11), lat=40.10)

    lines = [r.getMessage() for r in caplog.records if "position fix" in r.getMessage()]
    assert lines[-1].startswith(
        f"Vehicle V {source} position fix kept out (navigating)"
    )


@pytest.mark.parametrize("deliver", [parallax_fix, graphql_fix])
def test_resent_navigation_fix_does_not_keep_navigation_live(
    coor: coordinator.VehicleCoordinator, deliver: Any
) -> None:
    """After navigation ends, trip_progress keeps resending its last fix."""
    navigating(coor)
    later = T0 + timedelta(seconds=10) + coordinator.NAVIGATION_FIX_LIVE
    # the last fix (T0 + 10 s) again, received just before `later`
    with patch.object(
        coordinator.dt_util, "utcnow", return_value=later - timedelta(seconds=1)
    ):
        navigation_fix_resent(coor, T0 + timedelta(seconds=10), lat=40.12)

    with patch.object(
        coordinator.dt_util, "utcnow", return_value=later + timedelta(seconds=1)
    ):
        deliver(coor, later, lat=40.3)

    assert coor.data["gnssLocation"]["latitude"] == 40.3


@pytest.mark.parametrize("deliver", [parallax_fix, graphql_fix])
def test_other_positions_are_used_once_navigation_stops(
    coor: coordinator.VehicleCoordinator, deliver: Any
) -> None:
    """Once navigation's fixes stop coming, the other sources set the position."""
    navigating(coor)

    later = T0 + timedelta(seconds=10) + coordinator.NAVIGATION_FIX_LIVE
    with patch.object(
        coordinator.dt_util, "utcnow", return_value=later + timedelta(seconds=1)
    ):
        deliver(coor, later, lat=40.3)

    assert coor.data["gnssLocation"]["latitude"] == 40.3


@pytest.mark.parametrize(
    "message",
    [
        # A field that fails GraphQL validation ends the subscription like this
        {
            "type": "error",
            "payload": [
                {"message": 'Cannot query field "gnssLocation" on type "VehicleState".'}
            ],
        },
        {"type": "next", "payload": {"errors": [{"message": "Internal error"}]}},
        {"type": "next", "payload": {"data": None}},
        {"type": "next", "payload": {"data": {"vehicleState": None}}},
        {"type": "next", "payload": {"data": {"vehicleState": {"gnssLocation": None}}}},
        {"type": "complete"},
    ],
)
def test_unexpected_messages_are_ignored(
    coor: coordinator.VehicleCoordinator, message: dict[str, Any]
) -> None:
    """The position also comes from Parallax, so these aren't errors."""
    parallax_fix(coor, T0)
    before = coor.data

    with patch.object(coor, "async_set_update_error", create=True) as set_update_error:
        coor._process_graphql_position(message)

    assert coor.data == before
    assert coor._error_count == 0
    set_update_error.assert_not_called()


@pytest.mark.parametrize(
    "extra",
    [
        {"latitude": None},
        {"longitude": "not a number"},
        {"timeStamp": None},
        {"timeStamp": "not a time"},
        {"timeStamp": "2026-01-01T12:05:00"},  # no timezone to compare with
        {"isAuthorized": False},
    ],
)
def test_unusable_fixes_are_ignored(
    coor: coordinator.VehicleCoordinator, extra: dict[str, Any]
) -> None:
    parallax_fix(coor, T0)

    graphql_fix(coor, T0 + timedelta(minutes=5), **extra)

    assert coor.data["gnssLocation"]["latitude"] == 40.2


def subscribing_vehicle(
    location_unsubscribe: AsyncMock | Exception | None,
    error_first: bool = False,
) -> coordinator.VehicleCoordinator:
    """A vehicle coordinator whose subscriptions start, but maybe not GraphQL's position."""
    coor = coordinator.VehicleCoordinator(
        hass=MagicMock(),
        config_entry=MagicMock(),
        client=MagicMock(),
        vehicle_id="V",
        model="R1T",
    )
    coor.data = None
    coor.last_update_success = True
    coor.get_charging_schedule_data = AsyncMock()
    coor._ensure_precondition_loaded = AsyncMock()
    coor._subscribe_departure_schedules = AsyncMock()
    coor.hass = MagicMock()
    coor.config_entry = MagicMock()
    coor.config_entry.async_create_task = lambda hass, coro, eager_start=True: (
        asyncio.ensure_future(coro)
    )
    unsubscribe = AsyncMock()

    async def subscribe(
        vehicle_id: str, properties: set[str], callback: Any, on_error: Any = None
    ) -> AsyncMock | None:
        if properties == coordinator.GRAPHQL_POSITION_FIELDS:
            coor.location_on_error = on_error
            if error_first:
                on_error(VALIDATION_ERROR)
            if isinstance(location_unsubscribe, Exception):
                raise location_unsubscribe
            return location_unsubscribe
        coor._initial.set()
        coor.data = {"activeDriverName": {"value": "Driver"}}
        return unsubscribe

    coor.api = MagicMock(
        subscribe_for_vehicle_updates=AsyncMock(side_effect=subscribe),
        subscribe_for_parallax_messages=AsyncMock(return_value=unsubscribe),
        _ws_monitor=None,
    )
    return coor


async def test_position_is_its_own_subscription() -> None:
    location_unsubscribe = AsyncMock()
    coor = subscribing_vehicle(location_unsubscribe)

    assert await coor._async_update_data() == {"activeDriverName": {"value": "Driver"}}

    requested = [
        call.kwargs["properties"]
        for call in coor.api.subscribe_for_vehicle_updates.await_args_list
    ]
    # The main subscription stays minimal; the position and the fast driving
    # fields (speed, altitude, bearing, odometer) share the other one, so
    # Rivian rejecting any of them can't take the main one down
    assert requested == [
        coordinator.VEHICLE_STATE_API_FIELDS,
        coordinator.GRAPHQL_LOCATION_FIELDS | coordinator.VEHICLE_STATE_FAST_FIELDS,
    ]
    assert not requested[0] & (
        coordinator.GRAPHQL_LOCATION_FIELDS | coordinator.VEHICLE_STATE_FAST_FIELDS
    )

    await coor._unsubscribe()
    location_unsubscribe.assert_awaited_once()


async def test_setup_carries_on_without_the_position_subscription() -> None:
    coor = subscribing_vehicle(None)

    assert await coor._async_update_data() == {"activeDriverName": {"value": "Driver"}}
    assert coor._unsub_location is None


async def test_unsubscribing_twice_ends_the_position_subscription_once() -> None:
    location_unsubscribe = AsyncMock()
    coor = subscribing_vehicle(location_unsubscribe)
    await coor._async_update_data()

    await asyncio.gather(coor._unsubscribe(), coor._unsubscribe())

    location_unsubscribe.assert_awaited_once()


async def test_setup_carries_on_when_the_position_subscription_raises() -> None:
    coor = subscribing_vehicle(RuntimeError("boom"))

    assert await coor._async_update_data() == {"activeDriverName": {"value": "Driver"}}
    assert coor._unsub_location is None


async def test_failed_position_subscription_falls_back_to_parallax_for_all(
    coor: coordinator.VehicleCoordinator,
) -> None:
    """After the error, Parallax's speed and fix are used; main stays up."""
    sub = subscribing_vehicle(AsyncMock())
    await sub._async_update_data()
    sub.location_on_error(VALIDATION_ERROR)
    await asyncio.sleep(0)
    assert sub._unsub_handler is not None  # main subscription intact

    parallax_fix(coor, T0, speed=12.5)
    assert coor.get("gnssSpeed") == 12.5
    assert coor.data["gnssLocation"]["latitude"] == 40.2


async def test_failed_position_subscription_warns_once_and_ends(
    caplog: pytest.LogCaptureFixture,
) -> None:
    location_unsubscribe = AsyncMock()
    coor = subscribing_vehicle(location_unsubscribe)
    await coor._async_update_data()

    coor.location_on_error(VALIDATION_ERROR)
    coor.location_on_error(VALIDATION_ERROR)  # again, e.g. after a reconnect
    await asyncio.sleep(0)

    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 1
    assert 'Cannot query field "gnssLocation"' in warnings[0].getMessage()
    assert "Parallax" in warnings[0].getMessage()
    location_unsubscribe.assert_awaited_once()
    assert coor._unsub_location is None


async def test_failed_position_subscription_is_not_subscribed_again() -> None:
    coor = subscribing_vehicle(AsyncMock())
    await coor._async_update_data()
    coor.location_on_error(VALIDATION_ERROR)
    await asyncio.sleep(0)
    coor.api.subscribe_for_vehicle_updates.reset_mock()

    await coor._subscribe_location()

    coor.api.subscribe_for_vehicle_updates.assert_not_awaited()


async def test_error_before_the_unsubscribe_handle_still_ends_it() -> None:
    location_unsubscribe = AsyncMock()
    coor = subscribing_vehicle(location_unsubscribe, error_first=True)

    await coor._async_update_data()
    await asyncio.sleep(0)

    location_unsubscribe.assert_awaited_once()
    assert coor._unsub_location is None


async def test_unexpected_error_message_still_warns(
    caplog: pytest.LogCaptureFixture,
) -> None:
    coor = subscribing_vehicle(AsyncMock())
    await coor._async_update_data()

    coor.location_on_error({"type": "error", "payload": "unexpected"})
    await asyncio.sleep(0)

    assert any(r.levelname == "WARNING" for r in caplog.records)
    assert coor._location_failed


async def test_regular_refresh_retries_the_position_subscription() -> None:
    """A position subscribe that didn't start is tried again on the next refresh."""
    coor = subscribing_vehicle(None)
    await coor._async_update_data()
    location_unsubscribe = AsyncMock()

    async def subscribe(
        vehicle_id: str, properties: set[str], callback: Any, on_error: Any = None
    ) -> AsyncMock:
        assert properties == coordinator.GRAPHQL_POSITION_FIELDS
        return location_unsubscribe

    coor.api.subscribe_for_vehicle_updates = AsyncMock(side_effect=subscribe)

    await coor._async_update_data()

    coor.api.subscribe_for_vehicle_updates.assert_awaited_once()
    assert coor._unsub_location is location_unsubscribe
    coor.api.subscribe_for_parallax_messages.assert_awaited_once()  # only the first


async def test_regular_refresh_keeps_a_working_position_subscription() -> None:
    coor = subscribing_vehicle(AsyncMock())
    await coor._async_update_data()
    coor.api.subscribe_for_vehicle_updates.reset_mock()

    await coor._async_update_data()

    coor.api.subscribe_for_vehicle_updates.assert_not_awaited()


async def test_regular_refresh_does_not_retry_a_failed_position_subscription() -> None:
    coor = subscribing_vehicle(AsyncMock())
    await coor._async_update_data()
    coor.location_on_error(VALIDATION_ERROR)
    await asyncio.sleep(0)
    coor.api.subscribe_for_vehicle_updates.reset_mock()

    await coor._async_update_data()

    coor.api.subscribe_for_vehicle_updates.assert_not_awaited()


@pytest.mark.parametrize(
    ("bearing", "ahead"),
    [(0.0, 111.2), (180.0, -111.2), (90.0, 0.0), (None, None)],
    ids=["ahead", "behind", "beside", "no-bearing"],
)
def test_position_offset(bearing: float | None, ahead: float | None) -> None:
    """A fix 0.001° north is about 111 m away."""
    distance, along = coordinator.position_offset(
        {"latitude": 40.0, "longitude": -111.0},
        {"latitude": 40.001, "longitude": -111.0},
        bearing,
    )

    assert distance == pytest.approx(111.2, abs=0.1)
    assert along == (None if ahead is None else pytest.approx(ahead, abs=0.1))


@pytest.mark.parametrize(
    ("origin", "fix", "ahead"),
    [(179.9995, -179.9995, 85.2), (-179.9995, 179.9995, -85.2)],
    ids=["eastward", "westward"],
)
def test_position_offset_across_the_180th_meridian(
    origin: float, fix: float, ahead: float
) -> None:
    """Fixes 0.001° apart either side of it are near, not most of the way round."""
    distance, along = coordinator.position_offset(
        {"latitude": 40.0, "longitude": origin},
        {"latitude": 40.0, "longitude": fix},
        90.0,  # heading east
    )

    assert distance == pytest.approx(85.2, abs=0.1)
    assert along == pytest.approx(ahead, abs=0.1)


def test_position_fixes_are_logged_without_coordinates(
    coor: coordinator.VehicleCoordinator, caplog: pytest.LogCaptureFixture
) -> None:
    """Each fix's source, timing and offset from the shown one."""
    caplog.set_level("DEBUG", logger=coordinator.__name__)
    parallax_fix(coor, T0)  # heading east

    # about 85 m east of Parallax's fix, so ahead along its heading
    graphql_fix(coor, T0 + timedelta(seconds=5), lat=40.2, lon=-111.799)
    parallax_fix(coor, T0 + timedelta(seconds=2))

    lines = [
        record.getMessage()
        for record in caplog.records
        if "position fix" in record.getMessage()
    ]
    assert lines[0].startswith("Vehicle V Parallax GNSS position fix shown")
    assert lines[1].startswith("Vehicle V GraphQL position fix shown")
    assert "+5.0 s from the shown Parallax GNSS fix" in lines[1]
    assert "85 m from it, +85 m along its heading" in lines[1]
    assert lines[2].startswith(
        "Vehicle V Parallax GNSS position fix kept out (not newer)"
    )
    assert "-3.0 s from the shown GraphQL fix" in lines[2]
    assert "-85 m along its heading" in lines[2]
    # (the other debug lines are redacted by Home Assistant, stubbed out here).
    # Without the time since each fix, which counts up to now and can read 40.2
    lines = [re.sub(r"received [\d.]+ s later", "", line) for line in lines]
    assert not any("40.2" in line or "111.8" in line for line in lines)
