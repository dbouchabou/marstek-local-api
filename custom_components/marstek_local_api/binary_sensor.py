"""Binary sensor platform for Marstek Local API."""
from __future__ import annotations

from dataclasses import dataclass

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import BLE_STATE_CONNECT, CT_STATE_CONNECTED
from .coordinator import MarstekConfigEntry
from .entity import MarstekBatteryEntity, MarstekEntityDescription, battery_entities


@dataclass(frozen=True, kw_only=True)
class MarstekBinarySensorEntityDescription(
    MarstekEntityDescription, BinarySensorEntityDescription
):
    """Describes a Marstek binary sensor."""


def _is(data: dict, category: str, field: str, expected: object) -> bool | None:
    """Whether a field has the expected value, None when it is missing."""
    value = data.get(category, {}).get(field)
    return None if value is None else value == expected


BINARY_SENSOR_TYPES: tuple[MarstekBinarySensorEntityDescription, ...] = (
    # Battery charging/discharging flags
    MarstekBinarySensorEntityDescription(
        key="charging_enabled",
        name="Charging enabled",
        # A permission, not a charging state: no BATTERY_CHARGING class.
        value_fn=lambda data: data.get("battery", {}).get("charg_flag"),
        category="battery",
    ),
    MarstekBinarySensorEntityDescription(
        key="discharging_enabled",
        name="Discharging enabled",
        value_fn=lambda data: data.get("battery", {}).get("dischrg_flag"),
        category="battery",
    ),
    # Bluetooth connection
    MarstekBinarySensorEntityDescription(
        key="bluetooth_connected",
        name="Bluetooth connected",
        device_class=BinarySensorDeviceClass.CONNECTIVITY,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda data: _is(data, "ble", "state", BLE_STATE_CONNECT),
        category="ble",
    ),
    # CT connection
    MarstekBinarySensorEntityDescription(
        key="ct_connected",
        name="CT connected",
        device_class=BinarySensorDeviceClass.CONNECTIVITY,
        value_fn=lambda data: _is(data, "em", "ct_state", CT_STATE_CONNECTED),
        category="em",
    ),
    # Battery answering (lot 2, function D); itself always available.
    MarstekBinarySensorEntityDescription(
        key="reachable",
        name="Reachable",
        device_class=BinarySensorDeviceClass.CONNECTIVITY,
        entity_category=EntityCategory.DIAGNOSTIC,
        coordinator_fn=lambda coordinator: coordinator.reachable_state,
        # Only the breaker state (changes rarely): the seconds since the last
        # answer are the "Last message received" sensor, and as an attribute
        # they would write a state at every publication.
        attributes_fn=lambda coordinator: {"circuit_breaker": coordinator.api.breaker_state},
        always_available=True,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: MarstekConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the binary sensors of every battery."""
    async_add_entities(
        battery_entities(entry.runtime_data.coordinator, MarstekBinarySensor, BINARY_SENSOR_TYPES)
    )


class MarstekBinarySensor(MarstekBatteryEntity, BinarySensorEntity):
    """Binary sensor of one battery."""

    entity_description: MarstekBinarySensorEntityDescription

    @property
    def is_on(self) -> bool | None:
        """Return true if the binary sensor is on; unknown when its category is stale."""
        return self._value()
