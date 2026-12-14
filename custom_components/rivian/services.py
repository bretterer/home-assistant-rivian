"""Rivian services."""

from __future__ import annotations

from datetime import time
from typing import Any, Final

from aiohttp import ClientError
from rivian.exceptions import RivianApiException
from rivian.rivian import CHARGING_NETWORK_IDS
from rivian.utils import place_url
import voluptuous as vol

from homeassistant.auth.permissions.const import CAT_ENTITIES, POLICY_CONTROL
from homeassistant.const import (
    ATTR_DEVICE_ID,
    ATTR_LATITUDE,
    ATTR_LOCATION,
    ATTR_LONGITUDE,
    ATTR_NAME,
    ATTR_TEMPERATURE,
    UnitOfTemperature,
)
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
    callback,
)
from homeassistant.exceptions import (
    HomeAssistantError,
    ServiceValidationError,
    Unauthorized,
    UnknownUser,
)
from homeassistant.helpers import (
    config_validation as cv,
    device_registry as dr,
    entity_registry as er,
)
from homeassistant.util.unit_conversion import TemperatureConverter

from .const import (
    DEFAULT_DEPARTURE_SCHEDULE,
    DEPARTURE_SCHEDULE_DEFROST_MODES,
    DEPARTURE_SCHEDULE_NAME_MAX_LENGTH,
    DEPARTURE_SCHEDULE_SURFACE_LEVELS,
    DEPARTURE_SCHEDULE_SURFACES,
    DEPARTURE_SCHEDULE_TEMPERATURE_MAXIMUM,
    DEPARTURE_SCHEDULE_TEMPERATURE_MINIMUM,
    DOMAIN,
    MINUTES_PER_HOUR,
    PRECONDITION_LEAD_MINUTES_MAXIMUM,
    PRECONDITION_LEAD_MINUTES_MINIMUM,
    PRECONDITION_SCHEDULE_NAME,
    WEEK_DAYS_ORDERED,
)
from .coordinator import RivianConfigEntry, VehicleCoordinator, is_precondition_schedule
from .helpers import deep_merge, schedule_cabin_temperature

ATTR_DAYS: Final = "days"
ATTR_DEPARTURE_TIME: Final = "departure_time"
ATTR_DESTINATION: Final = "destination"
ATTR_ENABLED: Final = "enabled"
ATTR_FRONT_DEFROST: Final = "front_defrost"
ATTR_LEAD_TIME: Final = "lead_time"
ATTR_OVERRIDE_CHARGE_SCHEDULE: Final = "override_charge_schedule"
ATTR_SCHEDULE_ID: Final = "schedule_id"
ATTR_STARTING_CHARGE: Final = "starting_charge"
ATTR_ARRIVAL_RANGE: Final = "arrival_range"
ATTR_STOPS: Final = "stops"

SERVICE_CREATE_DEPARTURE_SCHEDULE: Final = "create_departure_schedule"
SERVICE_UPDATE_DEPARTURE_SCHEDULE: Final = "update_departure_schedule"
SERVICE_DELETE_DEPARTURE_SCHEDULE: Final = "delete_departure_schedule"
SERVICE_PLAN_TRIP: Final = "plan_trip"
SERVICE_PRECONDITION_CABIN: Final = "precondition_cabin"
SERVICE_SEARCH_PLACES: Final = "search_places"
SERVICE_SEND_LOCATION: Final = "send_location"
SERVICE_SEND_TRIP: Final = "send_trip"
SERVICE_END_TRIP: Final = "end_trip"


def _not_reserved_name(value: str) -> str:
    """Reject the name Home Assistant uses for its temporary precondition schedules.

    They're recognized by it and deleted once departed.
    """
    if is_precondition_schedule({"name": value}):
        raise vol.Invalid(
            f'"{PRECONDITION_SCHEDULE_NAME}" is reserved for the Precondition '
            "Cabin button"
        )
    return value


