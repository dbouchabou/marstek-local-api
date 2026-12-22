"""Sensor platform for Marstek Local API."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import logging
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    PERCENTAGE,
    EntityCategory,
    UnitOfElectricCurrent,
    UnitOfElectricPotential,
    UnitOfEnergy,
    UnitOfPower,
    UnitOfTemperature,
    UnitOfTime,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DATA_COORDINATOR, DOMAIN
from .coordinator import MarstekDataUpdateCoordinator, MarstekMultiDeviceCoordinator
from .entity import CategoryUseMixin
from .device_capabilities import device_supports
from .sanitize import battery_state

_LOGGER = logging.getLogger(__name__)


@dataclass
class MarstekSensorEntityDescription(SensorEntityDescription):
    """Describes Marstek sensor entity.

    ``capability``: the entity is only created for models that have it (see
    device_capabilities.py). ``coordinator_fn``: value computed from the
    device coordinator itself instead of its data.
    """

    value_fn: Callable[[dict], Any] | None = None
    available_fn: Callable[[dict], bool] | None = None
    category: str | None = None
    capability: str | None = None
    coordinator_fn: Callable[[Any], Any] | None = None


def _native_value(
    description: MarstekSensorEntityDescription,
    device_coordinator: Any,
    data: dict,
) -> Any:
    """Value of a device sensor, None when its category is stale."""
    if description.coordinator_fn:
        return description.coordinator_fn(device_coordinator)
    if not description.value_fn:
        return None
    if description.category and not device_coordinator.is_category_fresh(description.category):
        return None
    return description.value_fn(data)


def _wh_to_kwh(value: float | int | None) -> float | None:
    """Convert a raw value in watt-hours to kilowatt-hours."""
    if value is None:
        return None
    try:
        return float(value) / 1000
    except (TypeError, ValueError):
        return None


def _available_capacity_kwh(data: dict) -> float | None:
    """Calculate remaining capacity in kilowatt-hours."""
    battery = data.get("battery", {})
    soc = battery.get("soc")
    rated = battery.get("rated_capacity")
    if soc is None or rated is None:
        return None
    try:
        return _wh_to_kwh((100 - float(soc)) * float(rated) / 100)
    except (TypeError, ValueError):
        return None


SENSOR_TYPES: tuple[MarstekSensorEntityDescription, ...] = (
    # Battery sensors
    MarstekSensorEntityDescription(
        key="battery_soc",
        name="State of charge",
        native_unit_of_measurement=PERCENTAGE,
        device_class=SensorDeviceClass.BATTERY,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: data.get("battery", {}).get("soc"),
        category="battery",
    ),
    MarstekSensorEntityDescription(
        key="battery_temperature",
        name="Battery temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: data.get("battery", {}).get("bat_temp"),
        category="battery",
    ),
    MarstekSensorEntityDescription(
        key="battery_capacity",
        name="Remaining capacity",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY_STORAGE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: _wh_to_kwh(data.get("battery", {}).get("bat_capacity")),
        category="battery",
    ),
    MarstekSensorEntityDescription(
        key="battery_rated_capacity",
        name="Rated capacity",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY_STORAGE,
        value_fn=lambda data: _wh_to_kwh(data.get("battery", {}).get("rated_capacity")),
        category="battery",
    ),
    MarstekSensorEntityDescription(
        key="battery_voltage",
        name="Voltage",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: data.get("battery", {}).get("bat_voltage"),
        category="battery",
        capability="bat_electrical",
    ),
    MarstekSensorEntityDescription(
        key="battery_current",
        name="Current",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: data.get("battery", {}).get("bat_current"),
        category="battery",
        capability="bat_electrical",
    ),
    MarstekSensorEntityDescription(
        key="battery_error_code",
        name="Error code",
        value_fn=lambda data: data.get("battery", {}).get("error_code"),
        category="battery",
        capability="bat_electrical",
    ),
    # Energy System sensors
    MarstekSensorEntityDescription(
        key="battery_power",
        name="Power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: data.get("es", {}).get("bat_power"),
        category="es",
    ),
    # Calculated battery sensors (Design Doc §174-202)
    MarstekSensorEntityDescription(
        key="battery_power_in",
        name="Power in",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: max(0, data.get("es", {}).get("bat_power", 0) or 0),
        category="es",
    ),
    MarstekSensorEntityDescription(
        key="battery_power_out",
        name="Power out",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: max(0, -(data.get("es", {}).get("bat_power", 0) or 0)),
        category="es",
    ),
    MarstekSensorEntityDescription(
        key="battery_state",
        name="State",
        value_fn=lambda data: battery_state(data.get("es", {}).get("bat_power")),
        category="es",
    ),
    MarstekSensorEntityDescription(
        key="battery_available_capacity",
        name="Available capacity",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY_STORAGE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_available_capacity_kwh,
        category="battery",
    ),
    MarstekSensorEntityDescription(
        key="grid_power",
        name="Grid power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: data.get("es", {}).get("ongrid_power"),
        category="es",
    ),
    MarstekSensorEntityDescription(
        key="offgrid_power",
        name="Off-grid power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: data.get("es", {}).get("offgrid_power"),
        category="es",
    ),
    MarstekSensorEntityDescription(
        key="pv_power_es",
        name="Solar power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: data.get("es", {}).get("pv_power"),
        category="es",
        capability="pv",
    ),
    MarstekSensorEntityDescription(
        key="total_pv_energy",
        name="Total solar energy",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        value_fn=lambda data: _wh_to_kwh(data.get("es", {}).get("total_pv_energy")),
        category="es",
        capability="pv",
    ),
    MarstekSensorEntityDescription(
        key="total_grid_import",
        name="Total grid import",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        value_fn=lambda data: _wh_to_kwh(data.get("es", {}).get("total_grid_input_energy")),
        category="es",
    ),
    MarstekSensorEntityDescription(
        key="total_grid_export",
        name="Total grid export",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        value_fn=lambda data: _wh_to_kwh(data.get("es", {}).get("total_grid_output_energy")),
        category="es",
    ),
    MarstekSensorEntityDescription(
        key="total_load_energy",
        name="Total load energy",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        value_fn=lambda data: _wh_to_kwh(data.get("es", {}).get("total_load_energy")),
        category="es",
    ),
    # Energy Meter / CT sensors
    MarstekSensorEntityDescription(
        key="ct_phase_a_power",
        name="CT phase A power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: data.get("em", {}).get("a_power"),
        category="em",
    ),
    MarstekSensorEntityDescription(
        key="ct_phase_b_power",
        name="CT phase B power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: data.get("em", {}).get("b_power"),
        category="em",
    ),
    MarstekSensorEntityDescription(
        key="ct_phase_c_power",
        name="CT phase C power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: data.get("em", {}).get("c_power"),
        category="em",
    ),
    MarstekSensorEntityDescription(
        key="ct_total_power",
        name="CT total power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: data.get("em", {}).get("total_power"),
        category="em",
    ),
    # WiFi sensors
    MarstekSensorEntityDescription(
        key="wifi_rssi",
        entity_category=EntityCategory.DIAGNOSTIC,
        name="WiFi signal strength",
        native_unit_of_measurement="dBm",
        device_class=SensorDeviceClass.SIGNAL_STRENGTH,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: data.get("wifi", {}).get("rssi"),
        category="wifi",
    ),
    MarstekSensorEntityDescription(
        key="wifi_ssid",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        name="WiFi SSID",
        value_fn=lambda data: data.get("wifi", {}).get("ssid"),
        category="wifi",
    ),
    MarstekSensorEntityDescription(
        key="wifi_ip",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        name="WiFi IP address",
        value_fn=lambda data: data.get("wifi", {}).get("sta_ip"),
        category="wifi",
    ),
    MarstekSensorEntityDescription(
        key="wifi_gateway",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        name="WiFi gateway",
        value_fn=lambda data: data.get("wifi", {}).get("sta_gate"),
        category="wifi",
    ),
    MarstekSensorEntityDescription(
        key="wifi_subnet",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        name="WiFi subnet mask",
        value_fn=lambda data: data.get("wifi", {}).get("sta_mask"),
        category="wifi",
    ),
    MarstekSensorEntityDescription(
        key="wifi_dns",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        name="WiFi DNS server",
        value_fn=lambda data: data.get("wifi", {}).get("sta_dns"),
        category="wifi",
    ),
    # Device info sensors
    MarstekSensorEntityDescription(
        key="device_model",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        name="Model",
        value_fn=lambda data: data.get("device", {}).get("device"),
        category="device",
    ),
    MarstekSensorEntityDescription(
        key="firmware_version",
        entity_category=EntityCategory.DIAGNOSTIC,
        name="Firmware version",
        value_fn=lambda data: data.get("device", {}).get("ver"),
        category="device",
    ),
    MarstekSensorEntityDescription(
        key="ble_mac",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        name="Bluetooth MAC",
        value_fn=lambda data: data.get("device", {}).get("ble_mac"),
        category="device",
    ),
    MarstekSensorEntityDescription(
        key="wifi_mac",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        name="WiFi MAC",
        value_fn=lambda data: data.get("device", {}).get("wifi_mac"),
        category="device",
    ),
    MarstekSensorEntityDescription(
        key="device_ip",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        name="IP address",
        value_fn=lambda data: data.get("device", {}).get("ip"),
        category="device",
    ),
    # Diagnostic sensors (Design Doc §556-576, §679-688)
    MarstekSensorEntityDescription(
        key="last_message_received",
        entity_category=EntityCategory.DIAGNOSTIC,
        name="Last message received",
        native_unit_of_measurement=UnitOfTime.SECONDS,
        device_class=SensorDeviceClass.DURATION,
        state_class=SensorStateClass.MEASUREMENT,
        coordinator_fn=lambda coordinator: coordinator.seconds_since_last_message(),
        category="_diagnostic",
    ),
    # Operating mode
    MarstekSensorEntityDescription(
        key="operating_mode",
        name="Operating mode",
        value_fn=lambda data: data.get("mode", {}).get("mode"),
        category="mode",
    ),
)

# PV sensors — only for devices that support PV.GetStatus.
# Per Marstek Open API Rev 2.0 §4.2: Venus A and Venus D have PV input;
# Venus C and Venus E do not. Use device_supports(model, "pv") to gate
# creation of these entities at setup time.
PV_SENSOR_TYPES: tuple[MarstekSensorEntityDescription, ...] = (
    MarstekSensorEntityDescription(
        key="pv_power",
        name="PV power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: data.get("pv", {}).get("pv_power"),
        category="pv",
        capability="pv",
    ),
    MarstekSensorEntityDescription(
        key="pv_voltage",
        name="PV voltage",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: data.get("pv", {}).get("pv_voltage"),
        category="pv",
        capability="pv",
    ),
    MarstekSensorEntityDescription(
        key="pv_current",
        name="PV current",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: data.get("pv", {}).get("pv_current"),
        category="pv",
        capability="pv",
    ),
)

# Aggregate sensors (multi-device only)
AGGREGATE_SENSOR_TYPES: tuple[MarstekSensorEntityDescription, ...] = (
    MarstekSensorEntityDescription(
        key="system_total_power",
        name="Total battery power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: data.get("aggregates", {}).get("total_battery_power"),
        category="aggregates",
    ),
    MarstekSensorEntityDescription(
        key="system_total_power_in",
        name="Total power in",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: data.get("aggregates", {}).get("total_power_in"),
        category="aggregates",
    ),
    MarstekSensorEntityDescription(
        key="system_total_power_out",
        name="Total power out",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: data.get("aggregates", {}).get("total_power_out"),
        category="aggregates",
    ),
    MarstekSensorEntityDescription(
        key="system_total_rated_capacity",
        name="Total rated capacity",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY_STORAGE,
        value_fn=lambda data: _wh_to_kwh(data.get("aggregates", {}).get("total_rated_capacity")),
        category="aggregates",
    ),
    MarstekSensorEntityDescription(
        key="system_total_remaining_capacity",
        name="Total remaining capacity",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY_STORAGE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: _wh_to_kwh(data.get("aggregates", {}).get("total_remaining_capacity")),
        category="aggregates",
    ),
    MarstekSensorEntityDescription(
        key="system_total_available_capacity",
        name="Total available capacity",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY_STORAGE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: _wh_to_kwh(data.get("aggregates", {}).get("total_available_capacity")),
        category="aggregates",
    ),
    MarstekSensorEntityDescription(
        key="system_average_soc",
        name="Average state of charge",
        native_unit_of_measurement=PERCENTAGE,
        device_class=SensorDeviceClass.BATTERY,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: data.get("aggregates", {}).get("average_soc"),
        category="aggregates",
    ),
    MarstekSensorEntityDescription(
        key="system_combined_state",
        name="Combined state",
        value_fn=lambda data: data.get("aggregates", {}).get("combined_state"),
        category="aggregates",
    ),
    MarstekSensorEntityDescription(
        key="system_total_solar_power",
        name="Total solar power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: data.get("aggregates", {}).get("total_solar_power"),
        category="aggregates",
        capability="pv",
    ),
    MarstekSensorEntityDescription(
        key="system_total_pv_energy",
        name="Total solar energy",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        value_fn=lambda data: _wh_to_kwh(data.get("aggregates", {}).get("total_pv_energy")),
        category="aggregates",
        capability="pv",
    ),
    MarstekSensorEntityDescription(
        key="system_total_grid_power",
        name="Total grid power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: data.get("aggregates", {}).get("total_grid_power"),
        category="aggregates",
    ),
    MarstekSensorEntityDescription(
        key="system_total_grid_import",
        name="Total grid import",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        value_fn=lambda data: _wh_to_kwh(data.get("aggregates", {}).get("total_grid_import")),
        category="aggregates",
    ),
    MarstekSensorEntityDescription(
        key="system_total_grid_export",
        name="Total grid export",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        value_fn=lambda data: _wh_to_kwh(data.get("aggregates", {}).get("total_grid_export")),
        category="aggregates",
    ),
    MarstekSensorEntityDescription(
        key="system_total_load_energy",
        name="Total load energy",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        value_fn=lambda data: _wh_to_kwh(data.get("aggregates", {}).get("total_load_energy")),
        category="aggregates",
    ),
    MarstekSensorEntityDescription(
        key="system_total_offgrid_power",
        name="Total off-grid power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: data.get("aggregates", {}).get("total_offgrid_power"),
        category="aggregates",
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Marstek sensor based on a config entry."""
    coordinator = hass.data[DOMAIN][entry.entry_id][DATA_COORDINATOR]

    entities = []

    # Check if multi-device or single-device mode
    if isinstance(coordinator, MarstekMultiDeviceCoordinator):
        # Multi-device mode - create sensors for each device + aggregate sensors
        for mac in coordinator.get_device_macs():
            device_coordinator = coordinator.device_coordinators[mac]
            device_data = next(d for d in coordinator.devices if (d.get("ble_mac") or d.get("wifi_mac")) == mac)

            # Only the sensors this model can fill (device_capabilities.py).
            for description in _device_descriptions(device_coordinator.device_model):
                entities.append(
                    MarstekMultiDeviceSensor(
                        coordinator=coordinator,
                        device_coordinator=device_coordinator,
                        entity_description=description,
                        device_mac=mac,
                        device_data=device_data,
                    )
                )

        # Add aggregate/system sensors
        # Create a synthetic unique ID for the system device
        all_macs = sorted(coordinator.get_device_macs())
        system_unique_id = "_".join(all_macs)

        for description in AGGREGATE_SENSOR_TYPES:
            if description.capability and not coordinator.any_device_supports(description.capability):
                continue
            entities.append(
                MarstekAggregateSensor(
                    coordinator=coordinator,
                    entity_description=description,
                    system_unique_id=system_unique_id,
                    device_count=len(all_macs),
                )
            )

    else:
        # Single device mode (legacy)
        for description in _device_descriptions(coordinator.device_model):
            entities.append(
                MarstekSensor(
                    coordinator=coordinator,
                    entity_description=description,
                    entry=entry,
                )
            )

    async_add_entities(entities)


