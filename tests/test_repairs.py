"""Tests for the repair flow that pairs with a vehicle."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

from custom_components.rivian import pairing, repairs


def _flow(unconfirmed: bool) -> repairs.PairVehicleRepairFlow:
    flow = repairs.PairVehicleRepairFlow("entry", "vehicle", unconfirmed)
    flow.hass = MagicMock()
    flow.hass.config.location_name = "Home"
    flow._pair_target = pairing.PairTarget(
        "vehicle", "Truck", "vas", "vehicle-key", "phone", "identity"
    )
    flow.async_show_menu = lambda **kwargs: {"type": "menu", **kwargs}  # type: ignore[attr-defined]
    flow.async_abort = lambda reason: {"type": "abort", "reason": reason}  # type: ignore[attr-defined]
    return flow


async def test_fix_flow_knows_unconfirmed() -> None:
    """The issue's data says whether Rivian has yet to confirm a bonded key."""
    data: dict[str, Any] = {"entry_id": "entry", "vehicle_id": "vehicle"}
    flow = await repairs.async_create_fix_flow(
        SimpleNamespace(), "pair_vehicle_vehicle", {**data, "unconfirmed": True}
    )
    assert flow._unconfirmed  # type: ignore[attr-defined]
    flow = await repairs.async_create_fix_flow(
        SimpleNamespace(), "pair_vehicle_vehicle", data
    )
    assert not flow._unconfirmed  # type: ignore[attr-defined]


async def test_waiting_offers_check_pair_or_wait() -> None:
    """While waiting for Rivian, the flow offers to check, pair again or wait."""
    flow = _flow(unconfirmed=True)
    shown = await flow.async_step_pair_waiting()
    assert shown["step_id"] == "pair_waiting"
    assert shown["menu_options"] == ["pair_check", "pair", "pair_keep_waiting"]
    assert await flow.async_step_pair_keep_waiting() == {
        "type": "abort",
        "reason": "keep_waiting",
    }


async def test_done_while_unconfirmed_keeps_issue() -> None:
    """Finishing before Rivian confirms keeps the issue that says to wait."""
    flow = _flow(unconfirmed=False)
    flow.async_create_entry = lambda data: {"type": "create_entry"}  # type: ignore[method-assign]
    flow._pair_result = pairing.PairingResult.UNCONFIRMED
    assert await flow._async_pair_finished() == {
        "type": "abort",
        "reason": "keep_waiting",
    }
    flow._pair_result = pairing.PairingResult.PAIRED
    assert await flow._async_pair_finished() == {"type": "create_entry"}
