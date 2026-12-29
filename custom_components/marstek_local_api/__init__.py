"""The Marstek Local API integration."""
from __future__ import annotations

from collections.abc import Iterable
import logging

from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv, issue_registry as ir
from homeassistant.helpers.device_registry import DeviceEntry
from homeassistant.helpers.typing import ConfigType

from .const import (
    DEFAULT_MAX_FAILURES,
    DEFAULT_REQUEST_DELAY,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
)
from .coordinator import (
    MarstekConfigEntry,
    MarstekRuntimeData,
    MarstekSystemCoordinator,
    counters_store,
    entry_identifiers,
    identity_issue_id,
    loaded_entries,
)
from .services import async_setup_services

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [Platform.SENSOR, Platform.BINARY_SENSOR, Platform.BUTTON]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the services, whatever the state of the entries."""
    async_setup_services(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: MarstekConfigEntry) -> bool:
    """Set up Marstek Local API from a config entry (one or several batteries)."""
    scan_interval = entry.options.get("scan_interval", DEFAULT_SCAN_INTERVAL)
    coordinator = MarstekSystemCoordinator(hass, entry, scan_interval)
    _LOGGER.info(
        "Setting up entry with %d device(s) "
        "(scan_interval=%ds, request_delay=%.2fs, max_failures=%d)",
        len(coordinator.batteries),
        scan_interval,
        entry.options.get("request_delay", DEFAULT_REQUEST_DELAY),
        entry.options.get("max_failures", DEFAULT_MAX_FAILURES),
    )

    try:
        # Sockets, saved counters (loaded before any value is published),
        # battery coordinators: nothing here waits for a battery.
        await coordinator.async_setup()

        entry.runtime_data = MarstekRuntimeData(coordinator=coordinator)
        # Registry of loaded entries, so that services find their batteries.
        hass.data.setdefault(DOMAIN, {})[entry.entry_id] = entry

        # Forward platforms BEFORE registering the update listener, so an
        # options change cannot race a half-set-up entry.
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
        # Entities exist and declared their categories: start every
        # battery's clock (first poll in the background).
        coordinator.async_start()
    except Exception:
        # No socket nor registered entry left behind by a failed setup.
        await _async_teardown(hass, entry, coordinator)
        raise

    entry.async_on_unload(entry.add_update_listener(async_reload_entry))

    return True


async def async_reload_entry(hass: HomeAssistant, entry: MarstekConfigEntry) -> None:
    """Reload the config entry when options or devices change.

    A coordinator that only stores a new firmware version sets
    ``skip_reload``: reloading would make every entity unavailable for
    nothing.
    """
    if entry.entry_id in loaded_entries(hass) and entry.runtime_data.skip_reload:
        entry.runtime_data.skip_reload = False
        _LOGGER.debug("Config entry %s updated by the integration, no reload", entry.entry_id)
        return
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: MarstekConfigEntry) -> bool:
    """Unload a config entry.

    Always tears down the coordinators and APIs, even if platform unload
    fails, so we don't leak UDP sockets or background tasks.
    """
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    coordinator = entry.runtime_data.coordinator
    await _async_teardown(hass, entry, coordinator)
    # Batteries just removed by the options.
    _delete_identity_issues(
        hass, {battery.key for battery in coordinator.batteries} - entry_identifiers(entry.data)
    )
    return unload_ok


async def async_remove_entry(hass: HomeAssistant, entry: MarstekConfigEntry) -> None:
    """Delete the saved energy counters and the repair issues of a removed entry."""
    await counters_store(hass, entry.entry_id).async_remove()
    _delete_identity_issues(hass, entry_identifiers(entry.data))


def _delete_identity_issues(hass: HomeAssistant, keys: Iterable[str | None]) -> None:
    """Forget the identity issues of batteries that are no longer configured."""
    for key in keys:
        ir.async_delete_issue(hass, DOMAIN, identity_issue_id(key))


async def async_remove_config_entry_device(
    hass: HomeAssistant, entry: MarstekConfigEntry, device: DeviceEntry
) -> bool:
    """Allow deleting a device that is no longer a configured battery nor the system."""
    return not any(
        (DOMAIN, identifier) in device.identifiers
        for identifier in entry_identifiers(entry.data)
    )


async def _async_teardown(
    hass: HomeAssistant, entry: MarstekConfigEntry, coordinator: MarstekSystemCoordinator
) -> None:
    """Close the batteries' sockets, forget the entry."""
    loaded_entries(hass).pop(entry.entry_id, None)
    await coordinator.async_close()
