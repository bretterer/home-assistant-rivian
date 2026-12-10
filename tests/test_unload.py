"""Tests for unloading the integration."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from custom_components import rivian


async def test_vehicles_stop_before_the_client_closes() -> None:
    """Background work, such as a precondition cleanup, doesn't use a closed client."""
    order: list[str] = []
    vehicle = SimpleNamespace(
        async_shutdown=AsyncMock(side_effect=lambda: order.append("vehicle"))
    )
    api = SimpleNamespace(close=AsyncMock(side_effect=lambda: order.append("api")))
    hass = SimpleNamespace(
        data={},
        services=SimpleNamespace(has_service=lambda *_: False),
        config_entries=SimpleNamespace(
            async_unload_platforms=AsyncMock(return_value=True),
            async_loaded_entries=lambda domain: [],
        ),
    )
    entry = SimpleNamespace(
        entry_id="entry",
        runtime_data=SimpleNamespace(
            api=api, vehicle_coordinators={"V": vehicle}, drive_trackers={}
        ),
    )

    assert await rivian.async_unload_entry(hass, entry)

    assert order == ["vehicle", "api"]


def _unloading_hass(*others: Any) -> SimpleNamespace:
    return SimpleNamespace(
        data={rivian.DOMAIN: {}},
        services=SimpleNamespace(has_service=lambda *args: False),
        config_entries=SimpleNamespace(
            async_unload_platforms=AsyncMock(return_value=True),
            async_loaded_entries=lambda domain: list(others),
        ),
    )


def _unloading_entry(entry_id: str = "entry") -> SimpleNamespace:
    return SimpleNamespace(
        entry_id=entry_id,
        runtime_data=SimpleNamespace(
            api=SimpleNamespace(close=AsyncMock()),
            vehicle_coordinators={},
            drive_trackers={},
        ),
    )


async def test_last_unload_stops_loading_the_cards() -> None:
    """The analytics cards aren't loaded in the frontend once no entry runs."""
    hass = _unloading_hass()
    with patch.object(rivian, "async_unload_analytics_cards") as unload_cards:
        assert await rivian.async_unload_entry(hass, _unloading_entry())
    unload_cards.assert_called_once_with(hass)


async def test_cards_stay_while_another_entry_is_loaded() -> None:
    hass = _unloading_hass(SimpleNamespace(entry_id="other"))
    with patch.object(rivian, "async_unload_analytics_cards") as unload_cards:
        assert await rivian.async_unload_entry(hass, _unloading_entry())
    unload_cards.assert_not_called()


class _Client:
    """The Rivian client: sends each vehicle's schedules on subscribe, and deletes."""

    def __init__(
        self,
        schedules: dict[str, list[dict[str, Any]] | None],
        fail: set[str] | None = None,
    ) -> None:
        # a vehicle mapped to None sends no list at all
        self.schedules = schedules
        self.fail = fail or set()
        self.deleted: list[str] = []
        self.disenrolled: list[str] = []
        self.closed = False

    csrf_fails = False

    async def create_csrf_token(self) -> None:
        if self.csrf_fails:
            raise RuntimeError("csrf")

    async def delete_departure_schedule(self, vehicle_id: str, schedule_id: str) -> Any:
        self.deleted.append(schedule_id)
        success = schedule_id not in self.fail
        result = {"data": {"deleteDepartureSchedule": {"success": success}}}
        return SimpleNamespace(json=AsyncMock(return_value=result))

    async def subscribe_for_departure_schedules(
        self, vehicle_id: str, callback: Any
    ) -> AsyncMock:
        if (schedules := self.schedules.get(vehicle_id)) is not None:
            # Rivian can send an empty list just before the full one
            callback({"payload": {"data": {"vehicleDepartureSchedules": []}}})
            if schedules:
                callback(
                    {"payload": {"data": {"vehicleDepartureSchedules": schedules}}}
                )
        return AsyncMock()

    async def disenroll_phone(self, identity_id: str) -> None:
        self.disenrolled.append(identity_id)

    async def close(self) -> None:
        self.closed = True


def _removal(
    monkeypatch: pytest.MonkeyPatch,
    client: _Client,
    user_data: bool = True,
    public_key: str | None = None,
    models: dict[str, str] | None = None,
) -> tuple[SimpleNamespace, SimpleNamespace]:
    """Remove an entry whose account has the client's vehicles, R1Ts by default."""
    models = models or {}
    monkeypatch.setattr(rivian, "DEPARTURE_SCHEDULES_WAIT", 0.5)
    monkeypatch.setattr(rivian, "DEPARTURE_EMPTY_LIST_HOLD", 0.01)
    monkeypatch.setattr(rivian, "get_rivian_api_from_entry", lambda hass, entry: client)

    class _User:
        def __init__(self, **kwargs: Any) -> None:
            self.last_update_success = user_data

        async def async_refresh(self) -> None:
            pass

        def get_vehicles(self) -> dict[str, Any]:
            return {
                vehicle_id: {"model": models.get(vehicle_id, "R1T")}
                for vehicle_id in client.schedules
            }

        def get_enrolled_phone_data(self, key: str) -> Any:
            return ("phone", {"V1": "identity"})

    monkeypatch.setattr(rivian, "UserCoordinator", _User)
    entry = SimpleNamespace(entry_id="entry", options={"public_key": public_key})
    return SimpleNamespace(), entry


