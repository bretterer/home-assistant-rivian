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
            async_entries=lambda domain: [],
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
            async_entries=lambda domain: [],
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


async def test_cards_stay_while_another_entry_runs_analytics() -> None:
    other = SimpleNamespace(
        entry_id="other", runtime_data=SimpleNamespace(drive_stores={"V": object()})
    )
    hass = _unloading_hass(other)
    with patch.object(rivian, "async_unload_analytics_cards") as unload_cards:
        assert await rivian.async_unload_entry(hass, _unloading_entry())
    unload_cards.assert_not_called()


async def test_cards_stay_while_another_entry_with_analytics_sets_up() -> None:
    """An entry still setting up already runs analytics and uses the cards."""
    state = object()  # conftest mocks homeassistant.config_entries
    setting_up = SimpleNamespace(
        entry_id="other",
        state=state,
        runtime_data=SimpleNamespace(drive_stores={"V": object()}),
    )
    hass = _unloading_hass()
    hass.config_entries.async_entries = lambda domain: [setting_up]
    with (
        patch.object(rivian, "async_unload_analytics_cards") as unload_cards,
        patch(
            "custom_components.rivian.helpers.ConfigEntryState",
            SimpleNamespace(SETUP_IN_PROGRESS=state),
        ),
    ):
        assert await rivian.async_unload_entry(hass, _unloading_entry())
    unload_cards.assert_not_called()


async def test_cards_go_when_the_other_entries_run_no_analytics() -> None:
    """Another entry still loaded, with analytics off, doesn't keep the cards."""
    other = SimpleNamespace(
        entry_id="other", runtime_data=SimpleNamespace(drive_stores={})
    )
    hass = _unloading_hass(other)
    with patch.object(rivian, "async_unload_analytics_cards") as unload_cards:
        assert await rivian.async_unload_entry(hass, _unloading_entry())
    unload_cards.assert_called_once_with(hass)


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
        # identity IDs whose disenrolling raises, or that Rivian refuses
        self.disenroll_fails: set[str] = set()
        self.disenroll_refused: set[str] = set()
        # vehicles whose subscription Rivian refuses
        self.refused: set[str] = set()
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
        self, vehicle_id: str, callback: Any, *, on_error: Any = None
    ) -> AsyncMock:
        if vehicle_id in self.refused:
            on_error({"type": "error"})
        elif (schedules := self.schedules.get(vehicle_id)) is not None:
            # Rivian can send an empty list just before the full one
            callback({"payload": {"data": {"vehicleDepartureSchedules": []}}})
            if schedules:
                callback(
                    {"payload": {"data": {"vehicleDepartureSchedules": schedules}}}
                )
        return AsyncMock()

    async def disenroll_phone(self, identity_id: str) -> bool:
        if identity_id in self.disenroll_fails:
            raise RuntimeError("disenroll failed")
        self.disenrolled.append(identity_id)
        return identity_id not in self.disenroll_refused

    async def close(self) -> None:
        self.closed = True


def _removal(
    monkeypatch: pytest.MonkeyPatch,
    client: _Client,
    user_data: bool = True,
    public_key: str | None = None,
    models: dict[str, str] | None = None,
    enrolled: dict[str, str] | None = None,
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
            return ("phone", enrolled or {"V1": "identity"})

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
    remove_saved = AsyncMock()
    monkeypatch.setattr(rivian, "async_remove_saved_state", remove_saved)

    await rivian.async_remove_entry(hass, entry)

    assert sorted(client.deleted) == ["S1", "S2"]
    assert client.closed
    remove_saved.assert_awaited_once_with(hass, entry.entry_id)


async def test_saved_state_deleted_after_rivian_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Deleted last, and even if the cleanup at Rivian is cancelled."""
    client = _Client({"V1": [{"id": "S1", "name": "HA Precondition Now"}]})
    hass, entry = _removal(monkeypatch, client)
    remove_saved = AsyncMock(side_effect=lambda *_: client.deleted.append("saved"))
    monkeypatch.setattr(rivian, "async_remove_saved_state", remove_saved)

    await rivian.async_remove_entry(hass, entry)
    assert client.deleted == ["S1", "saved"]

    monkeypatch.setattr(
        rivian,
        "_async_remove_from_rivian",
        AsyncMock(side_effect=asyncio.CancelledError),
    )
    with pytest.raises(asyncio.CancelledError):
        await rivian.async_remove_entry(hass, entry)
    assert remove_saved.await_count == 2


async def test_removal_goes_on_if_saved_state_cant_be_deleted(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """HA's schedules are still deleted and the client closed."""
    client = _Client({"V1": [{"id": "S1", "name": "HA Precondition Now"}]})
    hass, entry = _removal(monkeypatch, client)
    monkeypatch.setattr(
        rivian, "async_remove_saved_state", AsyncMock(side_effect=OSError("busy"))
    )

    await rivian.async_remove_entry(hass, entry)

    assert client.deleted == ["S1"]
    assert client.closed
    assert "saved vehicle state: busy" in caplog.text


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


@pytest.mark.parametrize("public_key", [None, "key"], ids=["no-key", "key"])
async def test_removal_without_user_data_says_what_to_delete(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    public_key: str | None,
) -> None:
    client = _Client({"V1": [{"id": "S1", "name": "HA Precondition Now"}]})
    hass, entry = _removal(monkeypatch, client, user_data=False, public_key=public_key)

    await rivian.async_remove_entry(hass, entry)

    assert client.deleted == []
    assert "HA Precondition Now" in caplog.text
    # nor was the phone key removed
    assert ("phone key" in caplog.text) is bool(public_key)
    assert not client.disenrolled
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
            async_entries=lambda domain: [],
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


async def test_refused_subscription_doesnt_wait(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """No list is coming, so it says what to delete without the full wait."""
    client = _Client({"V1": [{"id": "S1", "name": "HA Precondition Now"}]})
    client.refused = {"V1"}
    hass, entry = _removal(monkeypatch, client)

    await asyncio.wait_for(rivian.async_remove_entry(hass, entry), 0.4)

    assert client.deleted == []
    assert "Unable to get vehicle V1's departure schedules" in caplog.text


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


async def test_each_key_disenrolled_even_if_one_fails(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A failed or refused disenroll is logged, and the other keys are still tried."""
    client = _Client({})
    client.disenroll_fails = {"identity-1"}
    client.disenroll_refused = {"identity-2"}
    hass, entry = _removal(
        monkeypatch,
        client,
        public_key="key",
        enrolled={"V1": "identity-1", "V2": "identity-2", "V3": "identity-3"},
    )

    await rivian.async_remove_entry(hass, entry)

    assert client.disenrolled == ["identity-2", "identity-3"]
    assert caplog.text.count("Unable to remove Home Assistant's phone key") == 2
    assert "from V1;" in caplog.text
    assert "from V2;" in caplog.text
    assert client.closed


async def test_device_removal_refused_while_not_loaded() -> None:
    """An entry that isn't loaded can't tell whether a device is still in use."""
    entry = SimpleNamespace(entry_id="entry")
    assert not await rivian.async_remove_config_entry_device(
        SimpleNamespace(), entry, SimpleNamespace(identifiers=set())
    )
