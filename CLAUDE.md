# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

This is an unofficial Home Assistant custom integration for Rivian vehicles. It uses the `rivian-python-client` library to communicate with Rivian's cloud API via GraphQL subscriptions and REST endpoints.

## Development Commands

### Setup (in devcontainer or local)

```bash
pip install -r requirements.txt
pre-commit install
```

### Linting

```bash
ruff check custom_components/
ruff format custom_components/
```

### Running Home Assistant for Testing

Use VS Code devcontainer (recommended) - opens at port 8123. The devcontainer automatically:

- Installs dependencies via `.devcontainer/setup`
- Creates `config/` directory for HA configuration
- Configures debug logging for `custom_components.rivian`

To work on `rivian-python-client` at the same time, use the second container, `.devcontainer/local-client/`. It mounts `../rivian-python-client` and installs it in editable mode, labelled with the manifest's pinned version so HA doesn't reinstall it from PyPI (`.devcontainer/use-local-client`). `.devcontainer/local-client/rivian.code-workspace` opens both repos in one window inside that container.

## Architecture

### Core Components

**Entry Point (`__init__.py`):**

- Sets up coordinators and forwards platform setup
- Creates `UserCoordinator` first to get vehicle list
- Creates a `VehicleCoordinator` per vehicle
- Creates a single `WallboxCoordinator` for all wallboxes; if they fail to load, setup carries on with no wallboxes (`async_load_wallboxes`)
- Stores everything as `RivianData` in `entry.runtime_data`

**Data Coordinators (`coordinator.py`):**

- `RivianDataUpdateCoordinator` - Abstract base with error handling and exponential backoff
- `UserCoordinator` - Fetches user info and vehicle list
- `VehicleCoordinator` - Subscribes to real-time vehicle state via WebSocket: Parallax messages for nearly all fields, plus a GraphQL vehicle state subscription for the few Parallax doesn't provide (`VEHICLE_STATE_API_FIELDS`)
- `ChargingCoordinator` - Holds live charging session data, pushed from the `VehicleCoordinator`'s Parallax messages (never polls)
- `DriverKeyCoordinator` - Fetches driver/key enrollment data
- `WallboxCoordinator` - Polls wallbox data
- `VehicleImageCoordinator` - Fetches vehicle images on-demand

**Entity Base Classes (`entity.py`):**

- `RivianEntity` - Generic base
- `RivianVehicleEntity` - For vehicle sensors/binary sensors
- `RivianVehicleControlEntity` - For commands (checks gear=park, zone restrictions, pairing status)
- `RivianChargingEntity` - For charging session data
- `RivianWallboxEntity` - For wallbox data

**Entity Descriptions (`data_classes.py`):**
Custom dataclasses extending HA entity descriptions with Rivian-specific fields like `field` (API field name), `value_lambda`, `on_value`, etc.

**Sensor Definitions (`const.py`):**
Dictionaries `SENSORS` and `BINARY_SENSORS` keyed by tuples of vehicle models (e.g. `("R1", "R2")`, `("R1T",)`, matched as substrings of the vehicle's model) containing entity descriptions. Binary sensors can also require a `supported_feature`.

**Outside temperature (`outside_temperature.py`, `weather.py`):**
The vehicle doesn't report an outside temperature. With the `weather_lookups` option on (`CONF_WEATHER_LOOKUPS` in `const.py`, default off) each vehicle gets a `RivianOutsideTemperatureEntity`: `weather.OpenMeteoWeatherClient` (one per config entry, a 15-minute cache per ~1 km grid cell) fetches Open-Meteo's current temperature at the `gnssLocation` rounded to 2 decimals. Lookups happen on the first known location, 15 minutes after each lookup (`async_call_later`, from the lookup's end so the cache has expired), and when the vehicle moved over 1 km, at most once per 5 minutes. A failed lookup (no value) is retried after 1, 2 and 5 minutes (`OUTSIDE_TEMPERATURE_RETRY`), then every 15; a value over an hour old is unavailable. With the option off the entity isn't created and a stale registry entry is removed.

### Data Flow

1. Vehicle state comes via WebSocket subscriptions (not polling)
2. `VehicleCoordinator._process_parallax_data()` decodes Parallax messages with `rivian.parallax`, routes charging fields to the `ChargingCoordinator` and merges the rest into vehicle state; `_process_new_data()` does the same for the GraphQL subscription
3. Invalid sensor values are filtered out using `INVALID_SENSOR_STATES`; the `PARALLAX_*` constants in `const.py` cover fields Parallax leaves out or sends as None; a position fix's speed over `MAX_PLAUSIBLE_SPEED` (`coordinator.py`), or a navigation fix's speed too fast for the distance from the one before, is dropped, keeping the previous one, as is a tire pressure over `MAX_PLAUSIBLE_TIRE_PRESSURE`
4. On subscribe, Parallax resends each topic's last message, which for closures, locks and OTA progress can leave fields out. Those fields (`RESTORED_FIELDS`) are saved per config entry (`saved_state.py`) and, after the first subscribe, fill in what's still missing; they stay in `coordinator.assumed_fields` (the entities' `assumed_state`) until Parallax reports them; controls are gated on `coordinator.reported(key)`, which leaves assumed values out
5. Entities read values via `coordinator.get(field_name)`

### Vehicle Control

Remote commands require:

- 2FA enabled on Rivian account
- Bluetooth pairing (one-time, in-vehicle)
- Vehicle in "Park" gear
- Optionally restricted by Home Assistant zones

Commands flow through `VehicleCoordinator.send_vehicle_command()` which:

- Wakes vehicle if sleeping
- Uses enrolled phone credentials from config entry options

### Platform Files

Each platform (sensor, binary_sensor, button, climate, cover, lock, number, select, switch, update, device_tracker, image) has its own module that:

1. Defines entity descriptions specific to that platform
2. Implements `async_setup_entry()` to create entities
3. Extends the appropriate base entity class

## Key Dependencies

- `rivian-python-client[ble]==2.7.0` - Core API client (includes BLE support for pairing)
- `homeassistant>=2026.11.0` - Home Assistant core
