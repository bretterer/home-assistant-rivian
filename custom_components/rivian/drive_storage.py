"""Rivian Trip Efficiency & Analytics Storage Manager.

DriveStore is a thin async wrapper around AnalyticsDatabase: every mutation does
an executor round-trip to SQLite and then rebuilds a small in-memory HotCache,
which is what entities read synchronously on every state update. No unbounded
in-memory list survives a full drive history any more.
"""

from __future__ import annotations

import asyncio
import dataclasses
from datetime import UTC, date, datetime, tzinfo
import functools
import logging
from typing import TYPE_CHECKING, Any, Final

from homeassistant.util import dt as dt_util

from . import geocode, road_snap
from .analytics_db import (
    ENERGY_MODEL_MIN_DRIVES,
    ENERGY_MODEL_WINDOW_DAYS,
    PLACES_GEOCODE_DEFAULT_LIMIT,
    ActiveCheckpoint,
    AnalyticsDatabase,
    HotCache,
    VehiclePicture,
)
from .const import DOMAIN, RIVIAN_ANALYTICS_UPDATED_EVENT
from .drive_models import (
    AggregatedDriveStats,
    ChargingSessionRecord,
    DriveRecord,
    VampireDrainRecord,
)
from .drive_track import DriveTrack
from .energy_model import EnergyModelParams
from .helpers import redact_vin
from .places import DATASET_REAL
from .statistics import async_clear_statistics, async_rewrite_statistics
from .weather import OpenMeteoWeatherClient

if TYPE_CHECKING:
    from collections.abc import Coroutine

    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)

# hass.data[DOMAIN] keys holding the in-flight analytics tasks: all of them,
# and the subset that are background tasks (safe to cancel and redo later)
ANALYTICS_TASKS_KEY: Final = "_analytics_tasks"
ANALYTICS_BACKGROUND_TASKS_KEY: Final = "_analytics_background_tasks"


def async_track_analytics_task(
    hass: HomeAssistant,
    coro: Coroutine[Any, Any, Any],
    name: str,
    *,
    background: bool = True,
) -> asyncio.Task[Any]:
    """Run ``coro`` as a task that unload and shutdown wait for.

    Everything that uses the shared analytics database outside a config entry's
    own lifecycle (statistics rewrites, backfills, one-time recomputes) goes
    through here, so the last entry to unload (and the final-write shutdown
    stage) can ``async_wait_for_analytics_tasks`` before it closes the
    database.

    Home Assistant cancels background tasks as it starts stopping, so only
    work that is safe to redo later runs as one (the default); unloading the
    last entry cancels them the same way
    (``async_cancel_background_analytics_tasks``). Work that must not be cut
    short (a statistics rewrite: a cancelled one leaves its drive out of the
    running totals for good) passes ``background=False``; such a task is never
    cancelled by us and keeps running through shutdown until the final-write
    stage closes the database after it.
    """
    domain_data = hass.data.setdefault(DOMAIN, {})
    tasks: set[asyncio.Task[Any]] = domain_data.setdefault(ANALYTICS_TASKS_KEY, set())
    if background:
        task = hass.async_create_background_task(coro, name=name)
        background_tasks: set[asyncio.Task[Any]] = domain_data.setdefault(
            ANALYTICS_BACKGROUND_TASKS_KEY, set()
        )
        background_tasks.add(task)
        task.add_done_callback(background_tasks.discard)
    else:
        task = hass.async_create_task(coro, name)
    tasks.add(task)
    task.add_done_callback(tasks.discard)
    return task


async def async_run_must_finish(
    hass: HomeAssistant, coro: Coroutine[Any, Any, Any], name: str
) -> Any:
    """Run ``coro`` as a tracked must-finish task and return its result.

    For work inside a background task that must not be cut short, such as a
    backfill's drive save plus its statistics rewrite. It's awaited through
    ``asyncio.shield``, so cancelling the caller (an unload, or Home Assistant
    stopping) stops the caller but lets this finish; closing the database then
    waits for it like any other ``background=False`` task.
    """
    task = async_track_analytics_task(hass, coro, name, background=False)
    return await asyncio.shield(task)


async def async_cancel_background_analytics_tasks(hass: HomeAssistant) -> int:
    """Cancel the tracked background analytics tasks and wait for them to stop.

    These are the tasks Home Assistant itself cancels when it stops (backfills,
    recomputes, seeds): each is safe to redo later, so the last entry
    unloading doesn't wait minutes for one. Must-finish tasks
    (``background=False``) are left running. Returns how many were cancelled.
    """
    background_tasks: set[asyncio.Task[Any]] = hass.data.get(DOMAIN, {}).get(
        ANALYTICS_BACKGROUND_TASKS_KEY, set()
    )
    pending = [task for task in background_tasks if not task.done()]
    for task in pending:
        task.cancel()
    if pending:
        # return_exceptions: a task's own error or cancellation isn't ours to raise
        await asyncio.gather(*pending, return_exceptions=True)
    return len(pending)


async def async_wait_for_analytics_tasks(
    hass: HomeAssistant, timeout: float | None = None
) -> bool:
    """Wait until every tracked analytics task has finished.

    Tasks that start while waiting are waited for too. Returns False if
    ``timeout`` (seconds, for the whole wait) expired first; the still-running
    tasks are left alone, never cancelled.
    """
    tasks: set[asyncio.Task[Any]] = hass.data.get(DOMAIN, {}).get(
        ANALYTICS_TASKS_KEY, set()
    )
    loop = asyncio.get_running_loop()
    deadline = None if timeout is None else loop.time() + timeout
    while pending := [task for task in tasks if not task.done()]:
        remaining = None if deadline is None else deadline - loop.time()
        if remaining is not None and remaining <= 0:
            return False
        # asyncio.wait never raises the tasks' own exceptions, and a timeout
        # leaves them running
        await asyncio.wait(pending, timeout=remaining)
    return True


SNAP_GAPS_BATCH_LIMIT: Final[int] = 20


