"""Tests for the tabbed Rivian dashboard generator."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from custom_components.rivian.const import DASHBOARD_SCHEMA_VERSION, DOMAIN
from custom_components.rivian.dashboard_generator import (
    ENTITY_KEY_MAP,
    _async_resolve_vehicle_entities,
    _collect_vehicle_models,
    async_create_efficiency_dashboard,
    async_discover_vehicle_prefixes,
)
from custom_components.rivian.helpers import PLATFORMS_READY_KEY

TEST_VIN = "7PDSGABA8NN000000"
OTHER_VIN = "7PDSGABA8NN111111"


def _strings(node: Any) -> list[str]:
    """Every string anywhere in a card config tree."""
    if isinstance(node, str):
        return [node]
    if isinstance(node, dict):
        return [s for v in node.values() for s in _strings(v)]
    if isinstance(node, list):
        return [s for v in node for s in _strings(v)]
    return []


class _MockEntityRegistryEntry:
    """Minimal stand-in for a homeassistant entity registry RegistryEntry."""

    def __init__(self, unique_id: str) -> None:
        self.unique_id = unique_id


class _MockEntityRegistry:
    """Minimal stand-in for homeassistant.helpers.entity_registry.EntityRegistry."""

    def __init__(
        self,
        entries: dict[str, str] | None = None,
        entity_ids: dict[tuple[str, str, str], str] | None = None,
    ) -> None:
        self._entries = entries or {}
        self._entity_ids = entity_ids or {}

    def async_get(self, entity_id: str) -> _MockEntityRegistryEntry | None:
        unique_id = self._entries.get(entity_id)
        if unique_id is None:
            return None
        return _MockEntityRegistryEntry(unique_id)

    def async_get_entity_id(
        self, domain: str, platform: str, unique_id: str
    ) -> str | None:
        return self._entity_ids.get((domain, platform, unique_id))


def _core_entity_ids(
    vin: str, slug: str, keys: list[str] | None = None
) -> dict[tuple[str, str, str], str]:
    """Build entity_ids for a subset (default: all) of ENTITY_KEY_MAP for one VIN."""
    wanted = keys if keys is not None else list(ENTITY_KEY_MAP)
    return {
        (domain, DOMAIN, f"{vin}-{key}"): f"{domain}.{slug}_{name.replace('-', '_')}"
        for name in wanted
        for domain, key in [ENTITY_KEY_MAP[name]]
    }


def _er_patch(registry: _MockEntityRegistry) -> Any:
    """Patch target for `custom_components.rivian.dashboard_generator.er`."""
    return patch(
        "custom_components.rivian.dashboard_generator.er",
        MagicMock(async_get=MagicMock(return_value=registry)),
    )


@pytest.mark.asyncio
async def test_resolve_vehicle_entities_returns_only_resolved_keys() -> None:
    """Unresolved (missing or non-string) registry lookups are skipped, never guessed."""
    hass = MagicMock()
    registry = _MockEntityRegistry(
        entity_ids=_core_entity_ids(TEST_VIN, "rivi", ["soc", "range", "location"])
    )
    with _er_patch(registry):
        resolved = await _async_resolve_vehicle_entities(hass, TEST_VIN)

    assert resolved == {
        "soc": "sensor.rivi_soc",
        "range": "sensor.rivi_range",
        "location": "device_tracker.rivi_location",
    }
    # Every other logical key was never registered, so it's absent, not "".
    assert "soc_limit" not in resolved
    assert "" not in resolved.values()


@pytest.mark.asyncio
async def test_resolve_vehicle_entities_ignores_magicmock_results() -> None:
    """A MagicMock (unconfigured) registry response is treated as unresolved."""
    hass = MagicMock()
    registry = MagicMock()
    registry.async_get_entity_id.return_value = MagicMock()  # not a str
    with patch(
        "custom_components.rivian.dashboard_generator.er",
        MagicMock(async_get=MagicMock(return_value=registry)),
    ):
        resolved = await _async_resolve_vehicle_entities(hass, TEST_VIN)

    assert resolved == {}


@pytest.mark.asyncio
async def test_resolve_vehicle_entities_empty_vin_short_circuits() -> None:
    hass = MagicMock()
    assert await _async_resolve_vehicle_entities(hass, "") == {}


def _load_entry(hass: MagicMock, vehicles: dict[str, dict[str, Any]]) -> None:
    """Make one loaded config entry, holding these vehicles, visible on hass."""
    entry = SimpleNamespace(
        entry_id="entry1", runtime_data=SimpleNamespace(vehicles=vehicles)
    )
    hass.config_entries.async_loaded_entries.return_value = [entry]
    hass.data = {DOMAIN: {}}


@pytest.mark.asyncio
async def test_async_discover_vehicle_prefixes() -> None:
    """Test vehicle prefix discovery from Home Assistant state machine."""
    hass = MagicMock()
    hass.data = {}
    hass.states.async_entity_ids.return_value = [
        "sensor.rivian_r1s_last_drive_efficiency",
        "sensor.rivian_r1s_battery_state_of_charge",
    ]

    registry = _MockEntityRegistry(
        {
            "sensor.rivian_r1s_last_drive_efficiency": (
                f"{TEST_VIN}-last_drive_efficiency"
            )
        }
    )

    with patch(
        "custom_components.rivian.dashboard_generator.er",
        MagicMock(async_get=MagicMock(return_value=registry)),
    ):
        prefixes = await async_discover_vehicle_prefixes(hass)

    assert len(prefixes) == 1
    name, prefix, vin, entry_id = prefixes[0]
    assert "Rivian R1S" in name
    assert prefix == "sensor.rivian_r1s_"
    assert vin == TEST_VIN
    assert entry_id == ""  # fallback discovery has no entry context


@pytest.mark.asyncio
async def test_discovery_maps_each_vehicle_to_its_own_entities() -> None:
    """Two vehicles whose entity ids both contain "rivian" must not be crossed."""
    hass = MagicMock()
    _load_entry(
        hass,
        {
            "v1": {"name": "Rivi", "vin": TEST_VIN},
            "v2": {"name": "Otto", "vin": OTHER_VIN},
        },
    )
    # Default entity ids that match neither nickname, only "rivian".
    hass.states.async_entity_ids.return_value = [
        "sensor.rivian_r1s_last_drive_efficiency",
        "sensor.rivian_r1t_last_drive_efficiency",
    ]
    registry = _MockEntityRegistry(
        entity_ids={
            ("sensor", DOMAIN, f"{TEST_VIN}-last_drive_efficiency"): (
                "sensor.rivian_r1s_last_drive_efficiency"
            ),
            ("sensor", DOMAIN, f"{OTHER_VIN}-last_drive_efficiency"): (
                "sensor.rivian_r1t_last_drive_efficiency"
            ),
        }
    )

    with patch(
        "custom_components.rivian.dashboard_generator.er",
        MagicMock(async_get=MagicMock(return_value=registry)),
    ):
        prefixes = await async_discover_vehicle_prefixes(hass)

    assert {(name, prefix, vin) for name, prefix, vin, _ in prefixes} == {
        ("Rivi", "sensor.rivian_r1s_", TEST_VIN),
        ("Otto", "sensor.rivian_r1t_", OTHER_VIN),
    }


def _grid_dashboards_store(saved: dict[str, Any]) -> type:
    """Build a MockStore class backed by the given dict, for patching Store."""

    class MockStore:
        def __init__(self, _hass: Any, _version: int, key: str) -> None:
            self.key = key

        async def async_load(self) -> Any:
            return saved.get(self.key, {"items": []})

        async def async_save(self, data: Any) -> None:
            saved[self.key] = data

    return MockStore


def _hass_with_one_vehicle(name: str = "Rivi", vin: str = TEST_VIN) -> MagicMock:
    """Build a MagicMock hass discoverable via the primary (hass.data) path."""
    hass = MagicMock()
    slug = name.lower().replace(" ", "_")
    _load_entry(hass, {"vehicle1": {"name": name, "vin": vin}})
    hass.states.async_entity_ids.return_value = [f"sensor.{slug}_last_drive_efficiency"]
    hass.config_entries.async_entries.return_value = []
    return hass


def _hass_with_two_vehicles(
    names: tuple[str, str] = ("Rivi", "Otto"),
    vins: tuple[str, str] = (TEST_VIN, OTHER_VIN),
) -> tuple[MagicMock, _MockEntityRegistry]:
    """Build a MagicMock hass with two vehicles under one config entry."""
    hass = MagicMock()
    name1, name2 = names
    vin1, vin2 = vins
    slug1, slug2 = name1.lower().replace(" ", "_"), name2.lower().replace(" ", "_")
    _load_entry(
        hass,
        {
            "vehicle1": {"name": name1, "vin": vin1},
            "vehicle2": {"name": name2, "vin": vin2},
        },
    )
    hass.states.async_entity_ids.return_value = [
        f"sensor.{slug1}_last_drive_efficiency",
        f"sensor.{slug2}_last_drive_efficiency",
    ]
    hass.config_entries.async_entries.return_value = []

    return hass, _MockEntityRegistry()


def _find_cards(node: Any) -> list[dict[str, Any]]:
    """Recursively collect all card dicts from a nested Lovelace structure."""
    cards: list[dict[str, Any]] = []
    if isinstance(node, dict):
        if "type" in node:
            cards.append(node)
        for val in node.values():
            cards.extend(_find_cards(val))
    elif isinstance(node, list):
        for item in node:
            cards.extend(_find_cards(item))
    return cards


@pytest.mark.asyncio
async def test_one_vehicle_produces_four_tabs_in_order_with_no_picker() -> None:
    """A single vehicle gets a plain 4-tab dashboard: no picker, no conditionals."""
    hass = _hass_with_one_vehicle()
    saved: dict[str, Any] = {}
    registry = _MockEntityRegistry()

    with (
        patch(
            "custom_components.rivian.dashboard_generator.Store",
            side_effect=_grid_dashboards_store(saved),
        ),
        patch(
            "custom_components.rivian.dashboard_generator.er",
            MagicMock(async_get=MagicMock(return_value=registry)),
        ),
    ):
        await async_create_efficiency_dashboard(hass=hass)

    config = saved["lovelace.rivian_dashboard"]["config"]
    assert config["schema_version"] == DASHBOARD_SCHEMA_VERSION
    views = config["views"]
    # Paths stay stable for bookmarks; titles are the user-facing names.
    assert [v["path"] for v in views] == [
        "overview",
        "drives",
        "routes",
        "places",
        "charging",
        "efficiency",
    ]
    assert [v["title"] for v in views] == [
        "Vehicles",
        "Drives",
        "Fav Routes",
        "Destinations",
        "Charging",
        "Efficiency",
    ]
    # Every tab shows its icon and its name.
    assert all(v.get("show_icon_and_title") is True and v.get("icon") for v in views)

    drives_view = views[1]
    assert drives_view["panel"] is True
    assert len(drives_view["cards"]) == 1
    assert drives_view["cards"][0] == {"type": "custom:rivian-drive-explorer-card"}

    places_view = views[3]
    assert places_view["panel"] is True
    assert len(places_view["cards"]) == 1
    assert places_view["cards"][0] == {"type": "custom:rivian-places-card"}

    routes_view = views[2]
    assert routes_view["panel"] is True
    assert len(routes_view["cards"]) == 1
    assert routes_view["cards"][0] == {"type": "custom:rivian-routes-card"}

    all_cards = _find_cards(views)
    assert not any(c.get("type") == "tile" and "picker" in str(c) for c in all_cards)
    assert not any(c.get("type") == "conditional" for c in all_cards)

    overview_view = views[0]
    assert overview_view["cards"] == [
        {
            "type": "custom:rivian-overview-card",
            "vehicles": [
                {"vin": TEST_VIN, "name": "Rivi", "model": "", "entities": {}}
            ],
            "drives_path": "/rivian-dashboard/drives",
        }
    ]


@pytest.mark.asyncio
async def test_efficiency_tab_is_one_panel_efficiency_card() -> None:
    """Efficiency is a panel view with the one card; no Plotly chart is generated."""
    hass = _hass_with_one_vehicle()
    saved: dict[str, Any] = {}
    registry = _MockEntityRegistry()

    with (
        patch(
            "custom_components.rivian.dashboard_generator.Store",
            side_effect=_grid_dashboards_store(saved),
        ),
        patch(
            "custom_components.rivian.dashboard_generator.er",
            MagicMock(async_get=MagicMock(return_value=registry)),
        ),
    ):
        await async_create_efficiency_dashboard(hass=hass)

    views = saved["lovelace.rivian_dashboard"]["config"]["views"]
    efficiency = next(v for v in views if v["path"] == "efficiency")
    assert efficiency["panel"] is True
    assert efficiency["cards"] == [{"type": "custom:rivian-efficiency-card"}]


@pytest.mark.asyncio
async def test_no_vin_vehicle_has_no_explorer_cards() -> None:
    """Without a resolved VIN, no drive-explorer cards render."""
    hass = MagicMock()
    hass.data = {}
    hass.states.async_entity_ids.return_value = ["sensor.rivian_last_drive_efficiency"]
    hass.config_entries.async_entries.return_value = []
    # No unique_id registered for this entity_id -- discovery resolves vin="".
    registry = _MockEntityRegistry()
    saved: dict[str, Any] = {}

    with (
        patch(
            "custom_components.rivian.dashboard_generator.Store",
            side_effect=_grid_dashboards_store(saved),
        ),
        patch(
            "custom_components.rivian.dashboard_generator.er",
            MagicMock(async_get=MagicMock(return_value=registry)),
        ),
    ):
        await async_create_efficiency_dashboard(hass=hass)

    views = saved["lovelace.rivian_dashboard"]["config"]["views"]
    all_cards = _find_cards(views)
    assert not any(
        c.get("type") == "custom:rivian-drive-explorer-card" for c in all_cards
    )
    # The Drives/Places/Routes tabs have nothing to show for a vin-less vehicle.
    drives_view = next(v for v in views if v["path"] == "drives")
    assert drives_view["cards"] == []
    places_view = next(v for v in views if v["path"] == "places")
    assert places_view["cards"] == []
    routes_view = next(v for v in views if v["path"] == "routes")
    assert routes_view["cards"] == []


@pytest.mark.asyncio
async def test_two_vehicles_get_one_card_per_tab_and_no_picker() -> None:
    """Multi-vehicle dashboards have no picker or conditional.

    Drives/Places/Routes hold ONE card (no vin: it follows the shared vehicle
    selection); Charging/Efficiency are panel views holding their one card each;
    Overview has no bar card.
    """
    hass, registry = _hass_with_two_vehicles()
    saved: dict[str, Any] = {}

    with (
        patch(
            "custom_components.rivian.dashboard_generator.Store",
            side_effect=_grid_dashboards_store(saved),
        ),
        patch(
            "custom_components.rivian.dashboard_generator.er",
            MagicMock(async_get=MagicMock(return_value=registry)),
        ),
    ):
        await async_create_efficiency_dashboard(hass=hass)

    views = saved["lovelace.rivian_dashboard"]["config"]["views"]
    all_cards = _find_cards(views)
    assert not any(c.get("type") == "conditional" for c in all_cards)
    assert not any(
        c.get("type") == "tile" and "Dashboard vehicle" in str(c) for c in all_cards
    )

    overview = next(v for v in views if v["path"] == "overview")
    assert len(overview["cards"]) == 1
    assert overview["cards"][0]["type"] == "custom:rivian-overview-card"
    assert {v["vin"] for v in overview["cards"][0]["vehicles"]} == {
        TEST_VIN,
        OTHER_VIN,
    }
    assert not any(
        c.get("type") == "custom:rivian-vehicle-bar-card" for c in _find_cards(overview)
    )

    for path, card_type in (
        ("drives", "custom:rivian-drive-explorer-card"),
        ("places", "custom:rivian-places-card"),
        ("routes", "custom:rivian-routes-card"),
    ):
        view = next(v for v in views if v["path"] == path)
        assert view["panel"] is True
        assert view["cards"] == [{"type": card_type}]

    efficiency = next(v for v in views if v["path"] == "efficiency")
    assert efficiency["panel"] is True
    assert efficiency["cards"] == [{"type": "custom:rivian-efficiency-card"}]

    charging = next(v for v in views if v["path"] == "charging")
    assert charging["panel"] is True
    assert charging["cards"] == [{"type": "custom:rivian-charging-card"}]


@pytest.mark.asyncio
async def test_overview_card_entities_come_from_the_registry() -> None:
    """The Overview card's per-vehicle entities are resolved ids, never guessed."""
    hass = _hass_with_one_vehicle()
    hass.config_entries.async_loaded_entries.return_value[0].runtime_data.vehicles[
        "vehicle1"
    ]["model"] = "R1S"
    saved: dict[str, Any] = {}
    registry = _MockEntityRegistry(
        entity_ids=_core_entity_ids(
            TEST_VIN, "rivi", ["soc", "range", "location", "drive_status"]
        )
    )

    with (
        patch(
            "custom_components.rivian.dashboard_generator.Store",
            side_effect=_grid_dashboards_store(saved),
        ),
        _er_patch(registry),
    ):
        await async_create_efficiency_dashboard(hass=hass)

    overview = saved["lovelace.rivian_dashboard"]["config"]["views"][0]
    card = overview["cards"][0]
    assert card["type"] == "custom:rivian-overview-card"
    [vehicle] = card["vehicles"]
    assert vehicle["vin"] == TEST_VIN
    assert vehicle["name"] == "Rivi"
    assert vehicle["model"] == "R1S"
    assert vehicle["entities"] == {
        "soc": "sensor.rivi_soc",
        "range": "sensor.rivi_range",
        "location": "device_tracker.rivi_location",
        "drive_status": "sensor.rivi_drive_status",
    }
    # Only resolved keys are present -- nothing guessed or empty.
    assert all(v for v in vehicle["entities"].values())


