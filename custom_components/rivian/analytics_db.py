"""SQLite-backed analytics store for Rivian drive, vampire-drain and charging history.

One :class:`AnalyticsDatabase` instance owns a single ``sqlite3`` connection shared
by every vehicle (VIN) known to this Home Assistant instance. All public methods
perform blocking I/O and therefore must be invoked via
``hass.async_add_executor_job`` -- never from the event loop thread.
"""

from __future__ import annotations

import contextlib
from dataclasses import dataclass, field
from datetime import UTC, datetime
import json
import logging
import os
import sqlite3
import threading
import time
from typing import TYPE_CHECKING, Any, Final

from .drive_models import (
    MICRO_DRIVE_THRESHOLD_MILES,
    MPGE_FACTOR,
    STANDARD_SPEED_BINS,
    AggregatedDriveStats,
    ChargingSample,
    ChargingSessionRecord,
    DriveChunk,
    DriveRecord,
    SpeedBinData,
    VampireDrainRecord,
    normalize_drive_modes,
)
from .drive_stats import compute_track_stats
from .drive_track import DriveTrack
from .helpers import redact_vin

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)

SCHEMA_VERSION: Final[int] = 1
# Unit-conversion constants for recompute_drive_stats (mirrors drive_tracker.py).
_METERS_TO_FEET: Final[float] = 3.28084
_MPS_TO_MPH: Final[float] = 2.23693629
RECOMPUTE_STATS_BATCH_SIZE: Final[int] = 50
DEFAULT_DB_RELATIVE_PATH: Final[str] = ".storage/rivian_analytics.db"
DCFC_CACHE_LIMIT: Final[int] = 50
DCFC_SAMPLE_HYDRATE_LIMIT: Final[int] = 10
DRIVE_CACHE_WINDOW_DAYS: Final[int] = 90
DRIVE_CACHE_LIMIT: Final[int] = 500
DRIVE_HYDRATE_LIMIT: Final[int] = 60
VAMPIRE_CACHE_LIMIT: Final[int] = 250
SECONDS_PER_DAY: Final[float] = 86400.0
TRACK_PREVIEW_MAX_POINTS: Final[int] = 150
TRACK_THIN_BATCH_SIZE: Final[int] = 50
SERIES_WINDOW_ROW_CAP: Final[int] = 5000
# Bump when a drive_stats definition changes: every VIN's stored drives are
# then recomputed once, in the background, after the next start.
DRIVE_STATS_VERSION: Final[int] = 1
# PRAGMA quick_check reads the whole file, so it runs only after an unclean
# shutdown or when the last check is older than this
QUICK_CHECK_INTERVAL_S: Final[float] = 30 * 86400.0
# Longest a backup can hold writes, counted from hold_for_backup(). Past it the
# hold ends for every writer at once, so a backup that never finishes can't
# stop recording for good
BACKUP_HOLD_MAX_S: Final[float] = 900.0
# How long a statement waits for another connection's lock before failing
BUSY_TIMEOUT_MS: Final[int] = 15000
AUTO_VACUUM_INCREMENTAL: Final[int] = 2
CLEAN_SHUTDOWN_META_KEY: Final[str] = "clean_shutdown"
LAST_QUICK_CHECK_META_KEY: Final[str] = "last_quick_check_ts"