def read_zone_states(hass: HomeAssistant) -> list[dict[str, Any]]:
    """Read HA's configured zones as plain dicts for AnalyticsDatabase.sync_zones.

    Event-loop-only (reads ``hass.states``); the caller hands the resulting
    plain-dict list into the executor. Shared by DriveStore's one-time seed
    and __init__.py's setup-time sync and debounced zone-change listener.
    """
    zones: list[dict[str, Any]] = []
    for state in hass.states.async_all("zone"):
        lat = state.attributes.get("latitude")
        lon = state.attributes.get("longitude")
        if lat is None or lon is None:
            continue
        try:
            zones.append(
                {
                    "entity_id": state.entity_id,
                    "name": state.attributes.get("friendly_name") or state.name,
                    "latitude": float(lat),
                    "longitude": float(lon),
                    "radius": state.attributes.get("radius"),
                }
            )
        except (TypeError, ValueError):
            continue
    return zones


def _empty_cache() -> HotCache:
    """Return a placeholder cache used before the first async_load/refresh completes."""
    return HotCache(
        stats_30d=AggregatedDriveStats(),
        stats_90d=AggregatedDriveStats(),
        stats_365d=AggregatedDriveStats(),
        stats_all_time=AggregatedDriveStats(),
        last_drive=None,
        recent_drives=[],
        recent_vampire_events=[],
        dcfc_sessions=[],
        drive_count=0,
        revision=0,
        generated_at=0.0,
    )