_NAME_SCHEMA = vol.All(
    cv.string, vol.Length(max=DEPARTURE_SCHEDULE_NAME_MAX_LENGTH), _not_reserved_name
)
_DAYS_SCHEMA = vol.All(cv.ensure_list, vol.Length(min=1), [vol.In(WEEK_DAYS_ORDERED)])
_SETTINGS_SCHEMA: Final[dict[vol.Marker, Any]] = {
    vol.Optional(ATTR_ENABLED): cv.boolean,
    # entered in the user's unit system; the valid range is enforced after the
    # conversion to Celsius in _get_schedule_changes
    vol.Optional(ATTR_TEMPERATURE): vol.Coerce(float),
    vol.Optional(ATTR_FRONT_DEFROST): vol.In(DEPARTURE_SCHEDULE_DEFROST_MODES),
    **{
        vol.Optional(surface): vol.In(levels)
        for surface, levels in DEPARTURE_SCHEDULE_SURFACE_LEVELS.items()
    },
    vol.Optional(ATTR_OVERRIDE_CHARGE_SCHEDULE): cv.boolean,
}

CREATE_DEPARTURE_SCHEDULE_SCHEMA: Final = vol.Schema(
    {
        vol.Required(ATTR_DEVICE_ID): cv.string,
        vol.Required(ATTR_NAME): _NAME_SCHEMA,
        vol.Required(ATTR_DEPARTURE_TIME): cv.time,
        vol.Required(ATTR_DAYS): _DAYS_SCHEMA,
        **_SETTINGS_SCHEMA,
    }
)
UPDATE_DEPARTURE_SCHEDULE_SCHEMA: Final = vol.Schema(
    {
        vol.Required(ATTR_DEVICE_ID): cv.string,
        vol.Required(ATTR_SCHEDULE_ID): cv.string,
        vol.Optional(ATTR_NAME): _NAME_SCHEMA,
        vol.Optional(ATTR_DEPARTURE_TIME): cv.time,
        vol.Optional(ATTR_DAYS): _DAYS_SCHEMA,
        **_SETTINGS_SCHEMA,
    }
)
DELETE_DEPARTURE_SCHEDULE_SCHEMA: Final = vol.Schema(
    {
        vol.Required(ATTR_DEVICE_ID): cv.string,
        vol.Required(ATTR_SCHEDULE_ID): cv.string,
    }
)


PRECONDITION_CABIN_SCHEMA: Final = vol.Schema(
    {
        vol.Required(ATTR_DEVICE_ID): cv.string,
        vol.Optional(ATTR_LEAD_TIME): vol.All(
            vol.Coerce(int),
            vol.Range(
                min=PRECONDITION_LEAD_MINUTES_MINIMUM,
                max=PRECONDITION_LEAD_MINUTES_MAXIMUM,
            ),
        ),
        # in the user's unit system; checked once converted to Celsius
        vol.Optional(ATTR_TEMPERATURE): vol.Coerce(float),
    }
)

# what a location selector returns
LOCATION_SCHEMA: Final = vol.Schema(
    {
        vol.Required(ATTR_LATITUDE): cv.latitude,
        vol.Required(ATTR_LONGITUDE): cv.longitude,
    },
    extra=vol.REMOVE_EXTRA,
)

# text that isn't empty once trimmed
_TEXT_SCHEMA = vol.All(cv.string, str.strip, vol.Length(min=1))


SEND_LOCATION_SCHEMA: Final = vol.Schema(
    {
        vol.Required(ATTR_DEVICE_ID): cv.string,
        # Home Assistant's home location when both are left out, as the location
        # selector shows it on the map when empty
        vol.Optional(ATTR_LOCATION): LOCATION_SCHEMA,
        # text Rivian looks up, instead of coordinates; the action refuses both
        vol.Optional(ATTR_DESTINATION): _TEXT_SCHEMA,
        # a search result's; an empty one, as when a search found nothing, is refused
        vol.Inclusive("place_id", "place"): _TEXT_SCHEMA,
        vol.Inclusive(ATTR_NAME, "place"): cv.string,
        # search_places gives None for a place without one
        vol.Optional("address"): vol.Any(None, cv.string),
        # so a search result can be passed whole
        vol.Remove("drive_distance"): object,
        vol.Remove("drive_duration"): object,
    }
)