@pytest.mark.asyncio
async def test_charging_tab_is_one_panel_charging_card() -> None:
    """Charging is a panel view holding only the charging card (bar renders inside)."""
    hass = _hass_with_one_vehicle()
    saved: dict[str, Any] = {}
    registry = _MockEntityRegistry(
        entity_ids=_core_entity_ids(TEST_VIN, "rivi", ["charging_rate"])
    )

    with (
        patch(
            "custom_components.rivian.dashboard_generator.Store",
            side_effect=_grid_dashboards_store(saved),
        ),
        _er_patch(registry),
    ):
        await async_create_efficiency_dashboard(hass=hass)

    charging = next(
        v
        for v in saved["lovelace.rivian_dashboard"]["config"]["views"]
        if v["path"] == "charging"
    )
    assert charging["panel"] is True
    assert charging["cards"] == [{"type": "custom:rivian-charging-card"}]


def _all_entity_values(node: Any) -> list[Any]:
    """Collect every "entity" value and every value in an "entities" list, anywhere."""
    found: list[Any] = []
    if isinstance(node, dict):
        if "entity" in node:
            found.append(node["entity"])
        if "entities" in node and isinstance(node["entities"], list):
            found.extend(v for v in node["entities"] if not isinstance(v, (dict, list)))
        for value in node.values():
            found.extend(_all_entity_values(value))
    elif isinstance(node, list):
        for item in node:
            found.extend(_all_entity_values(item))
    return found