def _device_descriptions(device_model: str) -> list[MarstekSensorEntityDescription]:
    """Per-device sensor descriptions supported by this model."""
    return [
        description
        for description in SENSOR_TYPES + PV_SENSOR_TYPES
        if device_supports(device_model, description.capability)
    ]


class MarstekSensor(CategoryUseMixin, CoordinatorEntity, SensorEntity):
    """Representation of a Marstek sensor."""

    entity_description: MarstekSensorEntityDescription

    def __init__(
        self,
        coordinator: MarstekDataUpdateCoordinator,
        entity_description: MarstekSensorEntityDescription,
        entry: ConfigEntry,
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator)
        self.entity_description = entity_description
        self._category_coordinator = coordinator
        self._attr_has_entity_name = True
        device_mac = entry.data.get("ble_mac") or entry.data.get("wifi_mac")
        self._attr_unique_id = f"{device_mac}_{entity_description.key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, device_mac)},
            name=f"Marstek {entry.data['device']}",
            manufacturer="Marstek",
            model=entry.data["device"],
            sw_version=str(entry.data.get("firmware", "Unknown")),
        )

    @property
    def native_value(self):
        """Return the state of the sensor."""
        return _native_value(self.entity_description, self.coordinator, self.coordinator.data)

    @property
    def available(self) -> bool:
        """Return if entity is available - keep sensors available if we have data."""
        if self.entity_description.available_fn:
            return self.entity_description.available_fn(self.coordinator.data)
        # Keep entity available if we have any data at all (prevents "unknown" on transient failures)
        return self.coordinator.data is not None and len(self.coordinator.data) > 0