SEARCH_PLACES_SCHEMA: Final = vol.Schema(
    {
        vol.Required(ATTR_DEVICE_ID): cv.string,
        vol.Required("query"): _TEXT_SCHEMA,
        vol.Optional(ATTR_LOCATION): LOCATION_SCHEMA,
        vol.Optional("max_results", default=8): vol.All(
            vol.Coerce(int), vol.Range(min=1, max=20)
        ),
        vol.Optional("autocomplete", default=False): cv.boolean,
    }
)

STOP_SCHEMA: Final = vol.Schema(
    {
        # "Stop 1" and so on when left out or empty, as Rivian keeps no name then
        vol.Optional(ATTR_NAME): cv.string,
        vol.Optional(ATTR_LOCATION): LOCATION_SCHEMA,
        # so a search result can be a stop as it is; any other key is still refused.
        # The place ID is kept only to refuse a place without its location
        vol.Optional("place_id"): object,
        vol.Remove("address"): object,
        vol.Remove("drive_distance"): object,
        vol.Remove("drive_duration"): object,
    }
)
SEND_TRIP_SCHEMA: Final = vol.Schema(
    {
        vol.Required(ATTR_DEVICE_ID): cv.string,
        vol.Required(ATTR_STOPS): vol.All(
            cv.ensure_list, [STOP_SCHEMA], vol.Length(min=1)
        ),
        vol.Optional(ATTR_ARRIVAL_RANGE, default=20): vol.All(
            vol.Coerce(int), vol.Range(min=0, max=100)
        ),
    }
)
PLAN_TRIP_SCHEMA: Final = SEND_TRIP_SCHEMA.extend(
    {
        # the vehicle's location when left out
        vol.Optional(ATTR_LOCATION): LOCATION_SCHEMA,
        # the vehicle's battery level when left out
        vol.Optional(ATTR_STARTING_CHARGE): vol.All(
            vol.Coerce(float), vol.Range(min=0, max=100)
        ),
    }
)
END_TRIP_SCHEMA: Final = vol.Schema({vol.Required(ATTR_DEVICE_ID): cv.string})


def _get_coordinator(hass: HomeAssistant, device_id: str) -> VehicleCoordinator:
    """Get the vehicle coordinator for a device."""
    device = dr.async_get(hass).async_get(device_id)
    ids = (
        {id_ for domain, id_ in device.identifiers if domain == DOMAIN}
        if device
        else set()
    )
    loaded: list[RivianConfigEntry] = hass.config_entries.async_loaded_entries(DOMAIN)
    for entry in loaded:
        data = entry.runtime_data
        for vehicle_id, vehicle in data.vehicles.items():
            if ids & {vehicle_id, vehicle["vin"]}:
                return data.vehicle_coordinators[vehicle_id]
    if ids and device.config_entries.isdisjoint(entry.entry_id for entry in loaded):
        # a Rivian device whose config entry isn't set up; a loaded one that has no
        # vehicle coordinator is a wallbox
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="vehicle_not_loaded"
        )
    raise ServiceValidationError(
        translation_domain=DOMAIN,
        translation_key="invalid_device",
        translation_placeholders={"device_id": device_id},
    )


