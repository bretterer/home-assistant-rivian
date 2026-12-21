"""Rivian (Unofficial)"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
import contextlib
from datetime import UTC, timedelta
from functools import partial
import json
import logging
import os
from typing import Any, Final

from rivian import Rivian
import voluptuous as vol

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    EVENT_HOMEASSISTANT_FINAL_WRITE,
    EVENT_HOMEASSISTANT_STARTED,
    Platform,
)
from homeassistant.core import Event, HomeAssistant, ServiceCall, callback
from homeassistant.exceptions import (
    ConfigEntryNotReady,
    HomeAssistantError,
    ServiceValidationError,
)
from homeassistant.helpers import config_validation as cv, device_registry as dr
from homeassistant.helpers.device_registry import (
    CONNECTION_NETWORK_MAC,
    DeviceEntry,
    format_mac,
)
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.helpers.issue_registry import (
    IssueSeverity,
    async_create_issue,
    async_delete_issue,
)
from homeassistant.helpers.service import async_register_admin_service
from homeassistant.helpers.storage import Store
from homeassistant.helpers.typing import ConfigType
from homeassistant.util import dt as dt_util

from . import charging_history
from .analytics_db import DEFAULT_DB_RELATIVE_PATH, AnalyticsDatabase
from .button import BUTTONS
from .climate import CLIMATE
from .const import (
    ATTR_ANALYTICS_DB,
    CONF_ANALYTICS_RETENTION_DAYS,
    CONF_DRIVE_ANALYTICS,
    CONF_PLACE_GEOCODING,
    CONF_TRACK_FULL_DETAIL_DAYS,
    CONF_TRACK_RETENTION_DAYS,
    CONF_VEHICLE_CONTROL,
    CONF_WEATHER_LOOKUPS,
    DASHBOARD_SCHEMA_VERSION,
    DEFAULT_ANALYTICS_RETENTION_DAYS,
    DEFAULT_DRIVE_ANALYTICS,
    DEFAULT_PLACE_GEOCODING,
    DEFAULT_TRACK_FULL_DETAIL_DAYS,
    DEFAULT_TRACK_RETENTION_DAYS,
    DEFAULT_WEATHER_LOOKUPS,
    DOMAIN,
    ISSUE_ANALYTICS_UNAVAILABLE,
    ISSUE_STATE_VALUES_CHANGED,
    ISSUE_URL,
    PRECONDITION_SCHEDULE_NAME,
    RIVIAN_ANALYTICS_UPDATED_EVENT,
    VERSION,
)
from .coordinator import (
    DEPARTURE_EMPTY_LIST_HOLD,
    DriverKeyCoordinator,
    RivianConfigEntry,
    RivianData,
    UserCoordinator,
    VehicleCoordinator,
    WallboxCoordinator,
    is_precondition_schedule,
)
from .cover import COVERS
from .dashboard_generator import (
    DEFAULT_ICON,
    DEFAULT_TITLE,
    DEFAULT_URL_PATH,
    async_create_efficiency_dashboard,
    async_discover_vehicle_prefixes,
)
from .demo import (
    async_install_demo,
    async_remove_demo,
    async_setup_demo_registry,
    async_teardown_demo_registry,
    is_demo_vin,
)
from .drive_storage import (
    ANALYTICS_BACKGROUND_TASKS_KEY,
    ANALYTICS_TASKS_KEY,
    DriveStore,
    async_cancel_background_analytics_tasks,
    async_track_analytics_task,
    async_wait_for_analytics_tasks,
    read_zone_states,
)
from .drive_tracker import DriveEvent, DriveTracker
from .frontend import (
    async_load_analytics_cards,
    async_register_cards,
    async_unload_analytics_cards,
)
from .helpers import (
    KEY_UNPAIRED,
    PLATFORMS_READY_KEY,
    async_active_entries,
    async_remove_unprovided_entities,
    departure_mutation_succeeded,
    departure_schedules_from_message,
    get_rivian_api_from_entry,
    has_departure_schedules,
    has_vehicle_control,
    redact_vin,
)
from .history_backfill import async_backfill_from_recorder
from .image import async_apply_vehicle_picture
from .lock import LOCKS
from .number import NUMBERS
from .pairing import (
    UNCONFIRMED_POLL_INTERVAL,
    async_forget_bond,
    async_update_pair_issue,
    bond_poll_remaining,
)
from .saved_state import SavedVehicleState, async_remove_saved_state
from .select import SELECTS
from .services import async_setup_services
from .statistics import STATISTICS_REWRITE_LOCKS_KEY, async_rewrite_statistics
from .switch import SWITCHES
from .vehicle_picture import async_picture_from_url
from .weather import OpenMeteoWeatherClient
from .websocket_api import async_register_websocket_api

SERVICE_BACKFILL_DRIVE_HISTORY = "backfill_drive_history"
SERVICE_CREATE_EFFICIENCY_DASHBOARD = "create_efficiency_dashboard"
SERVICE_SET_VEHICLE_PICTURE = "set_vehicle_picture"
SERVICE_REBUILD_HEAT_MAP = "rebuild_heat_map"
SERVICE_RECOMPUTE_DRIVE_STATS = "recompute_drive_stats"
SERVICE_FIT_ENERGY_MODEL = "fit_energy_model"
SERVICE_BACKFILL_WEATHER = "backfill_weather"
SERVICE_SNAP_ROUTE_GAPS = "snap_route_gaps"
SERVICE_REBUILD_PLACES = "rebuild_places"
SERVICE_REBUILD_ROUTES = "rebuild_routes"
SERVICE_IMPORT_CHARGING_HISTORY = "import_charging_history"
SERVICE_INFER_CHARGING_SESSIONS = "infer_charging_sessions"
SERVICE_CREATE_DEMO_DATA = "create_demo_data"
SERVICE_DELETE_DEMO_DATA = "delete_demo_data"
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

# Instance-wide state stored directly under hass.data[DOMAIN]; each config
# entry's own data lives in entry.runtime_data.
_ANALYTICS_DB_LOCK_KEY: Final = "_analytics_db_lock"
_FINAL_WRITE_UNSUB_KEY: Final = "_analytics_final_write_unsub"
# True once the dashboard task has started; until then, while Home Assistant is
# still starting, the remover of the listener that will start it
_DASHBOARD_AUTOCREATE_KEY: Final = "_dashboard_autocreate_claimed"
# Per-VIN locks around saving and showing a vehicle picture
_PICTURE_LOCKS_KEY: Final = "_vehicle_picture_locks"
# How long closing the database (last unload, removal, final write) waits for
# the must-finish analytics tasks; background ones are cancelled first
CLOSE_TASK_TIMEOUT_SECONDS: Final = 30
# When the analytics database wouldn't open (locked, disk full, I/O error),
# opening it is retried after these delays, the last one repeating; once it
# opens, the entry reloads to start analytics. The attempt count outlives that
# reload (keyed by entry id), so a lock that keeps coming back can't reload the
# entry every minute.
ANALYTICS_RETRY_DELAYS_S: Final = (60, 120, 300, 600)
_ANALYTICS_RETRY_ATTEMPTS_KEY: Final = "_analytics_retry_attempts"
_ZONE_LISTENER_REGISTERED_KEY: Final = "_zone_listener_registered"
_ZONE_LISTENER_REMOVE_KEY: Final = "_zone_listener_remove"

RETENTION_PRUNE_INITIAL_DELAY_SECONDS: Final = 30
RETENTION_PRUNE_INTERVAL: Final = timedelta(hours=24)
# A zone.* state_changed event schedules a zone resync after this long of
# quiet, so editing several zones in a row (or a batch zone import) triggers
# one resync, not one per zone.
ZONE_SYNC_DEBOUNCE_SECONDS: Final = 10

BACKFILL_SERVICE_SCHEMA = vol.Schema(
    {
        vol.Optional("vin"): cv.string,
        vol.Optional("days"): vol.Coerce(int),
        vol.Optional("dry_run", default=True): cv.boolean,
        vol.Optional("tracks", default=True): cv.boolean,
    }
)

CREATE_DASHBOARD_SERVICE_SCHEMA = vol.Schema(
    {
        vol.Optional("title", default=DEFAULT_TITLE): cv.string,
        vol.Optional("icon", default=DEFAULT_ICON): cv.string,
        vol.Optional("url_path", default=DEFAULT_URL_PATH): cv.string,
    }
)

SET_VEHICLE_PICTURE_SERVICE_SCHEMA = vol.Schema(
    {
        vol.Optional("vin"): cv.string,
        vol.Required("url"): cv.url,
    }
)

REBUILD_HEAT_MAP_SERVICE_SCHEMA = vol.Schema(
    {
        vol.Optional("vin"): cv.string,
    }
)

RECOMPUTE_DRIVE_STATS_SERVICE_SCHEMA = vol.Schema(
    {
        vol.Optional("vin"): cv.string,
    }
)

BACKFILL_WEATHER_SERVICE_SCHEMA = vol.Schema(
    {
        vol.Optional("vin"): cv.string,
        vol.Optional("days", default=365): vol.All(
            vol.Coerce(int), vol.Range(min=1, max=365)
        ),
    }
)

FIT_ENERGY_MODEL_SERVICE_SCHEMA = vol.Schema(
    {
        vol.Optional("vin"): cv.string,
    }
)

IMPORT_CHARGING_HISTORY_SERVICE_SCHEMA = vol.Schema(
    {
        vol.Optional("vin"): cv.string,
    }
)

INFER_CHARGING_SESSIONS_SERVICE_SCHEMA = vol.Schema(
    {
        vol.Optional("vin"): cv.string,
    }
)

SNAP_ROUTE_GAPS_SERVICE_SCHEMA = vol.Schema(
    {
        vol.Optional("vin"): cv.string,
    }
)

REBUILD_PLACES_SERVICE_SCHEMA = vol.Schema(
    {
        vol.Optional("vin"): cv.string,
    }
)

REBUILD_ROUTES_SERVICE_SCHEMA = vol.Schema(
    {
        vol.Optional("vin"): cv.string,
    }
)

CREATE_DEMO_DATA_SERVICE_SCHEMA = vol.Schema({})

DELETE_DEMO_DATA_SERVICE_SCHEMA = vol.Schema(
    {
        vol.Optional("vin"): cv.string,
    }
)

_LOGGER = logging.getLogger(__name__)
PLATFORMS: list[Platform] = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.CAMERA,
    Platform.CLIMATE,
    Platform.COVER,
    Platform.DEVICE_TRACKER,
    Platform.IMAGE,
    Platform.LOCK,
    Platform.NUMBER,
    Platform.SELECT,
    Platform.SENSOR,
    Platform.SWITCH,
    Platform.TIME,
    Platform.UPDATE,
]
# The description keys of the vehicle controls, which need Home Assistant's
# paired phone key, by platform
CONTROL_KEYS: Final[dict[str, set[str]]] = {
    Platform.BUTTON: {d.key for descriptions in BUTTONS.values() for d in descriptions},
    Platform.CLIMATE: {CLIMATE.key},
    Platform.COVER: {d.key for descriptions in COVERS.values() for d in descriptions},
    Platform.LOCK: {d.key for d in LOCKS},
    Platform.NUMBER: {d.key for d in NUMBERS},
    Platform.SELECT: {d.key for descriptions in SELECTS.values() for d in descriptions},
    Platform.SWITCH: {d.key for d in SWITCHES},
}
# How long to wait for a vehicle's departure schedules when removing the entry
DEPARTURE_SCHEDULES_WAIT = 10


async def _async_get_or_create_analytics_db(hass: HomeAssistant) -> AnalyticsDatabase:
    """Return the single shared AnalyticsDatabase for this HA instance.

    Created once per Home Assistant instance (not per config entry); a second
    vehicle/account config entry reuses the already-opened instance. Guarded
    by a lock so two config entries setting up concurrently can't both open
    the database.
    """
    domain_data = hass.data.setdefault(DOMAIN, {})
    lock: asyncio.Lock = domain_data.setdefault(_ANALYTICS_DB_LOCK_KEY, asyncio.Lock())
    async with lock:
        db: AnalyticsDatabase | None = domain_data.get(ATTR_ANALYTICS_DB)
        if db is None:
            db = AnalyticsDatabase(hass)
            await hass.async_add_executor_job(db.setup)
            domain_data[ATTR_ANALYTICS_DB] = db
            # Config entries aren't unloaded on shutdown, so close the
            # database (leaving the clean-shutdown mark) once the trackers
            # have flushed their checkpoints on the stop event.
            domain_data[_FINAL_WRITE_UNSUB_KEY] = hass.bus.async_listen_once(
                EVENT_HOMEASSISTANT_FINAL_WRITE,
                partial(_async_close_analytics_on_final_write, hass),
            )
    return db


async def _async_close_analytics_on_final_write(
    hass: HomeAssistant, _event: Any = None
) -> None:
    """Close the shared database when Home Assistant shuts down."""
    domain_data = hass.data.get(DOMAIN, {})
    # A listen-once listener is already gone once it fired; drop our handle so
    # nothing tries to remove it again
    domain_data.pop(_FINAL_WRITE_UNSUB_KEY, None)
    db: AnalyticsDatabase | None = domain_data.pop(ATTR_ANALYTICS_DB, None)
    if db is None:
        return
    await _async_close_analytics_db(hass, db)


async def _async_close_analytics_db(hass: HomeAssistant, db: AnalyticsDatabase) -> None:
    """Stop the in-flight analytics tasks, then close the database.

    The caller has already removed ``db`` from ``hass.data``. Background tasks
    (backfills, recomputes: safe to redo, and the ones Home Assistant cancels
    when it stops) are cancelled, so a reload never waits minutes for one.
    Must-finish tasks (the statistics rewrite) get up to
    ``CLOSE_TASK_TIMEOUT_SECONDS``; after that the database closes anyway and
    the stragglers fail against it.
    """
    if cancelled := await async_cancel_background_analytics_tasks(hass):
        _LOGGER.debug("Cancelled %s background analytics task(s)", cancelled)
    timeout = CLOSE_TASK_TIMEOUT_SECONDS
    if not await async_wait_for_analytics_tasks(hass, timeout):
        _LOGGER.warning(
            "Analytics tasks still running after %s s; closing the database anyway",
            timeout,
        )
    await hass.async_add_executor_job(db.close)


def _remove_final_write_listener(hass: HomeAssistant) -> None:
    """Remove the final-write listener if it hasn't fired."""
    if unsub := hass.data.get(DOMAIN, {}).pop(_FINAL_WRITE_UNSUB_KEY, None):
        unsub()


