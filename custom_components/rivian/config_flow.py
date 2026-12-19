"""Rivian (Unofficial)"""

from __future__ import annotations

import asyncio
from functools import partial
import logging
from typing import Any

from rivian import Rivian
from rivian.exceptions import RivianPhoneLimitReachedError, RivianUnauthenticated
from rivian.utils import generate_key_pair
import voluptuous as vol

from homeassistant.components.zone import DOMAIN as ZONE_DOMAIN
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigEntryState,
    ConfigFlow,
    OptionsFlow,
)
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME, CONF_ZONE
from homeassistant.core import callback
from homeassistant.data_entry_flow import FlowResult
from homeassistant.helpers.aiohttp_client import async_get_clientsession
import homeassistant.helpers.device_registry as dr
from homeassistant.helpers.selector import (
    BooleanSelector,
    EntitySelector,
    EntitySelectorConfig,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
)

from .const import (
    ANALYTICS_RETENTION_DAYS_MAX,
    ANALYTICS_RETENTION_DAYS_MIN,
    CONF_ACCESS_TOKEN,
    CONF_ANALYTICS_ALL_USERS,
    CONF_ANALYTICS_RETENTION_DAYS,
    CONF_DRIVE_ANALYTICS,
    CONF_MFA_VERIFIED,
    CONF_OTP,
    CONF_PLACE_GEOCODING,
    CONF_REFRESH_TOKEN,
    CONF_TRACK_CAPTURE,
    CONF_TRACK_FULL_DETAIL_DAYS,
    CONF_TRACK_RETENTION_DAYS,
    CONF_USER_SESSION_TOKEN,
    CONF_VEHICLE_CONTROL,
    CONF_VEHICLE_IMAGE_STYLE,
    CONF_WEATHER_LOOKUPS,
    DEFAULT_ANALYTICS_ALL_USERS,
    DEFAULT_ANALYTICS_RETENTION_DAYS,
    DEFAULT_DRIVE_ANALYTICS,
    DEFAULT_PLACE_GEOCODING,
    DEFAULT_TRACK_CAPTURE,
    DEFAULT_TRACK_FULL_DETAIL_DAYS,
    DEFAULT_TRACK_RETENTION_DAYS,
    DEFAULT_WEATHER_LOOKUPS,
    DOMAIN,
    IMAGE_STYLE_CEL,
    IMAGE_STYLE_NONE,
    IMAGE_STYLE_PHOTO,
    TRACK_FULL_DETAIL_DAYS_MAX,
    TRACK_FULL_DETAIL_DAYS_MIN,
    TRACK_RETENTION_DAYS_MAX,
    TRACK_RETENTION_DAYS_MIN,
)
from .coordinator import UserCoordinator
from .helpers import get_rivian_api_from_entry, has_verified_2fa
from .pairing import (
    PairingFlowMixin,
    PairingResult,
    async_is_key_paired,
    async_update_pair_issue,
    get_pair_target,
)

_LOGGER = logging.getLogger(__name__)