async def _async_get_controlled_vehicle(
    hass: HomeAssistant, call: ServiceCall
) -> VehicleCoordinator:
    """Return the target vehicle's coordinator, if the caller may control it.

    The vehicle is looked up first, so an unknown device is reported as such rather
    than as unauthorized (it has no entities the caller could control).

    These actions target a device, so Home Assistant's entity permission checks do
    not run for them. A user may act on a vehicle when they can control at least one
    of its entities. Calls without a user (automations, scripts) are trusted.
    """
    coordinator = _get_coordinator(hass, call.data[ATTR_DEVICE_ID])
    if not (user_id := call.context.user_id):
        return coordinator
    if (user := await hass.auth.async_get_user(user_id)) is None:
        raise UnknownUser(
            context=call.context, permission=POLICY_CONTROL, user_id=user_id
        )
    if user.is_admin:
        # even with no entities to check, such as all disabled
        return coordinator
    entities = er.async_entries_for_device(
        er.async_get(hass), call.data[ATTR_DEVICE_ID]
    )
    if not any(
        user.permissions.check_entity(entity.entity_id, POLICY_CONTROL)
        for entity in entities
    ):
        raise Unauthorized(
            context=call.context,
            permission=POLICY_CONTROL,
            user_id=user_id,
            perm_category=CAT_ENTITIES,
        )
    return coordinator


def _position(coordinator: VehicleCoordinator) -> tuple[float, float]:
    """Return the vehicle's latitude and longitude."""
    location = (coordinator.data or {}).get("gnssLocation") or {}
    latitude, longitude = location.get("latitude"), location.get("longitude")
    if latitude is None or longitude is None:
        raise HomeAssistantError(
            translation_domain=DOMAIN, translation_key="location_unknown"
        )
    return latitude, longitude


def _coordinates(
    hass: HomeAssistant, location: dict[str, float] | None
) -> tuple[float, float]:
    """Return a location's latitude and longitude, by default Home Assistant's home."""
    if location is None:
        return hass.config.latitude, hass.config.longitude
    return location[ATTR_LATITUDE], location[ATTR_LONGITUDE]


def _stop_coordinates(hass: HomeAssistant, stop: dict[str, Any]) -> tuple[float, float]:
    """Return a trip stop's latitude and longitude, by default Home Assistant's home.

    A place without its location is refused rather than planned to home.
    """
    if "place_id" in stop and ATTR_LOCATION not in stop:
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="place_without_location"
        )
    return _coordinates(hass, stop.get(ATTR_LOCATION))


def _user_id(coordinator: VehicleCoordinator) -> str:
    """Return the id of the account the vehicle's config entry signs in as."""
    return coordinator.config_entry.runtime_data.user_coordinator.data["id"]


def _to_celsius(hass: HomeAssistant, temperature: float) -> float:
    """Convert a cabin temperature in the user's unit to °C for a schedule.

    Raises if it's outside what a schedule allows. The limits are compared in the
    user's unit, as shown, so the minimum itself (60.8 °F) isn't rejected for a
    rounding error in the conversion.
    """
    unit = hass.config.units.temperature_unit
    low, high = (
        round(TemperatureConverter.convert(limit, UnitOfTemperature.CELSIUS, unit), 6)
        for limit in (
            DEPARTURE_SCHEDULE_TEMPERATURE_MINIMUM,
            DEPARTURE_SCHEDULE_TEMPERATURE_MAXIMUM,
        )
    )
    if not low <= temperature <= high:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="temperature_out_of_range",
            translation_placeholders={
                "min": f"{low:g}",
                "max": f"{high:g}",
                "unit": unit,
            },
        )
    return schedule_cabin_temperature(
        TemperatureConverter.convert(temperature, unit, UnitOfTemperature.CELSIUS)
    )