@pytest.mark.asyncio
@pytest.mark.parametrize("vehicle_count", [1, 2])
async def test_no_card_has_an_empty_or_missing_entity(vehicle_count: int) -> None:
    """Walk the whole generated dashboard: no "entity" or "entities" value is "" or None."""
    if vehicle_count == 1:
        hass = _hass_with_one_vehicle()
        registry = _MockEntityRegistry(
            entity_ids=_core_entity_ids(TEST_VIN, "rivi", ["soc", "charging_rate"])
        )
    else:
        hass, registry = _hass_with_two_vehicles()
    saved: dict[str, Any] = {}

    with (
        patch(
            "custom_components.rivian.dashboard_generator.Store",
            side_effect=_grid_dashboards_store(saved),
        ),
        _er_patch(registry),
    ):
        await async_create_efficiency_dashboard(hass=hass)

    views = saved["lovelace.rivian_dashboard"]["config"]["views"]
    values = _all_entity_values(views)
    assert not any(v in ("", None) for v in values)


DEMO_R2_VIN = "DEMO0R2EAGLE00001"
DEMO_R1T_VIN = "DEMO1R1TEAGLE0002"
DEMO_VEHICLES = [
    {"vin": DEMO_R2_VIN, "name": "Demo R2", "model": "R2"},
    {"vin": DEMO_R1T_VIN, "name": "Demo R1T", "model": "R1T"},
]


