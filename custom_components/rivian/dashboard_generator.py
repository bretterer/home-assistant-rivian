"""Automated Turnkey Dashboard Generator for Rivian Trip Efficiency & Analytics."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import json
import logging
from typing import TYPE_CHECKING, Any, Final
import weakref

from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.storage import Store

from .const import DASHBOARD_SCHEMA_VERSION, DOMAIN
from .demo import get_demo_vehicles
from .helpers import async_entries_with_entities

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)

DEFAULT_URL_PATH = "rivian-dashboard"
DEFAULT_TITLE = "Rivian"
DEFAULT_ICON = "mdi:car-electric"

# One generation at a time per instance: the id-clash and ownership checks
# must still hold when the dashboard is written and registered
_GENERATION_LOCKS: weakref.WeakKeyDictionary[Any, asyncio.Lock] = (
    weakref.WeakKeyDictionary()
)


def _live_storage_dashboard(hass: HomeAssistant, url_path: str) -> Any | None:
    """Return Lovelace's live storage-mode dashboard for ``url_path``, if registered.

    Once Lovelace has loaded a dashboard it serves the config from memory, so a
    direct write to the storage file stays invisible to browsers until a restart.
    Saving through this object, as the dashboard editor does, updates memory and
    file together and tells open browsers to reload.
    """
    dashboards = getattr(hass.data.get("lovelace"), "dashboards", None)
    if not isinstance(dashboards, dict):
        return None
    dashboard = dashboards.get(url_path)
    if getattr(dashboard, "mode", None) != "storage":
        return None
    return dashboard


def _notify_restart_needed(hass: HomeAssistant, title: str, url_path: str) -> None:
    """Tell the user a newly created dashboard needs one restart to appear."""
    message = (
        f"The **{title}** dashboard was created. Restart Home Assistant once to "
        f"add it to the sidebar (at `/{url_path}`). Regenerating it later applies "
        "without a restart."
    )
    _LOGGER.warning(
        "Dashboard '%s' (/%s) was created; restart Home Assistant to show it",
        title,
        url_path,
    )
    try:
        from homeassistant.components import persistent_notification

        persistent_notification.async_create(
            hass,
            message,
            title="Rivian dashboard created",
            notification_id=f"rivian_dashboard_{url_path}",
        )
    except Exception as err:  # noqa: BLE001 - the log line above still informs
        _LOGGER.debug("Could not create restart notification: %s", err)


async def _async_save_dashboard_config(
    hass: HomeAssistant, url_path: str, storage_key: str, config: dict[str, Any]
) -> None:
    """Save a dashboard's config so Lovelace serves it immediately."""
    if (dashboard := _live_storage_dashboard(hass, url_path)) is not None:
        await dashboard.async_save(config)
        return
    # Not registered with Lovelace yet (a brand-new dashboard): its file is read
    # when it's first loaded, after the restart that registers it.
    await Store(hass, 1, storage_key).async_save({"config": config})
    hass.bus.async_fire("lovelace_updated", {"url_path": url_path})


ENTITY_KEY_MAP: Final[dict[str, tuple[str, str]]] = {
    "soc": ("sensor", "battery_level"),
    "soc_limit": ("sensor", "battery_limit"),
    "range": ("sensor", "distance_to_empty"),
    "odometer": ("sensor", "vehicle_mileage"),
    "power_state": ("sensor", "power_state"),
    "gear": ("sensor", "gear_status"),
    "cabin_temperature": ("sensor", "cabin_temperature"),
    "location": ("device_tracker", "location"),
    "locked": ("binary_sensor", "locked_state"),
    "charging": ("binary_sensor", "charger_state"),
    "plugged_in": ("binary_sensor", "charger_status"),
    "charge_port": ("binary_sensor", "charge_port"),
    "charging_rate": ("sensor", "charging_rate"),
    "charging_speed": ("sensor", "charging_speed"),
    "charging_energy_delivered": ("sensor", "charging_energy_delivered"),
    "charging_time_remaining": ("sensor", "time_to_end_of_charge"),
    "charging_range_added": ("sensor", "charging_range_added"),
    "charging_cost": ("sensor", "charging_cost"),
    "software": ("update", "software_ota"),
    "drive_status": ("sensor", "drive_status"),
    "efficiency_30d": ("sensor", "efficiency_30d"),
    "efficiency_all_time": ("sensor", "efficiency_all_time"),
    "last_drive_efficiency": ("sensor", "last_drive_efficiency"),
    "image_light": ("image", "light-three-quarter"),
    "image_dark": ("image", "dark-three-quarter"),
    # The picture saved for the vehicle, if any (see vehicle_picture.py).
    "picture": ("image", "picture"),
}