def _async_check_analytics_db_issues(
    hass: HomeAssistant, db: AnalyticsDatabase
) -> None:
    """Raise (or clear) repair issues reflecting the shared analytics DB's health."""
    try:
        if db.was_repaired:
            async_create_issue(
                hass,
                DOMAIN,
                "analytics_db_repaired",
                is_fixable=False,
                is_persistent=True,
                severity=IssueSeverity.WARNING,
                translation_key="analytics_db_repaired",
            )
        else:
            async_delete_issue(hass, DOMAIN, "analytics_db_repaired")

        if db.read_only:
            async_create_issue(
                hass,
                DOMAIN,
                "analytics_db_read_only",
                is_fixable=False,
                is_persistent=True,
                severity=IssueSeverity.WARNING,
                translation_key="analytics_db_read_only",
            )
        else:
            async_delete_issue(hass, DOMAIN, "analytics_db_read_only")
    except Exception as err:  # noqa: BLE001 - repair issues must never break setup
        _LOGGER.debug("Could not update analytics DB repair issues: %s", err)


async def _async_check_dashboard_staleness(hass: HomeAssistant) -> None:
    """Raise a repair issue if a dashboard this integration generated is outdated.

    Best-effort and defensive: any failure here is logged and swallowed, and
    must never fail integration setup.
    """
    try:
        dashboards_store: Store[Any] = Store(hass, 1, "lovelace_dashboards")
        dashboards_data = await dashboards_store.async_load()
        # The default Overview dashboard isn't listed in lovelace_dashboards
        store_keys = ["lovelace"] + [
            f"lovelace.{item['id']}"
            for item in (dashboards_data or {}).get("items", [])
            if item.get("id")
        ]
        stale_found = False
        for key in store_keys:
            config_store: Store[Any] = Store(hass, 1, key)
            config_data = await config_store.async_load()
            if not config_data:
                continue
            dashboard_config = config_data.get("config", {})
            # Only dashboards this integration generated carry a schema_version
            schema_version = dashboard_config.get("schema_version")
            if (
                isinstance(schema_version, int)
                and schema_version < DASHBOARD_SCHEMA_VERSION
            ):
                stale_found = True
                break

        if stale_found:
            async_create_issue(
                hass,
                DOMAIN,
                "dashboard_schema_stale",
                is_fixable=False,
                is_persistent=True,
                severity=IssueSeverity.WARNING,
                translation_key="dashboard_schema_stale",
            )
        else:
            async_delete_issue(hass, DOMAIN, "dashboard_schema_stale")
    except Exception as err:  # noqa: BLE001 - dashboard check must never break setup
        _LOGGER.debug("Dashboard staleness check failed (non-fatal): %s", err)


# Persisted once-per-instance flag for the first-setup dashboard. A small HA
# Store rather than the analytics DB's meta table: no executor round trip, and
# it stays independent of the database's lifecycle (a wiped or rebuilt
# analytics DB must not bring back a dashboard the user deleted).
_DASHBOARD_AUTOCREATE_STORE: Final = "rivian_dashboard_autocreate"


async def _async_dashboard_exists(hass: HomeAssistant, url_path: str) -> bool:
    """Return True if a Lovelace dashboard with ``url_path`` is registered."""
    dashboards = getattr(hass.data.get("lovelace"), "dashboards", None)
    if isinstance(dashboards, dict) and url_path in dashboards:
        return True
    data = await Store(hass, 1, "lovelace_dashboards").async_load()
    return any(
        item.get("url_path") == url_path for item in (data or {}).get("items", [])
    )


async def _async_auto_create_dashboard(hass: HomeAssistant) -> None:
    """Create the Rivian dashboard once per HA instance, on first setup.

    Skips when the persisted flag is already set. The flag is also set when the
    dashboard already exists, so deleting it later is never undone. Lovelace
    loads storage dashboards in YAML mode too, so that needs no exception.
    Waits for a later start when no vehicle's VIN is known yet. Never raises.
    """
    try:
        store: Store[Any] = Store(hass, 1, _DASHBOARD_AUTOCREATE_STORE)
        if (await store.async_load() or {}).get("created"):
            return

        if not await _async_dashboard_exists(hass, DEFAULT_URL_PATH):
            if not any(
                vin
                for _name, _prefix, vin, _entry_id in (
                    await async_discover_vehicle_prefixes(hass)
                )
            ):
                # A dashboard without VINs would show no vehicle; not marked
                # done, so the next start tries again
                _LOGGER.debug("No vehicle VIN known yet; dashboard not created")
                return

            def _analytics_running() -> bool:
                return bool(hass.data.get(DOMAIN, {}).get(_DASHBOARD_AUTOCREATE_KEY))

            # Asked again by the generator just before its first write, since
            # it can wait for its lock and for storage reads first
            if not _analytics_running() or not await async_create_efficiency_dashboard(
                hass=hass,
                title=DEFAULT_TITLE,
                icon=DEFAULT_ICON,
                url_path=DEFAULT_URL_PATH,
                should_write=_analytics_running,
            ):
                # Drive analytics stopped while this waited: its cards aren't
                # loaded, so no dashboard; the next start tries again
                return
            _LOGGER.info("Created the Rivian dashboard on first setup")
        await store.async_save({"created": True})
    except Exception as err:  # noqa: BLE001 - must never break setup
        _LOGGER.warning(
            "Could not create the Rivian dashboard automatically (run the "
            "rivian.create_efficiency_dashboard action to create it): %s",
            err,
        )


