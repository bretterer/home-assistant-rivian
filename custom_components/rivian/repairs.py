"""Repairs for Rivian."""

from __future__ import annotations

from typing import Any

from homeassistant.components.repairs import (
    ConfirmRepairFlow,
    RepairsFlow,
    RepairsFlowResult,
)
from homeassistant.core import HomeAssistant

from .const import ISSUE_PAIR_VEHICLE, ISSUE_RATE_LIMITED
from .coordinator import UserCoordinator
from .helpers import get_rivian_api_from_entry
from .pairing import PairingFlowMixin, PairingResult, get_pair_target


async def async_create_fix_flow(
    hass: HomeAssistant, issue_id: str, data: dict[str, Any] | None
) -> RepairsFlow:
    """Create a flow to fix an issue."""
    if issue_id.startswith(ISSUE_RATE_LIMITED) and data:
        return RateLimitedRepairFlow(data["entry_id"])
    if issue_id.startswith(ISSUE_PAIR_VEHICLE) and data:
        return PairVehicleRepairFlow(
            str(data["entry_id"]),
            str(data["vehicle_id"]),
            bool(data.get("unconfirmed")),
        )
    return ConfirmRepairFlow()


class RateLimitedRepairFlow(ConfirmRepairFlow):
    """Log in again, starting a new session without the rate limit."""

    def __init__(self, entry_id: str) -> None:
        """Initialize the flow."""
        self._entry_id = entry_id

    async def async_step_confirm(
        self, user_input: dict[str, str] | None = None
    ) -> RepairsFlowResult:
        """Start the reauth flow once confirmed."""
        if user_input is not None and (
            entry := self.hass.config_entries.async_get_entry(self._entry_id)
        ):
            entry.async_start_reauth(self.hass)
        return await super().async_step_confirm(user_input)


class PairVehicleRepairFlow(PairingFlowMixin, RepairsFlow):
    """Pair with a vehicle that has Home Assistant's phone key enrolled."""

    def __init__(
        self, entry_id: str, vehicle_id: str, unconfirmed: bool = False
    ) -> None:
        """Initialize the flow.

        With `unconfirmed`, the vehicle has bonded and Rivian has yet to confirm
        the key, so the flow starts by offering to check with Rivian again.
        """
        self._entry_id = entry_id
        self._vehicle_id = vehicle_id
        self._unconfirmed = unconfirmed

    async def async_step_init(
        self, user_input: dict[str, str] | None = None
    ) -> RepairsFlowResult:
        """Find the key's enrollment, then walk through pairing."""
        if not (entry := self.hass.config_entries.async_get_entry(self._entry_id)):
            return self.async_abort(reason="not_enrolled")
        api = get_rivian_api_from_entry(self.hass, entry)
        try:
            user = UserCoordinator(
                hass=self.hass, config_entry=entry, client=api, include_phones=True
            )
            await user.async_refresh()
        finally:
            await api.close()
        if not user.last_update_success or not user.data:
            return self.async_abort(reason="cannot_connect")
        if not (
            target := get_pair_target(
                user, entry.options.get("public_key"), self._vehicle_id
            )
        ):
            return self.async_abort(reason="not_enrolled")
        self._pair_entry = entry
        self._pair_target = target
        if self._unconfirmed:
            return await self.async_step_pair_waiting()
        return await self.async_step_pair_instructions()

    async def async_step_pair_waiting(
        self, user_input: dict[str, str] | None = None
    ) -> RepairsFlowResult:
        """Rivian hasn't confirmed the bonded key yet: check, pair again or wait."""
        return self.async_show_menu(
            step_id="pair_waiting",
            menu_options=["pair_check", "pair", "pair_keep_waiting"],
            description_placeholders=self._pair_placeholders(),
        )

    async def async_step_pair_keep_waiting(
        self, user_input: dict[str, str] | None = None
    ) -> RepairsFlowResult:
        """Leave the issue open while Home Assistant keeps checking with Rivian."""
        return self.async_abort(reason="keep_waiting")

    async def _async_pair_finished(self) -> RepairsFlowResult:
        if self._pair_result is PairingResult.UNCONFIRMED:
            # finishing would remove the issue that says to wait for Rivian
            return self.async_abort(reason="keep_waiting")
        return self.async_create_entry(data={})

    async def _async_pair_later(self) -> RepairsFlowResult:
        return self.async_abort(reason="pair_later")