# The subset of ENTITY_KEY_MAP surfaced to the Overview tab's vehicle card.
OVERVIEW_ENTITY_KEYS: Final[tuple[str, ...]] = (
    "soc",
    "soc_limit",
    "range",
    "odometer",
    "location",
    "locked",
    "charging",
    "plugged_in",
    "charging_rate",
    "power_state",
    "gear",
    "drive_status",
    "image_light",
    "image_dark",
    "picture",
)


async def _async_resolve_vehicle_entities(
    hass: HomeAssistant, vin: str
) -> dict[str, str]:
    """Resolve a vehicle's core/drive entity ids through the entity registry.

    Entity naming varies per install (users rename entities, HA slugifies
    differently across versions, etc.), so ids are never guessed: only a key
    whose (domain, DOMAIN, f"{vin}-{key}") unique_id is actually registered
    is returned. Non-string lookups (e.g. a MagicMock in tests) are treated
    as unresolved rather than surfaced as a broken entity id.
    """
    if not vin:
        return {}
    registry = er.async_get(hass)
    resolved: dict[str, str] = {}
    for name, (domain, key) in ENTITY_KEY_MAP.items():
        entity_id = registry.async_get_entity_id(domain, DOMAIN, f"{vin}-{key}")
        if isinstance(entity_id, str):
            resolved[name] = entity_id
    return resolved


def _model_str(v_info: dict[str, Any]) -> str:
    """Build a "<year> <model>" label from a discovered vehicle info dict."""
    model = v_info.get("model")
    year = v_info.get("model_year") or v_info.get("modelYear")
    if model and year:
        return f"{year} {model}"
    return str(model) if model else ""


def _collect_vehicle_models(hass: HomeAssistant) -> dict[str, str]:
    """Map every discovered VIN to its "<year> <model>" label, if known.

    Demo vehicles (see ``demo.py``) contribute their model name (e.g. "R2").
    """
    models: dict[str, str] = {}
    for demo in get_demo_vehicles(hass):
        models[demo["vin"]] = demo.get("model", "")
    # The same entries discovery lists, so a vehicle never loses its model
    for entry in async_entries_with_entities(hass):
        for v_info in entry.runtime_data.vehicles.values():
            vin = str(v_info.get("vin") or "")
            if vin:
                models[vin] = _model_str(v_info)
    return models


def _build_overview_view(
    vehicles_with_entry: list[tuple[str, str, str, str]],
    entities_by_vin: dict[str, dict[str, str]],
    vehicle_models: dict[str, str],
    url_path: str,
) -> dict[str, Any]:
    """Build the Overview tab: one `rivian-overview-card` listing every vehicle.

    No picker, no conditionals, regardless of vehicle count -- the card
    itself handles listing more than one vehicle. A vehicle without a
    resolved VIN is listed with its name only and an empty entities map.
    """
    vehicles_payload: list[dict[str, Any]] = []
    for name, _prefix, vin, _entry_id in vehicles_with_entry:
        entities = entities_by_vin.get(vin, {}) if vin else {}
        vehicles_payload.append(
            {
                "vin": vin,
                "name": name,
                "model": vehicle_models.get(vin, "") if vin else "",
                "entities": {
                    key: entities[key]
                    for key in OVERVIEW_ENTITY_KEYS
                    if key in entities
                },
            }
        )
    return {
        # Titled "Vehicles"; the path stays "overview" so bookmarks still work.
        "title": "Vehicles",
        "path": "overview",
        "icon": "mdi:car-multiple",
        "show_icon_and_title": True,
        # A panel view gives the card the full width, which the wide layout
        # (vehicles in one horizontally scrolling row) needs.
        "panel": True,
        "cards": [
            {
                "type": "custom:rivian-overview-card",
                "vehicles": vehicles_payload,
                "drives_path": f"/{url_path}/drives",
            }
        ],
    }