STEP_OTP_DATA_SCHEMA = vol.Schema({vol.Required(CONF_OTP): str})
SETTINGS_SCHEMA = vol.Schema(
    {
        vol.Optional(CONF_VEHICLE_IMAGE_STYLE, default=IMAGE_STYLE_CEL): SelectSelector(
            SelectSelectorConfig(
                options=[IMAGE_STYLE_CEL, IMAGE_STYLE_PHOTO, IMAGE_STYLE_NONE],
                mode=SelectSelectorMode.DROPDOWN,
                translation_key="image_style",
            )
        ),
        vol.Optional(CONF_ZONE): EntitySelector(
            EntitySelectorConfig(domain=ZONE_DOMAIN, multiple=True)
        ),
        vol.Optional(
            CONF_DRIVE_ANALYTICS, default=DEFAULT_DRIVE_ANALYTICS
        ): BooleanSelector(),
        vol.Optional(
            CONF_WEATHER_LOOKUPS, default=DEFAULT_WEATHER_LOOKUPS
        ): BooleanSelector(),
    }
)
# Shown after the settings only while drive analytics is on (async_step_analytics)
ANALYTICS_OPTIONS_SCHEMA = vol.Schema(
    {
        vol.Optional(
            CONF_ANALYTICS_ALL_USERS, default=DEFAULT_ANALYTICS_ALL_USERS
        ): BooleanSelector(),
        vol.Optional(
            CONF_ANALYTICS_RETENTION_DAYS, default=DEFAULT_ANALYTICS_RETENTION_DAYS
        ): NumberSelector(
            NumberSelectorConfig(
                min=ANALYTICS_RETENTION_DAYS_MIN,
                max=ANALYTICS_RETENTION_DAYS_MAX,
                step=1,
                mode=NumberSelectorMode.BOX,
            )
        ),
        vol.Optional(
            CONF_TRACK_CAPTURE, default=DEFAULT_TRACK_CAPTURE
        ): BooleanSelector(),
        vol.Optional(
            CONF_TRACK_RETENTION_DAYS, default=DEFAULT_TRACK_RETENTION_DAYS
        ): NumberSelector(
            NumberSelectorConfig(
                min=TRACK_RETENTION_DAYS_MIN,
                max=TRACK_RETENTION_DAYS_MAX,
                step=1,
                mode=NumberSelectorMode.BOX,
            )
        ),
        vol.Optional(
            CONF_TRACK_FULL_DETAIL_DAYS, default=DEFAULT_TRACK_FULL_DETAIL_DAYS
        ): NumberSelector(
            NumberSelectorConfig(
                min=TRACK_FULL_DETAIL_DAYS_MIN,
                max=TRACK_FULL_DETAIL_DAYS_MAX,
                step=1,
                mode=NumberSelectorMode.BOX,
            )
        ),
        vol.Optional(
            CONF_PLACE_GEOCODING, default=DEFAULT_PLACE_GEOCODING
        ): BooleanSelector(),
    }
)
# The settings' defaults, which an unset setting is submitted as
_OPTION_DEFAULTS = {
    key.schema: key.default()
    for schema in (SETTINGS_SCHEMA, ANALYTICS_OPTIONS_SCHEMA)
    for key in schema.schema
    if key.default is not vol.UNDEFINED
}
# Menu steps for one vehicle, followed by its ID
STEP_ADD_KEY = "add_key_"
STEP_PAIR_KEY = "pair_key_"
STEP_REMOVE_KEY = "remove_key_"
STEP_ENABLE_KEY = "enable_key_"


