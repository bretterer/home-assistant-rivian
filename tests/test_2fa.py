"""Tests for the 2FA check around vehicle control."""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.rivian import config_flow
from custom_components.rivian.const import (
    CONF_MFA_VERIFIED,
    CONF_OTP,
    CONF_VEHICLE_CONTROL,
    DOMAIN,
)
from custom_components.rivian.helpers import has_verified_2fa
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME

VEHICLE_ID = "01-123"
DEVICE_ID = "device-1"
PUBLIC_KEY = "existing-public-key"


def _entry(
    data: dict[str, Any] | None = None, options: dict[str, Any] | None = None
) -> MagicMock:
    entry = MagicMock()
    entry.data = data or {}
    entry.options = options or {}
    entry.async_start_reauth = MagicMock()
    return entry


def _user(channels: list[dict[str, str]], enrolled: bool = False) -> MagicMock:
    """A UserCoordinator double for one vehicle."""
    user = MagicMock()
    user.async_refresh = AsyncMock()
    user.data = {"id": "user-1", "registrationChannels": channels}
    user.get_vehicles.return_value = {VEHICLE_ID: {"id": VEHICLE_ID, "name": "Truck"}}
    user.get_enrolled_phone_data.return_value = (
        ("phone-1", {VEHICLE_ID: "identity-1"}) if enrolled else None
    )
    return user


def _api() -> MagicMock:
    api = MagicMock()
    api.enroll_phone = AsyncMock(return_value=True)
    api.disenroll_phone = AsyncMock(return_value=True)
    api.close = AsyncMock()
    return api


async def _add_key(
    entry: MagicMock,
    user: MagicMock,
    api: MagicMock,
    enrolled: bool = False,
) -> tuple[Any, dict[str, Any]]:
    """Confirm adding a key to the vehicle, or pair the one it has."""
    flow = config_flow.RivianOptionsFlow()
    flow.hass = MagicMock()
    flow.hass.config.location_name = "Home"
    flow.config_entry = entry
    flow._user = user
    flow._vehicles = user.get_vehicles()
    flow._keys = {VEHICLE_ID: False} if enrolled else {}
    flow._async_load = AsyncMock(return_value=True)
    flow._vehicle_id = VEHICLE_ID
    flow.async_abort = MagicMock(
        side_effect=lambda reason, **kwargs: {"type": "abort", "reason": reason}
    )
    flow.async_step_pair_instructions = AsyncMock(return_value={"type": "pair"})
    flow.hass.async_create_task = asyncio.ensure_future
    flow.async_show_progress = MagicMock(return_value={"type": "progress"})
    flow.async_show_progress_done = MagicMock(
        side_effect=lambda next_step_id: {"type": "done", "next": next_step_id}
    )
    registry = MagicMock()
    device = MagicMock(id=DEVICE_ID, identifiers={(DOMAIN, VEHICLE_ID)})
    registry.async_get_or_create.return_value = device
    registry.async_get.side_effect = lambda device_id: (
        device if device_id == DEVICE_ID else None
    )

    def update_entry(entry: MagicMock, *, options: dict[str, Any]) -> None:
        entry.options = options

    flow.hass.config_entries.async_update_entry = MagicMock(side_effect=update_entry)
    with (
        patch.object(config_flow, "get_rivian_api_from_entry", return_value=api),
        patch.object(config_flow.dr, "async_get", return_value=registry),
        patch.object(config_flow, "get_pair_target", return_value=MagicMock()),
        patch.object(
            config_flow, "generate_key_pair", return_value=("new-public", "new-private")
        ),
    ):
        if enrolled:
            result = await getattr(flow, f"async_step_pair_key_{VEHICLE_ID}")()
        else:
            result = await flow.async_step_add_key_confirm()
            if result["type"] == "progress":
                # adding the key shows progress, then moves on
                await flow._enroll_task
                result = await flow.async_step_add_key_confirm()
                result = await getattr(flow, f"async_step_{result['next']}")()
    return flow, result