def _has_vin(vehicles: list[tuple[str, str, str]]) -> bool:
    return any(vin for (_name, _prefix, vin) in vehicles)


def _build_panel_view(
    vehicles: list[tuple[str, str, str]],
    *,
    title: str,
    path: str,
    icon: str,
    card_type: str,
) -> dict[str, Any]:
    """Build a panel-mode tab holding ONE card for every vehicle.

    The card follows the shared vehicle selection (the vehicle bar is drawn
    inside the card's header); its optional ``vins`` config would pin a fixed
    set instead. Without any resolved VIN there is nothing to show.
    """
    return {
        "title": title,
        "path": path,
        "icon": icon,
        # Tabs show their icon AND name (HA otherwise shows only the icon).
        "show_icon_and_title": True,
        "panel": True,
        "cards": [{"type": card_type}] if _has_vin(vehicles) else [],
    }


def _build_drives_view(vehicles: list[tuple[str, str, str]]) -> dict[str, Any]:
    """Build the panel-mode Drives tab: one drive-explorer card."""
    return _build_panel_view(
        vehicles,
        title="Drives",
        path="drives",
        icon="mdi:map-marker-path",
        card_type="custom:rivian-drive-explorer-card",
    )


def _build_places_view(vehicles: list[tuple[str, str, str]]) -> dict[str, Any]:
    """Build the panel-mode Places tab: one places card."""
    return _build_panel_view(
        vehicles,
        title="Destinations",
        path="places",
        icon="mdi:map-marker-star",
        card_type="custom:rivian-places-card",
    )


def _build_charging_view(vehicles: list[tuple[str, str, str]]) -> dict[str, Any]:
    """Build the panel-mode Charging tab: one charging & battery card."""
    return _build_panel_view(
        vehicles,
        title="Charging",
        path="charging",
        icon="mdi:ev-station",
        card_type="custom:rivian-charging-card",
    )


def _build_efficiency_view(vehicles: list[tuple[str, str, str]]) -> dict[str, Any]:
    """Build the panel-mode Efficiency tab: one efficiency card."""
    return _build_panel_view(
        vehicles,
        title="Efficiency",
        path="efficiency",
        icon="mdi:chart-scatter-plot",
        card_type="custom:rivian-efficiency-card",
    )


def _build_routes_view(vehicles: list[tuple[str, str, str]]) -> dict[str, Any]:
    """Build the panel-mode Routes tab: one favorite-drives card."""
    return _build_panel_view(
        vehicles,
        title="Fav Routes",
        path="routes",
        icon="mdi:routes",
        card_type="custom:rivian-routes-card",
    )


