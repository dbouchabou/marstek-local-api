"""The Marstek Local API integration."""
from __future__ import annotations

import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady

from .api import MarstekUDPClient
from .const import (
    CONF_PORT,
    DATA_COORDINATOR,
    DEFAULT_MAX_FAILURES,
    DEFAULT_PORT,
    DEFAULT_REQUEST_DELAY,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
)
from .coordinator import (
    MarstekDataUpdateCoordinator,
    MarstekMultiDeviceCoordinator,
)
from .services import async_setup_services, async_unload_services

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [Platform.SENSOR, Platform.BINARY_SENSOR, Platform.BUTTON]


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Marstek Local API from a config entry."""
    hass.data.setdefault(DOMAIN, {})

    scan_interval = entry.options.get("scan_interval", DEFAULT_SCAN_INTERVAL)
    request_delay = entry.options.get("request_delay", DEFAULT_REQUEST_DELAY)
    max_failures = entry.options.get("max_failures", DEFAULT_MAX_FAILURES)

    if "devices" in entry.data:
        # Multi-device mode
        _LOGGER.info(
            "Setting up multi-device entry with %d devices "
            "(scan_interval=%ds, request_delay=%.2fs, max_failures=%d)",
            len(entry.data["devices"]), scan_interval, request_delay, max_failures,
        )

        coordinator = MarstekMultiDeviceCoordinator(
            hass,
            devices=entry.data["devices"],
            scan_interval=scan_interval,
            config_entry=entry,
        )

        await coordinator.async_setup()
        await coordinator.async_config_entry_first_refresh()

    else:
        # Single device mode
        _LOGGER.info(
            "Setting up single-device entry "
            "(scan_interval=%ds, request_delay=%.2fs, max_failures=%d)",
            scan_interval, request_delay, max_failures,
        )

        api = MarstekUDPClient(
            hass,
            host=entry.data[CONF_HOST],
            remote_port=entry.data.get(CONF_PORT, DEFAULT_PORT),
            request_delay=request_delay,
            failures_before_unavailable=max_failures,
        )

        try:
            await api.connect()
        except Exception as err:
            raise ConfigEntryNotReady(
                f"Failed to connect to Marstek device at {entry.data[CONF_HOST]}: {err}"
            ) from err

        coordinator = MarstekDataUpdateCoordinator(
            hass,
            api,
            device_name=entry.data.get("device", "Marstek Device"),
            firmware_version=entry.data.get("firmware", 0),
            device_model=entry.data.get("device", ""),
            scan_interval=scan_interval,
            config_entry=entry,
        )

        await coordinator.async_config_entry_first_refresh()

    hass.data[DOMAIN][entry.entry_id] = {
        DATA_COORDINATOR: coordinator,
    }

    if len(hass.data[DOMAIN]) == 1:
        await async_setup_services(hass)

    # Forward platforms BEFORE registering the update listener, so an options
    # change cannot race a half-set-up entry.
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    entry.async_on_unload(entry.add_update_listener(async_reload_entry))

    return True


async def async_reload_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload the config entry when options or devices change.

    A coordinator that only stores a new firmware version sets
    ``skip_reload``: reloading would make every entity unavailable for
    nothing.
    """
    entry_data = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    if entry_data and entry_data.pop("skip_reload", False):
        _LOGGER.debug("Config entry %s updated by the integration, no reload", entry.entry_id)
        return
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry.

    Always tears down coordinator(s) and APIs, even if platform unload fails,
    so we don't leak UDP sockets or background tasks.
    """
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)

    entry_data = hass.data.get(DOMAIN, {}).pop(entry.entry_id, None)
    if entry_data:
        coordinator = entry_data.get(DATA_COORDINATOR)

        if isinstance(coordinator, MarstekMultiDeviceCoordinator):
            # Shut down each device coordinator's background refresh, then
            # disconnect its API. Order matters: stop polling first, then close.
            for device_coordinator in coordinator.device_coordinators.values():
                try:
                    await device_coordinator.async_shutdown()
                except Exception as err:  # pylint: disable=broad-except
                    _LOGGER.warning("Error shutting down device coordinator: %s", err)
                try:
                    await device_coordinator.api.disconnect()
                except Exception as err:  # pylint: disable=broad-except
                    _LOGGER.warning("Error disconnecting device API: %s", err)
            try:
                await coordinator.async_shutdown()
            except Exception as err:  # pylint: disable=broad-except
                _LOGGER.warning("Error shutting down multi-device coordinator: %s", err)
        elif coordinator is not None:
            try:
                await coordinator.async_shutdown()
            except Exception as err:  # pylint: disable=broad-except
                _LOGGER.warning("Error shutting down coordinator: %s", err)
            try:
                await coordinator.api.disconnect()
            except Exception as err:  # pylint: disable=broad-except
                _LOGGER.warning("Error disconnecting API: %s", err)

    if not hass.data.get(DOMAIN):
        await async_unload_services(hass)

    return unload_ok