"""Tests for finding the vehicle to pair a phone key with."""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.rivian import pairing
from custom_components.rivian.pairing import (
    async_forget_proxy_bond,
    async_wait_for_vehicle,
    describe_sensor,
    is_local_bluez_device,
    is_phone_key_advertisement,
)

SERVICE_UUID = "01234567-89ab-cdef-0123-456789abcdef"


def _advertisement(
    name: str | None, service_uuids: list[str], sensor: bytes | None = None
) -> SimpleNamespace:
    return SimpleNamespace(
        advertisement=SimpleNamespace(local_name=name),
        service_uuids=service_uuids,
        manufacturer_data={} if sensor is None else {2369: sensor},
    )


@pytest.mark.parametrize(
    ("advertisement", "expected"),
    [
        (_advertisement("Rivian Phone Key", []), True),
        (_advertisement(None, [SERVICE_UUID]), True),
        (_advertisement(None, ["00000000-89ab-cdef-0123-456789abcdef"]), False),
        (_advertisement("Rivian Phone", []), False),
        (_advertisement(None, []), False),
        (_advertisement(None, [SERVICE_UUID], bytes.fromhex("010103aabbcc")), True),
        (_advertisement(None, [SERVICE_UUID], bytes.fromhex("010204aabbcc")), False),
        (_advertisement(None, [SERVICE_UUID], bytes([0xC3])), True),
        (_advertisement(None, [SERVICE_UUID], bytes([0x92])), False),
        (_advertisement(None, [SERVICE_UUID], bytes.fromhex("010003aabbcc")), True),
    ],
    ids=[
        "gen1-name",
        "gen2-service",
        "other-vehicle",
        "other-name",
        "nothing",
        "primary-radio",
        "secondary-radio",
        "compact-primary",
        "compact-secondary",
        "no-role",
    ],
)
def test_is_phone_key_advertisement(
    monkeypatch: pytest.MonkeyPatch, advertisement: SimpleNamespace, expected: bool
) -> None:
    """Gen 1 R1s match by name, Gen 2 R1s and R2s by service UUID and primary radio."""
    # the client is stubbed in tests, so give it the name Gen 1 R1s advertise
    monkeypatch.setattr(
        pairing.rivian_ble, "DEVICE_LOCAL_NAME", "Rivian Phone Key", raising=False
    )
    assert is_phone_key_advertisement(advertisement, SERVICE_UUID) is expected


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        (bytes([0xC3]), "primary exterior radio, node 3 (c3)"),
        (bytes([0x92]), "secondary interior radio, node 2 (92)"),
        (bytes([1, 1, 0]), "primary exterior radio, node 0 (010100)"),
        (bytes([2, 2, 5]), "secondary interior radio, node 5 (020205)"),
        (None, "no Rivian manufacturer data"),
    ],
    ids=[
        "compact-primary",
        "compact-secondary",
        "full-primary",
        "full-secondary",
        "none",
    ],
)
def test_describe_sensor(data: bytes | None, expected: str) -> None:
    """The radio's role comes from Rivian's manufacturer data, as in the app."""
    service_info = SimpleNamespace(
        manufacturer_data={} if data is None else {pairing.RIVIAN_MANUFACTURER_ID: data}
    )
    assert describe_sensor(service_info) == expected


@pytest.mark.parametrize(
    ("details", "expected"),
    [
        (
            {
                "source": "00:11:22:33:44:55",
                "path": "/org/bluez/hci0/dev_AA_BB_CC_DD_EE_FF",
                "props": {"Adapter": "/org/bluez/hci0"},
            },
            True,
        ),
        ({"source": "66:77:88:99:AA:BB", "address_type": 1}, False),
        (None, False),
    ],
    ids=["local-adapter", "proxy", "no-details"],
)
def test_is_local_bluez_device(details: object, expected: bool) -> None:
    """Only a device found by a local BlueZ adapter gets BlueZ set to pairable."""
    assert is_local_bluez_device(SimpleNamespace(details=details)) is expected


class _FakeBluetooth:
    """Stands in for Home Assistant's Bluetooth API in the vehicle search."""

    def __init__(self, now: float, history: list[SimpleNamespace]) -> None:
        self.now = now
        self.history = history
        self.callback = None
        self.unregistered = False

    def MONOTONIC_TIME(self) -> float:
        return self.now

    def async_register_callback(self, hass, callback, match_dict, mode):
        self.callback = callback
        # like Home Assistant, replay the stored advertisements at once
        for service_info in self.history:
            callback(service_info, None)

        def _unregister() -> None:
            self.unregistered = True

        return _unregister

    async def async_request_active_scan(self, hass, duration) -> None:
        await asyncio.sleep(duration)

    def async_discovered_service_info(self, hass, connectable=True):
        return list(self.history)