async def async_discover_vehicle_prefixes(
    hass: HomeAssistant,
) -> list[tuple[str, str, str, str]]:
    """Discover configured Rivian vehicle names, entity ID prefixes, VINs, and entry ids.

    The fourth tuple element is the owning config entry's `entry_id`; it's
    empty when discovered via the entity-registry fallback below, which has
    no entry context.
    """
    results: list[tuple[str, str, str, str]] = []
    entity_registry = er.async_get(hass)

    # Check the loaded config entries, and one still setting up whose
    # entities are added (the first setup's dashboard is made while it does)
    seen_vins: set[str] = set()
    for entry in async_entries_with_entities(hass):
        entry_id = entry.entry_id
        for v_info in entry.runtime_data.vehicles.values():
            name = str(v_info.get("name") or v_info.get("model") or "Rivian")
            vin = str(v_info.get("vin") or "")
            if vin in seen_vins:
                continue  # two accounts share the vehicle: listed once
            if vin:
                seen_vins.add(vin)

            # Exact match through the registry first: with several
            # vehicles, the name/"rivian" substring heuristics below can
            # map one vehicle onto another's entities.
            registered = (
                entity_registry.async_get_entity_id(
                    "sensor", DOMAIN, f"{vin}-last_drive_efficiency"
                )
                if vin
                else None
            )
            if isinstance(registered, str) and registered.endswith(
                "_last_drive_efficiency"
            ):
                prefix = registered[: -len("last_drive_efficiency")]
                results.append((name, prefix, vin, str(entry_id)))
                continue

            # Look up matching entity in hass.states
            for entity_id in hass.states.async_entity_ids("sensor"):
                if entity_id.endswith("_last_drive_efficiency") and (
                    (vin and vin.lower() in entity_id.lower())
                    or (name and name.lower().replace(" ", "_") in entity_id.lower())
                    or "rivian" in entity_id.lower()
                ):
                    prefix = entity_id[: -len("last_drive_efficiency")]
                    results.append((name, prefix, vin, str(entry_id)))
                    break
            else:
                # Efficiency sensor renamed or disabled: the cards find the
                # vehicle by VIN, so it's listed all the same
                if vin:
                    results.append((name, "", vin, str(entry_id)))

    if not results:
        # Fallback: scan all sensor entities for *_last_drive_efficiency and
        # recover the VIN from the entity registry's unique_id (f"{vin}-{key}").
        for entity_id in hass.states.async_entity_ids("sensor"):
            if entity_id.endswith("_last_drive_efficiency"):
                prefix = entity_id[: -len("last_drive_efficiency")]
                v_name = prefix.replace("sensor.", "").replace("_", " ").title().strip()
                vin = ""
                entry = entity_registry.async_get(entity_id)
                if entry and entry.unique_id.endswith("-last_drive_efficiency"):
                    vin = entry.unique_id[: -len("-last_drive_efficiency")]
                results.append((v_name, prefix, vin, ""))

    # Demo vehicles (no entities, no config entry of their own) join the
    # real ones under the first real vehicle's entry id.
    known_vins = {vin for (_n, _p, vin, _e) in results}
    entry_id = next((eid for (_n, _p, _v, eid) in results if eid), "")
    for demo in get_demo_vehicles(hass):
        if demo["vin"] not in known_vins:
            results.append((demo["name"], "", demo["vin"], entry_id))

    return results


async def async_create_efficiency_dashboard(
    hass: HomeAssistant,
    title: str = DEFAULT_TITLE,
    icon: str = DEFAULT_ICON,
    url_path: str = DEFAULT_URL_PATH,
    should_write: Callable[[], bool] | None = None,
) -> bool:
    """Create or update the turnkey, tabbed Rivian dashboard in Home Assistant.

    Views/tabs are generated in order: Overview, Drives (panel), Places
    (panel), Routes (panel), Charging (panel) and Efficiency (panel). The Overview tab is a
    single `rivian-overview-card` listing every vehicle (see
    `_build_overview_view`). Drives, Places and Routes each hold ONE card
    that follows the shared vehicle selection. Charging is a panel view holding the one
    `rivian-charging-card` and Efficiency the one `rivian-efficiency-card` (the
    vehicle bar renders inside each). There is no picker or conditional card
    anywhere.
    ``should_write`` is asked just before the first write; when it says
    no, nothing is written and this returns False.
    """
    lock = _GENERATION_LOCKS.setdefault(hass, asyncio.Lock())
    async with lock:
        return await _async_create_dashboard_locked(
            hass, title, icon, url_path, should_write
        )


def _is_rivian_config(config: Any) -> bool:
    """Return whether a dashboard config is empty or was generated by Rivian.

    Every generated config carries ``schema_version``, the only proof of
    ownership: a dashboard built by hand from Rivian cards is the user's.
    """
    if not config:
        return True
    if not isinstance(config, dict):
        return False
    if "schema_version" in config:
        return True
    if "views" not in config:
        # A strategy dashboard, or anything else with no views of its own
        return False
    # Only a dashboard with no views at all is empty; any view (even one
    # holding just badges) is someone's layout
    return not config["views"]