def _schedule_dashboard_autocreate(hass: HomeAssistant) -> None:
    """Start the first-setup dashboard task once per instance, without blocking."""
    domain_data = hass.data.setdefault(DOMAIN, {})
    if domain_data.get(_DASHBOARD_AUTOCREATE_KEY):
        return
    domain_data[_DASHBOARD_AUTOCREATE_KEY] = True

    # @callback: HA runs a plain (non-callback) listener in a worker thread,
    # where creating a task fails ("Task was destroyed but it is pending").
    @callback
    def _start(_event: Any = None) -> None:
        data = hass.data.get(DOMAIN, {})
        if not data.get(_DASHBOARD_AUTOCREATE_KEY):
            return  # drive analytics stopped before Home Assistant started
        data[_DASHBOARD_AUTOCREATE_KEY] = True
        hass.async_create_background_task(
            _async_auto_create_dashboard(hass), "rivian_dashboard_autocreate"
        )

    # Waits for HA to finish starting when it hasn't yet, so Lovelace and the
    # entity registry are fully populated. Analytics stopping first removes
    # the listener (_async_stop_analytics_frontend).
    if getattr(hass, "is_running", False):
        _start()
    else:
        domain_data[_DASHBOARD_AUTOCREATE_KEY] = hass.bus.async_listen_once(
            EVENT_HOMEASSISTANT_STARTED, _start
        )


@callback
def _async_stop_analytics_frontend(hass: HomeAssistant) -> None:
    """Stop loading the cards and cancel a dashboard creation not yet started.

    Called when no loaded entry runs drive analytics any more.
    """
    claim = hass.data.get(DOMAIN, {}).pop(_DASHBOARD_AUTOCREATE_KEY, None)
    if callable(claim):
        claim()
    async_unload_analytics_cards(hass)


def _async_register_zone_listener(hass: HomeAssistant) -> None:
    """Resync every store's places when an HA zone is added/changed/removed.

    Registered once per Home Assistant instance (not per config entry),
    guarded the same way as the WebSocket API's registration flag. Listens to
    every ``state_changed`` event rather than a fixed entity list, since
    zones can be created or deleted at any time; a burst of changes (editing
    several zones, or a batch import) collapses into one resync via
    ``async_call_later`` debouncing.
    """
    domain_data = hass.data.setdefault(DOMAIN, {})
    if domain_data.get(_ZONE_LISTENER_REGISTERED_KEY):
        return
    domain_data[_ZONE_LISTENER_REGISTERED_KEY] = True

    cancel_debounce: list[Any] = [None]

    async def _async_resync_all_zones() -> None:
        zones = read_zone_states(hass)
        # Places are shared by every vehicle, so the zones sync once for the
        # real dataset (never the demo one), not once per store.
        stores = [
            store
            for entry in hass.config_entries.async_loaded_entries(DOMAIN)
            for store in entry.runtime_data.drive_stores.values()
        ]
        if not stores:
            return
        try:
            await stores[0].async_sync_zones(zones)
        except Exception as err:  # noqa: BLE001 - a resync failure must not crash HA
            _LOGGER.warning("Zone resync failed: %s", err)
            return
        for store in stores:
            hass.bus.async_fire(RIVIAN_ANALYTICS_UPDATED_EVENT, {"vin": store.vin})

    @callback
    def _resync_all_zones(_now: Any = None) -> None:
        # Tracked, so unloading the last entry waits for a running resync
        async_track_analytics_task(
            hass, _async_resync_all_zones(), "rivian zone resync"
        )

    @callback
    def _on_state_changed(event: Event) -> None:
        entity_id = event.data.get("entity_id", "")
        if not entity_id.startswith("zone."):
            return
        if cancel_debounce[0] is not None:
            cancel_debounce[0]()
        cancel_debounce[0] = async_call_later(
            hass, ZONE_SYNC_DEBOUNCE_SECONDS, _resync_all_zones
        )

    domain_data[_ZONE_LISTENER_REMOVE_KEY] = hass.bus.async_listen(
        "state_changed", _on_state_changed
    )


def _drive_hour_start_ts(drive: Any) -> float | None:
    """Return the POSIX start of the hour a drive started in, or None."""
    start = dt_util.parse_datetime(drive.start_time or "")
    if start is None:
        return None
    if start.tzinfo is None:
        start = start.replace(tzinfo=UTC)
    return start.replace(minute=0, second=0, microsecond=0).timestamp()


def _make_drive_complete_listener(
    hass: HomeAssistant, vin: str, store: DriveStore
) -> Any:
    """Build a DriveTracker listener that reacts to a finished drive.

    On ``DriveEvent.DRIVE_COMPLETE`` it fires the ``rivian_analytics_updated``
    bus event (so the dashboard cards refetch) and schedules a long-term
    statistics rewrite from the drive's hour as a background task, which
    re-sums every drive in that hour (an earlier drive in the same hour stays
    in the totals and the hour's means). The listener itself is
    a synchronous ``@callback`` -- it never awaits -- so it cannot block the
    DriveTracker's notification loop; the actual (async, executor-bound)
    statistics write happens later on the event loop via the scheduled task,
    which unload and shutdown wait for (``async_track_analytics_task``) rather than
    cancel.
    """

    @callback
    def _on_drive_event(_drive_state: Any, event: DriveEvent) -> None:
        if event != DriveEvent.DRIVE_COMPLETE:
            return

        hass.bus.async_fire(RIVIAN_ANALYTICS_UPDATED_EVENT, {"vin": vin})

        last_drive = store.last_drive
        start = _drive_hour_start_ts(last_drive) if last_drive is not None else None
        if start is not None:
            async_track_analytics_task(
                hass,
                async_rewrite_statistics(hass, store, start),
                f"rivian_statistics_update_{vin}",
                background=False,
            )

    return _on_drive_event


async def _async_prune_analytics_retention(
    hass: HomeAssistant, entry: RivianConfigEntry, _now: Any = None
) -> None:
    """Prune analytics history older than the configured retention windows.

    Drive/vampire-drain retention (``analytics_retention_days``) and GPS
    track retention/thinning (``track_retention_days``/
    ``track_full_detail_days``) are independent settings -- a retention of
    ``0`` days means "keep forever" for whichever one it applies to, so each
    prune step runs (or is skipped) on its own rather than one governing
    both. Runs on the event loop but every blocking step (the SQLite
    delete/thin and the cache rebuild) is delegated to the executor by
    ``DriveStore.async_prune``/``async_prune_tracks``.

    Also refits each VIN's anchored energy-model coefficients once per call
    (this function runs once shortly after setup and then every 24 hours),
    via ``DriveStore.async_fit_energy_model``.
    """
    retention_days = entry.options.get(
        CONF_ANALYTICS_RETENTION_DAYS, DEFAULT_ANALYTICS_RETENTION_DAYS
    )
    track_retention_days = entry.options.get(
        CONF_TRACK_RETENTION_DAYS, DEFAULT_TRACK_RETENTION_DAYS
    )
    track_full_detail_days = entry.options.get(
        CONF_TRACK_FULL_DETAIL_DAYS, DEFAULT_TRACK_FULL_DETAIL_DAYS
    )

    for store in entry.runtime_data.drive_stores.values():
        if retention_days:
            try:
                removed = await store.async_prune(retention_days)
                if removed:
                    _LOGGER.debug(
                        "Pruned %d analytics rows for VIN %s (retention=%d days)",
                        removed,
                        redact_vin(store.vin),
                        retention_days,
                    )
            except Exception as err:  # noqa: BLE001 - a prune failure must not crash HA
                _LOGGER.warning(
                    "Analytics retention prune failed for VIN %s: %s",
                    redact_vin(store.vin),
                    err,
                )

        try:
            track_counts = await store.async_prune_tracks(
                track_retention_days, track_full_detail_days
            )
            if track_counts and (
                track_counts.get("deleted") or track_counts.get("thinned")
            ):
                _LOGGER.debug(
                    "Pruned/thinned GPS tracks for VIN %s: %s",
                    redact_vin(store.vin),
                    track_counts,
                )
        except Exception as err:  # noqa: BLE001 - a prune failure must not crash HA
            _LOGGER.warning(
                "Track retention prune failed for VIN %s: %s",
                redact_vin(store.vin),
                err,
            )

        try:
            result = await store.async_fit_energy_model()
            _LOGGER.debug(
                "Daily energy-model refit for VIN %s: %s", redact_vin(store.vin), result
            )
        except Exception as err:  # noqa: BLE001 - a fit failure must not crash HA
            _LOGGER.warning(
                "Energy-model refit failed for VIN %s: %s", redact_vin(store.vin), err
            )

    # The Rivian-app session list (at most once a day), station lookups for
    # fast charges, and the battery-capacity history (never pruned).
    try:
        await _async_charging_history_job(hass, entry)
    except Exception as err:  # noqa: BLE001 - must never crash HA
        _LOGGER.warning("Charging history job failed: %s", err)


