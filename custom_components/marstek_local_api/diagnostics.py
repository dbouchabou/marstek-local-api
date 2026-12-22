"""Diagnostics support for Marstek Local API."""
from __future__ import annotations

import time
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.redact import async_redact_data

from .coordinator import MarstekConfigEntry, MarstekDataUpdateCoordinator

# Network identity of the batteries and of the home network. The device
# name ends with the last MAC digits; "src" (answer envelope) holds the MAC.
TO_REDACT = {
    "title",
    "device_name",
    "src",
    "wifi_mac",
    "ble_mac",
    "ip",
    "sta_ip",
    "sta_gate",
    "sta_dns",
    "wifi_name",
    "ssid",
}


def _command_compatibility_summary(command_stats: dict[str, Any]) -> dict[str, Any]:
    """Generate compatibility summary from command statistics."""
    supported = []
    unsupported = []
    unknown = []

    for method, stats in command_stats.items():
        support_status = stats.get("supported")
        if support_status is True:
            supported.append(method)
        elif support_status is False:
            unsupported.append(method)
        else:
            unknown.append(method)

    return {
        "supported_commands": supported,
        "unsupported_commands": unsupported,
        "unknown_commands": unknown,
        "support_ratio": f"{len(supported)}/{len(command_stats)}",
    }


def _seconds_ago(timestamps: dict[str, float], now: float) -> dict[str, float]:
    return {category: round(now - stamp, 1) for category, stamp in sorted(timestamps.items())}


def _battery_snapshot(coordinator: MarstekDataUpdateCoordinator) -> dict[str, Any]:
    """Diagnostics of one battery (not redacted yet)."""
    data = coordinator.data or {}
    device_info = data.get("device", {})
    command_stats = coordinator.api.get_all_command_stats()
    api = coordinator.api
    now = time.time()

    return {
        # Device identification
        "device_model": device_info.get("device") or coordinator.device_model,
        "firmware_version": device_info.get("ver") or coordinator.firmware_version,
        "ble_mac": device_info.get("ble_mac"),
        "wifi_mac": device_info.get("wifi_mac"),
        "wifi_name": device_info.get("wifi_name"),
        "ip": device_info.get("ip"),

        # Coordinator info
        "device_name": coordinator.name,
        "target_interval": coordinator.scan_interval,
        "measured_interval": coordinator.actual_interval,
        "poll_count": coordinator.update_count,
        "last_update_started": coordinator.last_update_start,
        "seconds_since_last_message": coordinator.seconds_since_last_message(),
        "seconds_since_last_read": _seconds_ago(coordinator.category_last_read, now),
        "seconds_since_last_update": _seconds_ago(coordinator.category_last_updated, now),
        "reachable": coordinator.is_reachable,
        "circuit_breaker": {
            "state": api.breaker_state,
            "available": api.is_available,
            "consecutive_failures": api.consecutive_failures,
            "failures_before_unavailable": api.failures_before_unavailable,
        },

        # Current sensor data
        "sensor_data": data,

        # Diagnostic payload
        "diagnostic_payload": data.get("_diagnostic"),

        # Command compatibility matrix
        "command_compatibility": command_stats,
        "compatibility_summary": _command_compatibility_summary(command_stats),
    }


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: MarstekConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry (one battery or several)."""
    coordinator = entry.runtime_data.coordinator
    system_data = coordinator.data or {}
    return async_redact_data(
        {
            "entry": {
                "title": entry.title,
                "device_count": len(coordinator.device_coordinators),
                "has_system_device": coordinator.has_system_device,
            },
            "system": {
                "requested_interval": coordinator.scan_interval,
                "publication_count": coordinator.update_count,
                "aggregates": system_data.get("aggregates"),
            },
            # A list, not a dict keyed by MAC: keys are not redacted.
            "devices": [
                _battery_snapshot(device_coordinator)
                for device_coordinator in coordinator.device_coordinators.values()
            ],
        },
        TO_REDACT,
    )