def _service_info(address: str, time: float) -> SimpleNamespace:
    return SimpleNamespace(address=address, time=time)


@pytest.fixture(autouse=True)
def _scanning_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    """Give the stubbed Bluetooth component its scanning modes."""
    monkeypatch.setattr(
        pairing, "BluetoothScanningMode", SimpleNamespace(ACTIVE="active")
    )


def _hass() -> SimpleNamespace:
    loop = asyncio.get_running_loop()
    return SimpleNamespace(loop=loop, async_create_task=loop.create_task)


async def test_wait_for_vehicle_skips_old_advertisement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A replayed advertisement from minutes ago isn't taken; a new one is."""
    fake = _FakeBluetooth(1000.0, [_service_info("old", 1000.0 - 245)])
    monkeypatch.setattr(pairing, "bluetooth", fake)
    hass = _hass()

    async def _advertise_later() -> None:
        await asyncio.sleep(0.01)
        fake.callback(_service_info("new", 1000.0), None)

    hass.loop.create_task(_advertise_later())
    found = await async_wait_for_vehicle(hass, lambda _info: True, timeout=1)
    assert found.address == "new"
    assert fake.unregistered


async def test_wait_for_vehicle_finds_repeat_in_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A vehicle whose advertisement only refreshed the history is still found."""
    fake = _FakeBluetooth(1000.0, [_service_info("car", 1000.0 - 245)])
    monkeypatch.setattr(pairing, "bluetooth", fake)
    monkeypatch.setattr(pairing, "PAIRING_SEARCH_POLL_INTERVAL", 0.01)
    hass = _hass()

    async def _refresh_history() -> None:
        await asyncio.sleep(0.02)
        # an identical repeat: the history is updated, but no callback is made
        fake.history = [_service_info("car", 1000.0)]

    hass.loop.create_task(_refresh_history())
    found = await async_wait_for_vehicle(hass, lambda _info: True, timeout=1)
    assert found.address == "car"


async def test_wait_for_vehicle_times_out(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without a recent advertisement the search gives up."""
    fake = _FakeBluetooth(1000.0, [_service_info("old", 1000.0 - 245)])
    monkeypatch.setattr(pairing, "bluetooth", fake)
    monkeypatch.setattr(pairing, "PAIRING_SEARCH_POLL_INTERVAL", 0.01)
    with pytest.raises(TimeoutError):
        await async_wait_for_vehicle(_hass(), lambda _info: True, timeout=0.05)
    assert fake.unregistered


class _FakeBleakClient:
    """Connected bleak client whose unpair does what the test asks."""

    def __init__(self, unpair: object) -> None:
        self._unpair = unpair
        self.unpaired = False
        self.disconnected = 0

    async def unpair(self) -> None:
        if isinstance(self._unpair, Exception):
            raise self._unpair
        if self._unpair == "hang":
            await asyncio.Event().wait()
        self.unpaired = True

    async def disconnect(self) -> None:
        self.disconnected += 1


@pytest.mark.parametrize(
    ("unpair", "unpaired"),
    [(None, True), (RuntimeError("no bond"), False), ("hang", False)],
    ids=["removed", "no-bond", "no-reply"],
)
async def test_forget_proxy_bond(
    monkeypatch: pytest.MonkeyPatch, unpair: object, unpaired: bool
) -> None:
    """The bond is removed while connected; failures and silence are ignored."""
    client = _FakeBleakClient(unpair)
    connect = AsyncMock(return_value=client)
    monkeypatch.setattr(pairing, "establish_connection", connect)
    monkeypatch.setattr(pairing, "PROXY_UNPAIR_TIMEOUT", 0.01)
    await async_forget_proxy_bond(SimpleNamespace(name=None, address="proxy"))
    assert connect.call_args.args[0] is pairing.BleakClient
    assert connect.call_args.kwargs["max_attempts"] == 1
    assert client.unpaired is unpaired
    assert client.disconnected == 1


