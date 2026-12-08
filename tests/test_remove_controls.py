"""Tests for removing a vehicle's controls once it no longer has the key."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from custom_components.rivian import helpers


def _entity(entity_id: str, disabled: bool = False) -> SimpleNamespace:
    return SimpleNamespace(
        entity_id=entity_id,
        domain=entity_id.split(".")[0],
        config_entry_id="entry",
        disabled_by="user" if disabled else None,
    )


def test_removes_controls_not_created() -> None:
    """Controls not created this load go; created and disabled ones stay."""
    entities = [
        _entity("lock.truck_doors"),  # not created: no key
        _entity("button.truck_precondition_cabin"),  # created without a key
        _entity("switch.truck_heated_wheel", disabled=True),
        _entity("sensor.truck_battery"),  # not a control
        _entity("cover.truck_frunk"),  # left over as restored
    ]
    states = {
        "button.truck_precondition_cabin": SimpleNamespace(attributes={}),
        "cover.truck_frunk": SimpleNamespace(attributes={"restored": True}),
    }
    hass = MagicMock()
    hass.states.get.side_effect = states.get
    registry = MagicMock()
    device_registry = MagicMock()
    device_registry.async_get_device_by_identifier.return_value = SimpleNamespace(
        id="device"
    )
    with (
        patch.object(
            helpers.dr, "async_get", return_value=device_registry, create=True
        ),
        patch.object(helpers.er, "async_get", return_value=registry, create=True),
        patch.object(
            helpers.er, "async_entries_for_device", return_value=entities, create=True
        ),
    ):
        helpers.async_remove_unprovided_entities(
            hass,
            SimpleNamespace(entry_id="entry"),
            "truck",
            ("button", "cover", "lock", "switch"),
        )

    assert [call.args[0] for call in registry.async_remove.call_args_list] == [
        "lock.truck_doors",
        "cover.truck_frunk",
    ]