_SCHEMA_SQL: Final[str] = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS drives (
  id INTEGER PRIMARY KEY, vin TEXT NOT NULL, drive_id TEXT NOT NULL,
  start_time TEXT NOT NULL, end_time TEXT NOT NULL,
  start_ts REAL, end_ts REAL, created_ts REAL NOT NULL,
  sort_ts REAL GENERATED ALWAYS AS (COALESCE(start_ts, end_ts)) VIRTUAL,
  distance_miles REAL NOT NULL, duration_seconds REAL NOT NULL,
  start_soc REAL, end_soc REAL, battery_capacity_kwh REAL,
  energy_kwh REAL NOT NULL, efficiency_mi_kwh REAL, mpge REAL,
  start_altitude_ft REAL, end_altitude_ft REAL, elevation_change_ft REAL,
  avg_speed_mph REAL, max_speed_mph REAL, integrated_temperature_f REAL,
  is_micro_drive INTEGER NOT NULL DEFAULT 0,
  start_odometer_mi REAL, end_odometer_mi REAL,
  start_lat REAL, start_lon REAL, end_lat REAL, end_lon REAL,
  speed_bins_json TEXT NOT NULL DEFAULT '{}',
  weather_json    TEXT NOT NULL DEFAULT '[]',
  chunks_json     TEXT NOT NULL DEFAULT '[]',
  moving_seconds REAL, stopped_seconds REAL, stop_count INTEGER,
  climb_ft REAL, descent_ft REAL, track_max_speed_mph REAL,
  pct_distance_over_70mph REAL,
  start_range_mi REAL, end_range_mi REAL,
  drive_modes_json TEXT, trailer INTEGER, driver TEXT,
  start_place_id INTEGER, end_place_id INTEGER,
  wind_speed_mph REAL, wind_dir_deg REAL, headwind_mph REAL, precip_mm REAL,
  pressure_hpa REAL, humidity_pct REAL, air_density REAL, expected_kwh REAL,
  route_id INTEGER
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_drives ON drives(vin, drive_id);
CREATE INDEX IF NOT EXISTS ix_drives_window ON drives(vin, is_micro_drive, sort_ts);
CREATE INDEX IF NOT EXISTS ix_drives_recent ON drives(vin, sort_ts DESC, created_ts DESC);
CREATE INDEX IF NOT EXISTS ix_drives_start_place ON drives(vin, start_place_id);
CREATE INDEX IF NOT EXISTS ix_drives_end_place ON drives(vin, end_place_id);

CREATE TABLE IF NOT EXISTS vampire_events (
  id INTEGER PRIMARY KEY, vin TEXT NOT NULL,
  start_time TEXT NOT NULL, end_time TEXT NOT NULL,
  start_ts REAL, end_ts REAL, created_ts REAL NOT NULL,
  sort_ts REAL GENERATED ALWAYS AS (COALESCE(start_ts, end_ts)) VIRTUAL,
  idle_hours REAL NOT NULL, start_soc REAL NOT NULL, end_soc REAL NOT NULL,
  drain_soc REAL NOT NULL, drain_kwh REAL NOT NULL,
  rate_pct_per_day REAL NOT NULL, avg_watts REAL NOT NULL,
  avg_temp_f REAL, latitude REAL, longitude REAL,
  UNIQUE(vin, start_time, end_time)
);
CREATE INDEX IF NOT EXISTS ix_vampire_recent ON vampire_events(vin, sort_ts DESC);

-- "Charging sessions": the table keeps its original name. ``kind`` is 'dc'
-- (fast charge, with a power curve) or 'ac' (home/Level 2, coarse SoC points).
CREATE TABLE IF NOT EXISTS dcfc_sessions (
  id INTEGER PRIMARY KEY, vin TEXT NOT NULL, session_id TEXT NOT NULL,
  start_time TEXT NOT NULL, end_time TEXT NOT NULL,
  start_ts REAL, end_ts REAL, created_ts REAL NOT NULL,
  sort_ts REAL GENERATED ALWAYS AS (COALESCE(start_ts, end_ts)) VIRTUAL,
  start_soc REAL NOT NULL, end_soc REAL NOT NULL,
  energy_added_kwh REAL NOT NULL, max_power_kw REAL NOT NULL, avg_power_kw REAL NOT NULL,
  is_dcfc INTEGER NOT NULL DEFAULT 1,
  sample_count INTEGER NOT NULL DEFAULT 0,
  samples_json TEXT NOT NULL DEFAULT '[]',
  lat REAL, lon REAL, place_id INTEGER,
  kind TEXT NOT NULL DEFAULT 'dc',
  source TEXT NOT NULL DEFAULT 'live',
  vendor TEXT, network TEXT, station_name TEXT, station_version TEXT,
  charger_max_kw REAL, is_home INTEGER, rivian_txn_id TEXT,
  outside_temp_f REAL, battery_temp_f REAL,
  UNIQUE(vin, session_id)
);
CREATE INDEX IF NOT EXISTS ix_dcfc_recent ON dcfc_sessions(vin, start_ts DESC);
CREATE INDEX IF NOT EXISTS ix_dcfc_kind ON dcfc_sessions(vin, kind, start_ts);
CREATE UNIQUE INDEX IF NOT EXISTS ux_dcfc_txn ON dcfc_sessions(vin, rivian_txn_id)
  WHERE rivian_txn_id IS NOT NULL;

-- One row per vehicle per local day, kept forever (never pruned by
-- retention): the battery-health chart's source. ``temp_source`` is
-- 'battery' (DC session samples) or 'outside' (drives' weather).
CREATE TABLE IF NOT EXISTS capacity_history (
  vin TEXT NOT NULL, day TEXT NOT NULL, kwh REAL NOT NULL,
  temp_f REAL, temp_source TEXT, source TEXT NOT NULL DEFAULT 'statistics',
  PRIMARY KEY (vin, day)
);

CREATE TABLE IF NOT EXISTS drive_tracks (
  id INTEGER PRIMARY KEY, vin TEXT NOT NULL, drive_id TEXT NOT NULL,
  sort_ts REAL, point_count INTEGER NOT NULL,
  min_lat REAL, min_lon REAL, max_lat REAL, max_lon REAL,
  source TEXT NOT NULL DEFAULT 'live',
  detail TEXT NOT NULL DEFAULT 'full',
  track_json TEXT NOT NULL, preview_json TEXT NOT NULL,
  created_ts REAL NOT NULL, updated_ts REAL NOT NULL,
  gaps_scanned INTEGER NOT NULL DEFAULT 0,
  UNIQUE(vin, drive_id)
);
CREATE INDEX IF NOT EXISTS ix_tracks_sort ON drive_tracks(vin, sort_ts);

CREATE TABLE IF NOT EXISTS active_drive (
  vin TEXT PRIMARY KEY, drive_id TEXT NOT NULL,
  state_json TEXT NOT NULL, updated_ts REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS active_track_chunks (
  id INTEGER PRIMARY KEY, vin TEXT NOT NULL, drive_id TEXT NOT NULL,
  seq INTEGER NOT NULL, points_json TEXT NOT NULL,
  UNIQUE(vin, drive_id, seq)
);

CREATE TABLE IF NOT EXISTS vehicle_pictures (
  vin TEXT PRIMARY KEY, status TEXT NOT NULL,
  content_type TEXT, image BLOB, source_url TEXT,
  options_json TEXT NOT NULL DEFAULT '[]', fetched_ts REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS road_heat (
  vin TEXT NOT NULL, month TEXT NOT NULL,
  level INTEGER NOT NULL, version INTEGER NOT NULL,
  cell_count INTEGER NOT NULL, drive_count INTEGER NOT NULL,
  data BLOB NOT NULL, updated_ts REAL NOT NULL,
  PRIMARY KEY (vin, month)
);

CREATE TABLE IF NOT EXISTS road_heat_drives (
  vin TEXT NOT NULL, drive_id TEXT NOT NULL, month TEXT NOT NULL,
  PRIMARY KEY (vin, drive_id)
);

CREATE TABLE IF NOT EXISTS osm_roads (
  bbox_key TEXT PRIMARY KEY, fetched_ts REAL NOT NULL, data BLOB NOT NULL
);

CREATE TABLE IF NOT EXISTS track_fills (
  vin TEXT NOT NULL, drive_id TEXT NOT NULL, after_t REAL NOT NULL,
  points_json TEXT NOT NULL, source TEXT NOT NULL DEFAULT 'osm',
  created_ts REAL NOT NULL,
  PRIMARY KEY (vin, drive_id, after_t)
);
CREATE INDEX IF NOT EXISTS ix_track_fills_drive ON track_fills(vin, drive_id);

CREATE TABLE IF NOT EXISTS places (
  place_id INTEGER PRIMARY KEY, dataset TEXT NOT NULL DEFAULT 'real',
  name TEXT, category TEXT,
  lat REAL NOT NULL, lon REAL NOT NULL,
  radius_m REAL NOT NULL DEFAULT 150,
  source TEXT NOT NULL DEFAULT 'auto',
  zone_entity_id TEXT,
  hidden INTEGER NOT NULL DEFAULT 0,
  geocode_name TEXT, geocoded_ts REAL,
  created_ts REAL NOT NULL, updated_ts REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_places_dataset ON places(dataset);
CREATE UNIQUE INDEX IF NOT EXISTS ux_places_zone ON places(dataset, zone_entity_id)
  WHERE zone_entity_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS routes (
  route_id INTEGER PRIMARY KEY, dataset TEXT NOT NULL DEFAULT 'real',
  start_place_id INTEGER NOT NULL, end_place_id INTEGER NOT NULL,
  variant INTEGER NOT NULL, name TEXT,
  drive_count INTEGER NOT NULL DEFAULT 0,
  stats_json TEXT NOT NULL DEFAULT '{}',
  created_ts REAL NOT NULL, updated_ts REAL NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_routes_variant
  ON routes(dataset, start_place_id, end_place_id, variant);
CREATE INDEX IF NOT EXISTS ix_routes_dataset ON routes(dataset);

CREATE INDEX IF NOT EXISTS ix_drives_route ON drives(vin, route_id);
"""

_UPSERT_DRIVE_SQL: Final[str] = """
INSERT INTO drives (
  vin, drive_id, start_time, end_time, start_ts, end_ts, created_ts,
  distance_miles, duration_seconds, start_soc, end_soc, battery_capacity_kwh,
  energy_kwh, efficiency_mi_kwh, mpge, start_altitude_ft, end_altitude_ft,
  elevation_change_ft, avg_speed_mph, max_speed_mph, integrated_temperature_f,
  is_micro_drive, start_odometer_mi, end_odometer_mi, start_lat, start_lon,
  end_lat, end_lon, speed_bins_json, weather_json, chunks_json,
  moving_seconds, stopped_seconds, stop_count, climb_ft, descent_ft,
  track_max_speed_mph, pct_distance_over_70mph,
  start_range_mi, end_range_mi, drive_modes_json, trailer, driver
) VALUES (
  :vin, :drive_id, :start_time, :end_time, :start_ts, :end_ts, :created_ts,
  :distance_miles, :duration_seconds, :start_soc, :end_soc, :battery_capacity_kwh,
  :energy_kwh, :efficiency_mi_kwh, :mpge, :start_altitude_ft, :end_altitude_ft,
  :elevation_change_ft, :avg_speed_mph, :max_speed_mph, :integrated_temperature_f,
  :is_micro_drive, :start_odometer_mi, :end_odometer_mi, :start_lat, :start_lon,
  :end_lat, :end_lon, :speed_bins_json, :weather_json, :chunks_json,
  :moving_seconds, :stopped_seconds, :stop_count, :climb_ft, :descent_ft,
  :track_max_speed_mph, :pct_distance_over_70mph,
  :start_range_mi, :end_range_mi, :drive_modes_json, :trailer, :driver
)
ON CONFLICT(vin, drive_id) DO UPDATE SET
  start_time=excluded.start_time, end_time=excluded.end_time,
  start_ts=excluded.start_ts, end_ts=excluded.end_ts,
  distance_miles=excluded.distance_miles, duration_seconds=excluded.duration_seconds,
  start_soc=excluded.start_soc, end_soc=excluded.end_soc,
  battery_capacity_kwh=excluded.battery_capacity_kwh, energy_kwh=excluded.energy_kwh,
  efficiency_mi_kwh=excluded.efficiency_mi_kwh, mpge=excluded.mpge,
  start_altitude_ft=excluded.start_altitude_ft, end_altitude_ft=excluded.end_altitude_ft,
  elevation_change_ft=excluded.elevation_change_ft, avg_speed_mph=excluded.avg_speed_mph,
  max_speed_mph=excluded.max_speed_mph,
  integrated_temperature_f=excluded.integrated_temperature_f,
  is_micro_drive=excluded.is_micro_drive, start_odometer_mi=excluded.start_odometer_mi,
  end_odometer_mi=excluded.end_odometer_mi, start_lat=excluded.start_lat,
  start_lon=excluded.start_lon, end_lat=excluded.end_lat, end_lon=excluded.end_lon,
  speed_bins_json=excluded.speed_bins_json, weather_json=excluded.weather_json,
  chunks_json=excluded.chunks_json,
  moving_seconds=excluded.moving_seconds, stopped_seconds=excluded.stopped_seconds,
  stop_count=excluded.stop_count, climb_ft=excluded.climb_ft,
  descent_ft=excluded.descent_ft, track_max_speed_mph=excluded.track_max_speed_mph,
  pct_distance_over_70mph=excluded.pct_distance_over_70mph,
  start_range_mi=excluded.start_range_mi, end_range_mi=excluded.end_range_mi,
  drive_modes_json=excluded.drive_modes_json, trailer=excluded.trailer,
  driver=excluded.driver
"""

_UPSERT_VAMPIRE_SQL: Final[str] = """
INSERT INTO vampire_events (
  vin, start_time, end_time, start_ts, end_ts, created_ts,
  idle_hours, start_soc, end_soc, drain_soc, drain_kwh,
  rate_pct_per_day, avg_watts, avg_temp_f, latitude, longitude
) VALUES (
  :vin, :start_time, :end_time, :start_ts, :end_ts, :created_ts,
  :idle_hours, :start_soc, :end_soc, :drain_soc, :drain_kwh,
  :rate_pct_per_day, :avg_watts, :avg_temp_f, :latitude, :longitude
)
ON CONFLICT(vin, start_time, end_time) DO UPDATE SET
  start_ts=excluded.start_ts, end_ts=excluded.end_ts,
  idle_hours=excluded.idle_hours, start_soc=excluded.start_soc, end_soc=excluded.end_soc,
  drain_soc=excluded.drain_soc, drain_kwh=excluded.drain_kwh,
  rate_pct_per_day=excluded.rate_pct_per_day, avg_watts=excluded.avg_watts,
  avg_temp_f=excluded.avg_temp_f, latitude=excluded.latitude, longitude=excluded.longitude
"""

_UPSERT_DCFC_SQL: Final[str] = """
INSERT INTO dcfc_sessions (
  vin, session_id, start_time, end_time, start_ts, end_ts, created_ts,
  start_soc, end_soc, energy_added_kwh, max_power_kw, avg_power_kw,
  is_dcfc, sample_count, samples_json, lat, lon, kind, source,
  vendor, network, station_name, station_version, charger_max_kw, is_home,
  rivian_txn_id, outside_temp_f, battery_temp_f
) VALUES (
  :vin, :session_id, :start_time, :end_time, :start_ts, :end_ts, :created_ts,
  :start_soc, :end_soc, :energy_added_kwh, :max_power_kw, :avg_power_kw,
  :is_dcfc, :sample_count, :samples_json, :lat, :lon, :kind, :source,
  :vendor, :network, :station_name, :station_version, :charger_max_kw, :is_home,
  :rivian_txn_id, :outside_temp_f, :battery_temp_f
)
ON CONFLICT(vin, session_id) DO UPDATE SET
  start_time=excluded.start_time, end_time=excluded.end_time,
  start_ts=excluded.start_ts, end_ts=excluded.end_ts,
  start_soc=excluded.start_soc, end_soc=excluded.end_soc,
  energy_added_kwh=excluded.energy_added_kwh, max_power_kw=excluded.max_power_kw,
  avg_power_kw=excluded.avg_power_kw, is_dcfc=excluded.is_dcfc,
  sample_count=excluded.sample_count, samples_json=excluded.samples_json,
  lat=excluded.lat, lon=excluded.lon,
  kind=excluded.kind, source=excluded.source,
  vendor=COALESCE(excluded.vendor, vendor),
  network=COALESCE(excluded.network, network),
  station_name=COALESCE(excluded.station_name, station_name),
  station_version=COALESCE(excluded.station_version, station_version),
  charger_max_kw=COALESCE(excluded.charger_max_kw, charger_max_kw),
  is_home=COALESCE(excluded.is_home, is_home),
  rivian_txn_id=COALESCE(excluded.rivian_txn_id, rivian_txn_id),
  outside_temp_f=COALESCE(excluded.outside_temp_f, outside_temp_f),
  battery_temp_f=COALESCE(excluded.battery_temp_f, battery_temp_f)
"""

_UPSERT_TRACK_SQL: Final[str] = """
INSERT INTO drive_tracks (
  vin, drive_id, sort_ts, point_count, min_lat, min_lon, max_lat, max_lon,
  source, detail, track_json, preview_json, created_ts, updated_ts, gaps_scanned
) VALUES (
  :vin, :drive_id, :sort_ts, :point_count, :min_lat, :min_lon, :max_lat, :max_lon,
  :source, :detail, :track_json, :preview_json, :created_ts, :updated_ts, 0
)
ON CONFLICT(vin, drive_id) DO UPDATE SET
  sort_ts=excluded.sort_ts, point_count=excluded.point_count,
  min_lat=excluded.min_lat, min_lon=excluded.min_lon,
  max_lat=excluded.max_lat, max_lon=excluded.max_lon,
  source=excluded.source, detail=excluded.detail,
  track_json=excluded.track_json, preview_json=excluded.preview_json,
  updated_ts=excluded.updated_ts, gaps_scanned=0
"""


def _parse_iso_to_epoch(ts_str: str | None) -> float | None:
    """Parse an ISO-8601 timestamp string into a POSIX epoch float, or None."""
    if not ts_str:
        return None
    try:
        normalized = ts_str.replace("Z", "+00:00")
        dt = datetime.fromisoformat(normalized)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.timestamp()
    except (ValueError, TypeError):
        return None


@dataclass(frozen=True)
class HotCache:
    """Immutable, atomically-swapped snapshot of a VIN's analytics used by entities."""

    stats_30d: AggregatedDriveStats
    stats_90d: AggregatedDriveStats
    stats_365d: AggregatedDriveStats
    stats_all_time: AggregatedDriveStats
    last_drive: DriveRecord | None
    recent_drives: list[DriveRecord] = field(default_factory=list)
    recent_vampire_events: list[VampireDrainRecord] = field(default_factory=list)
    dcfc_sessions: list[ChargingSessionRecord] = field(default_factory=list)
    speed_bin_totals: dict[str, dict[str, float]] = field(default_factory=dict)
    drive_count: int = 0
    revision: int = 0
    generated_at: float = 0.0


@dataclass(frozen=True)
class ActiveCheckpoint:
    """A resumable in-progress drive: live state plus its captured track so far."""

    drive_id: str
    state: dict[str, Any]
    track: DriveTrack
    next_seq: int
    updated_ts: float


@dataclass(frozen=True)
class VehiclePicture:
    """A vehicle's saved picture (set with ``rivian.set_vehicle_picture``)."""

    status: str  # "ok" | "failed"
    content_type: str | None
    image: bytes | None
    source_url: str | None
    options: list[str]
    fetched_ts: float


class AnalyticsDatabase:
    """Owns the single shared SQLite connection backing all vehicles' drive analytics."""

    def __init__(self, hass: HomeAssistant, db_path: str | None = None) -> None:
        """Configure the database wrapper without touching disk.

        Construction performs no I/O so it is safe on the event loop; call
        ``setup()`` from an executor job to actually open and migrate.
        """
        self._hass = hass
        self.db_path = db_path or hass.config.path(DEFAULT_DB_RELATIVE_PATH)
        self._lock = threading.RLock()
        # Prefer the loop thread id hass reports over whichever thread happened
        # to construct us, so the executor-thread guard stays correct even if a
        # test or future caller builds this off-loop.
        self._loop_thread_id = (
            getattr(hass, "loop_thread_id", None) or threading.get_ident()
        )
        self.read_only = False
        self.was_repaired = False
        self._conn: sqlite3.Connection | None = None
        # Backup hold: ``_hold_deadline`` is the monotonic time the hold lifts
        # by itself (None = no hold). Guarded by ``_hold_cond``; writers wait
        # on it *before* taking ``_lock`` (see ``_writing``), so reads never
        # queue behind a waiting writer.
        self._hold_cond = threading.Condition(threading.Lock())
        self._hold_deadline: float | None = None
        # Per-thread depth of ``_writing`` blocks, so a nested write (a public
        # write method calling another) never waits while holding ``_lock``
        self._write_state = threading.local()

    def setup(self) -> None:
        """Open (or create/repair/migrate) the database. Executor-bound."""
        self._assert_thread_only()
        with self._lock:
            if self._conn is not None:
                return
            db_dir = os.path.dirname(self.db_path)
            if db_dir:
                os.makedirs(db_dir, exist_ok=True)
            try:
                self._conn = self._connect(self.db_path)
                self._initialize()
            except sqlite3.OperationalError:
                # Locked, disk full, I/O error: the file may be perfectly good,
                # so leave it (and its WAL) alone and let setup fail and be
                # retried
                if self._conn is not None:
                    with contextlib.suppress(sqlite3.Error):
                        self._conn.close()
                    self._conn = None
                raise
            except sqlite3.DatabaseError as err:
                # Not readable as SQLite at all (the integrity check needs a
                # readable file): move it aside and start a new one
                _LOGGER.error(
                    "Analytics database at %s is unreadable: %s", self.db_path, err
                )
                self._quarantine_corrupt_file()
                self._initialize()

    # -- connection / schema lifecycle --------------------------------------

    @staticmethod
    def _connect(path: str) -> sqlite3.Connection:
        """Open a SQLite connection with the pragmas this store depends on."""
        conn = sqlite3.connect(
            path,
            timeout=BUSY_TIMEOUT_MS / 1000,
            check_same_thread=False,
            isolation_level=None,
        )
        conn.row_factory = sqlite3.Row
        try:
            # Before WAL and before any table: on a new file the first write
            # fixes the mode, and an existing file only changes with a VACUUM
            # (see _ensure_auto_vacuum)
            conn.execute(f"PRAGMA auto_vacuum={AUTO_VACUUM_INCREMENTAL}")
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
            conn.execute("PRAGMA temp_store=MEMORY")
            conn.execute("PRAGMA wal_autocheckpoint=1000")
        except sqlite3.Error:
            # Release the file, so a corrupt one can be moved aside
            conn.close()
            raise
        return conn

    @staticmethod
    def _quick_check_ok(conn: sqlite3.Connection) -> bool:
        """Return whether PRAGMA quick_check reports a healthy database."""
        row = conn.execute("PRAGMA quick_check").fetchone()
        return bool(row) and str(row[0]).lower() == "ok"

    def _quarantine_corrupt_file(self) -> None:
        """Rename a corrupt database (and its WAL/SHM siblings) aside, then recreate empty."""
        if self._conn is not None:
            with contextlib.suppress(sqlite3.Error):
                self._conn.close()
        corrupt_path = f"{self.db_path}.corrupt-{int(time.time())}"
        try:
            os.replace(self.db_path, corrupt_path)
            _LOGGER.error(
                "Analytics database at %s failed integrity check; quarantined to %s",
                self.db_path,
                corrupt_path,
            )
        except OSError as err:
            _LOGGER.error(
                "Analytics database at %s failed integrity check and could not be "
                "quarantined: %s",
                self.db_path,
                err,
            )
        for suffix in ("-wal", "-shm"):
            with contextlib.suppress(OSError):
                os.remove(f"{self.db_path}{suffix}")
        self.was_repaired = True
        self._conn = self._connect(self.db_path)

    def _needs_quick_check(self) -> bool:
        """Return whether to run ``PRAGMA quick_check`` on this start.

        It reads the whole file, which grows with stored routes, so it runs only
        after an unclean shutdown (the clean-shutdown mark ``close()`` leaves is
        missing) or when the last check is over ``QUICK_CHECK_INTERVAL_S`` old.
        """
        # Checked apart from the read below so a locked file (an
        # OperationalError) is never mistaken for a missing table
        if not self._conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='meta'"
        ).fetchone():
            return True
        try:
            rows = dict(
                self._conn.execute(
                    "SELECT key, value FROM meta WHERE key IN (?, ?)",
                    (CLEAN_SHUTDOWN_META_KEY, LAST_QUICK_CHECK_META_KEY),
                ).fetchall()
            )
        except sqlite3.OperationalError:
            raise
        except sqlite3.DatabaseError:
            # An unreadable table needs the check
            return True
        if rows.get(CLEAN_SHUTDOWN_META_KEY) != "1":
            return True
        try:
            last_check = float(rows.get(LAST_QUICK_CHECK_META_KEY) or 0)
        except ValueError:
            return True
        return time.time() - last_check >= QUICK_CHECK_INTERVAL_S

    def _incremental_vacuum(self) -> None:
        """Return every free page to the file; caller must hold ``self._lock``."""
        # Runs after a prune, which can free far more than a fixed page count.
        # The pragma frees one page per row stepped, so the cursor must be drained
        self._conn.execute("PRAGMA incremental_vacuum").fetchall()

    def _ensure_auto_vacuum(self) -> None:
        """Convert a file created without auto_vacuum, once, so pruning can shrink it.

        The pragma only takes effect on an existing file through a VACUUM, which
        needs free space of about the file size and an exclusive lock. If it
        fails the file stays as it was and the next start tries again.
        """
        if (
            self._conn.execute("PRAGMA auto_vacuum").fetchone()[0]
            == AUTO_VACUUM_INCREMENTAL
        ):
            return
        _LOGGER.info(
            "Converting the analytics database to auto_vacuum=INCREMENTAL "
            "(one-time VACUUM)"
        )
        try:
            self._conn.execute(f"PRAGMA auto_vacuum={AUTO_VACUUM_INCREMENTAL}")
            # VACUUM builds its copy as a temporary database; keep that on disk
            # rather than in memory, which could be the size of the whole file
            self._conn.execute("PRAGMA temp_store=FILE")
            try:
                self._conn.execute("VACUUM")
            finally:
                self._conn.execute("PRAGMA temp_store=MEMORY")
        except sqlite3.Error as err:
            _LOGGER.warning(
                "Could not convert the analytics database to auto_vacuum "
                "(will retry on the next start): %s",
                err,
            )

    def _initialize(self) -> None:
        """Run the integrity check when due, create the schema, and check its version."""
        checked = self._needs_quick_check()
        if checked and not self._quick_check_ok(self._conn):
            self._quarantine_corrupt_file()

        user_version = self._conn.execute("PRAGMA user_version").fetchone()[0]

        if user_version == 0:
            self._conn.executescript(_SCHEMA_SQL)
            self._conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            self._set_meta_locked("schema_version", str(SCHEMA_VERSION))
        elif user_version > SCHEMA_VERSION:
            _LOGGER.error(
                "Analytics database schema version %d is newer than this integration "
                "supports (%d); it looks like the integration was downgraded. Opening "
                "read-only to avoid corrupting data",
                user_version,
                SCHEMA_VERSION,
            )
            self.read_only = True
            return

        self._ensure_auto_vacuum()

        # Cleared until close() marks a clean shutdown again
        self._set_meta_locked(CLEAN_SHUTDOWN_META_KEY, "0")
        if checked:
            self._set_meta_locked(LAST_QUICK_CHECK_META_KEY, str(time.time()))

    def _assert_thread_only(self) -> None:
        """Guard against accidental blocking I/O on the event loop thread."""
        if threading.get_ident() == self._loop_thread_id:
            raise RuntimeError(
                "AnalyticsDatabase methods perform blocking I/O and must be called "
                "via hass.async_add_executor_job, not on the event loop thread"
            )

    def _assert_executor_thread(self) -> None:
        """Guard the executor thread and that ``setup()`` has opened the connection."""
        self._assert_thread_only()
        if self._conn is None:
            raise RuntimeError("AnalyticsDatabase.setup() must run before use")

    @contextlib.contextmanager
    def _transaction(self):
        """Wrap a block of writes in an explicit BEGIN IMMEDIATE / COMMIT."""
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            yield self._conn
        except Exception:
            self._conn.execute("ROLLBACK")
            raise
        else:
            self._conn.execute("COMMIT")

    # -- backups -----------------------------------------------------------------

    def _expire_hold_locked(self) -> bool:
        """Return whether a hold is active, ending it if its deadline passed.

        Caller holds ``_hold_cond``.
        """
        if self._hold_deadline is None:
            return False
        if time.monotonic() >= self._hold_deadline:
            self._hold_deadline = None
            self._hold_cond.notify_all()
            _LOGGER.warning(
                "Analytics database backup hold lasted over %.0f s without a "
                "release; writes resume",
                BACKUP_HOLD_MAX_S,
            )
            return False
        return True

    def _wait_for_hold(self) -> None:
        """Block until no backup hold is active. Call with no lock held.

        The hold has one deadline; a waiter that reaches it ends the hold for
        everyone, so later writers don't wait again.
        """
        with self._hold_cond:
            while self._expire_hold_locked():
                self._hold_cond.wait(
                    max(self._hold_deadline - time.monotonic(), 0.0) + 0.001
                )

    def _hold_active(self) -> bool:
        with self._hold_cond:
            return self._expire_hold_locked()

    @contextlib.contextmanager
    def _writing(self):
        """Take ``_lock`` for a write, first waiting out any backup hold.

        Every write path uses this instead of ``with self._lock``. The wait
        happens before ``_lock`` is taken, so a waiting writer never blocks
        readers. A hold that begins between the wait and taking the lock is
        caught by the re-check (``hold_for_backup`` sets it under ``_lock``):
        the writer lets go of the lock and waits again. A nested write (the
        thread is already inside ``_writing``) just re-enters the lock.
        """
        state = self._write_state
        if getattr(state, "depth", 0) > 0:
            with self._lock:
                yield
            return
        while True:
            self._wait_for_hold()
            self._lock.acquire()
            if not self._hold_active():
                break
            self._lock.release()
        state.depth = 1
        try:
            yield
        finally:
            state.depth = 0
            self._lock.release()

    def hold_for_backup(self) -> None:
        """Checkpoint the WAL into the main file and hold writes until released.

        Called before Home Assistant backs up its config folder, so the
        backup copies a complete, quiet database file. Writers (except
        ``close()``) wait until ``release_after_backup()`` or until
        ``BACKUP_HOLD_MAX_S`` after this call, whichever comes first. A second
        hold while one is active changes nothing (the first deadline stands,
        and one release ends the hold).
        """
        started = time.monotonic()
        self._assert_thread_only()
        with self._lock:
            if self._conn is None:
                return
            with self._hold_cond:
                if not self._expire_hold_locked():
                    self._hold_deadline = started + BACKUP_HOLD_MAX_S
            if not self.read_only:
                self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    def release_after_backup(self) -> None:
        """Let writes continue after a backup. Safe when nothing is held."""
        with self._hold_cond:
            self._hold_deadline = None
            self._hold_cond.notify_all()

    def close(self) -> None:
        """Close the underlying SQLite connection, if it was ever opened."""
        self._assert_thread_only()
        with self._lock:
            if self._conn is not None:
                if not self.read_only:
                    with contextlib.suppress(sqlite3.Error):
                        self._set_meta_locked(CLEAN_SHUTDOWN_META_KEY, "1")
                self._conn.close()
                self._conn = None

    # -- row <-> dataclass conversion ----------------------------------------

    @staticmethod
    def _drive_row_params(
        vin: str, record: DriveRecord, created_ts: float
    ) -> dict[str, Any]:
        serialized = record.to_dict()
        return {
            "vin": vin,
            "drive_id": record.drive_id,
            "start_time": record.start_time,
            "end_time": record.end_time,
            "start_ts": _parse_iso_to_epoch(record.start_time),
            "end_ts": _parse_iso_to_epoch(record.end_time),
            "created_ts": created_ts,
            "distance_miles": record.distance_miles,
            "duration_seconds": record.duration_seconds,
            "start_soc": record.start_soc,
            "end_soc": record.end_soc,
            "battery_capacity_kwh": record.battery_capacity_kwh,
            "energy_kwh": record.energy_kwh,
            "efficiency_mi_kwh": record.efficiency_mi_kwh,
            "mpge": record.mpge,
            "start_altitude_ft": record.start_altitude_ft,
            "end_altitude_ft": record.end_altitude_ft,
            "elevation_change_ft": record.elevation_change_ft,
            "avg_speed_mph": record.avg_speed_mph,
            "max_speed_mph": record.max_speed_mph,
            "integrated_temperature_f": record.integrated_temperature_f,
            "is_micro_drive": int(record.is_micro_drive),
            "start_odometer_mi": record.start_odometer_mi,
            "end_odometer_mi": record.end_odometer_mi,
            "start_lat": record.start_lat,
            "start_lon": record.start_lon,
            "end_lat": record.end_lat,
            "end_lon": record.end_lon,
            "speed_bins_json": json.dumps(serialized.get("speed_bins", {})),
            "weather_json": json.dumps(serialized.get("weather_samples", [])),
            "chunks_json": json.dumps(serialized.get("chunks", [])),
            "moving_seconds": record.moving_seconds,
            "stopped_seconds": record.stopped_seconds,
            "stop_count": record.stop_count,
            "climb_ft": record.climb_ft,
            "descent_ft": record.descent_ft,
            "track_max_speed_mph": record.track_max_speed_mph,
            "pct_distance_over_70mph": record.pct_distance_over_70mph,
            "start_range_mi": record.start_range_mi,
            "end_range_mi": record.end_range_mi,
            "drive_modes_json": json.dumps(record.drive_modes),
            "trailer": (int(record.trailer) if record.trailer is not None else None),
            "driver": record.driver,
        }

    @staticmethod
    def _row_to_drive(row: sqlite3.Row, hydrate: bool) -> DriveRecord:
        speed_bins_raw = json.loads(row["speed_bins_json"] or "{}")
        speed_bins = {k: SpeedBinData.from_dict(v) for k, v in speed_bins_raw.items()}
        weather_samples = json.loads(row["weather_json"] or "[]") if hydrate else []
        chunks_raw = json.loads(row["chunks_json"] or "[]") if hydrate else []
        chunks = [DriveChunk.from_dict(c) for c in chunks_raw if isinstance(c, dict)]
        return DriveRecord(
            vin=row["vin"],
            drive_id=row["drive_id"],
            start_time=row["start_time"],
            end_time=row["end_time"],
            distance_miles=row["distance_miles"],
            duration_seconds=row["duration_seconds"],
            start_soc=row["start_soc"],
            end_soc=row["end_soc"],
            battery_capacity_kwh=row["battery_capacity_kwh"] or 0.0,
            energy_kwh=row["energy_kwh"],
            efficiency_mi_kwh=row["efficiency_mi_kwh"] or 0.0,
            mpge=row["mpge"] or 0.0,
            start_altitude_ft=row["start_altitude_ft"] or 0.0,
            end_altitude_ft=row["end_altitude_ft"] or 0.0,
            elevation_change_ft=row["elevation_change_ft"] or 0.0,
            avg_speed_mph=row["avg_speed_mph"] or 0.0,
            max_speed_mph=row["max_speed_mph"] or 0.0,
            integrated_temperature_f=row["integrated_temperature_f"],
            speed_bins=speed_bins,
            is_micro_drive=bool(row["is_micro_drive"]),
            start_odometer_mi=row["start_odometer_mi"],
            end_odometer_mi=row["end_odometer_mi"],
            start_lat=row["start_lat"],
            start_lon=row["start_lon"],
            end_lat=row["end_lat"],
            end_lon=row["end_lon"],
            weather_samples=weather_samples,
            chunks=chunks,
            moving_seconds=row["moving_seconds"],
            stopped_seconds=row["stopped_seconds"],
            stop_count=row["stop_count"],
            climb_ft=row["climb_ft"],
            descent_ft=row["descent_ft"],
            track_max_speed_mph=row["track_max_speed_mph"],
            pct_distance_over_70mph=row["pct_distance_over_70mph"],
            start_range_mi=row["start_range_mi"],
            end_range_mi=row["end_range_mi"],
            drive_modes=normalize_drive_modes(
                json.loads(row["drive_modes_json"] or "[]")
            ),
            trailer=(bool(row["trailer"]) if row["trailer"] is not None else None),
            driver=row["driver"],
        )

    @staticmethod
    def _vampire_row_params(
        vin: str, event: VampireDrainRecord, created_ts: float
    ) -> dict[str, Any]:
        return {
            "vin": vin,
            "start_time": event.start_time,
            "end_time": event.end_time,
            "start_ts": _parse_iso_to_epoch(event.start_time),
            "end_ts": _parse_iso_to_epoch(event.end_time),
            "created_ts": created_ts,
            "idle_hours": event.idle_hours,
            "start_soc": event.start_soc,
            "end_soc": event.end_soc,
            "drain_soc": event.drain_soc,
            "drain_kwh": event.drain_kwh,
            "rate_pct_per_day": event.rate_pct_per_day,
            "avg_watts": event.avg_watts,
            "avg_temp_f": event.avg_temp_f,
            "latitude": event.latitude,
            "longitude": event.longitude,
        }

    @staticmethod
    def _row_to_vampire(row: sqlite3.Row) -> VampireDrainRecord:
        return VampireDrainRecord(
            start_time=row["start_time"],
            end_time=row["end_time"],
            idle_hours=row["idle_hours"],
            start_soc=row["start_soc"],
            end_soc=row["end_soc"],
            drain_soc=row["drain_soc"],
            drain_kwh=row["drain_kwh"],
            rate_pct_per_day=row["rate_pct_per_day"],
            avg_watts=row["avg_watts"],
            avg_temp_f=row["avg_temp_f"],
            latitude=row["latitude"],
            longitude=row["longitude"],
        )

    @staticmethod
    def _dcfc_row_params(
        vin: str, session: ChargingSessionRecord, created_ts: float
    ) -> dict[str, Any]:
        serialized = session.to_dict()
        return {
            "vin": vin,
            "session_id": session.session_id,
            "start_time": session.start_time,
            "end_time": session.end_time,
            "start_ts": _parse_iso_to_epoch(session.start_time),
            "end_ts": _parse_iso_to_epoch(session.end_time),
            "created_ts": created_ts,
            "start_soc": session.start_soc,
            "end_soc": session.end_soc,
            "energy_added_kwh": session.energy_added_kwh,
            "max_power_kw": session.max_power_kw,
            "avg_power_kw": session.avg_power_kw,
            "is_dcfc": int(session.is_dcfc),
            "sample_count": len(session.samples),
            "samples_json": json.dumps(serialized.get("samples", [])),
            "lat": session.lat,
            "lon": session.lon,
            "kind": session.kind,
            "source": session.source,
            "vendor": session.vendor,
            "network": session.network,
            "station_name": session.station_name,
            "station_version": session.station_version,
            "charger_max_kw": session.charger_max_kw,
            "is_home": None if session.is_home is None else int(session.is_home),
            "rivian_txn_id": session.rivian_txn_id,
            "outside_temp_f": session.outside_temp_f,
            "battery_temp_f": session.battery_temp_f,
        }

    @staticmethod
    def _row_to_dcfc(row: sqlite3.Row, hydrate: bool) -> ChargingSessionRecord:
        samples_raw = json.loads(row["samples_json"] or "[]") if hydrate else []
        samples = [
            ChargingSample.from_dict(s) for s in samples_raw if isinstance(s, dict)
        ]
        return ChargingSessionRecord(
            session_id=row["session_id"],
            start_time=row["start_time"],
            end_time=row["end_time"],
            start_soc=row["start_soc"],
            end_soc=row["end_soc"],
            energy_added_kwh=row["energy_added_kwh"],
            max_power_kw=row["max_power_kw"],
            avg_power_kw=row["avg_power_kw"],
            is_dcfc=bool(row["is_dcfc"]),
            kind=row["kind"],
            lat=row["lat"],
            lon=row["lon"],
            source=row["source"],
            vendor=row["vendor"],
            network=row["network"],
            station_name=row["station_name"],
            station_version=row["station_version"],
            charger_max_kw=row["charger_max_kw"],
            is_home=None if row["is_home"] is None else bool(row["is_home"]),
            rivian_txn_id=row["rivian_txn_id"],
            outside_temp_f=row["outside_temp_f"],
            battery_temp_f=row["battery_temp_f"],
            samples=samples,
        )

    # -- meta helpers ---------------------------------------------------------

    def get_meta(self, key: str) -> str | None:
        """Return a value from the ``meta`` key/value table, or None if absent."""
        self._assert_executor_thread()
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM meta WHERE key = ?", (key,)
            ).fetchone()
        return row["value"] if row is not None else None

    def set_meta(self, key: str, value: str) -> None:
        """Set a value in the ``meta`` key/value table."""
        self._assert_executor_thread()
        with self._writing():
            if self.read_only:
                _LOGGER.warning(
                    "Analytics database is read-only; set_meta(%s) skipped",
                    redact_vin(key),
                )
                return
            self._set_meta_locked(key, value)

    def delete_vin(self, vin: str) -> None:
        """Delete every row belonging to a VIN, and its ``<name>:<vin>`` meta keys.

        Covers every table with a ``vin`` column. Places and routes belong to
        no vehicle, so they stay.
        """
        self._assert_executor_thread()
        with self._writing():
            if self.read_only:
                _LOGGER.warning("Analytics database is read-only; delete_vin skipped")
                return
            tables = [
                row["name"]
                for row in self._conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                ).fetchall()
                if any(
                    column["name"] == "vin"
                    for column in self._conn.execute(
                        f'PRAGMA table_info("{row["name"]}")'
                    ).fetchall()
                )
            ]
            with self._transaction():
                for table in tables:
                    self._conn.execute(f'DELETE FROM "{table}" WHERE vin = ?', (vin,))
                self._conn.execute("DELETE FROM meta WHERE key LIKE '%:' || ?", (vin,))

    def delete_meta(self, key: str) -> None:
        """Remove a value from the ``meta`` key/value table."""
        self._assert_executor_thread()
        with self._writing():
            if self.read_only:
                return
            self._conn.execute("DELETE FROM meta WHERE key = ?", (key,))

    def _set_meta_locked(self, key: str, value: str) -> None:
        """Set a meta value; caller must already hold ``self._lock``."""
        self._conn.execute(
            "INSERT INTO meta(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )

    # -- executor-side write API -----------------------------------------------

    def upsert_drives(self, vin: str, records: list[DriveRecord]) -> int:
        """Insert or update drive records for a VIN; return the count of NEW rows."""
        self._assert_executor_thread()
        if not records:
            return 0
        with self._writing():
            if self.read_only:
                _LOGGER.warning(
                    "Analytics database is read-only; upsert_drives skipped"
                )
                return 0
            created_ts = time.time()
            distinct_ids = list({r.drive_id for r in records})
            with self._transaction():
                existing: set[str] = set()
                if distinct_ids:
                    placeholders = ",".join("?" for _ in distinct_ids)
                    cur = self._conn.execute(
                        f"SELECT drive_id FROM drives WHERE vin = ? "
                        f"AND drive_id IN ({placeholders})",
                        [vin, *distinct_ids],
                    )
                    existing = {r["drive_id"] for r in cur.fetchall()}

                new_count = 0
                seen: set[str] = set()
                for record in records:
                    if record.drive_id not in existing and record.drive_id not in seen:
                        new_count += 1
                    seen.add(record.drive_id)
                    self._conn.execute(
                        _UPSERT_DRIVE_SQL,
                        self._drive_row_params(vin, record, created_ts),
                    )
            return new_count

    def insert_vampire_event(self, vin: str, event: VampireDrainRecord) -> None:
        """Insert or update a single vampire drain event."""
        self._assert_executor_thread()
        with self._writing():
            if self.read_only:
                _LOGGER.warning(
                    "Analytics database is read-only; insert_vampire_event skipped"
                )
                return
            created_ts = time.time()
            with self._transaction():
                self._conn.execute(
                    _UPSERT_VAMPIRE_SQL,
                    self._vampire_row_params(vin, event, created_ts),
                )

    def merge_vampire_events(self, vin: str, events: list[VampireDrainRecord]) -> int:
        """Upsert-merge vampire drain events; return the count of NEW rows."""
        self._assert_executor_thread()
        if not events:
            return 0
        with self._writing():
            if self.read_only:
                _LOGGER.warning(
                    "Analytics database is read-only; merge_vampire_events skipped"
                )
                return 0
            created_ts = time.time()
            with self._transaction():
                cur = self._conn.execute(
                    "SELECT start_time, end_time FROM vampire_events WHERE vin = ?",
                    (vin,),
                )
                existing = {(r["start_time"], r["end_time"]) for r in cur.fetchall()}

                new_count = 0
                seen: set[tuple[str, str]] = set()
                for event in events:
                    key = (event.start_time, event.end_time)
                    if key not in existing and key not in seen:
                        new_count += 1
                    seen.add(key)
                    self._conn.execute(
                        _UPSERT_VAMPIRE_SQL,
                        self._vampire_row_params(vin, event, created_ts),
                    )
            return new_count

    def upsert_dcfc_sessions(
        self, vin: str, sessions: list[ChargingSessionRecord]
    ) -> None:
        """Insert or update DC fast charging session records."""
        self._assert_executor_thread()
        if not sessions:
            return
        with self._writing():
            if self.read_only:
                _LOGGER.warning(
                    "Analytics database is read-only; upsert_dcfc_sessions skipped"
                )
                return
            created_ts = time.time()
            with self._transaction():
                for session in sessions:
                    self._conn.execute(
                        _UPSERT_DCFC_SQL,
                        self._dcfc_row_params(vin, session, created_ts),
                    )

    def drive_intervals(self, vin: str) -> list[tuple[float, float, str]]:
        """Return ``(start_ts, end_ts, drive_id)`` for every stored drive, one query.

        Exact (no paging cursor to split drives sharing a start time); used by
        the backfill's overlap check.
        """
        self._assert_executor_thread()
        with self._lock:
            rows = self._conn.execute(
                "SELECT start_ts, duration_seconds, drive_id FROM drives "
                "WHERE vin = ? AND start_ts IS NOT NULL",
                (vin,),
            ).fetchall()
        return [
            (
                r["start_ts"],
                r["start_ts"] + (r["duration_seconds"] or 0.0),
                r["drive_id"],
            )
            for r in rows
        ]

    def vampire_event_intervals(self, vin: str) -> list[tuple[float, float]]:
        """Return every stored idle-drain event's ``(start_ts, end_ts)``."""
        self._assert_executor_thread()
        with self._lock:
            rows = self._conn.execute(
                "SELECT start_ts, end_ts FROM vampire_events WHERE vin = ? "
                "AND COALESCE(start_ts, end_ts) IS NOT NULL",
                (vin,),
            ).fetchall()
        return [
            (
                r["start_ts"] if r["start_ts"] is not None else r["end_ts"],
                r["end_ts"] if r["end_ts"] is not None else r["start_ts"],
            )
            for r in rows
        ]

    def charging_session_intervals(self, vin: str) -> list[tuple[float, float]]:
        """Return every stored session's ``(start_ts, end_ts)``, for backfill dedupe."""
        self._assert_executor_thread()
        with self._lock:
            rows = self._conn.execute(
                "SELECT start_ts, end_ts FROM dcfc_sessions WHERE vin = ? "
                "AND start_ts IS NOT NULL",
                (vin,),
            ).fetchall()
        return [(r["start_ts"], r["end_ts"] or r["start_ts"]) for r in rows]

    def prune(self, vin: str, cutoff_ts: float) -> int:
        """Delete drives/vampire events older than cutoff_ts; return rows removed.

        Rows with both start_ts and end_ts NULL are retained (COALESCE yields NULL,
        and `NULL < cutoff_ts` is neither true nor false in SQL, so the DELETE
        predicate never matches them). DC fast-charge sessions outside the newest 50 have
        their sample curve blanked (not deleted) so session summaries persist.
        """
        self._assert_executor_thread()
        with self._writing():
            if self.read_only:
                _LOGGER.warning("Analytics database is read-only; prune skipped")
                return 0
            with self._transaction():
                d_cur = self._conn.execute(
                    "DELETE FROM drives WHERE vin = ? AND COALESCE(end_ts, start_ts) < ?",
                    (vin, cutoff_ts),
                )
                drives_deleted = d_cur.rowcount or 0
                v_cur = self._conn.execute(
                    "DELETE FROM vampire_events WHERE vin = ? "
                    "AND COALESCE(end_ts, start_ts) < ?",
                    (vin, cutoff_ts),
                )
                vampire_deleted = v_cur.rowcount or 0
                self._conn.execute(
                    """
                    UPDATE dcfc_sessions SET samples_json = '[]', sample_count = 0
                     WHERE vin = ? AND kind = 'dc' AND id NOT IN (
                        SELECT id FROM dcfc_sessions WHERE vin = ? AND kind = 'dc'
                         ORDER BY sort_ts DESC, id DESC LIMIT ?
                     )
                    """,
                    (vin, vin, DCFC_CACHE_LIMIT),
                )
                self._conn.execute(
                    """
                    DELETE FROM drive_tracks WHERE vin = ? AND NOT EXISTS (
                        SELECT 1 FROM drives d
                         WHERE d.vin = drive_tracks.vin AND d.drive_id = drive_tracks.drive_id
                    )
                    """,
                    (vin,),
                )
                self._conn.execute(
                    """
                    DELETE FROM track_fills WHERE vin = ? AND NOT EXISTS (
                        SELECT 1 FROM drive_tracks t
                         WHERE t.vin = track_fills.vin AND t.drive_id = track_fills.drive_id
                    )
                    """,
                    (vin,),
                )
            self._incremental_vacuum()
        return drives_deleted + vampire_deleted

    # -- executor-side read API -------------------------------------------------

    def window_stats(
        self,
        vin: str,
        days: int | None,
        now_ts: float,
        micro_count: int | None = None,
    ) -> AggregatedDriveStats:
        """Compute aggregated drive stats over a rolling window (None = all-time)."""
        self._assert_executor_thread()
        with self._lock:
            row = self._conn.execute(
                """
                SELECT COUNT(*) AS drive_count,
                       COALESCE(SUM(distance_miles),0) AS total_miles,
                       COALESCE(SUM(energy_kwh),0)     AS total_kwh,
                       COALESCE(SUM(duration_seconds),0) AS total_duration
                  FROM drives
                 WHERE vin = :vin AND is_micro_drive = 0 AND distance_miles >= :threshold
                   AND (:days IS NULL OR (sort_ts IS NOT NULL
                        AND sort_ts >= :now_ts - :days * :seconds_per_day
                        AND sort_ts <= :now_ts))
                """,
                {
                    "vin": vin,
                    "threshold": MICRO_DRIVE_THRESHOLD_MILES,
                    "days": days,
                    "now_ts": now_ts,
                    "seconds_per_day": SECONDS_PER_DAY,
                },
            ).fetchone()
            # Intentional: total_micro_drives is an ALL-TIME count injected into
            # every window, reproducing the legacy in-memory implementation's
            # behavior (it counted over the whole store, not the window slice).
            if micro_count is None:
                micro_count = self._micro_drive_count(vin)
        return self._build_stats(row, micro_count)

    def _micro_drive_count(self, vin: str) -> int:
        """Return the all-time micro-drive count; caller must hold ``self._lock``."""
        return self._conn.execute(
            "SELECT COUNT(*) AS c FROM drives WHERE vin = ? AND is_micro_drive = 1",
            (vin,),
        ).fetchone()["c"]

    @staticmethod
    def _build_stats(row: sqlite3.Row, micro_count: int) -> AggregatedDriveStats:
        total_miles = float(row["total_miles"] or 0.0)
        total_kwh = float(row["total_kwh"] or 0.0)
        total_duration = float(row["total_duration"] or 0.0)
        drive_count = int(row["drive_count"] or 0)

        efficiency = total_miles / total_kwh if total_kwh > 0.0 else 0.0
        mpge = efficiency * MPGE_FACTOR
        avg_distance = total_miles / drive_count if drive_count > 0 else 0.0

        return AggregatedDriveStats(
            total_miles=round(total_miles, 2),
            total_kwh=round(total_kwh, 2),
            efficiency_mi_kwh=round(efficiency, 2),
            mpge=round(mpge, 2),
            drive_count=drive_count,
            total_duration_seconds=round(total_duration, 1),
            avg_distance_miles=round(avg_distance, 2),
            total_micro_drives=micro_count,
        )

    def build_cache(self, vin: str, now_ts: float) -> HotCache:
        """Build a fresh HotCache snapshot for a VIN from SQLite."""
        self._assert_executor_thread()
        with self._lock:
            # The micro count is all-time in every window, so count it once
            micro_count = self._micro_drive_count(vin)
            stats_30d = self.window_stats(vin, 30, now_ts, micro_count)
            stats_90d = self.window_stats(vin, 90, now_ts, micro_count)
            stats_365d = self.window_stats(vin, 365, now_ts, micro_count)
            stats_all_time = self.window_stats(vin, None, now_ts, micro_count)

            last_row = self._conn.execute(
                # id DESC breaks ties between drives sharing a timestamp, so
                # "most recent" is stable across cache rebuilds.
                "SELECT * FROM drives WHERE vin = ? "
                "ORDER BY sort_ts DESC, created_ts DESC, id DESC LIMIT 1",
                (vin,),
            ).fetchone()
            last_drive = (
                self._row_to_drive(last_row, hydrate=True) if last_row else None
            )

            cutoff = now_ts - DRIVE_CACHE_WINDOW_DAYS * SECONDS_PER_DAY
            drive_rows = self._conn.execute(
                """
                SELECT * FROM drives
                 WHERE vin = ? AND is_micro_drive = 0
                   AND sort_ts IS NOT NULL AND sort_ts >= ? AND sort_ts <= ?
                 ORDER BY sort_ts DESC, created_ts DESC, id DESC LIMIT ?
                """,
                (vin, cutoff, now_ts, DRIVE_CACHE_LIMIT),
            ).fetchall()
            recent_drives = [
                self._row_to_drive(r, hydrate=idx < DRIVE_HYDRATE_LIMIT)
                for idx, r in enumerate(drive_rows)
            ]
            recent_drives.reverse()  # ascending time order for entities/charts

            vampire_rows = self._conn.execute(
                """
                SELECT * FROM vampire_events
                 WHERE vin = ? AND sort_ts IS NOT NULL AND sort_ts >= ? AND sort_ts <= ?
                 ORDER BY sort_ts DESC, id DESC LIMIT ?
                """,
                (vin, cutoff, now_ts, VAMPIRE_CACHE_LIMIT),
            ).fetchall()
            recent_vampire_events = [
                self._row_to_vampire(r) for r in reversed(vampire_rows)
            ]

            dcfc_rows = self._conn.execute(
                "SELECT * FROM dcfc_sessions WHERE vin = ? AND kind = 'dc' "
                "ORDER BY sort_ts DESC, id DESC LIMIT ?",
                (vin, DCFC_CACHE_LIMIT),
            ).fetchall()
            dcfc_sessions = [
                self._row_to_dcfc(r, hydrate=idx < DCFC_SAMPLE_HYDRATE_LIMIT)
                for idx, r in enumerate(dcfc_rows)
            ]
            dcfc_sessions.reverse()  # ascending, matching legacy FIFO-capped ordering

            # Summed over every retained drive (the whole storage window), not the
            # 90-day chart window: this is the vehicle's overall speed profile.
            bin_rows = self._conn.execute(
                """
                SELECT je.key AS bin,
                       COALESCE(SUM(json_extract(je.value, '$.miles')), 0) AS miles,
                       COALESCE(SUM(json_extract(je.value, '$.seconds')), 0) AS seconds
                  FROM drives, json_each(drives.speed_bins_json) AS je
                 WHERE drives.vin = ? AND drives.is_micro_drive = 0
                   AND drives.distance_miles >= ?
                 GROUP BY je.key
                """,
                (vin, MICRO_DRIVE_THRESHOLD_MILES),
            ).fetchall()
            found = {r["bin"]: r for r in bin_rows}
            speed_bin_totals = {
                b: {
                    "miles": round(found[b]["miles"], 2) if b in found else 0.0,
                    "seconds": round(found[b]["seconds"], 0) if b in found else 0.0,
                }
                for b in STANDARD_SPEED_BINS
            }

        return HotCache(
            stats_30d=stats_30d,
            stats_90d=stats_90d,
            stats_365d=stats_365d,
            stats_all_time=stats_all_time,
            last_drive=last_drive,
            recent_drives=recent_drives,
            recent_vampire_events=recent_vampire_events,
            dcfc_sessions=dcfc_sessions,
            speed_bin_totals=speed_bin_totals,
            drive_count=stats_all_time.drive_count,
            revision=0,  # caller (DriveStore) stamps its own monotonic revision
            generated_at=now_ts,
        )

    # -- GPS drive tracks -----------------------------------------------------

    def _track_sort_ts(
        self, vin: str, drive_id: str, track: DriveTrack
    ) -> float | None:
        """Return the sort_ts a track row should use: caller must hold ``self._lock``.

        Matches the parent drive's COALESCE(start_ts, end_ts) if a drive row
        exists, else falls back to the track's first point timestamp.
        """
        row = self._conn.execute(
            "SELECT sort_ts FROM drives WHERE vin = ? AND drive_id = ?",
            (vin, drive_id),
        ).fetchone()
        if row is not None:
            return row["sort_ts"]
        return track.points[0].t if track.points else None

    def _upsert_track_locked(
        self, vin: str, drive_id: str, track: DriveTrack, source: str, now_ts: float
    ) -> bool:
        """Upsert one track row inside an already-open transaction.

        Caller must hold ``self._lock`` and have an active ``BEGIN``. Tracks
        with fewer than 2 points are skipped. A 'backfill' track never
        replaces an existing 'live' track. Returns True if the row was
        written.
        """
        if len(track) < 2:
            return False
        existing = self._conn.execute(
            "SELECT source FROM drive_tracks WHERE vin = ? AND drive_id = ?",
            (vin, drive_id),
        ).fetchone()
        if (
            existing is not None
            and existing["source"] == "live"
            and source == "backfill"
        ):
            return False

        bbox = track.bbox()
        params = {
            "vin": vin,
            "drive_id": drive_id,
            "sort_ts": self._track_sort_ts(vin, drive_id, track),
            "point_count": len(track),
            "min_lat": bbox[0] if bbox else None,
            "min_lon": bbox[1] if bbox else None,
            "max_lat": bbox[2] if bbox else None,
            "max_lon": bbox[3] if bbox else None,
            "source": source,
            "detail": "full",
            "track_json": track.encode(),
            "preview_json": track.preview(TRACK_PREVIEW_MAX_POINTS).encode(),
            "created_ts": now_ts,
            "updated_ts": now_ts,
        }
        self._conn.execute(_UPSERT_TRACK_SQL, params)
        # A replaced route invalidates any prior gap-fill attempts against it
        # (different points, different gaps); gaps_scanned=0 above means it
        # will be rescanned and refilled from scratch.
        self._conn.execute(
            "DELETE FROM track_fills WHERE vin = ? AND drive_id = ?",
            (vin, drive_id),
        )
        return True

    def upsert_tracks(
        self, vin: str, items: list[tuple[str, DriveTrack]], source: str = "live"
    ) -> int:
        """Insert or update GPS tracks for a batch of drives; return count written."""
        self._assert_executor_thread()
        if not items:
            return 0
        with self._writing():
            if self.read_only:
                _LOGGER.warning(
                    "Analytics database is read-only; upsert_tracks skipped"
                )
                return 0
            now_ts = time.time()
            written = 0
            with self._transaction():
                for drive_id, track in items:
                    if self._upsert_track_locked(vin, drive_id, track, source, now_ts):
                        written += 1
            return written

    def finalize_drive(
        self, vin: str, record: DriveRecord, track: DriveTrack | None
    ) -> bool:
        """Upsert a completed drive and its track, and clear the live checkpoint.

        Runs as one transaction: the drive upsert, the track upsert (if the
        track has at least 2 points, written as source='live'), and clearing
        this VIN's active_drive/active_track_chunks rows all succeed or all
        roll back together. Returns True if the drive row is new.
        """
        self._assert_executor_thread()
        with self._writing():
            if self.read_only:
                _LOGGER.warning(
                    "Analytics database is read-only; finalize_drive skipped"
                )
                return False
            created_ts = time.time()
            with self._transaction():
                existing = self._conn.execute(
                    "SELECT 1 FROM drives WHERE vin = ? AND drive_id = ?",
                    (vin, record.drive_id),
                ).fetchone()
                is_new = existing is None
                self._conn.execute(
                    _UPSERT_DRIVE_SQL,
                    self._drive_row_params(vin, record, created_ts),
                )
                if track is not None:
                    self._upsert_track_locked(
                        vin, record.drive_id, track, "live", created_ts
                    )
                self._conn.execute("DELETE FROM active_drive WHERE vin = ?", (vin,))
                self._conn.execute(
                    "DELETE FROM active_track_chunks WHERE vin = ?", (vin,)
                )
            return is_new

    def get_track(self, vin: str, drive_id: str) -> DriveTrack | None:
        """Return the full-detail (or thinned) GPS track for one drive, if any."""
        self._assert_executor_thread()
        with self._lock:
            row = self._conn.execute(
                "SELECT track_json FROM drive_tracks WHERE vin = ? AND drive_id = ?",
                (vin, drive_id),
            ).fetchone()
        return DriveTrack.decode(row["track_json"]) if row is not None else None

    @staticmethod
    def _row_to_drive_summary(row: sqlite3.Row) -> dict[str, Any]:
        """Build the DRIVE_SUMMARY dict (plus ``sort_ts``) from a joined drive row."""
        temp_f = row["integrated_temperature_f"]
        start_range_mi = row["start_range_mi"]
        end_range_mi = row["end_range_mi"]
        range_used_mi = (
            round(start_range_mi - end_range_mi, 1)
            if start_range_mi is not None and end_range_mi is not None
            else None
        )
        return {
            "drive_id": row["drive_id"],
            "start_time": row["start_time"],
            "end_time": row["end_time"],
            "start_ts": row["start_ts"],
            "end_ts": row["end_ts"],
            "distance_miles": round(row["distance_miles"] or 0.0, 2),
            "duration_seconds": row["duration_seconds"],
            "energy_kwh": row["energy_kwh"],
            "efficiency_mi_kwh": round(row["efficiency_mi_kwh"] or 0.0, 2),
            "mpge": round(row["mpge"] or 0.0, 1),
            "avg_speed_mph": row["avg_speed_mph"],
            "max_speed_mph": row["max_speed_mph"],
            "temp_f": round(temp_f, 1) if temp_f is not None else None,
            "elevation_change_ft": row["elevation_change_ft"],
            "start_soc": row["start_soc"],
            "end_soc": row["end_soc"],
            "is_micro_drive": bool(row["is_micro_drive"]),
            "start_lat": row["start_lat"],
            "start_lon": row["start_lon"],
            "end_lat": row["end_lat"],
            "end_lon": row["end_lon"],
            "has_track": row["track_source"] is not None,
            "track_source": row["track_source"],
            "track_detail": row["track_detail"],
            "point_count": row["track_point_count"] or 0,
            "sort_ts": row["sort_ts"],
            "moving_seconds": row["moving_seconds"],
            "stopped_seconds": row["stopped_seconds"],
            "stop_count": row["stop_count"],
            "climb_ft": row["climb_ft"],
            "descent_ft": row["descent_ft"],
            "track_max_speed_mph": row["track_max_speed_mph"],
            "pct_distance_over_70mph": row["pct_distance_over_70mph"],
            "start_range_mi": start_range_mi,
            "end_range_mi": end_range_mi,
            "range_used_mi": range_used_mi,
            "drive_modes": normalize_drive_modes(
                json.loads(row["drive_modes_json"] or "[]")
            ),
            "trailer": (bool(row["trailer"]) if row["trailer"] is not None else None),
            "driver": row["driver"],
        }

    def list_drives(
        self,
        vin: str,
        before_ts: float | None = None,
        limit: int = 50,
        include_micro: bool = False,
    ) -> list[dict[str, Any]]:
        """Return a page of drive summaries, newest first, LEFT JOINed with tracks."""
        self._assert_executor_thread()
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT d.*, t.source AS track_source, t.detail AS track_detail,
                       t.point_count AS track_point_count
                  FROM drives d
                  LEFT JOIN drive_tracks t
                    ON t.vin = d.vin AND t.drive_id = d.drive_id
                 WHERE d.vin = :vin
                   AND (:include_micro OR d.is_micro_drive = 0)
                   AND (:before_ts IS NULL
                        OR (d.sort_ts IS NOT NULL AND d.sort_ts < :before_ts))
                 ORDER BY d.sort_ts DESC, d.created_ts DESC, d.id DESC
                 LIMIT :limit
                """,
                {
                    "vin": vin,
                    "include_micro": include_micro,
                    "before_ts": before_ts,
                    "limit": limit,
                },
            ).fetchall()
        return [self._row_to_drive_summary(r) for r in rows]

    def get_track_previews(
        self, vin: str, drive_ids: list[str]
    ) -> dict[str, dict[str, list]]:
        """Return {drive_id: {"lat": [...], "lon": [...]}} from stored previews."""
        self._assert_executor_thread()
        if not drive_ids:
            return {}
        with self._lock:
            placeholders = ",".join("?" for _ in drive_ids)
            rows = self._conn.execute(
                f"SELECT drive_id, preview_json FROM drive_tracks "
                f"WHERE vin = ? AND drive_id IN ({placeholders})",
                [vin, *drive_ids],
            ).fetchall()
        result: dict[str, dict[str, list]] = {}
        for row in rows:
            preview = DriveTrack.decode(row["preview_json"])
            result[row["drive_id"]] = {
                "lat": [p.lat for p in preview.points],
                "lon": [p.lon for p in preview.points],
            }
        return result

    def get_drive_detail(self, vin: str, drive_id: str) -> dict[str, Any] | None:
        """Return the full drive detail payload (summary + speed bins/chunks + track)."""
        self._assert_executor_thread()
        with self._lock:
            row = self._conn.execute(
                """
                SELECT d.*, t.source AS track_source, t.detail AS track_detail,
                       t.point_count AS track_point_count, t.track_json AS track_json
                  FROM drives d
                  LEFT JOIN drive_tracks t
                    ON t.vin = d.vin AND t.drive_id = d.drive_id
                 WHERE d.vin = ? AND d.drive_id = ?
                """,
                (vin, drive_id),
            ).fetchone()
        if row is None:
            return None
        summary = self._row_to_drive_summary(row)
        record = self._row_to_drive(row, hydrate=True)
        summary["speed_bins"] = {
            k: {"miles": v.miles, "seconds": v.seconds}
            for k, v in record.speed_bins.items()
        }
        summary["chunks"] = [c.to_dict() for c in record.chunks]
        track_payload = (
            DriveTrack.decode(row["track_json"]).to_payload()
            if row["track_json"] is not None
            else None
        )
        return {"drive": summary, "track": track_payload}

    def drives_missing_tracks(
        self, vin: str, since_ts: float
    ) -> list[tuple[str, float, float]]:
        """Return (drive_id, start_ts, end_ts) for trackless drives, oldest first."""
        self._assert_executor_thread()
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT d.drive_id, d.start_ts, d.end_ts
                  FROM drives d
                 WHERE d.vin = ? AND d.sort_ts IS NOT NULL AND d.sort_ts >= ?
                   AND d.start_ts IS NOT NULL AND d.end_ts IS NOT NULL
                   AND NOT EXISTS (
                        SELECT 1 FROM drive_tracks t
                         WHERE t.vin = d.vin AND t.drive_id = d.drive_id
                   )
                 ORDER BY d.sort_ts ASC
                """,
                (vin, since_ts),
            ).fetchall()
        return [(r["drive_id"], r["start_ts"], r["end_ts"]) for r in rows]

    # -- live-drive checkpoint --------------------------------------------------

    def save_active_checkpoint(
        self,
        vin: str,
        drive_id: str,
        state: dict[str, Any],
        new_points: DriveTrack | None,
        seq: int,
    ) -> None:
        """Persist live drive-tracker state and (optionally) a new track chunk.

        If this VIN already holds a checkpoint for a *different* drive_id,
        that other drive's chunks are deleted first (a drive can only have
        one in-progress checkpoint at a time).
        """
        self._assert_executor_thread()
        with self._writing():
            if self.read_only:
                _LOGGER.warning(
                    "Analytics database is read-only; save_active_checkpoint skipped"
                )
                return
            now_ts = time.time()
            state_json = json.dumps(state)
            with self._transaction():
                existing = self._conn.execute(
                    "SELECT drive_id FROM active_drive WHERE vin = ?", (vin,)
                ).fetchone()
                if existing is not None and existing["drive_id"] != drive_id:
                    self._conn.execute(
                        "DELETE FROM active_track_chunks WHERE vin = ? AND drive_id = ?",
                        (vin, existing["drive_id"]),
                    )
                self._conn.execute(
                    "INSERT INTO active_drive(vin, drive_id, state_json, updated_ts) "
                    "VALUES(?, ?, ?, ?) ON CONFLICT(vin) DO UPDATE SET "
                    "drive_id=excluded.drive_id, state_json=excluded.state_json, "
                    "updated_ts=excluded.updated_ts",
                    (vin, drive_id, state_json, now_ts),
                )
                if new_points is not None and len(new_points) > 0:
                    self._conn.execute(
                        "INSERT INTO active_track_chunks(vin, drive_id, seq, points_json) "
                        "VALUES(?, ?, ?, ?) ON CONFLICT(vin, drive_id, seq) "
                        "DO UPDATE SET points_json=excluded.points_json",
                        (vin, drive_id, seq, new_points.to_points_json()),
                    )

    def load_active_checkpoint(self, vin: str) -> ActiveCheckpoint | None:
        """Return the in-progress drive checkpoint for a VIN, or None."""
        self._assert_executor_thread()
        with self._lock:
            row = self._conn.execute(
                "SELECT drive_id, state_json, updated_ts FROM active_drive WHERE vin = ?",
                (vin,),
            ).fetchone()
            if row is None:
                return None
            chunk_rows = self._conn.execute(
                "SELECT seq, points_json FROM active_track_chunks "
                "WHERE vin = ? AND drive_id = ? ORDER BY seq ASC",
                (vin, row["drive_id"]),
            ).fetchall()

        track = DriveTrack()
        next_seq = 0
        for chunk_row in chunk_rows:
            chunk_track = DriveTrack.from_points_json(chunk_row["points_json"])
            track.extend(chunk_track.points)
            next_seq = max(next_seq, chunk_row["seq"] + 1)

        return ActiveCheckpoint(
            drive_id=row["drive_id"],
            state=json.loads(row["state_json"]),
            track=track,
            next_seq=next_seq,
            updated_ts=row["updated_ts"],
        )

    def clear_active_checkpoint(self, vin: str, drive_id: str | None = None) -> None:
        """Delete the in-progress drive checkpoint (state + chunks) for a VIN.

        With ``drive_id``, only a checkpoint of that drive is deleted, so a
        late clear can't remove one another drive has written since.
        """
        self._assert_executor_thread()
        with self._writing():
            if self.read_only:
                _LOGGER.warning(
                    "Analytics database is read-only; clear_active_checkpoint skipped"
                )
                return
            with self._transaction():
                if drive_id is None:
                    where, params = "vin = ?", (vin,)
                else:
                    where, params = "vin = ? AND drive_id = ?", (vin, drive_id)
                self._conn.execute(f"DELETE FROM active_drive WHERE {where}", params)
                self._conn.execute(
                    f"DELETE FROM active_track_chunks WHERE {where}", params
                )

    # -- track retention/thinning -------------------------------------------------

    def prune_tracks(
        self,
        vin: str,
        delete_before_ts: float | None,
        thin_before_ts: float | None,
        thin_tolerance_m: float = 10.0,
    ) -> dict[str, int]:
        """Delete old tracks and/or thin (simplify) tracks past a separate cutoff.

        Either cutoff may be None to skip that step. Thinning processes rows
        in batches of ``TRACK_THIN_BATCH_SIZE`` so memory stays bounded on
        large histories, and only touches rows still at detail='full', so
        re-running it is a no-op once every eligible row has been thinned.
        """
        self._assert_executor_thread()
        if self.read_only:
            _LOGGER.warning("Analytics database is read-only; prune_tracks skipped")
            return {"deleted": 0, "thinned": 0}
        deleted = 0
        thinned = 0
        if delete_before_ts is not None:
            with self._writing(), self._transaction():
                cur = self._conn.execute(
                    "DELETE FROM drive_tracks WHERE vin = ? "
                    "AND sort_ts IS NOT NULL AND sort_ts < ?",
                    (vin, delete_before_ts),
                )
                deleted = cur.rowcount or 0
                self._conn.execute(
                    """
                    DELETE FROM track_fills WHERE vin = ? AND NOT EXISTS (
                        SELECT 1 FROM drive_tracks t
                         WHERE t.vin = track_fills.vin AND t.drive_id = track_fills.drive_id
                    )
                    """,
                    (vin,),
                )

        # Lock and commit per batch: every DB call serializes on self._lock,
        # so holding it across a first-time thinning of a long history would
        # block drive saves and checkpoints for the whole run.
        while thin_before_ts is not None:
            with self._writing(), self._transaction():
                batch = self._thin_track_batch_locked(
                    vin, thin_before_ts, thin_tolerance_m
                )
            if batch is None:
                break
            thinned += batch
        with self._writing():
            self._incremental_vacuum()
        return {"deleted": deleted, "thinned": thinned}

    def _thin_track_batch_locked(
        self, vin: str, thin_before_ts: float, thin_tolerance_m: float
    ) -> int | None:
        """Thin one batch of full-detail tracks; None when none are left.

        Caller must hold ``self._lock`` inside an open transaction.
        """
        rows = self._conn.execute(
            "SELECT id, track_json FROM drive_tracks "
            "WHERE vin = ? AND detail = 'full' "
            "AND sort_ts IS NOT NULL AND sort_ts < ? "
            "LIMIT ?",
            (vin, thin_before_ts, TRACK_THIN_BATCH_SIZE),
        ).fetchall()
        if not rows:
            return None
        now_ts = time.time()
        thinned = 0
        for row in rows:
            try:
                track = DriveTrack.decode(row["track_json"])
            except ValueError as err:
                # Unreadable row: drop it, or it would be re-selected (and
                # fail) on every batch and every daily run.
                _LOGGER.warning(
                    "Deleting unreadable GPS track row %s for VIN %s: %s",
                    row["id"],
                    redact_vin(vin),
                    err,
                )
                self._conn.execute(
                    "DELETE FROM drive_tracks WHERE id = ?", (row["id"],)
                )
                continue
            thin_track = track.simplify(thin_tolerance_m)
            bbox = thin_track.bbox()
            self._conn.execute(
                "UPDATE drive_tracks SET track_json = ?, "
                "preview_json = ?, point_count = ?, min_lat = ?, "
                "min_lon = ?, max_lat = ?, max_lon = ?, "
                "detail = 'thinned', updated_ts = ? WHERE id = ?",
                (
                    thin_track.encode(),
                    thin_track.preview(TRACK_PREVIEW_MAX_POINTS).encode(),
                    len(thin_track),
                    bbox[0] if bbox else None,
                    bbox[1] if bbox else None,
                    bbox[2] if bbox else None,
                    bbox[3] if bbox else None,
                    now_ts,
                    row["id"],
                ),
            )
            thinned += 1
        return thinned

    def recompute_drive_stats(self, vin: str) -> dict[str, int]:
        """Recompute track-derived summary-stat columns for every drive with a track.

        Batches like ``prune_tracks``/``_thin_track_batch_locked``: each batch
        selects rows (drive id and its stored track) under ``self._lock``, computes
        ``compute_track_stats`` outside the lock (pure CPU, no I/O), then
        writes the batch's updates in one transaction. Only the track-derived
        columns are touched -- live-only vehicle-context columns (range,
        drive modes, trailer, driver) are never modified here. Returns
        ``{"updated": <count>}``.
        """
        self._assert_executor_thread()
        if self.read_only:
            _LOGGER.warning(
                "Analytics database is read-only; recompute_drive_stats skipped"
            )
            return {"updated": 0}

        updated = 0
        after_id = 0
        while True:
            with self._writing():
                rows = self._conn.execute(
                    """
                    SELECT d.id AS did, t.track_json AS track_json
                      FROM drives d
                      JOIN drive_tracks t ON t.vin = d.vin AND t.drive_id = d.drive_id
                     WHERE d.vin = ? AND d.id > ?
                     ORDER BY d.id ASC LIMIT ?
                    """,
                    (vin, after_id, RECOMPUTE_STATS_BATCH_SIZE),
                ).fetchall()
            if not rows:
                break

            computed: list[tuple[int, Any]] = []
            for row in rows:
                after_id = max(after_id, row["did"])
                try:
                    track = DriveTrack.decode(row["track_json"])
                except ValueError as err:
                    _LOGGER.warning(
                        "Skipping unreadable GPS track for drive id %d (VIN %s) "
                        "during stats recompute: %s",
                        row["did"],
                        redact_vin(vin),
                        err,
                    )
                    continue
                computed.append((row["did"], compute_track_stats(track)))

            if computed:
                with self._writing(), self._transaction():
                    for did, stats in computed:
                        self._conn.execute(
                            """
                            UPDATE drives SET
                              moving_seconds = ?, stopped_seconds = ?, stop_count = ?,
                              climb_ft = ?, descent_ft = ?, track_max_speed_mph = ?,
                              pct_distance_over_70mph = ?
                             WHERE id = ?
                            """,
                            (
                                stats.moving_seconds,
                                stats.stopped_seconds,
                                stats.stop_count,
                                (
                                    round(stats.climb_m * _METERS_TO_FEET, 1)
                                    if stats.climb_m is not None
                                    else None
                                ),
                                (
                                    round(stats.descent_m * _METERS_TO_FEET, 1)
                                    if stats.descent_m is not None
                                    else None
                                ),
                                (
                                    round(stats.max_speed_mps * _MPS_TO_MPH, 1)
                                    if stats.max_speed_mps is not None
                                    else None
                                ),
                                stats.pct_distance_over_70mph,
                                did,
                            ),
                        )
                    updated += len(computed)

        with self._writing(), self._transaction():
            self._set_meta_locked(
                self._drive_stats_meta_key(vin), str(DRIVE_STATS_VERSION)
            )
        return {"updated": updated}

    @staticmethod
    def _drive_stats_meta_key(vin: str) -> str:
        """Meta key recording the stats definitions a VIN's drives were computed with."""
        return f"drive_stats_version:{vin}"

    def has_unrecomputed_drive_stats(self, vin: str) -> bool:
        """Return True until this VIN's stats were recomputed with the current definitions.

        True right after the v6 schema migration (or a DRIVE_STATS_VERSION
        bump), before the one-time background recompute has run; False once
        it has. Recorded in ``meta`` rather than inferred from NULL columns, so
        a drive whose route can't be read never triggers a recompute of the
        whole history on every restart.
        """
        return self.get_meta(self._drive_stats_meta_key(vin)) != str(
            DRIVE_STATS_VERSION
        )

    def storage_stats(self, vin: str) -> dict[str, Any]:
        """Return drive/track row counts and byte sizes for diagnostics."""
        self._assert_executor_thread()
        with self._lock:
            drive_count = self._conn.execute(
                "SELECT COUNT(*) AS c FROM drives WHERE vin = ?", (vin,)
            ).fetchone()["c"]
            track_row = self._conn.execute(
                """
                SELECT COUNT(*) AS c,
                       SUM(CASE WHEN detail = 'full' THEN 1 ELSE 0 END) AS full_c,
                       SUM(CASE WHEN detail = 'thinned' THEN 1 ELSE 0 END) AS thinned_c,
                       COALESCE(SUM(length(track_json) + length(preview_json)), 0)
                           AS track_bytes
                  FROM drive_tracks WHERE vin = ?
                """,
                (vin,),
            ).fetchone()

        db_bytes = 0
        try:
            db_bytes = os.path.getsize(self.db_path)
            wal_path = f"{self.db_path}-wal"
            if os.path.exists(wal_path):
                db_bytes += os.path.getsize(wal_path)
        except OSError:
            db_bytes = 0

        return {
            "drive_count": drive_count,
            "track_count": track_row["c"] or 0,
            "full_count": track_row["full_c"] or 0,
            "thinned_count": track_row["thinned_c"] or 0,
            "track_bytes": track_row["track_bytes"] or 0,
            "db_bytes": db_bytes,
        }

    def series_window(
        self, vin: str, days: int, now_ts: float
    ) -> tuple[list[DriveRecord], list[VampireDrainRecord]]:
        """Return non-micro drives and vampire events over an arbitrary window, ascending."""
        self._assert_executor_thread()
        cutoff = now_ts - days * SECONDS_PER_DAY
        with self._lock:
            drive_rows = self._conn.execute(
                """
                SELECT * FROM drives
                 WHERE vin = ? AND is_micro_drive = 0
                   AND sort_ts IS NOT NULL AND sort_ts >= ? AND sort_ts <= ?
                 ORDER BY sort_ts DESC, created_ts DESC, id DESC LIMIT ?
                """,
                (vin, cutoff, now_ts, SERIES_WINDOW_ROW_CAP),
            ).fetchall()
            drives = [
                self._row_to_drive(r, hydrate=idx < DRIVE_HYDRATE_LIMIT)
                for idx, r in enumerate(drive_rows)
            ]
            drives.reverse()

            vampire_rows = self._conn.execute(
                """
                SELECT * FROM vampire_events
                 WHERE vin = ? AND sort_ts IS NOT NULL AND sort_ts >= ? AND sort_ts <= ?
                 ORDER BY sort_ts DESC, id DESC LIMIT ?
                """,
                (vin, cutoff, now_ts, SERIES_WINDOW_ROW_CAP),
            ).fetchall()
            vampire_events = [self._row_to_vampire(r) for r in reversed(vampire_rows)]

        return drives, vampire_events

    def drives_since(
        self, vin: str, from_ts: float, now_ts: float
    ) -> list[DriveRecord]:
        """Return every drive (any distance, unhydrated) with sort_ts in [from_ts, now_ts].

        Used by the long-term-statistics rewrite after a delete or a backfill.
        Unlike ``series_window()``/``build_cache()`` this is uncapped (at most
        a backfill's year of unhydrated rows) and includes micro-drives, so
        bucketing exactly matches the per-hour totals the statistics
        import writes.
        """
        self._assert_executor_thread()
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM drives
                 WHERE vin = ? AND sort_ts IS NOT NULL
                   AND sort_ts >= ? AND sort_ts <= ?
                 ORDER BY sort_ts ASC, created_ts ASC, id ASC
                """,
                (vin, from_ts, now_ts),
            ).fetchall()
        return [self._row_to_drive(r, hydrate=False) for r in rows]

    # -- vehicle picture --------------------------------------------------------

    def get_vehicle_picture(self, vin: str) -> VehiclePicture | None:
        """Return the saved picture (or failed-fetch record) for a VIN, if any."""
        self._assert_executor_thread()
        with self._lock:
            row = self._conn.execute(
                "SELECT status, content_type, image, source_url, options_json, "
                "fetched_ts FROM vehicle_pictures WHERE vin = ?",
                (vin,),
            ).fetchone()
        if row is None:
            return None
        return VehiclePicture(
            status=row["status"],
            content_type=row["content_type"],
            image=bytes(row["image"]) if row["image"] is not None else None,
            source_url=row["source_url"],
            options=json.loads(row["options_json"] or "[]"),
            fetched_ts=row["fetched_ts"],
        )

    def save_vehicle_picture(self, vin: str, picture: VehiclePicture) -> bool:
        """Insert or replace a VIN's picture record; False if it wasn't saved."""
        self._assert_executor_thread()
        with self._writing():
            if self.read_only:
                _LOGGER.warning(
                    "Analytics database is read-only; save_vehicle_picture skipped"
                )
                return False
            with self._transaction():
                self._conn.execute(
                    "INSERT INTO vehicle_pictures(vin, status, content_type, image, "
                    "source_url, options_json, fetched_ts) VALUES(?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(vin) DO UPDATE SET status=excluded.status, "
                    "content_type=excluded.content_type, image=excluded.image, "
                    "source_url=excluded.source_url, "
                    "options_json=excluded.options_json, "
                    "fetched_ts=excluded.fetched_ts",
                    (
                        vin,
                        picture.status,
                        picture.content_type,
                        picture.image,
                        picture.source_url,
                        json.dumps(picture.options),
                        picture.fetched_ts,
                    ),
                )
        return True