def _add_demo_vehicles(hass: MagicMock) -> None:
    hass.data.setdefault(DOMAIN, {})["_demo_vehicles"] = [
        dict(v) for v in DEMO_VEHICLES
    ]


@pytest.mark.asyncio
async def test_discovery_includes_demo_vehicles_without_entities() -> None:
    """Demo vehicles join discovery with name/vin, no entity prefix, and the real entry id."""
    hass = _hass_with_one_vehicle()
    _add_demo_vehicles(hass)

    with _er_patch(_MockEntityRegistry()):
        found = await async_discover_vehicle_prefixes(hass)

    by_vin = {vin: (name, prefix, entry_id) for name, prefix, vin, entry_id in found}
    assert by_vin[TEST_VIN][0] == "Rivi"
    assert by_vin[DEMO_R2_VIN] == ("Demo R2", "", "entry1")
    assert by_vin[DEMO_R1T_VIN] == ("Demo R1T", "", "entry1")
    models = _collect_vehicle_models(hass)
    assert models[DEMO_R2_VIN] == "R2"
    assert models[DEMO_R1T_VIN] == "R1T"
    # The demo registry key is not mistaken for a config entry.
    assert all(not name.startswith("_") for name, *_ in found)


@pytest.mark.asyncio
async def test_demo_vehicles_appear_in_overview() -> None:
    """One real vehicle + two demo ones: all listed on Overview, one card per tab."""
    hass = _hass_with_one_vehicle()
    _add_demo_vehicles(hass)
    registry = _MockEntityRegistry()
    saved: dict[str, Any] = {}

    with (
        patch(
            "custom_components.rivian.dashboard_generator.Store",
            side_effect=_grid_dashboards_store(saved),
        ),
        _er_patch(registry),
    ):
        await async_create_efficiency_dashboard(hass=hass)

    views = saved["lovelace.rivian_dashboard"]["config"]["views"]
    overview = next(v for v in views if v["path"] == "overview")
    listed = {v["vin"]: v for v in overview["cards"][0]["vehicles"]}
    assert set(listed) == {TEST_VIN, DEMO_R2_VIN, DEMO_R1T_VIN}
    assert listed[DEMO_R2_VIN]["name"] == "Demo R2"
    assert listed[DEMO_R2_VIN]["model"] == "R2"
    assert listed[DEMO_R2_VIN]["entities"] == {}

    for view in views:
        if view["path"] != "overview":
            assert len(view["cards"]) == 1

    # No card for a demo vehicle reads a missing entity.
    values = _all_entity_values(views)
    assert not any(v in ("", None) for v in values)
    demo_strings = [
        text
        for view in views
        for text in _strings(view)
        if text.startswith("sensor.") and "demo" in text.lower()
    ]
    assert demo_strings == []


class _LiveDashboard:
    """Stand-in for Lovelace's LovelaceStorage, which serves config from memory.

    ``config`` is its registry item (as in Home Assistant); a save also writes
    ``disk``, the dict the patched Store reads, under ``lovelace.<id>``.
    """

    mode = "storage"

    def __init__(
        self,
        current: dict[str, Any],
        disk: dict[str, Any] | None = None,
        dashboard_id: str = "rivian_dashboard",
    ) -> None:
        self.config = {"id": dashboard_id}
        self.current = current
        self.disk = disk
        self.saved: list[dict[str, Any]] = []

    async def async_load(self, force: bool) -> dict[str, Any]:
        return self.current

    async def async_save(self, config: dict[str, Any]) -> None:
        self.saved.append(config)
        self.current = config
        if self.disk is not None:
            self.disk[f"lovelace.{self.config['id']}"] = {"config": config}

    async def async_delete(self) -> None:
        self.current = None
        if self.disk is not None:
            self.disk.pop(f"lovelace.{self.config['id']}", None)