class RivianOptionsFlow(PairingFlowMixin, OptionsFlow):
    """Change the settings, or set up or remove the phone key for one vehicle.

    The menu lists each vehicle: steps named STEP_ADD_KEY, STEP_PAIR_KEY,
    STEP_ENABLE_KEY or STEP_REMOVE_KEY followed by its ID. Adding or removing a key, which changes
    the vehicle's keys through the API, is confirmed first, with a way back.
    """

    def __init__(self) -> None:
        """Initialize."""
        self._user: UserCoordinator | None = None
        self._vehicles: dict[str, dict[str, Any]] = {}
        # Home Assistant's key, by vehicle it's enrolled to: whether it's paired
        self._keys: dict[str, bool] = {}
        self._vehicle_id: str | None = None
        self._enroll_task: asyncio.Task[str | None] | None = None
        self._enroll_error: str | None = None
        # The options so far, while the drive analytics settings are shown
        self._options: dict[str, Any] = {}

    def __getattr__(self, name: str) -> Any:
        """Return the step for a vehicle's menu option."""
        for prefix, step in (
            (STEP_ADD_KEY, self._async_step_add_key),
            (STEP_PAIR_KEY, self._async_step_pair_key),
            (STEP_REMOVE_KEY, self._async_step_remove_key),
            (STEP_ENABLE_KEY, self._async_step_enable_key),
        ):
            if name.startswith(f"async_step_{prefix}"):
                vehicle_id = name.removeprefix(f"async_step_{prefix}")
                if vehicle_id in self.__dict__.get("_vehicles", {}):
                    return partial(step, vehicle_id)
        raise AttributeError(name)

    async def _async_load(self, fresh: bool = False) -> bool:
        """Load the vehicles and which have Home Assistant's key.

        Uses what the loaded entry already has, so the menu opens at once, unless
        `fresh`, as after adding a key.
        """
        entry = self.config_entry
        public_key = entry.options.get("public_key")
        if not fresh and entry.state is ConfigEntryState.LOADED:
            data = entry.runtime_data
            user = data.user_coordinator
            enrolled = user.get_enrolled_phone_data(public_key) if public_key else None
            identities = enrolled[1] if enrolled else {}
            if (
                user.data
                and all(
                    vehicle_id in data.vehicle_coordinators for vehicle_id in identities
                )
                # a key added since, as one Rivian didn't list yet, isn't missing
                and self._controlled_vehicles(user.get_vehicles()) <= identities.keys()
            ):
                self._user = user
                self._vehicles = user.get_vehicles()
                self._keys = {}
                for vehicle_id, identity_id in identities.items():
                    if vehicle_id in self._vehicles:
                        device = data.vehicle_coordinators[
                            vehicle_id
                        ].drivers_coordinator.get_device_details(identity_id)
                        self._keys[vehicle_id] = bool(device and device["isPaired"])
                return True
        api = get_rivian_api_from_entry(self.hass, entry)
        try:
            user = UserCoordinator(
                hass=self.hass, config_entry=entry, client=api, include_phones=True
            )
            await user.async_refresh()
        finally:
            await api.close()
        if not user.last_update_success or not user.data:
            return False
        self._user = user
        self._vehicles = user.get_vehicles()
        self._keys = {}
        if public_key and (enrolled := user.get_enrolled_phone_data(public_key)):
            for vehicle_id, identity_id in enrolled[1].items():
                if vehicle_id in self._vehicles:
                    self._keys[vehicle_id] = bool(
                        await async_is_key_paired(
                            self.hass, entry, vehicle_id, identity_id
                        )
                    )
        return True

    def _controlled_vehicles(self, vehicles: dict[str, Any]) -> set[str]:
        """Return the vehicles in the vehicle control option.

        By their ID, leaving out the devices' other identifier, the VIN.
        """
        registry = dr.async_get(self.hass)
        return {
            identifier[1]
            for device_id in self.config_entry.options.get(CONF_VEHICLE_CONTROL, [])
            if (device := registry.async_get(device_id))
            for identifier in device.identifiers
            if identifier[0] == DOMAIN and identifier[1] in vehicles
        }

    def _name(self, vehicle_id: str) -> str:
        return self._vehicles[vehicle_id]["name"]

    def _placeholders(self, vehicle_id: str) -> dict[str, str]:
        return {
            "vehicle": self._name(vehicle_id),
            "key": self.hass.config.location_name,
        }

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Offer the settings, and setting up or removing each vehicle's key."""
        if self._user is None and not await self._async_load():
            return self.async_abort(reason="cannot_connect")
        menu = {"settings": "Settings"}
        for vehicle_id in self._vehicles:
            name = self._name(vehicle_id)
            if vehicle_id not in self._keys:
                menu[f"{STEP_ADD_KEY}{vehicle_id}"] = f"Set up a phone key for {name}"
            elif not self._keys[vehicle_id]:
                menu[f"{STEP_PAIR_KEY}{vehicle_id}"] = f"Pair {name}"
            elif not self.config_entry.options.get(CONF_VEHICLE_CONTROL):
                # A paired key without vehicle control, which setup needs to give
                # its controls, as an earlier version left when removing the key
                # failed. Without this, only removing and pairing it again would
                menu[f"{STEP_ENABLE_KEY}{vehicle_id}"] = (
                    f"Turn on vehicle control for {name}"
                )
        for vehicle_id in self._keys:
            menu[f"{STEP_REMOVE_KEY}{vehicle_id}"] = (
                f"Remove the phone key from {self._name(vehicle_id)}"
            )
        return self.async_show_menu(step_id="init", menu_options=menu)

    async def async_step_settings(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Change the settings."""
        if user_input is not None:
            options = {
                key: value
                for key, value in self.config_entry.options.items()
                if key not in SETTINGS_SCHEMA.schema
            } | user_input
            if options.get(CONF_DRIVE_ANALYTICS, DEFAULT_DRIVE_ANALYTICS):
                self._options = options
                return await self.async_step_analytics()
            return await self._async_save_options(options)
        return self.async_show_form(
            step_id="settings",
            data_schema=self.add_suggested_values_to_schema(
                SETTINGS_SCHEMA, self.config_entry.options
            ),
        )

    async def async_step_analytics(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Change the drive analytics settings, shown only while it's on.

        While it's off, they keep their saved values.
        """
        if user_input is not None:
            return await self._async_save_options(self._options | user_input)
        return self.async_show_form(
            step_id="analytics",
            data_schema=self.add_suggested_values_to_schema(
                ANALYTICS_OPTIONS_SCHEMA, self._options
            ),
        )

    async def _async_save_options(self, options: dict[str, Any]) -> FlowResult:
        """Save changed options, or go back to the menu when nothing changed."""
        # forms have no back button, so submitting without changes goes back;
        # an unset setting is submitted as its default
        defaults = {
            key: value for key, value in _OPTION_DEFAULTS.items() if key in options
        }
        if options == defaults | dict(self.config_entry.options):
            return await self.async_step_init()
        return self.async_create_entry(data=options)

    async def _async_step_enable_key(
        self, vehicle_id: str, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Give a paired key its vehicle controls back, which reloads the entry."""
        options = dict(self.config_entry.options)
        self._set_vehicle_control(options, vehicle_id, True)
        return self.async_create_entry(data=options)

    async def _async_step_add_key(
        self, vehicle_id: str, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Confirm adding a phone key to the vehicle."""
        self._vehicle_id = vehicle_id
        return await self.async_step_add_key()

    async def async_step_add_key(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Confirm adding a phone key to the chosen vehicle, or go back."""
        assert self._vehicle_id
        return self.async_show_menu(
            step_id="add_key",
            menu_options=["add_key_confirm", "init"],
            description_placeholders=self._placeholders(self._vehicle_id),
        )

    async def async_step_add_key_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Add the phone key to the vehicle while showing progress."""
        assert self._user and self._vehicle_id
        if self._enroll_task is None:
            # Enrolling a new phone key grants new access, so require 2FA
            # first. Re-authenticating records it when Rivian asks for an OTP.
            if not has_verified_2fa(self.config_entry, self._user.data):
                self.config_entry.async_start_reauth(self.hass)
                return self.async_abort(reason="2fa_unverified")
            self._enroll_task = self.hass.async_create_task(
                self._async_enroll(self._vehicle_id)
            )
        if not self._enroll_task.done():
            return self.async_show_progress(
                step_id="add_key_confirm",
                progress_action="enroll",
                progress_task=self._enroll_task,
                description_placeholders=self._placeholders(self._vehicle_id),
            )
        task, self._enroll_task = self._enroll_task, None
        try:
            self._enroll_error = task.result()
        except Exception:
            _LOGGER.exception("Error adding the phone key")
            self._enroll_error = "enroll_failed"
        return self.async_show_progress_done(
            next_step_id="enroll_failed" if self._enroll_error else "pair_key"
        )

    async def async_step_enroll_failed(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Explain why the phone key couldn't be added."""
        assert self._vehicle_id and self._enroll_error
        return self.async_abort(
            reason=self._enroll_error,
            description_placeholders=self._placeholders(self._vehicle_id),
        )

    async def async_step_pair_key(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Walk through pairing with the chosen vehicle."""
        assert self._user and self._vehicle_id
        if not get_pair_target(
            self._user, self.config_entry.options.get("public_key"), self._vehicle_id
        ):
            # added, but Rivian doesn't list the new key yet
            return self.async_abort(
                reason="key_not_loaded",
                description_placeholders=self._placeholders(self._vehicle_id),
            )
        return await self._async_step_pair_key(self._vehicle_id)

    async def _async_step_pair_key(
        self, vehicle_id: str, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Walk through pairing with the vehicle its key is enrolled to."""
        assert self._user
        if not (
            target := get_pair_target(
                self._user, self.config_entry.options.get("public_key"), vehicle_id
            )
        ):
            return self.async_abort(
                reason="enroll_failed",
                description_placeholders=self._placeholders(vehicle_id),
            )
        # an enrolled key may have been left out of vehicle control, which setup
        # needs to give the vehicle its controls
        options = dict(self.config_entry.options)
        self._set_vehicle_control(options, vehicle_id, True)
        if set(options[CONF_VEHICLE_CONTROL]) != set(
            self.config_entry.options.get(CONF_VEHICLE_CONTROL, [])
        ):
            self.hass.config_entries.async_update_entry(
                self.config_entry, options=options
            )
        self._pair_entry = self.config_entry
        self._pair_target = target
        return await self.async_step_pair_instructions()

    async def _async_enroll(self, vehicle_id: str) -> str | None:
        """Enroll Home Assistant's phone key to the vehicle; return any error.

        A new key pair is saved before it's sent, so a request that may have
        enrolled it, or one cancelled by closing the dialog, doesn't lose the
        private key of an enrolled phone. Vehicle control is saved once it's
        enrolled, before pairing, so cancelling the pairing doesn't lose it.
        """
        assert self._user
        entry = self.config_entry
        if not entry.options.get("private_key"):
            public_key, private_key = generate_key_pair()
            self.hass.config_entries.async_update_entry(
                entry,
                options={
                    **entry.options,
                    "public_key": public_key,
                    "private_key": private_key,
                },
            )
        vehicle = self._vehicles[vehicle_id]
        api = get_rivian_api_from_entry(self.hass, entry)
        try:
            if not await api.enroll_phone(
                user_id=self._user.data["id"],
                vehicle_id=vehicle["id"],
                device_type="HA",
                device_name=self.hass.config.location_name,
                public_key=entry.options["public_key"],
            ):
                _LOGGER.warning("Unable to enable control for %s", vehicle["name"])
                return "enroll_failed"
        except RivianPhoneLimitReachedError:
            _LOGGER.error(
                "Unable to enable control for %s: phone limit reached",
                vehicle["name"],
            )
            return "phone_limit"
        except Exception as ex:  # noqa: BLE001
            _LOGGER.error("Unable to enable control for %s: %s", vehicle["name"], ex)
            return "enroll_failed"
        finally:
            await api.close()
        # the latest options, which another flow may have changed meanwhile
        options = dict(entry.options)
        self._set_vehicle_control(options, vehicle_id, True)
        self.hass.config_entries.async_update_entry(entry, options=options)
        # the new key's identity
        if not await self._async_load(fresh=True):
            return "key_not_loaded"
        return None

    def _set_vehicle_control(
        self, options: dict[str, Any], vehicle_id: str, enabled: bool
    ) -> None:
        """Add or remove the vehicle's device in the vehicle control option."""
        control = [
            device_id
            for device_id in options.get(CONF_VEHICLE_CONTROL, [])
            if (device := dr.async_get(self.hass).async_get(device_id))
            and (DOMAIN, vehicle_id) not in device.identifiers
        ]
        if enabled:
            # the vehicle's device, created if the entry hasn't set it up yet
            device = dr.async_get(self.hass).async_get_or_create(
                config_entry_id=self.config_entry.entry_id,
                identifiers={(DOMAIN, vehicle_id)},
            )
            control.append(device.id)
        options[CONF_VEHICLE_CONTROL] = control

    async def _async_step_remove_key(
        self, vehicle_id: str, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Confirm removing the phone key from the vehicle."""
        self._vehicle_id = vehicle_id
        return await self.async_step_remove_key()

    async def async_step_remove_key(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Confirm removing the phone key from the chosen vehicle, or go back."""
        assert self._vehicle_id
        return self.async_show_menu(
            step_id="remove_key",
            menu_options=["remove_key_confirm", "init"],
            description_placeholders=self._placeholders(self._vehicle_id),
        )

    async def async_step_remove_key_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Remove the phone key from the vehicle."""
        assert self._user and self._vehicle_id
        vehicle_id = self._vehicle_id
        entry = self.config_entry
        enrolled = self._user.get_enrolled_phone_data(entry.options.get("public_key"))
        api = get_rivian_api_from_entry(self.hass, entry)
        try:
            removed = bool(enrolled) and await api.disenroll_phone(
                identity_id=enrolled[1][vehicle_id]
            )
        except Exception as ex:  # noqa: BLE001
            _LOGGER.error(
                "Unable to disable control for %s: %s", self._name(vehicle_id), ex
            )
            removed = False
        finally:
            await api.close()
        if not removed:
            return self.async_abort(
                reason="remove_failed",
                description_placeholders=self._placeholders(vehicle_id),
            )
        options = dict(entry.options)
        self._set_vehicle_control(options, vehicle_id, False)
        async_update_pair_issue(self.hass, entry, vehicle_id, "", False)
        if not self.hass.config_entries.async_update_entry(entry, options=options):
            # unchanged options don't reload the entry, which drops the controls
            self.hass.config_entries.async_schedule_reload(entry.entry_id)
        return self.async_abort(
            reason="key_removed",
            description_placeholders=self._placeholders(vehicle_id),
        )

    async def _async_pair_finished(self) -> FlowResult:
        if self._pair_result is PairingResult.UNCONFIRMED:
            # the controls come once Rivian confirms the key
            return self.async_abort(
                reason="keep_waiting",
                description_placeholders=self._pair_placeholders(),
            )
        # the key and options were saved when it was added
        return self.async_abort(
            reason="paired", description_placeholders=self._pair_placeholders()
        )

    async def _async_pair_later(self) -> FlowResult:
        return self.async_abort(
            reason="pair_later", description_placeholders=self._pair_placeholders()
        )


def _get_schema_credential_fields(
    user_input: dict[str, Any], default_dict: dict[str, Any]
) -> vol.Schema:
    """Get a schema using the default_dict as a backup."""
    if user_input is None:
        user_input = {}

    def _get_default(key: str, fallback_default: Any = None) -> None:
        """Get default value for key."""
        return user_input.get(key, default_dict.get(key, fallback_default))

    return vol.Schema(
        {
            vol.Required(CONF_USERNAME, default=_get_default(CONF_USERNAME)): str,
            vol.Required(CONF_PASSWORD, default=_get_default(CONF_PASSWORD)): str,
        }
    )


class RivianFlowHandler(ConfigFlow, domain=DOMAIN):
    """Config flow for Rivian"""

    VERSION = 1
    # 2: enum sensor states are lowercase API values (see async_migrate_entry)
    MINOR_VERSION = 2

    def __init__(self):
        """Initialize."""
        self._rivian: Rivian | None = None
        self._data = {}
        self._errors = {}

        self._access_token = None
        self._refresh_token = None
        self._session_token = None
        self._user_session_token = None
        self._mfa_verified = False

    @property
    def rivian(self) -> Rivian:
        """Return the Rivian API client."""
        if not self._rivian:
            self._rivian = Rivian(session=async_get_clientsession(self.hass))
        return self._rivian

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> RivianOptionsFlow:
        """Get the options flow for this handler."""
        return RivianOptionsFlow()

    # pylint: disable=protected-access
    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle the flow."""
        if user_input is None:
            return await self._show_credential_fields()

        self._data.update(user_input)

        if (otp := user_input.get(CONF_OTP)) is not None:
            username = self._data[CONF_USERNAME]
            try:
                await self.rivian.validate_otp(username, otp)
            except RivianUnauthenticated as err:
                show_otp = False
                try:
                    error = err.args[1]["errors"][0]
                    reason = error["extensions"]["reason"]
                    msg = f"{error['message']}: {reason}"
                    show_otp = reason == "INVALID_OTP_TOKEN"
                except Exception:  # noqa: BLE001
                    msg = str(err)
                _LOGGER.error(msg)
                self._errors["base"] = msg
                if show_otp:
                    return await self._show_otp_field()
                return await self._show_credential_fields(user_input)

            if self.rivian._access_token:
                self._mfa_verified = True
                self._access_token = self.rivian._access_token
                self._refresh_token = self.rivian._refresh_token
                self._user_session_token = self.rivian._user_session_token
                return await self._async_create_entry()

            self._errors["base"] = "communication"
            return await self._show_credential_fields(user_input)

        username = user_input[CONF_USERNAME]
        password = user_input[CONF_PASSWORD]
        await self.rivian.create_csrf_token()
        try:
            await self.rivian.authenticate(username, password)
        except RivianUnauthenticated as err:
            _LOGGER.error(err)
            self._errors["base"] = "invalid_auth"
            return await self._show_credential_fields(user_input)

        if self.rivian._otp_needed:
            return await self._show_otp_field()

        self._access_token = self.rivian._access_token
        self._refresh_token = self.rivian._refresh_token
        self._user_session_token = self.rivian._user_session_token
        return await self._async_create_entry()

    async def async_step_reauth(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Perform reauth upon an API authentication error."""
        self._data.update(user_input)
        return await self._show_credential_fields(user_input)

    async def _async_create_entry(self) -> FlowResult:
        """Create the config entry."""
        await self.rivian.close()
        config_data = {
            CONF_USERNAME: self._data[CONF_USERNAME],
            CONF_ACCESS_TOKEN: self._access_token,
            CONF_REFRESH_TOKEN: self._refresh_token,
            CONF_USER_SESSION_TOKEN: self._user_session_token,
            CONF_MFA_VERIFIED: self._mfa_verified,
        }

        entry_id = self.context.get("entry_id")
        if existing_entry := self.hass.config_entries.async_get_entry(entry_id):
            self.hass.config_entries.async_update_entry(
                existing_entry, data=config_data
            )
            await self.hass.config_entries.async_reload(existing_entry.entry_id)
            return self.async_abort(reason="reauth_successful")

        return self.async_create_entry(title="Rivian (Unofficial)", data=config_data)

    async def _show_credential_fields(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Show the configuration form to add credentials."""
        return self.async_show_form(
            step_id="user",
            data_schema=_get_schema_credential_fields(user_input, self._data),
            errors=self._errors,
        )

    async def _show_otp_field(self) -> FlowResult:
        """Show the configuration form to verify otp."""
        return self.async_show_form(
            step_id="user", data_schema=STEP_OTP_DATA_SCHEMA, errors=self._errors
        )