def _login_client(otp_needed: bool) -> MagicMock:
    """A Rivian client double for the config flow login steps."""
    client = MagicMock()
    client._otp_needed = False
    client._access_token = None

    def _set_tokens() -> None:
        client._access_token = "access"
        client._refresh_token = "refresh"
        client._user_session_token = "session"

    async def authenticate(username: str, password: str) -> None:
        if otp_needed:
            client._otp_needed = True
        else:
            _set_tokens()

    async def validate_otp(username: str, otp: str) -> None:
        _set_tokens()

    client.create_csrf_token = AsyncMock()
    client.authenticate = AsyncMock(side_effect=authenticate)
    client.validate_otp = AsyncMock(side_effect=validate_otp)
    client.close = AsyncMock()
    return client


def _flow(client: MagicMock, existing_entry: MagicMock | None = None) -> Any:
    flow = config_flow.RivianFlowHandler()
    flow._rivian = client
    flow.hass = MagicMock()
    flow.source = "reauth" if existing_entry else "user"
    flow._get_reauth_entry = MagicMock(return_value=existing_entry)
    flow.async_update_reload_and_abort = MagicMock(
        side_effect=lambda entry, data_updates: {
            "type": "abort",
            "reason": "reauth_successful",
        }
    )
    flow.async_show_form = MagicMock(return_value={"type": "form"})
    flow.async_create_entry = MagicMock(
        side_effect=lambda title, data: {"type": "create_entry", "data": data}
    )
    flow.async_abort = MagicMock(
        side_effect=lambda reason: {"type": "abort", "reason": reason}
    )
    return flow


async def _login(flow: Any, otp_needed: bool) -> dict[str, Any]:
    result = await flow.async_step_user(
        {CONF_USERNAME: "user@example.com", CONF_PASSWORD: "pw"}
    )
    if otp_needed:
        assert result["type"] == "form"
        result = await flow.async_step_user({CONF_OTP: "123456"})
    return result


@pytest.mark.parametrize(
    ("data", "channels", "expected"),
    [
        ({CONF_MFA_VERIFIED: True}, [], True),
        ({}, [{"type": "TEXT"}], True),
        ({CONF_MFA_VERIFIED: False}, [], False),
        ({}, [], False),
    ],
)
def test_has_verified_2fa(
    data: dict[str, Any], channels: list[dict[str, str]], expected: bool
) -> None:
    """An OTP login or an SMS channel counts as 2FA."""
    assert has_verified_2fa(_entry(data), {"registrationChannels": channels}) is (
        expected
    )


@pytest.mark.parametrize(("otp_needed", "expected"), [(True, True), (False, False)])
async def test_login_records_mfa_verified(otp_needed: bool, expected: bool) -> None:
    """The entry records whether Rivian asked for an OTP at login."""
    result = await _login(_flow(_login_client(otp_needed)), otp_needed)

    assert result["type"] == "create_entry"
    assert result["data"][CONF_MFA_VERIFIED] is expected


async def test_reauth_with_otp_records_mfa_verified() -> None:
    """Re-authenticating with an OTP writes the flag onto the existing entry."""
    existing = _entry({CONF_USERNAME: "user@example.com"})
    flow = _flow(_login_client(otp_needed=True), existing)

    result = await _login(flow, otp_needed=True)

    assert result == {"type": "abort", "reason": "reauth_successful"}
    update = flow.async_update_reload_and_abort
    update.assert_called_once()
    assert update.call_args.args[0] is existing
    assert update.call_args.kwargs["data_updates"][CONF_MFA_VERIFIED] is True


async def test_new_enrollment_without_2fa_starts_reauth() -> None:
    """No OTP login and no SMS channel: block enrollment and ask to reauth."""
    entry, api = _entry(), _api()

    _, result = await _add_key(entry, _user([]), api)

    assert result == {"type": "abort", "reason": "2fa_unverified"}
    api.enroll_phone.assert_not_called()
    entry.async_start_reauth.assert_called_once()


