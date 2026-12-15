"""Tests for the vehicle coordinator.

Covers schedule writes, phone pairing and the cleanup timer for temporary
precondition schedules.
"""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock

from aiohttp import ClientError
import pytest
from rivian.exceptions import RivianApiException

from custom_components.rivian import coordinator as coordinator_module
from custom_components.rivian.coordinator import VehicleCoordinator
from homeassistant.exceptions import HomeAssistantError


def _coordinator(data: dict[str, Any]) -> VehicleCoordinator:
    coordinator = object.__new__(VehicleCoordinator)
    coordinator.vehicle_id = "vehicle"
    coordinator.model = "R1T"
    coordinator.supports_departure_schedules = True
    coordinator.data = data
    return coordinator


def _schedule_coordinator() -> VehicleCoordinator:
    coordinator = _coordinator({})
    coordinator._departure_stale = False
    coordinator._expect_empty_schedules = False
    coordinator._empty_list_hold = None
    coordinator._no_list_wait = None
    coordinator._departure_create_unconfirmed = False
    coordinator._departure_failure_logged = False
    coordinator._departure_retry = None
    coordinator._departure_retry_delay = coordinator_module.DEPARTURE_RETRY_MIN
    coordinator._departure_subscription = 0
    return coordinator


def _received(coordinator: VehicleCoordinator, schedules: list[Any]) -> None:
    coordinator._process_departure_schedules(
        {"payload": {"data": {"vehicleDepartureSchedules": schedules}}}
    )


async def test_failed_refresh_after_an_accepted_write_isnt_an_error() -> None:
    """Rivian applied it, so reporting a failure would invite a duplicate retry."""
    coordinator = _schedule_coordinator()
    coordinator._departure_refreshed = asyncio.Event()
    coordinator._subscribe_departure_schedules = AsyncMock(
        side_effect=ConnectionError("web socket closed")
    )
    response = MagicMock()
    response.json = AsyncMock(
        return_value={"data": {"createDepartureSchedule": {"success": True}}}
    )

    async def request() -> MagicMock:
        return response

    await coordinator._departure_schedule_mutation("createDepartureSchedule", request())

    assert coordinator._departure_stale  # the next read refreshes it