async def test_forget_proxy_bond_no_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Not reaching the vehicle is left to pairing to report."""
    monkeypatch.setattr(
        pairing, "establish_connection", AsyncMock(side_effect=TimeoutError())
    )
    await async_forget_proxy_bond(SimpleNamespace(name=None, address="proxy"))


VAS_ID = "vas"


def _vehicle_advertisement(
    address: str, local: bool = False, name: str | None = None
) -> SimpleNamespace:
    """A vehicle's advertisement, found by a local adapter or a proxy.

    A Gen 2 R1 or R2 has no name; a Gen 1 R1 in Set up has its name too.
    """
    details = {"props": {}} if local else {"source": "proxy"}
    return SimpleNamespace(
        address=address,
        rssi=-70,
        device=SimpleNamespace(address=address, name=name, details=details),
        advertisement=SimpleNamespace(local_name=name),
        service_uuids=[SERVICE_UUID],
    )


def _pairing_env(
    monkeypatch: pytest.MonkeyPatch, found: list[Any], pair: Any
) -> AsyncMock:
    """Stub the search, which returns `found` in turn, and the client's pairing."""

    async def wait(hass: Any, accept: Any) -> Any:
        if not found:
            raise TimeoutError
        service_info = found.pop(0)
        assert accept(service_info)
        return service_info

    pair_phone = AsyncMock(side_effect=pair)
    monkeypatch.setattr(pairing, "async_wait_for_vehicle", wait)
    monkeypatch.setattr(pairing, "log_matching_advertisements", lambda *args: None)
    monkeypatch.setattr(pairing, "async_forget_proxy_bond", AsyncMock())

    async def unless_moved(hass: Any, known: Any, pairing: Any) -> bool:
        return await pairing

    monkeypatch.setattr(pairing, "async_pair_unless_moved", unless_moved)
    monkeypatch.setattr(pairing, "primary_radio_addresses", lambda hass: set())
    monkeypatch.setattr(pairing, "is_phone_key_advertisement", lambda *args: True)
    monkeypatch.setattr(
        pairing.rivian_ble,
        "vehicle_service_uuid",
        lambda vas: SERVICE_UUID,
        raising=False,
    )
    monkeypatch.setattr(
        pairing.rivian_ble, "DEVICE_LOCAL_NAME", "Rivian Phone Key", raising=False
    )
    monkeypatch.setattr(pairing.rivian_ble, "pair_phone", pair_phone, raising=False)
    monkeypatch.setattr(
        pairing.rivian_ble,
        "set_bluez_pairable",
        AsyncMock(return_value=True),
        raising=False,
    )
    return pair_phone


async def _pair(hass: Any = None) -> pairing.PairingResult:
    return await pairing.async_pair_vehicle(
        hass or SimpleNamespace(data={}),
        "vehicle",
        VAS_ID,
        "vehicle-key",
        "phone",
        "private",
    )


@pytest.mark.parametrize(
    ("found", "paired", "expected"),
    [
        ([], True, pairing.PairingResult.NOT_FOUND),
        (["proxy"], True, pairing.PairingResult.PAIRED),
        (["proxy"], False, pairing.PairingResult.FAILED),
        (["local"], False, pairing.PairingResult.LOCAL_ADAPTER),
    ],
    ids=["not-found", "paired", "failed", "local-adapter"],
)
async def test_pair_vehicle_result(
    monkeypatch: pytest.MonkeyPatch,
    found: list[str],
    paired: bool,
    expected: pairing.PairingResult,
) -> None:
    """Each way pairing ends has its own result, for the flow to explain."""
    _pairing_env(
        monkeypatch,
        [_vehicle_advertisement(f"AA:{kind}", local=kind == "local") for kind in found],
        lambda *args, **kwargs: paired,
    )
    hass = SimpleNamespace(data={})
    assert await _pair(hass) is expected
    # only a bond starts the frequent checks for Rivian's confirmation
    assert bool(pairing.bond_poll_remaining(hass, "vehicle")) is (
        expected is pairing.PairingResult.PAIRED
    )


async def test_gen1_failing_through_local_adapter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Gen 1 R1, which a local adapter can pair with, isn't told to use a proxy."""
    _pairing_env(
        monkeypatch,
        [_vehicle_advertisement("AA:local", local=True, name="Rivian Phone Key")],
        lambda *args, **kwargs: False,
    )
    assert await _pair() is pairing.PairingResult.FAILED