@pytest.mark.asyncio
async def test_dashboards_loaded_by_lovelace_are_saved_through_it() -> None:
    """A direct file write is invisible once Lovelace holds the dashboard in memory."""
    file_writes: dict[str, Any] = {}
    efficiency = _LiveDashboard({"views": []}, file_writes)

    hass = MagicMock()
    hass.data = {
        "lovelace": SimpleNamespace(dashboards={"rivian-dashboard": efficiency})
    }
    hass.states.async_entity_ids.return_value = [
        "sensor.rivian_r1s_last_drive_efficiency",
    ]
    hass.config_entries.async_entries.return_value = []
    store_class = _grid_dashboards_store(file_writes)
    direct_writes: list[str] = []

    class _RecordingStore(store_class):  # type: ignore[misc, valid-type]
        async def async_save(self, data: Any) -> None:
            direct_writes.append(self.key)
            await super().async_save(data)

    registry = _MockEntityRegistry(
        {"sensor.rivian_r1s_last_drive_efficiency": f"{TEST_VIN}-last_drive_efficiency"}
    )
    with (
        patch(
            "custom_components.rivian.dashboard_generator.Store",
            side_effect=_RecordingStore,
        ),
        patch(
            "custom_components.rivian.dashboard_generator.er",
            MagicMock(async_get=MagicMock(return_value=registry)),
        ),
    ):
        await async_create_efficiency_dashboard(hass=hass)

    assert len(efficiency.saved) == 1
    assert efficiency.saved[0]["schema_version"] == DASHBOARD_SCHEMA_VERSION
    # The dashboard's storage file wasn't written behind Lovelace's back.
    assert "lovelace.rivian_dashboard" not in direct_writes


@pytest.mark.asyncio
@pytest.mark.parametrize("already_live", [True, False])
async def test_restart_notice_only_for_a_brand_new_dashboard(
    already_live: bool,
) -> None:
    """Lovelace only picks up a new dashboard on restart; an existing one is live."""
    disk: dict[str, Any] = {}
    hass = MagicMock()
    hass.data = {
        "lovelace": SimpleNamespace(
            dashboards={"rivian-dashboard": _LiveDashboard({"views": []}, disk)}
            if already_live
            else {}
        )
    }
    hass.states.async_entity_ids.return_value = [
        "sensor.rivian_r1s_last_drive_efficiency",
    ]
    hass.config_entries.async_entries.return_value = []
    registry = _MockEntityRegistry(
        {"sensor.rivian_r1s_last_drive_efficiency": f"{TEST_VIN}-last_drive_efficiency"}
    )
    with (
        patch(
            "custom_components.rivian.dashboard_generator.Store",
            side_effect=_grid_dashboards_store(disk),
        ),
        patch(
            "custom_components.rivian.dashboard_generator.er",
            MagicMock(async_get=MagicMock(return_value=registry)),
        ),
        patch(
            "custom_components.rivian.dashboard_generator._notify_restart_needed"
        ) as notify,
    ):
        await async_create_efficiency_dashboard(hass=hass)

    assert notify.called is (not already_live)


@pytest.mark.asyncio
async def test_discovery_keeps_a_vehicle_whose_efficiency_sensor_was_renamed() -> None:
    """The cards find a vehicle by VIN, so a renamed sensor doesn't drop it."""
    hass = MagicMock()
    _load_entry(hass, {"v1": {"name": "Rivi", "vin": TEST_VIN}})
    hass.states.async_entity_ids.return_value = ["sensor.my_efficiency"]
    registry = _MockEntityRegistry(
        entity_ids={
            ("sensor", DOMAIN, f"{TEST_VIN}-last_drive_efficiency"): (
                "sensor.my_efficiency"
            ),
        }
    )

    with patch(
        "custom_components.rivian.dashboard_generator.er",
        MagicMock(async_get=MagicMock(return_value=registry)),
    ):
        prefixes = await async_discover_vehicle_prefixes(hass)

    assert [(name, vin) for name, _prefix, vin, _ in prefixes] == [("Rivi", TEST_VIN)]


@pytest.mark.asyncio
async def test_discovery_includes_an_entry_still_setting_up() -> None:
    """The first-setup dashboard is made while its entry is still setting up.

    Only once that entry's platforms are set up: before, its entity IDs
    aren't registered and would be saved missing.
    """
    # conftest mocks homeassistant.config_entries: a stand-in state
    setting_up = object()
    hass = MagicMock()
    hass.config_entries.async_loaded_entries.return_value = []
    hass.config_entries.async_entries.return_value = [
        SimpleNamespace(
            entry_id="entry1",
            state=setting_up,
            runtime_data=SimpleNamespace(
                vehicles={"v1": {"name": "Rivi", "vin": TEST_VIN}}
            ),
        ),
        # Not set up yet: no runtime data
        SimpleNamespace(entry_id="entry2", state=setting_up),
        # Still adding its entities: none to record yet
        SimpleNamespace(
            entry_id="entry3",
            state=setting_up,
            runtime_data=SimpleNamespace(
                vehicles={"v1": {"name": "Otto", "vin": OTHER_VIN}}
            ),
        ),
    ]
    hass.data = {DOMAIN: {PLATFORMS_READY_KEY: {"entry1"}}}
    hass.states.async_entity_ids.return_value = []

    with (
        patch(
            "custom_components.rivian.dashboard_generator.er",
            MagicMock(async_get=MagicMock(return_value=_MockEntityRegistry())),
        ),
        patch(
            "custom_components.rivian.helpers.ConfigEntryState",
            SimpleNamespace(SETUP_IN_PROGRESS=setting_up),
        ),
    ):
        prefixes = await async_discover_vehicle_prefixes(hass)

    assert [(name, vin) for name, _prefix, vin, _ in prefixes] == [("Rivi", TEST_VIN)]