class MarstekMultiDeviceSensor(CategoryUseMixin, CoordinatorEntity, SensorEntity):
    """Representation of a Marstek sensor in multi-device mode."""

    entity_description: MarstekSensorEntityDescription

    def __init__(
        self,
        coordinator: MarstekMultiDeviceCoordinator,
        device_coordinator: MarstekDataUpdateCoordinator,
        entity_description: MarstekSensorEntityDescription,
        device_mac: str,
        device_data: dict,
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator)
        self.entity_description = entity_description
        self.device_coordinator = device_coordinator
        self._category_coordinator = device_coordinator
        self.device_mac = device_mac
        self._attr_has_entity_name = True
        self._attr_unique_id = f"{device_mac}_{entity_description.key}"

        # Extract last 4 chars of MAC for device name differentiation
        mac_suffix = device_mac.replace(":", "")[-4:]

        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, device_mac)},
            name=f"Marstek {device_data.get('device', 'Device')} {mac_suffix}",
            manufacturer="Marstek",
            model=device_data.get("device", "Unknown"),
            sw_version=str(device_data.get("firmware", "Unknown")),
        )

    @property
    def native_value(self):
        """Return the state of the sensor."""
        return _native_value(
            self.entity_description,
            self.device_coordinator,
            self.coordinator.get_device_data(self.device_mac),
        )

    @property
    def available(self) -> bool:
        """Return if entity is available - keep sensors available if we have data."""
        if self.entity_description.available_fn:
            device_data = self.coordinator.get_device_data(self.device_mac)
            return self.entity_description.available_fn(device_data)
        # Keep entity available if device has any data at all (prevents "unknown" on transient failures)
        device_data = self.coordinator.get_device_data(self.device_mac)
        return device_data is not None and len(device_data) > 0