async def _async_existing_config(
    hass: HomeAssistant, url_path: str, dashboard_id: str, registered: bool
) -> tuple[bool, Any]:
    """Return (storage mode, config) of the dashboard already at ``url_path``.

    Only Lovelace's ConfigNotFound (nothing saved yet) counts as no config;
    any other load error raises, so an unreadable dashboard is never replaced.
    """
    dashboards = getattr(hass.data.get("lovelace"), "dashboards", None)
    live = dashboards.get(url_path) if isinstance(dashboards, dict) else None
    if live is not None:
        if getattr(live, "mode", None) != "storage":
            return False, None
        try:
            return True, await live.async_load(False)
        except Exception as err:
            # Matched by name: importing the lovelace component here would
            # load it (and its dependencies) for every Rivian install
            if type(err).__name__ == "ConfigNotFound":
                return True, None
            raise HomeAssistantError(
                f"The dashboard at /{url_path} couldn't be read, so it wasn't "
                f"replaced: {err}"
            ) from err
    if not registered:
        return True, None
    data = await Store(hass, 1, f"lovelace.{dashboard_id}").async_load()
    return True, (data or {}).get("config")


def _config_storage_key(hass: HomeAssistant, url_path: str, dashboard_id: str) -> str:
    """Return the storage key that holds the config of the dashboard at a path."""
    live = _live_storage_dashboard(hass, url_path)
    live_id = getattr(live, "config", None)
    if isinstance(live_id, dict) and isinstance(live_id.get("id"), str):
        return f"lovelace.{live_id['id']}"
    return f"lovelace.{dashboard_id}"


async def _async_undo_live_save(
    hass: HomeAssistant, url_path: str, saved: dict[str, Any], previous: Any
) -> None:
    """Put back a live dashboard's previous config after its file write failed.

    Lovelace replaces the config in memory before writing the file, so open
    browsers would show what a restart drops. Only while memory still holds
    the generated config: an edit saved since then is kept.
    """
    live = _live_storage_dashboard(hass, url_path)
    if live is None:
        return
    try:
        if await live.async_load(False) != saved:
            return
        if previous:
            await live.async_save(previous)
        else:
            await live.async_delete()
    except Exception as err:  # noqa: BLE001 - the action reports the failure
        _LOGGER.warning(
            "Couldn't put back the earlier /%s dashboard: %s", url_path, err
        )