def _get_schedule_changes(hass: HomeAssistant, data: dict[str, Any]) -> dict[str, Any]:
    """Convert service data to departure schedule changes.

    The cabin temperature is entered in the user's configured unit system and
    converted to Celsius here, as the Rivian API only takes Celsius.
    """
    changes: dict[str, Any] = {}
    weekly: dict[str, Any] = {}
    settings: dict[str, Any] = {}
    comfort: dict[str, Any] = {}

    if ATTR_NAME in data:
        changes["name"] = data[ATTR_NAME]
    if ATTR_ENABLED in data:
        changes["isEnabled"] = data[ATTR_ENABLED]
    if ATTR_DAYS in data:
        weekly["days"] = [day for day in WEEK_DAYS_ORDERED if day in data[ATTR_DAYS]]
    if ATTR_DEPARTURE_TIME in data:
        value: time = data[ATTR_DEPARTURE_TIME]
        weekly["startsAtMin"] = value.hour * MINUTES_PER_HOUR + value.minute
    if ATTR_TEMPERATURE in data:
        comfort["cabinTempCelsius"] = _to_celsius(hass, data[ATTR_TEMPERATURE])
    if ATTR_FRONT_DEFROST in data:
        comfort["frontDefogDefrost"] = data[ATTR_FRONT_DEFROST]
    if levels := {
        key: data[surface]
        for surface, key in DEPARTURE_SCHEDULE_SURFACES.items()
        if surface in data
    }:
        comfort["surfaceHeatVentLevels"] = levels
    if ATTR_OVERRIDE_CHARGE_SCHEDULE in data:
        settings["shouldOverrideChargeSchedule"] = data[ATTR_OVERRIDE_CHARGE_SCHEDULE]

    if weekly:
        changes["repeatsWeekly"] = weekly
    if comfort:
        settings["comfortSettings"] = comfort
    if settings:
        changes["departureSettings"] = settings
    return changes


