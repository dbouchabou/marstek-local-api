"""Button platform for Marstek Local API."""
from __future__ import annotations

import logging

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import (
    DATA_COORDINATOR,
    DOMAIN,
    MODE_AI,
    MODE_AUTO,
    MODE_MANUAL,
)
from .coordinator import MarstekDataUpdateCoordinator, MarstekMultiDeviceCoordinator

_LOGGER = logging.getLogger(__name__)

DEFAULT_MANUAL_MODE_CFG: dict[str, int | str] = {
    "time_num": 9,
    "start_time": "00:00",
    "end_time": "00:00",
    "week_set": 0,
    "power": 0,
    "enable": 0,
}


def mode_config(mode: str) -> dict:
    """ES.SetMode configuration sent by a mode button."""
    if mode == MODE_AUTO:
        return {"mode": MODE_AUTO, "auto_cfg": {"enable": 1}}
    if mode == MODE_AI:
        return {"mode": MODE_AI, "ai_cfg": {"enable": 1}}
    if mode == MODE_MANUAL:
        return {"mode": MODE_MANUAL, "manual_cfg": dict(DEFAULT_MANUAL_MODE_CFG)}
    return {}


class _ModePressMixin:
    """Press handler shared by single- and multi-device mode buttons."""

    _mode: str
    _device_coordinator: MarstekDataUpdateCoordinator

    async def async_press(self) -> None:
        """Send the mode change; errors are raised as HomeAssistantError."""
        await self._device_coordinator.async_set_mode(mode_config(self._mode))


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Marstek buttons based on a config entry."""
    coordinator = hass.data[DOMAIN][entry.entry_id][DATA_COORDINATOR]

    entities = []

    # Check if multi-device or single-device mode
    if isinstance(coordinator, MarstekMultiDeviceCoordinator):
        # Multi-device mode - create button entities for each device
        for mac in coordinator.get_device_macs():
            device_coordinator = coordinator.device_coordinators[mac]
            device_data = next(d for d in coordinator.devices if (d.get("ble_mac") or d.get("wifi_mac")) == mac)

            entities.extend([
                MarstekMultiDeviceAutoModeButton(
                    coordinator=coordinator,
                    device_coordinator=device_coordinator,
                    device_mac=mac,
                    device_data=device_data,
                ),
                MarstekMultiDeviceAIModeButton(
                    coordinator=coordinator,
                    device_coordinator=device_coordinator,
                    device_mac=mac,
                    device_data=device_data,
                ),
                MarstekMultiDeviceManualModeButton(
                    coordinator=coordinator,
                    device_coordinator=device_coordinator,
                    device_mac=mac,
                    device_data=device_data,
                ),
            ])
    else:
        # Single device mode
        entities.extend([
            MarstekAutoModeButton(coordinator, entry),
            MarstekAIModeButton(coordinator, entry),
            MarstekManualModeButton(coordinator, entry),
        ])

    async_add_entities(entities)


class MarstekModeButton(_ModePressMixin, CoordinatorEntity, ButtonEntity):
    """Base class for Marstek mode buttons."""

    def __init__(
        self,
        coordinator: MarstekDataUpdateCoordinator,
        entry: ConfigEntry,
        mode: str,
        name: str,
        icon: str,
    ) -> None:
        """Initialize the button."""
        super().__init__(coordinator)
        self._device_coordinator = coordinator
        self._mode = mode
        self._attr_has_entity_name = True
        device_mac = entry.data.get("ble_mac") or entry.data.get("wifi_mac")
        self._attr_unique_id = f"{device_mac}_{mode.lower()}_mode_button"
        self._attr_name = name
        self._attr_icon = icon
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, device_mac)},
            name=f"Marstek {entry.data['device']}",
            manufacturer="Marstek",
            model=entry.data["device"],
            sw_version=str(entry.data.get("firmware", "Unknown")),
        )

    @property
    def available(self) -> bool:
        """Return if entity is available."""
        return self.coordinator.data is not None and len(self.coordinator.data) > 0


class MarstekAutoModeButton(MarstekModeButton):
    """Button to switch to Auto mode."""

    def __init__(
        self,
        coordinator: MarstekDataUpdateCoordinator,
        entry: ConfigEntry,
    ) -> None:
        """Initialize the Auto mode button."""
        super().__init__(coordinator, entry, MODE_AUTO, "Auto mode", "mdi:auto-mode")


class MarstekAIModeButton(MarstekModeButton):
    """Button to switch to AI mode."""

    def __init__(
        self,
        coordinator: MarstekDataUpdateCoordinator,
        entry: ConfigEntry,
    ) -> None:
        """Initialize the AI mode button."""
        super().__init__(coordinator, entry, MODE_AI, "AI mode", "mdi:brain")


class MarstekManualModeButton(MarstekModeButton):
    """Button to switch to Manual mode."""

    def __init__(
        self,
        coordinator: MarstekDataUpdateCoordinator,
        entry: ConfigEntry,
    ) -> None:
        """Initialize the Manual mode button."""
        super().__init__(coordinator, entry, MODE_MANUAL, "Manual mode", "mdi:calendar-clock")


class MarstekMultiDeviceModeButton(_ModePressMixin, CoordinatorEntity, ButtonEntity):
    """Base class for Marstek mode buttons in multi-device mode."""

    def __init__(
        self,
        coordinator: MarstekMultiDeviceCoordinator,
        device_coordinator: MarstekDataUpdateCoordinator,
        device_mac: str,
        device_data: dict,
        mode: str,
        name: str,
        icon: str,
    ) -> None:
        """Initialize the button."""
        super().__init__(coordinator)
        self.device_coordinator = device_coordinator
        self._device_coordinator = device_coordinator
        self.device_mac = device_mac
        self._mode = mode
        self._attr_has_entity_name = True
        self._attr_unique_id = f"{device_mac}_{mode.lower()}_mode_button"
        self._attr_name = name
        self._attr_icon = icon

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
    def available(self) -> bool:
        """Return if entity is available."""
        device_data = self.coordinator.get_device_data(self.device_mac)
        return device_data is not None and len(device_data) > 0


class MarstekMultiDeviceAutoModeButton(MarstekMultiDeviceModeButton):
    """Button to switch to Auto mode in multi-device mode."""

    def __init__(
        self,
        coordinator: MarstekMultiDeviceCoordinator,
        device_coordinator: MarstekDataUpdateCoordinator,
        device_mac: str,
        device_data: dict,
    ) -> None:
        """Initialize the Auto mode button."""
        super().__init__(
            coordinator, device_coordinator, device_mac, device_data, MODE_AUTO, "Auto mode", "mdi:auto-mode"
        )


class MarstekMultiDeviceAIModeButton(MarstekMultiDeviceModeButton):
    """Button to switch to AI mode in multi-device mode."""

    def __init__(
        self,
        coordinator: MarstekMultiDeviceCoordinator,
        device_coordinator: MarstekDataUpdateCoordinator,
        device_mac: str,
        device_data: dict,
    ) -> None:
        """Initialize the AI mode button."""
        super().__init__(
            coordinator, device_coordinator, device_mac, device_data, MODE_AI, "AI mode", "mdi:brain"
        )


class MarstekMultiDeviceManualModeButton(MarstekMultiDeviceModeButton):
    """Button to switch to Manual mode in multi-device mode."""

    def __init__(
        self,
        coordinator: MarstekMultiDeviceCoordinator,
        device_coordinator: MarstekDataUpdateCoordinator,
        device_mac: str,
        device_data: dict,
    ) -> None:
        """Initialize the Manual mode button."""
        super().__init__(
            coordinator, device_coordinator, device_mac, device_data, MODE_MANUAL, "Manual mode", "mdi:calendar-clock"
        )
