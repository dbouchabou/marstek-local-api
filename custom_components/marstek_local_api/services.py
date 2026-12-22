"""Service helpers for the Marstek Local API integration."""
from __future__ import annotations

import logging
from datetime import time

import voluptuous as vol

from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr

from .const import (
    DATA_COORDINATOR,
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
from .coordinator import MarstekDataUpdateCoordinator, MarstekMultiDeviceCoordinator
from .device_capabilities import max_power_w, schedule_slot_count

_LOGGER = logging.getLogger(__name__)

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


SERVICE_SET_MANUAL_SCHEDULE_SCHEMA = vol.Schema(
    {
        vol.Required("device_id"): cv.string,
        vol.Required("time_num"): vol.All(vol.Coerce(int), vol.Range(min=0, max=MAX_SCHEDULE_SLOTS - 1)),
        vol.Required("start_time"): cv.time,
        vol.Required("end_time"): cv.time,
        vol.Optional("days", default=list(WEEKDAY_MAP.keys())): vol.All(
            cv.ensure_list, [vol.In(WEEKDAY_MAP.keys())]
        ),
        vol.Optional("power", default=0): vol.Coerce(int),  # Negative=charge, positive=discharge, 0=no limit
        vol.Optional("enabled", default=True): cv.boolean,
    }
)

SERVICE_SET_MANUAL_SCHEDULES_SCHEMA = vol.Schema(
    {
        vol.Required("device_id"): cv.string,
        vol.Required("schedules"): [
            vol.Schema(
                {
                    vol.Required("time_num"): vol.All(vol.Coerce(int), vol.Range(min=0, max=MAX_SCHEDULE_SLOTS - 1)),
                    vol.Required("start_time"): cv.time,
                    vol.Required("end_time"): cv.time,
                    vol.Optional("days", default=list(WEEKDAY_MAP.keys())): vol.All(
                        cv.ensure_list, [vol.In(WEEKDAY_MAP.keys())]
                    ),
                    vol.Optional("power", default=0): vol.Coerce(int),  # Negative=charge, positive=discharge, 0=no limit
                    vol.Optional("enabled", default=True): cv.boolean,
                }
            )
        ],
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


def _resolve_device_coordinator(
    hass: HomeAssistant,
    device_id: str,
) -> MarstekDataUpdateCoordinator:
    """Resolve the battery coordinator of a Home Assistant device."""
    domain_data = hass.data.get(DOMAIN)
    if not domain_data:
        raise HomeAssistantError("Integration has no active entries")

    device_registry = dr.async_get(hass)
    device_entry = device_registry.async_get(device_id)
    if not device_entry:
        raise HomeAssistantError(f"Unknown device_id: {device_id}")

    if not device_entry.config_entries:
        raise HomeAssistantError(
            f"Device {device_id} is not associated with any Marstek config entry"
        )

    for entry_id in device_entry.config_entries:
        entry_payload = domain_data.get(entry_id)
        if not entry_payload:
            continue

        coordinator = entry_payload.get(DATA_COORDINATOR)
        if coordinator is None:
            continue

        if isinstance(coordinator, MarstekDataUpdateCoordinator):
            return coordinator

        device_identifier: str | None = None
        for domain, identifier in device_entry.identifiers:
            if domain == DOMAIN:
                device_identifier = identifier
                break

        if not device_identifier:
            raise HomeAssistantError(
                f"Device {device_id} lacks Marstek identifiers"
            )

        if device_identifier.startswith("system_"):
            raise HomeAssistantError(
                f"Device {device_id} targets the aggregate system; please choose a specific battery device"
            )

        device_coordinator = coordinator.device_coordinators.get(device_identifier)
        if device_coordinator is None:
            # Fallback to case-insensitive comparison
            for mac, candidate in coordinator.device_coordinators.items():
                if mac.lower() == device_identifier.lower():
                    device_coordinator = candidate
                    break

        if device_coordinator is None:
            raise HomeAssistantError(
                f"Could not find device coordinator for device {device_id}"
            )

        return device_coordinator

    raise HomeAssistantError(
        f"Device {device_id} is not part of an active Marstek config entry"
    )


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
        """Trigger an on-demand refresh across configured coordinators."""
        entry_id: str | None = call.data.get("entry_id")
        device_id: str | None = call.data.get("device_id")
        domain_data = hass.data.get(DOMAIN)

        if not domain_data:
            _LOGGER.debug("Request sync skipped - integration has no active entries")
            return

        if device_id:
            device_registry = dr.async_get(hass)
            device_entry = device_registry.async_get(device_id)
            if not device_entry:
                raise HomeAssistantError(f"Unknown device_id: {device_id}")

            if not device_entry.config_entries:
                raise HomeAssistantError(
                    f"Device {device_id} is not associated with any Marstek config entry"
                )

            refreshed = False
            for candidate_entry_id in device_entry.config_entries:
                entry_payload = domain_data.get(candidate_entry_id)
                if not entry_payload:
                    continue
                await _async_refresh_entry(candidate_entry_id, entry_payload)
                refreshed = True

            if not refreshed:
                raise HomeAssistantError(
                    f"Device {device_id} is not part of an active Marstek config entry"
                )
            return

        if entry_id:
            entry_payload = domain_data.get(entry_id)
            if not entry_payload:
                _LOGGER.warning(
                    "request_data_sync service received unknown entry_id: %s",
                    entry_id,
                )
                return
            await _async_refresh_entry(entry_id, entry_payload)
            return

        for current_entry_id, entry_payload in domain_data.items():
            await _async_refresh_entry(current_entry_id, entry_payload)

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

    _LOGGER.info("Registered service %s.%s", DOMAIN, SERVICE_REQUEST_SYNC)
    _LOGGER.info("Registered service %s.%s", DOMAIN, SERVICE_SET_MANUAL_SCHEDULE)
    _LOGGER.info("Registered service %s.%s", DOMAIN, SERVICE_SET_MANUAL_SCHEDULES)
    _LOGGER.info("Registered service %s.%s", DOMAIN, SERVICE_CLEAR_MANUAL_SCHEDULES)
    _LOGGER.info("Registered service %s.%s", DOMAIN, SERVICE_SET_PASSIVE_MODE)


async def async_unload_services(hass: HomeAssistant) -> None:
    """Unregister integration level services."""
    if hass.services.has_service(DOMAIN, SERVICE_REQUEST_SYNC):
        hass.services.async_remove(DOMAIN, SERVICE_REQUEST_SYNC)
        _LOGGER.debug("Unregistered service %s.%s", DOMAIN, SERVICE_REQUEST_SYNC)

    if hass.services.has_service(DOMAIN, SERVICE_SET_MANUAL_SCHEDULE):
        hass.services.async_remove(DOMAIN, SERVICE_SET_MANUAL_SCHEDULE)
        _LOGGER.debug("Unregistered service %s.%s", DOMAIN, SERVICE_SET_MANUAL_SCHEDULE)

    if hass.services.has_service(DOMAIN, SERVICE_SET_MANUAL_SCHEDULES):
        hass.services.async_remove(DOMAIN, SERVICE_SET_MANUAL_SCHEDULES)
        _LOGGER.debug("Unregistered service %s.%s", DOMAIN, SERVICE_SET_MANUAL_SCHEDULES)

    if hass.services.has_service(DOMAIN, SERVICE_CLEAR_MANUAL_SCHEDULES):
        hass.services.async_remove(DOMAIN, SERVICE_CLEAR_MANUAL_SCHEDULES)
        _LOGGER.debug("Unregistered service %s.%s", DOMAIN, SERVICE_CLEAR_MANUAL_SCHEDULES)

    if hass.services.has_service(DOMAIN, SERVICE_SET_PASSIVE_MODE):
        hass.services.async_remove(DOMAIN, SERVICE_SET_PASSIVE_MODE)
        _LOGGER.debug("Unregistered service %s.%s", DOMAIN, SERVICE_SET_PASSIVE_MODE)


async def _async_refresh_entry(entry_id: str, payload: dict) -> None:
    """Refresh a single config entry."""
    coordinator = payload.get(DATA_COORDINATOR)
    if coordinator is None:
        _LOGGER.debug("No coordinator stored for entry %s", entry_id)
        return

    if isinstance(coordinator, MarstekMultiDeviceCoordinator):
        # One full poll of every battery (all tiers), then one publication:
        # the device coordinators are polled by the multi-device one.
        _LOGGER.debug("Requesting multi-device sync for entry %s", entry_id)
        for device_coordinator in coordinator.device_coordinators.values():
            device_coordinator.force_full_poll()
        await coordinator.async_request_refresh()
    elif isinstance(coordinator, MarstekDataUpdateCoordinator):
        _LOGGER.debug("Requesting single-device sync for entry %s", entry_id)
        coordinator.force_full_poll()
        await coordinator.async_request_refresh()
    else:
        _LOGGER.debug(
            "Coordinator type %s not recognised for entry %s",
            type(coordinator),
            entry_id,
        )