async def _async_charging_history_job(
    hass: HomeAssistant, entry: RivianConfigEntry, force: bool = False
) -> dict[str, Any]:
    """Import the Rivian app's charging history and refresh the capacity history.

    Real vehicles only: demo vehicles are never imported. ``force`` skips the
    once-a-day guard (the ``rivian.import_charging_history`` service).
    """
    stores = entry.runtime_data.drive_stores
    vehicles = entry.runtime_data.vehicles
    client = entry.runtime_data.api
    vins_by_id = {
        vehicle_id: str(info["vin"])
        for vehicle_id, info in vehicles.items()
        if info.get("vin")
        and vehicle_id in stores
        and not stores[vehicle_id].is_demo
        and not is_demo_vin(hass, str(info["vin"]))
    }
    if not vins_by_id:
        return {"vehicles": {}}
    db = next(iter(stores.values()))._db
    # The OpenStreetMap station lookup follows the "place naming" option,
    # like every other lookup that sends a location out.
    lookup_stations = any(
        stores[vehicle_id]._place_geocoding for vehicle_id in vins_by_id
    )
    result: dict[str, Any] = {}
    if client is not None:
        result = await charging_history.async_run_history_job(
            hass, client, vins_by_id, db, force, lookup_stations
        )
    capacity: dict[str, int] = {}
    for vin in vins_by_id.values():
        capacity[vin] = await charging_history.async_update_capacity_history(
            hass, db, vin
        )
    result["capacity_rows"] = capacity
    # Outside temperature where each located session charged (Open-Meteo).
    weather: dict[str, int] = {}
    for vehicle_id, vin in vins_by_id.items():
        try:
            filled = await stores[vehicle_id].async_fill_session_temperatures()
        except Exception:
            _LOGGER.exception(
                "Charging weather lookup failed for VIN %s", redact_vin(vin)
            )
            continue
        weather[vin] = int(filled.get("updated") or 0)
    result["session_weather"] = weather
    # Charges the battery-level history shows that nothing recorded (they
    # fire the update event themselves when the stored set changed).
    inferred: dict[str, Any] = {}
    for vehicle_id, vin in vins_by_id.items():
        try:
            inferred[vin] = await stores[vehicle_id].async_infer_charging_sessions()
        except Exception:
            _LOGGER.exception(
                "Inferring charging sessions failed for VIN %s", redact_vin(vin)
            )
    result["inferred"] = inferred
    changed = any(
        (result.get("vehicles") or {}).get(vin, {}).get("matched")
        or (result.get("vehicles") or {}).get(vin, {}).get("inserted")
        or (result.get("stations") or {}).get(vin)
        or capacity.get(vin)
        or weather.get(vin)
        for vin in vins_by_id.values()
    )
    if changed:
        for vin in vins_by_id.values():
            hass.bus.async_fire(RIVIAN_ANALYTICS_UPDATED_EVENT, {"vin": vin})
    return result