async def test_unreadable_response_is_an_unknown_outcome(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An error page instead of JSON may follow a write Rivian applied."""
    monkeypatch.setattr(coordinator_module, "HomeAssistantError", _TranslatedError)
    coordinator = _schedule_coordinator()
    response = MagicMock()
    response.json = AsyncMock(side_effect=ValueError("not JSON"))

    async def request() -> MagicMock:
        return response

    with pytest.raises(_TranslatedError) as err:
        await coordinator._departure_schedule_mutation(
            "createDepartureSchedule", request()
        )
    assert err.value.translation_key == "schedule_unconfirmed"

    # an empty body, or the client failing on a null one itself
    response.json = AsyncMock(return_value=None)

    async def null_in_client() -> MagicMock:
        raise AttributeError("'NoneType' object has no attribute 'get'")

    for empty in (request(), null_in_client()):
        with pytest.raises(_TranslatedError) as err:
            await coordinator._departure_schedule_mutation(
                "createDepartureSchedule", empty
            )
        assert err.value.translation_key == "schedule_unconfirmed"


@pytest.mark.parametrize("success", [True, False])
async def test_empty_list_expected_once_the_last_delete_is_accepted(
    monkeypatch: pytest.MonkeyPatch, success: bool
) -> None:
    """While the delete is pending, an empty list may be one that comes and goes."""
    monkeypatch.setattr(coordinator_module, "HomeAssistantError", _TranslatedError)
    coordinator = _schedule_coordinator()
    coordinator._departure_lock = asyncio.Lock()
    coordinator._departure_schedules = [{"id": "S1"}]
    coordinator._departure_refreshed = asyncio.Event()
    coordinator._ensure_fresh_departure_schedules = AsyncMock()
    expected: list[bool] = []

    held = MagicMock()

    async def request() -> MagicMock:
        expected.append(coordinator._expect_empty_schedules)
        coordinator._empty_list_hold = held  # an empty list came meanwhile
        return MagicMock(
            json=AsyncMock(
                return_value={"data": {"deleteDepartureSchedule": {"success": success}}}
            )
        )

    async def refresh(**_kwargs: Any) -> None:
        expected.append(coordinator._expect_empty_schedules)
        coordinator._departure_refreshed.set()

    coordinator.api = MagicMock()
    coordinator.api.delete_departure_schedule = lambda *_args: request()
    coordinator._subscribe_departure_schedules = refresh

    if success:
        await coordinator.delete_departure_schedule("S1")
    else:
        with pytest.raises(_TranslatedError):
            await coordinator.delete_departure_schedule("S1")
    # held while pending; expected for the refresh only once Rivian accepted it
    assert expected == ([False, True] if success else [False])
    assert not coordinator._expect_empty_schedules
    # nor is the empty list that came meanwhile used once its hold is up
    held.assert_called_once_with()
    assert coordinator._empty_list_hold is None


@pytest.mark.parametrize("schedules", [[{"id": "S1"}], []], ids=["changed", "gone"])
async def test_update_skipped_unless_still_wanted(schedules: list[Any]) -> None:
    """A schedule that no longer passes only_if, or is gone, isn't sent."""
    coordinator = _schedule_coordinator()
    coordinator._departure_lock = asyncio.Lock()
    coordinator._departure_schedules = schedules
    coordinator._ensure_fresh_departure_schedules = AsyncMock()
    coordinator._departure_schedule_mutation = AsyncMock()

    assert not await coordinator.update_departure_schedule(
        "S1", {"isEnabled": True}, only_if=lambda _schedule: False
    )
    coordinator._departure_schedule_mutation.assert_not_called()


@pytest.mark.parametrize("action", ["update", "delete"])
async def test_schedule_changes_need_the_list(
    monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    """Before the list arrives, a schedule isn't 'not found': it's out of sync."""
    monkeypatch.setattr(coordinator_module, "HomeAssistantError", _TranslatedError)
    coordinator = _schedule_coordinator()
    coordinator._departure_lock = asyncio.Lock()
    coordinator._departure_schedules = None
    coordinator._ensure_fresh_departure_schedules = AsyncMock()

    with pytest.raises(_TranslatedError) as err:
        if action == "update":
            await coordinator.update_departure_schedule("S1", {"isEnabled": True})
        else:
            await coordinator.delete_departure_schedule("S1")
    assert err.value.translation_key == "schedules_out_of_sync"


@pytest.mark.parametrize(
    ("previous", "expect_empty", "held"),
    [
        ([{"id": "a"}], False, True),
        ([], False, True),
        (None, False, True),
        ([{"id": "a"}], True, False),
    ],
    ids=["after-schedules", "again", "first", "deleting-the-last"],
)
def test_empty_schedule_list_held_back_after_schedules(
    monkeypatch: pytest.MonkeyPatch,
    previous: list[Any] | None,
    expect_empty: bool,
    held: bool,
) -> None:
    """An empty list may be brief, so it's held back, whatever came before.

    Only one expected after deleting the last schedule is used straight away.
    """
    timers = _Timers()
    monkeypatch.setattr(coordinator_module, "async_call_later", timers)
    coordinator = _schedule_coordinator()
    coordinator.hass = MagicMock()
    # confirmed by an earlier list, as before a resubscribe
    coordinator._departure_refreshed = asyncio.Event()
    coordinator._departure_refreshed.set()
    coordinator._departure_schedules = previous
    coordinator._expect_empty_schedules = expect_empty
    coordinator._precondition_pending = []
    coordinator._precondition_ids = {}
    coordinator.async_update_listeners = MagicMock()

    _received(coordinator, [])

    assert coordinator._departure_schedules == (previous if held else [])
    assert coordinator._departure_refreshed.is_set() is not held
    assert coordinator._departure_stale is held
    assert len(timers.calls) == (1 if held else 0)


def _held_coordinator(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[VehicleCoordinator, _Timers]:
    timers = _Timers()
    monkeypatch.setattr(coordinator_module, "async_call_later", timers)
    coordinator = _schedule_coordinator()
    coordinator.hass = MagicMock()
    coordinator._departure_refreshed = asyncio.Event()
    coordinator._departure_schedules = [{"id": "a"}]
    coordinator._precondition_pending = []
    coordinator._precondition_ids = {}
    coordinator.async_update_listeners = MagicMock()
    return coordinator, timers


async def test_held_empty_list_ends_with_its_feed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A hold ending while its feed unsubscribes doesn't count for the next one."""
    coordinator, timers = _held_coordinator(monkeypatch)
    coordinator._departure_subscribe_lock = asyncio.Lock()
    coordinator._shutting_down = False
    _received(coordinator, [])

    async def unsubscribe() -> None:
        timers.calls[0][1](None)  # the hold ends meanwhile

    coordinator._unsub_departure_handler = unsubscribe
    coordinator.api = MagicMock(subscribe_for_departure_schedules=AsyncMock())

    await coordinator._subscribe_departure_schedules(force=True)

    timers.calls[0][2].assert_called_once()  # the hold is cancelled
    assert coordinator._departure_schedules == [{"id": "a"}]
    assert not coordinator._departure_refreshed.is_set()


def test_held_empty_list_dropped_for_the_full_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The full list arriving in time replaces the held back empty one."""
    coordinator, timers = _held_coordinator(monkeypatch)

    _received(coordinator, [])
    _received(coordinator, [{"id": "a"}])

    timers.calls[0][2].assert_called_once()  # the hold is cancelled
    assert coordinator._departure_schedules == [{"id": "a"}]
    assert coordinator._departure_refreshed.is_set()
    assert not coordinator._departure_stale
    coordinator.async_update_listeners.assert_not_called()


def test_held_empty_list_used_if_nothing_follows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no other list by the end of the hold, they're really all gone."""
    coordinator, timers = _held_coordinator(monkeypatch)

    _received(coordinator, [])
    timers.calls[0][1](None)  # the hold ends

    assert coordinator._departure_schedules == []
    assert coordinator._departure_refreshed.is_set()
    assert not coordinator._departure_stale


@pytest.mark.parametrize(
    ("error", "key"),
    [
        (RivianApiException("timed out"), "schedule_unconfirmed"),
        (
            RivianApiException("rejected", {"errors": [{"message": "Bad input"}]}),
            "schedule_rejected",
        ),
    ],
    ids=["timeout", "graphql-error"],
)
async def test_schedule_write_rejected_only_with_graphql_errors(
    monkeypatch: pytest.MonkeyPatch, error: Exception, key: str
) -> None:
    """Without GraphQL errors, such as after a timeout, the outcome is unknown."""
    monkeypatch.setattr(coordinator_module, "HomeAssistantError", _TranslatedError)
    coordinator = _schedule_coordinator()

    async def request() -> None:
        raise error

    with pytest.raises(_TranslatedError) as err:
        await coordinator._departure_schedule_mutation(
            "createDepartureSchedule", request()
        )
    assert err.value.translation_key == key


async def test_failed_schedule_write_marks_cache_unconfirmed() -> None:
    """A write that errors or times out may still have been applied by Rivian."""
    coordinator = _schedule_coordinator()

    async def request() -> None:
        raise RivianApiException("timed out")

    with pytest.raises(HomeAssistantError):
        await coordinator._departure_schedule_mutation(
            "updateDepartureSchedule", request()
        )
    assert coordinator._departure_stale


async def test_cancelled_schedule_write_marks_cache_unconfirmed() -> None:
    """A write cancelled mid-request has an unknown outcome."""
    coordinator = _schedule_coordinator()
    started = asyncio.Event()

    async def request() -> None:
        started.set()
        await asyncio.Event().wait()

    task = asyncio.create_task(
        coordinator._departure_schedule_mutation("updateDepartureSchedule", request())
    )
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert coordinator._departure_stale


async def test_payload_during_schedule_write_does_not_confirm_cache() -> None:
    """A schedule payload that lands mid-request may predate the write."""
    coordinator = _schedule_coordinator()

    async def request() -> None:
        coordinator._departure_stale = False  # as an authoritative payload would
        raise RivianApiException("timed out")

    with pytest.raises(HomeAssistantError):
        await coordinator._departure_schedule_mutation(
            "updateDepartureSchedule", request()
        )
    assert coordinator._departure_stale


async def test_schedule_refresh_during_resubscribe_is_not_lost(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A refreshed list that arrives while resubscribing ends the wait at once."""
    monkeypatch.setattr(coordinator_module, "DEPARTURE_REFRESH_TIMEOUT", 60)
    coordinator = _schedule_coordinator()
    coordinator._departure_refreshed = asyncio.Event()
    coordinator._departure_schedules = []
    coordinator._precondition_pending = []
    coordinator._precondition_ids = {}
    coordinator.async_update_listeners = MagicMock()

    async def subscribe(force: bool = False) -> None:
        coordinator._process_departure_schedules(
            {"payload": {"data": {"vehicleDepartureSchedules": [{"id": "a"}]}}}
        )

    coordinator._subscribe_departure_schedules = subscribe
    response = MagicMock()
    response.json = AsyncMock(
        return_value={"data": {"updateDepartureSchedule": {"success": True}}}
    )

    async def request() -> MagicMock:
        return response

    # a lost notification would wait until the timeout, which is far longer
    await asyncio.wait_for(
        coordinator._departure_schedule_mutation("updateDepartureSchedule", request()),
        5,
    )
    assert coordinator._departure_refreshed.is_set()
    assert not coordinator._departure_stale


def _failing_subscription(subscription: int) -> tuple[VehicleCoordinator, AsyncMock]:
    coordinator = _coordinator({})
    coordinator._departure_subscribe_lock = asyncio.Lock()
    coordinator._departure_subscription = subscription
    coordinator._departure_failure_logged = False
    coordinator._departure_retry = None
    coordinator._departure_retry_delay = coordinator_module.DEPARTURE_RETRY_MIN
    coordinator._empty_list_hold = None
    coordinator._no_list_wait = None
    coordinator._departure_create_unconfirmed = False
    coordinator._departure_stale = False
    coordinator._shutting_down = False
    unsubscribe = AsyncMock()
    coordinator._unsub_departure_handler = unsubscribe
    coordinator.hass = MagicMock()
    coordinator.tasks = []
    coordinator.config_entry = MagicMock(
        async_create_task=lambda hass, coro, eager_start=True: coordinator.tasks.append(
            asyncio.ensure_future(coro)
        )
    )
    return coordinator, unsubscribe


async def test_failed_departure_subscription_is_retried(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A subscription Rivian ended is dropped and subscribed to again later.

    On a timer of its own, as the vehicle's pushed updates keep putting off the
    refresh while it's awake. Backing off, until schedules arrive again.
    """
    call_later = MagicMock()
    monkeypatch.setattr(coordinator_module, "async_call_later", call_later)
    coordinator, unsubscribe = _failing_subscription(1)

    coordinator._departure_subscription_failed(1, {"payload": [{"message": "nope"}]})
    await asyncio.gather(*coordinator.tasks)

    unsubscribe.assert_awaited_once()
    assert coordinator._unsub_departure_handler is None
    assert call_later.call_args.args[1] == coordinator_module.DEPARTURE_RETRY_MIN
    assert coordinator._departure_retry is call_later.return_value

    # still failing: retried again, later
    coordinator._subscribe_departure_schedules = AsyncMock(
        side_effect=coordinator._schedule_departure_retry
    )
    await call_later.call_args.args[2](None)
    assert call_later.call_count == 2
    assert call_later.call_args.args[1] == 2 * coordinator_module.DEPARTURE_RETRY_MIN

    # the feed works again: no more retries, and the next failure starts over
    coordinator._departure_schedules = None
    coordinator._expect_empty_schedules = False
    coordinator._apply_departure_schedules = MagicMock()
    coordinator._cancel_empty_list_hold = MagicMock()
    _received(coordinator, [{"id": "S1"}])
    call_later.return_value.assert_called_once()  # cancelled
    assert coordinator._departure_retry is None
    assert coordinator._departure_retry_delay == coordinator_module.DEPARTURE_RETRY_MIN


async def test_earlier_subscription_error_keeps_the_new_one() -> None:
    """An error from a replaced subscription doesn't end the one that replaced it."""
    coordinator, unsubscribe = _failing_subscription(2)

    coordinator._departure_subscription_failed(1, {"payload": [{"message": "nope"}]})
    await asyncio.gather(*coordinator.tasks)

    unsubscribe.assert_not_awaited()
    assert coordinator._unsub_departure_handler is unsubscribe


async def test_repeated_subscription_failures_warn_once(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Retried each refresh, a failure warns once until schedules arrive again."""
    coordinator, _ = _failing_subscription(1)

    with caplog.at_level("DEBUG"):
        coordinator._departure_subscription_failed(1, {"payload": []})
        coordinator._departure_subscription_failed(1, {"payload": []})
    await asyncio.gather(*coordinator.tasks)

    assert [r.levelname for r in caplog.records].count("WARNING") == 1


def test_hold_from_a_replaced_subscription_is_ignored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only an empty list from the current subscription can confirm the cache."""
    coordinator, timers = _held_coordinator(monkeypatch)

    _received(coordinator, [])
    coordinator._departure_subscription += 1  # resubscribed meanwhile
    timers.calls[0][1](None)  # the old hold ends

    assert coordinator._departure_schedules == [{"id": "a"}]
    assert not coordinator._departure_refreshed.is_set()


def _unknown_list_coordinator(
    monkeypatch: pytest.MonkeyPatch, on_subscribe: Any = None
) -> tuple[VehicleCoordinator, _Timers]:
    """A coordinator whose schedules haven't arrived, about to subscribe."""
    coordinator, timers = _held_coordinator(monkeypatch)
    coordinator._departure_schedules = None
    coordinator._departure_subscribe_lock = asyncio.Lock()
    coordinator._unsub_departure_handler = None
    coordinator._shutting_down = False

    async def subscribe(vehicle_id: str, callback: Any, **kwargs: Any) -> AsyncMock:
        if on_subscribe:
            on_subscribe(coordinator)
        return AsyncMock()

    coordinator.api = MagicMock(
        subscribe_for_departure_schedules=AsyncMock(side_effect=subscribe)
    )
    return coordinator, timers


async def test_no_list_after_subscribing_means_no_schedules(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rivian sends no list at all to a vehicle without departure schedules.

    So the schedules, and the keyless button with them, would stay unknown.
    """
    coordinator, timers = _unknown_list_coordinator(monkeypatch)

    await coordinator._subscribe_departure_schedules()

    assert len(timers.calls) == 1
    assert timers.calls[0][0] == coordinator_module.DEPARTURE_NO_LIST_WAIT
    assert coordinator._departure_schedules is None  # not before the wait is up

    timers.calls[0][1](None)  # nothing came

    assert coordinator._departure_schedules == []
    assert coordinator._departure_refreshed.is_set()
    assert not coordinator._departure_stale
    coordinator.async_update_listeners.assert_called_once()


async def test_list_arriving_ends_the_wait_for_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A vehicle's schedules arriving, however late, are used as they are."""
    coordinator, timers = _unknown_list_coordinator(monkeypatch)
    await coordinator._subscribe_departure_schedules()

    _received(coordinator, [{"id": "a"}])

    timers.calls[0][2].assert_called_once()  # the wait is cancelled
    assert coordinator._departure_schedules == [{"id": "a"}]


@pytest.mark.parametrize(
    ("arrives", "schedules", "holds"),
    [([{"id": "a"}], [{"id": "a"}], 0), ([], None, 1)],
    ids=["list", "empty-list"],
)
async def test_list_during_subscribe_needs_no_wait(
    monkeypatch: pytest.MonkeyPatch,
    arrives: list[Any],
    schedules: list[Any] | None,
    holds: int,
) -> None:
    """A list that came while subscribing is used, or held as usual if empty."""
    coordinator, timers = _unknown_list_coordinator(
        monkeypatch, lambda coordinator: _received(coordinator, arrives)
    )

    await coordinator._subscribe_departure_schedules()

    assert coordinator._departure_schedules == schedules
    assert len(timers.calls) == holds
    if holds:  # the empty list's own, shorter hold
        assert timers.calls[0][0] == coordinator_module.DEPARTURE_EMPTY_LIST_HOLD


async def test_no_wait_for_a_list_once_known_or_unsubscribed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Known schedules aren't replaced, and a failed subscribe is retried instead."""
    coordinator, timers = _unknown_list_coordinator(monkeypatch)
    coordinator._departure_schedules = [{"id": "a"}]
    await coordinator._subscribe_departure_schedules()
    assert not timers.calls

    coordinator, timers = _unknown_list_coordinator(monkeypatch)
    coordinator.api.subscribe_for_departure_schedules = AsyncMock(return_value=None)
    coordinator._departure_retry = None
    await coordinator._subscribe_departure_schedules()
    assert [call[0] for call in timers.calls] == [
        coordinator_module.DEPARTURE_RETRY_MIN
    ]


async def test_wait_for_a_list_from_a_replaced_subscription_is_ignored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Resubscribing cancels the wait; the new subscription waits again."""
    coordinator, timers = _unknown_list_coordinator(monkeypatch)
    await coordinator._subscribe_departure_schedules()

    await coordinator._subscribe_departure_schedules(force=True)

    timers.calls[0][2].assert_called_once()  # the first wait is cancelled
    assert len(timers.calls) == 2
    timers.calls[0][1](None)  # had it ended anyway
    assert coordinator._departure_schedules is None
    timers.calls[1][1](None)
    assert coordinator._departure_schedules == []


async def test_empty_list_during_the_wait_is_held_as_usual(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An empty list ends the wait for a list and gets the empty list's own hold.

    So a full list just after it still wins, however late in the wait it came.
    """
    coordinator, timers = _unknown_list_coordinator(monkeypatch)
    await coordinator._subscribe_departure_schedules()

    _received(coordinator, [])

    timers.calls[0][2].assert_called_once()  # the wait for a list is cancelled
    assert timers.calls[1][0] == coordinator_module.DEPARTURE_EMPTY_LIST_HOLD
    _received(coordinator, [{"id": "a"}])
    timers.calls[1][2].assert_called_once()
    assert coordinator._departure_schedules == [{"id": "a"}]


@pytest.mark.parametrize(
    ("schedules", "stale", "expect_empty", "waits"),
    [
        ([], True, False, True),
        ([{"id": "a"}], True, True, True),
        ([{"id": "a"}], True, False, False),
        ([], False, False, False),
    ],
    ids=["empty-after-feed-ended", "deleting-the-last", "had-schedules", "confirmed"],
)
async def test_silent_resubscribe_confirms_an_empty_list(
    monkeypatch: pytest.MonkeyPatch,
    schedules: list[Any],
    stale: bool,
    expect_empty: bool,
    waits: bool,
) -> None:
    """No list after resubscribing confirms an empty list, within the refresh wait.

    Otherwise a vehicle without schedules stays unconfirmed once its feed has ended
    or after HA deletes its last schedule, and every Precondition press fails. A
    list that had schedules isn't emptied by silence.
    """
    coordinator, timers = _unknown_list_coordinator(monkeypatch)
    coordinator._departure_schedules = schedules
    coordinator._departure_stale = stale
    coordinator._expect_empty_schedules = expect_empty

    await coordinator._subscribe_departure_schedules()

    assert len(timers.calls) == waits
    if waits:
        assert timers.calls[0][0] == coordinator_module.DEPARTURE_EMPTY_LIST_HOLD
        assert (
            coordinator_module.DEPARTURE_EMPTY_LIST_HOLD
            < coordinator_module.DEPARTURE_REFRESH_TIMEOUT
        )
        timers.calls[0][1](None)  # nothing came
        assert coordinator._departure_schedules == []
        assert not coordinator._departure_stale
        assert coordinator._departure_refreshed.is_set()


async def test_silence_after_a_create_waits_past_the_refresh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A create may have added a schedule, so silence soon after doesn't mean none.

    Otherwise a second Precondition press while the list is slow could add a second
    temporary schedule rather than move the first.
    """
    coordinator, timers = _unknown_list_coordinator(monkeypatch)
    coordinator._departure_schedules = []
    coordinator._departure_stale = True
    coordinator._departure_create_unconfirmed = True

    await coordinator._subscribe_departure_schedules()

    assert timers.calls[0][0] == coordinator_module.DEPARTURE_NO_LIST_WAIT
    assert (
        coordinator_module.DEPARTURE_NO_LIST_WAIT
        > coordinator_module.DEPARTURE_REFRESH_TIMEOUT
    )
    _received(coordinator, [{"id": "a"}])  # it did add one
    timers.calls[0][2].assert_called_once()
    assert coordinator._departure_schedules == [{"id": "a"}]
    assert not coordinator._departure_create_unconfirmed


async def test_create_is_unconfirmed_even_if_its_request_fails() -> None:
    """Rivian may apply a create whose request failed, so it's marked as sent."""
    coordinator = _schedule_coordinator()
    coordinator._departure_lock = asyncio.Lock()
    coordinator.api = MagicMock(
        create_departure_schedule=AsyncMock(side_effect=ClientError("closed"))
    )

    with pytest.raises(HomeAssistantError):
        await coordinator.create_departure_schedule({})

    assert coordinator._departure_create_unconfirmed
    assert coordinator._departure_stale


async def test_create_stays_unconfirmed_after_a_list_during_its_request() -> None:
    """A list that arrived while the create was pending may predate it."""
    coordinator = _schedule_coordinator()
    coordinator._departure_lock = asyncio.Lock()
    coordinator._departure_refreshed = asyncio.Event()
    coordinator._departure_schedules = []
    coordinator._precondition_pending = []
    coordinator._precondition_ids = {}
    coordinator.async_update_listeners = MagicMock()
    response = MagicMock()
    response.json = AsyncMock(
        return_value={"data": {"createDepartureSchedule": {"success": True}}}
    )

    async def request(*args: Any) -> MagicMock:
        coordinator._apply_departure_schedules([])  # such as a held empty list
        return response

    coordinator.api = MagicMock(create_departure_schedule=request)
    marked_when_refreshing = []

    async def subscribe(force: bool = False) -> None:
        marked_when_refreshing.append(coordinator._departure_create_unconfirmed)
        coordinator._departure_refreshed.set()

    coordinator._subscribe_departure_schedules = subscribe

    await coordinator.create_departure_schedule({})

    assert marked_when_refreshing == [True]


async def test_refresh_after_the_feed_ended_succeeds_without_a_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A read after the feed ended, such as a Precondition press, isn't refused."""
    coordinator, timers = _unknown_list_coordinator(monkeypatch)
    coordinator._departure_schedules = []
    coordinator._departure_stale = True  # as the feed ending leaves it

    refresh = asyncio.ensure_future(coordinator._ensure_fresh_departure_schedules())
    for _ in range(5):
        await asyncio.sleep(0)
    assert not refresh.done()  # waiting for the list
    timers.calls[-1][1](None)  # none came

    await asyncio.wait_for(refresh, 1)
    assert coordinator._departure_schedules == []
    assert not coordinator._departure_stale


@pytest.mark.parametrize(
    ("result", "key"),
    [
        (
            {"data": {"createDepartureSchedule": {"success": False}}},
            "schedule_rejected",
        ),
        ({"data": {"createDepartureSchedule": None}}, "schedule_unconfirmed"),
        ({"data": None}, "schedule_unconfirmed"),
        ({"data": ["unexpected"]}, "schedule_unconfirmed"),
        ({"data": {"createDepartureSchedule": ["unexpected"]}}, "schedule_unconfirmed"),
    ],
    ids=["failed", "no-result", "no-data", "unexpected-data", "unexpected-result"],
)
async def test_only_an_explicit_failure_is_rejected(
    monkeypatch: pytest.MonkeyPatch, result: dict[str, Any], key: str
) -> None:
    """No result, such as partial data with an error, may follow a write."""
    monkeypatch.setattr(coordinator_module, "HomeAssistantError", _TranslatedError)
    coordinator = _schedule_coordinator()
    response = MagicMock()
    response.json = AsyncMock(return_value=result)

    async def request() -> MagicMock:
        return response

    with pytest.raises(_TranslatedError) as err:
        await coordinator._departure_schedule_mutation(
            "createDepartureSchedule", request()
        )
    assert err.value.translation_key == key


async def test_update_keeps_settings_it_doesnt_name() -> None:
    """A temperature-only update sends the schedule's other settings unchanged."""
    coordinator = _schedule_coordinator()
    coordinator._departure_lock = asyncio.Lock()
    coordinator._departure_schedules = [
        {
            "id": "S1",
            "name": "Weekdays",
            "isEnabled": True,
            "occurrence": {
                "__typename": "RepeatsWeekly",
                "days": ["Monday"],
                "startsAtMin": 450,
            },
            "departureSettings": {
                "shouldOverrideChargeSchedule": False,
                "comfortSettings": {
                    "cabinTempCelsius": 21,
                    "frontDefogDefrost": "Defrost",
                    "surfaceHeatVentLevels": {"frontLeftSeat": "Heat2"},
                },
            },
        }
    ]
    coordinator._ensure_fresh_departure_schedules = AsyncMock()
    coordinator._departure_schedule_mutation = AsyncMock()
    coordinator.api = MagicMock()

    await coordinator.update_departure_schedule(
        "S1", {"departureSettings": {"comfortSettings": {"cabinTempCelsius": 23}}}
    )

    sent = coordinator.api.update_departure_schedule.call_args.args[2]
    comfort = sent["departureSettings"]["comfortSettings"]
    assert comfort == {
        "cabinTempCelsius": 23,
        "frontDefogDefrost": "Defrost",
        "surfaceHeatVentLevels": {"frontLeftSeat": "Heat2"},
    }
    assert sent["repeatsWeekly"] == {"days": ["Monday"], "startsAtMin": 450}
    assert sent["name"] == "Weekdays"


async def test_ending_the_feed_retires_its_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Once unsubscribed, a held empty list from it can't remove every switch.

    And the next read-modify-write gets a fresh list, so it can't undo an edit
    made in the app while the feed was down.
    """
    coordinator, timers = _held_coordinator(monkeypatch)
    coordinator._departure_subscribe_lock = asyncio.Lock()
    coordinator._unsub_departure_handler = AsyncMock()
    for name in ("_unsub_parallax", "_unsub_handler", "_unsub_location"):
        setattr(coordinator, name, None)
    coordinator.api = MagicMock(_ws_monitor=None)

    _received(coordinator, [])
    await coordinator._unsubscribe()
    timers.calls[0][1](None)  # the hold would have ended

    timers.calls[0][2].assert_called_once()  # cancelled
    assert coordinator._departure_schedules == [{"id": "a"}]
    assert coordinator._departure_stale


async def test_ending_the_feed_marks_a_confirmed_list_stale(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no more updates, the next read-modify-write gets a fresh list."""
    coordinator, _ = _held_coordinator(monkeypatch)
    coordinator._departure_subscribe_lock = asyncio.Lock()
    coordinator._unsub_departure_handler = AsyncMock()
    for name in ("_unsub_parallax", "_unsub_handler", "_unsub_location"):
        setattr(coordinator, name, None)
    coordinator.api = MagicMock(_ws_monitor=None)

    _received(coordinator, [{"id": "b"}])
    assert not coordinator._departure_stale

    await coordinator._unsubscribe()
    assert coordinator._departure_stale


class _Drivers:
    def __init__(self, device: dict[str, Any] | None) -> None:
        self.device = device

    def get_device_details(self, identity_id: str) -> dict[str, Any] | None:
        return self.device


@pytest.mark.parametrize(
    ("identity_id", "device", "paired"),
    [
        (None, None, False),
        ("identity", None, False),
        ("identity", {"isPaired": False}, False),
        ("identity", {"isPaired": True}, True),
        ("identity", {"isPaired": True, "isEnabled": True}, True),
        ("identity", {"isPaired": True, "isEnabled": False}, False),
    ],
    ids=[
        "not-enrolled",
        "enrolled-no-device",
        "enrolled-unpaired",
        "paired",
        "paired-enabled",
        "paired-disabled",
    ],
)
def test_has_paired_phone(
    identity_id: str | None, device: dict[str, Any] | None, paired: bool
) -> None:
    """Keyless controls depend on completed pairing, not on enrollment alone."""
    coordinator = _coordinator({})
    coordinator.drivers_coordinator = _Drivers(device)
    assert coordinator.has_paired_phone(identity_id) is paired


class _Timers:
    """Capture async_call_later calls in place of Home Assistant's scheduler."""

    def __init__(self) -> None:
        self.calls: list[tuple[float, Any, MagicMock]] = []

    def __call__(self, hass: Any, delay: float, action: Any) -> MagicMock:
        cancel = MagicMock()
        self.calls.append((delay, action, cancel))
        return cancel


async def test_overlapping_departure_subscribes_open_one() -> None:
    """A refresh during a mutation's resubscribe doesn't open a second one."""
    coordinator = _coordinator({})
    coordinator._unsub_departure_handler = None
    coordinator._departure_subscribe_lock = asyncio.Lock()
    coordinator._departure_subscription = 0
    coordinator._empty_list_hold = None
    coordinator._no_list_wait = None
    coordinator._departure_create_unconfirmed = False
    coordinator._shutting_down = False
    # known and confirmed, so there's no wait for a list
    coordinator._departure_schedules = []
    coordinator._departure_stale = False

    async def subscribe(vehicle_id: str, callback: Any, **kwargs: Any) -> AsyncMock:
        await asyncio.sleep(0)
        return AsyncMock()

    coordinator.api = MagicMock(
        subscribe_for_departure_schedules=AsyncMock(side_effect=subscribe)
    )

    await asyncio.gather(
        coordinator._subscribe_departure_schedules(),
        coordinator._subscribe_departure_schedules(),
    )

    coordinator.api.subscribe_for_departure_schedules.assert_awaited_once()


class _TranslatedError(Exception):
    """Stands in for Home Assistant's errors, keeping their translation details."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args)
        self.translation_key = kwargs.get("translation_key")
        self.translation_placeholders = kwargs.get("translation_placeholders")


def _model_coordinator(
    model: str, supported_features: list[str] | None = None
) -> VehicleCoordinator:
    return VehicleCoordinator(
        hass=MagicMock(),
        config_entry=MagicMock(),
        client=MagicMock(),
        vehicle_id="V",
        model=model,
        supported_features=supported_features,
    )


@pytest.mark.parametrize(
    ("model", "features", "supported"),
    [
        ("R1T", ["SCHED_DPRT", "WINDOWS_CMD"], True),
        ("R2", ["LIFTGATE_CMD"], False),
        # the feature decides, like in the Rivian app
        ("R1S", ["WINDOWS_CMD"], False),
        ("R2", ["SCHED_DPRT"], True),
    ],
)
def test_departure_schedule_support_by_feature(
    model: str, features: list[str], supported: bool
) -> None:
    """Vehicles with SCHED_DPRT have departure schedules; the R2 doesn't list it."""
    coordinator = _model_coordinator(model, features)
    assert coordinator.supports_departure_schedules is supported


@pytest.mark.parametrize(
    ("model", "supported"),
    [("R1T", True), ("R1S", True), ("R2", False)],
)
def test_departure_schedule_support_by_model(model: str, supported: bool) -> None:
    """Without a feature list, the R2 has no departure schedules."""
    assert _model_coordinator(model).supports_departure_schedules is supported


async def test_r2_doesnt_subscribe_to_departure_schedules() -> None:
    """Rivian never sends an R2 a list, which left its schedules out of sync."""
    coordinator = _model_coordinator("R2")
    coordinator.api = MagicMock(subscribe_for_departure_schedules=AsyncMock())

    await coordinator._subscribe_departure_schedules(force=True)

    coordinator.api.subscribe_for_departure_schedules.assert_not_awaited()


@pytest.mark.parametrize(
    "action",
    [
        lambda coordinator: coordinator.precondition_now(),
        lambda coordinator: coordinator.create_departure_schedule({}),
        lambda coordinator: coordinator.update_departure_schedule("S", {}),
        lambda coordinator: coordinator.delete_departure_schedule("S"),
    ],
    ids=["precondition", "create", "update", "delete"],
)
async def test_r2_departure_actions_say_its_unsupported(
    monkeypatch: pytest.MonkeyPatch, action: Any
) -> None:
    """Rather than that the schedules are out of sync, which retrying won't fix."""
    monkeypatch.setattr(coordinator_module, "ServiceValidationError", _TranslatedError)
    coordinator = _model_coordinator("R2")
    coordinator.api = MagicMock()

    with pytest.raises(_TranslatedError) as err:
        await action(coordinator)

    assert err.value.translation_key == "departure_schedules_unsupported"
    assert err.value.translation_placeholders == {"model": "R2"}
    # no create, update or delete reached Rivian
    assert not coordinator.api.mock_calls


def test_fast_key_polling_backs_off_on_errors() -> None:
    """Errors back off from the per-minute key polling, and success returns to it."""
    from datetime import timedelta

    drivers = object.__new__(coordinator_module.DriverKeyCoordinator)
    drivers.update_interval = timedelta(minutes=15)
    drivers._schedule_refresh = MagicMock()
    drivers.async_request_refresh = MagicMock()
    drivers.config_entry = MagicMock()
    drivers.hass = MagicMock()
    drivers.data = {"getVehicle": {}}

    drivers.async_set_poll_interval(60)
    assert drivers.update_interval == timedelta(seconds=60)

    drivers._error_count = 2
    drivers._set_update_interval()
    assert drivers.update_interval == timedelta(seconds=240)

    drivers._error_count = 0
    drivers._set_update_interval()
    assert drivers.update_interval == timedelta(seconds=60)
    # the successful fetch that ended the errors isn't followed by another
    drivers.async_request_refresh.assert_not_called()

    drivers.async_set_poll_interval(None)
    assert drivers.update_interval == timedelta(minutes=15)