async def _async_create_dashboard_locked(
    hass: HomeAssistant,
    title: str,
    icon: str,
    url_path: str,
    should_write: Callable[[], bool] | None = None,
) -> bool:
    """Generate and register the dashboard; the caller holds the lock."""
    dashboards_store = Store(hass, 1, "lovelace_dashboards")
    dashboards_data = await dashboards_store.async_load() or {"items": []}
    registration = next(
        (
            item
            for item in dashboards_data.get("items", [])
            if item.get("url_path") == url_path
        ),
        None,
    )
    # A registered dashboard keeps its own id (Home Assistant adds "_2" and so
    # on when the one derived from the path was taken)
    registered_id = registration.get("id") if registration else None
    dashboard_id = (
        registered_id
        if isinstance(registered_id, str) and registered_id
        else url_path.replace("-", "_")
    )
    # A new one's configuration is stored under the id, which another path can
    # share ("a-b" and "a_b"): refuse before writing over that dashboard's
    clash = next(
        (
            item
            for item in dashboards_data.get("items", [])
            if item.get("id") == dashboard_id and item.get("url_path") != url_path
        ),
        None,
    )
    if clash is not None:
        raise HomeAssistantError(
            f"The dashboard at /{clash.get('url_path')} already uses the "
            f"storage id {dashboard_id}; choose another url_path"
        )
    # A dashboard of the user's own at this path is never replaced
    registered = registration is not None
    storage, existing_config = await _async_existing_config(
        hass, url_path, dashboard_id, registered
    )
    if not storage or not _is_rivian_config(existing_config):
        raise HomeAssistantError(
            f"The dashboard at /{url_path} wasn't made by the Rivian integration; "
            "choose another url_path"
        )
    vehicles_with_entry = await async_discover_vehicle_prefixes(hass)

    if not vehicles_with_entry:
        _LOGGER.warning(
            "No Rivian vehicle efficiency entities found to generate dashboard"
        )
        vehicles_with_entry = [("Rivian", "sensor.rivian_", "", "")]

    for vehicle_name, _prefix, vin, _entry_id in vehicles_with_entry:
        if not vin:
            _LOGGER.warning(
                "No VIN resolved for %s; analytics charts and the drive "
                "explorer will be omitted for it. Re-run this service once "
                "the vehicle's entities are fully registered",
                vehicle_name,
            )

    vehicles = [
        (name, prefix, vin) for (name, prefix, vin, _eid) in vehicles_with_entry
    ]

    entities_by_vin: dict[str, dict[str, str]] = {}
    for _name, _prefix, vin in vehicles:
        if vin:
            entities_by_vin[vin] = await _async_resolve_vehicle_entities(hass, vin)
    vehicle_models = _collect_vehicle_models(hass)

    overview_view = _build_overview_view(
        vehicles_with_entry, entities_by_vin, vehicle_models, url_path
    )
    drives_view = _build_drives_view(vehicles)
    places_view = _build_places_view(vehicles)
    routes_view = _build_routes_view(vehicles)
    charging_view = _build_charging_view(vehicles)
    efficiency_view = _build_efficiency_view(vehicles)

    views: list[dict[str, Any]] = [
        overview_view,
        drives_view,
        routes_view,
        places_view,
        charging_view,
        efficiency_view,
        # No vehicle status/controls tab for now; a redesigned one is planned.
    ]

    dashboard_config = {
        "title": title,
        "schema_version": DASHBOARD_SCHEMA_VERSION,
        "views": views,
    }

    if should_write is not None and not should_write():
        return False

    # The steps above wait: an edit saved meanwhile (in the dashboard editor)
    # must not be written over
    _storage, current_config = await _async_existing_config(
        hass, url_path, dashboard_id, registered
    )
    if current_config != existing_config:
        raise HomeAssistantError(
            f"The dashboard at /{url_path} changed while it was being generated; "
            "run the action again"
        )

    # 1. Persist the dashboard configuration through Lovelace
    await _async_save_dashboard_config(
        hass, url_path, f"lovelace.{dashboard_id}", dashboard_config
    )
    # A failed write is only logged by Home Assistant (a live dashboard keeps
    # the new config in memory regardless): read the file back
    config_key = _config_storage_key(hass, url_path, dashboard_id)
    stored_config = (await Store(hass, 1, config_key).async_load() or {}).get("config")
    if stored_config != json.loads(json.dumps(dashboard_config)):
        await _async_undo_live_save(hass, url_path, dashboard_config, existing_config)
        raise HomeAssistantError(
            f"The configuration of /{url_path} couldn't be saved (Home Assistant "
            "logged why); fix that and run the action again"
        )
    _LOGGER.info("Saved dashboard configuration to .storage/lovelace.%s", dashboard_id)

    # 2. Register dashboard in .storage/lovelace_dashboards (read again: the
    # steps above wait, and the list may have changed meanwhile)
    dashboards_data = await dashboards_store.async_load() or {"items": []}
    items = dashboards_data.get("items", [])

    existing = next((item for item in items if item.get("url_path") == url_path), None)
    if existing:
        existing["title"] = title
        existing["icon"] = icon
        existing["show_in_sidebar"] = True
    else:
        items.append(
            {
                "id": dashboard_id,
                "title": title,
                "icon": icon,
                "url_path": url_path,
                "mode": "storage",
                "require_admin": False,
                "show_in_sidebar": True,
            }
        )

    dashboards_data["items"] = items
    await dashboards_store.async_save(dashboards_data)
    # A failed write is only logged by Home Assistant: read the file back
    stored = await Store(hass, 1, "lovelace_dashboards").async_load() or {}
    if not any(item.get("url_path") == url_path for item in stored.get("items", [])):
        raise HomeAssistantError(
            f"The dashboard configuration was saved, but /{url_path} couldn't be "
            "registered (Home Assistant logged why); fix that and run the action again"
        )
    _LOGGER.info(
        "Registered '%s' in lovelace_dashboards (url_path: %s)", title, url_path
    )
    if _live_storage_dashboard(hass, url_path) is None:
        # Lovelace's dashboards collection is private to the lovelace
        # integration, so a brand-new dashboard only appears after a restart.
        # Regenerating an existing one updates live (see step 1).
        _notify_restart_needed(hass, title, url_path)

    return True
