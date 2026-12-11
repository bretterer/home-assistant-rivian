"""Tests for signing in through the config flow."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.rivian import config_flow
from custom_components.rivian.const import (
    CONF_ACCESS_TOKEN,
    CONF_MFA_VERIFIED,
    CONF_OTP,
    CONF_USER_SESSION_TOKEN,
)


# The client's exceptions are all stubbed as Exception in these tests, so the flow
# gets distinct ones, related as the client's are
class RivianApiException(Exception):
    """The client's base error."""


class RivianUnauthenticated(RivianApiException):
    """Not signed in."""


class RivianInvalidCredentials(RivianApiException):
    """A wrong password."""


class RivianInvalidOTP(RivianApiException):
    """A wrong or expired code."""


class RivianTemporarilyLockedError(RivianApiException):
    """Locked after too many tries."""


@pytest.fixture(autouse=True)
def _exceptions(monkeypatch: pytest.MonkeyPatch) -> None:
    for error in (
        RivianApiException,
        RivianUnauthenticated,
        RivianInvalidCredentials,
        RivianInvalidOTP,
        RivianTemporarilyLockedError,
    ):
        monkeypatch.setattr(config_flow, error.__name__, error)


# Keyed by the flow's own constants: Home Assistant's are stubs in these tests
CREDENTIALS = {
    config_flow.CONF_USERNAME: "driver@example.com",
    config_flow.CONF_PASSWORD: "secret",
}


REAUTH_ENTRY = MagicMock(data={config_flow.CONF_USERNAME: "driver@example.com"})


def _client() -> MagicMock:
    """A client that signs in without a code, as the current API does.

    Rivian's login returns only a user session now: no access or refresh token.
    """
    client = MagicMock()
    client.otp_needed = False
    client.user_session_token = ""
    client.create_csrf_token = AsyncMock()
    client.close = AsyncMock()

    async def authenticate(username: str, password: str) -> None:
        client.user_session_token = "session"

    async def validate_otp(username: str, otp_code: str) -> None:
        client.user_session_token = "otp-session"

    client.authenticate = AsyncMock(side_effect=authenticate)
    client.validate_otp = AsyncMock(side_effect=validate_otp)
    return client


def _flow(client: MagicMock, source: str = "user") -> Any:
    flow = config_flow.RivianFlowHandler()
    flow.hass = MagicMock()
    flow.source = source
    flow._rivian = client
    flow.async_show_form = MagicMock(
        side_effect=lambda **kwargs: {
            "type": "form",
            "step_id": kwargs["step_id"],
            "fields": [str(key) for key in kwargs["data_schema"].schema],
            "errors": dict(kwargs.get("errors") or {}),
            "placeholders": kwargs.get("description_placeholders"),
        }
    )
    flow.async_create_entry = MagicMock(
        side_effect=lambda title, data: {"type": "create_entry", "data": data}
    )
    flow._get_reauth_entry = MagicMock(return_value=REAUTH_ENTRY)
    flow.async_update_reload_and_abort = MagicMock(
        side_effect=lambda entry, data_updates: {
            "type": "abort",
            "reason": "reauth_successful",
            "entry": entry,
            "data": data_updates,
        }
    )
    return flow


async def test_sign_in_with_only_a_user_session() -> None:
    """A login that returns only a user session creates the entry."""
    client = _client()
    result = await _flow(client).async_step_user(dict(CREDENTIALS))
    assert result["type"] == "create_entry"
    assert result["data"][CONF_USER_SESSION_TOKEN] == "session"
    assert not result["data"][CONF_ACCESS_TOKEN]
    client.create_csrf_token.assert_awaited_once()


async def test_sign_in_with_a_code_and_only_a_user_session() -> None:
    """A verified code is accepted on its user session, without an access token."""
    client = _client()
    client.authenticate.side_effect = None

    async def authenticate(username: str, password: str) -> None:
        client.otp_needed = True

    client.authenticate.side_effect = authenticate
    flow = _flow(client)

    result = await flow.async_step_user(dict(CREDENTIALS))
    assert result["type"] == "form"
    assert result["fields"] == [CONF_OTP]

    result = await flow.async_step_user({CONF_OTP: "123456"})
    assert result["type"] == "create_entry"
    assert result["data"][CONF_USER_SESSION_TOKEN] == "otp-session"
    assert result["data"][CONF_MFA_VERIFIED] is True
    client.validate_otp.assert_awaited_once_with(
        CREDENTIALS[config_flow.CONF_USERNAME], "123456"
    )


async def test_wrong_code_asks_again() -> None:
    """A wrong code shows the code field again, with an error."""
    client = _client()
    client.validate_otp.side_effect = RivianInvalidOTP(400, {"errors": []})
    flow = _flow(client)
    flow._data.update(CREDENTIALS)

    result = await flow.async_step_user({CONF_OTP: "000000"})
    assert result["fields"] == [CONF_OTP]
    assert result["errors"] == {"base": "invalid_otp"}


def _expired() -> RivianInvalidOTP:
    return RivianInvalidOTP(
        400,
        {
            "errors": [
                {
                    "extensions": {
                        "code": "UNAUTHENTICATED",
                        "reason": "OTP_TOKEN_EXPIRED",
                    }
                }
            ]
        },
    )