def test_bond_poll_window(monkeypatch: pytest.MonkeyPatch) -> None:
    """The key is checked often for a while after a bond, then not."""
    hass = SimpleNamespace(data={})
    now = [1000.0]
    monkeypatch.setattr(pairing.time, "monotonic", lambda: now[0])
    assert pairing.bond_poll_remaining(hass, "vehicle") == 0

    pairing.async_mark_bonded(hass, "vehicle")
    assert pairing.bond_poll_remaining(hass, "vehicle") == (
        pairing.UNCONFIRMED_POLL_DURATION
    )
    now[0] += pairing.UNCONFIRMED_POLL_DURATION - 1
    assert pairing.bond_poll_remaining(hass, "vehicle") == 1
    now[0] += 1
    assert pairing.bond_poll_remaining(hass, "vehicle") == 0

    pairing.async_mark_bonded(hass, "vehicle")
    pairing.async_forget_bond(hass, "vehicle")
    assert pairing.bond_poll_remaining(hass, "vehicle") == 0


def test_stop_unconfirmed_polling(monkeypatch: pytest.MonkeyPatch) -> None:
    """Once the window ends, the key is checked at the usual interval again.

    The repair issue goes back to asking to pair.
    """
    from custom_components import rivian as integration

    update_issue = MagicMock()
    monkeypatch.setattr(integration, "async_update_pair_issue", update_issue)
    hass = SimpleNamespace(data={})
    entry = SimpleNamespace(entry_id="entry")
    pairing.async_mark_bonded(hass, "vehicle")
    hass.data[pairing.DATA_BONDED]["vehicle"] -= pairing.UNCONFIRMED_POLL_DURATION
    drivers = MagicMock(vehicle_id="vehicle")
    integration._async_stop_unconfirmed_polling(hass, entry, drivers, "R1T", None)
    drivers.async_set_poll_interval.assert_called_once_with(None)
    assert pairing.bond_poll_remaining(hass, "vehicle") == 0
    update_issue.assert_called_once_with(hass, entry, "vehicle", "R1T", True)


def test_newer_bond_keeps_unconfirmed_polling(monkeypatch: pytest.MonkeyPatch) -> None:
    """Paired again before the window ended: checked often until the new one's end."""
    from custom_components import rivian as integration

    update_issue = MagicMock()
    monkeypatch.setattr(integration, "async_update_pair_issue", update_issue)
    call_later = MagicMock()
    monkeypatch.setattr(integration, "async_call_later", call_later)
    hass = SimpleNamespace(data={})
    entry = MagicMock()
    pairing.async_mark_bonded(hass, "vehicle")
    drivers = MagicMock(vehicle_id="vehicle")
    integration._async_stop_unconfirmed_polling(hass, entry, drivers, "R1T", None)
    drivers.async_set_poll_interval.assert_not_called()
    update_issue.assert_not_called()
    assert pairing.bond_poll_remaining(hass, "vehicle") > 0
    assert call_later.call_args.args[1] > pairing.UNCONFIRMED_POLL_DURATION - 5
    entry.async_on_unload.assert_called_once_with(call_later.return_value)


@pytest.mark.parametrize(
    ("unconfirmed", "translation_key"),
    [(False, "pair_vehicle"), (True, "pair_vehicle_unconfirmed")],
)
def test_pair_issue_while_unconfirmed(
    monkeypatch: pytest.MonkeyPatch, unconfirmed: bool, translation_key: str
) -> None:
    """While Rivian hasn't confirmed a bonded key, the issue says to wait."""
    create = MagicMock()
    monkeypatch.setattr(pairing.ir, "async_create_issue", create, raising=False)
    entry = SimpleNamespace(entry_id="entry")
    pairing.async_update_pair_issue(
        SimpleNamespace(), entry, "vehicle", "R1T", True, unconfirmed
    )
    kwargs = create.call_args.kwargs
    assert kwargs["translation_key"] == translation_key
    assert kwargs["data"]["unconfirmed"] is unconfirmed
    # Linked to the entry, so Home Assistant removes it with the entry
    assert kwargs["config_entry_id"] == "entry"


def test_pair_issue_is_per_entry(monkeypatch: pytest.MonkeyPatch) -> None:
    """Another account's entry with the same vehicle doesn't clear this one's."""
    create, delete = MagicMock(), MagicMock()
    monkeypatch.setattr(pairing.ir, "async_create_issue", create, raising=False)
    monkeypatch.setattr(pairing.ir, "async_delete_issue", delete, raising=False)
    hass = SimpleNamespace()
    pairing.async_update_pair_issue(
        hass, SimpleNamespace(entry_id="B"), "vehicle", "R1T", True
    )
    pairing.async_update_pair_issue(
        hass, SimpleNamespace(entry_id="A"), "vehicle", "R1T", False
    )
    assert delete.call_args.args[2] != create.call_args.args[2]