async def test_new_enrollment_after_otp_login() -> None:
    """An authenticator/email OTP login allows enrollment with no SMS channel."""
    entry, api = _entry({CONF_MFA_VERIFIED: True}), _api()

    flow, result = await _add_key(entry, _user([]), api)

    assert result == {"type": "pair"}
    api.enroll_phone.assert_awaited_once()
    entry.async_start_reauth.assert_not_called()
    # the new key is saved before pairing, so cancelling it doesn't lose it
    options = flow.hass.config_entries.async_update_entry.call_args.kwargs["options"]
    assert options[CONF_VEHICLE_CONTROL] == [DEVICE_ID]
    assert options["private_key"] == "new-private"


async def test_new_enrollment_with_sms_channel() -> None:
    """Entries from before mfa_verified still pass with an SMS channel."""
    entry, api = _entry(), _api()

    _, result = await _add_key(entry, _user([{"type": "TEXT"}]), api)

    assert result == {"type": "pair"}
    api.enroll_phone.assert_awaited_once()


async def test_already_enrolled_key_is_not_blocked() -> None:
    """Pairing a key that's already enrolled needs no 2FA proof."""
    options = {"public_key": PUBLIC_KEY, "private_key": "existing-private-key"}
    entry, api = _entry(options=options), _api()

    _, result = await _add_key(entry, _user([], enrolled=True), api, enrolled=True)

    assert result == {"type": "pair"}
    api.enroll_phone.assert_not_called()
    entry.async_start_reauth.assert_not_called()


async def test_pairing_enrolled_key_turns_on_vehicle_control() -> None:
    """An enrolled key left out of vehicle control is put back when pairing."""
    options = {"public_key": PUBLIC_KEY, "private_key": "existing-private-key"}
    entry, api = _entry(options=options), _api()

    await _add_key(entry, _user([], enrolled=True), api, enrolled=True)

    assert entry.options[CONF_VEHICLE_CONTROL] == [DEVICE_ID]
    assert entry.options["private_key"] == "existing-private-key"


async def test_pairing_with_vehicle_control_saves_nothing() -> None:
    """Pairing a key that's already in vehicle control doesn't save the options."""
    options = {
        "public_key": PUBLIC_KEY,
        "private_key": "existing-private-key",
        CONF_VEHICLE_CONTROL: [DEVICE_ID],
    }
    entry, api = _entry(options=options), _api()

    flow, _ = await _add_key(entry, _user([], enrolled=True), api, enrolled=True)

    flow.hass.config_entries.async_update_entry.assert_not_called()


async def test_phone_limit_shows_error() -> None:
    """A vehicle with no free phone key slot shows an error, saving nothing."""
    entry, api = _entry({CONF_MFA_VERIFIED: True}), _api()
    api.enroll_phone = AsyncMock(side_effect=config_flow.RivianPhoneLimitReachedError())

    _, result = await _add_key(entry, _user([]), api)

    assert result == {"type": "abort", "reason": "phone_limit"}
    # the new key pair is kept, but vehicle control isn't turned on
    assert entry.options == {"public_key": "new-public", "private_key": "new-private"}


async def test_new_key_saved_before_enrolling() -> None:
    """The new key pair is saved before the request, which may enroll it."""
    entry, api = _entry({CONF_MFA_VERIFIED: True}), _api()
    saved: list[dict[str, Any]] = []
    api.enroll_phone = AsyncMock(
        side_effect=lambda **kwargs: saved.append(dict(entry.options)) or True
    )

    await _add_key(entry, _user([]), api)

    assert saved == [{"public_key": "new-public", "private_key": "new-private"}]
    assert api.enroll_phone.call_args.kwargs["public_key"] == "new-public"


async def test_enrolling_keeps_options_changed_meanwhile() -> None:
    """Settings saved by another flow while enrolling aren't written over."""
    entry, api = _entry({CONF_MFA_VERIFIED: True}), _api()

    async def enroll(**kwargs: Any) -> bool:
        entry.options = {**entry.options, "zone": ["zone.home"]}
        return True

    api.enroll_phone = AsyncMock(side_effect=enroll)

    await _add_key(entry, _user([]), api)

    assert entry.options["zone"] == ["zone.home"]
    assert entry.options[CONF_VEHICLE_CONTROL] == [DEVICE_ID]
    assert entry.options["private_key"] == "new-private"