class DriveStore:
    """SQLite-backed drive analytics store for a single vehicle, with a hot cache."""

    def __init__(
        self,
        hass: HomeAssistant,
        vin: str,
        db: AnalyticsDatabase,
        place_geocoding: bool = True,
        weather_lookups: bool = True,
        weather_client: OpenMeteoWeatherClient | None = None,
    ) -> None:
        """Initialize DriveStore for a specific vehicle VIN against a shared AnalyticsDatabase."""
        self.hass = hass
        self.vin = vin
        self._db = db
        # Places and routes belong to no vehicle; the only partition is this
        # dataset.
        self.dataset = DATASET_REAL
        self._place_geocoding = place_geocoding
        # The weather_lookups option: off sends nothing to Open-Meteo
        self.weather_lookups = weather_lookups
        # The entry's shared client; a store without one makes its own
        self._weather_client = weather_client
        self._loaded = False
        self._revision = 0
        self._cache: HotCache = _empty_cache()
        self._heat_seeded = False
        self._stats_recompute_seeded = False
        self._energy_model_seeded = False
        self._gap_snap_seeded = False
        self._places_seeded = False
        self._routes_seeded = False

    # -- sync, cache-only accessors (never touch SQLite) ---------------------

    @property
    def last_drive(self) -> DriveRecord | None:
        """Return the most recent completed drive (by sort_ts, then created_ts)."""
        return self._cache.last_drive

    @property
    def drive_count(self) -> int:
        """Return the all-time count of non-micro drives."""
        return self._cache.drive_count

    @property
    def recent_drives(self) -> list[DriveRecord]:
        """Return cached non-micro drives from the last 90 days, ascending by time."""
        return self._cache.recent_drives

    @property
    def recent_vampire_events(self) -> list[VampireDrainRecord]:
        """Return cached vampire drain events from the last 90 days, ascending by time."""
        return self._cache.recent_vampire_events

    @property
    def speed_bin_totals(self) -> dict[str, dict[str, float]]:
        """Return cached miles and seconds per speed bin across all retained drives."""
        return self._cache.speed_bin_totals

    @property
    def is_loaded(self) -> bool:
        """Return whether storage has completed its initial load."""
        return self._loaded

    @property
    def revision(self) -> int:
        """Return the monotonically increasing cache revision (bumps on every mutation)."""
        return self._revision

    def get_dcfc_sessions(self, limit: int = 50) -> list[ChargingSessionRecord]:
        """Return cached DC Fast Charging sessions, newest-capped, up to limit."""
        return list(self._cache.dcfc_sessions[-limit:])

    def get_stats_30d(self) -> AggregatedDriveStats:
        """Return cached rolling 30-day weighted efficiency stats."""
        return self._cache.stats_30d

    def get_stats_90d(self) -> AggregatedDriveStats:
        """Return cached rolling 90-day weighted efficiency stats."""
        return self._cache.stats_90d

    def get_stats_365d(self) -> AggregatedDriveStats:
        """Return cached rolling 365-day weighted efficiency stats."""
        return self._cache.stats_365d

    def get_stats_all_time(self) -> AggregatedDriveStats:
        """Return cached all-time weighted efficiency stats."""
        return self._cache.stats_all_time

    # -- async lifecycle -------------------------------------------------------

    async def async_load(self) -> None:
        """Load this VIN's analytics into the cache."""
        self._loaded = True
        await self.async_refresh_cache()
        self._async_seed_heat_once()
        self._async_maybe_recompute_stats_once()
        self._async_maybe_fit_energy_model_once()
        self._async_seed_snap_gaps_once()
        self._async_seed_places_once()

    def _async_maybe_recompute_stats_once(self) -> None:
        """Schedule a one-time background stats recompute if any drive needs it.

        Guarded so it only ever runs once per store instance. Drives need it
        after DRIVE_STATS_VERSION changes a stat definition; the cheap check
        means a normal restart with nothing to do is a no-op.
        """
        if self._stats_recompute_seeded:
            return
        self._stats_recompute_seeded = True
        self.async_track_task(
            self._async_recompute_stats_if_needed(),
            f"rivian stats recompute {self.vin}",
        )

    def async_track_task(
        self, coro: Coroutine[Any, Any, Any], name: str
    ) -> asyncio.Task[Any]:
        """Run a background job that uses the database, waited for on unload."""
        return async_track_analytics_task(self.hass, coro, name)

    async def _async_recompute_stats_if_needed(self) -> None:
        """Best-effort: recompute track-derived stats if any drive still lacks them."""
        try:
            needed = await self.hass.async_add_executor_job(
                self._db.has_unrecomputed_drive_stats, self.vin
            )
            if not needed:
                return
            result = await self.async_recompute_stats()
            _LOGGER.info(
                "Recomputed drive summary stats for VIN %s: %s",
                redact_vin(self.vin),
                result,
            )
        except Exception:
            _LOGGER.exception(
                "Post-migration drive stats recompute failed for VIN %s (non-fatal)",
                redact_vin(self.vin),
            )

    def _async_maybe_fit_energy_model_once(self) -> None:
        """Schedule a one-time background energy-model fit if none exists yet.

        Guarded so it only ever runs once per store instance, like
        ``_async_seed_heat_once``/``_async_maybe_recompute_stats_once``. The
        daily retention-prune timer in ``__init__.py`` refits unconditionally
        once a day; this just means a fresh install doesn't wait a full day
        for its first fit.
        """
        if self._energy_model_seeded:
            return
        self._energy_model_seeded = True
        self.async_track_task(
            self._async_fit_energy_model_if_needed(),
            f"rivian energy model seed {self.vin}",
        )

    async def _async_fit_energy_model_if_needed(self) -> None:
        """Best-effort: fit the energy model if this VIN has no stored fit yet."""
        try:
            existing = await self.async_get_energy_model()
            if existing is not None:
                return
            result = await self.async_fit_energy_model()
            _LOGGER.info(
                "Initial energy-model fit for VIN %s: %s", redact_vin(self.vin), result
            )
        except Exception:
            _LOGGER.exception(
                "Initial energy-model fit failed for VIN %s (non-fatal)",
                redact_vin(self.vin),
            )

    async def async_get_energy_model(self) -> EnergyModelParams | None:
        """Return this VIN's stored fitted energy-model params, or None if never fitted."""
        if not self._loaded:
            await self.async_load()
        return await self.hass.async_add_executor_job(
            self._db.get_energy_model, self.vin
        )

    async def async_fit_energy_model(
        self,
        window_days: int = ENERGY_MODEL_WINDOW_DAYS,
        min_drives: int = ENERGY_MODEL_MIN_DRIVES,
    ) -> dict[str, Any]:
        """Refit this VIN's anchored energy-model coefficients; see AnalyticsDatabase.fit_energy_model."""
        if not self._loaded:
            await self.async_load()
        return await self.hass.async_add_executor_job(
            self._db.fit_energy_model, self.vin, window_days, min_drives
        )

    def _async_seed_heat_once(self) -> None:
        """Schedule a one-time background road-heat catch-up after this store first loads.

        Seeds heat for any routes already stored (e.g. before this feature
        existed) without blocking setup; guarded so it only ever runs once
        per store instance.
        """
        if self._heat_seeded:
            return
        self._heat_seeded = True
        self.async_track_task(
            self._async_update_heat_safe(),
            f"rivian heat seed {self.vin}",
        )

    # -- weather ---------------------------------------------------------------

    def get_weather_client(self) -> OpenMeteoWeatherClient:
        """Return the Open-Meteo client, honoring the weather_lookups option.

        The entry's client, shared with the Outside temperature sensor, else
        (a store created without one) a client of its own.
        """
        if self._weather_client is None:
            self._weather_client = OpenMeteoWeatherClient(
                hass=self.hass, enabled=self.weather_lookups
            )
        return self._weather_client

    # -- async mutations ---------------------------------------------------------

    async def async_save_drive(self, drive: DriveRecord) -> bool:
        """Save or update a single drive record with deduplication by drive_id."""
        if not self._loaded:
            await self.async_load()
        await self.hass.async_add_executor_job(
            self._db.upsert_drives, self.vin, [drive]
        )
        await self.async_refresh_cache()
        return True

    async def async_save_drives_batch(self, drives: list[DriveRecord]) -> int:
        """Batch save drive records with deduplication; return count of newly added drives."""
        if not self._loaded:
            await self.async_load()
        if not drives:
            return 0
        new_count = await self.hass.async_add_executor_job(
            self._db.upsert_drives, self.vin, drives
        )
        await self.async_refresh_cache()
        _LOGGER.debug(
            "Batch saved %d drives (%d new) for VIN %s",
            len(drives),
            new_count,
            redact_vin(self.vin),
        )
        return new_count

    async def async_save_vampire_events(self, events: list[VampireDrainRecord]) -> None:
        """Merge vampire drain records into storage.

        This upserts by (vin, start_time, end_time) instead of replacing the
        list, so a historical backfill never overwrites live-recorded events.
        """
        if not self._loaded:
            await self.async_load()
        if not events:
            return
        await self.hass.async_add_executor_job(
            self._db.merge_vampire_events, self.vin, events
        )
        await self.async_refresh_cache()

    async def async_append_vampire_event(self, event: VampireDrainRecord) -> None:
        """Append (upsert) a single vampire drain record."""
        if not self._loaded:
            await self.async_load()
        await self.hass.async_add_executor_job(
            self._db.insert_vampire_event, self.vin, event
        )
        await self.async_refresh_cache()

    async def async_save_dcfc_sessions(
        self, sessions: list[ChargingSessionRecord]
    ) -> None:
        """Save DC fast charging records to storage (upsert by session_id)."""
        if not self._loaded:
            await self.async_load()
        if not sessions:
            return
        await self.hass.async_add_executor_job(
            self._db.upsert_dcfc_sessions, self.vin, sessions
        )
        await self.async_refresh_cache()

    async def async_append_dcfc_session(self, session: ChargingSessionRecord) -> None:
        """Append (upsert) a single DC fast charging record."""
        if not self._loaded:
            await self.async_load()
        await self.hass.async_add_executor_job(
            self._db.upsert_dcfc_sessions, self.vin, [session]
        )
        await self.async_refresh_cache()
        self.hass.bus.async_fire(RIVIAN_ANALYTICS_UPDATED_EVENT, {"vin": self.vin})

    async def async_charging_session_intervals(self) -> list[tuple[float, float]]:
        """Return every stored charging session's (start_ts, end_ts)."""
        if not self._loaded:
            await self.async_load()
        return await self.hass.async_add_executor_job(
            self._db.charging_session_intervals, self.vin
        )

    async def async_drive_intervals(self) -> list[tuple[float, float, str]]:
        """Return every stored drive's (start_ts, end_ts, drive_id)."""
        if not self._loaded:
            await self.async_load()
        return await self.hass.async_add_executor_job(
            self._db.drive_intervals, self.vin
        )

    async def async_vampire_event_intervals(self) -> list[tuple[float, float]]:
        """Return every stored idle-drain event's (start_ts, end_ts)."""
        if not self._loaded:
            await self.async_load()
        return await self.hass.async_add_executor_job(
            self._db.vampire_event_intervals, self.vin
        )

    async def async_reset(self) -> None:
        """Delete all analytics rows for this VIN and reset the hot cache."""
        await self.hass.async_add_executor_job(self._db.delete_vin, self.vin)
        self._cache = _empty_cache()
        self._revision += 1
        self._loaded = True
        _LOGGER.info("Reset analytics storage for VIN %s", redact_vin(self.vin))

    # -- GPS drive tracks -----------------------------------------------------

    async def async_finalize_drive(
        self, record: DriveRecord, track: DriveTrack | None
    ) -> bool:
        """Persist a completed drive and its GPS track, clearing the live checkpoint."""
        if not self._loaded:
            await self.async_load()
        is_new = await self.hass.async_add_executor_job(
            self._db.finalize_drive, self.vin, record, track
        )
        await self.hass.async_add_executor_job(
            self._db.assign_drive_places, self.vin, record.drive_id
        )
        await self.async_refresh_cache()
        # Counted in the background: a heat run already in progress (e.g. the
        # startup seed over a long history) must not delay finishing the drive.
        # It fires its own update event once the heat map includes this drive.
        self.async_track_task(
            self._async_update_heat_safe(),
            f"rivian heat update {self.vin}",
        )
        if track is not None:
            self.async_track_task(
                self._async_snap_gaps_safe(),
                f"rivian gap snap {self.vin}",
            )
        self.async_track_task(
            self._async_geocode_places_safe(),
            f"rivian places geocode {self.vin}",
        )
        self.async_track_task(
            self._async_rebuild_routes_safe(),
            f"rivian routes rebuild {self.vin}",
        )
        return is_new

    async def async_upsert_tracks(
        self, items: list[tuple[str, DriveTrack]], source: str = "live"
    ) -> int:
        """Insert or update GPS tracks for a batch of drives; return count written."""
        if not self._loaded:
            await self.async_load()
        written = await self.hass.async_add_executor_job(
            self._db.upsert_tracks, self.vin, items, source
        )
        await self.async_refresh_cache()
        if written:
            await self._async_update_heat_safe()
            self.async_track_task(
                self._async_snap_gaps_safe(),
                f"rivian gap snap {self.vin}",
            )
        return written

    async def async_get_track(self, drive_id: str) -> DriveTrack | None:
        """Return the GPS track for one drive, if any."""
        if not self._loaded:
            await self.async_load()
        return await self.hass.async_add_executor_job(
            self._db.get_track, self.vin, drive_id
        )

    async def async_list_drives(
        self,
        before_ts: float | None = None,
        limit: int = 50,
        include_micro: bool = False,
    ) -> list[dict[str, Any]]:
        """Return a page of drive summaries, newest first."""
        if not self._loaded:
            await self.async_load()
        return await self.hass.async_add_executor_job(
            self._db.list_drives, self.vin, before_ts, limit, include_micro
        )

    async def async_get_track_previews(
        self, drive_ids: list[str]
    ) -> dict[str, dict[str, list]]:
        """Return {drive_id: {"lat": [...], "lon": [...]}} preview points."""
        if not self._loaded:
            await self.async_load()
        return await self.hass.async_add_executor_job(
            self._db.get_track_previews, self.vin, drive_ids
        )

    async def async_get_drive_detail(self, drive_id: str) -> dict[str, Any] | None:
        """Return the full drive detail payload (summary + speed bins/chunks + track)."""
        if not self._loaded:
            await self.async_load()
        return await self.hass.async_add_executor_job(
            self._db.get_drive_detail, self.vin, drive_id
        )

    async def async_calendar(
        self,
        tz: tzinfo,
        year: int | None = None,
        month: int | None = None,
        include_micro: bool = False,
        vins: list[str] | None = None,
    ) -> dict[str, Any]:
        """Return the All time -> years -> months -> days grouping for this VIN.

        ``vins`` (which must include this store's VIN; the database is shared)
        returns the combined tree with a ``by_vin`` breakdown on every node.
        """
        if not self._loaded:
            await self.async_load()
        return await self.hass.async_add_executor_job(
            self._db.calendar,
            vins if vins is not None else self.vin,
            tz,
            year,
            month,
            include_micro,
        )

    async def async_day(
        self, tz: tzinfo, day: date, include_micro: bool = False
    ) -> dict[str, Any]:
        """Return one local calendar day's drives (segments), stops, and endpoints."""
        if not self._loaded:
            await self.async_load()
        return await self.hass.async_add_executor_job(
            self._db.day, self.vin, tz, day, include_micro
        )

    async def async_drives_missing_tracks(
        self, since_ts: float
    ) -> list[tuple[str, float, float]]:
        """Return (drive_id, start_ts, end_ts) for trackless drives, oldest first."""
        if not self._loaded:
            await self.async_load()
        return await self.hass.async_add_executor_job(
            self._db.drives_missing_tracks, self.vin, since_ts
        )

    async def async_save_checkpoint(
        self,
        drive_id: str,
        state: dict[str, Any],
        new_points: DriveTrack | None,
        seq: int,
    ) -> None:
        """Persist live drive-tracker state and (optionally) a new track chunk."""
        if not self._loaded:
            await self.async_load()
        await self.hass.async_add_executor_job(
            self._db.save_active_checkpoint,
            self.vin,
            drive_id,
            state,
            new_points,
            seq,
        )

    async def async_load_checkpoint(self) -> ActiveCheckpoint | None:
        """Return the in-progress drive checkpoint for this VIN, or None."""
        if not self._loaded:
            await self.async_load()
        return await self.hass.async_add_executor_job(
            self._db.load_active_checkpoint, self.vin
        )

    async def async_clear_checkpoint(self, drive_id: str | None = None) -> None:
        """Delete the in-progress checkpoint (state + chunks) for this VIN.

        With ``drive_id``, only if the stored checkpoint belongs to it.
        """
        if not self._loaded:
            await self.async_load()
        await self.hass.async_add_executor_job(
            self._db.clear_active_checkpoint, self.vin, drive_id
        )

    async def async_prune_tracks(
        self, track_retention_days: int, full_detail_days: int
    ) -> dict[str, int]:
        """Prune/thin GPS tracks per the configured retention options.

        A value of 0 for either argument means "skip that step" (None is
        passed through to the database layer).
        """
        if not self._loaded:
            await self.async_load()
        now_ts = datetime.now(UTC).timestamp()
        delete_before_ts = (
            now_ts - track_retention_days * 86400.0
            if track_retention_days > 0
            else None
        )
        thin_before_ts = (
            now_ts - full_detail_days * 86400.0 if full_detail_days > 0 else None
        )
        result = await self.hass.async_add_executor_job(
            self._db.prune_tracks, self.vin, delete_before_ts, thin_before_ts
        )
        await self.async_refresh_cache()
        return result

    async def async_storage_stats(self) -> dict[str, Any]:
        """Return drive/track row counts and byte sizes for diagnostics."""
        if not self._loaded:
            await self.async_load()
        return await self.hass.async_add_executor_job(self._db.storage_stats, self.vin)

    async def async_series_window(
        self, days: int
    ) -> tuple[list[DriveRecord], list[VampireDrainRecord]]:
        """Return non-micro drives and vampire events over an arbitrary window, ascending."""
        if not self._loaded:
            await self.async_load()
        now_ts = datetime.now(UTC).timestamp()
        return await self.hass.async_add_executor_job(
            self._db.series_window, self.vin, days, now_ts
        )

    async def async_drives_since(
        self, from_ts: float, now_ts: float | None = None
    ) -> list[DriveRecord]:
        """Return every drive with sort_ts in [from_ts, now_ts], ascending, uncapped.

        Used by ``statistics.async_rewrite_statistics`` after a delete or a
        backfill.
        """
        if not self._loaded:
            await self.async_load()
        if now_ts is None:
            now_ts = datetime.now(UTC).timestamp()
        return await self.hass.async_add_executor_job(
            self._db.drives_since, self.vin, from_ts, now_ts
        )

    async def async_get_meta(self, key: str) -> str | None:
        """Read a value from the shared analytics database's ``meta`` table."""
        return await self.hass.async_add_executor_job(self._db.get_meta, key)

    async def async_set_meta(self, key: str, value: str) -> None:
        """Write a value to the shared analytics database's ``meta`` table."""
        await self.hass.async_add_executor_job(self._db.set_meta, key, value)

    async def async_get_vehicle_picture(self) -> VehiclePicture | None:
        """Return this vehicle's saved picture record, if one exists."""
        return await self.hass.async_add_executor_job(
            self._db.get_vehicle_picture, self.vin
        )

    async def async_save_vehicle_picture(self, picture: VehiclePicture) -> bool:
        """Save this vehicle's picture record; False if it wasn't saved."""
        return await self.hass.async_add_executor_job(
            self._db.save_vehicle_picture, self.vin, picture
        )

    async def async_recompute_stats(self) -> dict[str, int]:
        """Recompute track-derived summary stats for every drive with a stored track.

        Used by the ``rivian.recompute_drive_stats`` service and by the
        one-time post-migration catch-up. Never touches the live-only
        vehicle-context columns (range, drive modes, trailer, driver).
        """
        if not self._loaded:
            await self.async_load()
        result = await self.hass.async_add_executor_job(
            self._db.recompute_drive_stats, self.vin
        )
        await self.async_refresh_cache()
        return result

    # -- road heat map -----------------------------------------------------------

    async def async_heat_info(
        self, period: str, key: str | None = None, vins: list[str] | None = None
    ) -> dict[str, Any]:
        """Return road-heat summary info (bbox/scale_max/cells/drives) for a period.

        ``vins`` returns the merged grid of those vehicles (database is shared).
        """
        if not self._loaded:
            await self.async_load()
        return await self.hass.async_add_executor_job(
            self._db.heat_info, vins if vins is not None else self.vin, period, key
        )

    async def async_heat_tile(
        self,
        period: str,
        key: str | None,
        z: int,
        x: int,
        y: int,
        margin: int = 0,
        vins: list[str] | None = None,
    ) -> dict[str, Any]:
        """Return one XYZ tile's road-heat cells (plus scale_max) for a period."""
        if not self._loaded:
            await self.async_load()
        return await self.hass.async_add_executor_job(
            self._db.heat_tile,
            vins if vins is not None else self.vin,
            period,
            key,
            z,
            x,
            y,
            margin,
        )

    async def async_update_heat(self) -> int:
        """Count every stored route not yet counted into this VIN's road-heat map."""
        if not self._loaded:
            await self.async_load()
        tz = dt_util.get_default_time_zone()
        return await self.hass.async_add_executor_job(
            self._db.update_heat, self.vin, tz
        )

    async def async_rebuild_heat(self) -> dict[str, Any]:
        """Recount road heat from scratch (recovery after a time-zone change)."""
        if not self._loaded:
            await self.async_load()
        tz = dt_util.get_default_time_zone()
        return await self.hass.async_add_executor_job(
            self._db.rebuild_heat, self.vin, tz
        )

    async def _async_update_heat_safe(self, fire_event: bool = True) -> int:
        """Best-effort road-heat catch-up: a failure here must never propagate.

        Called after a drive finalizes, after a backfill writes tracks, and
        once as a background task after this store first loads. Fires
        ``RIVIAN_ANALYTICS_UPDATED_EVENT`` only when it actually counted a
        drive, and only when the caller hasn't already fired (or isn't about
        to fire) that event itself for this same change.
        """
        try:
            counted = await self.async_update_heat()
        except Exception:
            _LOGGER.exception(
                "Road heat map update failed for VIN %s (non-fatal)",
                redact_vin(self.vin),
            )
            return 0
        if counted and fire_event:
            self.hass.bus.async_fire(RIVIAN_ANALYTICS_UPDATED_EVENT, {"vin": self.vin})
        return counted

    # -- road-snapped gap filling -------------------------------------------------

    def _async_seed_snap_gaps_once(self) -> None:
        """Schedule a one-time background gap-snap catch-up after this store first loads.

        Mirrors ``_async_seed_heat_once``: guarded so it only ever runs once
        per store instance, and covers routes stored before this feature
        existed without blocking setup.
        """
        if self._gap_snap_seeded:
            return
        self._gap_snap_seeded = True
        self.async_track_task(
            self._async_snap_gaps_safe(seed=True),
            f"rivian gap snap seed {self.vin}",
        )

    async def _async_snap_gaps_safe(self, seed: bool = False) -> None:
        """Best-effort: snap this VIN's unresolved GPS gaps; never raises.

        When `seed` is set (the once-after-load catch-up only) and any fill
        landed on a drive whose heat was already counted, a plain
        ``update_heat()`` would skip that drive (it only counts drives not
        yet in road_heat_drives), so its month is recounted from scratch
        once here instead of on every future seed run.
        """
        try:
            result = await self.async_snap_gaps()
            if seed and result.get("heat_stale_drives"):
                await self.async_rebuild_heat()
            if result.get("added"):
                self.hass.bus.async_fire(
                    RIVIAN_ANALYTICS_UPDATED_EVENT, {"vin": self.vin}
                )
        except Exception:
            _LOGGER.exception(
                "Road gap snapping failed for VIN %s (non-fatal)", redact_vin(self.vin)
            )

    async def async_snap_gaps(self) -> dict[str, Any]:
        """Fill recorded GPS gaps by snapping them onto OSM roads via Overpass.

        Processes ``gaps_to_snap`` in batches: for each gap, a bbox is
        computed and its OSM road data is fetched (or reused from cache),
        then the gap is snapped in the executor (pure CPU). A successful
        snap is saved as a fill; a definitive no-path result is saved as a
        'none' record so it isn't retried forever; a network/parse failure
        from Overpass leaves the gap unresolved entirely (retried on the
        next pass, live or seeded). Returns ``{"added": <fills written>,
        "heat_stale_drives": <drive_ids already counted in road heat that got
        a new fill>}``. Callers decide whether/when to fire
        ``RIVIAN_ANALYTICS_UPDATED_EVENT`` and rebuild heat for stale drives.
        """
        if not self._loaded:
            await self.async_load()
        added = 0
        heat_stale: set[str] = set()
        # A gap left unresolved by a network/parse failure (see below) keeps
        # no track_fills row, so gaps_to_snap would return it again on every
        # pass -- track what this call has already attempted so it can't
        # loop forever on a persistently-unreachable Overpass instance.
        attempted: set[tuple[str, float]] = set()
        while True:
            raw_batch = await self.hass.async_add_executor_job(
                self._db.gaps_to_snap, self.vin, SNAP_GAPS_BATCH_LIMIT
            )
            batch = [
                (drive_id, gap)
                for drive_id, gap in raw_batch
                if (drive_id, gap.start.t) not in attempted
            ]
            if not batch:
                break
            for drive_id, gap in batch:
                attempted.add((drive_id, gap.start.t))
            drive_ids = list({drive_id for drive_id, _gap in batch})
            already_counted = await self.hass.async_add_executor_job(
                self._db.drives_counted_in_heat, self.vin, drive_ids
            )
            for drive_id, gap in batch:
                bbox = road_snap.gap_bbox(gap)
                if road_snap.bbox_area_m2(bbox) > road_snap.MAX_BBOX_AREA_M2:
                    await self.hass.async_add_executor_job(
                        self._db.save_track_fill,
                        self.vin,
                        drive_id,
                        gap.start.t,
                        [],
                        "none",
                    )
                    continue

                key = road_snap.bbox_key(bbox)
                ways = await self.hass.async_add_executor_job(
                    self._db.get_cached_roads, key
                )
                if ways is None:
                    ways = await road_snap.async_fetch_roads(self.hass, bbox)
                    if ways is None:
                        # Network/parse failure: not a definitive "no road
                        # here", so leave it unresolved rather than record
                        # 'none' -- the next pass will try again.
                        continue
                    await self.hass.async_add_executor_job(
                        self._db.save_cached_roads, key, ways
                    )

                points = await self.hass.async_add_executor_job(
                    road_snap.snap_gap, gap, ways
                )
                if points:
                    await self.hass.async_add_executor_job(
                        self._db.save_track_fill,
                        self.vin,
                        drive_id,
                        gap.start.t,
                        points,
                        "osm",
                    )
                    added += 1
                    if drive_id in already_counted:
                        heat_stale.add(drive_id)
                else:
                    await self.hass.async_add_executor_job(
                        self._db.save_track_fill,
                        self.vin,
                        drive_id,
                        gap.start.t,
                        [],
                        "none",
                    )
        return {"added": added, "heat_stale_drives": sorted(heat_stale)}

    # -- favorite places -----------------------------------------------------

    def _async_seed_places_once(self) -> None:
        """Schedule a one-time background places seed after this store first loads.

        Mirrors ``_async_seed_heat_once``: syncs HA zones (seeding/removing
        zone places) and then rebuilds auto places from every stored drive,
        so a fresh install or an upgrade across this feature doesn't wait for
        a new drive to get its first places. Guarded so it only ever runs
        once per store instance.
        """
        if self._places_seeded:
            return
        self._places_seeded = True
        self.async_track_task(
            self._async_seed_places_safe(),
            f"rivian places seed {self.vin}",
        )

    async def _async_seed_places_safe(self) -> None:
        """Best-effort: sync zones, rebuild places, then geocode; never raises.

        Fires the update event only when the rebuild actually produced (or
        kept) at least one place -- a brand-new VIN with no zones and no
        drives yet has nothing worth refreshing a card for. Routes depend on
        places, so their own one-time seed runs right after, in this same
        task (see ``_async_seed_routes_safe``).
        """
        # Places and routes are shared by every vehicle in the dataset, so
        # only the first store to load seeds them (once per database).
        if not self._db.claim_once(f"places_seed:{self.dataset}"):
            self._routes_seeded = True
            return
        try:
            zones = read_zone_states(self.hass)
            result = await self.async_sync_zones(zones)
            if result.get("places"):
                self._fire_dataset_updated()
            await self.async_geocode_places()
        except Exception:
            _LOGGER.exception(
                "Places seed failed for VIN %s (non-fatal)", redact_vin(self.vin)
            )
        await self._async_seed_routes_safe()

    async def _async_geocode_places_safe(self) -> None:
        """Best-effort: geocode any places newly due for it; never raises."""
        try:
            await self.async_geocode_places()
        except Exception:
            _LOGGER.exception(
                "Place geocoding failed for VIN %s (non-fatal)", redact_vin(self.vin)
            )

    async def async_sync_zones(self, zones: list[dict[str, Any]]) -> dict[str, int]:
        """Upsert HA zones as places and rebuild (see AnalyticsDatabase.sync_zones).

        Does not itself fire the update event -- callers that trigger this
        directly (the zone-change listener, a deliberate rebuild) fire it;
        the background first-load seed fires conditionally (see
        ``_async_seed_places_safe``).
        """
        if not self._loaded:
            await self.async_load()
        return await self.hass.async_add_executor_job(
            self._db.sync_zones, self.dataset, zones
        )

    async def async_rebuild_places(self) -> dict[str, int]:
        """Re-cluster auto places and reassign every drive (see AnalyticsDatabase.rebuild_places).

        Does not itself fire the update event; callers (the service, the
        WebSocket command, a post-backfill rebuild) fire it after a
        successful call, since this is always an explicit, low-frequency
        action.
        """
        if not self._loaded:
            await self.async_load()
        return await self.hass.async_add_executor_job(
            self._db.rebuild_places, self.dataset
        )

    def _fire_dataset_updated(self) -> None:
        """Fire the update event for every vehicle sharing this store's dataset.

        Places and routes belong to the whole dataset, so an edit refreshes
        the cards of every selected vehicle, not just this store's.
        """
        vins: dict[str, None] = {self.vin: None}
        for entry in self.hass.config_entries.async_loaded_entries(DOMAIN):
            for store in entry.runtime_data.drive_stores.values():
                vins[store.vin] = None
        for vin in vins:
            self.hass.bus.async_fire(RIVIAN_ANALYTICS_UPDATED_EVENT, {"vin": vin})

    async def async_list_places(
        self, vins: list[str] | None = None
    ) -> list[dict[str, Any]]:
        """Return the dataset's places with visit counts (per vehicle) and last-visit.

        With ``vins``, counts cover only those vehicles and the list is
        filtered to the places they visit.
        """
        if not self._loaded:
            await self.async_load()
        return await self.hass.async_add_executor_job(
            self._db.list_places, self.dataset, vins
        )

    async def async_place_stays(
        self, place_id: int, vins: list[str] | None = None
    ) -> list[dict[str, Any]] | None:
        """Return the stays at one of the dataset's places (``None``: unknown or hidden).

        See :meth:`AnalyticsDatabase.place_stays`.
        """
        if not self._loaded:
            await self.async_load()
        return await self.hass.async_add_executor_job(
            self._db.place_stays, self.dataset, place_id, vins
        )

    async def async_update_place(self, place_id: int, **fields: Any) -> None:
        """Update a place's editable fields (see AnalyticsDatabase.update_place)."""
        if not self._loaded:
            await self.async_load()
        await self.hass.async_add_executor_job(
            functools.partial(self._db.update_place, self.dataset, place_id, **fields)
        )
        self._fire_dataset_updated()

    async def async_create_place(
        self,
        lat: float,
        lon: float,
        name: str,
        radius_m: float | None = None,
        category: str | None = None,
    ) -> int:
        """Create a user-defined place (see AnalyticsDatabase.create_place)."""
        if not self._loaded:
            await self.async_load()
        place_id = await self.hass.async_add_executor_job(
            self._db.create_place, self.dataset, lat, lon, name, radius_m, category
        )
        self._fire_dataset_updated()
        return place_id

    async def async_merge_places(self, into: int, place_ids: list[int]) -> None:
        """Merge places into one (see AnalyticsDatabase.merge_places)."""
        if not self._loaded:
            await self.async_load()
        await self.hass.async_add_executor_job(
            self._db.merge_places, self.dataset, into, place_ids
        )
        self._fire_dataset_updated()

    async def async_geocode_places(self) -> dict[str, int]:
        """Reverse-geocode places still due for it, respecting the place_geocoding option.

        Processes at most ``PLACES_GEOCODE_DEFAULT_LIMIT`` places per call (a
        new background task is scheduled after every finalize and seed, so a
        large backlog drains over successive calls rather than one long run).
        """
        if not self._place_geocoding:
            return {"geocoded": 0}
        if not self._loaded:
            await self.async_load()
        candidates = await self.hass.async_add_executor_job(
            self._db.places_needing_geocode, self.dataset, PLACES_GEOCODE_DEFAULT_LIMIT
        )
        if not candidates:
            return {"geocoded": 0}
        geocoded = 0
        now_ts = datetime.now(UTC).timestamp()
        for candidate in candidates:
            name = await geocode.async_reverse(
                self.hass, candidate["lat"], candidate["lon"]
            )
            await self.hass.async_add_executor_job(
                self._db.save_geocode, self.dataset, candidate["place_id"], name, now_ts
            )
            if name:
                geocoded += 1
        if geocoded:
            self._fire_dataset_updated()
        return {"geocoded": geocoded}

    # -- favorite drives (repeated routes) ------------------------------------

    async def _async_seed_routes_safe(self) -> None:
        """Best-effort one-time background routes seed; never raises.

        Called once, right after the places seed completes (routes depend on
        places), from ``_async_seed_places_safe``. Guarded so it only ever
        runs once per store instance, like ``_async_seed_heat_once``.
        """
        if self._routes_seeded:
            return
        self._routes_seeded = True
        try:
            result = await self.async_rebuild_routes()
            if result.get("routes"):
                self._fire_dataset_updated()
        except Exception:
            _LOGGER.exception(
                "Routes seed failed for VIN %s (non-fatal)", redact_vin(self.vin)
            )

    async def _async_rebuild_routes_safe(self) -> None:
        """Best-effort background routes rebuild after a finalize; never raises.

        Only fires the update event when the rebuild actually produced (or
        kept) at least one route -- most finalizes don't change which pairs
        clear the route threshold, so firing unconditionally would spam a
        refresh for every single drive.
        """
        try:
            result = await self.async_rebuild_routes()
            if result.get("routes"):
                self._fire_dataset_updated()
            _LOGGER.debug("Rebuilt routes for VIN %s: %s", redact_vin(self.vin), result)
        except Exception:
            _LOGGER.exception(
                "Post-finalize routes rebuild failed for VIN %s (non-fatal)",
                redact_vin(self.vin),
            )

    async def async_rebuild_routes(self) -> dict[str, int]:
        """Re-group routes/variants and reassign every drive (see AnalyticsDatabase.rebuild_routes).

        Does not itself fire the update event; callers (the service, the
        WebSocket command, the one-time seed, the post-finalize refresh) fire
        it after a successful call.
        """
        if not self._loaded:
            await self.async_load()
        return await self.hass.async_add_executor_job(
            self._db.rebuild_routes, self.dataset
        )

    async def async_list_routes(
        self, vins: list[str] | None = None
    ) -> list[dict[str, Any]]:
        """Return the dataset's routes with stored stats.

        Without ``vins``, by total drive count; with ``vins``, only routes
        those vehicles drove, ordered by their own drive count.
        """
        if not self._loaded:
            await self.async_load()
        return await self.hass.async_add_executor_job(
            self._db.list_routes, self.dataset, vins
        )

    async def async_route_detail(
        self, route_id: int, vins: list[str] | None = None
    ) -> dict[str, Any] | None:
        """Return one route's stats plus every drive's summary and preview polyline."""
        if not self._loaded:
            await self.async_load()
        return await self.hass.async_add_executor_job(
            self._db.route_detail, self.dataset, route_id, vins
        )

    async def async_rename_route(self, route_id: int, name: str | None) -> None:
        """Set (or clear) a route's display name override (see AnalyticsDatabase.rename_route)."""
        if not self._loaded:
            await self.async_load()
        await self.hass.async_add_executor_job(
            self._db.rename_route, self.dataset, route_id, name
        )
        self._fire_dataset_updated()

    # -- delete, with confirmation (caller asks first; see the frontend cards) ----

    async def async_delete_drive(self, drive_id: str) -> dict[str, Any]:
        """Delete one drive and everything derived from it; rewrite statistics."""
        if not self._loaded:
            await self.async_load()
        result = await self.hass.async_add_executor_job(
            self._db.delete_drives, self.vin, [drive_id]
        )
        await self._async_post_delete(result)
        return result

    async def async_delete_day(self, tz: tzinfo, day: date) -> dict[str, Any]:
        """Delete every drive on one local calendar day; rewrite statistics."""
        if not self._loaded:
            await self.async_load()
        result = await self.hass.async_add_executor_job(
            self._db.delete_day, self.vin, tz, day
        )
        await self._async_post_delete(result)
        return result

    async def _async_post_delete(self, result: dict[str, Any]) -> None:
        """Shared tail of a drive/day delete: rewrite statistics, refresh, fire event."""
        affected_hours = result.get("affected_hours") or []
        if affected_hours:
            await async_rewrite_statistics(self.hass, self, min(affected_hours))
        await self.async_refresh_cache()
        self.hass.bus.async_fire(RIVIAN_ANALYTICS_UPDATED_EVENT, {"vin": self.vin})

    async def async_delete_place(self, place_id: int) -> dict[str, Any]:
        """Delete (or hide, for an auto suggestion) a place (see AnalyticsDatabase.delete_place)."""
        if not self._loaded:
            await self.async_load()
        result = await self.hass.async_add_executor_job(
            self._db.delete_place, self.dataset, place_id
        )
        self._fire_dataset_updated()
        return result

    async def async_delete_vehicle_history(self) -> None:
        """Delete all analytics data for this VIN and clear its long-term statistics.

        Used by the Overview tab's "Delete vehicle history" action. The
        vehicle keeps recording new drives afterward.
        """
        if not self._loaded:
            await self.async_load()
        await self.async_reset()
        async_clear_statistics(self.hass, self.vin)
        # Places and routes outlive the vehicle; refresh them so a place only
        # this car visited (and nobody named) drops off and route counts update.
        await self.hass.async_add_executor_job(self._db.rebuild_places, self.dataset)
        await self.hass.async_add_executor_job(self._db.rebuild_routes, self.dataset)
        self._fire_dataset_updated()

    # -- diagnostics / test surface -----------------------------------------------

    async def async_get_stats(
        self, days: int | None = None, reference_time: datetime | None = None
    ) -> AggregatedDriveStats:
        """Compute rolling or all-time stats directly from SQLite, bypassing the cache."""
        if not self._loaded:
            await self.async_load()
        now_ts = self._reference_ts(reference_time)
        return await self.hass.async_add_executor_job(
            self._db.window_stats, self.vin, days, now_ts
        )

    async def async_prune(self, days: int) -> int:
        """Prune drives/vampire events older than the given retention window; return rows removed."""
        if not self._loaded:
            await self.async_load()
        cutoff_ts = datetime.now(UTC).timestamp() - (days * 86400.0)
        affected = await self.hass.async_add_executor_job(
            self._db.prune, self.vin, cutoff_ts
        )
        await self.async_refresh_cache()
        return affected

    async def async_refresh_cache(self) -> None:
        """Rebuild the in-memory hot cache from SQLite and bump the revision counter."""
        now_ts = datetime.now(UTC).timestamp()
        raw_cache = await self.hass.async_add_executor_job(
            self._db.build_cache, self.vin, now_ts
        )
        self._revision += 1
        self._cache = dataclasses.replace(raw_cache, revision=self._revision)

    @staticmethod
    def _reference_ts(reference_time: datetime | None) -> float:
        """Normalize an optional reference datetime to a POSIX epoch float (default: now)."""
        if reference_time is None:
            return datetime.now(UTC).timestamp()
        if reference_time.tzinfo is None:
            reference_time = reference_time.replace(tzinfo=UTC)
        return reference_time.timestamp()