class MarstekAggregateSensor(CoordinatorEntity, SensorEntity):
    """Representation of an aggregate Marstek sensor across multiple devices."""

    entity_description: MarstekSensorEntityDescription

    def __init__(
        self,
        coordinator: MarstekMultiDeviceCoordinator,
        entity_description: MarstekSensorEntityDescription,
        system_unique_id: str,
        device_count: int,
    ) -> None:
        """Initialize the aggregate sensor."""
        super().__init__(coordinator)
        self.entity_description = entity_description
        self._attr_has_entity_name = True
        self._attr_unique_id = f"{system_unique_id}_{entity_description.key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"system_{system_unique_id}")},
            name="Marstek System",
            manufacturer="Marstek",
            model="System",
        )

    @property
    def native_value(self):
        """Return the state of the sensor."""
        if self.entity_description.value_fn:
            return self.entity_description.value_fn(self.coordinator.data)
        return None

    @property
    def available(self) -> bool:
        """Return if entity is available - keep sensors available if we have data."""
        if self.entity_description.available_fn:
            return self.entity_description.available_fn(self.coordinator.data)
        # Keep entity available if we have any aggregate data (prevents "unknown" on transient failures)
        aggregates = self.coordinator.data.get("aggregates", {})
        return aggregates is not None and len(aggregates) > 0