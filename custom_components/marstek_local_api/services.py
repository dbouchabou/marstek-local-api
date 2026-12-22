"""Service helpers for the Marstek Local API integration."""
from __future__ import annotations

import asyncio
import logging
from datetime import time

import voluptuous as vol

from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr

from .const import (
    DOMAIN,
    MAX_SCHEDULE_SLOTS,
    MODE_MANUAL,
    MODE_PASSIVE,
    SERVICE_CLEAR_MANUAL_SCHEDULES,
    SERVICE_REQUEST_SYNC,
    SERVICE_SET_MANUAL_SCHEDULE,
    SERVICE_SET_MANUAL_SCHEDULES,
    SERVICE_SET_PASSIVE_MODE,
    WEEKDAY_MAP,
)
from .coordinator import MarstekConfigEntry, MarstekDataUpdateCoordinator, loaded_entries
from .device_capabilities import max_power_w, schedule_slot_count
from .ha_compat import device_config_entry_ids

_LOGGER = logging.getLogger(__name__)

SERVICES = (
    SERVICE_REQUEST_SYNC,
    SERVICE_SET_MANUAL_SCHEDULE,
    SERVICE_SET_MANUAL_SCHEDULES,
    SERVICE_CLEAR_MANUAL_SCHEDULES,
    SERVICE_SET_PASSIVE_MODE,
)

SERVICE_REQUEST_SYNC_SCHEMA = vol.Schema(
    {
        vol.Optional("entry_id"): cv.string,
        vol.Optional("device_id"): cv.string,
    }
)

# Schedule service schemas
def _days_to_week_set(days: list[str]) -> int:
    """Convert list of day names to week_set bitmap."""
    return sum(WEEKDAY_MAP[day] for day in days)


# One manual schedule slot (single and multi-slot services).
_SCHEDULE_FIELDS = {
    vol.Required("time_num"): vol.All(vol.Coerce(int), vol.Range(min=0, max=MAX_SCHEDULE_SLOTS - 1)),
    vol.Required("start_time"): cv.time,
    vol.Required("end_time"): cv.time,
    vol.Optional("days", default=list(WEEKDAY_MAP.keys())): vol.All(
        cv.ensure_list, [vol.In(WEEKDAY_MAP.keys())]
    ),
    vol.Optional("power", default=0): vol.Coerce(int),  # Negative=charge, positive=discharge, 0=no limit
    vol.Optional("enabled", default=True): cv.boolean,
}

SERVICE_SET_MANUAL_SCHEDULE_SCHEMA = vol.Schema(
    {vol.Required("device_id"): cv.string, **_SCHEDULE_FIELDS}
)

SERVICE_SET_MANUAL_SCHEDULES_SCHEMA = vol.Schema(
    {
        vol.Required("device_id"): cv.string,
        vol.Required("schedules"): [vol.Schema(_SCHEDULE_FIELDS)],
    }
)

SERVICE_CLEAR_MANUAL_SCHEDULES_SCHEMA = vol.Schema(
    {
        vol.Required("device_id"): cv.string,
    }
)

SERVICE_SET_PASSIVE_MODE_SCHEMA = vol.Schema(
    {
        vol.Required("device_id"): cv.string,
        vol.Required("power"): vol.All(vol.Coerce(int), vol.Range(min=-10000, max=10000)),
        vol.Required("duration"): vol.All(vol.Coerce(int), vol.Range(min=1, max=86400)),
    }
)


def _device_entries(
    hass: HomeAssistant, device_id: str
) -> tuple[dr.DeviceEntry, list[MarstekConfigEntry]]:
    """A Home Assistant device and the loaded Marstek entries it belongs to."""
    entries = loaded_entries(hass)
    if not entries:
        raise HomeAssistantError("Integration has no active entries")
    device_entry = dr.async_get(hass).async_get(device_id)
    if not device_entry:
        raise HomeAssistantError(f"Unknown device_id: {device_id}")
    entry_ids = device_config_entry_ids(device_entry)
    if not entry_ids:
        raise HomeAssistantError(
            f"Device {device_id} is not associated with any Marstek config entry"
        )
    loaded = [entries[e] for e in entry_ids if e in entries]
    if not loaded:
        raise HomeAssistantError(
            f"Device {device_id} is not part of an active Marstek config entry"
        )
    return device_entry, loaded


