"""Tests for the options flow: settings, drive analytics settings, and phone keys.

The phone key steps handle one vehicle at a time.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.rivian import config_flow
from custom_components.rivian.config_flow import (
    ANALYTICS_OPTIONS_SCHEMA,
    SETTINGS_SCHEMA,
)
from custom_components.rivian.const import (
    CONF_DRIVE_ANALYTICS,
    CONF_VEHICLE_CONTROL,
    DOMAIN,
)

COMPONENT = Path(__file__).parent.parent / "custom_components" / "rivian"

VEHICLES = {
    "truck": {"id": "truck", "name": "Truck"},
    "suv": {"id": "suv", "name": "SUV"},
}


def _flow(options: dict[str, Any], keys: dict[str, bool]) -> Any:
    flow = config_flow.RivianOptionsFlow()
    flow.hass = MagicMock()
    flow.hass.config.location_name = "Home"
    flow.config_entry = MagicMock(options=options)
    flow._enrolled = (
        "phone",
        {vehicle_id: f"identity-{vehicle_id}" for vehicle_id in keys},
    )

    async def load() -> bool:
        flow._user = MagicMock()
        flow._user.get_enrolled_phone_data.return_value = flow._enrolled
        flow._vehicles = VEHICLES
        flow._keys = keys
        return True

    flow._async_load = load

    def show_menu(step_id: str, menu_options: Any, **kwargs: Any) -> dict[str, Any]:
        # Home Assistant refuses to show a step the flow has no method for
        assert hasattr(flow, f"async_step_{step_id}"), step_id
        return {"menu": menu_options}

    flow.async_show_menu = MagicMock(side_effect=show_menu)
    flow.async_abort = MagicMock(
        side_effect=lambda reason, **kwargs: {"type": "abort", "reason": reason}
    )
    flow.async_show_form = MagicMock(
        side_effect=lambda **kwargs: {
            "type": "form",
            "step_id": kwargs.get("step_id"),
            "errors": kwargs.get("errors"),
        }
    )
    flow.async_create_entry = MagicMock(
        side_effect=lambda data: {"type": "create_entry", "data": data}
    )
    return flow


CONTROL = {CONF_VEHICLE_CONTROL: ["device"]}


@pytest.mark.parametrize(
    ("options", "keys", "menu"),
    [
        ({}, {}, ["settings", "add_key_truck", "add_key_suv"]),
        (
            {},
            {"truck": False},
            ["settings", "pair_key_truck", "add_key_suv", "remove_key_truck"],
        ),
        (CONTROL, {"truck": True}, ["settings", "add_key_suv", "remove_key_truck"]),
        (
            CONTROL,
            {"truck": True, "suv": True},
            ["settings", "remove_key_truck", "remove_key_suv"],
        ),
        # left without vehicle control, as when an earlier version couldn't
        # remove the key
        (
            {},
            {"truck": True},
            ["settings", "enable_key_truck", "add_key_suv", "remove_key_truck"],
        ),
    ],
    ids=["no-keys", "unpaired", "one-paired", "all-paired", "paired-without-control"],
)
async def test_menu(
    options: dict[str, Any], keys: dict[str, bool], menu: list[str]
) -> None:
    """Each vehicle is listed: set up a key, pair it, turn its control on, or remove it."""
    result = await _flow(options, keys).async_step_init()
    assert list(result["menu"]) == menu
    assert result["menu"].get("add_key_suv", "Set up a phone key for SUV") == (
        "Set up a phone key for SUV"
    )


async def test_enable_key_gives_back_vehicle_control() -> None:
    """Without removing the key or pairing it again; saving reloads the entry."""
    flow = _flow({"public_key": "public"}, {"truck": True})
    await flow.async_step_init()
    with patch.object(
        config_flow.dr,
        "async_get",
        return_value=MagicMock(
            async_get_or_create=MagicMock(return_value=MagicMock(id="truck-device"))
        ),
    ):
        result = await flow.async_step_enable_key_truck()
    assert result == {
        "type": "create_entry",
        "data": {"public_key": "public", CONF_VEHICLE_CONTROL: ["truck-device"]},
    }


async def test_vehicle_steps_confirm_with_back() -> None:
    """Adding or removing a key is confirmed first, with a way back to the menu."""
    flow = _flow({}, {"truck": True})
    await flow.async_step_init()

    add = await flow.async_step_add_key_suv()
    assert add == {"menu": ["add_key_confirm", "init"]}
    assert flow._vehicle_id == "suv"
    remove = await flow.async_step_remove_key_truck()
    assert remove == {"menu": ["remove_key_confirm", "init"]}
    assert flow._vehicle_id == "truck"
    # back to the menu without loading the vehicles again
    flow._async_load = AsyncMock()
    await flow.async_step_init()
    flow._async_load.assert_not_called()
    # only vehicles in the account have steps
    assert not hasattr(flow, "async_step_add_key_other")


async def test_settings_keep_the_keys() -> None:
    """Saving the settings keeps the phone key, and drops a cleared zone."""
    options = {
        "public_key": "public",
        "private_key": "private",
        CONF_VEHICLE_CONTROL: ["device"],
        "zone": ["zone.home"],
        "weather_lookups": False,
    }
    result = await _flow(options, {}).async_step_settings(
        {"vehicle_image_style": "photo", "weather_lookups": True}
    )
    assert result["data"] == {
        "public_key": "public",
        "private_key": "private",
        CONF_VEHICLE_CONTROL: ["device"],
        "vehicle_image_style": "photo",
        "weather_lookups": True,
    }


@pytest.mark.parametrize("changed", [True, False])
@pytest.mark.parametrize("removed", [True, False])
async def test_remove_key(removed: bool, changed: bool) -> None:
    """Removing a key disenrolls it and drops the vehicle's device.

    The entry reloads to drop the controls, even when the options are unchanged.
    """
    flow = _flow(
        {CONF_VEHICLE_CONTROL: ["truck-device", "suv-device"]}, {"truck": True}
    )
    flow.hass.config_entries.async_update_entry.return_value = changed
    api = MagicMock(disenroll_phone=AsyncMock(return_value=removed), close=AsyncMock())
    registry = MagicMock()
    registry.async_get.side_effect = lambda device_id: MagicMock(
        identifiers={(DOMAIN, device_id.removesuffix("-device"))}
    )
    await flow.async_step_init()
    with (
        patch.object(config_flow, "get_rivian_api_from_entry", return_value=api),
        patch.object(config_flow.dr, "async_get", return_value=registry),
        patch.object(config_flow, "async_update_pair_issue") as update_issue,
    ):
        await flow.async_step_remove_key_truck()
        result = await flow.async_step_remove_key_confirm()

    api.disenroll_phone.assert_awaited_once_with(identity_id="identity-truck")
    if removed:
        assert result == {"type": "abort", "reason": "key_removed"}
        options = flow.hass.config_entries.async_update_entry.call_args.kwargs[
            "options"
        ]
        assert options[CONF_VEHICLE_CONTROL] == ["suv-device"]
        update_issue.assert_called_once()
        assert flow.hass.config_entries.async_schedule_reload.called is not changed
    else:
        assert result == {"type": "abort", "reason": "remove_failed"}


async def test_settings_unchanged_go_back() -> None:
    """Forms have no back button, so submitting unchanged settings goes back."""
    options = {"vehicle_image_style": "cel", "weather_lookups": False}
    flow = _flow(options, {})

    result = await flow.async_step_settings(dict(options))

    assert result["menu"]["settings"] == "Settings"
    flow.async_create_entry.assert_not_called()


async def test_settings_never_saved_unchanged_go_back() -> None:
    """Settings never saved are submitted as their defaults, which is no change."""
    flow = _flow({"public_key": "key"}, {})

    result = await flow.async_step_settings(
        {"vehicle_image_style": "cel", "weather_lookups": False}
    )

    assert result["menu"]["settings"] == "Settings"
    flow.async_create_entry.assert_not_called()


@pytest.mark.parametrize(
    ("result", "reason"),
    [
        (config_flow.PairingResult.PAIRED, "paired"),
        (config_flow.PairingResult.UNCONFIRMED, "keep_waiting"),
    ],
)
async def test_done_says_whether_controls_are_ready(result: Any, reason: str) -> None:
    """Finishing before Rivian confirms the key doesn't say the controls are ready."""
    flow = config_flow.RivianOptionsFlow()
    flow.hass = MagicMock()
    flow._pair_target = MagicMock()
    flow._pair_result = result
    flow.async_abort = lambda reason, **kwargs: {"type": "abort", "reason": reason}

    assert (await flow._async_pair_finished())["reason"] == reason