async def test_pair_vehicle_cancel_releases_vehicle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Closing the dialog cancels pairing, after which it can start again."""
    started = asyncio.Event()

    async def hang(*args: Any, **kwargs: Any) -> bool:
        started.set()
        await asyncio.Event().wait()
        return True

    _pairing_env(
        monkeypatch,
        [_vehicle_advertisement("AA:01"), _vehicle_advertisement("AA:02")],
        hang,
    )
    task = asyncio.ensure_future(_pair())
    await started.wait()
    # a second attempt for the same vehicle waits its turn
    assert await _pair() is pairing.PairingResult.IN_PROGRESS
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert "vehicle" not in pairing._PAIRING


class _Flow(pairing.PairingFlowMixin):
    """A flow with the pairing steps, recording what it shows."""

    def __init__(self) -> None:
        self.hass = MagicMock()
        self.hass.config.location_name = "Home"
        self.hass.async_create_task = asyncio.ensure_future
        self._pair_entry = SimpleNamespace(entry_id="entry", options={})
        self._pair_target = pairing.PairTarget(
            "vehicle", "Truck", VAS_ID, "vehicle-key", "phone", "identity"
        )
        self.finished = False

    def async_show_progress(self, **kwargs: Any) -> dict[str, Any]:
        return {"type": "progress", **kwargs}

    def async_show_progress_done(self, next_step_id: str) -> dict[str, Any]:
        return {"type": "progress_done", "next_step_id": next_step_id}

    def async_show_menu(self, **kwargs: Any) -> dict[str, Any]:
        return {"type": "menu", **kwargs}

    async def _async_pair_finished(self) -> dict[str, Any]:
        return {"type": "create_entry"}


@pytest.mark.parametrize(
    ("result", "next_step"),
    [
        (pairing.PairingResult.PAIRED, "pair_done"),
        (pairing.PairingResult.UNCONFIRMED, "pair_unconfirmed"),
        (pairing.PairingResult.NOT_FOUND, "pair_not_found"),
        (pairing.PairingResult.FAILED, "pair_failed"),
        (pairing.PairingResult.LOCAL_ADAPTER, "pair_local_adapter"),
        (pairing.PairingResult.IN_PROGRESS, "pair_in_progress"),
        (RuntimeError("boom"), "pair_failed"),
    ],
)
async def test_pair_step_shows_progress_then_result(
    monkeypatch: pytest.MonkeyPatch, result: Any, next_step: str
) -> None:
    """The pair step shows progress until the task ends, then its result."""
    done = asyncio.Event()

    async def pair_and_confirm(*args: Any) -> pairing.PairingResult:
        await done.wait()
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(pairing, "async_pair_and_confirm", pair_and_confirm)
    update_issue = MagicMock()
    monkeypatch.setattr(pairing, "async_update_pair_issue", update_issue)
    flow = _Flow()

    shown = await flow.async_step_pair()
    assert shown["type"] == "progress"
    assert shown["progress_task"] is flow._pair_task
    done.set()
    await asyncio.sleep(0)
    await asyncio.sleep(0)

    shown = await flow.async_step_pair()
    assert shown == {"type": "progress_done", "next_step_id": next_step}
    assert flow._pair_task is None
    # a bond updates the issue at once, without waiting for the reload
    if result in (pairing.PairingResult.PAIRED, pairing.PairingResult.UNCONFIRMED):
        update_issue.assert_called_once_with(
            flow.hass,
            flow._pair_entry,
            "vehicle",
            "Truck",
            result is pairing.PairingResult.UNCONFIRMED,
            unconfirmed=True,
        )
    else:
        update_issue.assert_not_called()
    if next_step == "pair_done":
        # confirmed pairing finishes, reloading for the vehicle controls
        if result is pairing.PairingResult.PAIRED:
            assert await flow.async_step_pair_done() == {"type": "create_entry"}
            flow.hass.config_entries.async_schedule_reload.assert_called_once_with(
                "entry"
            )
    elif next_step == "pair_unconfirmed":
        # still in Set up: pair again at once, or finish
        menu = await flow.async_step_pair_unconfirmed()
        assert menu["menu_options"] == ["pair_check", "pair", "pair_done"]
    else:
        menu = await getattr(flow, f"async_step_{next_step}")()
        assert menu["menu_options"] == ["pair", "pair_later"]


async def test_pair_status_refreshes_dialog(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each pairing status is shown as the dialog refreshes, with progress."""
    statuses: list[str] = []

    async def pair_and_confirm(hass: Any, entry: Any, target: Any, on_status: Any):
        on_status("Looking for the vehicle in Set up…", 0.1)
        on_status("Connecting to the vehicle and pairing…", 0.5)
        return pairing.PairingResult.PAIRED

    monkeypatch.setattr(pairing, "async_pair_and_confirm", pair_and_confirm)
    flow = _Flow()
    flow.async_update_progress = MagicMock()
    flow.async_notify_flow_changed = MagicMock(
        side_effect=lambda: statuses.append(flow._pair_status)
    )

    await flow.async_step_pair()
    await flow._pair_task

    assert statuses == [
        "Looking for the vehicle in Set up…",
        "Connecting to the vehicle and pairing…",
    ]
    assert [call.args[0] for call in flow.async_update_progress.call_args_list] == [
        0.1,
        0.5,
    ]
    assert flow._pair_placeholders()["status"] == statuses[-1]