def _device_target(
    hass: HomeAssistant, device_id: str
) -> tuple[list[MarstekConfigEntry], MarstekDataUpdateCoordinator | None]:
    """Entries of a device and its battery coordinator (None: the system device).

    The only resolver: one battery or several, an entry is a list of
    batteries keyed by MAC, the device identifier.
    """
    device_entry, entries = _device_entries(hass, device_id)
    identifier = next(
        (identifier for domain, identifier in device_entry.identifiers if domain == DOMAIN),
        None,
    )
    if not identifier:
        raise HomeAssistantError(f"Device {device_id} lacks Marstek identifiers")
    if identifier.startswith("system_"):
        return entries, None
    for entry in entries:
        for key, coordinator in entry.runtime_data.coordinator.device_coordinators.items():
            if key is not None and key.lower() == identifier.lower():
                return entries, coordinator
    raise HomeAssistantError(f"Could not find device coordinator for device {device_id}")


def _resolve_device_coordinator(
    hass: HomeAssistant,
    device_id: str,
) -> MarstekDataUpdateCoordinator:
    """Battery coordinator of a Home Assistant device; the system device is refused."""
    coordinator = _device_target(hass, device_id)[1]
    if coordinator is None:
        raise HomeAssistantError(
            f"Device {device_id} targets the aggregate system; please choose a specific battery device"
        )
    return coordinator


def _manual_config(
    time_num: int,
    start_time: str,
    end_time: str,
    week_set: int,
    power: int,
    enable: int,
) -> dict:
    """ES.SetMode configuration writing one manual schedule slot."""
    return {
        "mode": MODE_MANUAL,
        "manual_cfg": {
            "time_num": time_num,
            "start_time": start_time,
            "end_time": end_time,
            "week_set": week_set,
            "power": power,
            "enable": enable,
        },
    }


def _schedule_config(schedule: dict) -> dict:
    """ES.SetMode configuration of a validated service schedule."""
    start_time: time = schedule["start_time"]
    end_time: time = schedule["end_time"]
    return _manual_config(
        schedule["time_num"],
        start_time.strftime("%H:%M"),
        end_time.strftime("%H:%M"),
        _days_to_week_set(schedule["days"]),
        schedule["power"],
        1 if schedule["enabled"] else 0,
    )


def _check_limits(device_coordinator: MarstekDataUpdateCoordinator, config: dict) -> None:
    """Refuse a power or a schedule slot the battery model does not support."""
    model = device_coordinator.device_model
    cfg = config.get("manual_cfg") or config.get("passive_cfg") or {}
    power = cfg.get("power") or 0
    limit = max_power_w(model)
    if abs(power) > limit:
        raise HomeAssistantError(
            f"Power {power} W is beyond the {limit} W limit of {model or 'this battery'}"
        )
    slot = cfg.get("time_num")
    slots = schedule_slot_count(model)
    if slot is not None and not 0 <= slot < slots:
        raise HomeAssistantError(
            f"Schedule slot {slot} does not exist on {model or 'this battery'} "
            f"(slots 0 to {slots - 1})"
        )


async def _async_write_slots(
    device_coordinator: MarstekDataUpdateCoordinator,
    configs: list[dict],
    action: str,
) -> None:
    """Write several manual slots, then read the mode back once."""
    failed_slots = []
    for config in configs:
        slot = config["manual_cfg"]["time_num"]
        try:
            await device_coordinator.async_set_mode(config, read_back=False)
        except HomeAssistantError as err:
            _LOGGER.warning("Failed to %s slot %d: %s", action, slot, err)
            failed_slots.append(slot)
    device_coordinator.schedule_mode_read_back(MODE_MANUAL)
    if failed_slots:
        raise HomeAssistantError(f"Failed to {action} slots: {failed_slots}")


