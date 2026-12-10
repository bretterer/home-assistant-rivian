"""Tests for removing a vehicle's controls once it no longer has the key."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from custom_components.rivian import helpers


def _entity(entity_id: str, key: str, disabled: bool = False) -> SimpleNamespace:
    return SimpleNamespace(
        entity_id=entity_id,
        unique_id=f"VIN-{key}",
        domain=entity_id.split(".")[0],
        config_entry_id="entry",
        disabled_by="user" if disabled else None,
    )


def test_removes_controls_not_created() -> None:
    """Controls not created this load go; created, disabled and other ones stay."""
    entities = [
        _entity("lock.truck_doors", "closures"),  # not created: no key
        _entity("button.truck_wake", "wake"),  # created, so it has a state
        _entity("switch.truck_heated_wheel", "steering_wheel_heat", disabled=True),
        _entity("sensor.truck_battery", "battery"),  # not a control
        _entity("cover.truck_frunk", "front_trunk"),  # left over as restored
        # not a control, and only added once its schedule arrives
        _entity("switch.truck_departure", "departure_schedule_1"),
    ]
    states = {
        "button.truck_wake": SimpleNamespace(attributes={}),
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
            "VIN",
            {
                "button": {"wake"},
                "cover": {"front_trunk"},
                "lock": {"closures"},
                "switch": {"steering_wheel_heat"},
            },
        )

    assert [call.args[0] for call in registry.async_remove.call_args_list] == [
        "lock.truck_doors",
        "cover.truck_frunk",
    ]
