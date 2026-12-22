"""Device registry calls that differ between Home Assistant 2026.2 and 2026.12.

From 2026.12 a device belongs to a single config entry (``config_entry_id``)
and identifiers are unique per config entry only: ``config_entries`` and
``async_get_device`` are deprecated (removed in 2027). One helper per call,
with the older API as fallback.
"""
from __future__ import annotations

from homeassistant.helpers import device_registry as dr

from .const import DOMAIN


def device_config_entry_ids(device: dr.DeviceEntry) -> set[str]:
    """Config entries a device belongs to."""
    entry_id = getattr(device, "config_entry_id", None)  # 2026.12+
    if entry_id is not None:
        return {entry_id}
    return set(device.config_entries)


def device_by_identifier(
    registry: dr.DeviceRegistry, identifier: str, config_entry_id: str | None
) -> dr.DeviceEntry | None:
    """Device ``(DOMAIN, identifier)`` of a config entry."""
    by_identifier = getattr(registry, "async_get_device_by_identifier", None)
    if by_identifier is not None:  # 2026.12+
        if config_entry_id is None:
            return None
        return by_identifier((DOMAIN, identifier), config_entry_id)
    return registry.async_get_device(identifiers={(DOMAIN, identifier)})