@pytest.mark.parametrize("loaded", [True, False])
async def test_added_key_not_loaded(loaded: bool) -> None:
    """A key added but not loaded from Rivian isn't reported as not added.

    Whether reloading the account fails or doesn't list the new key yet.
    """
    flow = _flow({"public_key": "public", "private_key": "private"}, {})
    await flow.async_step_init()
    flow.async_show_progress_done = MagicMock(
        side_effect=lambda next_step_id: {"next": next_step_id}
    )
    flow._enroll_task = MagicMock(done=MagicMock(return_value=True))
    api = MagicMock(enroll_phone=AsyncMock(return_value=True), close=AsyncMock())
    flow._async_load = AsyncMock(return_value=loaded)
    flow._vehicle_id = "truck"
    with (
        patch.object(config_flow, "get_rivian_api_from_entry", return_value=api),
        patch.object(config_flow.dr, "async_get"),
        patch.object(config_flow, "has_verified_2fa", return_value=True),
        patch.object(config_flow, "get_pair_target", return_value=None),
    ):
        flow._enroll_task.result.return_value = await flow._async_enroll("truck")
        assert await flow.async_step_add_key_confirm() == {
            "next": "pair_key" if loaded else "enroll_failed"
        }
        result = await (
            flow.async_step_pair_key() if loaded else flow.async_step_enroll_failed()
        )

    assert result == {"type": "abort", "reason": "key_not_loaded"}
    flow._async_load.assert_awaited_once_with(fresh=True)