async def test_confirm_waits_for_rivian(monkeypatch: pytest.MonkeyPatch) -> None:
    """Rivian can take over 30 seconds to show the key, so it's checked again."""
    checks = iter([False, False, True])
    is_paired = AsyncMock(side_effect=lambda *args: next(checks))
    monkeypatch.setattr(pairing, "async_is_key_paired", is_paired)
    monkeypatch.setattr(pairing, "PAIRING_CONFIRM_INTERVAL", 0.001)
    target = _Flow()._pair_target

    result = await pairing.async_confirm_paired(SimpleNamespace(), None, target)

    assert result is pairing.PairingResult.PAIRED
    assert is_paired.await_count == 3


async def test_confirm_gives_up(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without confirmation within the timeout, the pairing is unconfirmed."""
    is_paired = AsyncMock(return_value=False)
    monkeypatch.setattr(pairing, "async_is_key_paired", is_paired)
    monkeypatch.setattr(pairing, "PAIRING_CONFIRM_INTERVAL", 0.001)
    monkeypatch.setattr(pairing, "PAIRING_CONFIRM_TIMEOUT", 0.003)

    result = await pairing.async_confirm_paired(
        SimpleNamespace(), None, _Flow()._pair_target
    )

    assert result is pairing.PairingResult.UNCONFIRMED
    assert is_paired.await_count >= 1


async def test_confirm_timeout_counts_slow_checks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The timeout includes the time each check takes, not only the waits."""

    async def slow_check(*args: Any) -> bool:
        await asyncio.sleep(0.02)
        return False

    is_paired = AsyncMock(side_effect=slow_check)
    monkeypatch.setattr(pairing, "async_is_key_paired", is_paired)
    monkeypatch.setattr(pairing, "PAIRING_CONFIRM_INTERVAL", 0.001)
    monkeypatch.setattr(pairing, "PAIRING_CONFIRM_TIMEOUT", 0.05)

    result = await pairing.async_confirm_paired(
        SimpleNamespace(), None, _Flow()._pair_target
    )

    assert result is pairing.PairingResult.UNCONFIRMED
    # by count it would be 50 checks
    assert is_paired.await_count <= 4


async def test_check_again_only_confirms(monkeypatch: pytest.MonkeyPatch) -> None:
    """Check again asks Rivian without pairing with the vehicle again."""
    confirm = AsyncMock(return_value=pairing.PairingResult.PAIRED)
    pair = AsyncMock()
    monkeypatch.setattr(pairing, "async_confirm_paired", confirm)
    monkeypatch.setattr(pairing, "async_pair_and_confirm", pair)
    flow = _Flow()

    shown = await flow.async_step_pair_check()
    await flow._pair_task

    assert shown["type"] == "progress"
    confirm.assert_awaited_once()
    pair.assert_not_called()


async def test_closing_after_bond_reloads(monkeypatch: pytest.MonkeyPatch) -> None:
    """Closing the dialog after the vehicle bonded reloads the entry once."""

    class _Base:
        def async_remove(self) -> None:
            pass

    class _ClosableFlow(_Flow, _Base):
        pass

    monkeypatch.setattr(
        pairing,
        "async_pair_and_confirm",
        AsyncMock(return_value=pairing.PairingResult.UNCONFIRMED),
    )
    flow = _ClosableFlow()
    await flow.async_step_pair()
    await flow._pair_task
    await flow.async_step_pair()

    flow.async_remove()
    flow.async_remove()

    flow.hass.config_entries.async_schedule_reload.assert_called_once_with("entry")


async def test_pair_step_logs_cancel(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Closing the dialog cancels pairing, which the log says."""

    async def pair_and_confirm(*args: Any) -> pairing.PairingResult:
        await asyncio.Event().wait()
        return pairing.PairingResult.PAIRED

    monkeypatch.setattr(pairing, "async_pair_and_confirm", pair_and_confirm)
    flow = _Flow()
    await flow.async_step_pair()
    await asyncio.sleep(0)
    with caplog.at_level(logging.DEBUG, logger=pairing.__name__):
        flow._pair_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await flow._pair_task
    assert f"Pairing with {flow._pair_target.name} was cancelled" in caplog.text


async def test_closing_while_confirming_waits_for_rivian(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Closing the dialog after the bond leaves the waiting issue and reloads."""
    monkeypatch.setattr(
        pairing,
        "async_pair_vehicle",
        AsyncMock(return_value=pairing.PairingResult.PAIRED),
    )
    confirming = asyncio.Event()

    async def confirm(*args: Any) -> pairing.PairingResult:
        confirming.set()
        await asyncio.Event().wait()
        return pairing.PairingResult.PAIRED

    monkeypatch.setattr(pairing, "async_confirm_paired", confirm)
    update_issue = MagicMock()
    monkeypatch.setattr(pairing, "async_update_pair_issue", update_issue)
    hass = MagicMock()
    entry = SimpleNamespace(entry_id="entry", options={"private_key": "key"})
    target = _Flow()._pair_target

    task = asyncio.ensure_future(pairing.async_pair_and_confirm(hass, entry, target))
    await confirming.wait()
    update_issue.assert_called_once_with(
        hass, entry, "vehicle", "Truck", True, unconfirmed=True
    )
    hass.config_entries.async_schedule_reload.assert_not_called()

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    hass.config_entries.async_schedule_reload.assert_called_once_with("entry")


def _heard(
    address: str, age: float, uuids: list[str] | None = None, primary: bool = True
) -> SimpleNamespace:
    """An advertisement from `address`'s interior radio, heard `age` seconds ago."""
    return SimpleNamespace(
        address=address,
        time=100.0 - age,
        service_uuids=[SERVICE_UUID] if uuids is None else uuids,
        device=SimpleNamespace(address=address),
        advertisement=SimpleNamespace(local_name=None),
        manufacturer_data={
            pairing.RIVIAN_MANUFACTURER_ID: bytes([0xD3 if primary else 0x93])
        },
    )


def _watch(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """Collect the callbacks registered for advertisements, with their matchers."""
    registered: list[Any] = []

    def register(hass: Any, callback: Any, matcher: Any, mode: Any) -> Any:
        registered.append([callback, matcher, True])
        return lambda: registered[-1].__setitem__(2, False)

    monkeypatch.setattr(pairing.bluetooth, "async_register_callback", register)
    return registered


def _hass() -> SimpleNamespace:
    return SimpleNamespace(
        loop=asyncio.get_running_loop(), async_create_task=asyncio.ensure_future
    )


async def test_pair_unless_moved(monkeypatch: pytest.MonkeyPatch) -> None:
    """A primary radio at an unknown address stops the attempt; others don't."""
    registered = _watch(monkeypatch)
    started, stopped = asyncio.Event(), asyncio.Event()

    async def hang() -> bool:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()
        return True

    paired = asyncio.ensure_future(
        pairing.async_pair_unless_moved(_hass(), {"old", "parked"}, hang())
    )
    await started.wait()
    callback, matcher, _ = registered[-1]
    assert matcher["manufacturer_id"] == pairing.RIVIAN_MANUFACTURER_ID
    callback(_heard("secondary", 0, primary=False), None)
    callback(_heard("old", 0), None)
    callback(_heard("parked", 0), None)
    await asyncio.sleep(0)
    assert not paired.done()
    callback(_heard("new", 0, uuids=[]), None)
    assert await paired == "new"
    assert stopped.is_set()
    assert registered[-1][2] is False


@pytest.mark.parametrize("result", [True, False])
async def test_pair_unless_moved_result(
    monkeypatch: pytest.MonkeyPatch, result: bool
) -> None:
    """Without a move, the pairing's own result is returned."""
    _watch(monkeypatch)

    async def pair() -> bool:
        return result

    assert await pairing.async_pair_unless_moved(_hass(), set(), pair()) is result


async def test_pair_unless_moved_cancelled(monkeypatch: pytest.MonkeyPatch) -> None:
    """Cancelling it, as closing the dialog does, cancels the pairing too."""
    registered = _watch(monkeypatch)
    started, stopped = asyncio.Event(), asyncio.Event()

    async def hang() -> bool:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()
        return True

    paired = asyncio.ensure_future(
        pairing.async_pair_unless_moved(_hass(), set(), hang())
    )
    await started.wait()
    paired.cancel()
    with pytest.raises(asyncio.CancelledError):
        await paired
    assert stopped.is_set()
    assert registered[-1][2] is False


async def test_pair_unless_moved_finishes_while_moving(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pairing that finishes as the move is noticed keeps its result."""
    registered = _watch(monkeypatch)

    async def pair() -> bool:
        registered[-1][0](_heard("new", 0), None)
        return True

    assert await pairing.async_pair_unless_moved(_hass(), set(), pair()) is True


@pytest.mark.parametrize(
    ("moves", "pair_phone_calls"),
    [(1, 0), (pairing.VEHICLE_ADDRESS_FOLLOWS, 1)],
    ids=["followed", "followed-to-the-limit"],
)
async def test_pair_vehicle_follows_moves(
    monkeypatch: pytest.MonkeyPatch, moves: int, pair_phone_calls: int
) -> None:
    """A vehicle that moves while connecting is looked for again, so many times."""
    found = [_vehicle_advertisement(f"AA:{n}") for n in range(moves + 1)]
    pair_phone = _pairing_env(monkeypatch, found, lambda *args, **kwargs: True)
    left = [moves]

    async def unless_moved(hass: Any, known: Any, pairing_: Any) -> bool | str:
        pairing_.close()
        if left[0]:
            left[0] -= 1
            return "moved"
        return True

    monkeypatch.setattr(pairing, "async_pair_unless_moved", unless_moved)
    assert await _pair() is pairing.PairingResult.PAIRED
    # past the follows, the last address is paired with without watching
    assert pair_phone.await_count == pair_phone_calls


@pytest.mark.parametrize(
    ("advertises_again", "expected", "searches"),
    [
        (True, pairing.PairingResult.PAIRED, 2),
        (False, pairing.PairingResult.FAILED, 2),
    ],
    ids=["old-address-back", "gone"],
)
async def test_pair_vehicle_old_address_after_move(
    monkeypatch: pytest.MonkeyPatch,
    advertises_again: bool,
    expected: pairing.PairingResult,
    searches: int,
) -> None:
    """After a follow, the old address is back only if it advertises again."""
    old = _vehicle_advertisement("AA:old")
    old.time = 100.0
    searched: list[None] = []
    _pairing_env(monkeypatch, [], lambda *args, **kwargs: True)
    monkeypatch.setattr(pairing.bluetooth, "MONOTONIC_TIME", lambda: 100.0)

    async def wait(hass: Any, accept: Any) -> Any:
        searched.append(None)
        if len(searched) > 1:
            old.time = 101.0 if advertises_again else 99.0
        if accept(old):
            return old
        raise TimeoutError

    monkeypatch.setattr(pairing, "async_wait_for_vehicle", wait)
    known: list[set[str]] = []
    results = iter(["other", True])

    async def unless_moved(hass: Any, known_: set[str], pairing_: Any) -> bool | str:
        known.append(known_)
        pairing_.close()
        return next(results)

    monkeypatch.setattr(pairing, "async_pair_unless_moved", unless_moved)
    assert await _pair() is expected
    assert len(searched) == searches
    # the vehicle's own address never counts as a move
    assert "AA:old" in known[0]


async def test_gen1_pairs_without_watching(monkeypatch: pytest.MonkeyPatch) -> None:
    """A Gen 1 R1 in Set up is paired with directly, without watching for moves."""
    _pairing_env(
        monkeypatch,
        [_vehicle_advertisement("AA:proxy", name="Rivian Phone Key")],
        lambda *args, **kwargs: True,
    )
    unless_moved = AsyncMock()
    monkeypatch.setattr(pairing, "async_pair_unless_moved", unless_moved)
    assert await _pair() is pairing.PairingResult.PAIRED
    unless_moved.assert_not_called()


async def test_pair_unless_moved_replayed(monkeypatch: pytest.MonkeyPatch) -> None:
    """A new address already stored when the watch starts counts as a move."""

    def register(hass: Any, callback: Any, matcher: Any, mode: Any) -> Any:
        callback(_heard("new", 3), None)
        return lambda: None

    monkeypatch.setattr(pairing.bluetooth, "async_register_callback", register)

    async def hang() -> bool:
        await asyncio.Event().wait()
        return True

    assert await pairing.async_pair_unless_moved(_hass(), {"old"}, hang()) == "new"