@pytest.mark.asyncio
async def test_a_url_path_sharing_another_dashboards_id_is_refused() -> None:
    """`rivian_dashboard` would write over `rivian-dashboard`'s stored config."""
    from homeassistant.exceptions import HomeAssistantError

    hass = _hass_with_one_vehicle()
    saved: dict[str, Any] = {
        "lovelace_dashboards": {
            "items": [{"id": "rivian_dashboard", "url_path": "rivian-dashboard"}]
        },
        "lovelace.rivian_dashboard": {"config": {"views": ["mine"]}},
    }
    with (
        patch(
            "custom_components.rivian.dashboard_generator.Store",
            side_effect=_grid_dashboards_store(saved),
        ),
        pytest.raises(HomeAssistantError, match="rivian-dashboard"),
    ):
        await async_create_efficiency_dashboard(hass=hass, url_path="rivian_dashboard")
    assert saved["lovelace.rivian_dashboard"] == {"config": {"views": ["mine"]}}


@pytest.mark.asyncio
async def test_a_vehicle_two_accounts_share_is_listed_once() -> None:
    """The vehicle list shows a shared VIN once, so the Vehicles tab must too."""
    hass = MagicMock()
    hass.config_entries.async_loaded_entries.return_value = [
        SimpleNamespace(
            entry_id=entry_id,
            runtime_data=SimpleNamespace(
                vehicles={"v": {"name": name, "vin": TEST_VIN}}
            ),
        )
        for entry_id, name in (("a", "Rivi"), ("b", "Rivi too"))
    ]
    hass.config_entries.async_entries.return_value = []
    hass.states.async_entity_ids.return_value = []
    with patch(
        "custom_components.rivian.dashboard_generator.er",
        MagicMock(async_get=MagicMock(return_value=_MockEntityRegistry())),
    ):
        prefixes = await async_discover_vehicle_prefixes(hass)
    assert [(name, vin, entry) for name, _p, vin, entry in prefixes] == [
        ("Rivi", TEST_VIN, "a")
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("live", [True, False])
async def test_a_dashboard_of_the_users_own_at_the_path_is_never_replaced(
    live: bool,
) -> None:
    from homeassistant.exceptions import HomeAssistantError

    mine = {"views": [{"cards": [{"type": "entities", "entities": ["light.x"]}]}]}
    hass = _hass_with_one_vehicle()
    dashboard = _LiveDashboard(mine)
    hass.data = {
        "lovelace": SimpleNamespace(dashboards={"my-cars": dashboard} if live else {})
    }
    saved: dict[str, Any] = {
        "lovelace_dashboards": {"items": [{"id": "my_cars", "url_path": "my-cars"}]},
        "lovelace.my_cars": {"config": mine},
    }
    with (
        patch(
            "custom_components.rivian.dashboard_generator.Store",
            side_effect=_grid_dashboards_store(saved),
        ),
        pytest.raises(HomeAssistantError, match="wasn't made by the Rivian"),
    ):
        await async_create_efficiency_dashboard(hass=hass, url_path="my-cars")
    assert saved["lovelace.my_cars"] == {"config": mine}
    assert dashboard.saved == []


@pytest.mark.asyncio
async def test_a_yaml_dashboard_at_the_path_is_refused() -> None:
    from homeassistant.exceptions import HomeAssistantError

    hass = _hass_with_one_vehicle()
    hass.data = {
        "lovelace": SimpleNamespace(
            dashboards={"rivian-dashboard": SimpleNamespace(mode="yaml")}
        )
    }
    with (
        patch(
            "custom_components.rivian.dashboard_generator.Store",
            side_effect=_grid_dashboards_store({}),
        ),
        pytest.raises(HomeAssistantError, match="wasn't made by the Rivian"),
    ):
        await async_create_efficiency_dashboard(hass=hass)


@pytest.mark.asyncio
async def test_an_earlier_rivian_dashboard_is_regenerated() -> None:
    """A Rivian dashboard (or an empty one) at the path is replaced as before."""
    hass = _hass_with_one_vehicle()
    hass.data = {}
    saved: dict[str, Any] = {
        "lovelace_dashboards": {
            "items": [{"id": "rivian_dashboard", "url_path": "rivian-dashboard"}]
        },
        "lovelace.rivian_dashboard": {
            "config": {
                "schema_version": 1,
                "views": [{"cards": [{"type": "custom:rivian-overview-card"}]}],
            }
        },
    }
    with (
        patch(
            "custom_components.rivian.dashboard_generator.Store",
            side_effect=_grid_dashboards_store(saved),
        ),
        patch(
            "custom_components.rivian.dashboard_generator.er",
            MagicMock(async_get=MagicMock(return_value=_MockEntityRegistry())),
        ),
    ):
        await async_create_efficiency_dashboard(hass=hass)
    config = saved["lovelace.rivian_dashboard"]["config"]
    assert config["schema_version"] == DASHBOARD_SCHEMA_VERSION


@pytest.mark.asyncio
async def test_a_registration_that_never_reached_disk_fails_the_action() -> None:
    """Home Assistant only logs a failed write; restarting wouldn't add it."""
    from homeassistant.exceptions import HomeAssistantError

    hass = _hass_with_one_vehicle()
    hass.data = {}
    saved: dict[str, Any] = {}
    store_class = _grid_dashboards_store(saved)

    class _ReadOnlyRegistry(store_class):  # type: ignore[misc, valid-type]
        async def async_save(self, data: Any) -> None:
            if self.key != "lovelace_dashboards":
                await super().async_save(data)

    with (
        patch(
            "custom_components.rivian.dashboard_generator.Store",
            side_effect=_ReadOnlyRegistry,
        ),
        patch(
            "custom_components.rivian.dashboard_generator.er",
            MagicMock(async_get=MagicMock(return_value=_MockEntityRegistry())),
        ),
        patch(
            "custom_components.rivian.dashboard_generator._notify_restart_needed"
        ) as notify,
        pytest.raises(HomeAssistantError, match="couldn't be registered"),
    ):
        await async_create_efficiency_dashboard(hass=hass)
    notify.assert_not_called()


@pytest.mark.asyncio
async def test_overlapping_generations_for_clashing_paths_never_overwrite() -> None:
    """`a-b` and `a_b` share a storage id: the second waits, then is refused."""
    from homeassistant.exceptions import HomeAssistantError

    hass = _hass_with_one_vehicle()
    hass.data = {}
    saved: dict[str, Any] = {}
    store_class = _grid_dashboards_store(saved)
    first_writing = asyncio.Event()
    release = asyncio.Event()

    class _SlowStore(store_class):  # type: ignore[misc, valid-type]
        async def async_save(self, data: Any) -> None:
            if self.key == "lovelace.a_b" and not first_writing.is_set():
                first_writing.set()
                await release.wait()
            await super().async_save(data)

    with (
        patch(
            "custom_components.rivian.dashboard_generator.Store",
            side_effect=_SlowStore,
        ),
        patch(
            "custom_components.rivian.dashboard_generator.er",
            MagicMock(async_get=MagicMock(return_value=_MockEntityRegistry())),
        ),
    ):
        first = asyncio.create_task(
            async_create_efficiency_dashboard(hass=hass, url_path="a-b", title="First")
        )
        writing = asyncio.create_task(first_writing.wait())
        second = None
        try:
            # A first generation that fails before writing must fail the test,
            # not hang it
            await asyncio.wait(
                {first, writing}, timeout=5, return_when=asyncio.FIRST_COMPLETED
            )
            if first.done():
                await first
            assert first_writing.is_set(), "the first generation never wrote"
            second = asyncio.create_task(
                async_create_efficiency_dashboard(
                    hass=hass, url_path="a_b", title="Second"
                )
            )
            await asyncio.sleep(0)
            release.set()
            await asyncio.wait_for(first, timeout=5)
            with pytest.raises(HomeAssistantError, match="a-b"):
                await asyncio.wait_for(second, timeout=5)
        finally:
            release.set()
            for task in (first, writing, second):
                if task is not None and not task.done():
                    task.cancel()
    assert saved["lovelace.a_b"]["config"]["title"] == "First"


@pytest.mark.parametrize(
    ("config", "rivian"),
    [
        (None, True),
        ({}, True),
        ({"views": []}, True),
        ({"schema_version": 1, "views": [{"cards": [{"type": "x"}]}]}, True),
        # Rivian cards alone don't make it Rivian's: it may be hand-built
        ({"views": [{"cards": [{"type": "custom:rivian-overview-card"}]}]}, False),
        ({"views": [{"cards": [{"type": "custom:rivian-vehicle-bar-card"}]}]}, False),
        ({"views": [{"cards": [{"type": "entities"}]}]}, False),
        # A sections view of the user's: its cards sit in the sections
        (
            {
                "views": [
                    {"type": "sections", "sections": [{"cards": [{"type": "tile"}]}]}
                ]
            },
            False,
        ),
        ({"views": [{"title": "Home"}]}, False),
        # A strategy dashboard has no views of its own
        ({"strategy": {"type": "original-states"}}, False),
        ({"title": "Mine"}, False),
        ("raw text", False),
    ],
)
def test_which_dashboards_count_as_rivians(config: Any, rivian: bool) -> None:
    from custom_components.rivian.dashboard_generator import _is_rivian_config

    assert _is_rivian_config(config) is rivian


class _UnreadableDashboard(_LiveDashboard):
    async def async_load(self, force: bool) -> dict[str, Any]:
        raise OSError("disk error")


class ConfigNotFound(Exception):
    """Named like Lovelace's: nothing saved for the dashboard yet."""


class _NotSavedYetDashboard(_LiveDashboard):
    async def async_load(self, force: bool) -> dict[str, Any]:
        raise ConfigNotFound


@pytest.mark.asyncio
async def test_a_dashboard_that_cant_be_read_is_never_replaced() -> None:
    from homeassistant.exceptions import HomeAssistantError

    disk: dict[str, Any] = {}
    dashboard = _UnreadableDashboard({}, disk)
    hass = _hass_with_one_vehicle()
    hass.data = {
        "lovelace": SimpleNamespace(dashboards={"rivian-dashboard": dashboard})
    }
    with (
        patch(
            "custom_components.rivian.dashboard_generator.Store",
            side_effect=_grid_dashboards_store(disk),
        ),
        pytest.raises(HomeAssistantError, match="couldn't be read"),
    ):
        await async_create_efficiency_dashboard(hass=hass)
    assert dashboard.saved == []
    assert "lovelace.rivian_dashboard" not in disk


@pytest.mark.asyncio
async def test_a_live_dashboard_with_nothing_saved_yet_is_generated() -> None:
    disk: dict[str, Any] = {}
    dashboard = _NotSavedYetDashboard({}, disk)
    hass = _hass_with_one_vehicle()
    hass.data = {
        "lovelace": SimpleNamespace(dashboards={"rivian-dashboard": dashboard})
    }
    with (
        patch(
            "custom_components.rivian.dashboard_generator.Store",
            side_effect=_grid_dashboards_store(disk),
        ),
        _er_patch(_MockEntityRegistry()),
    ):
        assert await async_create_efficiency_dashboard(hass=hass) is True
    assert len(dashboard.saved) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("live", [True, False])
async def test_a_config_that_never_reached_disk_fails_the_action(live: bool) -> None:
    """Home Assistant only logs a failed write; a live dashboard keeps it in memory."""
    from homeassistant.exceptions import HomeAssistantError

    disk: dict[str, Any] = {}
    # Its save updates memory only: the file write failed
    dashboard = _LiveDashboard({"views": []})
    hass = _hass_with_one_vehicle()
    hass.data = {
        "lovelace": SimpleNamespace(
            dashboards={"rivian-dashboard": dashboard} if live else {}
        )
    }
    store_class = _grid_dashboards_store(disk)

    class _ReadOnlyConfig(store_class):  # type: ignore[misc, valid-type]
        async def async_save(self, data: Any) -> None:
            if self.key != "lovelace.rivian_dashboard":
                await super().async_save(data)

    with (
        patch(
            "custom_components.rivian.dashboard_generator.Store",
            side_effect=_ReadOnlyConfig,
        ),
        _er_patch(_MockEntityRegistry()),
        pytest.raises(HomeAssistantError, match="couldn't be saved"),
    ):
        await async_create_efficiency_dashboard(hass=hass)
    # Not registered either
    assert "lovelace_dashboards" not in disk
    # Open browsers get the earlier config back, not what a restart would drop
    assert dashboard.current == {"views": []}


@pytest.mark.asyncio
async def test_a_failed_first_save_leaves_no_config_in_memory() -> None:
    from homeassistant.exceptions import HomeAssistantError

    disk: dict[str, Any] = {}

    class _FirstSave(_LiveDashboard):
        # Nothing saved yet; after the save, memory holds the new config
        async def async_load(self, force: bool) -> dict[str, Any]:
            if self.current is None:
                raise ConfigNotFound
            return self.current

    dashboard = _FirstSave(None)  # type: ignore[arg-type]
    hass = _hass_with_one_vehicle()
    hass.data = {
        "lovelace": SimpleNamespace(dashboards={"rivian-dashboard": dashboard})
    }
    deleted: list[bool] = []

    async def _delete() -> None:
        deleted.append(True)

    dashboard.async_delete = _delete  # type: ignore[method-assign]
    with (
        patch(
            "custom_components.rivian.dashboard_generator.Store",
            side_effect=_grid_dashboards_store(disk),
        ),
        _er_patch(_MockEntityRegistry()),
        pytest.raises(HomeAssistantError, match="couldn't be saved"),
    ):
        await async_create_efficiency_dashboard(hass=hass)
    assert deleted == [True]


@pytest.mark.asyncio
async def test_an_edit_saved_after_a_failed_write_is_kept() -> None:
    """Only the generated config is taken back, never a newer edit."""
    from custom_components.rivian.dashboard_generator import _async_undo_live_save

    dashboard = _LiveDashboard({"views": [{"title": "Edited"}]})
    hass = MagicMock()
    hass.data = {
        "lovelace": SimpleNamespace(dashboards={"rivian-dashboard": dashboard})
    }
    await _async_undo_live_save(
        hass, "rivian-dashboard", {"schema_version": 1, "views": []}, {"views": []}
    )
    assert dashboard.current == {"views": [{"title": "Edited"}]}
    assert dashboard.saved == []


@pytest.mark.asyncio
async def test_the_caller_can_stop_the_generation_before_any_write() -> None:
    disk: dict[str, Any] = {}
    hass = _hass_with_one_vehicle()
    hass.data = {}
    with (
        patch(
            "custom_components.rivian.dashboard_generator.Store",
            side_effect=_grid_dashboards_store(disk),
        ),
        _er_patch(_MockEntityRegistry()),
    ):
        created = await async_create_efficiency_dashboard(
            hass=hass, should_write=lambda: False
        )
    assert created is False
    assert disk == {}


@pytest.mark.asyncio
async def test_a_dashboard_keeps_the_id_it_was_registered_with() -> None:
    """/my-fleet registered as my_fleet_2 (my_fleet was taken) is saved there."""
    hass = _hass_with_one_vehicle()
    hass.data = {}
    mine = {"config": {"views": [{"title": "Mine"}]}}
    disk: dict[str, Any] = {
        "lovelace_dashboards": {
            "items": [
                {"id": "my_fleet", "url_path": "my_fleet"},
                {"id": "my_fleet_2", "url_path": "my-fleet"},
            ]
        },
        "lovelace.my_fleet": mine,
        "lovelace.my_fleet_2": {"config": {"schema_version": 1, "views": []}},
    }
    with (
        patch(
            "custom_components.rivian.dashboard_generator.Store",
            side_effect=_grid_dashboards_store(disk),
        ),
        _er_patch(_MockEntityRegistry()),
    ):
        assert await async_create_efficiency_dashboard(hass=hass, url_path="my-fleet")
    assert disk["lovelace.my_fleet"] == mine
    saved = disk["lovelace.my_fleet_2"]["config"]
    assert saved["schema_version"] == DASHBOARD_SCHEMA_VERSION


@pytest.mark.asyncio
async def test_an_edit_saved_during_the_generation_is_never_overwritten() -> None:
    from homeassistant.exceptions import HomeAssistantError

    disk: dict[str, Any] = {}
    dashboard = _LiveDashboard({"schema_version": 1, "views": []}, disk)
    hass = _hass_with_one_vehicle()
    hass.data = {
        "lovelace": SimpleNamespace(dashboards={"rivian-dashboard": dashboard})
    }
    from custom_components.rivian import dashboard_generator

    discover = dashboard_generator.async_discover_vehicle_prefixes

    async def _discover_while_edited(hass_: Any) -> Any:
        # The user saves an edit in the dashboard editor meanwhile
        dashboard.current = {"schema_version": 1, "views": [{"title": "Edited"}]}
        return await discover(hass_)

    with (
        patch(
            "custom_components.rivian.dashboard_generator.Store",
            side_effect=_grid_dashboards_store(disk),
        ),
        patch(
            "custom_components.rivian.dashboard_generator.async_discover_vehicle_prefixes",
            side_effect=_discover_while_edited,
        ),
        _er_patch(_MockEntityRegistry()),
        pytest.raises(HomeAssistantError, match="changed while"),
    ):
        await async_create_efficiency_dashboard(hass=hass)
    assert dashboard.saved == []
    assert dashboard.current["views"] == [{"title": "Edited"}]


def test_models_come_from_an_entry_still_setting_up() -> None:
    """Discovery lists such an entry, so its vehicle must keep its model."""
    from custom_components.rivian.dashboard_generator import _collect_vehicle_models

    entry = SimpleNamespace(
        runtime_data=SimpleNamespace(
            vehicles={"v1": {"vin": TEST_VIN, "model": "R1S", "model_year": 2025}}
        )
    )
    with patch(
        "custom_components.rivian.dashboard_generator.async_entries_with_entities",
        return_value=[entry],
    ):
        assert _collect_vehicle_models(MagicMock()) == {TEST_VIN: "2025 R1S"}