@pytest.mark.parametrize("listed", [True, False])
async def test_cached_account_without_a_controlled_key_loads_again(
    listed: bool,
) -> None:
    """The loaded entry's account is used, unless it lacks a controlled key.

    As when a key was added but the entry loaded before Rivian listed it, so the
    menu offers to pair it rather than to set up another.
    """
    flow = config_flow.RivianOptionsFlow()
    flow.hass = MagicMock()
    cached = MagicMock(data={"id": "user"})
    cached.get_vehicles.return_value = VEHICLES
    cached.get_enrolled_phone_data.return_value = (
        ("phone", {"truck": "identity-truck"}) if listed else None
    )
    drivers = MagicMock()
    drivers.get_device_details.return_value = {"isPaired": False}
    flow.config_entry = MagicMock(
        state="loaded",
        options={"public_key": "public", CONF_VEHICLE_CONTROL: ["truck-device"]},
        runtime_data=MagicMock(
            user_coordinator=cached,
            vehicle_coordinators={"truck": MagicMock(drivers_coordinator=drivers)},
        ),
    )
    registry = MagicMock()
    # a vehicle's device has its VIN as well
    registry.async_get.return_value = MagicMock(
        identifiers={(DOMAIN, "VIN123"), (DOMAIN, "truck")}
    )
    fresh = MagicMock(data=None)
    fresh.async_refresh = AsyncMock()
    with (
        patch.object(config_flow.dr, "async_get", return_value=registry),
        patch.object(
            config_flow,
            "get_rivian_api_from_entry",
            return_value=MagicMock(close=AsyncMock()),
        ),
        patch.object(config_flow, "UserCoordinator", return_value=fresh),
        patch.object(config_flow, "ConfigEntryState", MagicMock(LOADED="loaded")),
    ):
        loaded = await flow._async_load()

    if listed:
        assert loaded
        assert flow._keys == {"truck": False}
        fresh.async_refresh.assert_not_called()
    else:
        fresh.async_refresh.assert_awaited_once()