async def test_expired_code_challenge_signs_in_again() -> None:
    """When the code challenge expired, sign in again so Rivian sends a new code."""
    client = _client()
    client.validate_otp.side_effect = [_expired(), None]

    async def authenticate(username: str, password: str) -> None:
        client.otp_needed = True

    client.authenticate.side_effect = authenticate
    flow = _flow(client)

    result = await flow.async_step_user(dict(CREDENTIALS))
    assert result["fields"] == [CONF_OTP]

    result = await flow.async_step_user({CONF_OTP: "123456"})
    assert result["fields"] == [CONF_OTP]
    assert result["errors"] == {"base": "otp_expired"}
    assert client.authenticate.await_count == 2
    client.authenticate.assert_awaited_with(
        CREDENTIALS[config_flow.CONF_USERNAME], CREDENTIALS[config_flow.CONF_PASSWORD]
    )

    client.user_session_token = "otp-session"
    result = await flow.async_step_user({CONF_OTP: "654321"})
    assert result["type"] == "create_entry"


async def test_expired_code_challenge_sign_in_fails() -> None:
    """If signing in again fails, the credentials form shows why."""
    client = _client()
    client.validate_otp.side_effect = _expired()
    client.authenticate.side_effect = RivianInvalidCredentials(401, {})
    flow = _flow(client)
    flow._data.update(CREDENTIALS)

    result = await flow.async_step_user({CONF_OTP: "123456"})
    assert result["fields"] != [CONF_OTP]
    assert result["errors"] == {"base": "invalid_auth"}


async def test_code_not_verified_for_other_errors() -> None:
    """An API error while verifying keeps the code field, without crashing."""
    client = _client()
    client.validate_otp.side_effect = RivianApiException("down")
    flow = _flow(client)
    flow._data.update(CREDENTIALS)

    result = await flow.async_step_user({CONF_OTP: "123456"})
    assert result["fields"] == [CONF_OTP]
    assert result["errors"] == {"base": "cannot_connect"}


async def test_sign_in_errors() -> None:
    """Sign-in failures show a form error rather than an unexpected error."""
    for error, key in (
        (RivianUnauthenticated(401, {}), "invalid_auth"),
        (RivianInvalidCredentials(401, {}), "invalid_auth"),
        (RivianTemporarilyLockedError(403, {}), "account_locked"),
        # As when Rivian refuses the client, or the CSRF token can't be made
        (RivianApiException("refused"), "cannot_connect"),
    ):
        client = _client()
        client.authenticate.side_effect = error
        result = await _flow(client).async_step_user(dict(CREDENTIALS))
        assert result["type"] == "form", error
        assert result["errors"] == {"base": key}, error


async def test_csrf_failure_is_a_form_error() -> None:
    """A failure to make the CSRF token is shown on the form, not raised."""
    client = _client()
    client.create_csrf_token.side_effect = RivianApiException("down")
    result = await _flow(client).async_step_user(dict(CREDENTIALS))
    assert result["errors"] == {"base": "cannot_connect"}
    client.authenticate.assert_not_awaited()


async def test_errors_cleared_on_the_next_try() -> None:
    """An error from one try isn't shown again on the next."""
    client = _client()
    client.authenticate.side_effect = [RivianUnauthenticated(401, {}), None]
    flow = _flow(client)

    result = await flow.async_step_user(dict(CREDENTIALS))
    assert result["errors"] == {"base": "invalid_auth"}

    client.otp_needed = True
    result = await flow.async_step_user(dict(CREDENTIALS))
    assert result["fields"] == [CONF_OTP]
    assert result["errors"] == {}


async def _reauth(client: MagicMock) -> tuple[Any, dict[str, Any]]:
    flow = _flow(client, source="reauth")
    return flow, await flow.async_step_reauth(dict(REAUTH_ENTRY.data))


async def test_reauth_asks_only_for_the_password() -> None:
    """Reauth asks for the entry's account's password, not a username."""
    _, result = await _reauth(_client())
    assert result["step_id"] == "reauth_confirm"
    assert result["fields"] == [str(config_flow.CONF_PASSWORD)]
    assert result["placeholders"] == {"username": "driver@example.com"}


async def test_reauth_updates_the_entry() -> None:
    """A new sign-in updates and reloads the entry, for the same account."""
    client = _client()
    flow, _ = await _reauth(client)

    result = await flow.async_step_reauth_confirm({config_flow.CONF_PASSWORD: "new"})
    assert result["reason"] == "reauth_successful"
    assert result["entry"] is REAUTH_ENTRY
    assert result["data"][CONF_USER_SESSION_TOKEN] == "session"
    assert result["data"][config_flow.CONF_USERNAME] == "driver@example.com"
    client.authenticate.assert_awaited_once_with("driver@example.com", "new")
    flow.async_create_entry.assert_not_called()


async def test_reauth_with_a_code() -> None:
    """The code is asked for on the reauth step too, then the entry is updated."""
    client = _client()

    async def authenticate(username: str, password: str) -> None:
        client._otp_needed = True

    client.authenticate.side_effect = authenticate
    flow, _ = await _reauth(client)

    result = await flow.async_step_reauth_confirm({config_flow.CONF_PASSWORD: "new"})
    assert result["step_id"] == "reauth_confirm"
    assert result["fields"] == [CONF_OTP]

    result = await flow.async_step_reauth_confirm({CONF_OTP: "123456"})
    assert result["reason"] == "reauth_successful"
    assert result["data"][CONF_USER_SESSION_TOKEN] == "otp-session"
    assert result["data"][CONF_MFA_VERIFIED] is True


async def test_reauth_wrong_password() -> None:
    """A wrong password shows the reauth form again, with an error."""
    client = _client()
    client.authenticate.side_effect = RivianUnauthenticated(401, {})
    flow, _ = await _reauth(client)

    result = await flow.async_step_reauth_confirm({config_flow.CONF_PASSWORD: "bad"})
    assert result["step_id"] == "reauth_confirm"
    assert result["errors"] == {"base": "invalid_auth"}