async def async_setup_services(hass: HomeAssistant) -> None:
    """Register integration level services."""

    if hass.services.has_service(DOMAIN, SERVICE_REQUEST_SYNC):
        return

    async def _async_request_sync(call: ServiceCall) -> None:
        """Trigger an on-demand full poll of the targeted entries."""
        entry_id: str | None = call.data.get("entry_id")
        device_id: str | None = call.data.get("device_id")
        entries = loaded_entries(hass)

        if not entries:
            _LOGGER.debug("Request sync skipped - integration has no active entries")
            return

        if device_id:
            targets, battery = _device_target(hass, device_id)
            if battery is not None:  # one battery: only that one is polled
                await battery.async_sync()
                return
        elif entry_id:
            if entry_id not in entries:
                _LOGGER.warning(
                    "request_data_sync service received unknown entry_id: %s",
                    entry_id,
                )
                return
            targets = [entries[entry_id]]
        else:
            targets = list(entries.values())

        await asyncio.gather(*(_async_refresh_entry(entry) for entry in targets))

    hass.services.async_register(
        DOMAIN,
        SERVICE_REQUEST_SYNC,
        _async_request_sync,
        schema=SERVICE_REQUEST_SYNC_SCHEMA,
    )

    async def _async_set_manual_schedule(call: ServiceCall) -> None:
        """Set a single manual mode schedule."""
        device_coordinator = _resolve_device_coordinator(hass, call.data["device_id"])
        config = _schedule_config(call.data)
        _check_limits(device_coordinator, config)
        await device_coordinator.async_set_mode(config)

    async def _async_set_manual_schedules(call: ServiceCall) -> None:
        """Set multiple manual mode schedules at once."""
        device_coordinator = _resolve_device_coordinator(hass, call.data["device_id"])
        configs = [_schedule_config(schedule) for schedule in call.data["schedules"]]
        for config in configs:  # all checked before the first write
            _check_limits(device_coordinator, config)
        _LOGGER.info("Setting %d manual schedules for %s", len(configs), device_coordinator.name)
        await _async_write_slots(device_coordinator, configs, "set schedules for")

    async def _async_clear_manual_schedules(call: ServiceCall) -> None:
        """Clear all manual schedules by disabling all slots."""
        device_coordinator = _resolve_device_coordinator(hass, call.data["device_id"])
        _LOGGER.info("Clearing all manual schedules for %s", device_coordinator.name)
        configs = [
            _manual_config(slot, "00:00", "00:00", 0, 0, 0)
            for slot in range(schedule_slot_count(device_coordinator.device_model))
        ]
        await _async_write_slots(device_coordinator, configs, "clear schedules for")

    hass.services.async_register(
        DOMAIN,
        SERVICE_SET_MANUAL_SCHEDULE,
        _async_set_manual_schedule,
        schema=SERVICE_SET_MANUAL_SCHEDULE_SCHEMA,
    )

    hass.services.async_register(
        DOMAIN,
        SERVICE_SET_MANUAL_SCHEDULES,
        _async_set_manual_schedules,
        schema=SERVICE_SET_MANUAL_SCHEDULES_SCHEMA,
    )

    hass.services.async_register(
        DOMAIN,
        SERVICE_CLEAR_MANUAL_SCHEDULES,
        _async_clear_manual_schedules,
        schema=SERVICE_CLEAR_MANUAL_SCHEDULES_SCHEMA,
    )

    async def _async_set_passive_mode(call: ServiceCall) -> None:
        """Set passive mode with specified power and duration."""
        device_coordinator = _resolve_device_coordinator(hass, call.data["device_id"])
        config = {
            "mode": MODE_PASSIVE,
            "passive_cfg": {"power": call.data["power"], "cd_time": call.data["duration"]},
        }
        _check_limits(device_coordinator, config)
        await device_coordinator.async_set_mode(config)

    hass.services.async_register(
        DOMAIN,
        SERVICE_SET_PASSIVE_MODE,
        _async_set_passive_mode,
        schema=SERVICE_SET_PASSIVE_MODE_SCHEMA,
    )

    for service in SERVICES:
        _LOGGER.info("Registered service %s.%s", DOMAIN, service)


async def async_unload_services(hass: HomeAssistant) -> None:
    """Unregister integration level services."""
    for service in SERVICES:
        if hass.services.has_service(DOMAIN, service):
            hass.services.async_remove(DOMAIN, service)
            _LOGGER.debug("Unregistered service %s.%s", DOMAIN, service)


async def _async_refresh_entry(entry: MarstekConfigEntry) -> None:
    """Full poll of every battery of an entry, now and in parallel.

    Each battery publishes as soon as its own poll ends; the fixed-rate
    clocks are not moved.
    """
    _LOGGER.debug("Requesting sync for entry %s", entry.entry_id)
    await entry.runtime_data.coordinator.async_sync()