def _keys(schema) -> set[str]:
    return {str(key) for key in schema.schema}


def _analytics_flow(options: dict[str, Any]) -> Any:
    """A flow that can show the drive analytics form."""
    flow = _flow(options, {})
    flow.add_suggested_values_to_schema = MagicMock(
        side_effect=lambda schema, values: schema
    )
    return flow


@pytest.mark.parametrize(
    ("analytics", "shown"),
    [
        ({CONF_DRIVE_ANALYTICS: True}, True),
        ({CONF_DRIVE_ANALYTICS: False}, False),
        ({}, False),  # off by default
    ],
)
async def test_analytics_page_only_while_analytics_on(
    analytics: dict[str, bool], shown: bool
) -> None:
    """The drive analytics settings follow the settings only while it's on."""
    flow = _analytics_flow({"vehicle_image_style": "cel"})

    result = await flow.async_step_settings(
        {"vehicle_image_style": "photo"} | analytics
    )

    if shown:
        assert result["type"] == "form"
        assert result["step_id"] == "analytics"
    else:
        assert result["type"] == "create_entry"


async def test_analytics_page_saves_both_pages() -> None:
    """The settings and the drive analytics settings are saved together."""
    flow = _analytics_flow({"public_key": "public", "analytics_retention_days": 365})

    await flow.async_step_settings(
        {"vehicle_image_style": "photo", CONF_DRIVE_ANALYTICS: True}
    )
    result = await flow.async_step_analytics(
        {"analytics_retention_days": 30, "track_capture": False}
    )

    assert result["data"] == {
        "public_key": "public",
        "vehicle_image_style": "photo",
        CONF_DRIVE_ANALYTICS: True,
        "analytics_retention_days": 30,
        "track_capture": False,
    }


async def test_analytics_off_keeps_its_settings() -> None:
    """Turning drive analytics off skips its page and keeps its saved settings."""
    options = {CONF_DRIVE_ANALYTICS: True, "analytics_retention_days": 30}
    flow = _analytics_flow(options)

    result = await flow.async_step_settings({CONF_DRIVE_ANALYTICS: False})

    assert result["data"] == {
        CONF_DRIVE_ANALYTICS: False,
        "analytics_retention_days": 30,
    }


async def test_analytics_unchanged_go_back() -> None:
    """Submitting both pages unchanged goes back to the menu."""
    options = {CONF_DRIVE_ANALYTICS: True, "analytics_retention_days": 30}
    flow = _analytics_flow(options)

    await flow.async_step_settings({CONF_DRIVE_ANALYTICS: True})
    result = await flow.async_step_analytics({"analytics_retention_days": 30})

    assert result["menu"]["settings"] == "Settings"
    flow.async_create_entry.assert_not_called()


def test_settings_page_keeps_only_the_toggles() -> None:
    """The drive analytics settings live on their own page, not the settings."""
    assert _keys(SETTINGS_SCHEMA) == {
        "vehicle_image_style",
        "zone",
        "drive_analytics",
        "weather_lookups",
    }
    assert _keys(ANALYTICS_OPTIONS_SCHEMA) == {
        "analytics_all_users",
        "analytics_retention_days",
        "track_capture",
        "track_retention_days",
        "track_full_detail_days",
        "place_geocoding",
    }


@pytest.mark.parametrize("path", ["strings.json", "translations/en.json"])
def test_each_page_is_translated(path: str) -> None:
    """Each page's labels are under that page's step."""
    steps = json.loads((COMPONENT / path).read_text(encoding="utf-8"))["options"][
        "step"
    ]
    assert set(steps["settings"]["data"]) == _keys(SETTINGS_SCHEMA)
    assert set(steps["analytics"]["data"]) == _keys(ANALYTICS_OPTIONS_SCHEMA)
    assert set(steps["analytics"]["data_description"]) <= _keys(
        ANALYTICS_OPTIONS_SCHEMA
    )