async def test_removal_deletes_precondition_schedules(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Nothing would delete them once the integration is gone; others are kept."""
    client = _Client(
        {
            "V1": [
                {"id": "S1", "name": "HA Precondition Now"},
                {"id": "U1", "name": "Weekdays"},
            ],
            "V2": [{"id": "S2", "name": "HA Precondition Now"}],
        }
    )
    hass, entry = _removal(monkeypatch, client)

    await rivian.async_remove_entry(hass, entry)

    assert sorted(client.deleted) == ["S1", "S2"]
    assert client.closed


@pytest.mark.parametrize(
    "schedules", [None, [{"id": "U1", "name": "Weekdays"}]], ids=["no-list", "none"]
)
async def test_one_vehicle_doesnt_stop_the_next(
    monkeypatch: pytest.MonkeyPatch, schedules: list[dict[str, Any]] | None
) -> None:
    """Whether its list can't be fetched or it has none of HA's schedules."""
    client = _Client(
        {"V1": schedules, "V2": [{"id": "S2", "name": "HA Precondition Now"}]}
    )
    hass, entry = _removal(monkeypatch, client)

    await rivian.async_remove_entry(hass, entry)

    assert client.deleted == ["S2"]


async def test_removal_skips_models_without_departure_schedules(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """An R2 has no list to wait for, so there's nothing to tell the user to delete."""
    client = _Client({"V1": None, "V2": [{"id": "S2", "name": "HA Precondition Now"}]})
    hass, entry = _removal(monkeypatch, client, models={"V1": "R2"})

    await rivian.async_remove_entry(hass, entry)

    assert client.deleted == ["S2"]
    assert "V1" not in caplog.text


async def test_failed_deletion_is_logged_and_the_phone_still_disenrolled(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    client = _Client({"V1": [{"id": "S1", "name": "HA Precondition Now"}]}, fail={"S1"})
    hass, entry = _removal(monkeypatch, client, public_key="key")

    await rivian.async_remove_entry(hass, entry)

    assert "delete it in the Rivian app" in caplog.text
    assert client.disenrolled == ["identity"]


async def test_removal_without_user_data_says_what_to_delete(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    client = _Client({"V1": [{"id": "S1", "name": "HA Precondition Now"}]})
    hass, entry = _removal(monkeypatch, client, user_data=False)

    await rivian.async_remove_entry(hass, entry)

    assert client.deleted == []
    assert "HA Precondition Now" in caplog.text
    assert client.closed


async def test_unload_stops_if_platforms_dont_unload() -> None:
    """Nothing is shut down or closed if the platforms couldn't unload."""
    vehicle = SimpleNamespace(async_shutdown=AsyncMock())
    api = SimpleNamespace(close=AsyncMock())
    hass = SimpleNamespace(
        config_entries=SimpleNamespace(
            async_unload_platforms=AsyncMock(return_value=False)
        )
    )
    entry = SimpleNamespace(
        entry_id="entry",
        runtime_data=SimpleNamespace(
            api=api, vehicle_coordinators={"V": vehicle}, drive_trackers={}
        ),
    )

    assert not await rivian.async_unload_entry(hass, entry)

    vehicle.async_shutdown.assert_not_awaited()
    api.close.assert_not_awaited()


async def test_one_vehicle_failing_to_stop_still_closes_the_client() -> None:
    order: list[str] = []
    failing = SimpleNamespace(
        vehicle_id="V1", async_shutdown=AsyncMock(side_effect=RuntimeError("ws"))
    )
    other = SimpleNamespace(
        vehicle_id="V2",
        async_shutdown=AsyncMock(side_effect=lambda: order.append("V2")),
    )
    api = SimpleNamespace(close=AsyncMock(side_effect=lambda: order.append("api")))
    hass = SimpleNamespace(
        data={},
        services=SimpleNamespace(has_service=lambda *_: False),
        config_entries=SimpleNamespace(
            async_unload_platforms=AsyncMock(return_value=True),
            async_loaded_entries=lambda domain: [],
        ),
    )
    entry = SimpleNamespace(
        entry_id="entry",
        runtime_data=SimpleNamespace(
            api=api,
            vehicle_coordinators={"V1": failing, "V2": other},
            drive_trackers={},
        ),
    )

    assert await rivian.async_unload_entry(hass, entry)

    assert order == ["V2", "api"]


async def test_vehicle_without_schedules_needs_no_warning(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """An empty list nothing follows counts after the hold, not the full wait."""
    client = _Client({"V1": []})
    hass, entry = _removal(monkeypatch, client)

    await asyncio.wait_for(rivian.async_remove_entry(hass, entry), 0.4)

    assert client.deleted == []
    assert "Unable" not in caplog.text


async def test_phone_disenrolled_without_a_csrf_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only schedule changes need the token, so a failure skips just those."""
    client = _Client({"V1": [{"id": "S1", "name": "HA Precondition Now"}]})
    client.csrf_fails = True
    hass, entry = _removal(monkeypatch, client, public_key="key")

    await rivian.async_remove_entry(hass, entry)

    assert client.deleted == []
    assert client.disenrolled == ["identity"]