@callback
def async_setup_services(hass: HomeAssistant) -> None:
    """Set up the Rivian services."""

    async def create_departure_schedule(call: ServiceCall) -> None:
        """Create a departure schedule."""
        coordinator = await _async_get_controlled_vehicle(hass, call)
        await coordinator.create_departure_schedule(
            deep_merge(
                DEFAULT_DEPARTURE_SCHEDULE, _get_schedule_changes(hass, call.data)
            )
        )

    async def update_departure_schedule(call: ServiceCall) -> None:
        """Update a departure schedule."""
        coordinator = await _async_get_controlled_vehicle(hass, call)
        await coordinator.update_departure_schedule(
            call.data[ATTR_SCHEDULE_ID], _get_schedule_changes(hass, call.data)
        )

    async def delete_departure_schedule(call: ServiceCall) -> None:
        """Delete a departure schedule."""
        coordinator = await _async_get_controlled_vehicle(hass, call)
        await coordinator.delete_departure_schedule(call.data[ATTR_SCHEDULE_ID])

    async def precondition_cabin(call: ServiceCall) -> None:
        """Start cabin preconditioning through a temporary departure schedule."""
        coordinator = await _async_get_controlled_vehicle(hass, call)
        temperature = (
            _to_celsius(hass, call.data[ATTR_TEMPERATURE])
            if ATTR_TEMPERATURE in call.data
            else None
        )
        await coordinator.precondition_now(call.data.get(ATTR_LEAD_TIME), temperature)

    async def send_location(call: ServiceCall) -> None:
        """Send a location to the vehicle's navigation."""
        coordinator = await _async_get_controlled_vehicle(hass, call)
        if ATTR_DESTINATION in call.data:
            # a place comes with its location, so name the place in the error
            if "place_id" in call.data:
                raise ServiceValidationError(
                    translation_domain=DOMAIN, translation_key="place_and_destination"
                )
            if ATTR_LOCATION in call.data:
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="location_and_destination",
                )
        if call.data.get("address") and "place_id" not in call.data:
            # it would be ignored, sending the vehicle elsewhere, such as home
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="address_without_place",
            )
        if (location := call.data.get(ATTR_DESTINATION)) is None:
            latitude, longitude = _coordinates(hass, call.data.get(ATTR_LOCATION))
            if place_id := call.data.get("place_id"):
                if ATTR_LOCATION not in call.data:
                    # the place link carries the coordinates the vehicle navigates to
                    raise ServiceValidationError(
                        translation_domain=DOMAIN,
                        translation_key="place_without_location",
                    )
                location = place_url(
                    place_id,
                    call.data[ATTR_NAME],
                    latitude,
                    longitude,
                    call.data.get("address"),
                )
            else:
                # plain "lat,lng", as a Google Maps link to coordinates sent the
                # vehicle to an earlier destination instead. Fixed decimals, as the
                # default float format turns tiny values into 1e-05
                location = f"{latitude:.6f},{longitude:.6f}"
        try:
            response = await coordinator.api.send_location_to_vehicle(
                coordinator.vehicle_id, location
            )
            if not isinstance(body := await response.json(), dict):
                raise TypeError("no JSON object")
            share = (body.get("data") or {}).get("parseAndShareLocationToVehicle") or {}
            # result is 0 when Rivian accepted the location
            result = (share.get("publishResponse") or {}).get("result")
        except (ClientError, ValueError, TypeError, AttributeError) as err:
            # Such as an error page or empty body instead of JSON, which the client
            # can fail on reading itself: Rivian may still have sent it
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="location_failed",
                translation_placeholders={"error": type(err).__name__},
            ) from err
        except RivianApiException as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="location_failed",
                translation_placeholders={"error": str(err)},
            ) from err
        if result is None:
            # such as partial data with an error, which doesn't say it was refused
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="location_failed",
                translation_placeholders={"error": "no result"},
            )
        if result != 0:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="location_rejected"
            )

    async def search_places(call: ServiceCall) -> ServiceResponse:
        """Search for places, or suggest searches, from the vehicle or coordinates."""
        coordinator = await _async_get_controlled_vehicle(hass, call)
        if point := call.data.get(ATTR_LOCATION):
            near = (point[ATTR_LATITUDE], point[ATTR_LONGITUDE])
        else:
            near = _position(coordinator)
        try:
            if call.data["autocomplete"]:
                predictions = await coordinator.api.suggest_places(
                    call.data["query"], *near
                )
                return {
                    "predictions": predictions[: call.data["max_results"]],
                    "results": [],
                }
            places = await coordinator.api.search_places(call.data["query"], *near)
        except (ClientError, ValueError, AttributeError) as err:
            # Such as an error page or empty body, which the client fails on reading
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="search_failed",
                translation_placeholders={"error": type(err).__name__},
            ) from err
        except RivianApiException as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="search_failed",
                translation_placeholders={"error": str(err)},
            ) from err
        results = []
        for place in places:
            if len(results) == call.data["max_results"]:
                break
            location = place.get("location") or {}
            point = location.get("navCoordinate") or location.get("coordinate") or {}
            if point.get("latitude") is None or point.get("longitude") is None:
                # can't be navigated to, or passed on to send_location
                continue
            drive = place.get("driveDetails") or {}
            results.append(
                {
                    "place_id": place["id"],
                    "name": place["name"],
                    "address": location.get("formattedAddress"),
                    # shaped like a location selector's value, for send_location
                    "location": {
                        "latitude": point.get("latitude"),
                        "longitude": point.get("longitude"),
                    },
                    "drive_distance": drive.get("driveDistance"),
                    "drive_duration": drive.get("driveDuration"),
                }
            )
        return {"predictions": [], "results": results}

    async def plan_trip(call: ServiceCall) -> ServiceResponse:
        """Plan a trip with Rivian's planner, without sending it to the vehicle."""
        coordinator = await _async_get_controlled_vehicle(hass, call)
        if point := call.data.get(ATTR_LOCATION):
            origin = _coordinates(hass, point)
        else:
            origin = _position(coordinator)
        starting_charge = call.data.get(
            ATTR_STARTING_CHARGE, coordinator.get("batteryLevel")
        )
        stops = [_stop_coordinates(hass, stop) for stop in call.data[ATTR_STOPS]]
        if starting_charge is None:
            # the planner would assume a full battery
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="charge_unknown"
            )
        try:
            answer = await coordinator.api.plan_trip(
                coordinator.vehicle_id,
                origin,
                stops,
                call.data[ATTR_ARRIVAL_RANGE],
                starting_charge,
                # the settings `send_trip` has the vehicle plan with
                has_adapter=True,
                network_preferences=dict.fromkeys(CHARGING_NETWORK_IDS, 1),
                avoid_tolls=False,
            )
        except (ClientError, ValueError, AttributeError) as err:
            # Such as an error page or empty body, which the client fails on reading
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="plan_failed",
                translation_placeholders={"error": type(err).__name__},
            ) from err
        except RivianApiException as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="plan_failed",
                translation_placeholders={"error": str(err)},
            ) from err
        if not (status := answer.get("status")):
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="plan_failed",
                translation_placeholders={"error": "no answer"},
            )
        # the first plan, as the planner can give alternatives; none without a route
        plan = next(iter(answer.get("plans") or []), {})
        summary = plan.get("summary") or {}
        return {
            "status": status,
            "drive_distance": summary.get("totalDriveDistanceMeters"),
            "drive_duration": summary.get("totalDriveDurationSeconds"),
            "charge_duration": summary.get("totalChargeDurationSeconds"),
            "total_duration": summary.get("totalTripDurationSeconds"),
            "arrival_charge": summary.get("arrivalSOCPercent"),
            "waypoints": [
                {
                    "location": {
                        "latitude": waypoint.get("latitude"),
                        "longitude": waypoint.get("longitude"),
                    },
                    # set on the charging stops the planner added
                    "charger": (charger := waypoint.get("charger") or {}).get("name"),
                    "charge_duration": charger.get("chargeDurationSeconds"),
                    "arrival_charge": waypoint.get("arrivalSOCPercent"),
                    "departure_charge": waypoint.get("departureSOCPercent"),
                }
                for waypoint in plan.get("waypoints") or []
            ],
        }

    async def send_trip(call: ServiceCall) -> None:
        """Send stops to the vehicle, which plans the route and charging stops."""
        coordinator = await _async_get_controlled_vehicle(hass, call)
        origin = _position(coordinator)
        user_id = _user_id(coordinator)
        stops = [
            (
                stop.get(ATTR_NAME) or f"Stop {number}",
                *_stop_coordinates(hass, stop),
            )
            for number, stop in enumerate(call.data[ATTR_STOPS], 1)
        ]
        try:
            # the vehicle ignores a new trip while navigating another one
            await coordinator.api.end_trip(coordinator.vehicle_id, user_id)
            sent = await coordinator.api.send_trip_to_vehicle(
                coordinator.vehicle_id, origin, stops, call.data[ATTR_ARRIVAL_RANGE]
            )
        except RivianApiException as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="trip_failed",
                translation_placeholders={"error": str(err)},
            ) from err
        if not sent:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="trip_rejected"
            )

    async def end_trip(call: ServiceCall) -> None:
        """End the trip the vehicle is navigating."""
        coordinator = await _async_get_controlled_vehicle(hass, call)
        try:
            ended = await coordinator.api.end_trip(
                coordinator.vehicle_id, _user_id(coordinator)
            )
        except RivianApiException as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="end_trip_failed",
                translation_placeholders={"error": str(err)},
            ) from err
        if not ended:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="end_trip_rejected"
            )

    hass.services.async_register(
        DOMAIN,
        SERVICE_CREATE_DEPARTURE_SCHEDULE,
        create_departure_schedule,
        schema=CREATE_DEPARTURE_SCHEDULE_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_UPDATE_DEPARTURE_SCHEDULE,
        update_departure_schedule,
        schema=UPDATE_DEPARTURE_SCHEDULE_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_DELETE_DEPARTURE_SCHEDULE,
        delete_departure_schedule,
        schema=DELETE_DEPARTURE_SCHEDULE_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_PRECONDITION_CABIN,
        precondition_cabin,
        schema=PRECONDITION_CABIN_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_SEND_LOCATION,
        send_location,
        schema=SEND_LOCATION_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_SEND_TRIP,
        send_trip,
        schema=SEND_TRIP_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_END_TRIP,
        end_trip,
        schema=END_TRIP_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_SEARCH_PLACES,
        search_places,
        schema=SEARCH_PLACES_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_PLAN_TRIP,
        plan_trip,
        schema=PLAN_TRIP_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