def _tracked_service(
    hass: HomeAssistant,
    handler: Callable[[HomeAssistant, ServiceCall], Coroutine[Any, Any, None]],
) -> Callable[[ServiceCall], Coroutine[Any, Any, None]]:
    """Run an analytics service handler as a tracked task.

    Unloading the last entry then stops it (it's a background task, safe to
    run again) before closing the database, rather than closing the database
    under it. Shielded, so cancelling the service call itself doesn't stop the
    work half-way.
    """

    async def _async_run(call: ServiceCall) -> None:
        task = async_track_analytics_task(
            hass, handler(hass, call), f"rivian service {call.service}"
        )
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if task.cancelled() and (current is None or not current.cancelling()):
                # The unload stopped the work, not a cancel of this call
                raise HomeAssistantError(
                    f"rivian.{call.service} stopped because the Rivian "
                    "integration was unloaded; run it again once it's loaded"
                ) from None
            raise

    return _async_run


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up the Rivian integration."""
    async_setup_services(hass)
    # The analytics services, once per Home Assistant instance
    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_BACKFILL_DRIVE_HISTORY,
        _tracked_service(hass, _async_handle_backfill),
        schema=BACKFILL_SERVICE_SCHEMA,
    )
    try:
        await async_register_cards(hass)
    except Exception:  # the vehicles still set up without the dashboard cards
        _LOGGER.exception("Couldn't load the Rivian dashboard cards")
    # Admin only: it makes Home Assistant fetch an arbitrary URL.
    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_SET_VEHICLE_PICTURE,
        _tracked_service(hass, _async_handle_set_vehicle_picture),
        schema=SET_VEHICLE_PICTURE_SERVICE_SCHEMA,
    )
    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_CREATE_EFFICIENCY_DASHBOARD,
        _tracked_service(hass, _async_handle_create_dashboard),
        schema=CREATE_DASHBOARD_SERVICE_SCHEMA,
    )
    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_REBUILD_HEAT_MAP,
        _tracked_service(hass, _async_handle_rebuild_heat_map),
        schema=REBUILD_HEAT_MAP_SERVICE_SCHEMA,
    )
    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_RECOMPUTE_DRIVE_STATS,
        _tracked_service(hass, _async_handle_recompute_drive_stats),
        schema=RECOMPUTE_DRIVE_STATS_SERVICE_SCHEMA,
    )
    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_FIT_ENERGY_MODEL,
        _tracked_service(hass, _async_handle_fit_energy_model),
        schema=FIT_ENERGY_MODEL_SERVICE_SCHEMA,
    )
    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_SNAP_ROUTE_GAPS,
        _tracked_service(hass, _async_handle_snap_route_gaps),
        schema=SNAP_ROUTE_GAPS_SERVICE_SCHEMA,
    )
    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_REBUILD_PLACES,
        _tracked_service(hass, _async_handle_rebuild_places),
        schema=REBUILD_PLACES_SERVICE_SCHEMA,
    )
    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_REBUILD_ROUTES,
        _tracked_service(hass, _async_handle_rebuild_routes),
        schema=REBUILD_ROUTES_SERVICE_SCHEMA,
    )
    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_IMPORT_CHARGING_HISTORY,
        _tracked_service(hass, _async_handle_import_charging_history),
        schema=IMPORT_CHARGING_HISTORY_SERVICE_SCHEMA,
    )
    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_INFER_CHARGING_SESSIONS,
        _tracked_service(hass, _async_handle_infer_charging_sessions),
        schema=INFER_CHARGING_SESSIONS_SERVICE_SCHEMA,
    )
    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_BACKFILL_WEATHER,
        _tracked_service(hass, _async_handle_backfill_weather),
        schema=BACKFILL_WEATHER_SERVICE_SCHEMA,
    )
    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_CREATE_DEMO_DATA,
        _tracked_service(hass, _async_handle_create_demo_data),
        schema=CREATE_DEMO_DATA_SERVICE_SCHEMA,
    )
    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_DELETE_DEMO_DATA,
        _tracked_service(hass, _async_handle_delete_demo_data),
        schema=DELETE_DEMO_DATA_SERVICE_SCHEMA,
    )
    return True


def _analytics_stores(hass: HomeAssistant, vin: str | None = None) -> list[DriveStore]:
    """Return the drive stores of every loaded entry (one VIN's, with ``vin``).

    Raises ServiceValidationError when drive analytics isn't running for any
    vehicle, or for that VIN.
    """
    stores = [
        store
        for entry in hass.config_entries.async_loaded_entries(DOMAIN)
        for store in entry.runtime_data.drive_stores.values()
    ]
    if vin:
        stores = [store for store in stores if store.vin == vin]
        if not stores:
            raise ServiceValidationError(
                f"No Rivian vehicle with drive analytics turned on has VIN {vin}"
            )
    elif not stores:
        raise ServiceValidationError(
            "Drive analytics isn't turned on for any Rivian vehicle"
        )
    return stores


async def _async_handle_create_demo_data(
    hass: HomeAssistant, call: ServiceCall
) -> None:
    """Install (or replace) the synthetic Eagle, ID demo vehicles. Admin only."""
    _analytics_stores(hass)  # the demo lives in the analytics database
    installed = await async_install_demo(hass)
    _LOGGER.info("Installed demo vehicles: %s", installed)


async def _async_handle_delete_demo_data(
    hass: HomeAssistant, call: ServiceCall
) -> None:
    """Remove the demo vehicles (or one by VIN) completely. Admin only."""
    _analytics_stores(hass)  # the demo lives in the analytics database
    removed = await async_remove_demo(hass, call.data.get("vin"))
    _LOGGER.info("Removed demo vehicles: %s", removed)


async def _async_handle_backfill_weather(
    hass: HomeAssistant, call: ServiceCall
) -> None:
    """Handle the service call to fill wind/precipitation/pressure/humidity/air density.

    Add-only: fills only the still-empty condition columns (and the
    energy model's expected kWh) of stored routed drives from the
    Open-Meteo archive, rate-limited.
    """
    days = call.data.get("days", 365)
    targets = _analytics_stores(hass, call.data.get("vin"))
    if not any(store.weather_lookups for store in targets):
        raise HomeAssistantError(
            "Weather lookups are turned off in the Rivian integration's options"
        )
    for store in targets:
        result = await store.async_backfill_weather(days)
        _LOGGER.info("Weather backfill for VIN %s: %s", redact_vin(store.vin), result)
        if result.get("complete"):
            await hass.async_add_executor_job(store._db.mark_weather_seeded, store.vin)
        if result.get("updated"):
            hass.bus.async_fire(RIVIAN_ANALYTICS_UPDATED_EVENT, {"vin": store.vin})


async def _async_handle_import_charging_history(
    hass: HomeAssistant, call: ServiceCall
) -> None:
    """Handle the service call to import the Rivian app's completed sessions.

    Matches each completed session to the stored ones (enriching vendor,
    home/public and energy) or inserts the missing ones, then looks up
    station details for fast charges from OpenStreetMap. Real vehicles only.
    """
    stores = _analytics_stores(hass, call.data.get("vin"))
    entries = [
        entry
        for entry in hass.config_entries.async_loaded_entries(DOMAIN)
        if any(store in stores for store in entry.runtime_data.drive_stores.values())
    ]
    for entry in entries:
        result = await _async_charging_history_job(hass, entry, force=True)
        _LOGGER.info("Charging history import: %s", result)


async def _async_handle_infer_charging_sessions(
    hass: HomeAssistant, call: ServiceCall
) -> None:
    """Handle the service call to infer charging sessions from battery history."""
    targets = _analytics_stores(hass, call.data.get("vin"))
    for store in targets:
        # On demand = a whole-history re-scan (the nightly run only
        # re-checks the last few days).
        result = await store.async_infer_charging_sessions(full=True)
        _LOGGER.info(
            "Inferred charging sessions for %s: %s", redact_vin(store.vin), result
        )


async def _async_handle_rebuild_places(hass: HomeAssistant, call: ServiceCall) -> None:
    """Handle the service call to rebuild favorite places from stored drives."""
    vin = call.data.get("vin")
    targets = _analytics_stores(hass, vin)
    # Places are shared by every vehicle: rebuild once, refresh them all.
    result = await targets[0].async_rebuild_places()
    _LOGGER.info("Rebuilt favorite places: %s", result)
    for store in targets:
        hass.bus.async_fire(RIVIAN_ANALYTICS_UPDATED_EVENT, {"vin": store.vin})


async def _async_handle_rebuild_routes(hass: HomeAssistant, call: ServiceCall) -> None:
    """Handle the service call to rebuild favorite drives (repeated routes)."""
    vin = call.data.get("vin")
    targets = _analytics_stores(hass, vin)
    # Routes are shared by every vehicle: rebuild once, refresh them all.
    result = await targets[0].async_rebuild_routes()
    _LOGGER.info("Rebuilt favorite drives: %s", result)
    for store in targets:
        hass.bus.async_fire(RIVIAN_ANALYTICS_UPDATED_EVENT, {"vin": store.vin})


async def _async_handle_rebuild_heat_map(
    hass: HomeAssistant, call: ServiceCall
) -> None:
    """Handle the service call to recount the road heat map from stored routes."""
    vin = call.data.get("vin")
    targets = _analytics_stores(hass, vin)
    for store in targets:
        result = await store.async_rebuild_heat()
        _LOGGER.info(
            "Rebuilt road heat map for VIN %s: %s", redact_vin(store.vin), result
        )
        # Open Drives cards redraw their heat map on this event.
        hass.bus.async_fire(RIVIAN_ANALYTICS_UPDATED_EVENT, {"vin": store.vin})


async def _async_handle_recompute_drive_stats(
    hass: HomeAssistant, call: ServiceCall
) -> None:
    """Handle the service call to recompute per-drive summary stats from stored tracks.

    Only the track-derived columns (moving/stopped time, stop count,
    climb/descent, robust max speed, highway share) are touched;
    live-only vehicle context (range, drive modes, trailer, driver) is
    never recomputed here. Thinned tracks (older routes simplified to
    ~10 m) give slightly less accurate stop/climb numbers than a
    full-detail route.
    """
    vin = call.data.get("vin")
    targets = _analytics_stores(hass, vin)
    for store in targets:
        result = await store.async_recompute_stats()
        _LOGGER.info(
            "Recomputed drive summary stats for VIN %s: %s",
            redact_vin(store.vin),
            result,
        )
        hass.bus.async_fire(RIVIAN_ANALYTICS_UPDATED_EVENT, {"vin": store.vin})


async def _async_handle_fit_energy_model(
    hass: HomeAssistant, call: ServiceCall
) -> None:
    """Handle the service call to refit the anchored energy model from recent drives.

    Recent routed drives supply the shape (aero/rolling/grade/kinetic
    physics); each drive's measured SoC-drop energy re-anchors it. If a
    VIN has too few qualifying drives in the fitting window, its existing
    fit (if any) is left untouched.
    """
    vin = call.data.get("vin")
    targets = _analytics_stores(hass, vin)
    for store in targets:
        result = await store.async_fit_energy_model()
        _LOGGER.info(
            "Fitted energy model for VIN %s: %s", redact_vin(store.vin), result
        )
        hass.bus.async_fire(RIVIAN_ANALYTICS_UPDATED_EVENT, {"vin": store.vin})


async def _async_handle_snap_route_gaps(hass: HomeAssistant, call: ServiceCall) -> None:
    """Handle the service call to snap recorded GPS gaps onto OSM roads."""
    vin = call.data.get("vin")
    targets = _analytics_stores(hass, vin)
    for store in targets:
        result = await store.async_snap_gaps()
        _LOGGER.info("Snapped route gaps for VIN %s: %s", redact_vin(store.vin), result)
        if result.get("heat_stale_drives"):
            await store.async_rebuild_heat()
        if result.get("added") or result.get("heat_stale_drives"):
            hass.bus.async_fire(RIVIAN_ANALYTICS_UPDATED_EVENT, {"vin": store.vin})


async def _async_handle_set_vehicle_picture(
    hass: HomeAssistant, call: ServiceCall
) -> None:
    """Download a picture from a URL once and keep it as the vehicle's picture."""
    stores = _analytics_stores(hass, call.data.get("vin"))
    # Two accounts can share a vehicle: its stores share one database row
    if len({store.vin for store in stores}) > 1:
        raise ServiceValidationError(
            "Several Rivian vehicles are set up; say which one with `vin`"
        )
    store = stores[0]
    try:
        picture = await async_picture_from_url(hass, call.data["url"])
    except ValueError as err:
        raise HomeAssistantError(str(err)) from err
    # Saved and shown under one lock, so overlapping calls show the picture
    # that was saved last
    locks = hass.data.setdefault(DOMAIN, {}).setdefault(_PICTURE_LOCKS_KEY, {})
    async with locks.setdefault(store.vin, asyncio.Lock()):
        if not await store.async_save_vehicle_picture(picture):
            raise HomeAssistantError(
                "The drive analytics database is read-only (it was written by a "
                "newer version of the integration), so the picture can't be saved"
            )
        # Looked up after the save: an entry can unload during the download
        entries = [
            entry
            for entry in hass.config_entries.async_loaded_entries(DOMAIN)
            if any(s.vin == store.vin for s in entry.runtime_data.drive_stores.values())
        ]
        async_apply_vehicle_picture(hass, entries, store.vin, picture)


async def _async_handle_create_dashboard(
    hass: HomeAssistant, call: ServiceCall
) -> None:
    """Create or update the Rivian dashboard."""
    _analytics_stores(hass)
    await async_create_efficiency_dashboard(
        hass=hass,
        title=call.data.get("title", DEFAULT_TITLE),
        icon=call.data.get("icon", DEFAULT_ICON),
        url_path=call.data.get("url_path", DEFAULT_URL_PATH),
    )
    # The dashboard was just (re)generated on the latest schema: clear the
    # staleness repair immediately instead of leaving it until next restart.
    try:
        await _async_check_dashboard_staleness(hass)
    except Exception as err:  # noqa: BLE001 - must never fail the service call
        _LOGGER.debug("Dashboard staleness check raised unexpectedly: %s", err)


def _analytics_trackers(hass: HomeAssistant) -> dict[str, DriveTracker]:
    """Return the drive trackers of every loaded entry, keyed by VIN."""
    return {
        tracker.vin: tracker
        for entry in hass.config_entries.async_loaded_entries(DOMAIN)
        for tracker in entry.runtime_data.drive_trackers.values()
    }


async def _async_handle_backfill(hass: HomeAssistant, call: ServiceCall) -> None:
    """Rebuild drive history from the recorder for one configured vehicle or all."""
    vin = call.data.get("vin")
    days = call.data.get("days")
    dry_run = call.data.get("dry_run", True)
    tracks = call.data.get("tracks", True)

    trackers = _analytics_trackers(hass)
    if vin:
        if vin not in trackers:
            raise ServiceValidationError(
                f"No Rivian vehicle with drive analytics turned on has VIN {vin}"
            )
        targets = [trackers[vin]]
    else:
        targets = list(trackers.values())
        if not targets:
            raise ServiceValidationError(
                "Drive analytics isn't turned on for any Rivian vehicle"
            )

    for tracker in targets:
        _LOGGER.info(
            "Starting historical drive backfill for VIN %s (dry_run=%s)",
            redact_vin(tracker.vin),
            dry_run,
        )
        await async_backfill_from_recorder(
            hass=hass,
            vin=tracker.vin,
            days=days,
            dry_run=dry_run,
            store=tracker.store,
            tracks=tracks,
        )
        if not dry_run:
            hass.bus.async_fire(RIVIAN_ANALYTICS_UPDATED_EVENT, {"vin": tracker.vin})
            await tracker.async_reload_history()


async def async_setup_entry(hass: HomeAssistant, entry: RivianConfigEntry) -> bool:
    """Load the saved entries."""
    _LOGGER.info(
        "Rivian integration is starting under version %s. Please report issues at %s",
        VERSION,
        ISSUE_URL,
    )

    hass.data.setdefault(DOMAIN, {})

    client = get_rivian_api_from_entry(hass, entry)
    try:
        await client.create_csrf_token()
    except Exception as err:
        _LOGGER.error("Could not update Rivian Data: %s", err, exc_info=1)
        await client.close()
        raise ConfigEntryNotReady("Error communicating with API") from err

    coordinator = UserCoordinator(
        hass=hass, config_entry=entry, client=client, include_phones=True
    )
    await coordinator.async_config_entry_first_refresh()

    vehicle_control = entry.options.get(CONF_VEHICLE_CONTROL)

    vehicles = coordinator.get_vehicles()
    if vehicle_control and (
        enrolled := coordinator.get_enrolled_phone_data(entry.options.get("public_key"))
    ):
        for vehicle_id in vehicles:
            if vehicle_id in enrolled[1]:
                vehicles[vehicle_id]["phone_identity_id"] = enrolled[1][vehicle_id]

    saved_state = SavedVehicleState(hass, entry.entry_id)
    await saved_state.async_load()
    # vehicles no longer on the account
    saved_state.async_keep_only(vehicles)
    # Saved now, rather than after the delay, when unloading or if setup fails
    # from here, so a pending save can't recreate the file once it's removed
    entry.async_on_unload(saved_state.async_save)

    vehicle_coordinators: dict[str, VehicleCoordinator] = {}
    for vehicle_id in vehicles:
        coor = VehicleCoordinator(
            hass=hass,
            config_entry=entry,
            client=client,
            vehicle_id=vehicle_id,
            model=vehicles[vehicle_id]["model"],
            supported_features=vehicles[vehicle_id].get("supported_features"),
            saved_state=saved_state,
        )
        # Without data when subscribing failed, until a retry succeeds
        await coor.async_config_entry_first_refresh()
        await coor.charging_coordinator.async_config_entry_first_refresh()
        await coor.drivers_coordinator.async_config_entry_first_refresh()
        vehicle_coordinators[vehicle_id] = coor
        # the Wi-Fi MAC comes with Parallax, often after the entities are set up
        entry.async_on_unload(
            coor.async_add_listener(
                partial(_async_link_mac, hass, entry, coor, vehicles[vehicle_id]["vin"])
            )
        )

    wallbox_coordinator = WallboxCoordinator(
        hass=hass, config_entry=entry, client=client
    )
    await async_load_wallboxes(wallbox_coordinator)

    # ask to pair with each vehicle that has Home Assistant's key but isn't paired
    for vehicle_id, vehicle in vehicles.items():
        drivers = vehicle_coordinators[vehicle_id].drivers_coordinator
        identity_id = vehicle.get("phone_identity_id")
        device = drivers.get_device_details(identity_id)
        # an enrolled key Rivian doesn't list yet isn't paired either
        unpaired = bool(identity_id) and not (device and device["isPaired"])
        # no vehicle controls until the key is paired
        vehicle[KEY_UNPAIRED] = unpaired
        remaining = bond_poll_remaining(hass, vehicle_id) if unpaired else 0
        async_update_pair_issue(
            hass, entry, vehicle_id, vehicle["name"], unpaired, bool(remaining)
        )
        if not unpaired:
            async_forget_bond(hass, vehicle_id)
        elif remaining:
            # Just bonded: Rivian can take minutes to show it, so check often
            drivers.async_set_poll_interval(UNCONFIRMED_POLL_INTERVAL)
            entry.async_on_unload(
                async_call_later(
                    hass,
                    remaining,
                    partial(
                        _async_stop_unconfirmed_polling,
                        hass,
                        entry,
                        drivers,
                        vehicle["name"],
                    ),
                )
            )
        if unpaired:
            # Rivian can confirm a pairing after the flow has ended, so reload
            # once it does, for the vehicle controls
            entry.async_on_unload(
                drivers.async_add_listener(
                    partial(
                        _async_reload_when_paired, hass, entry, drivers, identity_id
                    )
                )
            )

    # One Open-Meteo client per entry, shared by the Outside temperature
    # sensor and drive analytics so a spot is looked up once for both
    weather_client = OpenMeteoWeatherClient(
        hass=hass,
        enabled=entry.options.get(CONF_WEATHER_LOOKUPS, DEFAULT_WEATHER_LOOKUPS),
    )
    drive_stores: dict[str, DriveStore] = {}
    drive_trackers: dict[str, DriveTracker] = {}
    issue_id = f"{ISSUE_ANALYTICS_UNAVAILABLE}_{entry.entry_id}"
    if entry.options.get(CONF_DRIVE_ANALYTICS, DEFAULT_DRIVE_ANALYTICS):
        try:
            drive_stores, drive_trackers = await _async_setup_analytics(
                hass, entry, vehicles, vehicle_coordinators, weather_client
            )
        except Exception as err:
            _LOGGER.exception("Drive analytics could not start; continuing without it")
            async_create_issue(
                hass,
                DOMAIN,
                issue_id,
                is_fixable=False,
                is_persistent=False,
                severity=IssueSeverity.ERROR,
                translation_key=ISSUE_ANALYTICS_UNAVAILABLE,
                translation_placeholders={"error": str(err) or type(err).__name__},
            )
            if ATTR_ANALYTICS_DB not in hass.data[DOMAIN]:
                # The database didn't open, which often clears on its own (a
                # lock someone else held, a disk that filled up for a moment)
                _async_schedule_analytics_retry(hass, entry)
        else:
            async_delete_issue(hass, DOMAIN, issue_id)
            _analytics_retry_attempts(hass).pop(entry.entry_id, None)
    else:
        async_delete_issue(hass, DOMAIN, issue_id)
        _analytics_retry_attempts(hass).pop(entry.entry_id, None)

    first_store = next(iter(drive_stores.values()), None)
    if first_store is not None:
        # Places come from zones only while drive analytics runs.
        _async_register_zone_listener(hass)
        # One sync for the whole (real) dataset: places belong to no vehicle.
        try:
            await first_store.async_sync_zones(read_zone_states(hass))
        except Exception as err:  # noqa: BLE001 - a sync failure must not block setup
            _LOGGER.warning("Initial zone sync failed: %s", err)

    entry.runtime_data = RivianData(
        api=client,
        vehicles=vehicles,
        user_coordinator=coordinator,
        vehicle_coordinators=vehicle_coordinators,
        wallbox_coordinator=wallbox_coordinator,
        saved_state=saved_state,
        weather_client=weather_client,
        drive_trackers=drive_trackers,
        drive_stores=drive_stores,
    )

    # Loading the wallboxes above was the last step that can fail setup (a
    # failed login), so a retry never leaves a started tracker behind (its
    # stop listener would outlive the failed setup).
    try:
        if drive_trackers:
            async_register_websocket_api(hass)
            await async_load_analytics_cards(hass)
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    except BaseException:
        # Trackers aren't unloaded by HA on a failed setup. The shared database
        # stays open for the retry, which reuses it (it closes at final write).
        for tracker in drive_trackers.values():
            try:
                await tracker.async_unload()
            except Exception:
                _LOGGER.exception(
                    "Error stopping drive tracker %s", redact_vin(tracker.vin)
                )
        raise
    # Its entities exist now, so the dashboard may list them while the entry
    # is still setting up
    hass.data.setdefault(DOMAIN, {}).setdefault(PLATFORMS_READY_KEY, set()).add(
        entry.entry_id
    )
    if drive_trackers:
        _schedule_dashboard_autocreate(hass)

    # remove the controls of vehicles without Home Assistant's paired key
    for vehicle_id, vehicle in vehicles.items():
        if not has_vehicle_control(vehicle):
            async_remove_unprovided_entities(
                hass, entry, vehicle_id, vehicle["vin"], CONTROL_KEYS
            )

    entry.async_on_unload(entry.add_update_listener(update_listener))

    if drive_stores:

        @callback
        def _run_retention_prune(now: Any = None) -> None:
            # Tracked, so unloading the last entry waits for a running prune
            async_track_analytics_task(
                hass,
                _async_prune_analytics_retention(hass, entry, now),
                f"rivian retention prune {entry.entry_id}",
            )

        entry.async_on_unload(
            async_call_later(
                hass, RETENTION_PRUNE_INITIAL_DELAY_SECONDS, _run_retention_prune
            )
        )
        entry.async_on_unload(
            async_track_time_interval(
                hass, _run_retention_prune, RETENTION_PRUNE_INTERVAL
            )
        )

    if drive_trackers:
        try:
            await _async_check_dashboard_staleness(hass)
        except Exception as err:  # noqa: BLE001 - must never fail setup
            _LOGGER.debug("Dashboard staleness check raised unexpectedly: %s", err)

    return True


@callback
def _async_link_mac(
    hass: HomeAssistant,
    entry: RivianConfigEntry,
    coordinator: VehicleCoordinator,
    vin: str,
) -> None:
    """Link the vehicle's device by its Wi-Fi MAC once it's known.

    The entities add it when it's known at setup; this adds one that came later.
    """
    if not (mac := coordinator.get("wifiMacAddress")):
        return
    connection = (CONNECTION_NETWORK_MAC, format_mac(mac))
    registry = dr.async_get(hass)
    if (
        device := registry.async_get_device_by_identifier((DOMAIN, vin), entry.entry_id)
    ) and connection not in device.connections:
        registry.async_update_device(device.id, merge_connections={connection})


@callback
def _async_reload_when_paired(
    hass: HomeAssistant,
    entry: RivianConfigEntry,
    drivers: DriverKeyCoordinator,
    identity_id: str,
) -> None:
    """Reload the entry once Rivian shows its unpaired key as paired."""
    if (device := drivers.get_device_details(identity_id)) and device["isPaired"]:
        _LOGGER.debug("Rivian now shows the key as paired, reloading")
        hass.config_entries.async_schedule_reload(entry.entry_id)


@callback
def _async_stop_unconfirmed_polling(
    hass: HomeAssistant,
    entry: RivianConfigEntry,
    drivers: DriverKeyCoordinator,
    vehicle_name: str,
    _now: Any,
) -> None:
    """Go back to the usual polling once Rivian still hasn't shown the bond.

    The repair issue goes back to asking to pair, as the bond may not have taken.
    """
    if remaining := bond_poll_remaining(hass, drivers.vehicle_id):
        # Paired again since, so keep checking often until that bond's time is up
        entry.async_on_unload(
            async_call_later(
                hass,
                remaining,
                partial(
                    _async_stop_unconfirmed_polling, hass, entry, drivers, vehicle_name
                ),
            )
        )
        return
    _LOGGER.debug("Rivian still doesn't show the key as paired, checking less often")
    async_forget_bond(hass, drivers.vehicle_id)
    drivers.async_set_poll_interval(None)
    async_update_pair_issue(hass, entry, drivers.vehicle_id, vehicle_name, True)


async def async_load_wallboxes(coordinator: WallboxCoordinator) -> None:
    """Load the account's wallboxes without letting a failure block setup.

    Many accounts have no wallbox. If the wallboxes fail to load, set up the
    vehicles anyway and carry on with no wallboxes until the entry is next
    loaded. A failed login still asks the user to log in again.
    """
    try:
        await coordinator.async_config_entry_first_refresh()
    except ConfigEntryNotReady as err:
        _LOGGER.warning(
            "Could not load Rivian wallboxes, continuing without them: %s",
            err.__cause__ or err,
        )
        coordinator.data = []


def _analytics_retry_attempts(hass: HomeAssistant) -> dict[str, int]:
    """Return the per-entry count of failed attempts to open the database."""
    return hass.data.setdefault(DOMAIN, {}).setdefault(
        _ANALYTICS_RETRY_ATTEMPTS_KEY, {}
    )


@callback
def _async_schedule_analytics_retry(
    hass: HomeAssistant, entry: RivianConfigEntry
) -> None:
    """Keep trying to open the analytics database, then reload the entry.

    The rest of the integration keeps running meanwhile. Opening the database is
    all a retry does; once it opens, reloading the entry starts analytics
    through the usual setup (and creates the drive sensors and picture). The
    timer stops when the entry unloads.
    """
    attempts = _analytics_retry_attempts(hass)
    cancel: Callable[[], None] | None = None
    stopped = False

    @callback
    def _arm() -> None:
        nonlocal cancel
        attempt = attempts.get(entry.entry_id, 0)
        delay = ANALYTICS_RETRY_DELAYS_S[
            min(attempt, len(ANALYTICS_RETRY_DELAYS_S) - 1)
        ]
        cancel = async_call_later(hass, delay, _async_retry)

    async def _async_retry(_now: Any = None) -> None:
        nonlocal cancel
        cancel = None
        attempts[entry.entry_id] = attempts.get(entry.entry_id, 0) + 1
        try:
            await _async_get_or_create_analytics_db(hass)
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Analytics database still unavailable: %s", err)
            if not stopped:
                _arm()
            return
        if stopped:  # the entry unloaded meanwhile
            return
        _LOGGER.info(
            "The analytics database opened; reloading to start drive analytics"
        )
        hass.config_entries.async_schedule_reload(entry.entry_id)

    @callback
    def _stop() -> None:
        nonlocal cancel, stopped
        stopped = True
        if cancel is not None:
            cancel()
            cancel = None

    entry.async_on_unload(_stop)
    _arm()


async def _async_setup_analytics(
    hass: HomeAssistant,
    entry: RivianConfigEntry,
    vehicles: dict[str, dict[str, Any]],
    vehicle_coordinators: dict[str, VehicleCoordinator],
    weather_client: OpenMeteoWeatherClient,
) -> tuple[dict[str, DriveStore], dict[str, DriveTracker]]:
    """Open the analytics database and start a drive tracker per vehicle.

    Raises on failure, after stopping any tracker it already started, so the
    caller can carry on without analytics.
    """
    analytics_db = await _async_get_or_create_analytics_db(hass)
    _async_check_analytics_db_issues(hass, analytics_db)
    await async_setup_demo_registry(hass, analytics_db)
    # So removing the entry can delete its vehicles' data
    vins = sorted(
        str(info.get("vin", vehicle_id)) for vehicle_id, info in vehicles.items()
    )
    await hass.async_add_executor_job(
        analytics_db.set_meta, _entry_vins_meta_key(entry.entry_id), json.dumps(vins)
    )

    drive_stores: dict[str, DriveStore] = {}
    drive_trackers: dict[str, DriveTracker] = {}
    try:
        for vehicle_id, vehicle_info in vehicles.items():
            vin = str(vehicle_info.get("vin", vehicle_id))
            store = DriveStore(
                hass=hass,
                vin=vin,
                db=analytics_db,
                place_geocoding=entry.options.get(
                    CONF_PLACE_GEOCODING, DEFAULT_PLACE_GEOCODING
                ),
                weather_lookups=entry.options.get(
                    CONF_WEATHER_LOOKUPS, DEFAULT_WEATHER_LOOKUPS
                ),
                weather_client=weather_client,
            )
            tracker = DriveTracker(
                hass=hass,
                entry=entry,
                coordinator=vehicle_coordinators[vehicle_id],
                vehicle_info=vehicle_info,
                store=store,
            )
            # Listen before setup: setup may finalize a drive recovered from a
            # mid-drive checkpoint, and that drive needs statistics too.
            entry.async_on_unload(
                tracker.async_add_listener(
                    _make_drive_complete_listener(hass, vin, store)
                )
            )
            await tracker.async_setup()
            drive_stores[vehicle_id] = store
            drive_trackers[vehicle_id] = tracker
    except Exception:
        for tracker in drive_trackers.values():
            await tracker.async_unload()
        raise
    return drive_stores, drive_trackers


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Migrate an old config entry."""
    if entry.version > 1:
        # Downgraded from a future version
        return False

    if entry.minor_version < 2:
        # Sensor states changed from formatted text to lowercase API values,
        # which automations and templates comparing them need updating for
        async_create_issue(
            hass,
            DOMAIN,
            ISSUE_STATE_VALUES_CHANGED,
            is_fixable=True,
            is_persistent=True,
            severity=IssueSeverity.WARNING,
            translation_key=ISSUE_STATE_VALUES_CHANGED,
        )
        hass.config_entries.async_update_entry(entry, minor_version=2)

    return True


async def async_unload_entry(hass: HomeAssistant, entry: RivianConfigEntry) -> bool:
    """Unload a config entry."""
    if not await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        return False
    hass.data.get(DOMAIN, {}).get(PLATFORMS_READY_KEY, set()).discard(entry.entry_id)

    data = entry.runtime_data
    # The drive trackers read the vehicle coordinators, so they stop first
    for tracker in data.drive_trackers.values():
        try:
            await tracker.async_unload()
        except Exception:
            # the others still stop, and the client still closes
            _LOGGER.exception(
                "Error stopping drive tracker %s", redact_vin(tracker.vin)
            )

    # Stop the vehicles' background work, such as a precondition cleanup, before
    # closing the client it uses. Home Assistant shuts them down again after this
    # returns, which does nothing more
    for coordinator in data.vehicle_coordinators.values():
        try:
            await coordinator.async_shutdown()
        except Exception:
            # the others still stop, and the client still closes
            _LOGGER.exception("Error stopping vehicle %s", coordinator.vehicle_id)
    await data.api.close()

    # Home Assistant doesn't count the unloading entry as loaded, but leave it
    # out explicitly
    others = [
        other
        for other in hass.config_entries.async_loaded_entries(DOMAIN)
        if other.entry_id != entry.entry_id
    ]
    # The cards are loaded while any entry runs drive analytics, including one
    # still setting up
    if not any(
        other.runtime_data.drive_stores
        for other in async_active_entries(hass)
        if other.entry_id != entry.entry_id
    ):
        _async_stop_analytics_frontend(hass)
    if not others:
        # No other loaded entry: this is the last one out, so tear down the
        # shared, instance-wide state (the websocket API flag and the
        # AnalyticsDatabase connection itself).
        for demo_service in (SERVICE_CREATE_DEMO_DATA, SERVICE_DELETE_DEMO_DATA):
            if hass.services.has_service(DOMAIN, demo_service):
                hass.services.async_remove(DOMAIN, demo_service)
        async_teardown_demo_registry(hass)

        domain_data = hass.data.get(DOMAIN, {})
        db: AnalyticsDatabase | None = domain_data.pop(ATTR_ANALYTICS_DB, None)
        domain_data.pop(_ANALYTICS_DB_LOCK_KEY, None)
        domain_data.pop("_ws_api_registered", None)
        _remove_final_write_listener(hass)
        remove_zone_listener = domain_data.pop(_ZONE_LISTENER_REMOVE_KEY, None)
        if remove_zone_listener is not None:
            remove_zone_listener()
        domain_data.pop(_ZONE_LISTENER_REGISTERED_KEY, None)
        if db is not None:
            await _async_close_analytics_db(hass, db)
        domain_data.pop(ANALYTICS_TASKS_KEY, None)
        domain_data.pop(ANALYTICS_BACKGROUND_TASKS_KEY, None)
        domain_data.pop(STATISTICS_REWRITE_LOCKS_KEY, None)
        # Kept while a retry is pending, so the reload it causes keeps counting
        if not domain_data.get(_ANALYTICS_RETRY_ATTEMPTS_KEY):
            domain_data.pop(_ANALYTICS_RETRY_ATTEMPTS_KEY, None)
        if not domain_data:
            hass.data.pop(DOMAIN, None)

    return True


def _entry_vins_meta_key(entry_id: str) -> str:
    """Return the meta key listing the VINs an entry recorded analytics for."""
    return f"entry_vins:{entry_id}"


def _delete_database_files(path: str) -> None:
    """Delete the analytics database and its WAL/SHM files. Executor-bound."""
    for suffix in ("", "-wal", "-shm"):
        with contextlib.suppress(FileNotFoundError):
            os.remove(f"{path}{suffix}")


async def _async_remove_analytics(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Delete a removed entry's analytics: the whole database with the last entry."""
    path = hass.config.path(DEFAULT_DB_RELATIVE_PATH)
    domain_data = hass.data.get(DOMAIN, {})
    domain_data.get(_ANALYTICS_RETRY_ATTEMPTS_KEY, {}).pop(entry.entry_id, None)
    others = [
        other
        for other in hass.config_entries.async_entries(DOMAIN)
        if other.entry_id != entry.entry_id
    ]
    if not others:
        db: AnalyticsDatabase | None = domain_data.pop(ATTR_ANALYTICS_DB, None)
        _remove_final_write_listener(hass)
        if db is not None:
            await _async_close_analytics_db(hass, db)
        await hass.async_add_executor_job(_delete_database_files, path)
        return
    if not await hass.async_add_executor_job(os.path.exists, path):
        return
    db = domain_data.get(ATTR_ANALYTICS_DB)
    opened_here = db is None
    if db is None:
        db = AnalyticsDatabase(hass)
        await hass.async_add_executor_job(db.setup)
    try:
        key = _entry_vins_meta_key(entry.entry_id)
        raw = await hass.async_add_executor_job(db.get_meta, key)
        vins = set(json.loads(raw) if raw else [])
        # A vehicle another entry also records keeps its data
        for other in others:
            other_raw = await hass.async_add_executor_job(
                db.get_meta, _entry_vins_meta_key(other.entry_id)
            )
            vins -= set(json.loads(other_raw) if other_raw else [])
        for vin in sorted(vins):
            await hass.async_add_executor_job(db.delete_vin, vin)
        await hass.async_add_executor_job(db.delete_meta, key)
    finally:
        if opened_here:
            await hass.async_add_executor_job(db.close)


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Handle removal of an entry.

    Cleans up at Rivian first, then deletes the saved vehicle state, so the
    local file never stands in the way of the vehicle-side cleanup.
    """
    try:
        await _async_remove_from_rivian(hass, entry)
    finally:
        try:
            await async_remove_saved_state(hass, entry.entry_id)
        except OSError as err:
            _LOGGER.warning(
                "Unable to delete entry %s's saved vehicle state: %s",
                entry.entry_id,
                err,
            )


async def _async_remove_from_rivian(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Undo what the entry set up at Rivian.

    Deletes HA's temporary precondition schedules, which nothing would delete once
    the integration is gone, so they'd precondition again every week, then
    disenrolls the phone. Also deletes the entry's drive analytics.
    """
    try:
        await _async_remove_analytics(hass, entry)
    except Exception:
        _LOGGER.exception("Could not delete the removed entry's drive analytics")

    client = get_rivian_api_from_entry(hass, entry)
    coordinator = UserCoordinator(
        hass=hass, config_entry=entry, client=client, include_phones=True
    )
    try:
        # The entry is no longer in setup, so first_refresh isn't allowed here
        await coordinator.async_refresh()
        if not coordinator.last_update_success:
            _LOGGER.warning(
                "Unable to fetch user data to clean up; delete any departure "
                "schedules named %s in the Rivian app%s",
                PRECONDITION_SCHEDULE_NAME,
                # its phone key isn't removed either
                ", and remove Home Assistant's phone key in the vehicle or the "
                "Rivian app"
                if entry.options.get("public_key")
                else "",
            )
            return

        async def remove_preconditions(vehicle_id: str) -> None:
            try:
                await _async_remove_preconditions(client, vehicle_id)
            except Exception:
                _LOGGER.exception(
                    "Unable to delete vehicle %s's precondition schedules; delete any "
                    "named %s in the Rivian app",
                    vehicle_id,
                    PRECONDITION_SCHEDULE_NAME,
                )

        try:
            # schedule changes need it; disenrolling the phone doesn't
            await client.create_csrf_token()
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning(
                "Unable to delete precondition schedules; delete any named %s in the "
                "Rivian app: %s",
                PRECONDITION_SCHEDULE_NAME,
                type(err).__name__,
            )
        else:
            # at once, as each waits for its vehicle's schedule list
            await asyncio.gather(
                *(
                    remove_preconditions(vehicle_id)
                    for vehicle_id, vehicle in coordinator.get_vehicles().items()
                    if has_departure_schedules(
                        vehicle["model"], vehicle.get("supported_features")
                    )
                )
            )
        for vehicle_id in coordinator.get_vehicles():
            async_update_pair_issue(hass, entry, vehicle_id, "", False)
        if (public_key := entry.options.get("public_key")) and (
            enrolled_data := coordinator.get_enrolled_phone_data(public_key)
        ):
            names = {
                vehicle_id: vehicle.get("name")
                for vehicle_id, vehicle in coordinator.get_vehicles().items()
            }
            # each on its own, so one failing doesn't leave the others' keys
            for vehicle_id, identity_id in enrolled_data[1].items():
                try:
                    removed = await client.disenroll_phone(identity_id=identity_id)
                except Exception as err:  # noqa: BLE001
                    _LOGGER.debug("Disenrolling failed: %s", err)
                    removed = False
                if not removed:
                    _LOGGER.warning(
                        "Unable to remove Home Assistant's phone key from %s; "
                        "remove it in the vehicle or the Rivian app",
                        names.get(vehicle_id) or vehicle_id,
                    )
    except Exception as err:  # noqa: BLE001
        _LOGGER.warning("Unable to clean up after removal: %s", err)
    finally:
        await client.close()


async def _async_remove_preconditions(client: Rivian, vehicle_id: str) -> None:
    """Delete a vehicle's temporary precondition schedules."""
    if (schedules := await _async_departure_schedules(client, vehicle_id)) is None:
        _LOGGER.warning(
            "Unable to get vehicle %s's departure schedules; delete any named %s "
            "in the Rivian app",
            vehicle_id,
            PRECONDITION_SCHEDULE_NAME,
        )
        return
    for schedule in schedules:
        if not is_precondition_schedule(schedule):
            continue
        try:
            response = await client.delete_departure_schedule(
                vehicle_id, schedule["id"]
            )
            if not departure_mutation_succeeded(
                await response.json(), "deleteDepartureSchedule"
            ):
                raise ValueError("not deleted")
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning(
                "Unable to delete vehicle %s's precondition schedule; delete it in "
                "the Rivian app: %s",
                vehicle_id,
                type(err).__name__,
            )


async def _async_departure_schedules(
    client: Rivian, vehicle_id: str
) -> list[dict[str, Any]] | None:
    """Return a vehicle's departure schedules, which are only sent by subscription.

    Rivian can send an empty list just before the full one, so like the
    coordinator, an empty list only counts if no other list follows within
    DEPARTURE_EMPTY_LIST_HOLD. Returns None if no list arrived within
    DEPARTURE_SCHEDULES_WAIT, or subscribing failed.
    """
    # None once subscribing fails
    received: asyncio.Future[list[dict[str, Any]] | None] = (
        asyncio.get_running_loop().create_future()
    )
    empty = asyncio.Event()

    def on_schedules(data: dict[str, Any]) -> None:
        if (schedules := departure_schedules_from_message(data)) is None:
            return
        if schedules and not received.done():
            received.set_result(schedules)
        elif not schedules:
            empty.set()

    def on_error(_data: dict[str, Any]) -> None:
        # Rivian refused the subscription, so no list is coming
        if not received.done():
            received.set_result(None)

    unsubscribe = await client.subscribe_for_departure_schedules(
        vehicle_id, on_schedules, on_error=on_error
    )
    if not unsubscribe:
        return None
    try:
        async with asyncio.timeout(DEPARTURE_SCHEDULES_WAIT):
            # a full list, or an empty one that nothing follows within the hold
            empty_wait = asyncio.ensure_future(empty.wait())
            try:
                await asyncio.wait(
                    (received, empty_wait), return_when=asyncio.FIRST_COMPLETED
                )
            finally:
                empty_wait.cancel()
        if received.done():
            return received.result()
        try:
            return await asyncio.wait_for(received, DEPARTURE_EMPTY_LIST_HOLD)
        except TimeoutError:
            return []
    except TimeoutError:
        return None
    finally:
        await unsubscribe()


async def update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Handle options update."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_remove_config_entry_device(
    hass: HomeAssistant, config_entry: RivianConfigEntry, device_entry: DeviceEntry
) -> bool:
    """Remove a config entry from a device."""
    if not hasattr(config_entry, "runtime_data"):
        # not loaded, so whether the device is still in use isn't known
        return False
    data = config_entry.runtime_data
    vehicles = data.user_coordinator.get_vehicles().keys()
    wallboxes = {x["wallboxId"] for x in data.wallbox_coordinator.data}

    ids = {
        identifier[1]
        for identifier in device_entry.identifiers
        if identifier[0] == DOMAIN
    }
    if ids & (vehicles | wallboxes):
        return False
    if data.saved_state:
        # a vehicle no longer on the account
        data.saved_state.async_forget(ids)
    return True
